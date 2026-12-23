-- HackerOne baseline: the end state of raw_hackerone after legacy migrations 0002 (its raw
-- tables), 0005 (their key), 0007 (the "store all data" tables) and 0010. An install that applied
-- all of them records this file without running it (source.toml [replaces]).
-- Every raw table is insert-only and keeps a new version whenever a record differs from its
-- latest stored one, so the key is (content_hash, first_fetched_at).

CREATE SCHEMA raw_hackerone;

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['programs', 'structured_scopes', 'weaknesses', 'activities', 'reports',
                             'swag', 'thanks', 'reporters', 'allowed_reporters',
                             'allowed_reporters_history', 'audit_log', 'cve_requests',
                             'campaigns', 'bounty_table', 'scope_exclusions', 'triage_reviews',
                             'common_responses', 'hacker_invitations', 'members', 'integrations',
                             'billing_balance', 'billing_transactions', 'report_listings',
                             'bounty_suggestions']
    LOOP
        EXECUTE format(
            'CREATE TABLE raw_hackerone.%I (
                 content_hash      text        NOT NULL,
                 natural_id        text        NOT NULL,
                 scope_id          text,
                 payload           jsonb       NOT NULL,
                 first_fetched_at  timestamptz NOT NULL DEFAULT now(),
                 run_id            text        NOT NULL,
                 PRIMARY KEY (content_hash, first_fetched_at))', t);
        EXECUTE format(
            'CREATE INDEX %I ON raw_hackerone.%I (natural_id, first_fetched_at DESC)',
            t || '_natural_id_idx', t);
    END LOOP;
END $$;

-- Catalog of HackerOne attachment files once kept encrypted on disk (no longer written; kept so
-- existing rows stay readable). Lives in raw_hackerone, which the dashboards' reader role
-- cannot read.
CREATE TABLE raw_hackerone.attachment_files (
    id              bigserial   PRIMARY KEY,
    attachment_id   text        NOT NULL,
    report_id       text,
    activity_id     text,
    program_handle  text,
    file_name       text,
    content_type    text,
    declared_size   bigint,
    plaintext_size  bigint,
    stored_size     bigint,
    sha256          text        CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    compressed      boolean,
    key_version     integer     CHECK (key_version > 0),
    status          text        NOT NULL
                    CHECK (status IN ('stored', 'download_failed', 'too_large', 'expired')),
    error_class     text,
    run_id          text        NOT NULL,
    stored_at       timestamptz NOT NULL DEFAULT now(),
    CHECK ((status = 'stored') = (sha256 IS NOT NULL AND plaintext_size IS NOT NULL
                                  AND stored_size IS NOT NULL AND compressed IS NOT NULL
                                  AND key_version IS NOT NULL))
);

CREATE UNIQUE INDEX attachment_files_stored
    ON raw_hackerone.attachment_files (attachment_id, sha256) WHERE status = 'stored';
CREATE INDEX attachment_files_sha256
    ON raw_hackerone.attachment_files (sha256) WHERE status = 'stored';
CREATE INDEX attachment_files_attachment
    ON raw_hackerone.attachment_files (attachment_id, stored_at DESC);
