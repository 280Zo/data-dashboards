#!/usr/bin/env bash
# One targeted go-live of the committed platform code (README: Fast workflow):
#   1. stops unless the working tree is clean (commit first) and no refresh is running;
#   2. works out the refresh from what changed: every dbt model changed against the saved
#      production state plus all its children (state:modified+), before anything is built;
#   3. builds the pipelines image only when its code changed, then
#      `docker compose up -d --wait --no-deps pipelines dagster-webserver dagster-daemon`
#      (with --force-recreate when the instance's sources or packs changed since the last
#      deploy: they're mounted, so no build);
#   4. stops if a refresh saved new production state meanwhile; else ONE refresh run of exactly
#      those assets, the dashboard data generation and the warm-up;
#   5. reports the run, its checks, the warm-up, the access gate (superset/check_access.py: no
#      anonymous access, the viewer login's reach) and the host port.
# Never a full refresh, never a source pull, never backup or any other service.
#
#   scripts/go-live.sh [--assets k1,k2] [--no-refresh] [--dry-run]
#
# --assets: extra asset keys, for changes outside dbt (Python assets). SUPERSET_URL: the host
# address to probe (default http://127.0.0.1:${SUPERSET_PORT:-8088}). HEAVY_QUEUE: optional command prefix
# for the image build. Exit: 0 live and checked, 1 a check failed, 2 stopped before changing
# anything (or before the refresh).
set -uo pipefail

cd "$(dirname "$0")/.."

assets="" no_refresh=0 dry_run=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --assets) assets=${2:-}; shift 2 ;;
        --no-refresh) no_refresh=1; shift ;;
        --dry-run) dry_run=1; shift ;;
        --full) echo "go-live never runs a full refresh; name the assets with --assets." >&2; exit 2 ;;
        *) echo "go-live: unknown option $1" >&2; exit 2 ;;
    esac
done

services=(pipelines dagster-webserver dagster-daemon)
heavy() { if [[ -n "${HEAVY_QUEUE:-}" ]]; then $HEAVY_QUEUE "$@"; else "$@"; fi; }
helper() { PYTHONPATH=pipelines python3 -m data_dashboards.devtools.golive "$@"; }
stop() { echo "go-live: $*" >&2; exit 2; }
declare -A report

# pipelines.env (the settings compose hands the code location) must match .env and the
# manifests before compose reads it; a .env it can't read stops here, before any change.
scripts/sync --env-only >&2 || stop "scripts/sync failed (see above); fix .env or the manifests first."
# An empty list means the demo (template P7): never deploy an install onto it by accident.
helper enabled-lists >/dev/null || exit 2
helper services "${services[@]}" >/dev/null || exit 2
[[ -z "$(git status --porcelain)" ]] || stop "the working tree has changes; commit first."
head=$(git rev-parse HEAD)
active=$(docker compose exec -T dagster-webserver python - active \
    < pipelines/data_dashboards/devtools/dagster_runs.py) || stop "can't ask Dagster (is the stack up?)"
[[ -z "$active" ]] || stop "a refresh is running ($active); try again when it's done."

# What's deployed, and what changed since.
label='{{ index .Config.Labels "org.opencontainers.image.revision" }}'
deployed=$(docker inspect --format "$label" "$(docker compose ps -q pipelines)" 2>/dev/null)
[[ "$deployed" =~ ^[0-9a-f]{7,40}$ ]] || deployed=unknown
changed=()
if [[ $deployed != unknown ]]; then
    mapfile -t changed < <(git diff --name-only "$deployed" "$head")
    [[ ${#changed[@]} -eq 1 && -z "${changed[0]}" ]] && changed=()
    python_changes=$(helper non-dbt "${changed[@]}")
    if [[ -n "$python_changes" && -z "$assets" && $no_refresh -eq 0 ]]; then
        stop "platform code outside dbt changed ($python_changes): name its assets with --assets, or use --no-refresh."
    fi
else
    echo "note: the running image has no revision label; Python changes can't be listed (use --assets if needed)."
fi

# The refresh, worked out now (before any build) from the saved production state.
# shellcheck disable=SC2016  # expanded inside the container
ls_runner='set -eu
[ -s /state/manifest.json ] || { echo "NO_STATE"; exit 4; }
echo "STATE_SHA $(sha256sum /state/manifest.json | cut -d" " -f1)"
mkdir -p /tmp/state && cp /state/manifest.json /tmp/state/manifest.json
python -m data_dashboards.devtools.dbt_workdir /tmp /src/dbt /opt/instance/seeds >/dev/null
cd /tmp/dbt && ETL_DB_PASSWORD=parse-only dbt --quiet deps --profiles-dir . >/dev/null
ETL_DB_PASSWORD=parse-only dbt --quiet --no-use-colors ls --profiles-dir . \
    --select state:modified+ --state /tmp/state --resource-type model seed snapshot --output json'
selection=$(docker compose --profile ci run --rm --no-deps -T ci sh -c "$ls_runner" 2>&1)
ls_rc=$?
state_sha=$(sed -n 's/^STATE_SHA //p' <<< "$selection" | head -n 1)
if [[ $ls_rc -eq 4 ]]; then
    echo "note: no production state saved yet; only --assets are refreshed this time."
    selection=""
elif [[ $ls_rc -ne 0 ]]; then
    tail -n 5 <<< "$selection" >&2
    stop "couldn't work out the changed models (dbt ls)."
fi
# The instance's sources and packs are mounted, not built in: when they changed since the last
# deploy, the services are recreated (compose wouldn't for a mounted file) without a build, and
# their migrations are applied (warehouse_schema), as for the platform's.
instance_dir=$(helper instance-dir) || stop "can't read INSTANCE_DIR from .env."
instance_fp=$(helper instance-fingerprint "$instance_dir") || stop "can't read the instance folder."
deployed_fp=$(docker compose exec -T pipelines cat /opt/app/state/deployed_instance 2>/dev/null \
    || echo unknown)
recreate=no
helper needs-recreate "$deployed_fp" "$instance_fp" && recreate=yes
migrations=0
printf '%s\n' "${changed[@]}" \
    | grep -qE '^pipelines/data_dashboards/((sources|packs)/[^/]+/)?migrations/' && migrations=1
[[ $recreate == yes ]] && migrations=1
keys=$(helper keys "$migrations" "$assets" <<< "$selection") || exit 2
[[ $no_refresh -eq 1 ]] && keys=""
build=no
helper needs-build "$deployed" "$head" "${changed[@]}" && build=yes

if [[ $dry_run -eq 1 ]]; then
    echo "dry run: deployed $deployed, head ${head:0:12}, build $build, instance code changed $recreate"
    echo "dry run: refresh ${keys:-nothing}"
    exit 0
fi

# Build only when the code changed, then bring up the three services (never anything else).
if [[ $build == yes ]]; then
    DD_REVISION=$head heavy docker compose build pipelines >/dev/null \
        || { echo "go-live: the image didn't build; nothing was restarted." >&2; exit 1; }
    report[build]="yes (${head:0:7})"
else
    report[build]="not needed (running ${deployed:0:7})"
fi
up_flags=(-d --wait --no-deps)
[[ $recreate == yes ]] && up_flags+=(--force-recreate)
docker compose up "${up_flags[@]}" "${services[@]}" >/dev/null 2>&1 \
    || { echo "go-live: the services didn't come up healthy." >&2; exit 1; }
report[services]="${services[*]} up"
[[ $recreate == yes ]] && report[services]+=" (recreated: instance code changed)"
printf '%s\n' "$instance_fp" | docker compose exec -T pipelines sh -c 'cat > /opt/app/state/deployed_instance'
running=$(docker inspect --format "$label" "$(docker compose ps -q pipelines)" 2>/dev/null)
if [[ "$running" =~ ^[0-9a-f]{7,40}$ ]]; then
    # The dbt step saves production state only for this revision (prod_state.py).
    printf '%s\n' "$running" | docker compose exec -T pipelines sh -c 'cat > /opt/app/state/deployed_revision'
fi

# Stop if a refresh saved new production state since the selection: it may be stale.
if [[ -n "$state_sha" ]]; then
    now_sha=$(docker compose exec -T pipelines sha256sum /opt/app/state/manifest.json | cut -d' ' -f1)
    [[ "$now_sha" == "$state_sha" ]] \
        || stop "the production state changed since the selection (a refresh finished); run go-live again."
fi

failed=0
run_id=""
if [[ -n "$keys" ]]; then
    # The refresh sensor may have started a run since the first check (after the restart, say):
    # two runs building the same models at once would fight over their tables.
    active=$(docker compose exec -T dagster-webserver python - active \
        < pipelines/data_dashboards/devtools/dagster_runs.py) || stop "can't ask Dagster (is the stack up?)"
    [[ -z "$active" ]] || stop "a refresh started after the deploy ($active); the new code is up, run go-live again when it's done."
    read -r -a key_list <<< "$keys"
    # In pipelines: it loads the definitions, which need the instance folder (mounted there
    # only) and the dbt manifest parsed with it; it asks the webserver over GraphQL.
    launched=$(docker compose exec -T -e DAGSTER_GRAPHQL_HOST=dagster-webserver pipelines \
        /usr/local/bin/entrypoint.sh python - \
        "go-live-${head:0:7}" "${key_list[@]}" < pipelines/data_dashboards/devtools/launch_refresh.py 2>/dev/null)
    launch_rc=$?
    summary=$(tail -n 1 <<< "$launched")
    read -r run_id status checks failed_checks observed < <(python3 -c '
import json, sys
s = json.loads(sys.argv[1] or "{}")
print(s.get("run_id", "-"), s.get("status", s.get("error", "ERROR").replace(" ", "_")), s.get("checks", 0),
      ",".join(s.get("failed_checks", [])) or "-", ",".join(s.get("observation_tests", [])) or "-")' "$summary" 2>/dev/null || echo "- ERROR 0 - -")
    report[refresh]="$status (${#key_list[@]} assets, run ${run_id:0:8})"
    report[checks]="$checks checks, failed: $failed_checks; dbt tests logged as observations (fail the run if they fail): $observed"
    [[ $launch_rc -eq 0 && $status == SUCCESS ]] || failed=1
else
    report[refresh]="nothing to refresh"
fi

if [[ "$run_id" =~ ^[0-9a-f-]{36}$ ]]; then
    # As the warehouse writer, in the pipelines container: never as the Postgres superuser.
    report[warm-up]=$(docker compose exec -T pipelines /usr/local/bin/entrypoint.sh \
        python -m data_dashboards.devtools.warmup_status "$run_id" 2>/dev/null | tail -n 1)
fi

# The access gate, from the Superset image (it reads the viewer's password from its own secret).
access_out=$(docker compose exec -T superset python /app/platform/check_access.py 2>&1)
access_rc=$?
line=$(tail -n 1 <<< "$access_out")
report[access]=${line:-no answer}
[[ $access_rc -eq 0 && "$line" =~ ^([0-9]+)\ of\ ([0-9]+)\ checks\ as\ expected$ \
   && ${BASH_REMATCH[1]} == "${BASH_REMATCH[2]}" ]] || failed=1

url=${SUPERSET_URL:-http://127.0.0.1:${SUPERSET_PORT:-8088}}
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 30 "$url/health")
report[host port]=$code
[[ $code == 200 ]] || failed=1

report[revision]=${head:0:12}
for k in revision build services refresh checks warm-up access "host port"; do
    [[ -n "${report[$k]:-}" ]] && echo "$k: ${report[$k]}"
done
exit $failed
