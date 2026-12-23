-- Demo baseline: raw_demo in the standard raw shape (sources/demo/generate.py makes the data).
-- Insert-only; key (content_hash, first_fetched_at). Owned by etl; the dashboards' reader role
-- gets nothing here.

CREATE SCHEMA raw_demo;

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['teams', 'tickets', 'ticket_events', 'csat']
    LOOP
        EXECUTE format(
            'CREATE TABLE raw_demo.%I (
                 content_hash      text        NOT NULL,
                 natural_id        text        NOT NULL,
                 scope_id          text,
                 payload           jsonb       NOT NULL,
                 first_fetched_at  timestamptz NOT NULL DEFAULT now(),
                 run_id            text        NOT NULL,
                 PRIMARY KEY (content_hash, first_fetched_at))', t);
        EXECUTE format(
            'CREATE INDEX %I ON raw_demo.%I (natural_id, first_fetched_at DESC)',
            t || '_natural_id_idx', t);
    END LOOP;
END $$;
