from datetime import UTC, datetime, timedelta

import dagster as dg
import pytest

from data_dashboards import startup

S = dg.DagsterRunStatus
LOST = [S.STARTING, S.STARTED, S.CANCELING]
KEPT = [S.SUCCESS, S.FAILURE]


def test_queued_runs_are_not_selected():
    # A QUEUED test run can't be stored without a job origin, so this checks the filter.
    assert S.QUEUED not in startup.LOST_STATUSES


def _add(instance, run_id, status):
    instance.add_run(dg.DagsterRun(job_name="refresh", run_id=run_id, status=status))
    assert instance.get_run_by_id(run_id).status == status


def _status(instance, run_id):
    return instance.get_run_by_id(run_id).status


@pytest.mark.parametrize("status", LOST)
def test_runs_left_in_flight_by_a_restart_are_failed(status):
    with dg.instance_for_test() as instance:
        _add(instance, "lost", status)
        assert startup.fail_lost_runs(instance) == ["lost"]
        assert _status(instance, "lost") == S.FAILURE
        messages = [e.message for e in instance.all_logs("lost")]
        assert startup.LOST_MESSAGE in messages


@pytest.mark.parametrize("status", KEPT)
def test_finished_and_queued_runs_are_untouched(status):
    with dg.instance_for_test() as instance:
        _add(instance, "kept", status)
        assert startup.fail_lost_runs(instance) == []
        assert _status(instance, "kept") == status


def test_another_run_launcher_changes_nothing():
    # A launcher whose run workers outlive the code server (a container per run, say) would
    # still be running them; only the default launcher's subprocess workers die with it.
    overrides = {"run_launcher": {"module": "dagster._core.test_utils",
                                  "class": "MockedRunLauncher"}}
    with dg.instance_for_test(overrides=overrides) as instance:
        for status in LOST:
            _add(instance, status.value, status)
        assert startup.fail_lost_runs(instance) == []
        for status in LOST:
            assert _status(instance, status.value) == status


BOOT = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)


class FakeWarehouse:
    """ops.collection_runs rows as (id, run_id, started_at, status); records what's updated."""

    def __init__(self, rows):
        self.rows = rows
        self.updated = []
        self.commits = 0

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.sql = " ".join(sql.split())
        if self.sql.startswith("UPDATE"):
            assert "SET status = 'failure'" in self.sql and "error_class = %s" in self.sql
            assert "AND status = 'running'" in self.sql
            assert params[0] == startup.ABANDONED
            self.updated += list(params[1])

    def fetchall(self):
        assert "WHERE status = 'running'" in self.sql
        return [(i, run, at) for i, run, at, status in self.rows if status == "running"]

    def commit(self):
        self.commits += 1


def _row(id_, run_id, started_at, status="running"):
    return (id_, run_id, started_at, status)


@pytest.mark.parametrize("status", [S.FAILURE, S.SUCCESS, S.CANCELED])
def test_rows_left_running_by_a_finished_run_before_the_restart_are_closed(status):
    with dg.instance_for_test() as instance:
        _add(instance, "dead", status)
        conn = FakeWarehouse([_row(1, "dead", BOOT - timedelta(hours=3)),
                              _row(2, "dead", BOOT - timedelta(microseconds=1))])
        closed = startup.close_abandoned_collection_runs(instance, conn, BOOT)
        assert closed == [1, 2]
        assert conn.updated == [1, 2] and conn.commits == 1


def test_a_row_started_at_or_after_the_restart_is_untouched():
    # The boundary: only rows started strictly before this process can't be ours.
    with dg.instance_for_test() as instance:
        _add(instance, "dead", S.FAILURE)
        conn = FakeWarehouse([_row(1, "dead", BOOT), _row(2, "dead", BOOT + timedelta(seconds=1)),
                              _row(3, "dead", BOOT - timedelta(seconds=1))])
        assert startup.close_abandoned_collection_runs(instance, conn, BOOT) == [3]
        assert conn.updated == [3]


@pytest.mark.parametrize("status", LOST)
def test_a_row_whose_run_dagster_still_calls_in_flight_is_untouched(status):
    with dg.instance_for_test() as instance:
        _add(instance, "live", status)
        conn = FakeWarehouse([_row(1, "live", BOOT - timedelta(hours=1))])
        assert startup.close_abandoned_collection_runs(instance, conn, BOOT) == []
        assert conn.updated == []


def test_a_row_whose_run_dagster_does_not_know_is_untouched():
    # A deleted run, or a phase written outside Dagster: nothing says it's over.
    with dg.instance_for_test() as instance:
        conn = FakeWarehouse([_row(1, "unknown", BOOT - timedelta(days=2))])
        assert startup.close_abandoned_collection_runs(instance, conn, BOOT) == []
        assert conn.updated == []


def test_finished_rows_are_never_selected():
    with dg.instance_for_test() as instance:
        _add(instance, "dead", S.FAILURE)
        conn = FakeWarehouse([_row(1, "dead", BOOT - timedelta(hours=1), "success"),
                              _row(2, "dead", BOOT - timedelta(hours=1), "failure")])
        assert startup.close_abandoned_collection_runs(instance, conn, BOOT) == []


def test_another_run_launcher_leaves_collection_runs_alone():
    overrides = {"run_launcher": {"module": "dagster._core.test_utils",
                                  "class": "MockedRunLauncher"}}
    with dg.instance_for_test(overrides=overrides) as instance:
        _add(instance, "dead", S.FAILURE)
        conn = FakeWarehouse([_row(1, "dead", BOOT - timedelta(hours=1))])
        assert startup.close_abandoned_collection_runs(instance, conn, BOOT) == []
        assert conn.updated == []


def test_rows_of_runs_this_startup_failed_wait_for_the_next_start():
    # fail_lost_runs can't tell a run started with the dagster CLI in another container, which
    # may still be going (README); its rows are left until the next start, when a live run
    # has written its own status and a dead one is closed.
    with dg.instance_for_test() as instance:
        _add(instance, "lost", S.STARTED)
        _add(instance, "older", S.FAILURE)
        lost = startup.fail_lost_runs(instance)
        rows = [_row(7, "lost", BOOT - timedelta(minutes=5)),
                _row(8, "older", BOOT - timedelta(days=1))]
        conn = FakeWarehouse(rows)
        assert startup.close_abandoned_collection_runs(instance, conn, BOOT, lost) == [8]
        conn = FakeWarehouse(rows)
        assert startup.close_abandoned_collection_runs(instance, conn, BOOT) == [7, 8]


class _Warehouse:
    def __init__(self, calls):
        self.calls = calls

    def __call__(self):
        from contextlib import contextmanager

        @contextmanager
        def cm():
            self.calls.append(("connect",))
            yield "conn"
        return cm()


def test_main_fails_lost_runs_then_closes_rows_then_execs_the_command(monkeypatch):
    calls = []
    monkeypatch.setattr(startup, "_instance", lambda: "instance")
    monkeypatch.setattr(startup, "_warehouse", _Warehouse(calls))
    def fail(inst):
        calls.append(("fail", inst))
        return ["lost-run"]

    monkeypatch.setattr(startup, "fail_lost_runs", fail)
    monkeypatch.setattr(startup, "close_abandoned_collection_runs",
                        lambda inst, conn, before, keep: calls.append(
                            ("close", inst, conn, before.tzinfo is not None, keep)))
    monkeypatch.setattr(startup.os, "execvp",
                        lambda file, args: calls.append(("exec", file, args)))
    startup.main(["dagster", "code-server", "start"])
    assert calls == [("fail", "instance"), ("connect",),
                     ("close", "instance", "conn", True, ["lost-run"]),
                     ("exec", "dagster", ["dagster", "code-server", "start"])]


def test_main_still_starts_the_code_server_when_the_cleanup_errors(monkeypatch, capsys):
    calls = []

    def broken():
        raise RuntimeError("database unreachable")

    monkeypatch.setattr(startup, "_instance", broken)
    monkeypatch.setattr(startup.os, "execvp", lambda file, args: calls.append(file))
    startup.main(["dagster", "code-server", "start"])
    assert calls == ["dagster"]
    assert "database unreachable" in capsys.readouterr().err


def test_main_still_starts_when_only_the_warehouse_is_unreachable(monkeypatch, capsys):
    calls = []

    def broken():
        raise RuntimeError("warehouse unreachable")

    monkeypatch.setattr(startup, "_instance", lambda: "instance")
    monkeypatch.setattr(startup, "fail_lost_runs", lambda inst: calls.append("fail"))
    monkeypatch.setattr(startup, "_warehouse", broken)
    monkeypatch.setattr(startup.os, "execvp", lambda file, args: calls.append(file))
    startup.main(["dagster", "code-server", "start"])
    assert calls == ["fail", "dagster"]
    assert "warehouse unreachable" in capsys.readouterr().err


def test_docstring_names_the_command_compose_runs():
    assert "dagster api grpc" in startup.__doc__
    assert "code-server start ..." not in startup.__doc__


def test_main_needs_a_command():
    with pytest.raises(SystemExit):
        startup.main([])


# --- runtime dbt parse (template plan, Task 4a.2) ---

def _manifest(name, root, dbt=True):
    from pathlib import Path
    from types import SimpleNamespace

    return SimpleNamespace(name=name, root=root,
                           dbt_package=Path(f"/opt/{root}/{name}/dbt") if dbt else None)


def test_startup_parses_when_instance_packages(monkeypatch, tmp_path):
    # Instance dbt packages aren't in the image: packages.yml is rewritten for the enabled ones,
    # then dbt deps and dbt parse rebuild the manifest the code location loads.
    calls = []
    monkeypatch.setattr(startup, "_enabled", lambda: ([_manifest("github", "platform"),
                                                       _manifest("scanner", "instance")],
                                                      [_manifest("legacy", "instance")]))
    monkeypatch.setattr(startup, "DBT_DIR", tmp_path)
    monkeypatch.setattr(startup.subprocess, "run",
                        lambda args, **kw: calls.append(args[:2]) or
                        type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    assert startup.prepare_dbt() == "parsed"
    text = (tmp_path / "packages.yml").read_text()
    locals_ = [line.split("local: ", 1)[1] for line in text.splitlines() if "local: " in line]
    import os

    assert locals_[0].endswith("github/dbt")
    assert os.path.normpath(tmp_path / locals_[1]) == "/opt/instance/scanner/dbt"
    assert os.path.normpath(tmp_path / locals_[2]) == "/opt/instance/legacy/dbt"
    assert calls == [["dbt", "deps"], ["dbt", "parse"]]


def test_startup_skips_parse_when_the_image_lists_exactly_the_enabled(monkeypatch, tmp_path):
    from data_dashboards.devtools.sync import render_packages_yml

    enabled = ([_manifest("github", "platform")], [_manifest("health", "platform", False)])
    monkeypatch.setattr(startup, "_enabled", lambda: enabled)
    monkeypatch.setattr(startup, "DBT_DIR", tmp_path)
    (tmp_path / "packages.yml").write_text(render_packages_yml(*enabled, tmp_path))
    before = (tmp_path / "packages.yml").read_text()
    monkeypatch.setattr(startup.subprocess, "run", lambda *a, **k: pytest.fail("ran dbt"))
    assert startup.prepare_dbt() == "skipped"
    assert (tmp_path / "packages.yml").read_text() == before


def test_startup_parses_when_the_image_lists_more_than_is_enabled(monkeypatch, tmp_path):
    # template P7.3: the image lists every platform package; a demo install enables only the
    # demo's, and a model of a source it never migrated would fail its refresh.
    from data_dashboards.devtools.sync import render_packages_yml

    shipped = ([_manifest("demo", "platform"), _manifest("github", "platform")],
               [_manifest("demo", "platform")])
    enabled = ([_manifest("demo", "platform")], [_manifest("demo", "platform")])
    monkeypatch.setattr(startup, "_enabled", lambda: enabled)
    monkeypatch.setattr(startup, "DBT_DIR", tmp_path)
    (tmp_path / "packages.yml").write_text(render_packages_yml(*shipped, tmp_path))
    calls = []
    monkeypatch.setattr(startup.subprocess, "run",
                        lambda args, **kw: calls.append(args[:2]) or
                        type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    assert startup.prepare_dbt() == "parsed"
    assert (tmp_path / "packages.yml").read_text() == render_packages_yml(*enabled, tmp_path)
    assert "github" not in (tmp_path / "packages.yml").read_text()
    assert calls == [["dbt", "deps"], ["dbt", "parse"]]


def test_a_failed_parse_is_served_as_a_definitions_error(monkeypatch, tmp_path):
    # No restart loop: the code server starts, and definitions.py raises the kept message.
    monkeypatch.setattr(startup, "_enabled", lambda: ([_manifest("scanner", "instance")], []))
    monkeypatch.setattr(startup, "DBT_DIR", tmp_path)
    monkeypatch.setattr(startup.subprocess, "run",
                        lambda args, **kw: type("R", (), {"returncode": 1,
                                                          "stdout": "Parsing Error x",
                                                          "stderr": ""})())
    monkeypatch.setenv(startup.DBT_PARSE_ERROR_ENV, "")  # restored afterwards
    assert startup.prepare_dbt() == "failed"
    message = startup.os.environ[startup.DBT_PARSE_ERROR_ENV]
    assert "dbt deps failed" in message and "Parsing Error x" in message
    definitions = (startup.Path(startup.__file__).parent / "definitions.py").read_text()
    assert definitions.index('os.environ.get("DD_DBT_PARSE_ERROR")') < definitions.index(
        "DbtProject(")
    assert startup.DBT_PARSE_ERROR_ENV == "DD_DBT_PARSE_ERROR"


def test_a_parse_that_times_out_fails_the_same_way(monkeypatch, tmp_path):
    monkeypatch.setattr(startup, "_enabled", lambda: ([_manifest("scanner", "instance")], []))
    monkeypatch.setattr(startup, "DBT_DIR", tmp_path)

    def slow(args, **kw):
        raise startup.subprocess.TimeoutExpired(args, 600)

    monkeypatch.setattr(startup.subprocess, "run", slow)
    monkeypatch.setenv(startup.DBT_PARSE_ERROR_ENV, "")  # restored afterwards
    assert startup.prepare_dbt() == "failed"
    assert "timed out" in startup.os.environ[startup.DBT_PARSE_ERROR_ENV]


def test_main_prepares_dbt_before_the_code_server(monkeypatch):
    order = []
    monkeypatch.setattr(startup, "prepare_dbt", lambda: order.append("dbt") or "skipped")
    monkeypatch.setattr(startup, "_instance", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(startup.os, "execvp", lambda *a: order.append("exec"))
    startup.main(["dagster", "api", "grpc"])
    assert order == ["dbt", "exec"]
