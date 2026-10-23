"""
Event lifecycle + the one function the decision layer calls.

Place at: backend/app/services/event_lifecycle.py

Lifecycle state is DERIVED from the clock and the enabled/cancelled flags every time
it is needed (compute_status). Nothing has to "fire" at the right moment, so a missed
scheduler interval or an application restart cannot leave an event in a wrong state.

    cancelled                          -> cancelled
    now >= end_time                    -> completed
    enabled = false                    -> disabled
    now >= start_time                  -> active
    now >= start_time - lead           -> preparing   (replica floor applies from here)
    otherwise                          -> scheduled
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from . import event_config as cfg

SCHEDULED, PREPARING, ACTIVE = "scheduled", "preparing", "active"
COMPLETED, DISABLED, CANCELLED = "completed", "disabled", "cancelled"
ALL_STATUSES = (SCHEDULED, PREPARING, ACTIVE, COMPLETED, DISABLED, CANCELLED)
SCALING_STATUSES = (PREPARING, ACTIVE)   # states in which an event may raise the replica floor


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def compute_status(enabled: bool, cancelled: bool, start_time: datetime, end_time: datetime,
                   now: Optional[datetime] = None, lead_seconds: Optional[int] = None) -> str:
    now = _utc(now or datetime.now(timezone.utc))
    lead = cfg.EVENT_PREPARATION_LEAD_SECONDS if lead_seconds is None else lead_seconds
    if cancelled:
        return CANCELLED
    if now >= _utc(end_time):
        return COMPLETED
    if not enabled:
        return DISABLED
    if now >= _utc(start_time):
        return ACTIVE
    if now >= _utc(start_time) - timedelta(seconds=lead):
        return PREPARING
    return SCHEDULED


def event_status(ev, now: Optional[datetime] = None) -> str:
    return compute_status(ev.enabled, ev.cancelled, ev.start_time, ev.end_time, now)


def get_event_demand(db, cluster_id: int, now: Optional[datetime] = None):
    """The event requirement the decision layer should honour right now, or None.

    Reads only the STORED estimate (one indexed query) - estimation itself happens in
    the scheduler tick / API, never inside the 15-second decision cycle. With several
    overlapping events on the cluster the highest replica target wins.
    """
    from sqlalchemy import select

    from ..models import ScheduledEvent
    from ..orchestration.decision import EventDemand

    if not cfg.EVENT_SCALING_ENABLED:
        return None
    now = _utc(now or datetime.now(timezone.utc))
    horizon = now + timedelta(seconds=cfg.EVENT_PREPARATION_LEAD_SECONDS)

    rows = db.scalars(
        select(ScheduledEvent).where(
            ScheduledEvent.cluster_id == cluster_id,
            ScheduledEvent.enabled.is_(True),
            ScheduledEvent.cancelled.is_(False),
            ScheduledEvent.start_time <= horizon,
            ScheduledEvent.end_time > now,
            ScheduledEvent.est_target_replicas.is_not(None),
        )
    ).all()

    best = None
    for ev in rows:
        if event_status(ev, now) not in SCALING_STATUSES:
            continue
        if best is None or ev.est_target_replicas > best.est_target_replicas:
            best = ev
    if best is None:
        return None
    return EventDemand(
        event_id=best.id,
        name=best.event_name,
        status=event_status(best, now),
        target_replicas=int(best.est_target_replicas),
        est_peak_rate=best.est_peak_rate,
        method=best.est_method or "unknown",
        n_events=len(rows),
    )