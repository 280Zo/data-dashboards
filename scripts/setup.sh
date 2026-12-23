#!/usr/bin/env bash
# One-time local setup: generates internal passwords/keys and the folders the stack mounts.
# Safe to re-run; existing secrets are never overwritten. Needs python3 (3.11 or later) for
# scripts/sync.
#
#   scripts/setup.sh [--migrate | --demo]
#
# --migrate: also deletes each old flat source credential (secrets/<name>) whose copy in
# secrets/sources/ has the same SHA-256; one that differs is kept and named. Values are never
# printed.
# --demo: a new install with the demo (made-up data, no account needed): sets ENABLED_SOURCES
# and ENABLED_PACKS in .env to demo (refused when .env lists its own), then starts the stack
# (never backup). Superset builds the demo pages after the first refresh. SETUP_DRY_RUN=1
# prints the start command instead of running it.
set -euo pipefail

cd "$(dirname "$0")/.."

migrate=0 demo=0
case "${1:-}" in
    "") ;;
    --migrate) migrate=1 ;;
    --demo) demo=1 ;;
    *) echo "setup.sh: unknown option $1 (--migrate or --demo)" >&2; exit 2 ;;
esac
# The demo's lists are checked before anything is written.
if [[ $demo -eq 1 && -f .env ]]; then
    PYTHONPATH=pipelines python3 -c 'import sys
from pathlib import Path
from data_dashboards.devtools.demo_env import DemoEnvError, set_demo_lists
try:
    set_demo_lists(Path(".env").read_text())
except DemoEnvError as exc:
    sys.exit(f"setup: {exc}")' || exit 2
fi

umask 077
mkdir -p secrets/sources backups
chmod 700 secrets
# The pipelines container (another uid) reads source credentials through a mount of this
# folder, so it may open files by name (711, no listing); secrets/ above stays 700.
chmod 711 secrets/sources

generate() {
    local file="secrets/$1"
    if [[ -s "$file" ]]; then
        echo "kept     $file"
        return
    fi
    head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$file"
    echo "created  $file"
}

# A source credential: created empty (fill it in to turn the source on), or copied from the
# older flat secrets/<name> when that exists, so an existing install keeps its credentials.
source_secret() {
    local file="secrets/sources/$1" old="secrets/$1"
    if [[ -e "$file" ]]; then
        return
    fi
    if [[ -f "$old" ]]; then
        cp -p "$old" "$file"
        echo "copied   $old to $file"
        echo "         the flat copy is no longer read: delete $old once the source shows" \
             "configured, or run scripts/setup.sh --migrate"
    else
        : > "$file"
        echo "created  $file (empty: source off until filled in)"
    fi
}

# The list: the core secrets and every platform and instance source's (scripts/sync
# --secret-files, from the manifests; scripts/secret-files.txt is the platform's part).
secret_files=$(scripts/sync --secret-files) || { echo "scripts/sync failed (see above)" >&2; exit 1; }
while IFS= read -r line; do
    case "$line" in
        "" | "#"*) continue ;;
    esac
    if [[ ! "$line" =~ ^(sources/)?[a-z][a-z0-9_]*$ ]]; then
        echo "secret file list: bad line: $line" >&2
        exit 1
    fi
    if [[ "$line" == sources/* ]]; then
        source_secret "${line#sources/}"
    else
        generate "$line"
    fi
done <<< "$secret_files"

# --migrate: remove a flat source credential only when its sources/ copy is identical (SHA-256,
# kept in variables, never printed).
if [[ $migrate -eq 1 ]]; then
    while IFS= read -r line; do
        [[ "$line" == sources/* ]] || continue
        name=${line#sources/}
        old="secrets/$name" new="secrets/sources/$name"
        [[ -f "$old" && ! -L "$old" && -f "$new" && ! -L "$new" ]] || continue
        a=$(sha256sum < "$old" | cut -d' ' -f1)
        b=$(sha256sum < "$new" | cut -d' ' -f1)
        if [[ "$a" == "$b" ]]; then
            rm -- "$old"
            echo "removed  $old (the same as $new)"
        else
            echo "kept     $old: $old differs from $new; check which is right, then delete" \
                 "the flat one"
        fi
    done <<< "$secret_files"
fi

# Containers run as their own users, so the files must be world-readable. The secrets/
# directory itself stays 700, so other accounts on this laptop cannot reach them.
find secrets -type f -exec chmod 644 {} +

if [[ ! -f .env ]]; then
    cp .env.example .env
    printf 'HOST_UID=%s\nHOST_GID=%s\n' "$(id -u)" "$(id -g)" >> .env
    echo "created  .env"
fi
if [[ $demo -eq 1 ]]; then
    PYTHONPATH=pipelines python3 -m data_dashboards.devtools.demo_env .env || exit 2
fi

# pipelines.env: the settings compose hands the code location (only source settings, from
# .env). Written here and by go-live.sh / test-changed.sh before they call compose.
scripts/sync --env-only

if [[ $demo -eq 1 ]]; then
    # The services by name, never a bare `up` (it would start backup too).
    start=(docker compose up -d --wait --build postgres pipelines dagster-webserver
           dagster-daemon superset)
    if [[ -n "${SETUP_DRY_RUN:-}" ]]; then
        echo "dry run: ${start[*]}"
        exit 0
    fi
    "${start[@]}"
    echo
    echo "The demo is starting. Its first refresh makes the data (a few minutes); Superset"
    echo "then builds the demo pages (drafts). Open http://127.0.0.1:${SUPERSET_PORT:-8088}"
    echo "and sign in as admin with the contents of secrets/superset_admin_password."
    exit 0
fi

echo
# Never a bare `docker compose up`: it would also start backup, which an install may keep
# stopped on purpose. The services by name; backup only when wanted.
echo "Done. Start the stack with:"
echo "  docker compose up -d --build postgres pipelines dagster-webserver dagster-daemon superset"
echo "Backups (hourly encrypted dumps) run only if you start them too:"
echo "  docker compose up -d --build backup"
echo "Superset login: admin / contents of secrets/superset_admin_password"
