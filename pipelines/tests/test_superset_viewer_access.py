"""The read-only viewer login (template P5.R): role Viewer, account viewer, dashboards only,
through DASHBOARD_RBAC; Superset's own permission model, no request filter of ours."""

import importlib.util
import os
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])
SUPERSET = ROOT / "superset"

# Gamma in Superset 6.1.0 (read from the live install, 2026-12-15), without datasource_access.
GAMMA = {tuple(p.split("|")) for p in """
can_add|UserRegistrationsRestAPI can_bulk_create|Tag can_cache_dashboard_screenshot|Dashboard
can_csv|Superset can_dashboard|Superset can_dashboard_permalink|Superset
can_delete|UserRegistrationsRestAPI can_delete_embedded|Dashboard can_drill|Dashboard
can_edit|UserRegistrationsRestAPI can_explore|Superset can_explore_json|Superset can_export|Chart
can_export|Dashboard can_export|Theme can_export_as_example|Dashboard
can_export_streaming_csv|SQLLab can_external_metadata|Datasource
can_external_metadata_by_name|Datasource can_fetch_datasource_metadata|Superset
can_file_handler|Superset can_get|Datasource can_get|MenuApi can_get|OpenApi
can_get_drill_info|Dataset can_get_embedded|Dashboard can_invalidate|CacheRestApi
can_language_pack|Superset can_list|AsyncEventsRestApi can_list|DynamicPlugin can_list|SavedQuery
can_list|Tags can_list|UserRegistrationsRestAPI can_log|Superset
can_put_chart_customizations|Dashboard can_query|Api can_query_form_data|Api
can_read|AdvancedDataType can_read|AvailableDomains can_read|Chart can_read|CssTemplate
can_read|CurrentUserRestApi can_read|Dashboard can_read|DashboardFilterStateRestApi
can_read|DashboardPermalinkRestApi can_read|Database can_read|Dataset can_read|EmbeddedDashboard
can_read|Explore can_read|ExploreFormDataRestApi can_read|ExplorePermalinkRestApi
can_read|RowLevelSecurity can_read|SecurityRestApi can_read|Tag can_read|Task can_read|Theme
can_read|security can_read|user can_recent_activity|Log can_share_chart|Superset
can_share_dashboard|Superset can_show|DynamicPlugin can_show|SwaggerView
can_show|UserRegistrationsRestAPI can_slice|Superset can_tag|Chart can_tag|Dashboard
can_tags|TagView can_this_form_get|ResetMyPasswordView can_this_form_post|ResetMyPasswordView
can_time_range|Api can_userinfo|UserDBModelView can_view_chart_as_table|Dashboard
can_view_query|Dashboard can_write|Chart can_write|CurrentUserRestApi can_write|Dashboard
can_write|DashboardFilterStateRestApi can_write|DashboardPermalinkRestApi
can_write|ExploreFormDataRestApi can_write|ExplorePermalinkRestApi can_write|Tag can_write|Theme
menu_access|Charts menu_access|Dashboards menu_access|Data
menu_access|Databases menu_access|Datasets menu_access|Home menu_access|Plugins menu_access|Tags
menu_access|Tasks menu_access|Themes resetmypassword|UserDBModelView
""".split()} | {("menu_access", "Action Log")}


def _module():
    spec = importlib.util.spec_from_file_location("viewer_access", SUPERSET / "viewer_access.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The role


def test_the_role_is_gamma_minus_everything_but_viewing():
    assert len(GAMMA) == 95
    m = _module()
    perms = m.viewer_role_permissions(GAMMA)
    assert perms <= GAMMA and perms == set(m.VIEWER_PERMISSIONS)
    m.check_viewer_permissions(perms)
    names = {n for n, _ in perms}
    views = {v for _, v in perms}
    assert not names & {"can_csv", "can_export", "can_samples", "can_drill", "can_view_query",
                        "can_explore", "can_explore_json", "can_query", "datasource_access",
                        "database_access", "schema_access", "resetmypassword", "can_share_chart"}
    assert not views & {"Dataset", "Database", "SQLLab", "SavedQuery", "Datasource", "Explore",
                        "Charts", "Datasets", "Databases", "Data"}
    assert [p for p in perms if p[0] == "can_write"] == [("can_write", "DashboardFilterStateRestApi")]


def test_a_gamma_that_grows_adds_nothing():
    m = _module()
    grown = GAMMA | {("can_new_thing", "Dashboard"), ("menu_access", "SQL Lab")}
    assert m.viewer_role_permissions(grown) == m.viewer_role_permissions(GAMMA)


@pytest.mark.parametrize("perm", [
    ("can_csv", "Superset"), ("can_export", "Dashboard"), ("can_export", "Chart"),
    ("can_samples", "Datasource"), ("can_view_query", "Dashboard"), ("can_read", "Dataset"),
    ("can_read", "Database"), ("can_sqllab", "Superset"), ("menu_access", "SQL Lab"),
    ("datasource_access", "[Legacy warehouse].[marts].[findings](id:1)"),
    ("can_write", "Dashboard"), ("can_write", "Chart"), ("all_datasource_access", "all_datasource_access"),
    ("can_drill", "Dashboard"), ("can_explore", "Superset"), ("can_query", "Api"),
])
def test_the_check_refuses_anything_beyond_viewing(perm):
    m = _module()
    with pytest.raises(ValueError, match="must not hold"):
        m.check_viewer_permissions(set(m.VIEWER_PERMISSIONS) | {perm})


def test_the_role_goes_on_platform_dashboards_only():
    m = _module()
    dashboards = [(1, {"admin"}, {"Legacy Warm-up"}), (2, {"dashboard_builder"}, {"Viewer"}),
                  (3, {"legacy_analyst"}, set()), (4, set(), set())]
    assert m.dashboards_missing_role(dashboards, {"admin", "dashboard_builder"}, "Viewer") == [1]


# The wiring


def test_the_password_reaches_superset_only_and_setup_creates_it():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    holders = {n for n, s in compose["services"].items()
               if "superset_viewer_password" in (s.get("secrets") or [])}
    assert holders == {"superset"}
    assert compose["secrets"]["superset_viewer_password"] == {
        "file": "./secrets/superset_viewer_password"}
    assert "superset_viewer_password" in (ROOT / "scripts" / "secret-files.txt").read_text().split()


# No anonymous access (P5.R step 2)

SETTING_LINE = re.compile(r"^\s*(AUTH_ROLE_PUBLIC|PUBLIC_ROLE_LIKE)\s*[:=]|"
                          r"\[\s*[\"'](AUTH_ROLE_PUBLIC|PUBLIC_ROLE_LIKE)[\"']\s*\]\s*=",
                          re.MULTILINE)


def test_no_file_sets_the_public_role_settings():
    # Superset's defaults: anonymous visitors get the Public role, copied from no other role.
    found = [p.name for p in SUPERSET.rglob("*.py") if "tests" not in p.parts
             and SETTING_LINE.search(p.read_text())]
    assert found == []
    for name in ("compose.yaml", ".env.example"):
        text = (ROOT / name).read_text()
        assert "AUTH_ROLE_PUBLIC" not in text and "PUBLIC_ROLE_LIKE" not in text, name


def test_the_setting_check_catches_either_coming_back():
    for line in ('AUTH_ROLE_PUBLIC = "Public"\n', "PUBLIC_ROLE_LIKE = 'Gamma'\n",
                 "PUBLIC_ROLE_LIKE: str = 'Gamma'\n", 'globals()["PUBLIC_ROLE_LIKE"] = "Gamma"\n'):
        assert SETTING_LINE.search(line), line


def test_the_public_role_check_fails_on_any_opening():
    m = _module()
    assert m.public_role_problems(set(), [], None, "Public") == []
    assert m.public_role_problems(set(), [], None, None) == []
    assert m.public_role_problems({("can_read", "Dashboard")}, [], None, "Public") == [
        "the Public role holds can_read on Dashboard"]
    assert m.public_role_problems(set(), [4], None, "Public") == [
        "dashboard 4 lists the Public role"]
    assert m.public_role_problems(set(), [], "Gamma", "Public") == ["PUBLIC_ROLE_LIKE is set (Gamma)"]
    assert m.public_role_problems(set(), [], None, "Gamma") == [
        "AUTH_ROLE_PUBLIC names another role (Gamma)"]


def test_embedded_dashboards_and_guest_tokens_are_refused():
    m = _module()
    assert m.public_role_problems(set(), [], None, "Public", embedded=True) == [
        "EMBEDDED_SUPERSET is on"]
    assert m.public_role_problems(set(), [], None, "Public", guest_token_roles=["Gamma"]) == [
        "role Gamma may issue guest tokens"]
    assert m.public_role_problems(set(), [], None, "Public", guest_role_name="Gamma") == [
        "GUEST_ROLE_NAME names another role (Gamma)"]
    assert m.public_role_problems(set(), [], None, "Public", embedded=False, guest_token_roles=[],
                                  guest_role_name="Public") == []


# Review finding 1: PostgreSQL's XML export functions, superuser only (applied by hand once).

XML_FUNCTIONS = {f"{p}_to_{s}" for p in ("query", "table", "schema", "database")
                 for s in ("xml", "xmlschema", "xml_and_xmlschema")} | {
    "cursor_to_xml", "cursor_to_xmlschema"}


def test_the_xml_revoke_script_covers_every_xml_function_and_grants_none_back():
    script = ROOT / "postgres" / "init" / "03-revoke-xml-functions.sh"
    text = script.read_text()
    listed = set(re.findall(r"'([a-z_]+_to_[a-z_]+)'", text))
    assert listed == XML_FUNCTIONS and len(XML_FUNCTIONS) == 14
    assert "REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC" in text
    assert "GRANT" not in text.upper().replace("GRANTED", "")
    assert '--dbname "$db"' in text and "ON_ERROR_STOP=1" in text
    # run by hand on an existing install, it needs the database's name, never a guess (P6)
    assert 'db=${WAREHOUSE_DB:?' in text
    assert os.access(script, os.X_OK)
    # never applied by the platform's own code: only on a new data volume, or by hand
    for path in (ROOT / "pipelines" / "data_dashboards").rglob("*.sql"):
        assert "to_xml" not in path.read_text(), path


# Review finding 3: an unreadable secret switches the account off, never fails open.


def test_an_unreadable_secret_reads_as_none(tmp_path, monkeypatch):
    m = _module()
    assert m.read_secret(tmp_path / "missing") is None
    assert m.read_secret(tmp_path) is None  # a folder: IsADirectoryError
    (tmp_path / "empty").write_text("\n")
    assert m.read_secret(tmp_path / "empty") is None
    (tmp_path / "binary").write_bytes(b"\xff\xfe\x00")
    assert m.read_secret(tmp_path / "binary") is None
    (tmp_path / "ok").write_text("s3cret\n")
    assert m.read_secret(tmp_path / "ok") == "s3cret"

    def refuse(self, *a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_text", refuse)
    assert m.read_secret(tmp_path / "ok") is None


def test_no_readable_secret_deactivates_the_account():
    m = _module()
    assert m.account_action(False, True, True) == "deactivate"
    assert m.account_action(False, True, False) == "none"
    assert m.account_action(False, False, False) == "none"
    assert m.account_action(True, True, False) == "update"
    assert m.account_action(True, False, False) == "create"
    source = (SUPERSET / "viewer_access.py").read_text()
    assert "except FileNotFoundError" not in source


# Review finding 4: one name for the viewer account.


def test_the_analyst_guard_takes_the_viewer_name_from_viewer_access():
    spec = importlib.util.spec_from_file_location("analyst_access", SUPERSET / "analyst_access.py")
    analyst = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analyst)
    assert analyst.VIEWER_USER == _module().VIEWER_USER == "viewer"
    assert analyst.profile_write_refused("POST", "/api/v1/me/", "viewer") is True
    assert '"viewer"' not in (SUPERSET / "analyst_access.py").read_text()


def test_superset_runs_the_sync_and_the_guard():
    assert "python /app/platform/viewer_access.py sync" in (SUPERSET / "bootstrap.sh").read_text()
    assert "COPY viewer_access.py /app/platform/viewer_access.py" in (
        SUPERSET / "Dockerfile").read_text()
    config = (SUPERSET / "superset_config.py").read_text()
    assert 'FEATURE_FLAGS["DASHBOARD_RBAC"] = True' in config
    # Superset's own permission model only: no request filter of ours for the viewer.
    assert '_load_sibling("viewer_access")' not in config and "_refuse_viewer" not in config
