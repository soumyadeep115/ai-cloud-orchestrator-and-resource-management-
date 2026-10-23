-- =====================================================================
-- Scheduled-event scaling  (idempotent - safe to run more than once)
-- Apply to an EXISTING database (schema.sql only runs on a fresh volume):
--   Get-Content backend\db\migrations\2026_10_23_scheduled_events.sql -Raw |
--     docker exec -i orchestrator-postgres psql -U orchestrator -d orchestrator -v ON_ERROR_STOP=1
-- =====================================================================

BEGIN;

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

COMMIT;