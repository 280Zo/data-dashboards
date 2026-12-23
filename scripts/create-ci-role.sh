#!/usr/bin/env bash
# One-time setup for scripts/test-changed.sh (safe to re-run), with postgres up:
#
#   scripts/create-ci-role.sh
#
# 1. Generates secrets/ci_db_password on first use (never printed).
# 2. Creates or updates the ci_builder role (data_dashboards/devtools/ci_role.sql): it reads
#    every production schema and owns only ci_* schemas that a superuser-owned function makes for
#    it; reader (Superset) can't see them. Postgres gets a SCRAM-SHA-256 verifier computed here,
#    on stdin: the plaintext password never reaches the server, its logs, or a command line.
# 3. Creates the internal ci network and connects the running postgres container to it (no
#    restart; compose attaches it by itself the next time postgres is recreated).
set -euo pipefail

cd "$(dirname "$0")/.."

umask 077
mkdir -p secrets
chmod 700 secrets
file=secrets/ci_db_password
if [[ ! -s "$file" ]]; then
    head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$file"
    echo "created  $file"
else
    echo "kept     $file"
fi
# Containers run as their own users (as setup.sh); the secrets/ directory itself stays 700.
chmod 644 "$file"

verifier=$(PYTHONPATH=pipelines python3 -m data_dashboards.devtools.scram < "$file")
if [[ ! "$verifier" =~ ^SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+$ ]]; then
    echo "couldn't compute the password verifier; nothing changed." >&2
    exit 1
fi
db=$(PYTHONPATH=pipelines python3 -m data_dashboards.devtools.golive warehouse-db) || exit 1
if [[ ! "$db" =~ ^[a-z_][a-z0-9_]*$ ]]; then
    echo "WAREHOUSE_DB must be a plain database name." >&2
    exit 1
fi

# VERBOSITY terse: an error names no statement text.
{
    printf "\\\\set VERBOSITY terse\n\\\\set ci_verifier '%s'\n\\\\set db %s\n" "$verifier" "$db"
    cat pipelines/data_dashboards/devtools/ci_role.sql
} | docker compose exec -T postgres psql -q -v ON_ERROR_STOP=1 -U postgres -d "$db" >/dev/null
unset verifier
echo "ci_builder is ready in $db (password in $file, not shown)."

# The CI container's network: compose creates it (a one-off ci container that just exits).
docker image inspect data-dashboards/pipelines:test >/dev/null 2>&1 \
    || docker build -q --target test -t data-dashboards/pipelines:test pipelines >/dev/null
docker compose --profile ci run --rm --no-deps -T ci true
networks='{{ range $name, $_ := .NetworkSettings.Networks }}{{ $name }} {{ end }}'
postgres=$(docker compose ps -q postgres)
project=$(PYTHONPATH=pipelines python3 -m data_dashboards.devtools.golive project-name) || exit 1
if ! docker inspect --format "$networks" "$postgres" | grep -qw "${project}_ci"; then
    docker network connect --alias postgres "${project}_ci" "$postgres"
fi
echo "postgres is on the ci network."
