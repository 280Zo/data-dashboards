-- The ci_builder role for scripts/test-changed.sh (dbt target ci): it reads every production
-- schema and owns only ci_* schemas, which reader (Superset) can't see. Run by
-- scripts/create-ci-role.sh as the Postgres superuser, with the psql variables ci_verifier (a
-- SCRAM-SHA-256 verifier, never the plaintext password) and db set on stdin. Safe to re-run.
--
-- ci_builder has no CREATE on the database: schemas come from ci_admin.create_schema(), a
-- superuser-owned SECURITY DEFINER function with a pinned search_path that accepts only ci_*
-- names, and go back through ci_admin.drop_schema(). An event trigger refuses any schema DDL or
-- GRANT ci_builder runs itself. Empty superuser-owned schemas named after the platform's roles
-- keep a "$user" schema from ever appearing on their search paths.
DO $do$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'ci_builder') THEN
        CREATE ROLE ci_builder LOGIN;
    END IF;
END
$do$;

ALTER ROLE ci_builder LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION
    NOBYPASSRLS CONNECTION LIMIT 4 PASSWORD :'ci_verifier';
ALTER ROLE ci_builder SET statement_timeout = '15min';

GRANT CONNECT ON DATABASE :"db" TO ci_builder;
REVOKE CREATE ON DATABASE :"db" FROM ci_builder;
-- dbt's unit tests load their fixtures into temporary tables. Those live in the session's own
-- pg_temp schema, visible to no other session; the guard functions keep pg_temp last.
GRANT TEMPORARY ON DATABASE :"db" TO ci_builder;

-- "$user" schemas: postgres, etl, reader, dagster and superset exist, owned by the superuser,
-- with no grants. A role without USAGE on its "$user" schema skips it, so production is
-- unchanged, and nobody else can ever create one.
CREATE SCHEMA IF NOT EXISTS postgres;
CREATE SCHEMA IF NOT EXISTS etl;
CREATE SCHEMA IF NOT EXISTS reader;
CREATE SCHEMA IF NOT EXISTS dagster;
CREATE SCHEMA IF NOT EXISTS superset;
REVOKE ALL ON SCHEMA postgres, etl, reader, dagster, superset FROM PUBLIC;

-- The guarded functions, in their own superuser-owned schema.
CREATE SCHEMA IF NOT EXISTS ci_admin;
REVOKE ALL ON SCHEMA ci_admin FROM PUBLIC;
GRANT USAGE ON SCHEMA ci_admin TO ci_builder;

CREATE OR REPLACE FUNCTION ci_admin.create_schema(name text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    IF name IS NULL OR name OPERATOR(pg_catalog.!~) '^ci_[a-z0-9_]+$'
       OR pg_catalog.length(name) OPERATOR(pg_catalog.>) 63 THEN
        RAISE EXCEPTION 'CI schemas must be named ci_<lower case, digits, _>, not %', name
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    EXECUTE pg_catalog.format('CREATE SCHEMA IF NOT EXISTS %I AUTHORIZATION ci_builder', name);
END
$fn$;

CREATE OR REPLACE FUNCTION ci_admin.drop_schema(name text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    owner_name text;
BEGIN
    IF name IS NULL OR name OPERATOR(pg_catalog.!~) '^ci_[a-z0-9_]+$' THEN
        RAISE EXCEPTION 'only ci_* schemas can be dropped here, not %', name
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT r.rolname INTO owner_name
    FROM pg_catalog.pg_namespace n JOIN pg_catalog.pg_roles r ON r.oid OPERATOR(pg_catalog.=) n.nspowner
    WHERE n.nspname OPERATOR(pg_catalog.=) name;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    IF owner_name OPERATOR(pg_catalog.<>) 'ci_builder' THEN
        RAISE EXCEPTION 'schema % is not a CI schema (owner %)', name, owner_name
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    EXECUTE pg_catalog.format('DROP SCHEMA %I CASCADE', name);
END
$fn$;

REVOKE ALL ON FUNCTION ci_admin.create_schema(text), ci_admin.drop_schema(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ci_admin.create_schema(text), ci_admin.drop_schema(text) TO ci_builder;

-- Second layer: ci_builder may not run schema DDL or grant anything itself (so its objects never
-- reach reader or PUBLIC). Pinned search_path and qualified operators: nothing ci_builder creates
-- can shadow what this runs, for any role whose DDL fires it.
DROP EVENT TRIGGER IF EXISTS ci_builder_schema_guard;
DROP FUNCTION IF EXISTS public.ci_builder_schema_guard();
CREATE OR REPLACE FUNCTION ci_admin.ci_builder_guard() RETURNS event_trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    IF current_user OPERATOR(pg_catalog.=) 'ci_builder' THEN
        RAISE EXCEPTION 'ci_builder may not run %', TG_TAG
            USING ERRCODE = 'insufficient_privilege';
    END IF;
END
$fn$;
DROP EVENT TRIGGER IF EXISTS ci_builder_guard;
CREATE EVENT TRIGGER ci_builder_guard ON ddl_command_start
    WHEN TAG IN ('CREATE SCHEMA', 'ALTER SCHEMA', 'GRANT', 'ALTER DEFAULT PRIVILEGES')
    EXECUTE FUNCTION ci_admin.ci_builder_guard();

-- Read production: every schema the warehouse writer owns, the tables in it now, and every table
-- it creates later (dbt recreates tables on each refresh).
DO $do$
DECLARE
    s text;
BEGIN
    FOR s IN SELECT n.nspname FROM pg_catalog.pg_namespace n
             JOIN pg_catalog.pg_roles r ON r.oid = n.nspowner
             WHERE r.rolname = 'etl' AND n.nspname NOT LIKE 'ci\_%'
               AND n.nspname NOT IN ('postgres', 'etl', 'reader', 'dagster', 'superset') LOOP
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO ci_builder', s);
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO ci_builder', s);
    END LOOP;
END
$do$;
ALTER DEFAULT PRIVILEGES FOR ROLE etl GRANT SELECT ON TABLES TO ci_builder;
