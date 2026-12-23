#!/usr/bin/env bash
# Tests for test-changed.sh with docker stubbed on PATH (no stack, no database). Runs on the host:
#
#   scripts/test-test-changed.sh
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
failures=0

mkdir -p "$work/bin"
cat > "$work/bin/docker" <<'STUB'
#!/usr/bin/env bash
echo "docker $*" >> "$STUB_LOG"
[[ ! -t 0 ]] && cat > /dev/null
case "$*" in
    *"dagster-webserver python - active"*) echo "${STUB_ACTIVE:-}" ;;
    *"dagster-webserver python - since"*) echo "${STUB_SINCE:-}" ;;
    *"ps -q postgres"*) echo "pg123" ;;
    "inspect "*"Networks"*) echo "${STUB_NETWORKS-data-dashboards_ci data-dashboards_default}" ;;
    *"--profile ci run"*) echo "${STUB_CI_OUT:-Done. PASS=3 WARN=0 ERROR=0 SKIP=0}"; exit "${STUB_CI_RC:-0}" ;;
    *" pytest "*) echo "2 passed"; exit "${STUB_PYTEST_RC:-0}" ;;
    *) exit 0 ;;
esac
STUB
cat > "$work/publish" <<'STUB'
#!/usr/bin/env bash
echo "publish $*" >> "$STUB_LOG"
[[ "${STUB_PUBLISH_RC:-0}" == 0 ]] || echo "NOT PUBLISHABLE: stub"
exit "${STUB_PUBLISH_RC:-0}"
STUB
chmod +x "$work/bin/docker" "$work/publish"
printf 'x' > "$work/secret"

# check <name> <want rc> <want text> [env...]: runs test-changed.sh with the given env.
check() {
    local name=$1 want_rc=$2 want_text=$3 rc=0
    shift 3
    : > "$work/log"
    env PATH="$work/bin:$PATH" STUB_LOG="$work/log" PUBLISH_CHECK="$work/publish" \
        CI_SECRET_FILE="$work/secret" CHANGED_FILES="pipelines/dbt/models/marts/x.sql" "$@" \
        "$repo/scripts/test-changed.sh" > "$work/out" 2>&1 || rc=$?
    if [[ $rc -ne $want_rc ]] || ! grep -q -- "$want_text" "$work/out"; then
        echo "FAIL $name: rc $rc (want $want_rc), output:"
        sed 's/^/    /' "$work/out"
        failures=$((failures + 1))
    else
        echo "ok   $name"
    fi
}

check "everything green passes" 0 "verdict: pass"
check "a refresh running at the start means rerun" 3 "verdict: rerun" STUB_ACTIVE=run-1
check "a refresh starting meanwhile means rerun" 3 "verdict: rerun" STUB_SINCE=run-2
check "no production state fails and points to the full suite" 1 "full suite" \
    STUB_CI_RC=4 STUB_CI_OUT="no usable production state: no production manifest"
check "a role other than ci_builder is refused" 1 "isn't running as ci_builder" STUB_CI_RC=3
check "a dbt failure fails" 1 "verdict: fail: dbt" STUB_CI_RC=1
check "a publish problem fails even during a refresh" 1 "verdict: fail: the publish" \
    STUB_PUBLISH_RC=1 STUB_ACTIVE=run-1
check "no CI role yet stops before anything runs" 2 "create-ci-role.sh" CI_SECRET_FILE="$work/none"
check "postgres not on the CI network stops it" 2 "create-ci-role.sh" STUB_NETWORKS="data-dashboards_default"

# The publish check runs even when dbt failed.
check "publish check after a dbt failure" 1 "verdict: fail" STUB_CI_RC=1
grep -q "^publish" "$work/log" || { echo "FAIL publish check skipped after a dbt failure"; failures=$((failures + 1)); }

# A docs-only change runs no unit tests; a CI schema id is passed to the ci container.
check "docs only: no unit tests" 0 "none cover these files" CHANGED_FILES="docs/notes.md"
grep -q " pytest " "$work/log" && { echo "FAIL pytest ran for a docs-only change"; failures=$((failures + 1)); }
grep -q -- "--profile ci run --rm --no-deps -T ci" "$work/log" \
    || { echo "FAIL the ci service wasn't run with --no-deps"; failures=$((failures + 1)); }
grep -qE "compose (up|restart|start|stop|down)|backup" "$work/log" \
    && { echo "FAIL test-changed touched a service"; failures=$((failures + 1)); }

if [[ $failures -gt 0 ]]; then
    echo "$failures failed"
    exit 1
fi
echo "all passed"
