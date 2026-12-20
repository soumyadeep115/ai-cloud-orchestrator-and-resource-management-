"""
Loads the production model (Model A — live-only XGBoost, chosen over
Model B/C per the training comparison) once at import time, and builds
the same lag/rolling features used during training from a small window
of recent metrics rows.

Place this file at: backend/app/ml/predictor.py
Place the trained model at: backend/app/ml/production_model.json
    (copy scratch_model.json from wherever train_model.py was run, and
    rename it — this is the file that gets loaded here)
"""

import os
import pandas as pd
import xgboost as xgb

from .features import (
    LAGS,
    ROLLING_WINDOW,
    LIVE_HORIZON_SECONDS,
    MAX_GAP_SECONDS,
    VALUE_COLS,
    assign_sessions,
    valid_history_mask,
    add_live_history_features
)

HORIZON_SECONDS = LIVE_HORIZON_SECONDS

MIN_ROWS_NEEDED = ROLLING_WINDOW
FETCH_ROWS = 10

_MODEL_PATH = os.path.join(os.path.dirname(__file__), "production_model.json")
_model = xgb.XGBRegressor()
_model.load_model(_MODEL_PATH)


def _feature_columns():
    cols = []
    for col in VALUE_COLS:
        for lag in LAGS:
            cols.append(f"{col}_lag{lag}")
        cols.append(f"{col}_roll_mean")
        cols.append(f"{col}_roll_std")
    return cols


FEATURE_COLUMNS = _feature_columns()


class InsufficientDataError(Exception):
    """Raised when there aren't enough recent rows to build features."""


def build_latest_feature_row(
    rows_chronological: list[dict]
) -> pd.DataFrame:

    if len(rows_chronological) < MIN_ROWS_NEEDED:
        raise InsufficientDataError(
            f"Need at least {MIN_ROWS_NEEDED} recent observations."
        )

    df = pd.DataFrame(rows_chronological)

    if "ts" not in df.columns or df["ts"].isna().any():
        raise InsufficientDataError(
            "Missing observation timestamps."
        )

    df = assign_sessions(df)

    if not valid_history_mask(df).iloc[-1]:
        raise InsufficientDataError(
            "Recent observations have inconsistent sampling intervals."
        )

    df = add_live_history_features(df)

    latest = df.iloc[[-1]][FEATURE_COLUMNS]

    if latest.isnull().any(axis=1).iloc[0]:
        raise InsufficientDataError(
            "Recent observations contain missing values."
        )

    return latest


def predict_request_rate(
    rows_chronological: list[dict],
    require_fresh: bool = False
) -> float:

    features = build_latest_feature_row(rows_chronological)

    if require_fresh:

        latest_ts = pd.to_datetime(
            rows_chronological[-1]["ts"], utc=True
        )

        age_seconds = (
            pd.Timestamp.now(tz="UTC") - latest_ts
        ).total_seconds()

        if age_seconds < 0 or age_seconds > MAX_GAP_SECONDS:
            raise InsufficientDataError(
                f"Latest observation is stale: {age_seconds:.1f}s."
            )

    pred = _model.predict(features)[0]

    return max(0.0, float(pred))