-- Core baseline: the end state of the platform's own tables after legacy migrations 0001, 0002
-- (ops.source_cursors, the collection_runs status check), 0006, 0007
-- (observations.record_availability), 0008, 0009, 0017, 0018 and 0019. An install that applied
-- all of them records this file without running it (discovery.CORE_REPLACES); a fresh database
-- runs it. The ops, observations and marts schemas come from postgres/init.

-- Platform-level bookkeeping. Append-only except a run's own status row. A refresh whose models
-- all rebuilt but where a source phase failed is 'degraded'.
CREATE TABLE ops.refresh_runs (
    run_id       text PRIMARY KEY,
    job_name     text        NOT NULL,
    status       text        NOT NULL
                 CHECK (status IN ('success', 'degraded', 'failure', 'canceled')),
    started_at   timestamptz,
    ended_at     timestamptz NOT NULL,
    recorded_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.collection_runs (
    id            bigserial PRIMARY KEY,
    run_id        text        NOT NULL,
    source        text        NOT NULL,
    dataset       text        NOT NULL,
    status        text        NOT NULL
                  CHECK (status IN ('running', 'success', 'failure', 'skipped')),
    started_at    timestamptz NOT NULL DEFAULT now(),
    ended_at      timestamptz,
    requests      integer     NOT NULL DEFAULT 0,
    retries       integer     NOT NULL DEFAULT 0,
    http_429      integer     NOT NULL DEFAULT 0,
    http_errors   integer     NOT NULL DEFAULT 0,
    records_seen  integer     NOT NULL DEFAULT 0,
    records_new   integer     NOT NULL DEFAULT 0,
    error_class   text,
    UNIQUE (run_id, source, dataset)
);

CREATE TABLE ops.schema_drift (
    id           bigserial PRIMARY KEY,
    source       text        NOT NULL,
    dataset      text        NOT NULL,
    detected_at  timestamptz NOT NULL DEFAULT now(),
    change       jsonb       NOT NULL
);

-- Incremental cursors per source.
CREATE TABLE ops.source_cursors (
    source      text        NOT NULL,
    cursor_key  text        NOT NULL,
    value       text        NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source, cursor_key)
);

-- Per-parent datasets: parents the source refused in consecutive runs. A row is removed when
-- the parent works again. When the dataset's only due parent has been refused 3 runs in a row,
-- permanent_since is set and the collector stops asking for it (delete the row to try again).
CREATE TABLE ops.parent_refusals (
    source                text        NOT NULL,
    dataset               text        NOT NULL,
    parent_id             text        NOT NULL,
    consecutive_refusals  integer     NOT NULL,
    last_error            text,
    last_run_id           text        NOT NULL,
    updated_at            timestamptz NOT NULL DEFAULT now(),
    permanent_since       timestamptz,
    PRIMARY KEY (source, dataset, parent_id)
);

-- One row per refresh's dashboard warm-up (asset platform/dashboard_warmup). detail holds counts
-- and error classes only, never a payload. sampled / cache_hits: warmed charts requested again
-- and how many came back from the cache.
CREATE TABLE ops.dashboard_warmup_runs (
    id           bigserial   PRIMARY KEY,
    run_id       text        NOT NULL,
    status       text        NOT NULL CHECK (status IN ('success', 'partial', 'failed',
                                                         'uncached', 'not_public', 'no_bundle',
                                                         'error')),
    dashboards   integer     NOT NULL DEFAULT 0,
    charts       integer     NOT NULL DEFAULT 0,
    warmed       integer     NOT NULL DEFAULT 0,
    failed       integer     NOT NULL DEFAULT 0,
    skipped      integer     NOT NULL DEFAULT 0,
    sampled      integer     NOT NULL DEFAULT 0,
    cache_hits   integer     NOT NULL DEFAULT 0,
    seconds      numeric(8, 1),
    detail       text,
    recorded_at  timestamptz NOT NULL DEFAULT now()
);

-- One row per (run, scope) listing: was the scope listed completely, and when it was last
-- scanned by the tool. Disappearance is only inferred from complete listings. A listing that
-- changed nothing confirms the scope's latest row instead of adding one (confirmed_at,
-- confirmed_run_id, confirmations).
CREATE TABLE observations.scope_listings (
    id                bigserial PRIMARY KEY,
    run_id            text        NOT NULL,
    source            text        NOT NULL,
    dataset           text        NOT NULL,
    scope_id          text        NOT NULL,
    listed_at         timestamptz NOT NULL DEFAULT now(),
    complete          boolean     NOT NULL,
    record_count      integer     NOT NULL,
    scope_scanned_at  timestamptz,
    scope_removed     boolean,
    confirmed_at      timestamptz,
    confirmed_run_id  text,
    confirmations     integer     NOT NULL DEFAULT 0,
    UNIQUE (run_id, source, dataset, scope_id)
);

CREATE INDEX scope_listings_latest
    ON observations.scope_listings (source, dataset, scope_id, id DESC);

-- Presence change log: a row only when a record appears, changes content, or disappears from a
-- complete listing.
CREATE TABLE observations.presence_events (
    id            bigserial PRIMARY KEY,
    run_id        text        NOT NULL,
    source        text        NOT NULL,
    dataset       text        NOT NULL,
    scope_id      text        NOT NULL,
    natural_id    text        NOT NULL,
    event         text        NOT NULL CHECK (event IN ('appeared', 'changed', 'disappeared')),
    content_hash  text,
    event_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX presence_events_lookup
    ON observations.presence_events (source, dataset, scope_id, natural_id, id DESC);

-- A record the source refused to return is marked 'unavailable', and 'available' again once it
-- is returned. Never a close: the finding keeps its last known state.
CREATE TABLE observations.record_availability (
    id           bigserial PRIMARY KEY,
    run_id       text        NOT NULL,
    source       text        NOT NULL,
    dataset      text        NOT NULL,
    scope_id     text        NOT NULL,
    natural_id   text        NOT NULL,
    status       text        NOT NULL CHECK (status IN ('available', 'unavailable')),
    http_status  integer,
    detail       text,
    observed_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX record_availability_lookup
    ON observations.record_availability (source, dataset, scope_id, natural_id, id DESC);

-- The dashboards' data generation: one row, renewed by every refresh after dbt. Superset keys
-- its chart-data cache to it. In marts, so reader can read it; a run id and a time only.
CREATE TABLE marts.dashboard_data_generation (
    id          integer     PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    generation  text        NOT NULL,
    set_at      timestamptz NOT NULL DEFAULT now());

-- Forecast results, rewritten whole by the asset platform/forecasts after dbt. Series ids,
-- periods, counts, ranges, statuses and notes only.
CREATE TABLE marts.forecast_ranges (
    made_at timestamptz NOT NULL,
    series_id text NOT NULL,
    origin_period date,
    target_period date NOT NULL,
    grain text NOT NULL,
    interval_level numeric NOT NULL,
    lower numeric,
    upper numeric,
    lower_with_prior numeric,
    upper_with_prior numeric,
    prior_id text,
    window_periods integer NOT NULL,
    window_events integer,
    window_trials integer,
    backtest_inside integer,
    backtest_origins integer,
    status text NOT NULL,
    note text NOT NULL,
    PRIMARY KEY (series_id)
);

CREATE TABLE marts.forecast_backtests (
    series_id text NOT NULL,
    origin_period date NOT NULL,
    target_period date NOT NULL,
    actual integer NOT NULL,
    lower integer NOT NULL,
    upper integer NOT NULL,
    inside boolean NOT NULL,
    PRIMARY KEY (series_id, target_period)
);

CREATE TABLE marts.forecast_readiness (
    series_id text NOT NULL,
    grain text NOT NULL,
    periods_have integer NOT NULL,
    periods_needed integer NOT NULL,
    earliest_ready date,
    status text NOT NULL,
    reason text NOT NULL,
    PRIMARY KEY (series_id)
);
