#!/bin/sh
# Expose mounted Docker secrets to the processes that need them as env vars (dagster.yaml and
# dbt profiles read env vars). Values live only in this container's process environment.
set -eu

load_secret() {
    var="$1"
    file="/run/secrets/$2"
    if [ -r "$file" ]; then
        value=$(cat "$file")
        export "$var=$value"
    fi
}

load_secret DAGSTER_PG_PASSWORD dagster_db_password
load_secret ETL_DB_PASSWORD etl_db_password

# The Dagster workspace, with the code location's name (DAGSTER_LOCATION_NAME; template P6).
render_workspace() {
    template=/opt/dagster/workspace.yaml.tmpl
    [ -r "$template" ] || return 0
    name="${DAGSTER_LOCATION_NAME:-data_dashboards}"
    case "$name" in
        '' | [!a-z_]* | *[!a-z0-9_]*)
            echo "DAGSTER_LOCATION_NAME must match [a-z_][a-z0-9_]*" >&2
            exit 2 ;;
    esac
    sed "s/@DAGSTER_LOCATION_NAME@/$name/" "$template" > /opt/dagster/workspace.yaml.new
    mv /opt/dagster/workspace.yaml.new /opt/dagster/workspace.yaml
}
render_workspace

exec "$@"
