#!/usr/bin/env bash
# Tests what changed, in seconds to minutes (README: Fast workflow), against the running stack:
#   1. dbt build --select state:modified+ --defer against the saved production state, into
#      throwaway ci_<id>_* schemas as ci_builder (it can't write production; dropped afterwards);
#   2. the unit tests and shell tests that cover the changed files;
#   3. the publish check.
# A refresh that runs meanwhile (allowed) makes the verdict "rerun". The full suite stays the
# pre-save gate. Never starts or restarts a service.
#
#   scripts/test-changed.sh [denylist-file]
#
# HEAVY_QUEUE: optional command prefix for the heavy steps (image build, test containers), for a
# machine that queues them. PUBLISH_DENYLIST: the publish check's denylist (or the argument).
# Exit: 0 pass, 1 fail, 2 can't run, 3 rerun.
set -uo pipefail

cd "$(dirname "$0")/.."

# Test hooks: CHANGED_FILES (newline-separated) instead of git; PUBLISH_CHECK instead of the script.
publish_check=${PUBLISH_CHECK:-scripts/check-publishable.sh}
ci_secret=${CI_SECRET_FILE:-secrets/ci_db_password}
denylist=${1:-${PUBLISH_DENYLIST:-}}
image=data-dashboards/pipelines:test

stamp() { date -u +%s; }
heavy() { if [[ -n "${HEAVY_QUEUE:-}" ]]; then $HEAVY_QUEUE "$@"; else "$@"; fi; }
helper() { PYTHONPATH=pipelines python3 -m data_dashboards.devtools.changed "$@"; }
# compose needs this checkout's pipelines.env (generated, gitignored) before any call.
scripts/sync --env-only >&2 || { echo "test-changed: scripts/sync failed (see above)" >&2; exit 2; }
runs() {
    docker compose exec -T dagster-webserver python - "$@" \
        < pipelines/data_dashboards/devtools/dagster_runs.py
}

t0=$(stamp)
# The instance folder (INSTANCE_DIR in .env, else ./instance-example): its own Git repo's
# changes count too (instance:<path>), and its tests run in a run of their own (step 2).
instance_dir=$(PYTHONPATH=pipelines python3 -m data_dashboards.devtools.golive instance-dir) \
    || { echo "test-changed: can't read INSTANCE_DIR from .env." >&2; exit 2; }
if [[ -n "${CHANGED_FILES+set}" ]]; then
    mapfile -t changed <<< "$CHANGED_FILES"
else
    mapfile -t changed < <(helper files "$instance_dir")
fi
[[ ${#changed[@]} -eq 1 && -z "${changed[0]}" ]] && changed=()

if [[ ! -s "$ci_secret" ]]; then
    echo "test-changed: no CI role yet; run scripts/create-ci-role.sh once." >&2
    exit 2
fi
networks='{{ range $name, $_ := .NetworkSettings.Networks }}{{ $name }} {{ end }}'
project=$(PYTHONPATH=pipelines python3 -m data_dashboards.devtools.golive project-name) \
    || { echo "test-changed: can't work out the compose project's name." >&2; exit 2; }
if ! docker inspect --format "$networks" "$(docker compose ps -q postgres)" 2>/dev/null \
        | grep -qw "${project}_ci"; then
    echo "test-changed: postgres isn't on the CI network yet; run scripts/create-ci-role.sh once." >&2
    exit 2
fi
if ! active=$(runs active); then
    echo "test-changed: can't ask Dagster about refreshes (is the stack up?)." >&2
    exit 2
fi

ci_id=$(helper schema-name "$(git rev-parse HEAD 2>/dev/null || echo local)")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# The test image bakes dependencies and the dbt manifest; Python code and tests are mounted.
t_build=$(stamp)
if helper needs-image "${changed[@]}" || ! docker image inspect "$image" >/dev/null 2>&1; then
    heavy docker build -q --target test -t "$image" pipelines >/dev/null \
        || { echo "test-changed: the test image didn't build." >&2; exit 1; }
fi

# 1. dbt: changed models and their children, unchanged parents read from production.
t_dbt=$(stamp)
# shellcheck disable=SC2016  # expanded inside the container
runner='set -u
DBT_ENV_SECRET_CI_DB_PASSWORD="$(cat /run/secrets/ci_db_password)"
export DBT_ENV_SECRET_CI_DB_PASSWORD
python -m data_dashboards.devtools.ci_db check-role >/dev/null || exit 3
python - <<PY || exit 4
import sys
from pathlib import Path
from data_dashboards.prod_state import ProdStateError, read_prod_state
try:
    _, version = read_prod_state(Path("/state"))
except ProdStateError as exc:
    print(f"no usable production state: {exc}")
    sys.exit(1)
print(f"production state: revision {version[:12]}")
PY
cleanup() {
    python -m data_dashboards.devtools.ci_db drop-run "$DBT_CI_SCHEMA"
    python -m data_dashboards.devtools.ci_db sweep >/dev/null
}
trap cleanup EXIT
mkdir -p /tmp/state && cp /state/manifest.json /tmp/state/manifest.json
# The root project, the platform package beside it and the seeds laid out as the live install
# has them; packages.yml for the enabled sources and packs, the instance ones included.
python -m data_dashboards.devtools.dbt_workdir /tmp /src/dbt /opt/instance/seeds >/dev/null || exit 1
cd /tmp/dbt && dbt --quiet deps --profiles-dir . --no-send-anonymous-usage-stats >/dev/null || exit 1
PGOPTIONS="-c statement_timeout=15min" dbt --no-use-colors build --target ci \
    --profiles-dir . --select state:modified+ --defer --state /tmp/state \
    --no-send-anonymous-usage-stats'
DBT_CI_SCHEMA="$ci_id" heavy docker compose --profile ci run --rm --no-deps -T ci sh -c "$runner" \
    > "$work/dbt.log" 2>&1
dbt_rc=$?
grep -E "production state|no usable|Done\.|Nothing to do|ERROR|FAIL [0-9]|dropped" "$work/dbt.log" \
    | cut -c1-160 | tail -n 12
case $dbt_rc in
    3) echo "dbt: refused, the CI container isn't running as ci_builder." ;;
    4) echo "dbt: no usable production state; run the full suite instead (scratch)." ;;
esac

# 2. unit tests and shell tests covering the changed files.
t_tests=$(stamp)
read -r -a tests <<< "$(helper tests "${changed[@]}")"
pytest_rc=0
if [[ ${#tests[@]} -gt 0 ]]; then
    # /tmp in memory: Dagster's test instances keep their event log in SQLite there, with an
    # fsync per write; on the container's disk layer that took minutes per test and once stalled
    # the host's disk for over an hour.
    heavy docker run --rm --tmpfs /tmp:rw,exec,size=1g -v "$PWD:/repo:ro" -e REPO_ROOT=/repo \
        -v "$PWD/pipelines/data_dashboards:/opt/app/data_dashboards:ro" \
        -v "$PWD/pipelines/tests:/opt/app/tests:ro" "$image" \
        pytest -q -p no:cacheprovider "${tests[@]}" > "$work/pytest.log" 2>&1
    pytest_rc=$?
    grep -E "^FAILED|^ERROR|passed|failed" "$work/pytest.log" | cut -c1-160 | tail -n 8
else
    echo "unit tests: none cover these files"
fi
# The instance's tests, apart: they load the code location with the instance's sources and
# packs (their conftest parses dbt with its packages), which the platform's tests mustn't see.
read -r -a instance_tests <<< "$(helper instance-tests "$instance_dir" "${changed[@]}")"
if [[ ${#instance_tests[@]} -gt 0 ]]; then
    heavy docker run --rm --tmpfs /tmp:rw,exec,size=1g -v "$PWD:/repo:ro" -e REPO_ROOT=/repo \
        -v "$PWD/pipelines/data_dashboards:/opt/app/data_dashboards:ro" \
        -v "$PWD/pipelines/tests:/opt/app/tests:ro" \
        -v "$instance_dir:/opt/instance:ro" -e INSTANCE_CODE_DIR=/opt/instance "$image" \
        pytest -q -p no:cacheprovider --ignore-glob='*/integration/*' \
        "${instance_tests[@]/#//opt/instance/}" > "$work/instance.log" 2>&1 || pytest_rc=1
    echo "instance tests (${instance_tests[*]}):"
    grep -E "^FAILED|^ERROR|passed|failed" "$work/instance.log" | cut -c1-160 | tail -n 8
fi
read -r -a shell_tests <<< "$(helper shell-tests "${changed[@]}")"
for t in "${shell_tests[@]}"; do
    bash "$t" > "$work/shell.log" 2>&1 || { pytest_rc=1; echo "FAILED $t"; tail -n 5 "$work/shell.log"; }
done

# 3. the publish check, always.
t_publish=$(stamp)
"$publish_check" ${denylist:+"$denylist"} > "$work/publish.log" 2>&1
publish_rc=$?
[[ $publish_rc -ne 0 ]] && grep -E "NOT PUBLISHABLE" "$work/publish.log" | head -n 5

t_end=$(stamp)
since=$(runs since "$t0" 2>/dev/null || echo "unknown")
overlap=0
[[ -n "$active" || -n "$since" ]] && overlap=1
[[ $dbt_rc -eq 4 ]] && dbt_rc=1
result=$(helper verdict "$dbt_rc" "$pytest_rc" "$publish_rc" "$overlap")
echo "timings (s): image $((t_dbt - t_build)), dbt $((t_tests - t_dbt)), tests $((t_publish - t_tests)), publish $((t_end - t_publish)), total $((t_end - t0))"
echo "changed files ${#changed[@]}, unit test files ${#tests[@]}, CI schemas ${ci_id}_* (dropped)"
echo "verdict: $result"
case $result in
    pass) exit 0 ;;
    rerun*) exit 3 ;;
    *) exit 1 ;;
esac
