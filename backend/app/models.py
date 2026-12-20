from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base


class Cluster(Base):
    __tablename__ = "clusters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="unknown")
    region: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Metric(Base):
    __tablename__ = "metrics"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    cluster_id: Mapped[int] = mapped_column(ForeignKey("clusters.id", ondelete="CASCADE"), nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cpu_percent: Mapped[float | None] = mapped_column(Float)
    memory_percent: Mapped[float | None] = mapped_column(Float)
    request_rate: Mapped[float | None] = mapped_column(Float)
    latency_ms: Mapped[float | None] = mapped_column(Float)
    pod_count: Mapped[int | None] = mapped_column(Integer)
    node_count: Mapped[int | None] = mapped_column(Integer)


class Decision(Base):
    __tablename__ = "decisions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    cluster_id: Mapped[int | None] = mapped_column(ForeignKey("clusters.id", ondelete="SET NULL"))
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    action: Mapped[str] = mapped_column(String, nullable=False)
    prev_pods: Mapped[int | None] = mapped_column(Integer)
    next_pods: Mapped[int | None] = mapped_column(Integer)
    predicted_value: Mapped[float | None] = mapped_column(Float)
    confidence: Mapped[float | None] = mapped_column(Float)
    reasoning: Mapped[str | None] = mapped_column(Text)
    cost_estimate: Mapped[float | None] = mapped_column(Float)
    mode: Mapped[str | None] = mapped_column(String)
    threshold_pods: Mapped[int | None] = mapped_column(Integer)
    threshold_cost_estimate: Mapped[float | None] = mapped_column(Float)
    # Scheduled-event integration (db/migrations/2026_10_23_scheduled_events.sql).
    # `source` stays limited to 'threshold' | 'ml' by its CHECK constraint; `trigger`
    # is the authoritative "what drove this decision" label.
    trigger: Mapped[str | None] = mapped_column(String)   # event | ml | controller | fallback
    event_id: Mapped[int | None] = mapped_column(ForeignKey("scheduled_events.id", ondelete="SET NULL"))
    event_target_pods: Mapped[int | None] = mapped_column(Integer)
    event_estimated_rate: Mapped[float | None] = mapped_column(Float)


class Prediction(Base):
    __tablename__ = "predictions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    cluster_id: Mapped[int] = mapped_column(ForeignKey("clusters.id", ondelete="CASCADE"), nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    forecast_origin_ts: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True
    )
    horizon_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    predicted_request_rate: Mapped[float | None] = mapped_column(Float)
    actual_request_rate: Mapped[float | None] = mapped_column(Float)


# BIGSERIAL on PostgreSQL; plain INTEGER on SQLite so the unit tests get autoincrement ids.
_BigId = BigInteger().with_variant(Integer, "sqlite")
_Json = JSON().with_variant(JSONB, "postgresql")


class ScheduledEvent(Base):
    """A planned, predictable traffic spike (registration opening, result day, sale...).

    Operator-editable columns come first. The `status` and `est_*` columns are written
    by the event scheduler / API only: `status` is a cached copy of the lifecycle state
    (the authoritative value is always recomputed from the clock), and `est_*` hold the
    most recent demand estimate so the 15-second decision loop only needs one cheap read.
    """

    __tablename__ = "scheduled_events"

    id: Mapped[int] = mapped_column(_BigId, primary_key=True)
    cluster_id: Mapped[int] = mapped_column(ForeignKey("clusters.id", ondelete="CASCADE"), nullable=False)
    event_name: Mapped[str] = mapped_column(String, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    cancelled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expected_users: Mapped[int | None] = mapped_column(Integer)
    requests_per_user: Mapped[float | None] = mapped_column(Float)
    peak_window_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    peak_fraction: Mapped[float] = mapped_column(Float, nullable=False, default=0.2)
    min_replicas: Mapped[int | None] = mapped_column(Integer)
    max_replicas: Mapped[int | None] = mapped_column(Integer)

    # --- written by the scheduler / API, never by the operator form ---
    status: Mapped[str] = mapped_column(String, nullable=False, default="scheduled")
    est_method: Mapped[str | None] = mapped_column(String)          # historical | operator_assumptions | fallback
    est_peak_rate: Mapped[float | None] = mapped_column(Float)      # req/s, average over the peak window
    est_required_replicas: Mapped[int | None] = mapped_column(Integer)   # before min/max/safety bounds
    est_target_replicas: Mapped[int | None] = mapped_column(Integer)     # after bounds; NULL = no event floor
    est_details: Mapped[dict | None] = mapped_column(_Json)
    estimated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)   # operator edits only


Index(
    "uq_scheduled_events_cluster_name_start",
    ScheduledEvent.cluster_id, func.lower(ScheduledEvent.event_name), ScheduledEvent.start_time,
    unique=True,
)