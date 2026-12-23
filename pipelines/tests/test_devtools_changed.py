"""scripts/test-changed.sh's helpers: the CI schema name, which tests a change needs, stale CI
schemas, the verdict, and the Dagster run query it shares with scripts/go-live.sh."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from data_dashboards.devtools import changed as ch
from data_dashboards.devtools import dagster_runs as dr

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def test_ci_schema_name_shape():
    assert ch.ci_schema_name(datetime(2026, 12, 14, 12, 0), "AB12CD3EF") == "ci_20261214t1200_ab12cd3"


@pytest.mark.parametrize("revision", ["", "not hex!", "../x"])
def test_ci_schema_name_without_a_usable_revision(revision):
    name = ch.ci_schema_name(NOW, revision)
    assert name == "ci_20261214t1200_local"


def _tests(tmp_path: Path) -> Path:
    root = tmp_path / "tests"
    (root / "integration").mkdir(parents=True)
    (root / "test_scanner_assets.py").write_text("from data_dashboards.sources.scanner.assets import x\n")
    (root / "test_scanner_other.py").write_text("from data_dashboards.sources.scanner import assets\n")
    (root / "test_unrelated.py").write_text("from data_dashboards.framework import db\n")
    (root / "test_dbt_guards.py").write_text("")
    (root / "test_repo_files.py").write_text("")
    (root / "test_superset_analyst_access.py").write_text("SUPERSET = 'analyst_access.py'\n")
    (root / "integration" / "test_scanner_collect_db.py").write_text(
        "from data_dashboards.sources.scanner.assets import x\n")
    return root


def test_select_tests_by_import_and_name(tmp_path):
    root = _tests(tmp_path)
    picked = ch.select_tests(["pipelines/data_dashboards/sources/scanner/assets.py"], root)
    assert picked == ["tests/test_scanner_assets.py", "tests/test_scanner_other.py"]


def test_select_tests_never_picks_integration_tests(tmp_path):
    root = _tests(tmp_path)
    assert all("integration" not in p for p in
               ch.select_tests(["pipelines/data_dashboards/sources/scanner/assets.py"], root))


def test_select_tests_dbt_change_adds_guards(tmp_path):
    root = _tests(tmp_path)
    picked = ch.select_tests(["pipelines/dbt/models/marts/x.sql"], root)
    assert picked == ["tests/test_dbt_guards.py", "tests/test_repo_files.py"]


def test_select_tests_a_changed_test_runs_itself(tmp_path):
    root = _tests(tmp_path)
    assert ch.select_tests(["pipelines/tests/test_unrelated.py"], root) == ["tests/test_unrelated.py"]


def test_select_tests_superset_file_by_name(tmp_path):
    root = _tests(tmp_path)
    assert ch.select_tests(["superset/analyst_access.py"], root) == [
        "tests/test_superset_analyst_access.py"]


def test_select_tests_toolkit_change_runs_the_toolkit_suite(tmp_path):
    root = _tests(tmp_path)
    (root / "test_toolkit.py").write_text("")
    for path in ("superset/toolkit/api.py", "superset/toolkit/tests/test_page.py",
                 "superset/toolkit/README.md", "superset/Dockerfile"):
        assert "tests/test_toolkit.py" in ch.select_tests([path], root), path
    assert "tests/test_toolkit.py" not in ch.select_tests(["superset/bootstrap.sh"], root)


def test_select_tests_docs_only_is_empty(tmp_path):
    assert ch.select_tests(["docs/notes.md"], _tests(tmp_path)) == []


def test_select_shell_tests(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "test-check-publishable.sh").write_text("")
    assert ch.select_shell_tests(["scripts/check-publishable.sh"], tmp_path) == [
        "scripts/test-check-publishable.sh"]
    assert ch.select_shell_tests(["scripts/test-check-publishable.sh"], tmp_path) == [
        "scripts/test-check-publishable.sh"]
    assert ch.select_shell_tests(["scripts/watchdog.sh"], tmp_path) == []


@pytest.mark.parametrize("path", [
    "pipelines/data_dashboards/sources/scanner/dbt/models/stg_scanner__issues.sql",
    "pipelines/data_dashboards/sources/github/dbt/dbt_project.yml",
    "pipelines/data_dashboards/packs/legacy/dbt/models/marts/findings.sql",
    "pipelines/dbt/packages.yml",
])
def test_changed_maps_source_dbt_paths(path):
    assert ch.needs_test_image([path])
    tests_root = Path(__file__).resolve().parent
    assert set(ch.GUARD_TESTS) <= set(ch.select_tests([path], tests_root))


def test_python_in_a_source_folder_is_not_a_dbt_change():
    assert not ch.needs_test_image(["pipelines/data_dashboards/sources/scanner/collect.py"])


def test_the_runner_never_selects_itself(tmp_path):
    # scripts/test-changed.sh is the runner, not a shell test: picking it when it changes ran
    # the whole check again inside itself (a second dbt build and test container, no denylist),
    # which stalled the host's disk for over an hour (2026-12-14).
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("test-changed.sh", "test-go-live.sh"):
        (scripts / name).write_text("")
    assert ch.select_shell_tests(["scripts/test-changed.sh", "scripts/go-live.sh"],
                                 tmp_path) == ["scripts/test-go-live.sh"]
    assert ch.select_shell_tests(["scripts/test-changed.sh"], tmp_path) == []


@pytest.mark.parametrize("changed,expected", [
    (["pipelines/data_dashboards/x.py"], False),
    (["pipelines/tests/test_x.py"], False),
    (["pipelines/dbt/models/x.sql"], True),
    (["pipelines/pyproject.toml"], True),
    (["pipelines/uv.lock"], True),
    (["pipelines/Dockerfile"], True),
])
def test_needs_test_image(changed, expected):
    assert ch.needs_test_image(changed) is expected


def test_stale_ci_schemas_only_ci_and_old():
    names = ["marts", "ci_20261213t1100_ab12cd3_marts", "ci_20261214t1100_ab12cd3_marts",
             "ci_garbage", "ci_20261201t0000_local"]
    assert ch.stale_ci_schemas(names, NOW) == ["ci_20261201t0000_local",
                                               "ci_20261213t1100_ab12cd3_marts"]


@pytest.mark.parametrize("rcs,overlap,expected", [
    ((0, 0, 0), False, "pass"),
    ((0, 0, 0), True, "rerun"),
    ((1, 0, 0), True, "rerun"),
    ((1, 0, 0), False, "fail"),
    ((0, 1, 0), False, "fail"),
    ((0, 0, 1), True, "fail"),   # the publish check doesn't depend on the warehouse
])
def test_verdict(rcs, overlap, expected):
    assert ch.verdict(*rcs, overlapped=overlap).split(":")[0] == expected


GRAPHQL = {"data": {"runsOrError": {"results": [
    {"runId": "r1", "jobName": "refresh", "status": "STARTED"},
    {"runId": "r2", "jobName": "refresh", "status": "QUEUED"}]}}}


def test_active_runs_parses_graphql():
    assert dr.run_ids(GRAPHQL) == ["r1", "r2"]


def test_active_runs_refuses_an_error_answer():
    with pytest.raises(dr.DagsterQueryError):
        dr.run_ids({"data": {"runsOrError": {"__typename": "PythonError", "message": "x"}}})


def test_queries_ask_for_active_statuses_and_a_start_time():
    assert all(s in dr.ACTIVE_QUERY for s in ("QUEUED", "NOT_STARTED", "STARTING", "STARTED",
                                              "CANCELING"))
    q = dr.since_query(1765713600.0)
    assert "createdAfter: 1765713600.0" in q


# --- the instance's own tests (template P4a, Task 4a.3) ---

def _instance(tmp_path):
    base = tmp_path / "instance"
    for folder in ("sources/alpha/tests", "packs/main/tests", "sources/beta"):
        (base / folder).mkdir(parents=True)
    return base


def test_instance_changes_select_instance_tests(tmp_path):
    base = _instance(tmp_path)
    pick = ch.select_instance_tests
    assert pick(["instance:sources/alpha/assets.py"], base) == ["sources/alpha/tests"]
    assert pick(["instance:packs/main/dbt/models/x.sql",
                 "instance:sources/alpha/tests/test_a.py"], base) == ["packs/main/tests",
                                                                     "sources/alpha/tests"]
    # A source without tests, the seeds, docs: nothing to run.
    assert pick(["instance:sources/beta/assets.py", "instance:seeds/a.csv",
                 "instance:docs/x.md"], base) == []
    # Platform code or the root dbt project: every instance test folder (they load it).
    for path in ("pipelines/data_dashboards/discovery.py", "pipelines/dbt/models/x.sql"):
        assert pick([path], base) == ["packs/main/tests", "sources/alpha/tests"], path
    # Platform devtools, docs and tests alone don't need them.
    assert pick(["pipelines/data_dashboards/devtools/changed.py", "README.md",
                 "pipelines/tests/test_x.py"], base) == []
    # Instance paths never reach the platform's own selection.
    assert ch.main(["tests", "instance:sources/alpha/assets.py"]) == 0


def test_no_instance_dir_is_fine(tmp_path, capsys):
    assert ch.select_instance_tests(["instance:sources/alpha/a.py"], tmp_path / "missing") == []
    assert ch.main(["instance-tests", str(tmp_path / "missing"), "pipelines/dbt/x.sql"]) == 0
    assert capsys.readouterr().out.strip() == ""
    assert ch.main(["needs-image", "instance:packs/main/dbt/models/x.sql"]) == 1


@pytest.mark.skipif(__import__("shutil").which("git") is None, reason="no git in this image")
def test_changed_files_include_the_instance_repo(tmp_path):
    import subprocess

    def git(repo, *args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                       env={"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
                            "PATH": "/usr/bin:/bin"})

    platform, private = tmp_path / "platform", tmp_path / "private"
    for repo in (platform, private):
        repo.mkdir()
        git(repo, "init", "-q")
    (platform / "README.md").write_text("x\n")
    base = private / "instance"
    (base / "sources" / "alpha").mkdir(parents=True)
    (base / "sources" / "alpha" / "assets.py").write_text("")
    (private / "notes.md").write_text("outside the instance folder\n")
    assert ch.changed_files(platform, base) == ["README.md",
                                                "instance:sources/alpha/assets.py"]
    # The default instance-example sits in the platform repo: listed once, as a platform path.
    example = platform / "instance-example" / "seeds"
    example.mkdir(parents=True)
    (example / "a.csv").write_text("a\n")
    assert ch.changed_files(platform, platform / "instance-example") == [
        "README.md", "instance-example/seeds/a.csv"]
    assert ch.changed_files(platform, tmp_path / "missing") == [
        "README.md", "instance-example/seeds/a.csv"]
