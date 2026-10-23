"""
Scheduled-event scheduler tick.

Place at: backend/app/orchestration/event_scheduler.py

It is NOT a second control loop and it never talks to Kubernetes. Each tick:
  1. refreshes the cached lifecycle status of events (scheduled -> preparing -> active -> completed)
  2. (re)computes the demand estimate for events that are preparing/active and have no
     fresh estimate, and stores it on the event row.
Scaling itself stays in ONE place: the existing decision loop reads the stored estimate
(services/event_lifecycle.get_event_demand) and the existing actuator applies the result.
One writer + a deterministic floor means repeated cycles cannot issue conflicting actions.

Safe to run in several processes: writes are conditional on the event row not having been
edited since it was read, and both writers compute the same values.

The decision loop calls maybe_tick() every cycle (rate-limited to
EVENT_SCHEDULER_INTERVAL_SECONDS). For a one-off run / demo:
    cd backend && python -m app.orchestration.event_scheduler --once
"""

from __future__ import annotations

import logging
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select, update

from ..database import SessionLocal
from ..models import ScheduledEvent
from ..services import event_config as cfg
from ..services.event_estimator import EventSpec, estimate_event
from ..services.event_lifecycle import (COMPLETED, SCALING_STATUSES, compute_status)

logger = logging.getLogger("orchestrator.events")

_last_tick_monotonic: Optional[float] = None


@dataclass
class TickResult:
    transitions: list = field(default_factory=list)   # (event_id, old_status, new_status)
    estimated: list = field(default_factory=list)     # event ids (re)estimated this tick
    skipped: list = field(default_factory=list)       # (event_id, reason)
    errors: list = field(default_factory=list)


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _spec(ev: ScheduledEvent) -> EventSpec:
    return EventSpec(
        cluster_id=ev.cluster_id, event_name=ev.event_name, start_time=ev.start_time,
        end_time=ev.end_time, expected_users=ev.expected_users, requests_per_user=ev.requests_per_user,
        peak_window_seconds=ev.peak_window_seconds, peak_fraction=ev.peak_fraction,
        min_replicas=ev.min_replicas, max_replicas=ev.max_replicas, event_id=ev.id,
    )


def tick(now: Optional[datetime] = None) -> TickResult:
    now = _utc(now or datetime.now(timezone.utc))
    result = TickResult()

    # ---- 1. short read: candidate events (completed + cancelled are terminal) ----
    with SessionLocal() as db:
        events = db.scalars(
            select(ScheduledEvent).where(
                ScheduledEvent.cancelled.is_(False),
                ScheduledEvent.status != COMPLETED,
                ScheduledEvent.start_time <= now + timedelta(seconds=cfg.EVENT_PREPARATION_LEAD_SECONDS),
            )
        ).all()
        work = [
            {
                "id": e.id, "old_status": e.status, "updated_at": e.updated_at,
                "status": compute_status(e.enabled, e.cancelled, e.start_time, e.end_time, now),
                "estimated_at": e.estimated_at, "spec": _spec(e),
                "has_target": e.est_target_replicas is not None or e.est_method is not None,
            }
            for e in events
        ]

    # ---- 2. per event: estimate (DB read only) then conditional write ----
    for w in work:
        try:
            new_status, values = w["status"], {}
            if new_status != w["old_status"]:
                values["status"] = new_status

            needs_estimate = False
            if new_status in SCALING_STATUSES:
                est_at = w["estimated_at"]
                stale = est_at is None or (now - _utc(est_at)).total_seconds() >= cfg.EVENT_REESTIMATE_SECONDS
                needs_estimate = stale or not w["has_target"]

            if needs_estimate:
                with SessionLocal() as db:        # short session; no network I/O inside
                    est = estimate_event(db, w["spec"], now)
                values.update(
                    est_method=est.method, est_peak_rate=est.peak_rate,
                    est_required_replicas=est.required_replicas, est_target_replicas=est.target_replicas,
                    est_details={**est.details, "warnings": est.warnings, "capped_by": est.capped_by},
                    estimated_at=now,
                )

            if not values:
                continue

            with SessionLocal() as db:
                res = db.execute(
                    update(ScheduledEvent)
                    .where(ScheduledEvent.id == w["id"], ScheduledEvent.updated_at == w["updated_at"])
                    .values(**values)
                )
                db.commit()
            if res.rowcount == 0:
                result.skipped.append((w["id"], "edited concurrently; will retry next tick"))
                continue
            if "status" in values:
                result.transitions.append((w["id"], w["old_status"], new_status))
                logger.info("event #%s: %s -> %s", w["id"], w["old_status"], new_status)
            if needs_estimate:
                result.estimated.append(w["id"])
                logger.info("event #%s estimate: method=%s peak=%s req/s target=%s replicas", w["id"],
                            values["est_method"], values["est_peak_rate"], values["est_target_replicas"])
        except Exception as exc:      # one bad event must not stop the others
            result.errors.append((w["id"], f"{type(exc).__name__}: {exc}"))
            logger.exception("event #%s: scheduler tick failed", w["id"])
    return result


def maybe_tick() -> Optional[TickResult]:
    """Rate-limited tick for the decision loop. Never raises."""
    global _last_tick_monotonic
    if not cfg.EVENT_SCALING_ENABLED:
        return None
    mono = time.monotonic()
    if _last_tick_monotonic is not None and mono - _last_tick_monotonic < cfg.EVENT_SCHEDULER_INTERVAL_SECONDS:
        return None
    _last_tick_monotonic = mono
    try:
        return tick()
    except Exception:
        logger.exception("event scheduler tick failed")
        return None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    r = tick()
    print(f"transitions={r.transitions} estimated={r.estimated} skipped={r.skipped} errors={r.errors}")
    sys.exit(1 if r.errors else 0)