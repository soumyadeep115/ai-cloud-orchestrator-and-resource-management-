import pandas as pd

LAGS = [1, 2, 3]
ROLLING_WINDOW = 5

EXPECTED_INTERVAL_SECONDS = 15
LIVE_HORIZON_SECONDS = 60
TARGET_TOLERANCE_SECONDS = 8
MAX_GAP_SECONDS = 30

VALUE_COLS = [
    "cpu_percent",
    "memory_percent",
    "request_rate",
    "latency_ms"
]


def assign_sessions(df):
    df = df.copy()

    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    df = df.sort_values("ts").reset_index(drop=True)

    df["gap_seconds"] = df["ts"].diff().dt.total_seconds()

    df["session_id"] = (
        (df["gap_seconds"] > MAX_GAP_SECONDS)
        | (df["gap_seconds"] <= 0)
    ).cumsum()

    return df


def valid_history_mask(df):
    valid_history = pd.Series(True, index=df.index)

    for lag in range(1, ROLLING_WINDOW):

        previous_ts = df.groupby("session_id")["ts"].shift(lag)

        actual_age = (
            df["ts"] - previous_ts
        ).dt.total_seconds()

        expected_age = lag * EXPECTED_INTERVAL_SECONDS

        valid_history &= actual_age.between(
            expected_age - TARGET_TOLERANCE_SECONDS,
            expected_age + TARGET_TOLERANCE_SECONDS
        )

    return valid_history


def add_live_history_features(df, value_cols=VALUE_COLS):
    df = df.copy()

    for col in value_cols:
        grouped = df.groupby("session_id")[col]

        for lag in LAGS:
            df[f"{col}_lag{lag}"] = grouped.shift(lag)

        df[f"{col}_roll_mean"] = grouped.transform(
            lambda x: x.rolling(ROLLING_WINDOW).mean()
        )

        df[f"{col}_roll_std"] = grouped.transform(
            lambda x: x.rolling(ROLLING_WINDOW).std()
        )

    return df