"""
Decision endpoints. Place at: backend/app/routers/decisions.py
"""

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Cluster, Decision
from ..orchestration.decision import decide_scaling_action
from ..services.cost_service import COST_PER_REPLICA_HOUR

router = APIRouter(prefix="/clusters", tags=["decisions"])

# A decision's cost is assumed to hold until the next decision. If the loop
# was down longer than this, don't bill the gap.
MAX_GAP_SECONDS = 60


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@router.get("/{cluster_id}/decision")
def preview_decision(cluster_id: int, commit: bool = False, db: Session = Depends(get_db)):
    """What would the orchestrator do right now? commit=false (default) is a
    read-only preview; commit=true also logs it to the decisions table."""
    if not db.get(Cluster, cluster_id):
        raise HTTPException(status_code=404, detail="Cluster not found")
    return decide_scaling_action(cluster_id, commit=commit).to_dict()


@router.get("/{cluster_id}/decisions")
def decision_history(cluster_id: int, limit: int = 20, db: Session = Depends(get_db)):
    if not db.get(Cluster, cluster_id):
        raise HTTPException(status_code=404, detail="Cluster not found")
    rows = db.scalars(
        select(Decision).where(Decision.cluster_id == cluster_id)
        .order_by(Decision.ts.desc()).limit(min(limit, 200))
    ).all()
    return [
        {
            "ts": r.ts,
            "source": r.source,
            "mode": r.mode,
            "action": r.action,
            "prev_pods": r.prev_pods,
            "next_pods": r.next_pods,
            "predicted_value": r.predicted_value,
            "confidence": r.confidence,
            "reasoning": r.reasoning,
            "cost_estimate": r.cost_estimate,
            "threshold_pods": r.threshold_pods,
            "threshold_cost_estimate": r.threshold_cost_estimate,
            # scheduled-event integration: what drove the decision, and which event (if any)
            "trigger": r.trigger,
            "event_id": r.event_id,
            "event_target_pods": r.event_target_pods,
            "event_estimated_rate": r.event_estimated_rate,
        }
        for r in rows
    ]


@router.get("/{cluster_id}/cost")
def cost_summary(
    cluster_id: int,
    minutes: int = 30,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    db: Session = Depends(get_db),
):
    """Cumulative simulated cost over a window, per decision mode.

    actual_cost    = what the orchestrator's chosen pod counts cost
    threshold_cost = what the plain reactive threshold rule would have cost
                     for the same decisions (counterfactual)
    Each decision's $/hour is held until the next decision (gaps > 60s capped).
    Pass start/end (ISO, UTC) to isolate one k6 run; otherwise last `minutes`.
    """
    if not db.get(Cluster, cluster_id):
        raise HTTPException(status_code=404, detail="Cluster not found")

    end_ts = _utc(end) if end else datetime.now(timezone.utc)
    start_ts = _utc(start) if start else end_ts - timedelta(minutes=max(1, min(minutes, 1440)))

    rows = db.scalars(
        select(Decision)
        .where(Decision.cluster_id == cluster_id, Decision.ts >= start_ts, Decision.ts <= end_ts)
        .order_by(Decision.ts.asc())
    ).all()

    modes: dict = {}
    triggers: dict = {}   # same costing, grouped by what drove the decision (event / ml / ...)
    skipped = 0
    for i, r in enumerate(rows):
        if r.cost_estimate is None or r.threshold_cost_estimate is None:
            skipped += 1   # rows logged before cost tracking existed
            continue
        nxt = _utc(rows[i + 1].ts) if i + 1 < len(rows) else end_ts
        dt = max(0.0, min((nxt - _utc(r.ts)).total_seconds(), MAX_GAP_SECONDS))
        m = modes.setdefault(
            r.mode or "unknown",
            {"decisions": 0, "seconds": 0.0, "actual_cost": 0.0, "threshold_cost": 0.0, "replica_seconds": 0.0},
        )
        m["decisions"] += 1
        m["seconds"] += dt
        m["actual_cost"] += r.cost_estimate * dt / 3600
        m["threshold_cost"] += r.threshold_cost_estimate * dt / 3600
        m["replica_seconds"] += (r.next_pods or 0) * dt

        t = triggers.setdefault(
            r.trigger or "unknown",
            {"decisions": 0, "seconds": 0.0, "actual_cost": 0.0, "threshold_cost": 0.0, "replica_seconds": 0.0},
        )
        t["decisions"] += 1
        t["seconds"] += dt
        t["actual_cost"] += r.cost_estimate * dt / 3600
        t["threshold_cost"] += r.threshold_cost_estimate * dt / 3600
        t["replica_seconds"] += (r.next_pods or 0) * dt

    def finish(m: dict) -> dict:
        diff = m["threshold_cost"] - m["actual_cost"]
        return {
            "decisions": m["decisions"],
            "seconds": round(m["seconds"], 1),
            "actual_cost": round(m["actual_cost"], 6),
            "threshold_cost": round(m["threshold_cost"], 6),
            "difference": round(diff, 6),   # >0 = cheaper than threshold
            "difference_pct": round(100 * diff / m["threshold_cost"], 1) if m["threshold_cost"] else None,
            "avg_replicas": round(m["replica_seconds"] / m["seconds"], 2) if m["seconds"] else None,
        }

    total = {"decisions": 0, "seconds": 0.0, "actual_cost": 0.0, "threshold_cost": 0.0, "replica_seconds": 0.0}
    for m in modes.values():
        for k in total:
            total[k] += m[k]

    return {
        "cluster_id": cluster_id,
        "window_start": start_ts,
        "window_end": end_ts,
        "rate_per_replica_hour": COST_PER_REPLICA_HOUR,
        "rows_skipped_no_cost": skipped,
        "total": finish(total),
        "by_mode": {k: finish(v) for k, v in modes.items()},
        # Simulated replica-hour cost of the decisions in each trigger class. "event" =
        # decisions where a scheduled-event floor was binding (the pre-scaling premium);
        # it is not an actual cloud bill.
        "by_trigger": {k: finish(v) for k, v in triggers.items()},
    }