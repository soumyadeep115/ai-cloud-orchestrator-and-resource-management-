"""
Demand estimation for scheduled events.

Place at: backend/app/services/event_estimator.py

Priority (first one that yields a reliable number wins):
  1. historical    - measured request_rate from earlier instances of the SAME event
                     (same cluster, same name) that already finished
  2. operator_assumptions - lambda_peak = U * R * F / T  from the operator's inputs
  3. fallback      - nothing reliable: no estimate is invented; the event only
                     contributes the operator's explicit min_replicas (if any) and
                     otherwise normal scaling behaviour applies unchanged

The existing ML model is NOT used to create the pre-event estimate: it forecasts
~60 s ahead from lag features of the last few minutes, so it cannot see a spike that
the history does not contain. It keeps driving the normal decision path during the event.

The formulas are pure functions; only `historical_peak_rate` / `estimate_event` touch the DB.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from ..orchestration.decision import MAX_REPLICAS, MIN_REPLICAS
from . import event_config as cfg

METHOD_HISTORICAL = "historical"
METHOD_ASSUMPTIONS = "operator_assumptions"
METHOD_FALLBACK = "fallback"

METHOD_LABELS = {
    METHOD_HISTORICAL: "Measured traffic from earlier instances of this event",
    METHOD_ASSUMPTIONS: "Operator-provided assumptions (estimate, not measured)",
    METHOD_FALLBACK: "No reliable estimate - normal scaling behaviour applies",
}


# ---------------------------------------------------------------------------
# Pure formulas
# ---------------------------------------------------------------------------

def peak_rate_from_assumptions(users: float, requests_per_user: float,
                               peak_fraction: float, peak_window_seconds: float) -> float:
    """lambda_peak = (U * R * F) / T   -> average req/s over the peak window.

    This is an AVERAGE over the window, not the instantaneous maximum.
    """
    if users < 0 or requests_per_user < 0:
        raise ValueError("users and requests_per_user must be >= 0")
    if not (0 < peak_fraction <= 1):
        raise ValueError("peak_fraction must be in (0, 1]")
    if peak_window_seconds <= 0:
        raise ValueError("peak_window_seconds must be > 0")
    return (users * requests_per_user * peak_fraction) / peak_window_seconds


def required_replicas(peak_rate: float, safe_req_per_replica: float, headroom: float) -> int:
    """N = ceil( lambda_peak / C * (1 + H) ), C > 0, H >= 0.

    The value is rounded to 9 decimals before the ceiling so floating-point noise
    (e.g. 3.0000000000000004) cannot add a spurious extra replica.
    """
    if not math.isfinite(peak_rate) or peak_rate < 0:
        raise ValueError("peak_rate must be a finite number >= 0")
    if not math.isfinite(safe_req_per_replica) or safe_req_per_replica <= 0:
        raise ValueError("safe_req_per_replica (C) must be > 0")
    if not math.isfinite(headroom) or headroom < 0:
        raise ValueError("headroom (H) must be >= 0")
    return math.ceil(round(peak_rate / safe_req_per_replica * (1 + headroom), 9))


def apply_bounds(required: int, min_replicas: Optional[int], max_replicas: Optional[int]) -> tuple[int, Optional[str]]:
    """Clamp to the event's own min/max and the project/live ceilings.
    Returns (target, name_of_limit_that_capped_it_or_None)."""
    ceiling, ceiling_name = cfg.replica_ceiling(max_replicas)
    want = max(required, min_replicas or 0, MIN_REPLICAS)
    if want > ceiling:
        return ceiling, ceiling_name
    return want, None


def peak_window_average(samples: list[tuple[float, float]], window_seconds: float,
                        spacing_seconds: float) -> Optional[float]:
    """Highest mean request_rate over any `window_seconds` span.

    samples: (unix_ts, rate) oldest -> newest, NON-NULL values only (NULL = unknown, not 0).
    A window only counts if it holds at least half the samples one would expect at the
    poller cadence, so a lone sample cannot masquerade as a peak-window average.
    """
    if not samples:
        return None
    min_count = max(1, int(0.5 * window_seconds / max(spacing_seconds, 1)))
    best: Optional[float] = None
    left, running = 0, 0.0
    for right, (ts, rate) in enumerate(samples):
        running += rate
        while samples[left][0] <= ts - window_seconds:
            running -= samples[left][1]
            left += 1
        count = right - left + 1
        if count >= min_count:
            avg = running / count
            if best is None or avg > best:
                best = avg
    return best


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class EventSpec:
    """Plain copy of the operator-supplied fields (decoupled from the ORM for tests)."""
    cluster_id: int
    event_name: str
    start_time: datetime
    end_time: datetime
    expected_users: Optional[int] = None
    requests_per_user: Optional[float] = None
    peak_window_seconds: int = 60
    peak_fraction: float = 0.2
    min_replicas: Optional[int] = None
    max_replicas: Optional[int] = None
    event_id: Optional[int] = None      # exclude itself when searching history


@dataclass
class Estimate:
    method: str
    peak_rate: Optional[float]                 # req/s averaged over the peak window
    required_replicas: Optional[int]           # before bounds
    target_replicas: Optional[int]             # after bounds; None -> no event floor
    capped_by: Optional[str]
    safe_req_per_replica: float
    headroom: float
    details: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)

    @property
    def label(self) -> str:
        return METHOD_LABELS[self.method]

    def to_dict(self) -> dict:
        return {
            "method": self.method,
            "label": self.label,
            "peak_rate_rps": None if self.peak_rate is None else round(self.peak_rate, 4),
            "peak_rate_basis": "average over the peak window, not the instantaneous maximum",
            "safe_req_per_replica": self.safe_req_per_replica,
            "headroom": self.headroom,
            "required_replicas": self.required_replicas,
            "target_replicas": self.target_replicas,
            "capped_by": self.capped_by,
            "details": self.details,
            "warnings": self.warnings,
        }


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Historical estimate (DB read only; no network calls)
# ---------------------------------------------------------------------------

def historical_peak_rate(db, spec: EventSpec, now: Optional[datetime] = None) -> Optional[dict]:
    """Peak-window average measured during earlier, finished instances of this event.

    Anti-leakage: only instances whose end_time <= min(now, this event's start_time),
    and only metric rows inside that instance's own [start, end] window.
    NULL request_rate rows are skipped (unknown), never counted as 0 req/s.
    Returns None when no instance has enough data.
    """
    from sqlalchemy import func, select

    from ..models import Metric, ScheduledEvent

    now = _utc(now or datetime.now(timezone.utc))
    cutoff = min(now, _utc(spec.start_time))

    q = (
        select(ScheduledEvent)
        .where(
            ScheduledEvent.cluster_id == spec.cluster_id,
            func.lower(ScheduledEvent.event_name) == spec.event_name.strip().lower(),
            ScheduledEvent.cancelled.is_(False),
            ScheduledEvent.end_time <= cutoff,
        )
        .order_by(ScheduledEvent.end_time.desc())
        .limit(cfg.EVENT_HIST_MAX_INSTANCES)
    )
    if spec.event_id is not None:
        q = q.where(ScheduledEvent.id != spec.event_id)
    instances = db.scalars(q).all()

    used, skipped = [], []
    for inst in instances:
        rows = db.execute(
            select(Metric.ts, Metric.request_rate)
            .where(
                Metric.cluster_id == spec.cluster_id,
                Metric.ts >= inst.start_time,
                Metric.ts <= inst.end_time,
                Metric.request_rate.is_not(None),
            )
            .order_by(Metric.ts.asc())
            .limit(20000)
        ).all()
        samples = [(_utc(ts).timestamp(), float(rate)) for ts, rate in rows]
        if len(samples) < cfg.EVENT_HIST_MIN_SAMPLES:
            skipped.append({"event_id": inst.id, "reason": f"only {len(samples)} request_rate samples "
                                                           f"(need {cfg.EVENT_HIST_MIN_SAMPLES})"})
            continue
        peak = peak_window_average(samples, spec.peak_window_seconds, cfg.SAMPLE_INTERVAL_SECONDS)
        if peak is None:
            skipped.append({"event_id": inst.id, "reason": "no peak window had enough samples"})
            continue
        used.append({"event_id": inst.id, "start": _utc(inst.start_time).isoformat(),
                     "end": _utc(inst.end_time).isoformat(), "samples": len(samples),
                     "peak_window_avg_rps": round(peak, 4)})

    if not used:
        return {"peak_rate": None, "instances_used": [], "instances_skipped": skipped}
    return {
        "peak_rate": max(u["peak_window_avg_rps"] for u in used),   # conservative: highest instance
        "instances_used": used,
        "instances_skipped": skipped,
    }


# ---------------------------------------------------------------------------
# Top-level estimate
# ---------------------------------------------------------------------------

def estimate_event(db, spec: EventSpec, now: Optional[datetime] = None) -> Estimate:
    C, H = cfg.EVENT_SAFE_REQ_PER_REPLICA, cfg.EVENT_CAPACITY_HEADROOM
    warnings: list[str] = []
    details: dict = {"formula": "lambda_peak = U * R * F / T ;  N = ceil(lambda_peak / C * (1 + H))"}

    assumption_rate: Optional[float] = None
    if spec.expected_users is not None and spec.requests_per_user is not None:
        assumption_rate = peak_rate_from_assumptions(
            spec.expected_users, spec.requests_per_user, spec.peak_fraction, spec.peak_window_seconds
        )
        details["operator_assumptions"] = {
            "expected_users": spec.expected_users, "requests_per_user": spec.requests_per_user,
            "peak_fraction": spec.peak_fraction, "peak_window_seconds": spec.peak_window_seconds,
            "peak_rate_rps": round(assumption_rate, 4),
        }

    hist = None
    if db is not None:
        try:
            hist = historical_peak_rate(db, spec, now)
        except Exception as exc:   # history is optional; never block the event on it
            warnings.append(f"historical lookup failed ({type(exc).__name__}); ignored")
    if hist is not None:
        details["historical"] = hist

    if hist is not None and hist["peak_rate"] is not None:
        method, peak = METHOD_HISTORICAL, hist["peak_rate"]
    elif assumption_rate is not None:
        method, peak = METHOD_ASSUMPTIONS, assumption_rate
        if hist is not None and not hist["instances_used"]:
            warnings.append("no usable earlier instance of this event; using operator assumptions")
    else:
        method, peak = METHOD_FALLBACK, None

    if peak is None:
        warnings.append("No historical data and no operator assumptions (expected_users and "
                        "requests_per_user): uncertainty is unquantified, so no demand forecast is made.")
        target, capped_by = None, None
        if spec.min_replicas:
            target, capped_by = apply_bounds(0, spec.min_replicas, spec.max_replicas)
            details["note"] = "target comes only from the operator's explicit min_replicas"
        return Estimate(METHOD_FALLBACK, None, None, target, capped_by, C, H, details, warnings)

    required = required_replicas(peak, C, H)
    target, capped_by = apply_bounds(required, spec.min_replicas, spec.max_replicas)
    if capped_by:
        warnings.append(f"Required {required} replicas but capped at {target} by {capped_by}; "
                        f"capacity may be short of the estimated peak.")
    if method == METHOD_ASSUMPTIONS:
        details["capacity_note"] = ("C is a configured value (EVENT_SAFE_REQ_PER_REPLICA), not a "
                                    "load-test result unless you calibrated it.")
    return Estimate(method, peak, required, target, capped_by, C, H, details, warnings)