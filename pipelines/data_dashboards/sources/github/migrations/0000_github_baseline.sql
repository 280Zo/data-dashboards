-- GitHub baseline: the end state of raw_github and ops.github_repository_activity after legacy
-- migration 0013. An install that applied it records this file without running it
-- (source.toml [replaces]).
-- Repositories, pull requests and default-branch commits, field-listed (no commit messages,
-- names or email addresses). Insert-only; key (content_hash, first_fetched_at). Owned by etl;
-- the dashboards' reader role gets nothing here.

CREATE SCHEMA raw_github;

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['repositories', 'pull_requests', 'commits']
    LOOP
        EXECUTE format(
            'CREATE TABLE raw_github.%I (
                 content_hash      text        NOT NULL,
                 natural_id        text        NOT NULL,
                 scope_id          text,
                 payload           jsonb       NOT NULL,
                 first_fetched_at  timestamptz NOT NULL DEFAULT now(),
                 run_id            text        NOT NULL,
                 PRIMARY KEY (content_hash, first_fetched_at))', t);
        EXECUTE format(
            'CREATE INDEX %I ON raw_github.%I (natural_id, first_fetched_at DESC)',
            t || '_natural_id_idx', t);
    END LOOP;
END $$;

-- Each repository's latest push and update times, overwritten on every listing. A push isn't a
-- new raw version (pushed_at and updated_at are left out of the content hash), so the
-- active-repository models read the current values here.
CREATE TABLE ops.github_repository_activity (
    repository_id  bigint      PRIMARY KEY,
    pushed_at      timestamptz,
    updated_at     timestamptz,
    listed_at      timestamptz NOT NULL,
    run_id         text        NOT NULL
);
