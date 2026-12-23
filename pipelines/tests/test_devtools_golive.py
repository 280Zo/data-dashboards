"""scripts/go-live.sh's helpers: which services it may restart, when it builds, which assets the
refresh gets, the launcher's key checks, and the report."""

import json

import pytest

from data_dashboards.devtools import golive as gl
from data_dashboards.devtools import launch_refresh as lr


@pytest.mark.parametrize("text, missing", [
    ("ENABLED_SOURCES=github,scanner\nENABLED_PACKS=legacy\n", []),
    ("ENABLED_SOURCES='demo'\nENABLED_PACKS=\"demo\"\n", []),
    ("ENABLED_SOURCES=github\n", ["ENABLED_PACKS"]),
    ("ENABLED_SOURCES=\nENABLED_PACKS= , \n", ["ENABLED_SOURCES", "ENABLED_PACKS"]),
    ("# ENABLED_SOURCES=github\nTZ=UTC\n", ["ENABLED_SOURCES", "ENABLED_PACKS"]),
])
def test_go_live_refuses_an_empty_list(tmp_path, capsys, text, missing):
    # template P7.3: an empty list means the demo, so go-live stops before changing anything
    (tmp_path / ".env").write_text(text)
    assert gl.empty_lists(tmp_path) == missing
    rc = gl.main(["enabled-lists", str(tmp_path)])
    assert rc == (2 if missing else 0)
    if missing:
        assert "means the demo" in capsys.readouterr().err


def test_go_live_runs_the_list_check_before_any_change():
    import os
    from pathlib import Path

    root = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])
    text = (root / "scripts" / "go-live.sh").read_text()
    assert text.index("helper enabled-lists") < text.index("git status --porcelain")
    assert text.index("helper enabled-lists") < text.index('docker compose up "${up_flags')


@pytest.mark.skipif(not __import__("os").environ.get("LIVE_ENV_DIR"),
                    reason="LIVE_ENV_DIR (the folder of the install's .env) not set")
def test_live_env_lists_sources():
    # Run before any P7 deploy, against the install's own .env (read-only; prints no value).
    import os
    from pathlib import Path

    assert gl.empty_lists(Path(os.environ["LIVE_ENV_DIR"])) == []


def test_check_services_accepts_the_allow_list():
    assert gl.check_services(["pipelines", "dagster-webserver", "dagster-daemon"]) == [
        "pipelines", "dagster-webserver", "dagster-daemon"]


@pytest.mark.parametrize("service", ["backup", "postgres", "superset", "ci", "pipelines;rm"])
def test_check_services_refuses_others(service):
    with pytest.raises(gl.GoLiveError, match=service.split(";")[0]):
        gl.check_services(["pipelines", service])


@pytest.mark.parametrize("deployed,head,changed,expected", [
    ("abc", "abc", [], False),
    ("abc", "def", ["docs/x.md", "README.md"], False),
    ("abc", "def", ["pipelines/data_dashboards/x.py"], True),
    ("abc", "def", ["compose.yaml"], True),
    ("unknown", "def", [], True),
    ("", "def", [], True),
])
def test_needs_image_build(deployed, head, changed, expected):
    assert gl.needs_image_build(deployed, head, changed) is expected


def _node(name, schema="marts", alias=None, kind="model"):
    return {"name": name, "resource_type": kind, "config": {"schema": schema, "alias": alias}}


def test_asset_keys_add_generation_and_warmup():
    # Dagster keys dbt models by schema and model name, not by alias (live 2026-12-14: the
    # aliased mart_finding_periods is marts/mart_finding_periods, not marts/finding_periods).
    keys = gl.asset_keys_for([_node("scanner_escape_flaws"),
                              _node("mart_finding_periods", alias="finding_periods")])
    assert keys == ["marts/mart_finding_periods", "marts/scanner_escape_flaws",
                    "platform/dashboard_data_generation", "platform/dashboard_warmup"]


def test_asset_keys_for_seeds_and_staging():
    keys = gl.asset_keys_for([_node("weakness_classes", schema="reference", kind="seed"),
                              _node("stg_x", schema="staging")])
    assert {"reference/weakness_classes", "staging/stg_x"} <= set(keys)


def test_asset_keys_nothing_changed_is_empty():
    assert gl.asset_keys_for([]) == []


def test_asset_keys_add_migrations_when_changed():
    keys = gl.asset_keys_for([_node("a")], migrations_changed=True)
    assert set(gl.WAREHOUSE_SCHEMA_KEYS) <= set(keys)


def test_asset_keys_refuse_over_limit():
    with pytest.raises(gl.GoLiveError, match="41"):
        gl.asset_keys_for([_node(f"m{i}") for i in range(41)])


def test_asset_keys_keep_explicit_extras():
    keys = gl.asset_keys_for([], extra=["platform/forecasts"])
    assert "platform/forecasts" in keys and "platform/dashboard_warmup" in keys


def test_parse_dbt_ls_skips_log_lines():
    out = "\n".join(["01:00:00  Running with dbt", json.dumps(_node("a")), "",
                     json.dumps(_node("b", kind="test"))])
    assert [n["name"] for n in gl.parse_dbt_ls(out)] == ["a"]


def test_non_dbt_code_needs_explicit_assets():
    assert gl.non_dbt_code(["pipelines/data_dashboards/dashboard_warmup.py",
                            "pipelines/data_dashboards/devtools/golive.py",
                            "pipelines/dbt/models/x.sql", "README.md"]) == [
        "pipelines/data_dashboards/dashboard_warmup.py"]


def test_package_dbt_files_are_dbt_not_code():
    # A source's or pack's dbt package is selected through dbt ls, like the root project.
    assert gl.non_dbt_code([
        "pipelines/data_dashboards/sources/scanner/dbt/models/stg_scanner__issues.sql",
        "pipelines/data_dashboards/packs/legacy/dbt/dbt_project.yml",
        "pipelines/data_dashboards/sources/scanner/collect.py"]) == [
        "pipelines/data_dashboards/sources/scanner/collect.py"]


def test_report_is_short():
    text = gl.report({"revision": "abc1234", "build": "yes", "services": "3 up",
                      "refresh": "SUCCESS (5 assets)", "checks": "13 ok",
                      "warm-up": "success 113/113", "access": "40 of 40 checks as expected", "host port": "200"})
    assert len(text.splitlines()) <= 8


def test_warmup_readout_is_parameterized_and_qualified():
    from data_dashboards.devtools import warmup_status as ws

    assert "%s" in ws.QUERY and "OPERATOR(pg_catalog.=)" in ws.QUERY
    assert "ops.dashboard_warmup_runs" in ws.QUERY
    assert ws.describe(("success", 113, 113, 5, 5)) == "success 113/113, cache hits 5/5"
    assert ws.describe(None) == "no warm-up row for this run"


@pytest.mark.parametrize("run_id", ["x' or '1'='1", "", "0f8fad5b"])
def test_warmup_readout_refuses_a_bad_run_id(run_id):
    from data_dashboards.devtools import warmup_status as ws

    with pytest.raises(ValueError):
        ws.check_run_id(run_id)


KNOWN = {"marts/a", "platform/dashboard_warmup", "raw_scanner/issues", "scanner/collect"}


def test_launcher_accepts_known_keys():
    assert lr.check_keys(["marts/a", "platform/dashboard_warmup"], KNOWN, {"scanner/collect"}) == [
        "marts/a", "platform/dashboard_warmup"]


@pytest.mark.parametrize("key,why", [("marts/nope", "unknown"), ("raw_scanner/issues", "source"),
                                     ("scanner/collect", "source"), ("", "unknown")])
def test_launcher_refuses(key, why):
    with pytest.raises(lr.LaunchError, match=why):
        lr.check_keys(["marts/a", key], KNOWN, {"scanner/collect"})


def test_launcher_names_tests_logged_as_observations():
    message = ("Logging an `AssetObservation` instead of an `AssetCheckResult` for dbt test "
               "`scanner_escape_flaws_match_class_totals`.\n\nmore text")
    assert lr._OBSERVED.search(message).group(1) == "scanner_escape_flaws_match_class_totals"


def test_launcher_refuses_an_empty_list():
    with pytest.raises(lr.LaunchError):
        lr.check_keys([], KNOWN, set())


# --- instance code (template P4a): mounted, so a change recreates the services, no build ---

def _instance(tmp_path):
    base = tmp_path / "instance"
    (base / "sources" / "alpha" / "dbt" / "target").mkdir(parents=True)
    (base / "sources" / "alpha" / "source.toml").write_text("name = 'alpha'\n")
    (base / "sources" / "alpha" / "dbt" / "target" / "manifest.json").write_text("{}")
    (base / "packs" / "main").mkdir(parents=True)
    (base / "packs" / "main" / "pack.toml").write_text("name = 'main'\n")
    (base / "seeds").mkdir()
    (base / "seeds" / "a.csv").write_text("a\n")
    return base


def test_golive_instance_change_recreates_without_build(tmp_path):
    base = _instance(tmp_path)
    first = gl.instance_fingerprint(base)
    assert len(first) == 64 and gl.instance_fingerprint(base) == first
    assert not gl.needs_recreate(first, first)
    # Seeds and generated folders aren't code: no recreate for them.
    (base / "seeds" / "a.csv").write_text("a\n1\n")
    (base / "sources" / "alpha" / "dbt" / "target" / "manifest.json").write_text('{"x": 1}')
    (base / "packs" / "main" / "__pycache__").mkdir()
    (base / "packs" / "main" / "__pycache__" / "m.pyc").write_bytes(b"x")
    assert gl.instance_fingerprint(base) == first
    # A code change, a new file or a rename does.
    (base / "packs" / "main" / "pack.toml").write_text("name = 'main'\ntitle = 'M'\n")
    changed = gl.instance_fingerprint(base)
    assert changed != first and gl.needs_recreate(first, changed)
    (base / "packs" / "main" / "assets.py").write_text("")
    assert gl.instance_fingerprint(base) != changed
    # Unknown or garbled deployed fingerprint: recreate.
    assert gl.needs_recreate("unknown", changed) and gl.needs_recreate("", changed)
    assert gl.needs_recreate("none", changed)
    assert gl.instance_fingerprint(tmp_path / "missing") == "none"
    assert not gl.needs_recreate("none", "none")


def test_golive_cli_instance_commands(tmp_path, capsys, monkeypatch):
    base = _instance(tmp_path)
    assert gl.main(["instance-fingerprint", str(base)]) == 0
    assert capsys.readouterr().out.strip() == gl.instance_fingerprint(base)
    assert gl.main(["needs-recreate", "unknown", "abc"]) == 0
    fp = gl.instance_fingerprint(base)
    assert gl.main(["needs-recreate", fp, fp]) == 1
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(f"INSTANCE_DIR={base}\nOTHER='secret-value'\n")
    assert gl.main(["instance-dir"]) == 0
    out = capsys.readouterr().out
    assert out.strip() == str(base) and "secret-value" not in out
    (tmp_path / ".env").write_text("X=1\n")
    gl.main(["instance-dir"])
    assert capsys.readouterr().out.strip() == str(tmp_path / "instance-example")


def test_go_live_recreates_and_records_the_instance_fingerprint():
    import os
    from pathlib import Path

    root = os.environ.get("REPO_ROOT")
    if not root:
        pytest.skip("REPO_ROOT not set")
    text = (Path(root) / "scripts" / "go-live.sh").read_text()
    assert "helper needs-recreate" in text and "up_flags+=(--force-recreate)" in text
    assert "/opt/app/state/deployed_instance" in text
    assert text.index("helper needs-recreate") < text.index("helper keys")
    assert "[[ $recreate == yes ]] && migrations=1" in text


def test_dbt_workdir_lays_out_the_live_install(tmp_path, monkeypatch):
    from data_dashboards import discovery
    from data_dashboards.devtools import dbt_workdir

    root = tmp_path / "src_dbt"
    (root / "seeds").mkdir(parents=True)
    (root / "target").mkdir()
    (root / "dbt_project.yml").write_text(
        "name: data_dashboards\nmodels:\n  data_dashboards:\n    marts: {}\n"
        "seeds:\n  data_dashboards:\n    +schema: reference\n")
    monkeypatch.setenv("DBT_PROJECT_NAME", "legacy")  # an install's own name, as CI gets it
    (root / "seeds" / "stale.csv").write_text("x\n")
    seeds = tmp_path / "inst_seeds"
    seeds.mkdir()
    for name in dbt_workdir.SINGLE_SEEDS:
        (seeds / name).write_text(f"{name}\n")
    (seeds / "pack_only.csv").write_text("p\n")
    monkeypatch.setattr(discovery, "sources", lambda: [])
    monkeypatch.setattr(discovery, "packs", lambda: [])
    project = dbt_workdir.prepare(tmp_path / "work", root, seeds)
    assert project == tmp_path / "work" / "dbt"
    assert sorted(p.name for p in (project / "seeds").iterdir()) == ["dashboard_markers.csv",
                                                                    "news_watch.csv"]
    assert not (project / "target").exists()
    h1 = tmp_path / "work" / "data_dashboards" / "sources" / "hackerone" / "dbt" / "seeds"
    assert (h1 / "asset_map.csv").read_text() == "asset_map.csv\n"
    assert (project / "packages.yml").read_text().endswith("packages: []\n")
    named = (project / "dbt_project.yml").read_text()
    assert named.startswith("name: legacy\n") and "\n  legacy:\n" in named
    assert (root / "dbt_project.yml").read_text().startswith("name: data_dashboards\n")
