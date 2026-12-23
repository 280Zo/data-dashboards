#!/bin/bash
# The longest a dashboard query may run: statement_timeout on reader (Superset's warehouse login,
# the dashboards' and the shared analyst account's connections). Default 60s, about 8 times the
# slowest dashboard query seen (7.5 s); a stuck request once ran 1.9 hours.
# Idempotent: runs by itself on a new data volume (after 01-roles-and-databases.sh); on an
# existing install, run it once:
#
#   docker compose exec -T -e WAREHOUSE_DB=<database> postgres bash /docker-entrypoint-initdb.d/02-reader-timeout.sh
#
# New connections get it; connections already open keep their setting until they reconnect.
set -euo pipefail

reader_timeout=${READER_STATEMENT_TIMEOUT:-60s}
if [[ ! $reader_timeout =~ ^[1-9][0-9]*(ms|s|min)$ ]]; then
    echo "READER_STATEMENT_TIMEOUT must be like 60s, 90000ms or 2min" >&2
    exit 1
fi

db=${WAREHOUSE_DB:?"set WAREHOUSE_DB to the warehouse database's name (docker compose exec -e WAREHOUSE_DB=<name> ...)"}
psql -v ON_ERROR_STOP=1 --username "${POSTGRES_USER:-postgres}" --dbname "$db" \
    -v reader_timeout="$reader_timeout" <<'SQL'
ALTER ROLE reader SET statement_timeout = :'reader_timeout';
\echo reader: statement_timeout set
SQL
