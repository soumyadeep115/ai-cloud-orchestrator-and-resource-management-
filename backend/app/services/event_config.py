"""
Configuration for scheduled-event scaling (all values come from environment
variables / backend/.env so nothing is hardcoded in the logic).

Place at: backend/app/services/event_config.py
"""

import os

from ..orchestration.decision import MAX_REPLICAS, MIN_REPLICAS, REQ_PER_REPLICA


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return float(default)


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return int(default)


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes")


# Master switch. false -> events are stored and estimated but never influence scaling
# (use this for clean static / ml / ml_safe baseline runs).
EVENT_SCALING_ENABLED = _bool("EVENT_SCALING_ENABLED", True)

# How long BEFORE start_time the event enters "preparing" and its replica floor applies.
# Must cover: scheduler delay + the +MAX_STEP_UP-per-cycle ramp + pod start-up time.
EVENT_PREPARATION_LEAD_SECONDS = _int("EVENT_PREPARATION_LEAD_SECONDS", 600)

# How often the scheduler tick runs inside the decision loop, and how often an
# in-progress (preparing/active) event's estimate is recomputed.
EVENT_SCHEDULER_INTERVAL_SECONDS = _int("EVENT_SCHEDULER_INTERVAL_SECONDS", 30)
EVENT_REESTIMATE_SECONDS = _int("EVENT_REESTIMATE_SECONDS", 300)

# C: safe requests/second one replica should carry. Defaults to the project's existing
# (assumed, not load-test-measured) REQ_PER_REPLICA. Calibrate with k6 and override.
EVENT_SAFE_REQ_PER_REPLICA = _float("EVENT_SAFE_REQ_PER_REPLICA", REQ_PER_REPLICA)

# H: extra capacity on top of the estimated peak (0.30 = +30 %).
EVENT_CAPACITY_HEADROOM = _float("EVENT_CAPACITY_HEADROOM", 0.30)

# Historical estimation: how many prior instances of the same event (same name, same
# cluster) to look at, and how many non-NULL request_rate samples an instance needs.
EVENT_HIST_MAX_INSTANCES = _int("EVENT_HIST_MAX_INSTANCES", 3)
EVENT_HIST_MIN_SAMPLES = _int("EVENT_HIST_MIN_SAMPLES", 20)

# Metrics sampling cadence (the poller's interval) - used to judge window coverage.
SAMPLE_INTERVAL_SECONDS = _int("POLL_INTERVAL_SECONDS", 15)

# Optional write protection. If set, POST/PATCH/DELETE on /scheduled-events need
# the header  X-API-Key: <value>.  The rest of the API has no authentication.
EVENTS_API_KEY = os.getenv("EVENTS_API_KEY", "").strip()


def replica_ceiling(event_max_replicas: int | None = None) -> tuple[int, str | None]:
    """Highest replica count an event may demand, and which limit set it.

    Mirrors the cap logic in decision.decide_scaling_action(): MAX_REPLICAS always,
    plus ACTUATE_MAX_REPLICAS when the loop really scales Kubernetes.
    """
    ceiling, capped_by = MAX_REPLICAS, "MAX_REPLICAS"
    if os.getenv("ACTUATE", "false").strip().lower() in ("1", "true", "yes"):
        live = min(MAX_REPLICAS, _int("ACTUATE_MAX_REPLICAS", 6))
        if live < ceiling:
            ceiling, capped_by = live, "ACTUATE_MAX_REPLICAS"
    if event_max_replicas is not None and event_max_replicas < ceiling:
        ceiling, capped_by = event_max_replicas, "event_max_replicas"
    return max(ceiling, MIN_REPLICAS), capped_by