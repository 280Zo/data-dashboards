#!/usr/bin/env bash
# Tests for go-live.sh with docker, git and curl stubbed on PATH (no stack touched). Runs on the host:
#
#   scripts/test-go-live.sh
set -euo pipefail

src="$(cd "$(dirname "$0")/.." && pwd)"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
failures=0
mkdir -p "$work/bin"

# go-live.sh runs in a throwaway copy with its own .env (an install that lists its sources and
# packs), never against this checkout's .env or pipelines.env.
repo="$work/repo"
mkdir -p "$repo/pipelines"
(cd "$src" && tar -cf - --exclude=__pycache__ --exclude=target --exclude=dbt_packages \
    scripts .env.example compose.yaml instance-example pipelines/data_dashboards pipelines/dbt) \
    | tar -xf - -C "$repo"
printf 'ENABLED_SOURCES=github,reference\nENABLED_PACKS=pipeline_health\n' > "$repo/.env"

cat > "$work/bin/docker" <<'STUB'
#!/usr/bin/env bash
echo "docker $* REV=${DD_REVISION:-}" >> "$STUB_LOG"
[[ ! -t 0 ]] && cat > /dev/null
case "$*" in
    *"dagster-webserver python - active"*)
        # STUB_ACTIVE: the first answer; STUB_ACTIVE_LATER: every later one (default: the same).
        if [[ -e "$STUB_LOG.asked" ]]; then echo "${STUB_ACTIVE_LATER-${STUB_ACTIVE:-}}"
        else touch "$STUB_LOG.asked"; echo "${STUB_ACTIVE:-}"; fi ;;
    *"ps -q pipelines"*) echo "cid123" ;;
    "inspect "*) echo "${STUB_DEPLOYED:-abc1234abc1234}" ;;
    *"--profile ci run"*)
        echo "STATE_SHA ${STUB_SHA:-s1}"
        if [[ -n "${STUB_DBT_LS+set}" ]]; then printf '%s\n' "$STUB_DBT_LS"
        else echo '{"name": "m1", "resource_type": "model", "config": {"schema": "marts"}}'; fi
        exit "${STUB_LS_RC:-0}" ;;
    *"exec -T pipelines sha256sum"*) echo "${STUB_SHA2:-${STUB_SHA:-s1}}  /opt/app/state/manifest.json" ;;
    *"exec -T pipelines cat /opt/app/state/deployed_instance"*) echo "$STUB_INSTANCE_FP" ;;
    *"entrypoint.sh python - "*)
        if [[ -n "${STUB_LAUNCH+set}" ]]; then echo "$STUB_LAUNCH"
        else echo '{"run_id": "0f8fad5b-d9cb-469f-a165-70867728950e", "status": "SUCCESS", "assets": 3, "checks": 4, "failed_checks": [], "observation_tests": ["t1"]}'; fi
        exit "${STUB_LAUNCH_RC:-0}" ;;
    *"exec -T pipelines /usr/local/bin/entrypoint.sh python -m data_dashboards.devtools.warmup_status"*)
        echo "success 113/113, cache hits 5/5" ;;
    *"exec -T superset python /app/platform/check_access.py"*)
        echo "${STUB_ACCESS:-40 of 40 checks as expected}"; exit "${STUB_ACCESS_RC:-0}" ;;
    *) exit 0 ;;
esac
STUB
cat > "$work/bin/git" <<'STUB'
#!/usr/bin/env bash
echo "git $*" >> "$STUB_LOG"
case "$*" in
    *"status --porcelain"*) printf '%s' "${STUB_DIRTY:-}" ;;
    *"rev-parse HEAD"*) echo "${STUB_HEAD:-def5678def5678}" ;;
    *"diff --name-only"*) printf '%s\n' "${STUB_DIFF-pipelines/dbt/models/marts/m1.sql}" ;;
    *) exit 0 ;;
esac
STUB
cat > "$work/bin/curl" <<'STUB'
#!/usr/bin/env bash
echo "curl $*" >> "$STUB_LOG"
echo "${STUB_HTTP:-200}"
STUB
chmod +x "$work/bin/"*
# The deployed instance fingerprint: by default the current one (instance code unchanged).
current_fp=$(cd "$repo" && PYTHONPATH=pipelines python3 -m data_dashboards.devtools.golive \
    instance-fingerprint "$(PYTHONPATH=pipelines python3 -m data_dashboards.devtools.golive instance-dir)")
export STUB_INSTANCE_FP=$current_fp

check() {  # check <name> <want rc> <want text> [env... --] [args...]
    local name=$1 want_rc=$2 want_text=$3 rc=0 envs=() args=()
    shift 3
    while [[ $# -gt 0 && "$1" != "--" ]]; do envs+=("$1"); shift; done
    [[ "${1:-}" == "--" ]] && shift
    args=("$@")
    : > "$work/log"
    rm -f "$work/log.asked"
    env PATH="$work/bin:$PATH" STUB_LOG="$work/log" \
        "${envs[@]}" "$repo/scripts/go-live.sh" "${args[@]}" > "$work/out" 2>&1 || rc=$?
    if [[ $rc -ne $want_rc ]] || ! grep -q -- "$want_text" "$work/out"; then
        echo "FAIL $name: rc $rc (want $want_rc), output:"
        sed 's/^/    /' "$work/out"
        failures=$((failures + 1))
    else
        echo "ok   $name"
    fi
}
expect_log() {  # expect_log <name> <present|absent> <regex>
    if { [[ $2 == present ]] && ! grep -qE -- "$3" "$work/log"; } \
        || { [[ $2 == absent ]] && grep -qE -- "$3" "$work/log"; }; then
        echo "FAIL $1"
        failures=$((failures + 1))
    fi
}
line_of() { grep -nE -- "$1" "$work/log" | head -n 1 | cut -d: -f1; }

check "a successful go-live prints the report" 0 "access: 40 of 40 checks as expected"
expect_log "the access gate runs from the Superset image" present \
    "compose exec -T superset python /app/platform/check_access.py"
grep -q "public view" "$work/out" && { echo "FAIL the old public-view check is reported"; failures=$((failures + 1)); }
grep -q "host port: 200" "$work/out" || { echo "FAIL report lacks the host port"; failures=$((failures + 1)); }
expect_log "never touches backup" absent "backup"
expect_log "never connects as the Postgres superuser" absent "-U postgres"
grep -q "warm-up: success 113/113, cache hits 5/5" "$work/out" \
    || { echo "FAIL the warm-up readout (as etl, via pipelines) is missing"; failures=$((failures + 1)); }
expect_log "every up is --wait --no-deps with the named services" present \
    "compose up -d --wait --no-deps pipelines dagster-webserver dagster-daemon"
if grep "compose up" "$work/log" | grep -qv -- "--no-deps"; then
    echo "FAIL an up without --no-deps"; failures=$((failures + 1))
fi
[[ $(line_of "profile ci run") -lt $(line_of "compose build pipelines") ]] \
    || { echo "FAIL the selection must come before the build"; failures=$((failures + 1)); }
[[ $(line_of "compose up -d") -lt $(line_of "deployed_revision") ]] \
    || { echo "FAIL deployed_revision must be written after up"; failures=$((failures + 1)); }
expect_log "the build carries the head revision" present "compose build pipelines REV=def5678def5678"
expect_log "the launch names the changed model, generation and warm-up" present \
    "python - go-live-def5678 marts/m1 platform/dashboard_data_generation platform/dashboard_warmup"

check "a running refresh stops it" 2 "a refresh is running" STUB_ACTIVE=run-1
expect_log "nothing built while a refresh runs" absent "compose (build|up)"

check "a dirty working tree stops it" 2 "commit first" STUB_DIRTY=" M README.md"
check "--full is refused" 2 "never runs a full refresh" -- --full
# An empty list means the demo (template P7.3): stopped before any change.
cp "$repo/.env" "$work/env.ok"
printf 'ENABLED_SOURCES=\nENABLED_PACKS=\n' > "$repo/.env"
check "empty source and pack lists stop it" 2 "means the demo"
if grep -qE "compose (up|build)|docker build" "$work/log"; then
    echo "FAIL empty lists: something was built or started"; failures=$((failures + 1))
fi
cp "$work/env.ok" "$repo/.env"
check "the state changing mid-way stops before the refresh" 2 "production state changed" STUB_SHA2=s2
expect_log "no launch after a state change" absent "entrypoint.sh python"

check "a refresh starting after the deploy stops it before its own run" 2 "a refresh started" \
    STUB_ACTIVE_LATER=run-9
expect_log "no launch while another refresh runs" absent "entrypoint.sh python"

check "docs only: no build" 0 "build: not needed" STUB_DIFF="README.md" STUB_DBT_LS=""
expect_log "docs only builds nothing" absent "compose build"
expect_log "docs only launches nothing" absent "entrypoint.sh python"

check "instance code changed: recreate, no build" 0 "recreated: instance code changed" \
    STUB_INSTANCE_FP=0000 STUB_DIFF="README.md" STUB_DBT_LS=""
expect_log "an instance change builds nothing" absent "compose build"
expect_log "an instance change recreates the named services" present \
    "compose up -d --wait --no-deps --force-recreate pipelines dagster-webserver dagster-daemon"
expect_log "an instance change applies migrations" present "python - go-live-def5678 .*ops/refresh_runs"
expect_log "the new fingerprint is saved" present "cat > /opt/app/state/deployed_instance"
grep -q "instance code changed yes" <(env PATH="$work/bin:$PATH" STUB_LOG="$work/log" \
    STUB_INSTANCE_FP=0000 STUB_DIFF="README.md" STUB_DBT_LS="" "$repo/scripts/go-live.sh" \
    --dry-run 2>&1) || { echo "FAIL the dry run names the instance change"; failures=$((failures + 1)); }
check "unchanged instance code: no recreate" 0 "services: pipelines" STUB_DIFF="README.md" \
    STUB_DBT_LS=""
expect_log "unchanged instance code doesn't force a recreate" absent "force-recreate"

check "non-dbt code needs --assets" 2 "--assets" STUB_DIFF="pipelines/data_dashboards/dashboard_warmup.py"
check "non-dbt code with --assets" 0 "refresh: SUCCESS" \
    STUB_DIFF="pipelines/data_dashboards/dashboard_warmup.py" STUB_DBT_LS="" -- --assets platform/dashboard_warmup
check "an unknown deployed revision builds" 0 "build: yes" STUB_DEPLOYED="unknown" STUB_DIFF="README.md"
check "a failed access check fails, named" 1 "failed: XML functions still callable" \
    "STUB_ACCESS=39 of 40 checks as expected; failed: XML functions still callable" STUB_ACCESS_RC=1
check "an access check that exits 1 fails even with a full count" 1 "access: 40 of 40" STUB_ACCESS_RC=1
check "--expect-public is gone" 2 "unknown option" -- --expect-public 74
check "the host port not answering fails" 1 "host port: 500" STUB_HTTP=500
check "a failed refresh fails" 1 "refresh: FAILURE" STUB_LAUNCH_RC=1 \
    STUB_LAUNCH='{"run_id": "0f8fad5b-d9cb-469f-a165-70867728950e", "status": "FAILURE", "assets": 3, "checks": 4, "failed_checks": ["c1"], "observation_tests": []}'
check "--dry-run starts nothing" 0 "dry run" -- --dry-run
expect_log "dry run builds and starts nothing" absent "compose (build|up)|entrypoint.sh"

if [[ $failures -gt 0 ]]; then
    echo "$failures failed"
    exit 1
fi
echo "all passed"
