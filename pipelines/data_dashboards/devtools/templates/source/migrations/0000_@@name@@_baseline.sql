-- @@title@@: raw_@@name@@ in the standard raw shape. Insert-only; key (content_hash,
-- first_fetched_at). Owned by etl; the dashboards' reader role gets nothing here. A later
-- change is a new file (0001_..., applied once, in order), never an edit to this one.

CREATE SCHEMA raw_@@name@@;

CREATE TABLE raw_@@name@@.items (
    content_hash      text        NOT NULL,
    natural_id        text        NOT NULL,
    scope_id          text,
    payload           jsonb       NOT NULL,
    first_fetched_at  timestamptz NOT NULL DEFAULT now(),
    run_id            text        NOT NULL,
    PRIMARY KEY (content_hash, first_fetched_at)
);
CREATE INDEX items_natural_id_idx ON raw_@@name@@.items (natural_id, first_fetched_at DESC);
