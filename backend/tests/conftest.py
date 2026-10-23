"""
Shared test setup.

Default: a throw-away SQLite file, tables created from the SQLAlchemy models.
Optional: TEST_DATABASE_URL=postgresql+psycopg://... runs the same tests against
PostgreSQL. In that case the REAL schema (db/schema.sql + db/migrations/*) must already
be applied; tables are emptied between tests instead of being dropped.

No Kubernetes, Prometheus, Docker or the XGBoost model is needed for any test here.
"""

import os
import tempfile
from datetime import datetime, timedelta, timezone

import pytest

_TMP = tempfile.mkdtemp(prefix="orch-tests-")
_PG = os.getenv("TEST_DATABASE_URL", "").strip()
os.environ["DATABASE_URL"] = _PG or f"sqlite:///{_TMP}/test.db"      # must be set BEFORE importing app.*
os.environ.setdefault("ACTUATE", "false")
os.environ.pop("EVENTS_API_KEY", None)

from sqlalchemy import BigInteger, delete  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402


@compiles(BigInteger, "sqlite")
def _sqlite_bigint_as_integer(type_, compiler, **kw):
    """SQLite only auto-increments `INTEGER PRIMARY KEY`; the production models use BIGINT
    (BIGSERIAL on PostgreSQL). Test-only shim - the models themselves are untouched."""
    return "INTEGER"


from app import models  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_db():
    if not _PG:
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
    else:
        with SessionLocal() as db:
            for table in (models.Decision, models.Prediction, models.Metric, models.ScheduledEvent, models.Cluster):
                db.execute(delete(table))
            db.commit()
    yield


@pytest.fixture
def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture
def cluster():
    with SessionLocal() as db:
        c = models.Cluster(name="cluster-b", status="healthy", created_at=datetime.now(timezone.utc))
        db.add(c)
        db.commit()
        db.refresh(c)
        return c.id


@pytest.fixture
def make_event(cluster, now):
    """Insert an event directly (bypassing the API). Offsets are seconds from `now`."""
    def _make(name="Registration", start=3600, end=7200, **kw):
        values = dict(
            cluster_id=cluster, event_name=name, enabled=True, cancelled=False,
            start_time=now + timedelta(seconds=start), end_time=now + timedelta(seconds=end),
            expected_users=500, requests_per_user=4.0, peak_window_seconds=60, peak_fraction=0.2,
            status="scheduled", created_at=now, updated_at=now,
        )
        values.update(kw)
        with SessionLocal() as db:
            ev = models.ScheduledEvent(**values)
            db.add(ev)
            db.commit()
            db.refresh(ev)
            return ev.id
    return _make


@pytest.fixture
def seed_metrics(cluster):
    """seed_metrics(start_dt, rates, step=15) -> writes one metrics row per rate (None = NULL)."""
    def _seed(start, rates, step=15):
        with SessionLocal() as db:
            for i, r in enumerate(rates):
                db.add(models.Metric(cluster_id=cluster, ts=start + timedelta(seconds=i * step), request_rate=r))
            db.commit()
    return _seed