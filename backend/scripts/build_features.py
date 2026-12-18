"""
Feature engineering for the AI Cloud Orchestrator prediction model.

Pulls two datasets from Postgres:
  1. Live data: cluster-b only, source='live_poller' (real request_rate/latency)
  2. Trace data: source='alibaba_trace' (cpu/memory only, no request_rate)

Builds lag + rolling-window features for each, chronologically split into
train/test, and writes four CSVs plus a naive baseline error so you have
a number for XGBoost to beat.

Usage:
    python build_features.py

Output (written next to this script):
    live_train.csv, live_test.csv
    trace_train.csv, trace_test.csv
"""

import psycopg2
import pandas as pd
import numpy as np

DB_CONFIG = dict(
    host="localhost",
    port=5434,
    dbname="orchestrator",
    user="orchestrator",
    password="orchestrator_dev_password",
)

LAGS = [1, 2, 3]
ROLLING_WINDOW = 5

# Live data timing configuration
EXPECTED_INTERVAL_SECONDS = 15
LIVE_HORIZON_SECONDS = 60
TARGET_TOLERANCE_SECONDS = 8
MAX_GAP_SECONDS = 30

# Existing row-based horizons
TRACE_HORIZON = 1


def fetch_live_cluster_b(conn):
    query = """
        SELECT m.ts, m.cpu_percent, m.memory_percent, m.request_rate, m.latency_ms
        FROM metrics m
        JOIN clusters c ON c.id = m.cluster_id
        WHERE c.name = 'cluster-b' AND m.source = 'live_poller'
        ORDER BY m.ts ASC
    """
    df = pd.read_sql(query, conn)
    return df


def fetch_trace(conn):
    query = """
        SELECT ts, cpu_percent, memory_percent
        FROM metrics
        WHERE source = 'alibaba_trace'
        ORDER BY ts ASC
    """
    df = pd.read_sql(query, conn)
    return df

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

def add_lag_rolling_features(df, value_cols, target_col, horizon):
    """Adds lag_N and rolling mean/std columns for each value_col, plus
    a `target` column = target_col shifted `horizon` steps into the future."""
    df = df.copy()

    for col in value_cols:

        if "session_id" in df.columns:
            grouped = df.groupby("session_id")[col]

            for lag in LAGS:
                df[f"{col}_lag{lag}"] = grouped.shift(lag)

            df[f"{col}_roll_mean"] = grouped.transform(
                lambda x: x.rolling(ROLLING_WINDOW).mean()
            )

            df[f"{col}_roll_std"] = grouped.transform(
                lambda x: x.rolling(ROLLING_WINDOW).std()
            )

        else:
            for lag in LAGS:
                df[f"{col}_lag{lag}"] = df[col].shift(lag)

            df[f"{col}_roll_mean"] = df[col].rolling(ROLLING_WINDOW).mean()
            df[f"{col}_roll_std"] = df[col].rolling(ROLLING_WINDOW).std()

    if "session_id" in df.columns:

        df["desired_target_ts"] = (
            df["ts"] + pd.Timedelta(seconds=LIVE_HORIZON_SECONDS)
        )

        future = df[
            ["session_id", "ts", target_col]
        ].dropna(subset=[target_col]).rename(columns={
            "ts": "target_ts",
            target_col: "target"
        })
        
        # Validate the timing of historical observations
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

        df = df.loc[valid_history].copy()

        df = pd.merge_asof(
            df.sort_values("desired_target_ts"),
            future.sort_values("target_ts"),
            left_on="desired_target_ts",
            right_on="target_ts",
            by="session_id",
            direction="nearest",
            tolerance=pd.Timedelta(seconds=TARGET_TOLERANCE_SECONDS)
        )

        df["actual_horizon_seconds"] = (
            df["target_ts"] - df["ts"]
            ).dt.total_seconds()

    else:
        df["target"] = df[target_col].shift(-horizon)

    # Drop rows that don't have full lookback (start) or lookahead (end)
    df = df.dropna().reset_index(drop=True)
    return df


def chronological_split(df, test_frac=0.2):
    split_idx = int(len(df) * (1 - test_frac))
    return df.iloc[:split_idx].copy(), df.iloc[split_idx:].copy()


def naive_baseline_error(test_df, target_col_for_naive):
    """Naive baseline: predicted value = last observed value (persistence).
    Compares against the same 'target' column the model will be scored on."""
    naive_pred = test_df[target_col_for_naive]
    actual = test_df["target"]
    mae = np.mean(np.abs(naive_pred - actual))
    rmse = np.sqrt(np.mean((naive_pred - actual) ** 2))
    return mae, rmse


def main():
    conn = psycopg2.connect(**DB_CONFIG)

    # --- Live data (cluster-b): target = request_rate, HORIZON steps ahead ---
    live_raw = fetch_live_cluster_b(conn)
    live_raw = assign_sessions(live_raw)

    print(f"Live (cluster-b) raw rows: {len(live_raw)}")
    print(f"Total sessions: {live_raw['session_id'].nunique()}")    

    live_feat = add_lag_rolling_features(
        live_raw,
        value_cols=["cpu_percent", "memory_percent", "request_rate", "latency_ms"],
        target_col="request_rate",
        horizon=None,
    )
    print(f"Live rows after feature engineering (lookback/lookahead dropped): {len(live_feat)}")
    if live_feat.empty:
        raise RuntimeError("No valid live forecasting samples found.")

    print("\nActual prediction horizon statistics:")
    print(live_feat["actual_horizon_seconds"].describe())

    print(
        f"Retained rows: {len(live_feat)} / {len(live_raw)}"
    )

    live_train, live_test = chronological_split(live_feat)
    if live_train.empty or live_test.empty:
        raise RuntimeError("Insufficient samples for train/test split.")

    test_start_ts = live_test["ts"].min()

    live_train = live_train[
        live_train["target_ts"] < test_start_ts
    ].copy()

    if live_train.empty:
        raise RuntimeError("No training samples remain after leakage prevention.")
    live_train.to_csv("live_train.csv", index=False)
    live_test.to_csv("live_test.csv", index=False)
    print(f"Live train/test: {len(live_train)} / {len(live_test)}")

    mae, rmse = naive_baseline_error(live_test, "request_rate")
    print(f"Live naive baseline (predict = last request_rate) — MAE: {mae:.3f}, RMSE: {rmse:.3f}")

    # --- Trace data (Alibaba): no request_rate, so target = cpu_percent ahead ---
    # This dataset is for pretraining only — it teaches general load-pattern
    # shape, not this project's specific request_rate metric.
    trace_raw = fetch_trace(conn)
    print(f"\nTrace (alibaba) raw rows: {len(trace_raw)}")

    trace_feat = add_lag_rolling_features(
        trace_raw,
        value_cols=["cpu_percent", "memory_percent"],
        target_col="cpu_percent",
        horizon=TRACE_HORIZON,
    )
    print(f"Trace rows after feature engineering: {len(trace_feat)}")

    trace_train, trace_test = chronological_split(trace_feat)
    trace_train.to_csv("trace_train.csv", index=False)
    trace_test.to_csv("trace_test.csv", index=False)
    print(f"Trace train/test: {len(trace_train)} / {len(trace_test)}")

    mae_t, rmse_t = naive_baseline_error(trace_test, "cpu_percent")
    print(f"Trace naive baseline (predict = last cpu_percent) — MAE: {mae_t:.3f}, RMSE: {rmse_t:.3f}")

    conn.close()
    print("\nWrote: live_train.csv, live_test.csv, trace_train.csv, trace_test.csv")


if __name__ == "__main__":
    main()