#!/bin/bash
# No login but the superuser may run PostgreSQL's XML export functions (security review of
# template P5.R, finding 1). query_to_xml('select ...') and the table_/schema_/database_to_xml
# family run any query, or read any table, with the caller's rights and return it as text, so a
# chart's ad hoc SQL on Superset's reader login could read every marts table, whatever the
# dashboard. Nothing of ours calls them (dbt, the collectors, the dashboards), so none is granted
# back.
#
# Idempotent: runs by itself on a new data volume (after 02-reader-timeout.sh); on an existing
# install, run it once (only when the owner has said so):
#
#   docker compose exec -T -e WAREHOUSE_DB=<database> postgres bash /docker-entrypoint-initdb.d/03-revoke-xml-functions.sh
#
# Takes effect at once, open connections included. Fails, changing nothing, if a function is
# missing from the list's expected set; fails if reader can still run any of them afterwards.
set -euo pipefail

db=${WAREHOUSE_DB:?"set WAREHOUSE_DB to the warehouse database's name (docker compose exec -e WAREHOUSE_DB=<name> ...)"}
psql -v ON_ERROR_STOP=1 --username "${POSTGRES_USER:-postgres}" --dbname "$db" <<'SQL'
BEGIN;
DO $$
DECLARE
    names text[] := ARRAY[
        'query_to_xml', 'query_to_xmlschema', 'query_to_xml_and_xmlschema',
        'cursor_to_xml', 'cursor_to_xmlschema',
        'table_to_xml', 'table_to_xmlschema', 'table_to_xml_and_xmlschema',
        'schema_to_xml', 'schema_to_xmlschema', 'schema_to_xml_and_xmlschema',
        'database_to_xml', 'database_to_xmlschema', 'database_to_xml_and_xmlschema'];
    fn regprocedure;
    found int;
    still int;
BEGIN
    SELECT count(DISTINCT p.proname) INTO found
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'pg_catalog' AND p.proname = ANY (names);
    IF found <> array_length(names, 1) THEN
        RAISE EXCEPTION 'expected % XML functions in pg_catalog, found %', array_length(names, 1), found;
    END IF;
    FOR fn IN
        SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'pg_catalog' AND p.proname = ANY (names) ORDER BY 1::text
    LOOP
        EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', fn);
    END LOOP;
    SELECT count(*) INTO still
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'pg_catalog' AND p.proname = ANY (names)
      AND (has_function_privilege('reader', p.oid, 'EXECUTE')
           OR has_function_privilege('etl', p.oid, 'EXECUTE'));
    IF still > 0 THEN
        RAISE EXCEPTION '% XML function(s) still executable by reader or etl', still;
    END IF;
    RAISE NOTICE 'XML functions: EXECUTE revoked from PUBLIC on all % names', found;
END $$;
COMMIT;
\echo XML export functions: only the superuser may run them
SQL
