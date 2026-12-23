"""One dbt package per source (template plan, Task 3.2), checked on the manifest the image builds
(dbt deps, then dbt parse): each staging model lives in its source's package, keeps its name,
schema and materialization (golden/dbt_models.txt), and each package's raw source is its own."""

import json
from pathlib import Path

import pytest

import data_dashboards  # noqa: E402

ROOT = Path(data_dashboards.__file__).resolve().parent.parent
MANIFEST = ROOT / "dbt" / "target" / "manifest.json"

pytestmark = pytest.mark.skipif(not MANIFEST.exists(), reason="no dbt manifest in this image")


def _manifest():
    return json.loads(MANIFEST.read_text())


def _dbt_sources() -> list[str]:
    """The enabled sources that have a dbt package (the platform's, or an install's too)."""
    from data_dashboards import discovery

    return [m.name for m in discovery.sources() if m.dbt_package is not None]


def test_every_staging_model_lives_in_its_source_package():
    models = [n for n in _manifest()["nodes"].values()
              if n["resource_type"] == "model" and n["name"].startswith("stg_")]
    from data_dashboards import discovery

    # the image's manifest holds every platform source's package, enabled or not
    shipped = {m.name for m in discovery.load_sources([discovery.PLATFORM_ROOT], None)
               if m.dbt_package is not None}
    assert {n["package_name"] for n in models} == shipped
    for node in models:
        source = node["name"][len("stg_"):].split("__")[0]
        assert node["package_name"] == source, node["unique_id"]
        assert node["config"]["schema"] == "staging" and node["config"]["materialized"] == "view"
        assert node["original_file_path"].startswith("models/")


def test_each_raw_source_is_defined_by_its_own_package():
    sources = _manifest()["sources"].values()
    by_name = {}
    for s in sources:
        by_name.setdefault(s["source_name"], set()).add(s["package_name"])
    for name in _dbt_sources():
        assert by_name[f"raw_{name}"] == {name}
    # ops is the platform's, except a source's own ops table (GitHub's repository activity).
    from data_dashboards.definitions import ROOT_PACKAGE as root

    assert by_name["ops"] == {root, "github"} and by_name["observations"] == {root}
    github_ops = {s["name"] for s in sources if s["source_name"] == "ops"
                  and s["package_name"] == "github"}
    assert github_ops == {"github_repository_activity"}


def test_root_project_has_no_staging_models_left():
    assert not (ROOT / "dbt" / "models" / "staging").exists()
    project = (ROOT / "dbt" / "dbt_project.yml").read_text()
    assert "staging:" not in project.split("models:", 1)[1].split("seeds:", 1)[0]


def test_the_project_parses_with_the_main_pack_off(tmp_path):
    # ENABLED_PACKS=pipeline_health: the root project and every source package must build
    # without the pack (no ref, macro or seed from it), so an install can run sources alone.
    import os
    import shutil
    import subprocess

    import data_dashboards
    from data_dashboards import discovery
    from data_dashboards.devtools import sync

    project = tmp_path / "dbt"
    shutil.copytree(ROOT / "dbt", project, ignore=shutil.ignore_patterns(
        "target", "logs", "dbt_packages", "package-lock.yml"))
    shutil.copytree(Path(data_dashboards.__file__).parent, tmp_path / "data_dashboards",
                    ignore=shutil.ignore_patterns("__pycache__", "target", "dbt_packages"))
    sources = discovery.load_sources([discovery.PLATFORM_ROOT], None)
    packs = discovery.load_packs([discovery.PLATFORM_PACK_ROOT], [], sources)
    assert [p.name for p in packs] == ["pipeline_health"]
    (project / "packages.yml").write_text(sync.render_packages_yml(sources, packs, project))
    env = {**os.environ, "ETL_DB_PASSWORD": "parse-only"}
    for command in ("deps", "parse"):
        done = subprocess.run(["dbt", command, "--profiles-dir", ".",
                               "--no-send-anonymous-usage-stats"],
                              cwd=project, env=env, capture_output=True, text=True, timeout=300)
        assert done.returncode == 0, done.stdout[-1500:]
    manifest = json.loads((project / "target" / "manifest.json").read_text())
    packages = {n["package_name"] for n in manifest["nodes"].values()}
    from data_dashboards.definitions import ROOT_PACKAGE

    assert packages == {ROOT_PACKAGE, "demo", "github", "hackerone", "reference"}


def test_staging_pre_hook_is_kept_in_every_package():
    for name in _dbt_sources():
        nodes = [n for n in _manifest()["nodes"].values()
                 if n["resource_type"] == "model" and n["package_name"] == name]
        assert nodes, name
        for node in nodes:
            hooks = [h["sql"] for h in node["config"]["pre-hook"]]
            assert any("statement_timeout" in h for h in hooks), node["unique_id"]
