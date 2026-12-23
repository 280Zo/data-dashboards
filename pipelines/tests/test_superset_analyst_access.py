"""The shared analyst account (D55): one Superset login for the team that reads every
dashboard, chart and dataset (the marts schema), runs read-only SQL, edits only its own work,
and can never change what the platform accounts own."""

import importlib.util
import io
import os
import re
import zipfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])
SUPERSET = ROOT / "superset" if (ROOT / "superset").is_dir() else \
    Path(__file__).resolve().parents[2] / "superset"
PLATFORM = {"admin", "dashboard_builder"}


def _module():
    if not (SUPERSET / "analyst_access.py").exists():
        pytest.fail("superset/analyst_access.py is missing")
    spec = importlib.util.spec_from_file_location("analyst_access", SUPERSET / "analyst_access.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The role


def test_the_role_holds_the_analyst_connection_each_dataset_and_dataset_write_only():
    m = _module()
    perms = m.role_permissions(["[Legacy warehouse].[marts].[findings](id:1)",
                                "[Legacy warehouse].[marts].[h1_payouts](id:2)"],
                               "[Legacy warehouse (analyst SQL)].(id:2)")
    assert perms == {
        ("database_access", "[Legacy warehouse (analyst SQL)].(id:2)"),
        ("datasource_access", "[Legacy warehouse].[marts].[findings](id:1)"),
        ("datasource_access", "[Legacy warehouse].[marts].[h1_payouts](id:2)"),
        ("can_write", "Dataset"),
    }


@pytest.mark.parametrize("bad", [("all_datasource_access", "all_datasource_access"),
                                 ("all_database_access", "all_database_access"),
                                 ("database_access", "[Legacy warehouse].(id:1)"),
                                 ("schema_access", "[Legacy warehouse].[ops]"),
                                 ("can_write", "Database")])
def test_the_role_never_over_grants(bad):
    m = _module()
    good = m.role_permissions([], "[Legacy warehouse (analyst SQL)].(id:2)")
    with pytest.raises(ValueError):
        m.check_role_permissions(good | {bad}, "[Legacy warehouse (analyst SQL)].(id:2)")
    m.check_role_permissions(good, "[Legacy warehouse (analyst SQL)].(id:2)")


def test_the_role_is_set_to_exactly_what_it_should_hold():
    m = _module()
    current = {("datasource_access", "old"), ("can_write", "Dataset"), ("can_read", "Database")}
    wanted = {("datasource_access", "new"), ("can_write", "Dataset")}
    add, remove = m.grant_diff(current, wanted)
    assert add == {("datasource_access", "new")}
    assert remove == {("datasource_access", "old"), ("can_read", "Database")}


def test_the_account_has_three_roles_and_a_named_default():
    # neutral defaults; an install keeps its names with DD_ANALYST_USER / DD_ANALYST_ROLE (P6)
    m = _module()
    assert m.ANALYST_USER == "analyst"
    assert m.ANALYST_ROLES == ("Gamma", "sql_lab", "Analyst")
    assert m.ANALYST_ROLE == "Analyst"


def test_platform_dashboards_list_the_analyst_role():
    # DASHBOARD_RBAC: a dashboard that lists roles opens only
    # to those roles and its owners, so each platform dashboard must list the analyst's role.
    m = _module()
    dashboards = [(1, {"admin", "dashboard_builder"}, {"Public"}),
                  (2, {"admin"}, set()),
                  (3, {"admin"}, {"Public", "Legacy Analyst"}),
                  (4, {"legacy_analyst"}, set()),
                  (5, {"admin", "legacy_analyst"}, {"Public"})]
    assert m.dashboards_missing_role(dashboards, PLATFORM, "Legacy Analyst") == [1, 2]


# The read-only connection


def test_the_analyst_connection_is_read_only_and_holds_no_password_in_its_fields():
    m = _module()
    fields = m.analyst_connection_fields()
    assert fields["database_name"] == "Warehouse (analyst SQL)"
    assert fields["expose_in_sqllab"] is True
    for flag in ("allow_dml", "allow_ctas", "allow_cvas", "allow_file_upload", "allow_run_async"):
        assert fields[flag] is False, flag
    args = fields["extra"]["engine_params"]["connect_args"]
    assert args["application_name"] == "superset-analyst"
    assert "statement_timeout=120s" in args["options"]
    assert "default_transaction_read_only=on" in args["options"]
    assert fields["extra"]["schemas_allowed_for_file_upload"] == []
    uri = m.analyst_uri("p@ss/word")
    assert uri.startswith("postgresql+psycopg2://reader:") and uri.endswith(
        "@postgres:5432/warehouse")
    assert "p%40ss%2Fword" in uri
    assert "p@ss" not in repr(fields)


def test_a_missing_or_empty_secret_turns_the_account_off(tmp_path):
    m = _module()
    assert m.read_secret(tmp_path / "missing") is None
    (tmp_path / "empty").write_text("\n")
    assert m.read_secret(tmp_path / "empty") is None
    (tmp_path / "set").write_text("abc123\n")
    assert m.read_secret(tmp_path / "set") == "abc123"


# No anonymous access (template P5.R): no publishing setting, no public guards.


def test_there_is_no_publishing_setting_or_anonymous_guard():
    m = _module()
    for gone in ("analyst_may_publish", "dashboard_roles_refused", "copy_refused",
                 "check_publish_bind", "describe_public", "anonymous_query_string_allowed",
                 "anonymous_foreign_chart_refused", "analyst_jinja_refused"):
        assert not hasattr(m, gone), gone
    config = (SUPERSET / "superset_config.py").read_text()
    assert "SUPERSET_ANALYST_PUBLIC_DASHBOARDS" not in config
    assert "FLASK_APP_MUTATOR = _app_mutator" in config


# The warm-up bot (P-B3 security review, 2026-12-14): its own account and secret, a role that can
# only read platform dashboards and their charts' datasets.


def test_the_warmup_bot_is_its_own_account():
    m = _module()
    assert m.WARMUP_USER == "warmup_bot" and m.WARMUP_ROLE == "Warm-up"
    assert m.WARMUP_SECRET_FILE == Path("/run/secrets/superset_warmup_password")
    assert m.WARMUP_USER != m.ANALYST_USER and m.WARMUP_USER not in m.platform_users({})


def test_the_warmup_role_holds_only_reads():
    m = _module()
    perms = m.warmup_role_permissions(["[Legacy warehouse].[marts].[a](id:1)"])
    assert perms == {("can_read", "Dashboard"), ("can_read", "Chart"), ("can_dashboard", "Superset"),
                     ("datasource_access", "[Legacy warehouse].[marts].[a](id:1)")}
    m.check_warmup_role_permissions(perms)


@pytest.mark.parametrize("bad", [
    ("can_write", "Dashboard"), ("can_write", "Chart"), ("can_write", "Dataset"),
    ("can_sql_json", "Superset"), ("can_execute_sql_query", "SQLLab"), ("menu_access", "SQL Lab"),
    ("database_access", "[Legacy warehouse].(id:1)"), ("all_datasource_access", "all_datasource_access"),
    ("all_database_access", "all_database_access"), ("can_grant_guest_token", "SecurityRestApi"),
    ("can_userinfo", "UserDBModelView"), ("resetmypassword", "UserDBModelView"),
])
def test_the_warmup_role_refuses_anything_else(bad):
    m = _module()
    with pytest.raises(ValueError):
        m.check_warmup_role_permissions(m.warmup_role_permissions([]) | {bad})


def test_the_warmup_bot_reads_only_platform_dashboards_datasets():
    m = _module()
    dashboards = [({"admin", "dashboard_builder"}, ["ds-a", "ds-b"]), ({"admin"}, ["ds-b", "ds-c"]),
                  ({"legacy_analyst"}, ["ds-mine"]), (set(), ["ds-orphan"])]
    assert m.warmup_dataset_perms(dashboards, PLATFORM) == ["ds-a", "ds-b", "ds-c"]


@pytest.mark.parametrize("method,path", [
    ("POST", "/resetmypassword/form"), ("PUT", "/api/v1/me/"), ("POST", "/api/v1/security/users/"),
])
def test_the_warmup_bot_cannot_change_a_password_or_account(method, path):
    m = _module()
    assert m.profile_write_refused(method, path, "warmup_bot") is True


def test_sync_sets_up_the_bot_and_lists_its_role_on_platform_dashboards():
    source = (SUPERSET / "analyst_access.py").read_text()
    body = source[source.index("def _sync_warmup("):source.index("def sync(")]
    assert "check_warmup_role_permissions(" in body and "WARMUP_SECRET_FILE" in body
    assert "dashboards_missing_role(" in body and "WARMUP_ROLE" in body
    assert "Gamma" not in body and "sql_lab" not in body
    sync = source[source.index("def sync("):source.index("def _owners_by_uuid(")]
    assert sync.index("_sync_warmup(") < sync.index("_deactivate_if_present(")


# Export: platform-owned dashboards only, and a bundle check


def test_only_dashboards_owned_by_platform_accounts_alone_are_exported():
    m = _module()
    dashboards = [(1, {"admin", "dashboard_builder"}), (2, {"legacy_analyst"}),
                  (3, {"admin", "legacy_analyst"}), (4, set()), (5, {"admin"})]
    assert m.exportable_dashboards(dashboards, PLATFORM) == [1, 5]


def test_preview_dashboards_are_never_exported():
    # Fast workflow (owner, 2026-12-14): a new page is built first as "<title> (preview)",
    # browser-checked, then rebuilt live; the preview never goes into the exported bundle.
    m = _module()
    dashboards = [(1, {"admin"}, "Shift-left pilot"),
                  (2, {"admin", "dashboard_builder"}, "Shift-left pilot (preview)"),
                  (3, {"dashboard_builder"}, "Scanner backlog (Preview) "),
                  (4, {"admin"}, "Preview of nothing"),
                  (5, {"legacy_analyst"}, "Mine (preview)")]
    assert m.exportable_dashboards(dashboards, PLATFORM) == [1, 4]


def _zip(objects):
    """The layout Superset 6.1 really exports (checked on the instance's dashboards.zip):
    <root>/dashboards/<name>.yaml, charts/<name>.yaml, databases/<name>.yaml and
    datasets/<database>/<name>.yaml, plus <root>/metadata.yaml."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("dashboard_export_1/metadata.yaml", "version: 1.0.0\ntype: Dashboard\n")
        for kind, uuid, extra in objects:
            folder = f"{kind}/Warehouse" if kind == "datasets" else kind
            z.writestr(f"dashboard_export_1/{folder}/{uuid}.yaml",
                       yaml.safe_dump({"uuid": uuid, **extra}))
    return zipfile.ZipFile(io.BytesIO(buf.getvalue()))


def test_the_bundle_lists_its_objects_by_kind_and_uuid():
    m = _module()
    z = _zip([("dashboards", "d1", {}), ("charts", "c1", {}), ("datasets", "s1", {}),
              ("databases", "db1", {"database_name": "Legacy warehouse"})])
    assert sorted(m.bundle_objects(z)) == [("chart", "c1"), ("dashboard", "d1"),
                                          ("database", "db1"), ("dataset", "s1")]


def test_the_bundle_check_refuses_anything_not_owned_by_platform_accounts():
    m = _module()
    objects = [("dashboard", "d1"), ("chart", "c1"), ("chart", "c2"), ("dataset", "s1"),
               ("chart", "new"), ("database", "db1")]
    owners = {"d1": {"admin", "dashboard_builder"}, "c1": {"admin"},
              "c2": {"admin", "legacy_analyst"}, "s1": {"legacy_analyst"}}
    problems = m.bundle_problems(objects, owners, PLATFORM, analyst_db_uuid="db9")
    assert problems == ["chart c2 is owned by legacy_analyst",
                        "dataset s1 is owned by legacy_analyst"]
    # An object Superset doesn't hold yet (a fresh install) can't belong to the analyst.
    assert m.bundle_problems([("chart", "new")], {}, PLATFORM, "db9") == []
    assert m.bundle_problems([("database", "db9")], {}, PLATFORM, "db9") == [
        "database db9 is the analyst connection"]


# Wiring


def test_superset_runs_the_sync_on_every_start_and_ships_the_module():
    bootstrap = (SUPERSET / "bootstrap.sh").read_text()
    assert bootstrap.index("superset init") < bootstrap.index("analyst_access.py sync")
    assert bootstrap.index("set-database-uri") < bootstrap.index("analyst_access.py sync")
    # After the import, so every imported dataset is granted on a fresh install too.
    assert bootstrap.index("import-dashboards") < bootstrap.index("analyst_access.py sync")
    assert bootstrap.index("analyst_access.py sync") < bootstrap.index("exec /usr/bin/run-server.sh")
    # A failed sync is logged; Superset still starts.
    line = next(ln for ln in bootstrap.splitlines() if "analyst_access.py sync" in ln)
    assert "||" in line
    dockerfile = (SUPERSET / "Dockerfile").read_text()
    assert "COPY analyst_access.py /app/platform/analyst_access.py" in dockerfile


def test_the_secret_is_generated_and_mounted_into_superset_only():
    # setup.sh generates every core secret in scripts/secret-files.txt (a line without sources/).
    listed = (SUPERSET.parent / "scripts" / "secret-files.txt").read_text().splitlines()
    assert "superset_analyst_password" in listed
    compose = yaml.safe_load((SUPERSET.parent / "compose.yaml").read_text())
    assert compose["secrets"]["superset_analyst_password"] == {
        "file": "./secrets/superset_analyst_password"}
    holders = [n for n, s in compose["services"].items()
               if "superset_analyst_password" in (s.get("secrets") or [])]
    assert holders == ["superset"]


def test_the_readme_documents_the_account():
    readme = (SUPERSET.parent / "README.md").read_text()
    assert "app" + "sec_analyst" not in readme  # the README is tenant-free (P6)
    for text in ("`analyst` (`DD_ANALYST_USER`)", "superset_analyst_password", "analyst_access.py export",
                 "check-bundle", "backups", "marts"):
        assert text in readme, text
    assert "superset export-dashboards -f /tmp/dashboards.zip" not in readme
    # Review items 5 and 7: Jinja allow-list-and-cast pattern; rotation and live sessions.
    for text in ("allow-list", "| int", "doesn't end sessions"):
        assert text in readme, text


# Security review (2026-12-13), items 1-10


@pytest.mark.parametrize("method,path,payload,user,own,refused", [
    ("PUT", "/api/v1/chart/50", {"dashboards": [1]}, "legacy_analyst", {9}, True),
    ("POST", "/api/v1/chart/", {"slice_name": "x", "dashboards": [9, 1]}, "legacy_analyst", {9}, True),
    ("PUT", "/api/v1/chart/50", {"dashboards": [9]}, "legacy_analyst", {9}, False),
    ("PUT", "/api/v1/chart/50", {"dashboards": []}, "legacy_analyst", {9}, False),
    ("PUT", "/api/v1/chart/50", {"slice_name": "y"}, "legacy_analyst", {9}, False),
    ("PUT", "/api/v1/chart/50", {"dashboards": ["1"]}, "legacy_analyst", {9}, True),
    ("PUT", "/api/v1/chart/50", {"dashboards": [1]}, "dashboard_builder", set(), False),
    ("PUT", "/api/v1/chart/50", {"dashboards": "1"}, "legacy_analyst", {9}, True),
])
def test_a_chart_goes_only_on_dashboards_its_editor_owns(method, path, payload, user, own, refused):
    m = _module()
    assert m.chart_dashboards_refused(method, path, payload, user, PLATFORM, own) is refused


@pytest.mark.parametrize("path", ["/api/v1/dashboard/import/", "/api/v1/chart/import/",
                                  "/api/v1/dataset/import/", "/api/v1/assets/import/",
                                  "/api/v1/saved_query/import/", "/api/v1/database/import/",
                                  "/api/v1/dashboard/import"])
def test_imports_are_refused_to_the_analyst(path):
    m = _module()
    assert m.import_refused("POST", path, "legacy_analyst", PLATFORM)
    assert not m.import_refused("POST", path, "admin", PLATFORM)
    assert not m.import_refused("GET", path, "legacy_analyst", PLATFORM)


def test_foreign_charts_on_platform_dashboards_are_found():
    m = _module()
    dashboards = [(1, {"admin"}, [(10, {"admin"}), (50, {"legacy_analyst"}),
                                  (51, {"admin", "legacy_analyst"})]),
                  (9, {"legacy_analyst"}, [(10, {"admin"}), (50, {"legacy_analyst"})])]
    assert m.foreign_charts(dashboards, PLATFORM) == [(1, 50), (1, 51)]


def test_mixed_ownership_is_found():
    m = _module()
    objects = [("chart", 1, {"admin"}), ("chart", 2, {"admin", "legacy_analyst"}),
               ("dataset", 3, {"legacy_analyst"}), ("dashboard", 4, {"dashboard_builder", "x"})]
    assert m.mixed_ownership(objects, PLATFORM) == [("chart", 2), ("dashboard", 4)]


BLOCKED = {"pg_read_file", "query_to_xml", "dblink", "lo_import"}


@pytest.mark.parametrize("sql,ok", [
    ("SELECT 1", True),
    ("  select count(*) from marts.findings  ;  ", True),
    ("WITH x AS (SELECT 1) SELECT * FROM x", True),
    ("-- note\nSELECT 1", True),
    ("/* c */ SELECT 1", True),
    ("SET statement_timeout = 0; SELECT 1", False),
    ("SET statement_timeout=0", False),
    ("RESET ALL", False),
    ("BEGIN", False),
    ("SELECT 1; SELECT 2", False),
    ("SELECT set_config('statement_timeout', '0', false)", False),
    ("SELECT SET_CONFIG('statement_timeout','0',true)", False),
    ("SELECT pg_read_file('/etc/hostname')", False),
    ("SELECT query_to_xml('select 1', true, false, '')", False),
    ("DO $$ BEGIN END $$", False),
    ("COPY marts.findings TO STDOUT", False),
    ("EXPLAIN ANALYZE SELECT 1", False),
    ("", False),
])
def test_only_one_plain_select_is_accepted(sql, ok):
    m = _module()
    assert (m.sql_refused(sql, BLOCKED) is None) is ok


def test_sql_lab_refuses_the_dashboards_connection_and_non_select_sql():
    m = _module()
    good = {"database_id": 2, "sql": "SELECT 1"}
    f = m.sqllab_refused
    assert f("POST", "/api/v1/sqllab/execute/", good, "legacy_analyst", PLATFORM, 1, BLOCKED) is None
    assert f("POST", "/api/v1/sqllab/execute/", {**good, "database_id": 1},
             "legacy_analyst", PLATFORM, 1, BLOCKED)
    assert f("POST", "/api/v1/sqllab/execute/", {**good, "sql": "SET statement_timeout=0"},
             "legacy_analyst", PLATFORM, 1, BLOCKED)
    assert f("POST", "/api/v1/sqllab/estimate/", {**good, "database_id": 1},
             "legacy_analyst", PLATFORM, 1, BLOCKED)
    assert f("POST", "/api/v1/sqllab/execute/", {**good, "database_id": 1},
             "admin", PLATFORM, 1, BLOCKED) is None


def test_datasets_are_refused_on_the_dashboards_connection_and_with_unsafe_sql():
    m = _module()
    f = m.dataset_write_refused
    assert f("POST", "/api/v1/dataset/", {"database": 2, "sql": "SELECT 1", "table_name": "t"},
             "legacy_analyst", PLATFORM, 1, BLOCKED) is None
    assert f("POST", "/api/v1/dataset/", {"database": 1, "schema": "marts", "table_name": "t"},
             "legacy_analyst", PLATFORM, 1, BLOCKED)
    assert f("POST", "/api/v1/dataset/", {"database": 2, "sql": "SELECT pg_read_file('x')"},
             "legacy_analyst", PLATFORM, 1, BLOCKED)
    assert f("PUT", "/api/v1/dataset/94", {"sql": "SELECT 1; SELECT 2"},
             "legacy_analyst", PLATFORM, 1, BLOCKED)
    assert f("PUT", "/api/v1/dataset/94", {"database_id": 1}, "legacy_analyst", PLATFORM, 1, BLOCKED)
    assert f("PUT", "/api/v1/dataset/94", {"description": "x"},
             "legacy_analyst", PLATFORM, 1, BLOCKED) is None
    assert f("POST", "/api/v1/dataset/duplicate", {"base_model_id": 3, "table_name": "c"},
             "legacy_analyst", PLATFORM, 1, BLOCKED)
    assert f("POST", "/api/v1/dataset/", {"database": 1}, "admin", PLATFORM, 1, BLOCKED) is None


@pytest.mark.parametrize("method,path,refused", [
    ("POST", "/resetmypassword/form", True),
    ("POST", "/userinfoeditview/form", True),
    ("PUT", "/api/v1/me/", True),
    ("PUT", "/api/v1/security/users/2", True),
    ("POST", "/api/v1/security/users/", True),
    ("GET", "/resetmypassword/form", False),
    ("GET", "/api/v1/me/", False),
    ("PUT", "/api/v1/chart/5", False),
])
def test_the_shared_account_cannot_change_its_password_or_profile(method, path, refused):
    m = _module()
    assert m.profile_write_refused(method, path, m.ANALYST_USER) is refused
    assert m.profile_write_refused(method, path, "admin") is False


@pytest.mark.parametrize("secret,exists,active,action", [
    (True, False, False, "create"), (True, True, True, "update"), (True, True, False, "update"),
    (False, True, True, "deactivate"), (False, True, False, "none"), (False, False, False, "none"),
])
def test_an_empty_secret_deactivates_the_account(secret, exists, active, action):
    m = _module()
    assert m.account_action(secret, exists, active) == action


def test_superset_is_published_on_the_loopback_address_by_default():
    compose = yaml.safe_load((SUPERSET.parent / "compose.yaml").read_text())
    superset = compose["services"]["superset"]
    assert superset["ports"] == ["${SUPERSET_BIND_ADDRESS:-127.0.0.1}:${SUPERSET_PORT:-8088}:8088"]
    env = superset["environment"]
    # Superset's own run-server.sh binds gunicorn to SUPERSET_BIND_ADDRESS (and SUPERSET_PORT):
    # passing 127.0.0.1 in under that name made Superset unreachable from outside its container
    # (live, 2026-12-13). Neither name may reach the container.
    assert "SUPERSET_BIND_ADDRESS" not in env and "SUPERSET_PORT" not in env
    assert "APP" + "SEC_PUBLIC_BIND_ADDRESS" not in env


def test_the_guards_are_wired_for_every_signed_in_non_platform_user():
    config = (SUPERSET / "superset_config.py").read_text()
    for fn in ("import_refused", "chart_dashboards_refused", "sqllab_refused",
               "dataset_write_refused", "profile_write_refused"):
        assert f"_analyst.{fn}(" in config, fn
    assert "_refuse_analyst_requests(app)" in config


# Item 2 (owner, 2026-12-13): no separate Postgres login for the analyst; a 60 s
# statement_timeout on reader, kept in the init mechanism so it survives a new volume.


def test_reader_gets_a_60s_statement_timeout_and_there_is_no_analyst_login():
    init = SUPERSET.parent / "postgres" / "init"
    assert not (init / "02-analyst-reader.sh").exists()
    script = (init / "02-reader-timeout.sh").read_text()
    assert "ALTER ROLE reader SET statement_timeout = :'reader_timeout'" in script
    assert "READER_STATEMENT_TIMEOUT:-60s" in script
    assert "analyst_reader" not in script
    compose_text = (SUPERSET.parent / "compose.yaml").read_text()
    compose = yaml.safe_load(compose_text)
    assert "analyst_db_password" not in compose_text and "analyst_reader" not in compose_text
    assert compose["services"]["postgres"]["environment"]["READER_STATEMENT_TIMEOUT"] == \
        "${READER_STATEMENT_TIMEOUT:-60s}"
    assert "analyst_db_password" not in (SUPERSET.parent / "scripts" / "setup.sh").read_text()
    module = (SUPERSET / "analyst_access.py").read_text()
    assert "analyst_reader" not in module and "analyst_db_password" not in module
    assert _module().analyst_uri("pw").startswith("postgresql+psycopg2://reader:")


def test_the_readme_says_how_to_read_the_analyst_password_from_the_repo_folder():
    readme = (SUPERSET.parent / "README.md").read_text()
    assert "cat secrets/superset_analyst_password; echo" in readme
    assert "analyst_reader" not in readme and "analyst_db_password" not in readme
    # Tenant-free: no one's own home folder in the docs a stranger reads; a placeholder such as
    # /home/<you>/ is fine.
    home = re.compile(r"/(?:home|Users)/(?!<)[^/\s<>`'\"]+/")
    for name in ("README.md", "CONTRIBUTING.md", "SECURITY.md", ".env.example"):
        text = (SUPERSET.parent / name).read_text()
        assert not home.findall(text), (name, home.findall(text))
