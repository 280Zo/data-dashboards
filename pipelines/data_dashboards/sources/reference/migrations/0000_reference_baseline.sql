-- Reference baseline: the end state of raw_reference after legacy migration 0011. An install
-- that applied it records this file without running it (source.toml [replaces]).
-- Raw store of the public reference catalogs: CISA KEV, EPSS, CWE, the OWASP Top 10 2025 mapping
-- and OSV. Insert-only; key (content_hash, first_fetched_at). Owned by etl; the dashboards'
-- reader role gets nothing here. The `reference` schema (dbt seeds) is separate.

CREATE SCHEMA raw_reference;

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['kev', 'epss', 'cwe', 'owasp', 'osv']
    LOOP
        EXECUTE format(
            'CREATE TABLE raw_reference.%I (
                 content_hash      text        NOT NULL,
                 natural_id        text        NOT NULL,
                 scope_id          text,
                 payload           jsonb       NOT NULL,
                 first_fetched_at  timestamptz NOT NULL DEFAULT now(),
                 run_id            text        NOT NULL,
                 PRIMARY KEY (content_hash, first_fetched_at))', t);
        EXECUTE format(
            'CREATE INDEX %I ON raw_reference.%I (natural_id, first_fetched_at DESC)',
            t || '_natural_id_idx', t);
    END LOOP;
END $$;
