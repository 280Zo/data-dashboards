#!/usr/bin/env bash
# Tests for backup-loop.sh's encrypted export, each case one round of the real script in the
# backup image against a throwaway Postgres on its own network. Runs on the host (it needs
# Docker); it builds backup/Dockerfile as data-dashboards/backup:test and leaves nothing else
# behind:
#
#   scripts/test-backup-export.sh
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
script="$repo/scripts/backup-loop.sh"
image="${BACKUP_TEST_IMAGE:-data-dashboards/backup:test}"
run_timeout="${BACKUP_TEST_RUN_TIMEOUT:-300}"
work=$(mktemp -d "${TMPDIR:-/tmp}/bkx.XXXXXXXX")
rand=$(basename "$work" | tr -dc 'a-zA-Z0-9' | tr 'A-Z' 'a-z')
net="bkx-$rand"
pg="bkx-$rand-pg"
label="dd-backup-export-test=$rand"
failures=0

cleanup() {
    docker ps -aq --filter "label=$label" | xargs -r docker rm -f >/dev/null 2>&1 || true
    docker network rm "$net" >/dev/null 2>&1 || true
    chmod -R u+w "$work" 2>/dev/null || true
    rm -rf "$work"
}
trap cleanup EXIT

ok() { echo "ok   $1"; }
fail() { echo "FAIL $1: $2"; failures=$((failures + 1)); }

docker build -q -t "$image" "$repo/backup" >/dev/null

password="bkx-dummy-$rand-password"
printf '%s\n' "$password" > "$work/pw"
chmod 644 "$work/pw"
docker network create --label "$label" "$net" >/dev/null
docker run -d --name "$pg" --label "$label" --network "$net" \
    -e POSTGRES_PASSWORD_FILE=/run/secrets/postgres_password \
    -v "$work/pw:/run/secrets/postgres_password:ro" "$image" >/dev/null
for _ in $(seq 1 60); do
    if docker exec "$pg" pg_isready -h 127.0.0.1 -U postgres -q; then break; fi
    sleep 1
done
docker exec "$pg" createdb -U postgres warehouse
docker exec "$pg" psql -q -U postgres -d warehouse -c \
    "CREATE TABLE t(x text); INSERT INTO t VALUES ('MARKER-7f3a');"

as_me=(--user "$(id -u):$(id -g)")
docker run --rm "${as_me[@]}" -v "$work:/w" --entrypoint age-keygen "$image" \
    -o /w/key.txt 2>/dev/null
recipient=$(docker run --rm "${as_me[@]}" -v "$work:/w:ro" --entrypoint age-keygen "$image" \
    -y /w/key.txt)

# run_loop <case> [VAR=value ...]: one round of backup-loop.sh with the case's folders; the
# export defaults are on, every 0 days, keep 2. Output goes to <case>/log; returns its status.
run_loop() {
    local case=$1 name status=0
    shift
    mkdir -p "$work/$case/backups" "$work/$case/export"
    local env=(BACKUP_ONCE=1 "BACKUP_PGHOST=$pg" BACKUP_TIMEOUT_MINUTES=5
        BACKUP_EXPORT_DIR=/host/bkx-export-folder "BACKUP_EXPORT_RECIPIENT=$recipient"
        BACKUP_EXPORT_EVERY_DAYS=0 BACKUP_EXPORT_KEEP=2 "$@")
    local args=() kv
    declare -A seen=()
    # Last value of each variable wins.
    for (( i=${#env[@]}-1; i>=0; i-- )); do
        kv=${env[$i]}
        [[ -n "${seen[${kv%%=*}]:-}" ]] && continue
        seen[${kv%%=*}]=1
        args+=(-e "$kv")
    done
    name="bkx-$rand-run-$case-$(date +%s%N)"
    # docker run passes TERM to the script, which as PID 1 ignores it; -k kills the client.
    timeout -k 10 "$run_timeout" docker run --rm --name "$name" --label "$label" "${as_me[@]}" \
        --network "$net" "${args[@]}" \
        -v "$work/pw:/run/secrets/postgres_password:ro" \
        -v "$work/$case/backups:/backups" -v "$work/$case/export:/export" \
        -v "$script:/scripts/backup-loop.sh:ro" \
        --entrypoint /bin/sh "$image" /scripts/backup-loop.sh >>"$work/$case/log" 2>&1 \
        || status=$?
    docker rm -f "$name" >/dev/null 2>&1 || true
    return "$status"
}

# Makes the case's dumps two days old, so the next round writes a new one.
age_dumps() {
    find "$work/$1/backups" -maxdepth 1 -name 'warehouse-*.dump' -exec touch -d '2 days ago' {} +
    sleep 1
}

count() { find "$1" -maxdepth 1 -name "$2" | wc -l; }
everything() { find "$1" -mindepth 1 -maxdepth 1 | wc -l; }

# exports_encrypted and local_dump_still_written
status=0; run_loop main || status=$?
exp="$work/main/export"
problems=()
[[ $status -eq 0 ]] || problems+=("exit $status")
[[ $(count "$exp" 'warehouse-*.dump.age') -eq 1 ]] || problems+=("not one .age")
[[ $(count "$exp" 'warehouse-*.dump.age.sha256') -eq 1 ]] || problems+=("not one .sha256")
[[ $(everything "$exp") -eq 2 ]] || problems+=("other files in export")
enc=$(find "$exp" -maxdepth 1 -name 'warehouse-*.dump.age' | head -n 1)
if [[ -n "$enc" ]]; then
    (cd "$exp" && sha256sum -c --quiet "$(basename "$enc").sha256") >/dev/null 2>&1 \
        || problems+=("sha256sum -c failed")
    grep -q "^$(basename "$enc")\$" <(cut -d' ' -f3- "$enc.sha256") \
        || problems+=(".sha256 doesn't name the bare file")
    [[ $(head -c 21 "$enc") == "age-encryption.org/v1" ]] || problems+=("no age header")
    [[ $(grep -c MARKER-7f3a "$enc" || true) -eq 0 ]] || problems+=("plaintext marker found")
    docker run --rm "${as_me[@]}" -v "$work:/w" --entrypoint age "$image" \
        -d -i /w/key.txt -o /w/restored.dump "/w/main/export/$(basename "$enc")" \
        || problems+=("age -d failed")
    docker cp "$work/restored.dump" "$pg:/tmp/restored.dump" >/dev/null
    docker exec "$pg" createdb -U postgres restore_check
    docker exec "$pg" pg_restore -U postgres -d restore_check --no-owner /tmp/restored.dump \
        || problems+=("pg_restore failed")
    got=$(docker exec "$pg" psql -tA -U postgres -d restore_check -c 'SELECT x FROM t' || true)
    [[ "$got" == MARKER-7f3a ]] || problems+=("restored row is '$got'")
fi
if (( ${#problems[@]} == 0 )); then ok exports_encrypted
else fail exports_encrypted "$(IFS=';'; echo "${problems[*]}")"; fi
if [[ $(count "$work/main/backups" 'warehouse-*.dump') -eq 1 ]]; then ok local_dump_still_written
else fail local_dump_still_written "expected one dump in backups/"; fi

# expect_skipped <case> <log text>: nothing in export, one dump, exit 0, log has the text.
expect_skipped() {
    local case=$1 text=$2 status=$3 problems=()
    [[ $status -eq 0 ]] || problems+=("exit $status")
    [[ $(everything "$work/$case/export") -eq 0 ]] || problems+=("export not empty")
    [[ $(count "$work/$case/backups" 'warehouse-*.dump') -eq 1 ]] || problems+=("no dump")
    if [[ -n "$text" ]]; then
        grep -qF -- "$text" "$work/$case/log" || problems+=("log lacks: $text")
    fi
    if (( ${#problems[@]} == 0 )); then ok "$case"
    else fail "$case" "$(IFS=';'; echo "${problems[*]}")"; fi
}

status=0; run_loop off_when_dir_empty BACKUP_EXPORT_DIR= || status=$?
expect_skipped off_when_dir_empty "" "$status"
if grep -qi export "$work/off_when_dir_empty/log"; then
    fail off_when_dir_empty_log "log mentions the export"
else ok off_when_dir_empty_log; fi

status=0; run_loop skips_bad_recipient BACKUP_EXPORT_RECIPIENT=abc || status=$?
expect_skipped skips_bad_recipient "BACKUP_EXPORT_RECIPIENT is not an age public key" "$status"

status=0; run_loop skips_missing_recipient BACKUP_EXPORT_RECIPIENT= || status=$?
expect_skipped skips_missing_recipient "BACKUP_EXPORT_RECIPIENT is not an age public key" \
    "$status"

# Right shape, wrong checksum: age itself refuses it, and no partial is left.
status=0
run_loop fails_cleanly "BACKUP_EXPORT_RECIPIENT=age1$(printf 'q%.0s' $(seq 1 58))" || status=$?
expect_skipped fails_cleanly "backup export failed; will retry with the next dump" "$status"

mkdir -p "$work/skips_unwritable_dir/export"
chmod 555 "$work/skips_unwritable_dir/export"
status=0; run_loop skips_unwritable_dir || status=$?
expect_skipped skips_unwritable_dir "/host/bkx-export-folder" "$status"

problems=()
for round in 1 2 3; do
    status=0; run_loop keeps_newest || status=$?
    [[ $status -eq 0 ]] || problems+=("round $round exit $status")
    age_dumps keeps_newest
done
[[ $(count "$work/keeps_newest/export" 'warehouse-*.dump.age') -eq 2 ]] || problems+=("not two .age")
[[ $(count "$work/keeps_newest/export" 'warehouse-*.dump.age.sha256') -eq 2 ]] \
    || problems+=("not two .sha256")
[[ $(everything "$work/keeps_newest/export") -eq 4 ]] || problems+=("other files in export")
[[ $(count "$work/keeps_newest/backups" 'warehouse-*.dump') -eq 3 ]] || problems+=("not 3 dumps")
if (( ${#problems[@]} == 0 )); then ok keeps_newest
else fail keeps_newest "$(IFS=';'; echo "${problems[*]}")"; fi

problems=()
for round in 1 2; do
    status=0; run_loop waits_every_days BACKUP_EXPORT_EVERY_DAYS=7 || status=$?
    [[ $status -eq 0 ]] || problems+=("round $round exit $status")
    age_dumps waits_every_days
done
[[ $(count "$work/waits_every_days/export" 'warehouse-*.dump.age') -eq 1 ]] \
    || problems+=("not one .age")
[[ $(count "$work/waits_every_days/backups" 'warehouse-*.dump') -eq 2 ]] || problems+=("not 2 dumps")
if (( ${#problems[@]} == 0 )); then ok waits_every_days
else fail waits_every_days "$(IFS=';'; echo "${problems[*]}")"; fi

if grep -qF -e "$password" -e AGE-SECRET-KEY "$work"/*/log; then
    fail log_has_no_secret "a log holds the postgres password or the age private key"
else ok log_has_no_secret; fi

if (( failures > 0 )); then
    echo "$failures test(s) failed"
    exit 1
fi
echo "all passed"
