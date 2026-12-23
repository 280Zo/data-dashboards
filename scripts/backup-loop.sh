#!/bin/sh
# Daily pg_dump of the warehouse while the stack runs. Keeps the newest $BACKUP_KEEP dumps.
# With BACKUP_EXPORT_DIR set, every BACKUP_EXPORT_EVERY_DAYS it also encrypts the new dump with
# age to BACKUP_EXPORT_RECIPIENT (a public key) into /export, for the owner to upload by hand.
set -eu

KEEP="${BACKUP_KEEP:-14}"
TIMEOUT_MINUTES="${BACKUP_TIMEOUT_MINUTES:-120}"
case "$TIMEOUT_MINUTES" in
    ''|*[!0-9]*|0*) echo "BACKUP_TIMEOUT_MINUTES must be a whole number from 1 to 1440" >&2; exit 64 ;;
esac
if [ "$TIMEOUT_MINUTES" -gt 1440 ]; then
    echo "BACKUP_TIMEOUT_MINUTES must be a whole number from 1 to 1440" >&2
    exit 64
fi
# The warehouse database (WAREHOUSE_DB, template P6); dump files are named after it.
DB="${WAREHOUSE_DB:-warehouse}"
case "$DB" in
    ''|[!a-z_]*|*[!a-z0-9_]*) echo "WAREHOUSE_DB must be a plain database name" >&2; exit 64 ;;
esac
DIR="${BACKUP_DIR:-/backups}"
EXPORT="${BACKUP_EXPORT_PATH:-/export}"
PGHOST_NAME="${BACKUP_PGHOST:-postgres}"
PGPASSWORD=$(cat /run/secrets/postgres_password)
export PGPASSWORD

# Logs one line and returns 0: a bad export setting never stops the local dumps.
export_skip() {
    echo "backup export skipped: $1" >&2
}

export_dump() {
    dump=$1
    recipient="${BACKUP_EXPORT_RECIPIENT:-}"
    every_days="${BACKUP_EXPORT_EVERY_DAYS:-7}"
    export_keep="${BACKUP_EXPORT_KEEP:-2}"
    case "$recipient" in
        *[!a-z0-9]*) recipient_ok=no ;;
        *) if printf '%s\n' "$recipient" | grep -Eqx 'age1[02-9ac-hj-np-z]{58}'; then
               recipient_ok=yes
           else
               recipient_ok=no
           fi ;;
    esac
    if [ "$recipient_ok" != yes ]; then
        export_skip "BACKUP_EXPORT_RECIPIENT is not an age public key (age1...)"
        return 0
    fi
    case "$every_days" in
        ''|*[!0-9]*|0?*|????*)
            export_skip "BACKUP_EXPORT_EVERY_DAYS must be a whole number from 0 to 999"; return 0 ;;
    esac
    case "$export_keep" in
        ''|*[!0-9]*|0*|????*)
            export_skip "BACKUP_EXPORT_KEEP must be a whole number from 1 to 999"; return 0 ;;
    esac
    if [ ! -d "$EXPORT" ] || [ ! -w "$EXPORT" ]; then
        export_skip "the folder in BACKUP_EXPORT_DIR (${BACKUP_EXPORT_DIR}) is missing or not writable for this user; create it first"
        return 0
    fi
    # Leftovers from a round that was killed part way.
    rm -f -- "$EXPORT"/.$DB-*.partial

    newest=$(ls -1t "$EXPORT"/$DB-*.dump.age 2>/dev/null | head -n 1 || true)
    if [ -n "$newest" ] && [ "$every_days" -gt 0 ]; then
        since=$(( $(date +%s) - $(stat -c %Y "$newest") ))
        if [ "$since" -lt $(( every_days * 86400 )) ]; then
            return 0
        fi
    fi

    name=$(basename "$dump").age
    enc_tmp="$EXPORT/.$name.partial"
    sum_tmp="$EXPORT/.$name.sha256.partial"
    if timeout "${TIMEOUT_MINUTES}m" age -r "$recipient" -o "$enc_tmp" "$dump" \
        && hash=$(sha256sum "$enc_tmp" | cut -d ' ' -f 1) \
        && [ "${#hash}" -eq 64 ] \
        && printf '%s  %s\n' "$hash" "$name" > "$sum_tmp" \
        && mv -- "$enc_tmp" "$EXPORT/$name" \
        && mv -- "$sum_tmp" "$EXPORT/$name.sha256"; then
        echo "backup export written: $name and $name.sha256"
    else
        rm -f -- "$enc_tmp" "$sum_tmp"
        echo "backup export failed; will retry with the next dump" >&2
        return 0
    fi

    ls -1t "$EXPORT"/$DB-*.dump.age | tail -n +"$((export_keep + 1))" | while read -r old; do
        rm -f -- "$old" "$old.sha256"
    done
    for sum in "$EXPORT"/$DB-*.dump.age.sha256; do
        if [ -f "$sum" ] && [ ! -e "${sum%.sha256}" ]; then
            rm -f -- "$sum"
        fi
    done
}

# One round: a new dump if the newest is a day old, then the export. Sets round_status.
run_round() {
    round_status=0
    latest=$(ls -1t "$DIR"/$DB-*.dump 2>/dev/null | head -n 1 || true)
    dump_age=86400
    if [ -n "$latest" ]; then
        dump_age=$(( $(date +%s) - $(stat -c %Y "$latest") ))
    fi
    if [ "$dump_age" -ge 86400 ]; then
        ts=$(date -u +%Y%m%dT%H%M%SZ)
        tmp="$DIR/.$DB-$ts.dump.partial"
        if timeout "${TIMEOUT_MINUTES}m" pg_dump -h "$PGHOST_NAME" -U postgres -d "$DB" -Fc -f "$tmp"; then
            mv "$tmp" "$DIR/$DB-$ts.dump"
            echo "backup written: $DB-$ts.dump"
            ls -1t "$DIR"/$DB-*.dump | tail -n +"$((KEEP + 1))" | while read -r old; do
                rm -f -- "$old"
            done
            if [ -n "${BACKUP_EXPORT_DIR:-}" ]; then
                export_dump "$DIR/$DB-$ts.dump"
            fi
        else
            rm -f -- "$tmp"
            echo "backup failed or took over ${TIMEOUT_MINUTES} minutes; will retry next hour" >&2
            round_status=1
        fi
    fi
}

until pg_isready -h "$PGHOST_NAME" -U postgres -q; do sleep 5; done

if [ "${BACKUP_ONCE:-}" = 1 ]; then
    run_round
    exit "$round_status"
fi
while true; do
    run_round
    sleep 3600
done
