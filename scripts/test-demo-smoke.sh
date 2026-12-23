#!/usr/bin/env bash
# Tests for demo-smoke.sh's guards with docker stubbed on PATH (nothing started): every docker
# call names project dd-demo-smoke with ports 18088 and 13000 and its own image names; `down -v`
# never reaches another project; backup is never started; a refusal touches nothing; a failure
# still cleans up. Runs on the host:
#
#   scripts/test-demo-smoke.sh
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
failures=0

# A committed copy of this working tree, so demo-smoke.sh's `git archive HEAD` sees it.
mkdir -p "$work/src"
(cd "$repo" && tar -cf - --exclude=.git --exclude=__pycache__ --exclude=target \
    --exclude=dbt_packages --exclude=secrets --exclude=backups --exclude=.env \
    --exclude=pipelines.env --exclude=superset-packs.json --exclude=compose.override.yaml .) \
    | tar -xf - -C "$work/src"
git -C "$work/src" init -q
git -C "$work/src" add -A
git -C "$work/src" -c user.name=t -c user.email=t@example.invalid commit -q -m copy

# The stub keeps its log and its answers in files: demo-smoke.sh runs compose with an empty
# environment (env -i), which would drop any STUB_* variable.
mkdir -p "$work/bin"
cat > "$work/bin/docker" <<STUB
#!/usr/bin/env bash
state="$work"
STUB
cat >> "$work/bin/docker" <<'STUB'
{ printf 'CALL'; printf ' %s' "$@"; printf ' | project=%s file=%s ports=%s,%s\n' \
    "${COMPOSE_PROJECT_NAME:-}" "${COMPOSE_FILE:-}" "${SUPERSET_PORT:-}" "${DAGSTER_PORT:-}"; } \
    >> "$state/log"
case " $* " in
    *" ps -a -q "*) cat "$state/leftover" ;;
    *" psql "*) cat "$state/refresh" ;;
    *" superset python - "*) cat > /dev/null; echo "4 of 4 pages ok" ;;
    *" image inspect "*) exit 1 ;;
esac
exit 0
STUB
chmod 0755 "$work/bin/docker"

# run [VAR=value ...]: STUB_LEFTOVER and STUB_REFRESH set the stub's answers; any other
# assignment goes to demo-smoke.sh's environment.
run() {
    local rc=0 leftover="" refresh=success args=()
    for a in "$@"; do
        case "$a" in
            STUB_LEFTOVER=*) leftover=${a#*=} ;;
            STUB_REFRESH=*) refresh=${a#*=} ;;
            *) args+=("$a") ;;
        esac
    done
    : > "$work/log"
    echo "$leftover" > "$work/leftover"
    echo "$refresh" > "$work/refresh"
    env PATH="$work/bin:$PATH" TMPDIR="$work" "${args[@]}" \
        "$work/src/scripts/demo-smoke.sh" ${SMOKE_ARGS:-} > "$work/out" 2>&1 || rc=$?
    echo "$rc"
}

check() {
    if [[ $2 == yes ]]; then
        echo "ok   $1"
    else
        echo "FAIL $1; output and docker calls:"
        sed 's/^/    /' "$work/out" "$work/log"
        failures=$((failures + 1))
    fi
}

compose_calls() { grep '^CALL compose' "$work/log" || true; }
other_compose() { compose_calls | grep -v ' -p dd-demo-smoke ' || true; }

# 1. A passing run: every compose call is the smoke's project, ports and images; one down -v.
rc=$(run)
check "a passing run exits 0" "$([[ $rc == 0 ]] && grep -q 'demo-smoke: passed' "$work/out" && echo yes)"
# setup.sh's own `up` takes the project from COMPOSE_PROJECT_NAME; the script's calls add -p.
check "every compose call of the script names -p dd-demo-smoke" \
    "$([[ -n $(compose_calls) && -z $(other_compose | grep -v '^CALL compose up -d --wait --build ') ]] && echo yes)"
check "every compose call has the project, ports, override and smoke images" \
    "$([[ -z $(compose_calls | grep -v '| project=dd-demo-smoke file=compose.yaml:compose.override.yaml:compose.smoke.yaml ports=18088,13000$') ]] && echo yes)"
check "the five services start, never backup" "$(grep -q '^CALL compose up -d --wait --build postgres pipelines dagster-webserver dagster-daemon superset | project=dd-demo-smoke ' "$work/log" \
    && ! grep -E '^CALL compose.* up .*backup' "$work/log" >/dev/null && echo yes)"
check "down -v runs once, for dd-demo-smoke" \
    "$([[ $(grep -c ' down ' "$work/log") == 1 ]] && grep -q 'compose -p dd-demo-smoke down -v --remove-orphans' "$work/log" && echo yes)"
check "the leftovers sweep filters by the project's label only" "$([[ -z $(grep -E '^CALL (volume|network) ls' "$work/log" | grep -v 'label=com.docker.compose.project=dd-demo-smoke') ]] \
    && grep -q '^CALL volume ls' "$work/log" && echo yes)"
check "the temporary copy is gone" "$([[ -z $(ls -d "$work"/dd-demo-smoke.* 2>/dev/null) ]] && echo yes)"

# 2. Another COMPOSE_PROJECT_NAME is refused before any docker call.
rc=$(run COMPOSE_PROJECT_NAME=legacy-platform)
check "another project name is refused, no docker call" \
    "$([[ $rc == 2 && ! -s $work/log ]] && grep -q 'refused' "$work/out" && echo yes)"

# 3. A leftover project is refused (nothing started, nothing removed); --clean removes only it.
rc=$(run STUB_LEFTOVER=abc123)
check "a leftover project is refused" "$([[ $rc == 2 ]] && ! grep -qE ' up | down | rm ' "$work/log" && echo yes)"
rc=$(SMOKE_ARGS=--clean run STUB_LEFTOVER=abc123)
check "--clean removes the project's labeled leftovers only" "$([[ $rc == 0 ]] \
    && grep -q '^CALL rm -f abc123' "$work/log" && ! grep -q ' up ' "$work/log" \
    && [[ -z $(grep -E '^CALL (ps|volume ls|network ls)' "$work/log" | grep -v 'label=com.docker.compose.project=dd-demo-smoke') ]] && echo yes)"

# 4. A failed first refresh fails the run and still removes the project.
rc=$(run STUB_REFRESH=failure)
check "a failed refresh exits 1 and still runs down -v" "$([[ $rc == 1 ]] \
    && grep -q 'ended failure' "$work/out" && grep -q 'compose -p dd-demo-smoke down -v' "$work/log" && echo yes)"

# 5. --keep leaves it running: no down, and says how to remove it.
rc=$(SMOKE_ARGS=--keep run)
check "--keep leaves the project and names --clean" "$([[ $rc == 0 ]] && ! grep -q ' down ' "$work/log" \
    && grep -q 'demo-smoke.sh --clean' "$work/out" && echo yes)"

# 6. The copy's own compose file renames every built image.
check "the smoke compose file renames every image" "$(grep -q 'image: \$PROJECT/pipelines:local' "$repo/scripts/demo-smoke.sh" \
    && [[ $(grep -c 'image: \$PROJECT/' "$repo/scripts/demo-smoke.sh") == 6 ]] && echo yes)"

if [[ $failures -gt 0 ]]; then
    echo "$failures failed"
    exit 1
fi
echo "all passed"
