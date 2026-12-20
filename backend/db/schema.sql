-- =====================================================================
-- AI Cloud Orchestrator — Database Schema
-- Covers Phase 1 (clusters, metrics) through Phase 3 (decisions,
-- predictions) so no migration/rewrite is needed later.
-- =====================================================================

-- ---------------------------------------------------------------------
-- clusters: one row per Kind cluster you spin up (2-3 for this project)
-- ---------------------------------------------------------------------
CREATE TABLE clusters (
    id          SERIAL PRIMARY KEY,
    name        TEXT UNIQUE NOT NULL,              -- e.g. 'cluster-a'
    status      TEXT NOT NULL DEFAULT 'unknown'     -- 'healthy' | 'degraded' | 'unreachable'
                CHECK (status IN ('healthy', 'degraded', 'unreachable', 'unknown')),
    region      TEXT,                               -- optional; simulate multi-region later if wanted
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------
-- metrics: time-series snapshot per cluster, written every ~10-15s by
-- the background poller (Phase 1, step 6). This is what your Live
-- Metrics chart and historical-storage requirement both read from.
-- ---------------------------------------------------------------------
CREATE TABLE metrics (
    id              BIGSERIAL PRIMARY KEY,
    cluster_id      INT NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
    ts              TIMESTAMPTZ NOT NULL DEFAULT now(),
    cpu_percent     DOUBLE PRECISION,   -- 0-100
    memory_percent  DOUBLE PRECISION,   -- 0-100
    request_rate    DOUBLE PRECISION,   -- req/s, from Prometheus once wired (null in Phase 1 if no load gen yet)
    latency_ms      DOUBLE PRECISION,
    pod_count       INT,
    node_count      INT
);

-- Every query you'll make against metrics is "latest N rows for cluster X"
-- or "range for cluster X" — this index makes both fast.
CREATE INDEX idx_metrics_cluster_ts ON metrics (cluster_id, ts DESC);

-- ---------------------------------------------------------------------
-- decisions: scaling actions taken by either scheduler (Phase 3).
-- Empty until you build the threshold/ML schedulers — defined now so
-- the schema doesn't change when you get there.
-- ---------------------------------------------------------------------
CREATE TABLE decisions (
    id              BIGSERIAL PRIMARY KEY,
    cluster_id      INT REFERENCES clusters(id) ON DELETE SET NULL,
    ts              TIMESTAMPTZ NOT NULL DEFAULT now(),
    source          TEXT NOT NULL CHECK (source IN ('threshold', 'ml')),
    action          TEXT NOT NULL CHECK (action IN ('scale_up', 'scale_down', 'no_action', 'migrate', 'delay')),
    prev_pods       INT,
    next_pods       INT,
    predicted_value DOUBLE PRECISION,   -- predicted req/s that triggered this (ML only)
    confidence      DOUBLE PRECISION,   -- 0-1; null for threshold decisions (they don't have confidence)
    reasoning       TEXT,               -- human-readable explanation — this is what Ollama will generate later
    cost_estimate   DOUBLE PRECISION    -- $/hr at the moment of this decision
);

CREATE INDEX idx_decisions_cluster_ts ON decisions (cluster_id, ts DESC);

-- ---------------------------------------------------------------------
-- predictions: raw model outputs kept separate from decisions, so you
-- can later backfill actual_request_rate and compute MAE/RMSE without
-- touching the decisions table (which is about actions, not accuracy).
-- ---------------------------------------------------------------------
CREATE TABLE predictions (
    id                      BIGSERIAL PRIMARY KEY,
    cluster_id              INT NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
    ts                      TIMESTAMPTZ NOT NULL DEFAULT now(),
    forecast_origin_ts      TIMESTAMPTZ,
    horizon_seconds         INT NOT NULL,   -- how far ahead this prediction looks
    predicted_request_rate  DOUBLE PRECISION,
    actual_request_rate     DOUBLE PRECISION   -- filled in once the real value arrives
);

CREATE INDEX idx_predictions_cluster_ts ON predictions (cluster_id, ts DESC);

ALTER TABLE decisions
    ADD COLUMN IF NOT EXISTS mode TEXT,                       -- ml | ml_safe | static
    ADD COLUMN IF NOT EXISTS threshold_pods INT,              -- what the reactive rule alone would choose
    ADD COLUMN IF NOT EXISTS threshold_cost_estimate DOUBLE PRECISION;

-- ---------------------------------------------------------------------
-- Scheduled-event scaling. Same content as migrations/2026_10_23_scheduled_events.sql
-- (kept here so a fresh database volume gets it too).
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS scheduled_events (
    id                    BIGSERIAL PRIMARY KEY,
    cluster_id            INT  NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
    event_name            TEXT NOT NULL CHECK (length(btrim(event_name)) > 0),
    enabled               BOOLEAN NOT NULL DEFAULT TRUE,
    cancelled             BOOLEAN NOT NULL DEFAULT FALSE,
    start_time            TIMESTAMPTZ NOT NULL,
    end_time              TIMESTAMPTZ NOT NULL,
    expected_users        INT   CHECK (expected_users IS NULL OR expected_users >= 0),
    requests_per_user     DOUBLE PRECISION CHECK (requests_per_user IS NULL OR requests_per_user >= 0),
    peak_window_seconds   INT   NOT NULL DEFAULT 60  CHECK (peak_window_seconds > 0),
    peak_fraction         DOUBLE PRECISION NOT NULL DEFAULT 0.2 CHECK (peak_fraction > 0 AND peak_fraction <= 1),
    min_replicas          INT   CHECK (min_replicas IS NULL OR min_replicas >= 1),
    max_replicas          INT   CHECK (max_replicas IS NULL OR max_replicas >= 1),

    -- written by the scheduler / API (never by the operator form)
    status                TEXT NOT NULL DEFAULT 'scheduled'
                          CHECK (status IN ('scheduled','preparing','active','completed','disabled','cancelled')),
    est_method            TEXT CHECK (est_method IS NULL OR est_method IN ('historical','operator_assumptions','fallback')),
    est_peak_rate         DOUBLE PRECISION,        -- req/s averaged over the peak window (an ESTIMATE)
    est_required_replicas INT,                     -- ceil(rate / C * (1+H)) before bounds
    est_target_replicas   INT,                     -- after bounds; NULL = event adds no replica floor
    est_details           JSONB,
    estimated_at          TIMESTAMPTZ,

    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),   -- operator edits only

    CONSTRAINT scheduled_events_time_order CHECK (end_time > start_time),
    CONSTRAINT scheduled_events_min_max   CHECK (min_replicas IS NULL OR max_replicas IS NULL OR min_replicas <= max_replicas),
    CONSTRAINT scheduled_events_users_rate_pair CHECK ((expected_users IS NULL) = (requests_per_user IS NULL))
);

-- duplicate protection: same cluster + name + start is the same event
CREATE UNIQUE INDEX IF NOT EXISTS uq_scheduled_events_cluster_name_start
    ON scheduled_events (cluster_id, lower(event_name), start_time);

-- the decision loop's per-cycle lookup: live-ish events of one cluster
CREATE INDEX IF NOT EXISTS idx_scheduled_events_cluster_window
    ON scheduled_events (cluster_id, start_time, end_time)
    WHERE enabled AND NOT cancelled;

-- the scheduler tick's lookup: events that are not finished yet
CREATE INDEX IF NOT EXISTS idx_scheduled_events_open
    ON scheduled_events (start_time)
    WHERE NOT cancelled AND status <> 'completed';

ALTER TABLE decisions
    ADD COLUMN IF NOT EXISTS trigger              TEXT,     -- event | ml | controller | fallback
    ADD COLUMN IF NOT EXISTS event_id             BIGINT REFERENCES scheduled_events(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS event_target_pods    INT,
    ADD COLUMN IF NOT EXISTS event_estimated_rate DOUBLE PRECISION;

CREATE INDEX IF NOT EXISTS idx_decisions_event ON decisions (event_id) WHERE event_id IS NOT NULL;