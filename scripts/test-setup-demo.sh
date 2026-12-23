#!/usr/bin/env bash
# Tests for setup.sh --demo in a throwaway copy of the repo, with SETUP_DRY_RUN=1 (prints the
# start command instead of running it; no container, no network). Runs on the host:
#
#   scripts/test-setup-demo.sh
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
failures=0

# A fresh copy: what setup.sh and scripts/sync read, no .env, no secrets.
fresh() {
    rm -rf "$work/repo"
    mkdir -p "$work/repo/pipelines"
    (cd "$repo" && tar -cf - --exclude=__pycache__ --exclude=target --exclude=dbt_packages \
        scripts .env.example compose.yaml instance-example pipelines/data_dashboards \
        pipelines/dbt) | tar -xf - -C "$work/repo"
}

run() {
    local rc=0
    (cd "$work/repo" && env SETUP_DRY_RUN=1 "$@" scripts/setup.sh --demo) > "$work/out" 2>&1 \
        || rc=$?
    echo "$rc"
}

check() {
    local name=$1 ok=$2
    if [[ $ok == yes ]]; then
        echo "ok   $name"
    else
        echo "FAIL $name; output:"
        sed 's/^/    /' "$work/out"
        failures=$((failures + 1))
    fi
}

value() { grep -E "^$1=" "$work/repo/.env" | tail -n 1 | cut -d= -f2-; }

# 1. A new install: .env created with the demo's lists, the stack's services named, no backup.
fresh
rc=$(run)
cmd=$(grep '^dry run: ' "$work/out" || true)
check "a new install exits 0" "$([[ $rc == 0 ]] && echo yes)"
check "the lists are the demo's" \
    "$([[ $(value ENABLED_SOURCES) == demo && $(value ENABLED_PACKS) == demo ]] && echo yes)"
check "the start command names the five services" "$([[ $cmd == \
'dry run: docker compose up -d --wait --build postgres pipelines dagster-webserver dagster-daemon superset' \
]] && echo yes)"
check "backup is never started" "$([[ $cmd != *backup* ]] && echo yes)"
check "the secrets exist" \
    "$([[ -s $work/repo/secrets/superset_admin_password ]] && echo yes)"

# 2. Run again: the same lists, kept secrets.
before=$(cat "$work/repo/secrets/superset_admin_password")
rc=$(run)
check "a second run keeps the secrets and the lists" "$([[ $rc == 0 && \
$(cat "$work/repo/secrets/superset_admin_password") == "$before" && \
$(value ENABLED_SOURCES) == demo ]] && echo yes)"

# 3. An install that lists its own sources is refused, before anything is written.
fresh
printf 'TZ=UTC\nENABLED_SOURCES=github\nENABLED_PACKS=\n' > "$work/repo/.env"
cp "$work/repo/.env" "$work/env.before"
rc=$(run)
check "an install's own lists are refused" \
    "$([[ $rc == 2 ]] && grep -q 'ENABLED_SOURCES' "$work/out" && echo yes)"
check "and nothing is written" "$(cmp -s "$work/repo/.env" "$work/env.before" && \
[[ ! -e $work/repo/secrets ]] && echo yes)"

# 4. Empty lists in an existing .env become the demo's; other lines stay.
fresh
printf 'TZ=Europe/Paris\nENABLED_SOURCES=\nENABLED_PACKS=demo\n' > "$work/repo/.env"
rc=$(run)
check "empty lists become the demo's, other lines kept" "$([[ $rc == 0 && \
$(value ENABLED_SOURCES) == demo && $(value ENABLED_PACKS) == demo && \
$(value TZ) == Europe/Paris ]] && echo yes)"

if [[ $failures -gt 0 ]]; then
    echo "$failures failed"
    exit 1
fi
echo "all passed"
