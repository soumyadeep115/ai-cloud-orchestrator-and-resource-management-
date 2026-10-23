"""HTTP-level tests: validation, persistence, status codes, estimates, optional API key."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import event_config as cfg

pytestmark = pytest.mark.db


@pytest.fixture
def client():
    return TestClient(app)


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


@pytest.fixture
def body(cluster, now):
    return {
        "cluster_id": cluster, "event_name": "College Registration",
        "start_time": iso(now + timedelta(hours=1)), "end_time": iso(now + timedelta(hours=2)),
        "expected_users": 500, "requests_per_user": 4, "peak_window_seconds": 60, "peak_fraction": 0.2,
    }


def create(client, body, **params):
    return client.post("/scheduled-events", json=body, params=params)


# ---- create / read ---------------------------------------------------------

def test_create_returns_201_with_estimate_and_location(client, body):
    r = create(client, body)
    assert r.status_code == 201, r.text
    j = r.json()
    assert r.headers["location"] == f"/scheduled-events/{j['id']}"
    assert j["status"] == "scheduled" and j["enabled"] is True
    e = j["estimate"]
    assert e["method"] == "operator_assumptions" and "estimate" in e["label"].lower()
    assert e["peak_rate_rps"] == pytest.approx(6.6667, abs=1e-3)
    assert e["required_replicas"] == 3 and e["target_replicas"] == 3 and e["capped_by"] is None
    assert e["peak_rate_basis"].startswith("average over the peak window")
    assert j["scaling_applies"] is False                  # not preparing yet


def test_event_inside_lead_time_is_preparing_and_scales(client, body, now):
    body["start_time"] = iso(now + timedelta(seconds=120))
    j = create(client, body).json()
    assert j["status"] == "preparing" and j["scaling_applies"] is True


def test_get_list_and_filters(client, body, cluster, now):
    a = create(client, body).json()
    body2 = {**body, "event_name": "Result Day", "start_time": iso(now + timedelta(days=2)),
             "end_time": iso(now + timedelta(days=2, hours=1))}
    create(client, body2)
    got = client.get(f"/scheduled-events/{a['id']}").json()
    assert got["event_name"] == "College Registration" and "live" in got and "overlaps" in got
    assert len(client.get("/scheduled-events", params={"cluster_id": cluster}).json()) == 2
    assert len(client.get("/scheduled-events", params={"status": "scheduled"}).json()) == 2
    assert client.get("/scheduled-events", params={"status": "active"}).json() == []
    assert client.get("/scheduled-events", params={"status": "nonsense"}).status_code == 422
    assert client.get("/scheduled-events/99999").status_code == 404


# ---- validation ------------------------------------------------------------

@pytest.mark.parametrize("patch,fragment", [
    ({"expected_users": -1}, "expected_users"),
    ({"requests_per_user": -0.5}, "requests_per_user"),
    ({"peak_fraction": 0}, "peak_fraction"),
    ({"peak_fraction": 1.5}, "peak_fraction"),
    ({"peak_window_seconds": 0}, "peak_window_seconds"),
    ({"min_replicas": 0}, "min_replicas"),
    ({"max_replicas": 999}, "max_replicas"),
    ({"event_name": "   "}, "event_name"),
    ({"expected_users": None}, "together"),
    ({"unknown_field": 1}, "unknown_field"),
])
def test_invalid_values_are_rejected(client, body, patch, fragment):
    r = create(client, {**body, **patch})
    assert r.status_code == 422
    assert fragment in r.text


def test_end_before_start_is_rejected(client, body, now):
    body["end_time"] = iso(now + timedelta(minutes=30))
    r = create(client, body)
    assert r.status_code == 422 and "end_time must be after start_time" in r.text


def test_naive_timestamp_is_rejected(client, body):
    body["start_time"] = "2026-12-01T10:00:00"
    r = create(client, body)
    assert r.status_code == 422 and "timezone" in r.text


def test_min_greater_than_max_is_rejected(client, body):
    r = create(client, {**body, "min_replicas": 6, "max_replicas": 4})
    assert r.status_code == 422 and "min_replicas cannot exceed max_replicas" in r.text


def test_peak_window_longer_than_event_is_rejected(client, body, now):
    body["end_time"] = iso(now + timedelta(hours=1, seconds=30))
    assert create(client, body).status_code == 422


def test_past_event_needs_allow_past(client, body, now):
    body["start_time"], body["end_time"] = iso(now - timedelta(hours=2)), iso(now - timedelta(hours=1))
    assert create(client, body).status_code == 422
    assert create(client, body, allow_past="true").status_code == 201


def test_unknown_cluster_is_404(client, body):
    assert create(client, {**body, "cluster_id": 424242}).status_code == 404


def test_duplicate_event_is_409(client, body):
    assert create(client, body).status_code == 201
    r = create(client, {**body, "event_name": body["event_name"].upper()})    # same name, any case
    assert r.status_code == 409


# ---- estimates ---------------------------------------------------------------

def test_fallback_when_no_assumptions(client, body):
    body.pop("expected_users"); body.pop("requests_per_user")
    j = create(client, body).json()
    assert j["estimate"]["method"] == "fallback" and j["estimate"]["target_replicas"] is None
    assert any("uncertainty" in w for w in j["estimate"]["warnings"])
    assert j["scaling_applies"] is False


def test_cap_is_reported(client, body):
    j = create(client, {**body, "expected_users": 100000, "requests_per_user": 10}).json()
    assert j["estimate"]["target_replicas"] == cfg.MAX_REPLICAS and j["estimate"]["capped_by"] == "MAX_REPLICAS"


def test_event_max_and_min_replicas(client, body):
    capped = create(client, {**body, "expected_users": 100000, "requests_per_user": 10, "max_replicas": 5}).json()
    assert capped["estimate"]["target_replicas"] == 5 and capped["estimate"]["capped_by"] == "event_max_replicas"
    floor = create(client, {**body, "event_name": "floor", "min_replicas": 6}).json()
    assert floor["estimate"]["target_replicas"] == 6


def test_historical_estimate_uses_measured_traffic_not_assumptions(client, body, now, seed_metrics):
    """An earlier instance of the same event has measured traffic; it outranks the operator's guess."""
    past_start = now - timedelta(days=7)
    seed_metrics(past_start, [1.0] * 8 + [20.0] * 8 + [1.0] * 8)        # 24 rows x 15 s, peak ~20 req/s
    past = {**body, "start_time": iso(past_start), "end_time": iso(past_start + timedelta(seconds=24 * 15))}
    assert create(client, past, allow_past="true").status_code == 201
    j = create(client, body).json()
    e = j["estimate"]
    assert e["method"] == "historical" and "Measured" in e["label"]
    assert e["peak_rate_rps"] == pytest.approx(20.0, rel=0.01)
    assert e["required_replicas"] == 7                                  # ceil(20/4*1.3 = 6.5)
    assert e["details"]["historical"]["instances_used"][0]["samples"] == 24
    assert e["details"]["operator_assumptions"]["peak_rate_rps"] == pytest.approx(6.6667, abs=1e-3)


def test_history_with_too_few_samples_falls_back_to_assumptions(client, body, now, seed_metrics):
    past_start = now - timedelta(days=7)
    seed_metrics(past_start, [50.0] * 5)                                # only 5 samples
    past = {**body, "start_time": iso(past_start), "end_time": iso(past_start + timedelta(seconds=75))}
    create(client, past, allow_past="true")
    e = create(client, body).json()["estimate"]
    assert e["method"] == "operator_assumptions"
    assert any("no usable earlier instance" in w for w in e["warnings"])


def test_null_rows_in_history_are_not_treated_as_zero(client, body, now, seed_metrics):
    past_start = now - timedelta(days=7)
    seed_metrics(past_start, [10.0] * 10 + [None] * 6 + [10.0] * 10)    # a polling gap in the middle
    past = {**body, "start_time": iso(past_start), "end_time": iso(past_start + timedelta(seconds=26 * 15))}
    create(client, past, allow_past="true")
    e = create(client, body).json()["estimate"]
    assert e["method"] == "historical" and e["peak_rate_rps"] == pytest.approx(10.0)


def test_history_never_uses_the_future(client, body, now, seed_metrics):
    """A *later* instance of the same event must not inform an earlier one (no leakage)."""
    later_start = now + timedelta(days=3)
    seed_metrics(later_start, [99.0] * 24)
    later = {**body, "start_time": iso(later_start), "end_time": iso(later_start + timedelta(seconds=360))}
    create(client, later)
    e = create(client, body).json()["estimate"]               # starts earlier than 'later'
    assert e["method"] == "operator_assumptions"


# ---- update / enable / disable / cancel / delete ---------------------------

def test_patch_recomputes_estimate_and_validates(client, body):
    j = create(client, body).json()
    r = client.patch(f"/scheduled-events/{j['id']}", json={"expected_users": 5000})
    assert r.status_code == 200 and r.json()["estimate"]["peak_rate_rps"] == pytest.approx(66.6667, abs=1e-3)
    assert r.json()["estimate"]["target_replicas"] == 10 or r.json()["estimate"]["capped_by"]
    bad = client.patch(f"/scheduled-events/{j['id']}", json={"peak_fraction": 2})
    assert bad.status_code == 422
    assert client.patch(f"/scheduled-events/{j['id']}", json={"cluster_id": 2}).status_code == 422
    clear = client.patch(f"/scheduled-events/{j['id']}", json={"expected_users": None, "requests_per_user": None})
    assert clear.json()["estimate"]["method"] == "fallback"


def test_patch_cross_field_validation(client, body, now):
    j = create(client, body).json()
    r = client.patch(f"/scheduled-events/{j['id']}", json={"end_time": iso(now + timedelta(minutes=10))})
    assert r.status_code == 422 and "end_time must be after start_time" in r.text


def test_enable_disable_cycle(client, body, now):
    body["start_time"] = iso(now + timedelta(seconds=60))
    j = create(client, body).json()
    assert j["status"] == "preparing"
    off = client.post(f"/scheduled-events/{j['id']}/disable").json()
    assert off["status"] == "disabled" and off["enabled"] is False and off["scaling_applies"] is False
    on = client.post(f"/scheduled-events/{j['id']}/enable").json()
    assert on["status"] == "preparing" and on["scaling_applies"] is True


def test_cancel_is_soft_and_terminal(client, body):
    j = create(client, body).json()
    c = client.post(f"/scheduled-events/{j['id']}/cancel").json()
    assert c["status"] == "cancelled" and c["scaling_applies"] is False
    assert client.get(f"/scheduled-events/{j['id']}").status_code == 200          # kept for history
    assert client.patch(f"/scheduled-events/{j['id']}", json={"event_name": "x"}).status_code == 409
    assert client.post(f"/scheduled-events/{j['id']}/enable").status_code == 409


def test_completed_event_cannot_be_toggled(client, body, now):
    past = {**body, "start_time": iso(now - timedelta(hours=2)), "end_time": iso(now - timedelta(hours=1))}
    j = create(client, past, allow_past="true").json()
    assert j["status"] == "completed"
    assert client.post(f"/scheduled-events/{j['id']}/disable").status_code == 409
    assert client.post(f"/scheduled-events/{j['id']}/cancel").status_code == 409


def test_delete_rules(client, body, now):
    future = create(client, body).json()
    assert client.delete(f"/scheduled-events/{future['id']}").status_code == 204
    assert client.get(f"/scheduled-events/{future['id']}").status_code == 404
    active = create(client, {**body, "event_name": "now", "start_time": iso(now - timedelta(minutes=1))}).json()
    assert active["status"] == "active"
    assert client.delete(f"/scheduled-events/{active['id']}").status_code == 409     # cancel first
    client.post(f"/scheduled-events/{active['id']}/cancel")
    assert client.delete(f"/scheduled-events/{active['id']}").status_code == 204
    assert client.delete("/scheduled-events/424242").status_code == 404


def test_overlapping_events_are_reported(client, body, now):
    a = create(client, body).json()
    b = create(client, {**body, "event_name": "Overlapping", "start_time": iso(now + timedelta(hours=1, minutes=30)),
                        "end_time": iso(now + timedelta(hours=3))}).json()
    got = client.get(f"/scheduled-events/{b['id']}").json()
    assert [o["id"] for o in got["overlaps"]] == [a["id"]]


# ---- preview ---------------------------------------------------------------

def test_preview_stores_nothing(client, body):
    r = client.post("/scheduled-events/preview", json=body)
    assert r.status_code == 200 and r.json()["saved"] is False
    assert r.json()["estimate"]["target_replicas"] == 3
    assert client.get("/scheduled-events").json() == []


def test_preview_validates_like_create(client, body):
    assert client.post("/scheduled-events/preview", json={**body, "peak_fraction": 9}).status_code == 422


# ---- decisions endpoint carries the new fields -----------------------------

def test_decision_history_exposes_trigger_fields(client, cluster, now):
    from app.database import SessionLocal
    from app.models import Decision
    with SessionLocal() as db:
        db.add(Decision(cluster_id=cluster, ts=now, source="threshold", action="scale_up", prev_pods=2, next_pods=4,
                        trigger="event", event_id=None, event_target_pods=6, event_estimated_rate=11.0,
                        cost_estimate=0.2, threshold_cost_estimate=0.1, mode="ml_safe"))
        db.commit()
    row = client.get(f"/clusters/{cluster}/decisions").json()[0]
    assert (row["trigger"], row["event_target_pods"], row["event_estimated_rate"]) == ("event", 6, 11.0)
    cost = client.get(f"/clusters/{cluster}/cost", params={"minutes": 5}).json()
    assert "event" in cost["by_trigger"]


# ---- optional write protection ----------------------------------------------

def test_api_key_protects_writes_only(client, body, monkeypatch):
    monkeypatch.setattr(cfg, "EVENTS_API_KEY", "s3cret")
    assert create(client, body).status_code == 401
    assert client.post("/scheduled-events", json=body, headers={"X-API-Key": "wrong"}).status_code == 401
    ok = client.post("/scheduled-events", json=body, headers={"X-API-Key": "s3cret"})
    assert ok.status_code == 201
    eid = ok.json()["id"]
    assert client.get("/scheduled-events").status_code == 200                       # reads stay open
    assert client.post(f"/scheduled-events/{eid}/disable").status_code == 401
    assert client.delete(f"/scheduled-events/{eid}").status_code == 401
    assert client.post("/scheduled-events/preview", json=body).status_code == 200   # preview writes nothing