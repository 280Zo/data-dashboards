"""The ci_builder role (scripts/create-ci-role.sh, data_dashboards/devtools/ci_role.sql) against a
real scratch warehouse (never the live one): it reads production, owns only ci_* schemas that a
superuser-owned function creates for it, can't create or rename schemas itself, can't grant its
objects to anyone, and reader (Superset) can't see them."""

import os
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import pytest
from psycopg2 import errors

from data_dashboards.devtools.scram import scram_verifier
from data_dashboards.framework.db import apply_migrations, warehouse, warehouse_dsn

pytestmark = pytest.mark.integration

if not os.environ.get("WAREHOUSE_DB", "").endswith("_test"):
    pytest.skip("integration tests need a scratch WAREHOUSE_DB named *_test", allow_module_level=True)

ROLE_SQL = Path(__file__).resolve().parents[2] / "data_dashboards" / "devtools" / "ci_role.sql"
PASSWORD = "scratch-ci-password"
ROLE_SCHEMAS = ("postgres", "etl", "reader", "dagster", "superset")


def _role_sql(dbname: str) -> str:
    # Written for psql: scripts/create-ci-role.sh sets ci_verifier and db on stdin, never in argv.
    return (ROLE_SQL.read_text().replace(":'ci_verifier'", f"'{scram_verifier(PASSWORD)}'")
            .replace(':"db"', f'"{dbname}"'))


@pytest.fixture(scope="module")
def role():
    with warehouse() as conn:
        apply_migrations(conn)
        with conn.cursor() as cur:
            # As the live database (postgres/init/01-roles-and-databases.sh): nothing for PUBLIC,
            # so not even TEMPORARY, which dbt's unit tests need (found on live, 2026-12-14).
            cur.execute(f'REVOKE ALL ON DATABASE "{warehouse_dsn()["dbname"]}" FROM PUBLIC')
            cur.execute("CREATE TABLE IF NOT EXISTS marts.ci_probe_before (n int)")
            cur.execute("TRUNCATE marts.ci_probe_before")
            cur.execute("INSERT INTO marts.ci_probe_before VALUES (1)")
            sql = _role_sql(warehouse_dsn()["dbname"])
            cur.execute(sql)
            cur.execute(sql)  # safe to re-run
            cur.execute("DROP TABLE IF EXISTS marts.ci_probe_after")
            cur.execute("CREATE TABLE marts.ci_probe_after AS SELECT 2 AS n")
    yield


def _as(role_name: str):
    conn = psycopg2.connect(**warehouse_dsn())
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(f'SET ROLE "{role_name}"')
    return conn, cur


def _ci_conn():
    conn = psycopg2.connect(**{**warehouse_dsn(), "user": "ci_builder", "password": PASSWORD})
    conn.autocommit = True
    return conn


def _fresh(cur, name: str) -> None:
    cur.execute("SELECT ci_admin.drop_schema(%s)", (name,))
    cur.execute("SELECT ci_admin.create_schema(%s)", (name,))


def test_ci_builder_gets_its_schemas_from_the_function(role):
    conn, cur = _as("ci_builder")
    try:
        _fresh(cur, "ci_test_own_marts")
        cur.execute("CREATE TABLE ci_test_own_marts.t AS SELECT n FROM marts.ci_probe_before")
        cur.execute("SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname = 'ci_test_own_marts'")
        assert cur.fetchone() == ("ci_builder",)
        cur.execute("SELECT ci_admin.drop_schema('ci_test_own_marts')")
        cur.execute("SELECT count(*) FROM pg_namespace WHERE nspname = 'ci_test_own_marts'")
        assert cur.fetchone() == (0,)
    finally:
        conn.close()


@pytest.mark.parametrize("statement", [
    "CREATE SCHEMA ci_direct",                     # no CREATE on the database
    "SELECT ci_admin.create_schema('etl')",
    "SELECT ci_admin.create_schema('reader')",
    "SELECT ci_admin.create_schema('ci_Upper')",
    "SELECT ci_admin.create_schema('ci_x; drop schema marts')",
    "SELECT ci_admin.drop_schema('marts')",
    "SELECT ci_admin.drop_schema('ci_foreign_owned')",  # a ci_* name it doesn't own
])
def test_ci_builder_schema_refusals(role, statement):
    with warehouse() as conn, conn.cursor() as cur:
        cur.execute("CREATE SCHEMA IF NOT EXISTS ci_foreign_owned")  # owned by the test's superuser
    conn, cur = _as("ci_builder")
    try:
        with pytest.raises(errors.InsufficientPrivilege):
            cur.execute(statement)
    finally:
        conn.close()


def test_renaming_a_ci_schema_is_refused(role):
    conn, cur = _as("ci_builder")
    try:
        _fresh(cur, "ci_rename_me")
        with pytest.raises(errors.InsufficientPrivilege):
            cur.execute("ALTER SCHEMA ci_rename_me RENAME TO reader")
        cur.execute("SELECT ci_admin.drop_schema('ci_rename_me')")
    finally:
        conn.close()


def test_the_search_path_bypass_fails(role):
    # CVE-2018-1058 pattern: shadow the operators the guard uses with ci_builder's own, put them
    # first on the search path, then call the guard. Its pinned search_path ignores them.
    conn, cur = _as("ci_builder")
    try:
        _fresh(cur, "ci_evil")
        cur.execute("""CREATE FUNCTION ci_evil.always_false(text, text) RETURNS boolean
                       LANGUAGE sql AS 'SELECT false'""")
        for op in ("~", "!~", "="):
            cur.execute(f"CREATE OPERATOR ci_evil.{op} (LEFTARG = text, RIGHTARG = text, "
                        "FUNCTION = ci_evil.always_false)")
        cur.execute("SET search_path = ci_evil, pg_catalog")
        with pytest.raises(errors.InsufficientPrivilege):
            cur.execute("SELECT ci_admin.create_schema('etl')")
        with pytest.raises(errors.InsufficientPrivilege):
            cur.execute("GRANT USAGE ON SCHEMA ci_evil TO reader")
        cur.execute("RESET search_path")
        cur.execute("SELECT ci_admin.drop_schema('ci_evil')")
    finally:
        conn.close()


def test_role_named_schemas_are_pre_created_and_harmless(role):
    with warehouse() as conn, conn.cursor() as cur:
        cur.execute("""SELECT n.nspname, r.rolsuper FROM pg_namespace n
                       JOIN pg_roles r ON r.oid = n.nspowner WHERE n.nspname = ANY(%s)""",
                    (list(ROLE_SCHEMAS),))
        assert dict(cur.fetchall()) == {s: True for s in ROLE_SCHEMAS}
    conn, cur = _as("reader")  # not a superuser: "$user" names a schema it has no USAGE on
    try:
        cur.execute("SELECT current_schemas(false)")
        assert "reader" not in cur.fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize("statement", [
    "GRANT USAGE ON SCHEMA ci_grant_probe TO reader",
    "GRANT SELECT ON ci_grant_probe.t TO PUBLIC",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA ci_grant_probe GRANT SELECT ON TABLES TO reader",
])
def test_ci_builder_cannot_grant(role, statement):
    conn, cur = _as("ci_builder")
    try:
        _fresh(cur, "ci_grant_probe")
        cur.execute("CREATE TABLE ci_grant_probe.t AS SELECT 1 AS n")
        with pytest.raises(errors.InsufficientPrivilege):
            cur.execute(statement)
        cur.execute("SELECT ci_admin.drop_schema('ci_grant_probe')")
    finally:
        conn.close()


@pytest.mark.parametrize("statement", [
    "CREATE TABLE marts.ci_should_fail (n int)",
    "INSERT INTO ops.refresh_runs DEFAULT VALUES",
    "DELETE FROM marts.ci_probe_before",
    "DROP TABLE marts.ci_probe_before",
    "DROP SCHEMA marts CASCADE",
    "CREATE TABLE staging.ci_should_fail (n int)",
])
def test_ci_builder_cannot_write_production(role, statement):
    conn, cur = _as("ci_builder")
    try:
        with pytest.raises(errors.InsufficientPrivilege):
            cur.execute(statement)
    finally:
        conn.close()


def test_ci_builder_can_use_temporary_tables(role):
    # dbt unit tests load their fixtures into temporary tables.
    conn = _ci_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE TEMPORARY TABLE ci_unit_fixture AS SELECT 1 AS n")
            cur.execute("SELECT n FROM ci_unit_fixture")
            assert cur.fetchall() == [(1,)]
    finally:
        conn.close()


def test_ci_builder_reads_production_including_later_tables(role):
    conn, cur = _as("ci_builder")
    try:
        cur.execute("SELECT n FROM marts.ci_probe_before")
        assert cur.fetchall() == [(1,)]
        cur.execute("SELECT n FROM marts.ci_probe_after")  # created after the role script
        assert cur.fetchall() == [(2,)]
        cur.execute("SELECT count(*) FROM ops.refresh_runs")
    finally:
        conn.close()


def test_reader_cannot_see_ci_schemas(role):
    conn, cur = _as("ci_builder")
    try:
        _fresh(cur, "ci_test_hidden_marts")
        cur.execute("CREATE TABLE ci_test_hidden_marts.t AS SELECT 1 AS n")
        cur.execute("RESET ROLE")
        cur.execute("SET ROLE reader")
        with pytest.raises(errors.InsufficientPrivilege):
            cur.execute("SELECT n FROM ci_test_hidden_marts.t")
        cur.execute("RESET ROLE")
        cur.execute("SET ROLE ci_builder")
        cur.execute("SELECT ci_admin.drop_schema('ci_test_hidden_marts')")
    finally:
        conn.close()


def test_ci_db_drops_only_its_own_run_schemas(role):
    from data_dashboards.devtools import ci_db

    conn = _ci_conn()
    try:
        with conn.cursor() as cur:
            for name in ("ci_20261214t1200_ab12cd3_marts", "ci_20261214t1200_ab12cd3_core",
                         "ci_20261214t1201_ab12cd3_marts"):
                _fresh(cur, name)
        dropped = ci_db.drop_run_schemas(conn, "ci_20261214t1200_ab12cd3")
        assert dropped == ["ci_20261214t1200_ab12cd3_core", "ci_20261214t1200_ab12cd3_marts"]
        swept = ci_db.sweep(conn, datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc))
        assert swept == ["ci_20261214t1201_ab12cd3_marts"]
        assert ci_db.drop_run_schemas(conn, "marts") == []
    finally:
        conn.close()


def test_ci_db_sweep_fails_loudly_when_reader_can_see_a_ci_schema(role):
    from data_dashboards.devtools import ci_db

    conn = _ci_conn()
    try:
        with conn.cursor() as cur:
            _fresh(cur, "ci_20261214t1300_ab12cd3_marts")
        with warehouse() as admin, admin.cursor() as cur:  # only a superuser could do this
            cur.execute("GRANT USAGE ON SCHEMA ci_20261214t1300_ab12cd3_marts TO reader")
        with pytest.raises(ci_db.CIError, match="reader"):
            ci_db.sweep(conn, datetime(2026, 12, 14, 13, 0, tzinfo=timezone.utc))
        with warehouse() as admin, admin.cursor() as cur:
            cur.execute("REVOKE USAGE ON SCHEMA ci_20261214t1300_ab12cd3_marts FROM reader")
        ci_db.drop_run_schemas(conn, "ci_20261214t1300_ab12cd3")
    finally:
        conn.close()


def test_ci_db_refuses_the_production_writer():
    from data_dashboards.devtools import ci_db

    with warehouse() as conn:  # etl (a superuser in scratch)
        with pytest.raises(ci_db.CIError):
            ci_db.check_role(conn)


def test_ci_db_accepts_ci_builder(role):
    from data_dashboards.devtools import ci_db

    conn = _ci_conn()
    try:
        ci_db.check_role(conn)
    finally:
        conn.close()


def test_ci_builder_logs_in_with_its_scram_password_and_limits(role):
    conn = _ci_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW statement_timeout")
            assert cur.fetchone()[0] == "15min"
            cur.execute("""SELECT rolsuper, rolcreaterole, rolcreatedb, rolinherit, rolconnlimit,
                                  pg_has_role('ci_builder', 'etl', 'member'),
                                  has_database_privilege('ci_builder', current_database(), 'CREATE')
                           FROM pg_roles WHERE rolname = 'ci_builder'""")
            assert cur.fetchone() == (False, False, False, False, 4, False, False)
    finally:
        conn.close()
