"""
Scheduled-event endpoints.  Place at: backend/app/routers/scheduled_events.py

    POST   /scheduled-events                 create (estimate computed + stored immediately)
    GET    /scheduled-events                 list   (?cluster_id=&status=&limit=)
    GET    /scheduled-events/{id}            one event + estimate + live observations
    PATCH  /scheduled-events/{id}            partial update (estimate recomputed)
    POST   /scheduled-events/{id}/enable
    POST   /scheduled-events/{id}/disable
    POST   /scheduled-events/{id}/cancel     soft cancel (kept for history, never scales)
    DELETE /scheduled-events/{id}            hard delete (not while preparing/active)
    POST   /scheduled-events/preview         estimate for unsaved form values

Write endpoints need the X-API-Key header ONLY if EVENTS_API_KEY is set in .env
(the rest of this API has no authentication).
"""

from __future__ import annotations

import hmac
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Cluster, Decision, Metric, ScheduledEvent
from ..orchestration.decision import MAX_REPLICAS
from ..services import event_config as cfg
from ..services.event_estimator import Estimate, EventSpec, estimate_event
from ..services.event_lifecycle import (ACTIVE, ALL_STATUSES, CANCELLED, COMPLETED, PREPARING,
                                        SCALING_STATUSES, SCHEDULED, compute_status, event_status)

router = APIRouter(prefix="/scheduled-events", tags=["scheduled-events"])

MAX_ROW_AGE_SECONDS = 240   # same freshness rule the decision layer applies to metric rows


# ---------------------------------------------------------------------------
# Auth (optional, opt-in)
# ---------------------------------------------------------------------------

def require_write_key(x_api_key: Optional[str] = Header(default=None)) -> None:
    if not cfg.EVENTS_API_KEY:
        return
    if not hmac.compare_digest(x_api_key or "", cfg.EVENTS_API_KEY):
        raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key")


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    cluster_id: int = Field(ge=1)
    event_name: str = Field(min_length=1, max_length=120)
    enabled: bool = True
    start_time: datetime
    end_time: datetime
    expected_users: Optional[int] = Field(default=None, ge=0, le=1_000_000_000)
    requests_per_user: Optional[float] = Field(default=None, ge=0, le=1_000_000, allow_inf_nan=False)
    peak_window_seconds: int = Field(default=60, ge=1, le=86_400)
    peak_fraction: float = Field(default=0.2, gt=0, le=1, allow_inf_nan=False)
    min_replicas: Optional[int] = Field(default=None, ge=1, le=MAX_REPLICAS)
    max_replicas: Optional[int] = Field(default=None, ge=1, le=MAX_REPLICAS)

    @field_validator("start_time", "end_time")
    @classmethod
    def _tz_required(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("must include a timezone offset, e.g. 2026-10-25T10:00:00+05:30 or ...Z")
        return v.astimezone(timezone.utc)

    @model_validator(mode="after")
    def _cross_field(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        if self.peak_window_seconds > (self.end_time - self.start_time).total_seconds():
            raise ValueError("peak_window_seconds cannot be longer than the event itself")
        if (self.expected_users is None) != (self.requests_per_user is None):
            raise ValueError("expected_users and requests_per_user must be given together (or both omitted)")
        if self.min_replicas is not None and self.max_replicas is not None and self.min_replicas > self.max_replicas:
            raise ValueError("min_replicas cannot exceed max_replicas")
        return self


class EventPatch(BaseModel):
    """Partial update. Fields not sent are untouched; an explicit null clears an optional field."""
    model_config = ConfigDict(extra="forbid")

    event_name: Optional[str] = None
    enabled: Optional[bool] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    expected_users: Optional[int] = None
    requests_per_user: Optional[float] = None
    peak_window_seconds: Optional[int] = None
    peak_fraction: Optional[float] = None
    min_replicas: Optional[int] = None
    max_replicas: Optional[int] = None


EDITABLE = ("event_name", "enabled", "start_time", "end_time", "expected_users", "requests_per_user",
            "peak_window_seconds", "peak_fraction", "min_replicas", "max_replicas")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _spec(d: EventIn, cluster_id: int, event_id: Optional[int] = None) -> EventSpec:
    return EventSpec(
        cluster_id=cluster_id, event_name=d.event_name, start_time=d.start_time, end_time=d.end_time,
        expected_users=d.expected_users, requests_per_user=d.requests_per_user,
        peak_window_seconds=d.peak_window_seconds, peak_fraction=d.peak_fraction,
        min_replicas=d.min_replicas, max_replicas=d.max_replicas, event_id=event_id,
    )


def _est_values(est: Estimate, now: datetime) -> dict:
    return dict(
        est_method=est.method, est_peak_rate=est.peak_rate, est_required_replicas=est.required_replicas,
        est_target_replicas=est.target_replicas, estimated_at=now,
        est_details={**est.details, "warnings": est.warnings, "capped_by": est.capped_by},
    )


def _validation_http_error(exc: ValidationError) -> HTTPException:
    errs = [{"loc": ["body", *[str(x) for x in e["loc"]]], "msg": e["msg"].removeprefix("Value error, "),
             "type": e["type"]} for e in exc.errors()]
    return HTTPException(status_code=422, detail=errs)


def _stored_estimate(ev: ScheduledEvent) -> Optional[dict]:
    if ev.est_method is None:
        return None
    details = dict(ev.est_details or {})
    warnings = details.pop("warnings", [])
    capped_by = details.pop("capped_by", None)
    from ..services.event_estimator import METHOD_LABELS
    return {
        "method": ev.est_method,
        "label": METHOD_LABELS.get(ev.est_method, ev.est_method),
        "peak_rate_rps": None if ev.est_peak_rate is None else round(ev.est_peak_rate, 4),
        "peak_rate_basis": "average over the peak window, not the instantaneous maximum",
        "safe_req_per_replica": cfg.EVENT_SAFE_REQ_PER_REPLICA,
        "headroom": cfg.EVENT_CAPACITY_HEADROOM,
        "required_replicas": ev.est_required_replicas,
        "target_replicas": ev.est_target_replicas,
        "capped_by": capped_by,
        "details": details,
        "warnings": warnings,
        "estimated_at": ev.estimated_at,
    }


def _live(db: Session, ev: ScheduledEvent, now: datetime) -> dict:
    """Live observations - MEASURED/ML values, kept apart from the estimate."""
    row = db.scalars(
        select(Metric).where(Metric.cluster_id == ev.cluster_id, Metric.request_rate.is_not(None))
        .order_by(Metric.ts.desc()).limit(1)
    ).first()
    measured = None
    if row is not None and (now - _utc(row.ts)).total_seconds() <= MAX_ROW_AGE_SECONDS:
        measured = {"request_rate_rps": row.request_rate, "ts": row.ts, "kind": "measured"}
    last = db.scalars(
        select(Decision).where(Decision.cluster_id == ev.cluster_id).order_by(Decision.ts.desc()).limit(1)
    ).first()
    decision = None
    if last is not None:
        decision = {
            "ts": last.ts, "replicas_after_decision": last.next_pods, "action": last.action,
            "trigger": last.trigger, "event_id": last.event_id, "reasoning": last.reasoning,
            "ml_predicted_rps": last.predicted_value, "mode": last.mode,
        }
    return {"measured": measured, "last_decision": decision,
            "note": "'measured' is live telemetry; 'ml_predicted_rps' is a 60 s model forecast; "
                    "neither is the event estimate."}


def _overlaps(db: Session, ev: ScheduledEvent) -> list[dict]:
    rows = db.scalars(
        select(ScheduledEvent).where(
            ScheduledEvent.cluster_id == ev.cluster_id, ScheduledEvent.id != ev.id,
            ScheduledEvent.cancelled.is_(False),
            ScheduledEvent.start_time < ev.end_time, ScheduledEvent.end_time > ev.start_time,
        )
    ).all()
    return [{"id": o.id, "event_name": o.event_name, "start_time": o.start_time, "end_time": o.end_time,
             "est_target_replicas": o.est_target_replicas} for o in rows]


def event_to_dict(db: Session, ev: ScheduledEvent, now: Optional[datetime] = None, full: bool = True) -> dict:
    now = now or _now()
    status = event_status(ev, now)
    out = {
        "id": ev.id, "cluster_id": ev.cluster_id, "event_name": ev.event_name,
        "enabled": ev.enabled, "cancelled": ev.cancelled,
        "start_time": ev.start_time, "end_time": ev.end_time,
        "expected_users": ev.expected_users, "requests_per_user": ev.requests_per_user,
        "peak_window_seconds": ev.peak_window_seconds, "peak_fraction": ev.peak_fraction,
        "min_replicas": ev.min_replicas, "max_replicas": ev.max_replicas,
        "status": status,
        "preparation_starts_at": _utc(ev.start_time) - timedelta(seconds=cfg.EVENT_PREPARATION_LEAD_SECONDS),
        "scaling_applies": status in SCALING_STATUSES and cfg.EVENT_SCALING_ENABLED
                           and ev.est_target_replicas is not None,
        "estimate": _stored_estimate(ev),
        "created_at": ev.created_at, "updated_at": ev.updated_at,
    }
    if not cfg.EVENT_SCALING_ENABLED:
        out["note"] = "EVENT_SCALING_ENABLED=false: events are stored and estimated but do not affect scaling."
    if full:
        out["live"] = _live(db, ev, now)
        out["overlaps"] = _overlaps(db, ev)
    return out


def _get_or_404(db: Session, event_id: int) -> ScheduledEvent:
    ev = db.get(ScheduledEvent, event_id)
    if ev is None:
        raise HTTPException(status_code=404, detail="Scheduled event not found")
    return ev


def _require_cluster(db: Session, cluster_id: int) -> None:
    if not db.get(Cluster, cluster_id):
        raise HTTPException(status_code=404, detail="Cluster not found")


def _commit_or_409(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409,
                            detail="An event with this name and start_time already exists on this cluster")


# ---------------------------------------------------------------------------
# Endpoints  (/preview is declared first so it can never be shadowed)
# ---------------------------------------------------------------------------

@router.post("/preview")
def preview_estimate(body: EventIn, event_id: Optional[int] = None, db: Session = Depends(get_db)):
    """Estimate for UNSAVED form values. Nothing is stored and nothing is scaled."""
    _require_cluster(db, body.cluster_id)
    now = _now()
    est = estimate_event(db, _spec(body, body.cluster_id, event_id), now)
    status = compute_status(body.enabled, False, body.start_time, body.end_time, now)
    return {"status_if_saved": status, "estimate": est.to_dict(),
            "preparation_starts_at": body.start_time - timedelta(seconds=cfg.EVENT_PREPARATION_LEAD_SECONDS),
            "saved": False}


@router.post("", status_code=201, dependencies=[Depends(require_write_key)])
def create_event(body: EventIn, response: Response, allow_past: bool = False, db: Session = Depends(get_db)):
    """allow_past=true lets you record an already-finished event, e.g. to seed historical
    estimation from a load test whose metrics are already in the database."""
    _require_cluster(db, body.cluster_id)
    now = _now()
    if not allow_past and body.end_time <= now:
        raise HTTPException(status_code=422, detail=[{
            "loc": ["body", "end_time"], "msg": "end_time is in the past (use ?allow_past=true to record a finished event)",
            "type": "value_error"}])

    est = estimate_event(db, _spec(body, body.cluster_id), now)
    ev = ScheduledEvent(
        cluster_id=body.cluster_id, event_name=body.event_name, enabled=body.enabled,
        cancelled=False, start_time=body.start_time, end_time=body.end_time,
        expected_users=body.expected_users, requests_per_user=body.requests_per_user,
        peak_window_seconds=body.peak_window_seconds, peak_fraction=body.peak_fraction,
        min_replicas=body.min_replicas, max_replicas=body.max_replicas,
        status=compute_status(body.enabled, False, body.start_time, body.end_time, now),
        created_at=now, updated_at=now, **_est_values(est, now),
    )
    db.add(ev)
    _commit_or_409(db)
    db.refresh(ev)
    response.headers["Location"] = f"/scheduled-events/{ev.id}"
    return event_to_dict(db, ev, now)


@router.get("")
def list_events(cluster_id: Optional[int] = None, status: Optional[str] = None,
                limit: int = Query(default=100, ge=1, le=500), db: Session = Depends(get_db)):
    if status is not None and status not in ALL_STATUSES:
        raise HTTPException(status_code=422, detail=f"status must be one of {', '.join(ALL_STATUSES)}")
    q = select(ScheduledEvent).order_by(ScheduledEvent.start_time.desc()).limit(limit)
    if cluster_id is not None:
        q = q.where(ScheduledEvent.cluster_id == cluster_id)
    now = _now()
    out = [event_to_dict(db, e, now, full=False) for e in db.scalars(q).all()]
    if status is not None:      # status is derived from the clock, so filter after computing it
        out = [e for e in out if e["status"] == status]
    return out


@router.get("/{event_id}")
def get_event(event_id: int, db: Session = Depends(get_db)):
    return event_to_dict(db, _get_or_404(db, event_id))


@router.patch("/{event_id}", dependencies=[Depends(require_write_key)])
def update_event(event_id: int, patch: EventPatch, allow_past: bool = False, db: Session = Depends(get_db)):
    ev = _get_or_404(db, event_id)
    if ev.cancelled:
        raise HTTPException(status_code=409, detail="Cancelled events cannot be edited")
    merged = {k: getattr(ev, k) for k in ("cluster_id", *EDITABLE)}
    merged["start_time"], merged["end_time"] = _utc(ev.start_time), _utc(ev.end_time)
    merged.update({k: getattr(patch, k) for k in patch.model_fields_set})
    try:
        valid = EventIn.model_validate(merged)
    except ValidationError as exc:
        raise _validation_http_error(exc)

    now = _now()
    if not allow_past and "end_time" in patch.model_fields_set and valid.end_time <= now:
        raise HTTPException(status_code=422, detail=[{"loc": ["body", "end_time"],
                            "msg": "end_time is in the past (use ?allow_past=true)", "type": "value_error"}])

    for k in EDITABLE:
        setattr(ev, k, getattr(valid, k))
    est = estimate_event(db, _spec(valid, ev.cluster_id, ev.id), now)
    for k, v in _est_values(est, now).items():
        setattr(ev, k, v)
    ev.status = compute_status(ev.enabled, ev.cancelled, ev.start_time, ev.end_time, now)
    ev.updated_at = now
    _commit_or_409(db)
    db.refresh(ev)
    return event_to_dict(db, ev, now)


def _set_enabled(db: Session, event_id: int, enabled: bool) -> dict:
    ev = _get_or_404(db, event_id)
    now = _now()
    if ev.cancelled:
        raise HTTPException(status_code=409, detail="Event is cancelled")
    if event_status(ev, now) == COMPLETED:
        raise HTTPException(status_code=409, detail="Event has already completed")
    ev.enabled = enabled
    ev.status = compute_status(ev.enabled, ev.cancelled, ev.start_time, ev.end_time, now)
    ev.updated_at = now
    db.commit()
    db.refresh(ev)
    return event_to_dict(db, ev, now)


@router.post("/{event_id}/enable", dependencies=[Depends(require_write_key)])
def enable_event(event_id: int, db: Session = Depends(get_db)):
    return _set_enabled(db, event_id, True)


@router.post("/{event_id}/disable", dependencies=[Depends(require_write_key)])
def disable_event(event_id: int, db: Session = Depends(get_db)):
    return _set_enabled(db, event_id, False)


@router.post("/{event_id}/cancel", dependencies=[Depends(require_write_key)])
def cancel_event(event_id: int, db: Session = Depends(get_db)):
    ev = _get_or_404(db, event_id)
    now = _now()
    if event_status(ev, now) == COMPLETED:
        raise HTTPException(status_code=409, detail="Event has already completed")
    ev.cancelled = True
    ev.status = CANCELLED
    ev.updated_at = now
    db.commit()
    db.refresh(ev)
    return event_to_dict(db, ev, now)


@router.delete("/{event_id}", status_code=204, dependencies=[Depends(require_write_key)])
def delete_event(event_id: int, db: Session = Depends(get_db)):
    ev = _get_or_404(db, event_id)
    if event_status(ev, _now()) in SCALING_STATUSES:
        raise HTTPException(status_code=409, detail="Event is preparing/active; cancel it first")
    db.delete(ev)     # decisions.event_id is ON DELETE SET NULL, so history is kept
    db.commit()
    return Response(status_code=204)