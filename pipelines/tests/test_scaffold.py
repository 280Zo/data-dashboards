"""scripts/new-source (template P7.3, devtools/scaffold.py): a scaffolded source loads as an
instance source, parses with dbt, and passes its own generated tests; nothing is overwritten.
Loading and importing it happen in child processes (dd_instance is registered per process)."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from data_dashboards.devtools import scaffold as sc

ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])


def _instance(tmp_path):
    (tmp_path / "instance" / "sources").mkdir(parents=True)
    return tmp_path / "instance"


def _child(code, instance, tmp_path, **env):
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code)],
                          env={**os.environ, "INSTANCE_CODE_DIR": str(instance),
                               "ETL_DB_PASSWORD": "parse-only", "TMP": str(tmp_path), **env},
                          capture_output=True, text=True, timeout=600)


def test_a_scaffolded_source_loads_parses_and_passes_its_tests(tmp_path):
    instance = _instance(tmp_path)
    files = sc.scaffold("tickets_x", instance / "sources", "Ticket desk X")
    names = {p.relative_to(instance / "sources" / "tickets_x").as_posix() for p in files}
    assert names == {"README.md", "__init__.py", "assets.py", "source.toml",
                     "migrations/0000_tickets_x_baseline.sql", "dbt/dbt_project.yml",
                     "dbt/models/sources.yml", "dbt/models/stg_tickets_x__items.sql",
                     "dbt/models/schema_tickets_x_staging.yml",
                     "tests/test_tickets_x_source.py"}
    text = "".join(p.read_text() for p in files)
    assert "@@" not in text and "Ticket desk X" in text

    done = _child("""
        import os
        from pathlib import Path
        from data_dashboards import discovery
        from data_dashboards.devtools import dbt_workdir
        (sources_root,), _ = discovery.instance_roots(Path(os.environ["INSTANCE_CODE_DIR"]))
        sources = discovery.load_sources([discovery.PLATFORM_ROOT, sources_root], ["tickets_x"])
        (m,) = sources
        assert (m.root, m.raw_schema, m.pool) == ("instance", "raw_tickets_x", "source_tickets_x")
        assets, configured = discovery.import_assets(m)
        assert configured() is True
        keys = {k.to_user_string() for a in assets for k in a.keys}
        assert keys == {"raw_tickets_x/items"}, keys
        discovery.sources = lambda: sources
        discovery.packs = lambda: []
        seeds = Path(os.environ["TMP"]) / "seeds"
        seeds.mkdir()
        for name in dbt_workdir.SINGLE_SEEDS:
            (seeds / name).write_text("h\\n")
        project = dbt_workdir.prepare(Path(os.environ["TMP"]) / "work",
                                      Path(os.environ["REPO_ROOT"]) / "pipelines" / "dbt", seeds)
        import subprocess
        for command in ("deps", "parse"):
            done = subprocess.run(["dbt", command, "--profiles-dir", ".",
                                   "--no-send-anonymous-usage-stats"], cwd=project,
                                  capture_output=True, text=True, timeout=300)
            assert done.returncode == 0, done.stdout[-1500:]
        import json
        nodes = json.loads((project / "target" / "manifest.json").read_text())["nodes"]
        assert "model.tickets_x.stg_tickets_x__items" in nodes, sorted(nodes)[:5]
        print("loaded and parsed")
    """, instance, tmp_path, REPO_ROOT=str(ROOT))
    assert done.returncode == 0 and "loaded and parsed" in done.stdout, done.stderr[-2000:]

    tests = instance / "sources" / "tickets_x" / "tests"
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           str(tests)], env={**os.environ, "INSTANCE_CODE_DIR": str(instance)},
                          capture_output=True, text=True, timeout=300, cwd=tmp_path)
    assert done.returncode == 0 and "3 passed" in done.stdout, done.stdout[-2000:]


@pytest.mark.parametrize("name", ["x", "1abc", "Abc", "a-b", "a b", "ab__c", "ab_", "github",
                                  "demo", "a" * 32, "../up"])
def test_bad_or_taken_names_are_refused(tmp_path, name):
    instance = _instance(tmp_path)
    with pytest.raises(sc.ScaffoldError):
        sc.scaffold(name, instance / "sources")
    assert list((instance / "sources").iterdir()) == []


@pytest.mark.parametrize("title", ['Bad "quote"', "back\\slash", "new\nline", "", "x" * 81])
def test_bad_titles_are_refused(tmp_path, title):
    instance = _instance(tmp_path)
    with pytest.raises(sc.ScaffoldError, match="title"):
        sc.scaffold("good_name", instance / "sources", title)


def test_nothing_is_overwritten(tmp_path):
    instance = _instance(tmp_path)
    (instance / "sources" / "mine").mkdir()
    (instance / "sources" / "mine" / "keep.txt").write_text("mine")
    with pytest.raises(sc.ScaffoldError, match="already exists"):
        sc.scaffold("mine", instance / "sources")
    assert [p.name for p in (instance / "sources" / "mine").iterdir()] == ["keep.txt"]


def test_new_source_refuses_the_example_folder():
    text = (ROOT / "scripts" / "new-source").read_text()
    assert "instance-example" in text and "data_dashboards.devtools.scaffold" in text
