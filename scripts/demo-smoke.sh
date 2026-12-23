#!/usr/bin/env bash
# The demo end to end, isolated from any running install (template P7.4): exports HEAD into a
# temporary folder, runs `scripts/setup.sh --demo` there as compose project dd-demo-smoke
# (ports 18088 and 13000, its own images, volumes, network and secrets), waits for the first
# refresh to succeed and for the four pages to load with data, prints the times, then removes
# the project with `docker compose down -v` (its containers, networks and volumes), its two
# image tags and the folder.
#
#   scripts/demo-smoke.sh [--keep | --clean]
#
# --keep: leave the demo running to look at (http://127.0.0.1:18088); the closing message says
#         how to remove it. --clean: remove a dd-demo-smoke project left by an earlier run, then
#         stop. SMOKE_TIMEOUT_SECONDS: how long to wait for the refresh and the pages (1800).
# Every docker call names the project dd-demo-smoke; the script refuses to run under any other
# COMPOSE_PROJECT_NAME. It never starts backup. Exit: 0 passed, 1 failed, 2 refused.
set -euo pipefail

readonly PROJECT=dd-demo-smoke
readonly SUPERSET_PORT=18088 DAGSTER_PORT=13000
readonly IMAGES=("$PROJECT/pipelines:local" "$PROJECT/superset:local")
repo="$(cd "$(dirname "$0")/.." && pwd)"
timeout_s=${SMOKE_TIMEOUT_SECONDS:-1800}

keep=0 clean=0
case "${1:-}" in
    "") ;;
    --keep) keep=1 ;;
    --clean) clean=1 ;;
    *) echo "demo-smoke: unknown option $1 (--keep or --clean)" >&2; exit 2 ;;
esac
if [[ -n "${COMPOSE_PROJECT_NAME:-}" && "$COMPOSE_PROJECT_NAME" != "$PROJECT" ]]; then
    echo "demo-smoke: refused: COMPOSE_PROJECT_NAME is set to another project; this script" \
         "only ever runs $PROJECT" >&2
    exit 2
fi

work=$(mktemp -d "${TMPDIR:-/tmp}/dd-demo-smoke.XXXXXX")
copy="$work/repo"

# Docker with only what the demo needs in its environment: nothing from the caller's shell
# (an install's INSTANCE_DIR, WAREHOUSE_DB, ports, ...) can reach it.
clean_env() {
    env -i PATH="$PATH" HOME="$HOME" ${DOCKER_HOST:+DOCKER_HOST="$DOCKER_HOST"} \
        ${DOCKER_CONFIG:+DOCKER_CONFIG="$DOCKER_CONFIG"} COMPOSE_PROJECT_NAME="$PROJECT" \
        SUPERSET_PORT="$SUPERSET_PORT" DAGSTER_PORT="$DAGSTER_PORT" \
        COMPOSE_FILE="$(compose_files)" "$@"
}
compose_files() {
    local files="compose.yaml"
    [[ -f "$copy/compose.override.yaml" ]] && files="$files:compose.override.yaml"
    echo "$files:compose.smoke.yaml"
}
compose() { (cd "$copy" && clean_env docker compose -p "$PROJECT" "$@"); }
remove_project() {
    echo "demo-smoke: removing project $PROJECT (containers, networks, volumes) and its images"
    if [[ -f "$copy/compose.yaml" && -d "$copy/secrets" ]]; then
        compose down -v --remove-orphans >/dev/null 2>&1 || true
    fi
    # Whatever is left (an interrupted run, --clean): only what carries this project's label.
    local label="label=com.docker.compose.project=$PROJECT" ids image
    ids=$(docker ps -a -q --filter "$label")
    [[ -z "$ids" ]] || docker rm -f $ids >/dev/null
    ids=$(docker volume ls -q --filter "$label")
    [[ -z "$ids" ]] || docker volume rm $ids >/dev/null
    ids=$(docker network ls -q --filter "$label")
    [[ -z "$ids" ]] || docker network rm $ids >/dev/null
    for image in "${IMAGES[@]}"; do
        if docker image inspect "$image" >/dev/null 2>&1; then
            docker image rm "$image" >/dev/null
        fi
    done
    return 0
}
finish() {
    local rc=$?
    if [[ $keep -eq 1 ]]; then
        echo "demo-smoke: kept running at http://127.0.0.1:$SUPERSET_PORT (folder $work)."
        echo "  Remove it with: scripts/demo-smoke.sh --clean"
    else
        remove_project
        rm -rf "$work"
    fi
    exit "$rc"
}

leftover=$(docker ps -a -q --filter "label=com.docker.compose.project=$PROJECT")
if [[ $clean -eq 1 ]]; then
    remove_project
    rm -rf "$work"
    exit 0
fi
if [[ -n "$leftover" ]]; then
    rm -rf "$work"
    echo "demo-smoke: refused: a $PROJECT project is left from an earlier run; remove it with" \
         "scripts/demo-smoke.sh --clean" >&2
    exit 2
fi
for port in "$SUPERSET_PORT" "$DAGSTER_PORT"; do
    if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
        rm -rf "$work"
        echo "demo-smoke: refused: port $port is in use" >&2
        exit 2
    fi
done
trap finish EXIT
trap 'exit 1' INT TERM

# 1. The copy: HEAD as committed, nothing else of this checkout (no .env, no secrets).
mkdir -p "$copy"
git -C "$repo" archive HEAD | tar -x -C "$copy"
cat > "$copy/compose.smoke.yaml" <<YAML
# demo-smoke.sh: this project's own image names, so it never retags an install's images.
services:
  pipelines: {image: $PROJECT/pipelines:local}
  dagster-webserver: {image: $PROJECT/pipelines:local}
  dagster-daemon: {image: $PROJECT/pipelines:local}
  superset: {image: $PROJECT/superset:local}
  ci: {image: $PROJECT/pipelines:test}
  backup: {image: $PROJECT/backup:local}
YAML
# compose.override.yaml (Superset's packs file and pages) before compose is first called, so
# every call includes it; setup.sh's own sync rewrites it from the same (demo) lists.
(cd "$copy" && clean_env scripts/sync --env-only) >/dev/null

# 2. The images (timed apart: the target is for the demo itself).
t0=$SECONDS
compose build pipelines superset >/dev/null
build_s=$((SECONDS - t0))

# 3. setup.sh --demo in the copy: .env, secrets, then the five services (never backup).
t1=$SECONDS
(cd "$copy" && clean_env scripts/setup.sh --demo) >/dev/null

# 4. The first refresh, then the pages Superset builds after it.
psql_status="select status from ops.refresh_runs where job_name = 'refresh' order by ended_at desc limit 1"
status=""
until [[ "$status" == success ]]; do
    status=$(compose exec -T postgres psql -U postgres -d warehouse -tAc "$psql_status" \
        2>/dev/null | tr -d '[:space:]') || status=""
    if [[ "$status" == failure || "$status" == degraded || "$status" == canceled ]]; then
        echo "demo-smoke: FAILED: the first refresh ended $status" >&2
        exit 1
    fi
    [[ $((SECONDS - t1)) -lt $timeout_s ]] || { echo "demo-smoke: FAILED: no refresh" \
        "succeeded within $timeout_s s" >&2; exit 1; }
    [[ "$status" == success ]] || sleep 15
done
refresh_s=$((SECONDS - t1))
pages=""
until [[ "$pages" == "4 of 4 pages ok" ]]; do
    pages=$(compose exec -T superset python - < "$copy/scripts/demo_pages_check.py" \
        2>/dev/null | tail -n 1) || pages=""
    [[ $((SECONDS - t1)) -lt $timeout_s ]] || { echo "demo-smoke: FAILED: pages not ready" \
        "within $timeout_s s (last: ${pages:-no answer})" >&2; exit 1; }
    [[ "$pages" == "4 of 4 pages ok" ]] || sleep 15
done
total_s=$((SECONDS - t1))
echo "demo-smoke: passed. Images built in ${build_s} s; the demo took ${total_s} s from setup" \
     "to four pages with data (first refresh done at ${refresh_s} s)."
