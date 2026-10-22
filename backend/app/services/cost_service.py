
import os


# Simulated rate, in USD per replica-hour.
# Override this using COST_PER_REPLICA_HOUR in your .env file.
COST_PER_REPLICA_HOUR = float(
    os.getenv("COST_PER_REPLICA_HOUR", "0.05")
)


def estimate_hourly_cost(replica_count: int) -> float:
    """Return estimated USD/hour for the given replica count."""
    if replica_count < 0:
        raise ValueError("replica_count cannot be negative")

    return round(replica_count * COST_PER_REPLICA_HOUR, 6)


def estimate_interval_cost(
    replica_count: int,
    duration_seconds: float,
) -> float:
    """Return estimated USD cost for a time interval."""
    if replica_count < 0:
        raise ValueError("replica_count cannot be negative")
    if duration_seconds < 0:
        raise ValueError("duration_seconds cannot be negative")

    cost = (
        replica_count
        * COST_PER_REPLICA_HOUR
        * duration_seconds
        / 3600
    )
    return round(cost, 6)
