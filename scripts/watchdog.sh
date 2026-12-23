#!/bin/bash
# Supervisor between tini (PID 1) and a long-running service:
#
#     watchdog.sh PROBE... -- COMMAND...
#
# Runs COMMAND as a child and runs PROBE every WATCHDOG_INTERVAL seconds. After
# WATCHDOG_FAILURES failed probes in a row it stops the child (WATCHDOG_STOP_SIGNAL, then
# SIGKILL after WATCHDOG_KILL_AFTER seconds) and exits 70; the container stops and Docker's
# `restart: unless-stopped` starts it again. Docker never restarts an unhealthy container by
# itself, and a frozen process never acts on SIGTERM, so this needs no Docker socket and no
# extra service. Signals the container gets are passed to the child; the child's own exit
# status is passed through. WATCHDOG_ENABLED=false runs COMMAND unchanged.
#
# Exit codes: the child's status when it exits; 70 after a hang stop; 64 on a bad setting.
# Log lines (stderr, "watchdog:") hold counts, exit codes and actions, never setting values.
set -uo pipefail

log() { echo "watchdog: $*" >&2; }
refuse() { log "$*"; exit 64; }

probe=()
cmd=()
seen_separator=false
for arg in "$@"; do
    if ! $seen_separator && [[ $arg == -- ]]; then
        seen_separator=true
    elif $seen_separator; then
        cmd+=("$arg")
    else
        probe+=("$arg")
    fi
done
$seen_separator && ((${#probe[@]} > 0)) && ((${#cmd[@]} > 0)) \
    || refuse "usage: watchdog.sh PROBE... -- COMMAND..."

case "${WATCHDOG_ENABLED:-true}" in
    true) ;;
    false) exec "${cmd[@]}" ;;
    *) refuse "WATCHDOG_ENABLED must be true or false" ;;
esac

# Sets the named global to the setting's value, or refuses to start.
setting() {
    local name=$1 default=$2 min=$3 max=$4 value
    value=${!name-$default}
    [[ $value =~ ^[0-9]{1,5}$ ]] && ((10#$value >= min && 10#$value <= max)) \
        || refuse "$name must be a whole number from $min to $max"
    printf -v "${name,,}" '%d' "$((10#$value))"
}
setting WATCHDOG_INTERVAL 60 1 3600
setting WATCHDOG_FAILURES 5 1 100
setting WATCHDOG_START_SECONDS 120 0 3600
setting WATCHDOG_PROBE_TIMEOUT 30 1 600
setting WATCHDOG_KILL_AFTER 30 1 600
interval=$watchdog_interval failures=$watchdog_failures start=$watchdog_start_seconds
probe_timeout=$watchdog_probe_timeout kill_after=$watchdog_kill_after

stop_signal=${WATCHDOG_STOP_SIGNAL-TERM}
[[ $stop_signal =~ ^(TERM|INT|QUIT|HUP)$ ]] \
    || refuse "WATCHDOG_STOP_SIGNAL must be one of TERM INT QUIT HUP"

read -ra ok_codes <<< "${WATCHDOG_OK_CODES-0}"
((${#ok_codes[@]} > 0)) || refuse "WATCHDOG_OK_CODES must list exit codes from 0 to 255"
for code in "${ok_codes[@]}"; do
    [[ $code =~ ^[0-9]{1,3}$ ]] && ((10#$code <= 255)) \
        || refuse "WATCHDOG_OK_CODES must list exit codes from 0 to 255"
done

state=${WATCHDOG_STATE_DIR:-/tmp/watchdog}
mkdir -p "$state" || refuse "WATCHDOG_STATE_DIR can't be created"
# Waits read from this fifo, which nothing writes: no external sleep to freeze, and a signal
# ends the wait at once.
tick=$state/tick
rm -f "$tick" && mkfifo "$tick" || refuse "WATCHDOG_STATE_DIR is not writable"
echo $$ > "$state/watchdog.pid"

# Background jobs of a script start with SIGINT and SIGQUIT ignored; give the service the
# defaults back (postgres is stopped with SIGINT).
(trap - INT QUIT; exec "${cmd[@]}") &
child=$!
echo "$child" > "$state/child.pid"

timer=
probe_pid=

pass_signal() {
    local sig=$1 status
    log "SIG$sig received; passing it to the service"
    [[ -n $probe_pid ]] && kill -TERM "$probe_pid" 2>/dev/null
    [[ -n $timer ]] && kill -KILL "$timer" 2>/dev/null
    for s in TERM INT HUP QUIT; do trap "kill -s $s $child 2>/dev/null" "$s"; done
    kill -s "$sig" "$child" 2>/dev/null
    wait "$child"
    status=$?
    while kill -0 "$child" 2>/dev/null; do
        wait "$child"
        status=$?
    done
    exit "$status"
}
for s in TERM INT HUP QUIT; do trap "pass_signal $s" "$s"; done

hang_stop() {
    local waited=0
    log "stopping the service with SIG$stop_signal"
    kill -s "$stop_signal" "$child" 2>/dev/null
    while kill -0 "$child" 2>/dev/null && ((waited < kill_after)); do
        read -rt 1 <> "$tick"
        waited=$((waited + 1))
    done
    if kill -0 "$child" 2>/dev/null; then
        log "service still running after ${kill_after}s; killing it"
        kill -KILL "$child" 2>/dev/null
    fi
    wait "$child"
    log "service stopped; exiting 70 so the container restarts"
    exit 70
}

failed=0
while :; do
    (read -rt "$interval" <> "$tick") &
    timer=$!
    finished=
    wait -n -p finished "$child" "$timer"
    status=$?
    if [[ $finished == "$child" ]]; then
        kill -KILL "$timer" 2>/dev/null
        exit "$status"
    fi
    timer=
    ((SECONDS < start)) && continue

    timeout -s KILL "$probe_timeout" "${probe[@]}" < /dev/null > /dev/null &
    probe_pid=$!
    wait "$probe_pid"
    rc=$?
    probe_pid=
    ok=false
    for code in "${ok_codes[@]}"; do
        ((rc == 10#$code)) && ok=true
    done
    if $ok; then
        ((failed > 0)) && log "probe passed (exit $rc) after $failed failed"
        failed=0
        continue
    fi
    failed=$((failed + 1))
    if ((rc == 137)); then
        log "probe failed (no answer within ${probe_timeout}s), $failed of $failures"
    else
        log "probe failed (exit $rc), $failed of $failures"
    fi
    if ((failed >= failures)); then
        log "$failed probes failed in a row"
        hang_stop
    fi
done
