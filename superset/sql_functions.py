"""Builds Superset's DISALLOWED_SQL_FUNCTIONS from its default. Kept free of Superset imports so
it can be tested on its own. Superset 6.1 checks this list in SQL Lab only, not in charts' ad
hoc SQL; postgres/init/03-revoke-xml-functions.sh takes the XML ones from every login but the
superuser once the owner applies it."""

import copy

# PostgreSQL functions that read other tables, files or servers, beyond Superset's defaults.
EXTRA_POSTGRES = {
    # XML export of a query, cursor, table, schema or database
    "cursor_to_xml", "cursor_to_xmlschema", "schema_to_xml", "schema_to_xmlschema",
    "schema_to_xml_and_xmlschema", "database_to_xml_and_xmlschema",
    # dblink (other connections)
    "dblink", "dblink_exec", "dblink_connect", "dblink_connect_u", "dblink_open",
    "dblink_fetch", "dblink_send_query", "dblink_get_result",
    # server files and directories
    "pg_stat_file", "pg_ls_logdir", "pg_ls_waldir", "pg_ls_tmpdir", "pg_ls_archive_statusdir",
    "pg_ls_logicalsnapdir", "pg_ls_logicalmapdir", "pg_ls_replslotdir", "pg_file_write",
    "pg_file_rename", "pg_file_unlink", "pg_logdir_ls",
    # large objects (lo_import/lo_export read and write server files)
    "lo_import", "lo_export", "lo_get", "lo_put", "lo_open", "lo_create", "lo_creat",
    "lo_unlink", "lo_from_bytea", "lo_truncate", "loread", "lowrite",
    # settings and server control
    "set_config", "pg_reload_conf", "pg_rotate_logfile", "pg_cancel_backend",
    "pg_sleep_for", "pg_sleep_until",
}


def build_disallowed_functions(default: dict) -> dict:
    """A copy of Superset's default, every engine kept, with EXTRA_POSTGRES added."""
    functions = copy.deepcopy(default)
    functions["postgresql"] = set(functions.get("postgresql", set())) | EXTRA_POSTGRES
    return functions
