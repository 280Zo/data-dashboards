#!/bin/bash
# Runs once, when the data volume is first created. Creates one role and database per service,
# a read-only role for dashboards, and the warehouse schemas.
set -euo pipefail

secret() { tr -d '\n' < "/run/secrets/$1"; }

# The warehouse database's name (WAREHOUSE_DB, compose passes it; template P6).
db=${WAREHOUSE_DB:-warehouse}
if [[ ! "$db" =~ ^[a-z_][a-z0-9_]*$ ]]; then
    echo "WAREHOUSE_DB must be a plain database name ([a-z_][a-z0-9_]*)" >&2
    exit 1
fi

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres -v db="$db" \
    -v dagster_pw="$(secret dagster_db_password)" \
    -v superset_pw="$(secret superset_db_password)" \
    -v etl_pw="$(secret etl_db_password)" \
    -v reader_pw="$(secret reader_db_password)" <<'SQL'
CREATE ROLE dagster  LOGIN PASSWORD :'dagster_pw';
CREATE ROLE superset LOGIN PASSWORD :'superset_pw';
CREATE ROLE etl      LOGIN PASSWORD :'etl_pw';
CREATE ROLE reader   LOGIN PASSWORD :'reader_pw';

CREATE DATABASE dagster  OWNER dagster;
CREATE DATABASE superset OWNER superset;
CREATE DATABASE :"db"    OWNER etl;

REVOKE ALL ON DATABASE dagster  FROM PUBLIC;
REVOKE ALL ON DATABASE superset FROM PUBLIC;
REVOKE ALL ON DATABASE :"db"    FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO reader;
SQL

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$db" <<'SQL'
REVOKE ALL ON SCHEMA public FROM PUBLIC;

SET ROLE etl;
CREATE SCHEMA ops;
CREATE SCHEMA observations;
CREATE SCHEMA reference;
CREATE SCHEMA staging;
CREATE SCHEMA core;
-- correlation: created by a pack's migration when a pack needs it.
CREATE SCHEMA marts;

-- Dashboards read curated marts only: never raw payloads, observations or ops tables.
GRANT USAGE ON SCHEMA marts TO reader;
ALTER DEFAULT PRIVILEGES FOR ROLE etl IN SCHEMA marts GRANT SELECT ON TABLES TO reader;
RESET ROLE;
SQL
