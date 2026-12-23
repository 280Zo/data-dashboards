"""Neutral names, with the old ones kept by settings (template P6.1): the new setting wins, the
old name is the fallback, and every account, role, label and database default is neutral."""

import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from data_dashboards.framework.settings import env

ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])


def test_new_name_wins(monkeypatch):
    monkeypatch.setenv("DD_X", "new")
    monkeypatch.setenv("OLD_X", "old")
    assert env("DD_X", "OLD_X", "default") == "new"


def test_old_name_used_when_new_unset(monkeypatch):
    monkeypatch.delenv("DD_X", raising=False)
    monkeypatch.setenv("OLD_X", "old")
    assert env("DD_X", "OLD_X", "default") == "old"
    monkeypatch.setenv("DD_X", "")
    assert env("DD_X", "OLD_X", "default") == "old"
    monkeypatch.delenv("OLD_X")
    assert env("DD_X", "OLD_X", "default") == "default"
    assert env("DD_X") == ""


def _superset_module(name, monkeypatch, **settings):
    for key in ("DD_ANALYST_USER", "DD_ANALYST_ROLE", "DD_WARMUP_ROLE", "DD_WAREHOUSE_LABEL",
                "WAREHOUSE_DB"):
        monkeypatch.delenv(key, raising=False)
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location(name, ROOT / "superset" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_no_install_name_in_superset_defaults(monkeypatch):
    m = _superset_module("analyst_access", monkeypatch)
    assert (m.ANALYST_USER, m.ANALYST_ROLE, m.WARMUP_ROLE) == ("analyst", "Analyst", "Warm-up")
    assert (m.WAREHOUSE_DB, m.ANALYST_DB) == ("Warehouse", "Warehouse (analyst SQL)")
    assert m.analyst_uri("pw").endswith("@postgres:5432/warehouse")
    for path in ("superset/analyst_access.py", "superset/bootstrap.sh", "superset/refresh_cache.py",
                 "superset/check_access.py", "superset/viewer_access.py"):
        text = (ROOT / path).read_text()
        assert not re.search("(?i)app" + "sec", text), path


def test_an_install_keeps_its_names(monkeypatch):
    m = _superset_module("analyst_access", monkeypatch, DD_ANALYST_USER="legacy_analyst",
                         DD_ANALYST_ROLE="Legacy Analyst", DD_WARMUP_ROLE="Legacy Warm-up",
                         DD_WAREHOUSE_LABEL="Legacy warehouse", WAREHOUSE_DB="legacy")
    assert (m.ANALYST_USER, m.ANALYST_ROLE, m.WARMUP_ROLE) == (
        "legacy_analyst", "Legacy Analyst", "Legacy Warm-up")
    assert m.ANALYST_DB == "Legacy warehouse (analyst SQL)"
    assert m.analyst_uri("pw").endswith("@postgres:5432/legacy")
    gate = _superset_module("check_access", monkeypatch, DD_ANALYST_ROLE="Legacy Analyst",
                            DD_WARMUP_ROLE="Legacy Warm-up")
    assert gate.roles_on_dashboards() == ("Viewer", "Legacy Warm-up", "Legacy Analyst")


@pytest.mark.parametrize("name", ["App", "1db", "db;drop", "db name", "warehouse-db"])
def test_bad_db_name_refused(monkeypatch, name):
    with pytest.raises(ValueError, match="WAREHOUSE_DB"):
        _superset_module("analyst_access", monkeypatch, WAREHOUSE_DB=name)
    init = (ROOT / "postgres" / "init" / "01-roles-and-databases.sh").read_text()
    assert 'db=${WAREHOUSE_DB:-warehouse}' in init and "^[a-z_][a-z0-9_]*$" in init
    assert ':"db"' in init and "app" + "sec" not in init.split("-- correlation")[0]


def _render(tmp_path, name):
    template = (ROOT / "pipelines" / "dagster" / "workspace.yaml.tmpl").read_text()
    entry = (ROOT / "pipelines" / "entrypoint.sh").read_text()
    entry = entry.replace("/opt/dagster", str(tmp_path)).replace('exec "$@"', "")
    (tmp_path / "workspace.yaml.tmpl").write_text(template)
    environ = {"PATH": os.environ["PATH"]}
    if name is not None:
        environ["DAGSTER_LOCATION_NAME"] = name
    return subprocess.run(["sh", "-c", entry], env=environ, capture_output=True, text=True)


def test_location_name_rendered(tmp_path):
    assert _render(tmp_path, None).returncode == 0
    assert yaml.safe_load((tmp_path / "workspace.yaml").read_text())["load_from"][0][
        "grpc_server"]["location_name"] == "data_dashboards"
    assert _render(tmp_path, "legacy").returncode == 0
    assert "location_name: legacy\n" in (tmp_path / "workspace.yaml").read_text()
    for bad in ("Legacy", "a-b", "a/b", "1x", "x;y"):
        r = _render(tmp_path, bad)
        assert r.returncode == 2 and "DAGSTER_LOCATION_NAME" in r.stderr, bad


def test_compose_passes_the_names_with_neutral_defaults():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    s = compose["services"]
    for svc in ("pipelines", "dagster-webserver", "dagster-daemon"):
        assert s[svc]["environment"]["WAREHOUSE_DB"] == "${WAREHOUSE_DB:-warehouse}", svc
        assert s[svc]["environment"]["DAGSTER_LOCATION_NAME"] == \
            "${DAGSTER_LOCATION_NAME:-data_dashboards}", svc
    for svc in ("postgres", "superset", "ci", "backup"):
        assert s[svc]["environment"]["WAREHOUSE_DB"] == "${WAREHOUSE_DB:-warehouse}", svc
    sup = s["superset"]["environment"]
    assert (sup["DD_WAREHOUSE_LABEL"], sup["DD_ANALYST_USER"], sup["DD_ANALYST_ROLE"],
            sup["DD_WARMUP_ROLE"], sup["DD_ADMIN_NAME"]) == (
        "${DD_WAREHOUSE_LABEL:-Warehouse}", "${DD_ANALYST_USER:-analyst}",
        "${DD_ANALYST_ROLE:-Analyst}", "${DD_WARMUP_ROLE:-Warm-up}", "${DD_ADMIN_NAME:-Admin}")
    assert s["pipelines"]["build"]["args"]["REVISION"] == \
        "${DD_REVISION:-unknown}"


NAME_DEFAULTS = {"COMPOSE_PROJECT_NAME": "data-dashboards", "WAREHOUSE_DB": "warehouse",
                 "DAGSTER_LOCATION_NAME": "data_dashboards", "DBT_PROJECT_NAME": "data_dashboards",
                 "DD_WAREHOUSE_LABEL": "Warehouse",
                 "DD_ANALYST_USER": "analyst", "DD_ANALYST_ROLE": "Analyst",
                 "DD_WARMUP_ROLE": "Warm-up", "DD_ADMIN_NAME": "Admin"}


def test_every_name_setting_is_documented_commented_out_with_its_default():
    # left set in .env.example, a copied file would rename an existing install's things
    example = (ROOT / ".env.example").read_text()
    readme = (ROOT / "README.md").read_text()
    for key, default in NAME_DEFAULTS.items():
        assert f"\n# {key}={default}\n" in example, key
        assert not re.search(rf"^{key}=", example, re.M), key
        assert f"`{key}`" in readme, key


def test_project_name_and_warehouse_db_helpers(tmp_path, monkeypatch):
    from data_dashboards.devtools import golive
    from data_dashboards.devtools.baseline import warehouse_db

    (tmp_path / "compose.yaml").write_text("name: data-dashboards\nservices: {}\n")
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    monkeypatch.delenv("WAREHOUSE_DB", raising=False)
    assert golive.project_name(tmp_path, env={}) == "data-dashboards"
    assert warehouse_db(tmp_path) == "warehouse"
    (tmp_path / ".env").write_text("COMPOSE_PROJECT_NAME=legacy-platform\nWAREHOUSE_DB=legacy\n")
    assert golive.project_name(tmp_path, env={}) == "legacy-platform"
    assert warehouse_db(tmp_path) == "legacy"
    assert golive.project_name(tmp_path, env={"COMPOSE_PROJECT_NAME": "other"}) == "other"
    with pytest.raises(golive.GoLiveError):
        golive.project_name(tmp_path, env={"COMPOSE_PROJECT_NAME": "Bad Name"})
