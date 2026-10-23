"""Pure calculation tests - no database, no network."""

import math

import pytest

from app.services import event_config as cfg
from app.services import event_estimator as est


# ---- lambda_peak = U*R*F/T --------------------------------------------------

def test_prompt_example_peak_rate():
    # 500 users, 4 req/user, 20 % in a 60 s window -> 6.67 req/s
    assert est.peak_rate_from_assumptions(500, 4, 0.20, 60) == pytest.approx(6.6667, abs=1e-3)


@pytest.mark.parametrize("args", [(-1, 4, 0.2, 60), (500, -4, 0.2, 60), (500, 4, 0.0, 60),
                                  (500, 4, 1.5, 60), (500, 4, 0.2, 0), (500, 4, 0.2, -5)])
def test_peak_rate_rejects_invalid(args):
    with pytest.raises(ValueError):
        est.peak_rate_from_assumptions(*args)


def test_peak_rate_boundaries():
    assert est.peak_rate_from_assumptions(0, 4, 0.2, 60) == 0.0          # zero users is valid
    assert est.peak_rate_from_assumptions(600, 1, 1.0, 60) == pytest.approx(10.0)   # F = 1 allowed


# ---- N = ceil(lambda/C * (1+H)) --------------------------------------------

def test_prompt_example_replicas():
    # 6.67 / 4 * 1.30 = 2.17 -> 3
    assert est.required_replicas(6.6667, 4.0, 0.30) == 3


def test_ceiling_is_a_real_ceiling():
    assert est.required_replicas(4.0, 4.0, 0.0) == 1        # exactly 1.0 -> 1, not 2
    assert est.required_replicas(4.01, 4.0, 0.0) == 2
    assert est.required_replicas(0.0, 4.0, 0.3) == 0


def test_ceiling_ignores_floating_point_noise():
    # 0.1*3 = 0.30000000000000004 in binary floating point; must not become 2 replicas
    assert est.required_replicas(0.3, 0.1, 0.0) == 3
    assert est.required_replicas(12.0, 4.0, 0.0) == 3


@pytest.mark.parametrize("rate,cap,head", [(5, 0, 0.3), (5, -1, 0.3), (5, float("nan"), 0.3),
                                           (5, 4, -0.1), (-1, 4, 0.3), (float("inf"), 4, 0.3)])
def test_replicas_reject_invalid(rate, cap, head):
    with pytest.raises(ValueError):
        est.required_replicas(rate, cap, head)


# ---- replica bounds ---------------------------------------------------------

def test_bounds_min_floor_and_project_minimum():
    assert est.apply_bounds(0, None, None) == (cfg.MIN_REPLICAS, None)      # never below MIN_REPLICAS
    assert est.apply_bounds(1, 5, None) == (5, None)                        # event min_replicas wins


def test_bounds_event_max_caps():
    target, why = est.apply_bounds(9, None, 4)
    assert (target, why) == (4, "event_max_replicas")


def test_bounds_project_max_caps():
    target, why = est.apply_bounds(99, None, None)
    assert target == cfg.MAX_REPLICAS and why == "MAX_REPLICAS"


def test_bounds_live_cap(monkeypatch):
    monkeypatch.setenv("ACTUATE", "true")
    monkeypatch.setenv("ACTUATE_MAX_REPLICAS", "6")
    assert est.apply_bounds(9, None, None) == (6, "ACTUATE_MAX_REPLICAS")


# ---- peak window average ----------------------------------------------------

def test_peak_window_average_basic():
    samples = [(t * 15.0, r) for t, r in enumerate([1, 1, 1, 10, 12, 8, 1, 1, 1])]
    # 60 s window = 4 samples; best 4-sample mean is (10+12+8+1)/4 = 7.75 or (1+10+12+8)/4 = 7.75
    assert est.peak_window_average(samples, 60, 15) == pytest.approx(7.75)


def test_peak_window_average_empty_and_sparse():
    assert est.peak_window_average([], 60, 15) is None
    assert est.peak_window_average([(0.0, 50.0)], 60, 15) is None       # one sample cannot fill a 60 s window


def test_null_samples_are_unknown_not_zero():
    # NULL rows are removed by the caller; the gap must not drag the average down toward 0
    samples = [(0.0, 8.0), (15.0, 8.0), (60.0, 8.0), (75.0, 8.0)]       # 30..60 s missing
    assert est.peak_window_average(samples, 60, 15) == pytest.approx(8.0)


# ---- estimate_event without a database -------------------------------------

def _spec(**kw):
    from datetime import datetime, timedelta, timezone
    base = datetime.now(timezone.utc) + timedelta(hours=1)
    d = dict(cluster_id=1, event_name="E", start_time=base, end_time=base + timedelta(hours=1),
             expected_users=500, requests_per_user=4.0, peak_window_seconds=60, peak_fraction=0.2)
    d.update(kw)
    return est.EventSpec(**d)


def test_estimate_from_operator_assumptions():
    e = est.estimate_event(None, _spec())
    assert e.method == est.METHOD_ASSUMPTIONS
    assert e.peak_rate == pytest.approx(6.6667, abs=1e-3)
    assert e.required_replicas == math.ceil(6.6667 / cfg.EVENT_SAFE_REQ_PER_REPLICA * (1 + cfg.EVENT_CAPACITY_HEADROOM))
    assert e.target_replicas == max(e.required_replicas, cfg.MIN_REPLICAS)
    assert "estimate" in e.label.lower()


def test_estimate_fallback_when_nothing_known():
    e = est.estimate_event(None, _spec(expected_users=None, requests_per_user=None))
    assert e.method == est.METHOD_FALLBACK
    assert e.peak_rate is None and e.target_replicas is None
    assert any("uncertainty" in w for w in e.warnings)


def test_fallback_still_honours_explicit_min_replicas():
    e = est.estimate_event(None, _spec(expected_users=None, requests_per_user=None, min_replicas=4))
    assert e.method == est.METHOD_FALLBACK and e.target_replicas == 4


def test_estimate_reports_cap_warning():
    e = est.estimate_event(None, _spec(expected_users=100_000, requests_per_user=10), )
    assert e.target_replicas == cfg.MAX_REPLICAS and e.capped_by == "MAX_REPLICAS"
    assert any("capped" in w for w in e.warnings)