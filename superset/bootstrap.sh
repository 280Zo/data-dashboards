#!/bin/bash
# Prepare Superset's metadata, admin user, warehouse connection and dashboards-as-code, then serve.
set -euo pipefail

secret() { tr -d '\n' < "/run/secrets/$1"; }

# Names an install may keep from before (template P6; compose passes them): the warehouse
# database, its connection's label in Superset, and the admin's display name ("First Last").
warehouse_db=${WAREHOUSE_DB:-warehouse}
if [[ ! "$warehouse_db" =~ ^[a-z_][a-z0-9_]*$ ]]; then
    echo "WAREHOUSE_DB must be a plain database name ([a-z_][a-z0-9_]*)" >&2
    exit 1
fi
warehouse_label=${DD_WAREHOUSE_LABEL:-Warehouse}
admin_name=${DD_ADMIN_NAME:-Admin}
admin_first=${admin_name%% *}
admin_last=${admin_name#"$admin_first"}
admin_last=${admin_last# }

superset db upgrade
superset fab create-admin \
    --username admin --firstname "$admin_first" --lastname "${admin_last:-User}" \
    --email admin@localhost \
    --password "$(secret superset_admin_password)" >/dev/null || true
superset init

reader_pw=$(python -c 'import sys, urllib.parse; print(urllib.parse.quote_plus(sys.stdin.read().strip()))' \
    < /run/secrets/reader_db_password)
superset set-database-uri \
    --database_name "$warehouse_label" \
    --uri "postgresql+psycopg2://reader:${reader_pw}@postgres:5432/${warehouse_db}" >/dev/null
unset reader_pw

shopt -s nullglob
for bundle in /app/assets/*.zip; do
    echo "Importing $(basename "$bundle")"
    superset import-dashboards --path "$bundle" --username admin
done

# The shared analyst account, its role and its read-only connection (analyst_access.py), after the
# import so every imported dataset is granted; without the superset_analyst_password secret it
# does nothing. A failure is logged, Superset still starts.
python /app/platform/analyst_access.py sync || echo "analyst account sync failed; see above" >&2
# The read-only viewer login and its Viewer role (viewer_access.py), listed on every platform
# dashboard; without the superset_viewer_password secret it does nothing.
python /app/platform/viewer_access.py sync || echo "viewer sync failed; see above" >&2

# A new install without a bundle: build the enabled packs' pages after the first refresh, in
# the background, so the server starts now (first_start.py; it does nothing otherwise).
python /app/platform/first_start.py &

exec /usr/bin/run-server.sh
