"""Scheduler tick, the decision-layer lookup and decide_scaling_action() with a real (test) database."""

import logging
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.database import SessionLocal
from app.models import Decision, Metric, ScheduledEvent
from app.orchestration import decision as dec
from app.orchestration import event_scheduler as sched
from app.services import event_config as cfg
from app.services import event_lifecycle as lc

pytestmark = pytest.mark.db


def get(event_id):
    with SessionLocal() as db:
        return db.get(ScheduledEvent, event_id)


# ---- tick: lifecycle + estimate -------------------------------------------

def test_tick_moves_scheduled_to_preparing_and_stores_estimate(make_event, now):
    eid = make_event(start=300, end=3900)                 # starts in 5 min < 10 min lead
    r = sched.tick(now)
    assert (eid, "scheduled", "preparing") in r.transitions and eid in r.estimated
    ev = get(eid)
    assert ev.status == "preparing" and ev.est_method == "operator_assumptions"
    assert ev.est_peak_rate == pytest.approx(6.6667, abs=1e-3) and ev.est_target_replicas == 3


def test_tick_leaves_far_future_event_alone(make_event, now):
    eid = make_event(start=cfg.EVENT_PREPARATION_LEAD_SECONDS + 3600, end=cfg.EVENT_PREPARATION_LEAD_SECONDS + 7200)
    r = sched.tick(now)
    assert r.transitions == [] and r.estimated == []
    assert get(eid).status == "scheduled"


def test_repeated_ticks_do_not_repeat_work(make_event, now):
    make_event(start=300, end=3900)
    first = sched.tick(now)
    second = sched.tick(now + timedelta(seconds=15))     # next cycle, estimate still fresh
    third = sched.tick(now + timedelta(seconds=30))
    assert len(first.estimated) == 1
    assert second.transitions == [] and second.estimated == []
    assert third.transitions == [] and third.estimated == []


def test_estimate_refreshes_only_after_the_reestimate_interval(make_event, now):
    eid = make_event(start=300, end=3900)
    sched.tick(now)
    again = sched.tick(now + timedelta(seconds=cfg.EVENT_REESTIMATE_SECONDS + 1))
    assert eid in again.estimated


def test_full_lifecycle_through_the_clock(make_event, now):
    eid = make_event(start=1000, end=2000)
    seen = []
    for t in (0, 500, 1500, 2500):                       # scheduled -> preparing -> active -> completed
        r = sched.tick(now + timedelta(seconds=t))
        seen += [new for (i, old, new) in r.transitions if i == eid]
    assert seen == ["preparing", "active", "completed"]
    assert get(eid).status == "completed"


def test_missed_intervals_catch_up_in_one_tick(make_event, now):
    eid = make_event(start=-600, end=3000)               # loop was down; event already running
    r = sched.tick(now)
    assert (eid, "scheduled", "active") in r.transitions
    assert get(eid).est_target_replicas == 3


def test_tick_ignores_disabled_and_cancelled(make_event, now):
    a = make_event(name="disabled", start=300, end=3900, enabled=False, status="disabled")
    b = make_event(name="cancelled", start=300, end=3900, cancelled=True, status="cancelled")
    r = sched.tick(now)
    assert a not in r.estimated and b not in r.estimated
    assert get(a).est_method is None and get(b).est_method is None


def test_concurrent_edit_is_not_overwritten(make_event, now, monkeypatch):
    eid = make_event(start=300, end=3900)
    real = sched.estimate_event

    def edit_then_estimate(db, spec, n):
        with SessionLocal() as other:                    # operator edits while the tick is estimating
            ev = other.get(ScheduledEvent, eid)
            ev.updated_at = now + timedelta(seconds=1)
            other.commit()
        return real(db, spec, n)

    monkeypatch.setattr(sched, "estimate_event", edit_then_estimate)
    r = sched.tick(now)
    assert any(i == eid for i, _ in r.skipped) and get(eid).est_method is None


def test_one_failing_event_does_not_stop_the_others(make_event, now, monkeypatch):
    bad = make_event(name="bad", start=300, end=3900)
    good = make_event(name="good", start=300, end=3900)
    real = sched.estimate_event

    def flaky(db, spec, n):
        if spec.event_id == bad:
            raise RuntimeError("boom")
        return real(db, spec, n)

    monkeypatch.setattr(sched, "estimate_event", flaky)
    r = sched.tick(now)
    assert [i for i, _ in r.errors] == [bad] and good in r.estimated


def test_maybe_tick_is_rate_limited_and_never_raises(monkeypatch):
    calls = []
    monkeypatch.setattr(sched, "tick", lambda: calls.append(1) or sched.TickResult())
    monkeypatch.setattr(sched, "_last_tick_monotonic", None)
    sched.maybe_tick(); sched.maybe_tick(); sched.maybe_tick()
    assert len(calls) == 1
    monkeypatch.setattr(sched, "_last_tick_monotonic", None)
    monkeypatch.setattr(sched, "tick", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    assert sched.maybe_tick() is None


# ---- get_event_demand ------------------------------------------------------

def stored(make_event, **kw):
    kw.setdefault("est_method", "operator_assumptions")
    kw.setdefault("est_peak_rate", 6.67)
    kw.setdefault("est_target_replicas", 3)
    return make_event(**kw)


def demand(cluster, now):
    with SessionLocal() as db:
        return lc.get_event_demand(db, cluster, now)


def test_demand_none_when_no_events(cluster, now):
    assert demand(cluster, now) is None


def test_demand_only_in_preparing_or_active(cluster, make_event, now):
    stored(make_event, name="far", start=cfg.EVENT_PREPARATION_LEAD_SECONDS + 1000, end=99999)
    stored(make_event, name="done", start=-9000, end=-100)
    assert demand(cluster, now) is None
    stored(make_event, name="soon", start=200, end=5000)
    assert demand(cluster, now).name == "soon" and demand(cluster, now).status == "preparing"


def test_demand_ignores_disabled_cancelled_and_unestimated(cluster, make_event, now):
    stored(make_event, name="d", start=-10, end=5000, enabled=False)
    stored(make_event, name="c", start=-10, end=5000, cancelled=True)
    make_event(name="no-estimate", start=-10, end=5000)
    assert demand(cluster, now) is None


def test_overlapping_events_highest_target_wins(cluster, make_event, now):
    stored(make_event, name="small", start=-10, end=5000, est_target_replicas=3)
    big = stored(make_event, name="big", start=-10, end=5000, est_target_replicas=7)
    dm = demand(cluster, now)
    assert dm.event_id == big and dm.target_replicas == 7 and dm.n_events == 2


def test_event_scaling_master_switch(cluster, make_event, now, monkeypatch):
    stored(make_event, start=-10, end=5000)
    monkeypatch.setattr(cfg, "EVENT_SCALING_ENABLED", False)
    assert demand(cluster, now) is None


def test_demand_ends_with_the_event(cluster, make_event, now):
    stored(make_event, start=-10, end=100)
    assert demand(cluster, now) is not None
    assert demand(cluster, now + timedelta(seconds=101)) is None          # floor removed after end_time


# ---- decide_scaling_action (DB wrapper) -----------------------------------

@pytest.fixture
def fresh_metrics(cluster, now):
    with SessionLocal() as db:
        for i in range(10):
            db.add(Metric(cluster_id=cluster, ts=now - timedelta(seconds=15 * (9 - i)), request_rate=2.0))
        db.commit()


@pytest.fixture(autouse=True)
def _no_model(monkeypatch):
    """Keep these tests independent of the XGBoost model file."""
    import sys, types
    stub = types.ModuleType("app.ml.predictor")
    stub.FETCH_ROWS = 10
    class InsufficientDataError(Exception): ...
    stub.InsufficientDataError = InsufficientDataError
    stub.predict_request_rate = lambda rows: (_ for _ in ()).throw(InsufficientDataError())
    monkeypatch.setitem(sys.modules, "app.ml.predictor", stub)


def test_no_event_leaves_decisions_unchanged(cluster, fresh_metrics):
    d = dec.decide_scaling_action(cluster, commit=True, current_replicas=2)
    assert d.action == "hold" and d.event_id is None
    with SessionLocal() as db:
        row = db.scalars(select(Decision)).one()
    assert row.event_id is None and row.trigger in ("fallback", "controller")


def test_event_decision_is_logged_with_its_source(cluster, fresh_metrics, make_event):
    eid = stored(make_event, start=-10, end=5000, est_target_replicas=6, est_peak_rate=11.0)
    d = dec.decide_scaling_action(cluster, commit=True, current_replicas=2)
    assert d.next_replicas == 4 and d.trigger == "event"
    with SessionLocal() as db:
        row = db.scalars(select(Decision)).one()
    assert (row.trigger, row.event_id, row.event_target_pods, row.event_estimated_rate) == ("event", eid, 6, 11.0)
    assert row.source == "threshold" and row.next_pods == 4 and "Scheduled event" in row.reasoning


def test_preview_does_not_write(cluster, fresh_metrics, make_event):
    stored(make_event, start=-10, end=5000, est_target_replicas=6)
    d = dec.decide_scaling_action(cluster, commit=False, current_replicas=2)
    assert d.trigger == "event"
    with SessionLocal() as db:
        assert db.scalars(select(Decision)).all() == []


def test_actuator_failure_and_recovery_reconciles(cluster, fresh_metrics, make_event):
    """Kubernetes is the source of truth: if applying 2->4 failed, the next cycle still sees
    2 replicas and asks for the same step again; once it worked, it continues to 6 and then holds."""
    stored(make_event, start=-10, end=5000, est_target_replicas=6)
    k8s = 2
    c1 = dec.decide_scaling_action(cluster, commit=True, current_replicas=k8s)
    assert c1.next_replicas == 4                       # ... actuator FAILS: k8s stays at 2
    c2 = dec.decide_scaling_action(cluster, commit=True, current_replicas=k8s)
    assert c2.next_replicas == 4                       # same request, no drift, no double-count
    k8s = 4                                            # actuator recovers
    assert dec.decide_scaling_action(cluster, commit=True, current_replicas=k8s).next_replicas == 6
    k8s = 6
    assert dec.decide_scaling_action(cluster, commit=True, current_replicas=k8s).action == "hold"


def test_event_after_end_is_removed_without_forcing_replicas_down(cluster, fresh_metrics, make_event, now):
    stored(make_event, start=-3000, end=-5, est_target_replicas=6)     # already ended
    d = dec.decide_scaling_action(cluster, commit=False, current_replicas=6)
    assert d.event_id is None and d.trigger != "event"
    assert d.next_replicas >= 6 - dec.MAX_STEP_DOWN                    # normal, gradual logic only


def test_event_lookup_failure_degrades_to_normal_behaviour(cluster, fresh_metrics, monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("table missing")
    monkeypatch.setattr(lc, "get_event_demand", boom)
    with caplog.at_level(logging.WARNING, logger="orchestrator.events"):
        d = dec.decide_scaling_action(cluster, commit=False, current_replicas=2)
    assert d.action == "hold" and d.event_id is None
    assert any("event lookup skipped" in r.message for r in caplog.records)