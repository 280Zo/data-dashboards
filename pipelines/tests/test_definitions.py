from pathlib import Path

import dagster as dg
import pytest

from data_dashboards.definitions import defs


def test_definitions_load_and_wire_refresh():
    job = defs.resolve_job_def("refresh")
    assert job.tags["dd/job"] == "refresh"
    sensors = {s.name for s in defs.sensors}
    assert {
        "refresh_when_stale",
        "record_refresh_success",
        "record_refresh_failure",
        "record_refresh_canceled",
    } <= sensors


def _keys(assets) -> set:
    return {k for a in assets for k in a.keys}


def test_daily_source_gets_own_job_group_sensor():
    from data_dashboards import definitions as d
    from data_dashboards import discovery

    daily = [m for m in discovery.sources() if m.schedule.kind == "daily"]
    assert [m.name for m in daily] == ["reference"] and set(d.DAILY_SOURCES) == {"reference"}
    assert d.SEPARATE_SOURCES == frozenset({"reference"})
    graph = defs.resolve_asset_graph()
    refresh = defs.resolve_job_def("refresh").asset_layer.executable_asset_keys
    sensors = {s.name for s in defs.sensors}
    for m in daily:
        keys = _keys(d.DAILY_ASSETS_BY_SOURCE[m.name])
        assert keys and all(graph.get(k).group_name == m.name for k in keys)
        job = defs.resolve_job_def(m.schedule.job)
        assert job.tags["dd/job"] == m.schedule.job
        assert job.asset_layer.executable_asset_keys == keys
        assert not keys & refresh
        assert f"{m.name}_when_due" in sensors


def test_a_daily_source_outside_its_group_fails():
    from data_dashboards import definitions as d

    spec = dg.AssetSpec(["raw_x", "t"], group_name="elsewhere")

    @dg.multi_asset(specs=[spec], name="x_collect")
    def x_collect():
        pass

    with pytest.raises(ValueError, match="x.*group x"):
        d.check_daily_group("x", [x_collect])


def test_sources_init_has_no_named_imports():
    text = (Path(__file__).resolve().parent.parent / "data_dashboards" / "sources"
            / "__init__.py").read_text()
    for name in ("hackerone", "scanner", "github", "reference"):
        assert f"from .{name}" not in text and f"import {name}" not in text, name


def test_daily_plan_keeps_the_reference_wording():
    from datetime import UTC, datetime

    from data_dashboards import definitions as d

    now = datetime(2026, 12, 3, 5, tzinfo=UTC)
    assert d.plan_daily(now, now.replace(hour=4), None, 0, list, now, 3, "reference",
                        "Reference catalogs") == "Reference catalogs already loaded today."
    assert d.daily_label(d.DAILY_SOURCES["reference"]) == "Reference catalogs"


def test_refresh_defaults_to_every_four_hours():
    # A fresh interpreter, so the module reads an environment without the setting.
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "REFRESH_INTERVAL_MINUTES"}
    out = subprocess.run(
        [sys.executable, "-c",
         "from data_dashboards.definitions import REFRESH_INTERVAL_SECONDS as s; print(s)"],
        env=env, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == str(4 * 60 * 60)


def test_bad_refresh_interval_names_the_setting():
    # Dagster shows this message as the code location's load error (and the healthcheck
    # repeats it), so it must say which setting is wrong.
    import os
    import subprocess
    import sys

    env = {**os.environ, "REFRESH_INTERVAL_MINUTES": "abc"}
    out = subprocess.run([sys.executable, "-c", "import data_dashboards.definitions"],
                         env=env, capture_output=True, text=True)
    assert out.returncode != 0
    assert "REFRESH_INTERVAL_MINUTES must be a whole number of minutes" in out.stderr


def test_bad_epss_threshold_leaves_the_code_location_loading():
    # Only dbt reads the setting; a typo in it mustn't stop collection.
    import os
    import subprocess
    import sys

    env = {**os.environ, "EPSS_PRIORITY_THRESHOLD": "abc"}
    subprocess.run([sys.executable, "-c", "import data_dashboards.definitions"],
                   env=env, capture_output=True, text=True, check=True)


def test_dbt_step_fails_on_a_bad_epss_threshold(monkeypatch):
    from data_dashboards.definitions import dbt_models

    class NoDbt:
        def cli(self, *args, **kwargs):
            raise AssertionError("dbt must not run with a bad setting")

    monkeypatch.setenv("EPSS_PRIORITY_THRESHOLD", "-1")
    with pytest.raises(ValueError, match="^EPSS_PRIORITY_THRESHOLD must be a number from 0 to 100"):
        list(dbt_models(dg.build_asset_context(), dbt=NoDbt()))


def _seeds(tmp_path, *names):
    folder = tmp_path / "seeds"
    folder.mkdir()
    for name in names:
        (folder / name).write_text("h\n")
    return folder


def _manifest(tmp_path, *names):
    import json

    nodes = {f"seed.legacy.{n.removesuffix('.csv')}": {
        "resource_type": "seed", "name": n.removesuffix(".csv"),
        "original_file_path": f"seeds/{n}"} for n in names}
    nodes["model.legacy.findings"] = {"resource_type": "model", "name": "findings",
                                      "original_file_path": "models/core/findings.sql"}
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"nodes": nodes}))
    return path


def test_seeds_the_image_does_not_know_are_listed(tmp_path):
    # The instance folder is mounted live; a seed written there before the image that knows
    # it is deployed made every refresh fail (dagster-dbt has no asset for it).
    from data_dashboards.definitions import unknown_seeds

    folder = _seeds(tmp_path, "asset_map.csv", "new_one.csv", "b_new.csv", "notes.txt")
    assert unknown_seeds(_manifest(tmp_path, "asset_map.csv"), folder).excluded == [
        "b_new.csv", "new_one.csv"]
    assert unknown_seeds(_manifest(tmp_path, "asset_map.csv", "b_new.csv", "new_one.csv"),
                         folder) == ([], [])


def test_a_seed_the_models_need_but_the_folder_lacks_fails_plainly(tmp_path):
    from data_dashboards.definitions import unknown_seeds

    folder = _seeds(tmp_path, "asset_map.csv")
    with pytest.raises(ValueError, match=r"^Seed file seeds/remediation_deadlines\.csv is "
                                         r"missing from the instance folder"):
        unknown_seeds(_manifest(tmp_path, "asset_map.csv", "remediation_deadlines.csv"), folder)


def _package_manifest(tmp_path, enabled: dict[str, list[str]], disabled: dict[str, list[str]]):
    import json

    def node(package, name):
        return {"resource_type": "seed", "name": name, "package_name": package,
                "original_file_path": f"seeds/{name}.csv"}

    nodes = {f"seed.{p}.{n}": node(p, n) for p, names in enabled.items() for n in names}
    off = {f"seed.{p}.{n}": [node(p, n)] for p, names in disabled.items() for n in names}
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"nodes": nodes, "disabled": off}))
    return path


def _folder(tmp_path, name, *files):
    folder = tmp_path / name
    folder.mkdir()
    for f in files:
        (folder / f).write_text("h\n")
    return folder


def test_unknown_seeds_per_package(tmp_path):
    # Review Focus 5: each package's folder is checked against that package's seeds. The
    # install's flat seeds folder is an instance pack's and also holds the root's
    # dashboard_markers.csv, which the pack disables: never reported.
    from data_dashboards.definitions import unknown_seeds

    manifest = _package_manifest(tmp_path, {"legacy": ["dashboard_markers"],
                                            "main_pack": ["asset_map", "news_watch"]},
                                 {"main_pack": ["dashboard_markers"]})
    dirs = {"legacy": _folder(tmp_path, "root", "dashboard_markers.csv"),
            "main_pack": _folder(tmp_path, "pack", "asset_map.csv", "news_watch.csv",
                                   "dashboard_markers.csv", "new_one.csv", "x (copy).csv",
                                   ".x.csv", "a.draft.csv")}
    found = unknown_seeds(manifest, dirs)
    assert found.excluded == ["main_pack/new_one.csv"]
    assert found.ignored == ["main_pack/x (copy).csv"]
    (dirs["main_pack"] / "asset_map.csv").unlink()
    with pytest.raises(ValueError, match=r"seeds/asset_map\.csv is missing from the instance "
                                         r"folder \(INSTANCE_DIR/seeds\)"):
        unknown_seeds(manifest, dirs)


def test_a_seed_owned_by_another_package_is_not_unknown(tmp_path):
    from data_dashboards.definitions import unknown_seeds

    manifest = _package_manifest(tmp_path, {"legacy": ["dashboard_markers"],
                                            "main_pack": ["asset_map"]}, {})
    dirs = {"legacy": _folder(tmp_path, "root", "dashboard_markers.csv", "asset_map.csv"),
            "main_pack": _folder(tmp_path, "pack", "asset_map.csv")}
    assert unknown_seeds(manifest, dirs) == ([], [])


def test_dbt_step_excludes_an_unknown_pack_seed_by_file(monkeypatch, tmp_path):
    from data_dashboards import definitions as mod

    manifest = _package_manifest(tmp_path, {"legacy": ["dashboard_markers"],
                                            "main_pack": ["asset_map"]}, {})
    monkeypatch.setattr(mod, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(mod, "SEEDS_DIRS", {
        "legacy": _folder(tmp_path, "root", "dashboard_markers.csv"),
        "main_pack": _folder(tmp_path, "pack", "asset_map.csv", "new_one.csv")})
    dbt = RecordingDbt()
    with dg.instance_for_test() as instance:
        result = dg.materialize([mod.dbt_models], resources={"dbt": dbt}, instance=instance,
                                raise_on_error=False)
        assert result.success
        assert dbt.args == ["build", "--exclude", "path:seeds/new_one.csv"]
        tags = instance.get_run_by_id(result.run_id).tags
        assert tags[mod.UNKNOWN_SEEDS_TAG] == "main_pack/new_one.csv"


def test_core_models_name_no_vendor():
    # The root project is the platform's: no source's or an instance pack's names in it.
    root = Path(__file__).resolve().parent.parent / "dbt"
    files = [p for p in root.rglob("*") if p.is_file() and p.suffix in (".sql", ".yml", ".csv")
             and "target" not in p.parts and "dbt_packages" not in p.parts
             and p.name not in ("packages.yml", "package-lock.yml")]
    assert files
    for path in files:
        text = path.read_text().lower()
        for word in ("w" + "iz", "hackerone", "github", "h1_"):
            assert word not in text, (path.relative_to(root), word)


STRAYS = ["x (copy).csv", "asset_map-old.csv", "asset_map.old.csv", "my seed.csv", "café.csv"]


def test_stray_names_are_ignored_with_a_warning_not_a_failure(tmp_path):
    # Names dbt can't be told to skip by selector; .dbtignore hides them from dbt instead.
    from data_dashboards.definitions import unknown_seeds

    folder = _seeds(tmp_path, "asset_map.csv", *STRAYS)
    found = unknown_seeds(_manifest(tmp_path, "asset_map.csv"), folder)
    assert found.excluded == []
    assert found.ignored == sorted(STRAYS)


def test_dotfiles_and_drafts_are_ignored_silently(tmp_path):
    from data_dashboards.definitions import unknown_seeds

    folder = _seeds(tmp_path, "asset_map.csv", "._asset_map.csv", ".x.csv", "asset_map.draft.csv",
                    "new.draft.csv")
    assert unknown_seeds(_manifest(tmp_path, "asset_map.csv"), folder) == ([], [])


def test_a_dotfile_or_draft_does_not_stand_in_for_a_seed(tmp_path):
    from data_dashboards.definitions import unknown_seeds

    folder = _seeds(tmp_path, "._asset_map.csv", "asset_map.draft.csv")
    with pytest.raises(ValueError, match=r"seeds/asset_map\.csv is missing"):
        unknown_seeds(_manifest(tmp_path, "asset_map.csv"), folder)


class RecordingDbt:
    def __init__(self):
        self.args = None

    def cli(self, args, context=None, raise_on_error=True):
        from types import SimpleNamespace

        self.args = list(args)
        return SimpleNamespace(stream=lambda: iter(()), is_successful=lambda: True,
                               target_path=Path("/nonexistent-dbt-target"))


def test_dbt_step_skips_unknown_seeds_and_records_a_warning(monkeypatch, tmp_path):
    from data_dashboards import definitions as mod

    monkeypatch.setattr(mod, "SEEDS_DIRS", {"legacy": _seeds(tmp_path, "asset_map.csv", "new_one.csv")})
    monkeypatch.setattr(mod, "MANIFEST_PATH", _manifest(tmp_path, "asset_map.csv"))
    dbt = RecordingDbt()
    with dg.instance_for_test() as instance:
        result = dg.materialize([mod.dbt_models], resources={"dbt": dbt}, instance=instance,
                                raise_on_error=False)
        assert result.success
        assert dbt.args == ["build", "--exclude", "path:seeds/new_one.csv"]
        tags = instance.get_run_by_id(result.run_id).tags
        assert tags[mod.UNKNOWN_SEEDS_TAG] == "legacy/new_one.csv"
        warnings = [e.message for e in instance.all_logs(result.run_id)
                    if e.level == 30 and "new_one.csv" in (e.message or "")]
        assert warnings


def test_dbt_step_warns_about_stray_seed_names_and_builds(monkeypatch, tmp_path):
    from data_dashboards import definitions as mod

    monkeypatch.setattr(mod, "SEEDS_DIRS", {"legacy": _seeds(tmp_path, "asset_map.csv", "x (copy).csv",
                                                 "new_one.csv", "._asset_map.csv")})
    monkeypatch.setattr(mod, "MANIFEST_PATH", _manifest(tmp_path, "asset_map.csv"))
    dbt = RecordingDbt()
    with dg.instance_for_test() as instance:
        result = dg.materialize([mod.dbt_models], resources={"dbt": dbt}, instance=instance,
                                raise_on_error=False)
        assert result.success
        # The stray is kept from dbt by .dbtignore, so no selector names it.
        assert dbt.args == ["build", "--exclude", "path:seeds/new_one.csv"]
        tags = instance.get_run_by_id(result.run_id).tags
        assert tags[mod.UNKNOWN_SEEDS_TAG] == "legacy/new_one.csv, legacy/x (copy).csv"
        warnings = [e.message for e in instance.all_logs(result.run_id)
                    if e.level == 30 and "x (copy).csv" in (e.message or "")]
        assert warnings and "._asset_map.csv" not in warnings[0]


def test_dbt_step_builds_everything_when_seeds_match(monkeypatch, tmp_path):
    from data_dashboards import definitions as mod

    monkeypatch.setattr(mod, "SEEDS_DIRS", {"legacy": _seeds(tmp_path, "asset_map.csv")})
    monkeypatch.setattr(mod, "MANIFEST_PATH", _manifest(tmp_path, "asset_map.csv"))
    dbt = RecordingDbt()
    list(mod.dbt_models(dg.build_asset_context(), dbt=dbt))
    assert dbt.args == ["build"]


def _seed_files(tmp_path, **headers):
    folder = tmp_path / "seeds"
    folder.mkdir()
    for name, header in headers.items():
        (folder / f"{name}.csv").write_text(header + "\n")
    return folder


def test_seeds_whose_columns_changed_are_found(tmp_path):
    # Refresh b740fa8a failed: commit 7d2e68a added `rating` to correlation_overrides, and a
    # plain `dbt seed` inserts into the existing table, which lacked the column.
    from data_dashboards.definitions import changed_seeds

    folder = _seed_files(tmp_path, added="a,b,rating", removed="a", same="a,b",
                         reordered="b,a", spaced=" A , b ", new_seed="a")
    tables = {"added": ["a", "b"], "removed": ["a", "b"], "same": ["a", "b"],
              "reordered": ["a", "b"], "spaced": ["a", "b"]}
    names = ["added", "new_seed", "removed", "reordered", "same", "spaced"]
    # A seed without a table yet (new_seed) is created by dbt as usual.
    assert changed_seeds(folder, names, tables) == ["added", "removed"]


def test_seed_schema_is_the_dbt_projects():
    import yaml

    from data_dashboards.definitions import DBT_DIR, SEED_SCHEMA

    project = yaml.safe_load((DBT_DIR / "dbt_project.yml").read_text())
    assert project["seeds"][project["name"]]["+schema"] == SEED_SCHEMA


class Invocation:
    """A dbt run: whether it succeeded, the nodes run_results.json lists as failed, and the
    Dagster events its stream yields."""

    def __init__(self, call, ok, failed, events=()):
        self.call, self.ok, self.failed, self.events = call, ok, failed, list(events)
        # Where dbt wrote its artifacts; the state folder has no deployed revision in tests, so
        # the production-state save (prod_state.py) only logs why it skipped.
        self.target_path = Path("/nonexistent-dbt-target")

    def stream(self):
        self.call["ran"] = "stream"
        return iter(self.events)

    def wait(self):
        self.call["ran"] = "wait"
        return self

    def is_successful(self):
        return self.ok

    def get_artifact(self, name):
        assert name == "run_results.json"
        return {"results": [{"unique_id": uid, "status": "error"} for uid in self.failed]}


class ScriptedDbt:
    """Answers each dbt command with the next (ok, failed unique ids[, events]); records the
    commands."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def cli(self, args, context=None, raise_on_error=True):
        assert raise_on_error is False, "the step decides what a failure means"
        call = {"args": list(args), "context": context is not None, "ran": None}
        self.calls.append(call)
        return Invocation(call, *self.outcomes.pop(0))


SEED = "seed.legacy.correlation_overrides"


def _graph_manifest(tmp_path):
    # correlation_overrides -> correlation_decisions (view) -> h1_scanner_visibility, plus a test.
    import json

    nodes = {
        SEED: {"resource_type": "seed", "name": "correlation_overrides",
               "original_file_path": "seeds/correlation_overrides.csv"},
        "seed.legacy.asset_map": {"resource_type": "seed", "name": "asset_map",
                                  "original_file_path": "seeds/asset_map.csv"},
        "model.legacy.correlation_decisions": {"resource_type": "model",
                                               "name": "correlation_decisions"},
        "model.legacy.h1_scanner_visibility": {"resource_type": "model", "name": "h1_scanner_visibility"},
        "test.legacy.overrides_rating": {"resource_type": "test", "name": "overrides_rating"},
        "model.legacy.findings": {"resource_type": "model", "name": "findings"},
    }
    child_map = {
        SEED: ["model.legacy.correlation_decisions", "test.legacy.overrides_rating"],
        "model.legacy.correlation_decisions": ["model.legacy.h1_scanner_visibility"],
        "model.legacy.h1_scanner_visibility": [], "test.legacy.overrides_rating": [],
        "seed.legacy.asset_map": [], "model.legacy.findings": [],
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"nodes": nodes, "child_map": child_map}))
    return path


def _p4_setup(monkeypatch, tmp_path, header="k,note,rating", table=("k", "note")):
    from data_dashboards import definitions as mod

    monkeypatch.setattr(mod, "SEEDS_DIRS", {"legacy": _seed_files(
        tmp_path, asset_map="a", correlation_overrides=header)})
    monkeypatch.setattr(mod, "MANIFEST_PATH", _graph_manifest(tmp_path))
    asked = []

    def columns(names):
        asked.append(sorted(names))
        return {"asset_map": ["a"], "correlation_overrides": list(table)}

    monkeypatch.setattr(mod, "seed_table_columns", columns)
    return mod, asked


def _run(mod, dbt, selection=None):
    with dg.instance_for_test() as instance:
        result = dg.materialize([mod.dbt_models], resources={"dbt": dbt}, instance=instance,
                                raise_on_error=False, selection=selection)
        warnings = [e.message or "" for e in instance.all_logs(result.run_id) if e.level == 30]
    return result, warnings


BUILD = {"args": ["build"], "context": True, "ran": "stream"}
RELOAD = {"args": ["seed", "--full-refresh", "--select", "path:seeds/correlation_overrides.csv"],
          "context": False, "ran": "wait"}
REBUILD = {"args": ["build", "--select", "correlation_overrides+"], "context": True,
           "ran": "stream"}


def test_a_green_build_never_looks_at_seed_columns(monkeypatch, tmp_path):
    mod, asked = _p4_setup(monkeypatch, tmp_path)
    dbt = ScriptedDbt((True, []))
    result, _ = _run(mod, dbt)
    assert result.success and dbt.calls == [BUILD] and asked == []


def test_a_seed_failing_with_the_same_columns_is_not_reloaded(monkeypatch, tmp_path):
    # Nothing is dropped: the step fails as before, and the views keep their last data.
    mod, asked = _p4_setup(monkeypatch, tmp_path, header="k,note", table=("note", "k"))
    dbt = ScriptedDbt((False, [SEED]))
    result, _ = _run(mod, dbt)
    assert not result.success and dbt.calls == [BUILD]
    assert asked == [["correlation_overrides"]]


def test_a_seed_that_failed_with_new_columns_is_reloaded_then_rebuilt(monkeypatch, tmp_path):
    # Refresh b740fa8a: correlation_overrides gained `rating` (7d2e68a), the build failed on it.
    mod, _ = _p4_setup(monkeypatch, tmp_path)
    dbt = ScriptedDbt((False, [SEED]), (True, []), (True, []))
    result, warnings = _run(mod, dbt)
    assert result.success
    assert dbt.calls == [BUILD, RELOAD, REBUILD]
    assert any("correlation_overrides.csv" in w and "--full-refresh" in w for w in warnings)


def _output_name(mod, suffix):
    return next(n for n in mod.dbt_models.keys_by_output_name if n.endswith(suffix))


def test_dbt_outputs_are_optional():
    # A node that fails (or is skipped) yields no output; Dagster accepts that only because
    # dagster-dbt's outputs aren't required, and then skips what depends on it.
    from data_dashboards import definitions as mod

    assert not [n for n, out in mod.dbt_models.op.outs.items() if out.is_required]


def test_a_failed_rebuild_after_the_reload_names_the_models_and_fails(monkeypatch, tmp_path):
    mod, _ = _p4_setup(monkeypatch, tmp_path)
    dbt = ScriptedDbt((False, [SEED]), (True, []),
                      (False, ["model.legacy.h1_scanner_visibility"]))
    result, warnings = _run(mod, dbt)
    assert not result.success
    assert dbt.calls == [BUILD, RELOAD, REBUILD]
    named = [w for w in warnings if "correlation_decisions, h1_scanner_visibility" in w]
    assert named and "findings" not in named[0] and "overrides_rating" not in named[0]


def test_a_failed_reload_names_the_models_and_fails(monkeypatch, tmp_path):
    mod, _ = _p4_setup(monkeypatch, tmp_path)
    dbt = ScriptedDbt((False, [SEED]), (False, [SEED]))
    result, warnings = _run(mod, dbt)
    assert not result.success and dbt.calls == [BUILD, RELOAD]
    assert any("correlation_decisions, h1_scanner_visibility" in w for w in warnings)


def test_a_build_failing_elsewhere_reloads_nothing(monkeypatch, tmp_path):
    mod, asked = _p4_setup(monkeypatch, tmp_path)
    dbt = ScriptedDbt((False, ["model.legacy.findings"]))
    result, _ = _run(mod, dbt)
    assert not result.success and dbt.calls == [BUILD] and asked == []


def test_other_failures_still_fail_the_step_after_a_good_reload(monkeypatch, tmp_path):
    mod, _ = _p4_setup(monkeypatch, tmp_path)
    dbt = ScriptedDbt((False, [SEED, "model.legacy.findings"]), (True, []), (True, []))
    result, _ = _run(mod, dbt)
    assert not result.success and dbt.calls == [BUILD, RELOAD, REBUILD]


def test_the_column_check_failing_reloads_nothing(monkeypatch, tmp_path):
    mod, _ = _p4_setup(monkeypatch, tmp_path)

    def broken(names):
        raise RuntimeError("warehouse unreachable")

    monkeypatch.setattr(mod, "seed_table_columns", broken)
    dbt = ScriptedDbt((False, [SEED]))
    result, _ = _run(mod, dbt)
    assert not result.success and dbt.calls == [BUILD]


def test_a_partial_run_does_not_reload_seeds(monkeypatch, tmp_path):
    # A subset build might not recreate the views the drop cascades to.
    mod, _ = _p4_setup(monkeypatch, tmp_path)
    dbt = ScriptedDbt((False, [SEED]))
    one_key = sorted(mod.dbt_models.keys, key=lambda k: k.to_user_string())[0]
    result, warnings = _run(mod, dbt, selection=[one_key])
    assert not result.success and [c["args"][0] for c in dbt.calls] == ["build"]
    assert any("correlation_overrides.csv" in w and "full refresh" in w for w in warnings)


def test_models_downstream_of_a_seed_from_the_manifest(tmp_path):
    from data_dashboards.definitions import seed_downstream_models

    path = _graph_manifest(tmp_path)
    assert seed_downstream_models(path, ["correlation_overrides"]) == [
        "correlation_decisions", "h1_scanner_visibility"]
    assert seed_downstream_models(path, ["asset_map"]) == []


def test_the_image_seeds_match_its_manifest():
    # The image ships a manifest built from its own seeds folder; the guard must accept them.
    from data_dashboards.definitions import MANIFEST_PATH, ROOT_PACKAGE, SEEDS_DIRS, unknown_seeds

    assert unknown_seeds(MANIFEST_PATH, SEEDS_DIRS) == ([], [])
    # Every platform package's seeds folder is checked: the root's and HackerOne's (an instance
    # pack's comes with the instance).
    assert set(SEEDS_DIRS) == {ROOT_PACKAGE, "hackerone"}


def test_package_seed_dir_follows_seed_paths_inside_its_root(tmp_path):
    from data_dashboards.definitions import package_seed_dir

    base = tmp_path / "instance"
    package = base / "packs" / "main" / "dbt"
    package.mkdir(parents=True)
    (base / "seeds").mkdir()
    (package / "dbt_project.yml").write_text('name: main_pack\nseed-paths: ["../../../seeds"]\n')
    assert package_seed_dir(package, base) == ("main_pack", (base / "seeds").resolve())
    (package / "dbt_project.yml").write_text("name: main_pack\n")
    assert package_seed_dir(package, base) is None  # default seeds/, absent
    (package / "dbt_project.yml").write_text('name: m\nseed-paths: ["../../../../elsewhere"]\n')
    with pytest.raises(ValueError, match="seed-paths leaves"):
        package_seed_dir(package, base)
    (package / "dbt_project.yml").write_text('name: m\nseed-paths: ["a", "b"]\n')
    with pytest.raises(ValueError, match="one folder"):
        package_seed_dir(package, base)


def test_hackerone_assets_registered():
    graph = defs.resolve_asset_graph()
    keys = {k.to_user_string() for k in graph.get_all_asset_keys()}
    tables = ["programs", "structured_scopes", "weaknesses", "activities", "reports"]
    assert {f"raw_hackerone/{t}" for t in tables} <= keys
    node = graph.get(dg.AssetKey(["raw_hackerone", "reports"]))
    assert node.pools == {"source_hackerone"}
    parents = {k.to_user_string() for k in node.parent_keys}
    assert {"ops/collection_runs", "observations/presence_events"} <= parents


def test_github_assets_registered():
    graph = defs.resolve_asset_graph()
    keys = {k.to_user_string() for k in graph.get_all_asset_keys()}
    assert {"raw_github/repositories", "raw_github/pull_requests", "raw_github/commits"} <= keys
    node = graph.get(dg.AssetKey(["raw_github", "commits"]))
    assert node.pools == {"source_github"}
    parents = {k.to_user_string() for k in node.parent_keys}
    assert {"ops/collection_runs", "observations/presence_events"} <= parents
    # dbt's GitHub models read what the collector writes.
    stg = graph.get(dg.AssetKey(["staging", "stg_github__commits"]))
    assert "raw_github/commits" in {k.to_user_string() for k in stg.parent_keys}


CONFIGURED_OK = [("scanner", "all", "success", None), ("scanner", "issues", "success", None),
                 ("hackerone", "programs", "success", None)]


def _materialize_health(monkeypatch, phases, failing=(), tags=None):
    from contextlib import contextmanager

    from data_dashboards import definitions as mod

    @contextmanager
    def fake_warehouse():
        yield object()

    seen: dict = {}

    def latest_phases(conn, run_ids):
        seen["run_ids"] = list(run_ids)
        return phases

    monkeypatch.setattr(mod, "warehouse", fake_warehouse)
    monkeypatch.setattr(mod, "latest_phases", latest_phases)
    monkeypatch.setattr(mod, "failing_datasets", lambda conn: set(failing))
    result = dg.materialize([mod.source_health], raise_on_error=False, tags=tags or {})
    return result, seen


def test_source_health_fails_the_run_when_a_source_phase_failed(monkeypatch):
    result, _ = _materialize_health(
        monkeypatch, [*CONFIGURED_OK, ("scanner", "projects", "failure", "ApiError")])
    assert not result.success


def test_source_health_passes_when_no_phase_failed(monkeypatch):
    result, seen = _materialize_health(monkeypatch, CONFIGURED_OK)
    assert result.success
    assert len(seen["run_ids"]) == 1


def test_source_problems_rules():
    from data_dashboards.definitions import source_problems

    not_configured = [("hackerone", "all", "skipped", "not_configured"),
                      ("scanner", "all", "skipped", "not_configured")]
    assert source_problems(not_configured, set()) == []
    assert source_problems(CONFIGURED_OK, set()) == []
    # configured, but nothing collected: every dataset not_entitled
    denied = [("hackerone", "programs", "skipped", "not_entitled"),
              ("hackerone", "reports", "skipped", "not_entitled")]
    assert source_problems(denied, set()) == [("hackerone", "all", "no_successful_dataset")]
    # introspection refused: scanner/all succeeded, every dataset skipped
    blocked = [("scanner", "all", "success", None), ("scanner", "schema", "skipped",
                                                "introspection_blocked"),
               ("scanner", "issues", "skipped", "introspection_blocked")]
    assert source_problems(blocked, set()) == [("scanner", "all", "no_successful_dataset")]
    # HackerOne lost its programs
    lost = [("hackerone", "programs", "skipped", "no_programs"),
            ("hackerone", "reports", "skipped", "no_programs")]
    assert source_problems(lost, set()) == [("hackerone", "all", "no_successful_dataset")]
    # marts.source_freshness says an attempted dataset is failing
    assert source_problems(CONFIGURED_OK, {("scanner", "issues"), ("scanner", "gone_dataset")}) == [
        ("scanner", "issues", "failing_in_source_freshness")]
    # an invalid configuration is a failure of scanner/all
    assert source_problems([("scanner", "all", "failure", "invalid_configuration")], set()) == [
        ("scanner", "all", "invalid_configuration")]


def test_turned_off_hackerone_datasets_keep_the_refresh_green():
    from data_dashboards.definitions import source_problems

    rows = [("hackerone", "programs", "success", None),
            ("hackerone", "reports", "success", None),
            ("hackerone", "swag", "skipped", "turned_off"),
            ("hackerone", "billing_transactions", "skipped", "turned_off")]
    assert source_problems(rows, set()) == []


def test_source_health_fails_on_a_skipped_outage(monkeypatch):
    result, _ = _materialize_health(monkeypatch, [
        ("hackerone", "programs", "skipped", "no_programs"),
        ("scanner", "all", "skipped", "not_configured")])
    assert not result.success


def test_source_health_checks_the_original_run_of_a_re_execution(monkeypatch):
    result, seen = _materialize_health(
        monkeypatch, [*CONFIGURED_OK, ("scanner", "issues", "failure", "ApiError")],
        tags={"dagster/parent_run_id": "parent-run", "dagster/root_run_id": "root-run"})
    assert not result.success
    assert seen["run_ids"][1:] == ["parent-run", "root-run"]


def test_run_lineage_reads_parent_and_root_tags():
    from types import SimpleNamespace

    from data_dashboards.definitions import run_lineage

    run = SimpleNamespace(run_id="new", tags={"dagster/parent_run_id": "p",
                                              "dagster/root_run_id": "p"})
    assert run_lineage(run) == ["new", "p"]
    assert run_lineage(SimpleNamespace(run_id="only", tags={})) == ["only"]


def test_source_health_step_key_matches_the_op():
    from data_dashboards.definitions import SOURCE_HEALTH_STEP, source_health

    # The step key of a single-asset op is its op name (key prefix included).
    assert source_health.op.name == SOURCE_HEALTH_STEP


def test_refresh_status_is_degraded_when_only_source_health_failed():
    from data_dashboards.definitions import SOURCE_HEALTH_STEP, refresh_status

    assert refresh_status("failure", {SOURCE_HEALTH_STEP}) == "degraded"
    assert refresh_status("failure", {SOURCE_HEALTH_STEP, "dbt_models"}) == "failure"
    assert refresh_status("failure", set()) == "failure"
    assert refresh_status("success", set()) == "success"
    assert refresh_status("canceled", {SOURCE_HEALTH_STEP}) == "canceled"


def test_a_degraded_run_counts_as_fresh_for_the_refresh_sensor():
    from types import SimpleNamespace

    from data_dashboards.definitions import SOURCE_HEALTH_STEP, last_refresh_state

    def record(run_id, status, end):
        return SimpleNamespace(end_time=end,
                               dagster_run=SimpleNamespace(run_id=run_id, status=status))

    failed_steps = {"deg": {SOURCE_HEALTH_STEP}, "bad": {"dbt_models"}}
    steps = lambda run_id: failed_steps.get(run_id, set())  # noqa: E731
    assert last_refresh_state(record("deg", dg.DagsterRunStatus.FAILURE, 200.0), steps) == (
        "ok", 200.0)
    assert last_refresh_state(record("bad", dg.DagsterRunStatus.FAILURE, 300.0), steps) == (
        "failure", 300.0)
    assert last_refresh_state(record("ok", dg.DagsterRunStatus.SUCCESS, 100.0), steps) == (
        "ok", 100.0)
    assert last_refresh_state(None, steps) is None


HOUR = 3600.0
INTERVALS = {"hackerone": 4 * HOUR, "scanner": 4 * HOUR}


def test_every_source_is_due_on_first_start():
    from data_dashboards.definitions import plan_refresh

    assert plan_refresh(10 * HOUR, {"hackerone": None, "scanner": None}, INTERVALS, None) == [
        "hackerone", "scanner"]


def test_only_sources_past_their_own_interval_are_due():
    from data_dashboards.definitions import plan_refresh

    now = 10 * HOUR
    intervals = {"hackerone": 1 * HOUR, "scanner": 24 * HOUR}
    collected = {"hackerone": now - 2 * HOUR, "scanner": now - 2 * HOUR}
    assert plan_refresh(now, collected, intervals, None) == ["hackerone"]
    assert plan_refresh(now, {"hackerone": None, "scanner": now - HOUR}, INTERVALS, None) == [
        "hackerone"]


def test_nothing_runs_while_every_source_is_fresh():
    from data_dashboards.definitions import plan_refresh

    now = 10 * HOUR
    assert plan_refresh(now, {"hackerone": now - HOUR, "scanner": now - HOUR}, INTERVALS,
                        ("ok", now - HOUR)) is None


def test_a_failed_refresh_is_retried_after_the_delay_even_when_sources_are_fresh():
    # dbt failing (not just a source) leaves the models stale: rebuild them, collect nothing.
    from data_dashboards.definitions import RETRY_AFTER_FAILURE_SECONDS, plan_refresh

    now = 10 * HOUR
    fresh = {"hackerone": now - HOUR, "scanner": now - HOUR}
    soon = now - RETRY_AFTER_FAILURE_SECONDS / 2
    later = now - RETRY_AFTER_FAILURE_SECONDS - 1
    assert plan_refresh(now, fresh, INTERVALS, ("failure", soon)) is None
    assert plan_refresh(now, fresh, INTERVALS, ("failure", later)) == []
    due = {"hackerone": None, "scanner": now - HOUR}
    assert plan_refresh(now, due, INTERVALS, ("failure", soon)) is None


def _fake_instance(events, runs):
    from types import SimpleNamespace

    return SimpleNamespace(
        get_latest_materialization_event=lambda key: events.get(key),
        get_run_record_by_id=lambda run_id: runs.get(run_id))


def _event(key, timestamp, run_id, configured=True):
    from types import SimpleNamespace

    meta = {"configured": dg.MetadataValue.bool(configured)}
    return SimpleNamespace(
        timestamp=timestamp, run_id=run_id,
        asset_materialization=dg.AssetMaterialization(key, metadata=meta))


def test_a_source_counts_from_the_start_of_the_run_that_collected_it():
    # Sources finish at different times in one run; timing from the end would pull their
    # schedules apart into separate refreshes.
    from types import SimpleNamespace

    from data_dashboards.definitions import collected_at

    key = dg.AssetKey(["raw_scanner", "issues"])
    instance = _fake_instance({key: _event(key, 900.0, "r1")},
                              {"r1": SimpleNamespace(start_time=100.0)})
    assert collected_at(instance, key) == 100.0


def test_a_runless_collection_counts_from_its_own_time():
    from data_dashboards.definitions import collected_at

    key = dg.AssetKey(["raw_scanner", "issues"])
    assert collected_at(_fake_instance({key: _event(key, 900.0, "")}, {}), key) == 900.0
    assert collected_at(_fake_instance({}, {}), key) is None


def test_a_source_configured_since_its_last_collection_counts_as_never_collected():
    # Filling in a source's credentials should collect it on the next tick, not an
    # interval later.
    from types import SimpleNamespace

    from data_dashboards.definitions import collected_at

    key = dg.AssetKey(["raw_scanner", "issues"])
    instance = _fake_instance({key: _event(key, 900.0, "r1", configured=False)},
                              {"r1": SimpleNamespace(start_time=100.0)})
    assert collected_at(instance, key, configured_now=True) is None


def test_a_source_still_not_configured_keeps_its_schedule():
    # Otherwise every finished refresh would make the source due again: a run a minute.
    from types import SimpleNamespace

    from data_dashboards.definitions import collected_at

    key = dg.AssetKey(["raw_scanner", "issues"])
    instance = _fake_instance({key: _event(key, 900.0, "r1", configured=False)},
                              {"r1": SimpleNamespace(start_time=100.0)})
    assert collected_at(instance, key, configured_now=False) == 100.0


def test_refresh_sensor_does_not_loop_while_sources_are_unconfigured():
    from data_dashboards import definitions as d

    with dg.instance_for_test() as instance:
        for key in d.SOURCE_MARKERS.values():
            instance.report_runless_asset_event(dg.AssetMaterialization(
                key, metadata={"configured": dg.MetadataValue.bool(False)}))
        tick = d.refresh_when_stale(dg.build_sensor_context(instance=instance))
        assert isinstance(tick, dg.SkipReason)


def test_two_sources_collected_in_one_run_stay_on_one_schedule():
    from types import SimpleNamespace

    from data_dashboards.definitions import collected_at, plan_refresh

    h1 = dg.AssetKey(["raw_hackerone", "activities"])
    scanner = dg.AssetKey(["raw_scanner", "issues"])
    start = 1000.0
    instance = _fake_instance({h1: _event(h1, start + 60, "r1"), scanner: _event(scanner, start + 900, "r1")},
                              {"r1": SimpleNamespace(start_time=start)})
    collected = {"hackerone": collected_at(instance, h1), "scanner": collected_at(instance, scanner)}
    assert plan_refresh(start + INTERVALS["scanner"] + 120, collected, INTERVALS, ("ok", start + 900)) == [
        "hackerone", "scanner"]


def test_a_partial_refresh_still_reports_a_failing_source_it_did_not_collect():
    from data_dashboards.definitions import source_problems

    phases = [("hackerone", "all", "success", None), ("hackerone", "reports", "success", None)]
    assert source_problems(phases, {("scanner", "issues")}) == [
        ("scanner", "issues", "failing_in_source_freshness")]


def test_dbt_models_depend_on_migrations():
    graph = defs.resolve_asset_graph()
    freshness = next(k for k in graph.get_all_asset_keys() if k.path[-1] == "source_freshness")
    upstream = {k.to_user_string() for k in graph.get(freshness).parent_keys}
    assert "ops/collection_runs" in upstream


# --- dashboard data generation (D48a) ---

def test_dashboard_data_generation_sets_the_run_id(monkeypatch):
    from contextlib import contextmanager

    from data_dashboards import definitions as mod

    executed = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            executed.append((" ".join(sql.split()), params))

    class Conn:
        def cursor(self):
            return Cursor()

    @contextmanager
    def fake_warehouse():
        yield Conn()

    monkeypatch.setattr(mod, "warehouse", fake_warehouse)
    result = dg.materialize([mod.dashboard_data_generation], raise_on_error=True)
    assert result.success
    [(sql, params)] = executed
    assert sql.startswith("INSERT INTO marts.dashboard_data_generation (id, generation, set_at)")
    assert "ON CONFLICT (id) DO UPDATE" in sql
    assert params == (result.run_id,)


# --- the platform alone (template P4a: an install's own sources and packs are tested with the
# instance; these keep the same guarantees for the platform's sources) ---

def test_interval_sources_are_in_refresh():
    from data_dashboards import definitions as d
    from data_dashboards import discovery

    interval = [m.name for m in discovery.sources() if m.schedule.kind == "interval"]
    assert sorted(interval) == sorted(d.ASSETS_BY_SOURCE) == ["github", "hackerone"]
    refresh = defs.resolve_job_def("refresh").asset_layer.executable_asset_keys
    for name in interval:
        keys = _keys(d.ASSETS_BY_SOURCE[name])
        assert keys and keys <= refresh, name


def test_dbtignore_hides_strays_dotfiles_and_drafts_from_dbt(tmp_path):
    # dbt itself parses a copy of the project with every kind of stray file in the root
    # project's seeds/: only the real seeds and an identifier-named newcomer become nodes.
    import json
    import os
    import shutil
    import subprocess

    import data_dashboards
    from data_dashboards.definitions import DBT_DIR

    # The image's layout: the root project beside the package tree its packages.yml points into.
    project = tmp_path / "dbt"
    shutil.copytree(DBT_DIR, project, ignore=shutil.ignore_patterns(
        "target", "logs", "dbt_packages", "package-lock.yml"))
    shutil.copytree(Path(data_dashboards.__file__).parent, tmp_path / "data_dashboards",
                    ignore=shutil.ignore_patterns("__pycache__", "target", "dbt_packages"))
    seeds = project / "seeds"
    header = (seeds / "news_watch.csv").read_text().splitlines()[0] + "\n"
    for name in [*STRAYS, "._news_watch.csv", ".hidden.csv", "news_watch.draft.csv",
                 "new_one.csv"]:
        (seeds / name).write_text(header)
    env = {**os.environ, "ETL_DB_PASSWORD": "parse-only"}
    for command in ("deps", "parse"):
        subprocess.run(["dbt", command, "--profiles-dir", ".", "--no-send-anonymous-usage-stats"],
                       cwd=project, env=env, check=True, capture_output=True, timeout=300)
    manifest = json.loads((project / "target" / "manifest.json").read_text())
    parsed = sorted((n["package_name"], os.path.basename(n["original_file_path"]))
                    for n in manifest["nodes"].values() if n["resource_type"] == "seed")
    from data_dashboards.definitions import ROOT_PACKAGE as root

    assert parsed == [(root, "dashboard_markers.csv"), (root, "new_one.csv"),
                      (root, "news_watch.csv"), ("hackerone", "asset_map.csv")]


def test_source_health_runs_after_dbt():
    graph = defs.resolve_asset_graph()
    node = graph.get(dg.AssetKey(["platform", "source_health"]))
    assert "source_freshness" in {k.path[-1] for k in node.parent_keys}


def test_source_intervals_default_to_the_shared_setting():
    from data_dashboards.definitions import source_intervals

    assert source_intervals({"REFRESH_INTERVAL_MINUTES": "240"}) == {
        "github": 4 * HOUR, "hackerone": 4 * HOUR}
    assert source_intervals({}) == {"github": 4 * HOUR, "hackerone": 4 * HOUR}
    assert source_intervals({"REFRESH_INTERVAL_MINUTES": "240",
                             "GITHUB_REFRESH_INTERVAL_MINUTES": "60",
                             "HACKERONE_REFRESH_INTERVAL_MINUTES": " "}) == {
        "github": 1 * HOUR, "hackerone": 4 * HOUR}


@pytest.mark.parametrize("value", ["0", "-5", "soon", "1.5"])
def test_bad_source_intervals_are_rejected(value):
    from data_dashboards.definitions import source_intervals

    with pytest.raises(ValueError, match="GITHUB_REFRESH_INTERVAL_MINUTES"):
        source_intervals({"GITHUB_REFRESH_INTERVAL_MINUTES": value})


def test_a_partial_refresh_selects_its_sources_and_every_model():
    from data_dashboards.definitions import SOURCE_KEYS, refresh_request

    graph = defs.resolve_asset_graph()
    # External keys (dbt sources nothing produces) can't be run, so they're never selected.
    # The reference catalogs have their own job.
    every = {k for k in graph.get_all_asset_keys() if graph.get(k).is_materializable
             and k.path[0] != "raw_reference"}
    collected = {k for keys in SOURCE_KEYS.values() for k in keys}
    hackerone = set(SOURCE_KEYS["hackerone"])
    request = refresh_request(["github"])
    chosen = set(request.asset_selection)
    assert set(SOURCE_KEYS["github"]) <= chosen
    assert not chosen & hackerone
    assert every - collected <= chosen
    assert not any(k.path[0] == "raw_reference" for k in chosen)
    assert request.tags["dd/sources"] == "github"
    # Nothing due but a retry: models only.
    assert not set(refresh_request([]).asset_selection) & collected


def test_refresh_sensor_collects_only_the_sources_that_are_due():
    from data_dashboards.definitions import SOURCE_KEYS, SOURCE_MARKERS, refresh_when_stale

    with dg.instance_for_test() as instance:
        # Runless test materializations carry no "configured" flag, so none counts as a
        # not-configured run.
        first = refresh_when_stale(dg.build_sensor_context(instance=instance))
        assert isinstance(first, dg.RunRequest) and first.asset_selection is None

        instance.report_runless_asset_event(dg.AssetMaterialization(SOURCE_MARKERS["github"]))
        second = refresh_when_stale(dg.build_sensor_context(instance=instance))
        assert isinstance(second, dg.RunRequest)
        assert second.tags["dd/sources"] == "hackerone"
        assert not set(second.asset_selection) & set(SOURCE_KEYS["github"])

        instance.report_runless_asset_event(dg.AssetMaterialization(SOURCE_MARKERS["hackerone"]))
        third = refresh_when_stale(dg.build_sensor_context(instance=instance))
        assert isinstance(third, dg.SkipReason)


def test_a_full_refresh_runs_the_whole_job():
    from data_dashboards.definitions import refresh_request

    request = refresh_request(["github", "hackerone"])
    assert request.asset_selection is None
    assert request.tags["dd/sources"] == "github,hackerone"
    # One of two sources is a partial refresh.
    assert refresh_request(["hackerone"]).asset_selection is not None


def test_dashboard_data_generation_runs_after_dbt_in_every_refresh():
    from data_dashboards.definitions import NON_SOURCE_KEYS

    graph = defs.resolve_asset_graph()
    key = dg.AssetKey(["platform", "dashboard_data_generation"])
    parents = {k.path[-1] for k in graph.get(key).parent_keys}
    # After every mart, so a chart cached after it reads the new data.
    assert {"source_freshness", "platform_refresh_history"} <= parents
    assert key in NON_SOURCE_KEYS
