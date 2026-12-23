import subprocess
import sys
import time

import pytest
from dagster._grpc.client import DagsterGrpcClient
from dagster._grpc.types import ListRepositoriesResponse
from dagster._serdes import serialize_value
from dagster._utils.error import SerializableErrorInfo

from data_dashboards import healthcheck


class Client:
    def __init__(self, reply=None, error=None):
        self.reply, self.error = reply, error

    def list_repositories(self):
        if self.error:
            raise self.error
        return self.reply


def _listing(symbols):
    return serialize_value(ListRepositoriesResponse(repository_symbols=symbols,
                                                    executable_path=sys.executable,
                                                    repository_code_pointer_dict={}))


def test_a_code_location_with_definitions_is_healthy():
    from dagster._grpc.types import LoadableRepositorySymbol

    reply = _listing([LoadableRepositorySymbol(repository_name="__repository__",
                                               attribute="defs")])
    assert healthcheck.problem(Client(reply=reply)) is None


def test_an_unreachable_worker_is_unhealthy():
    # What the code-server proxy answers once its worker is gone (the 2026-12 outages).
    err = Exception("failed to connect to all addresses; last error: UNKNOWN: "
                    "unix:/tmp/tmpabc: No such file or directory")
    assert "unreachable" in healthcheck.problem(Client(error=err))


def test_a_load_error_is_unhealthy():
    error = SerializableErrorInfo(message="ImportError: no module x", stack=[], cls_name="E")
    assert "failed to load" in healthcheck.problem(Client(reply=serialize_value(error)))


def test_no_repositories_is_unhealthy():
    assert "no definitions" in healthcheck.problem(Client(reply=_listing([])))


def test_dagster_internals_it_uses_still_exist():
    # healthcheck.py uses Dagster internals (no public API lists a code server's definitions).
    # A Dagster upgrade that moves them must fail here, not in a container that never turns
    # healthy.
    import inspect

    from dagster._grpc import client, types
    from dagster._serdes import deserialize_value
    from dagster._utils import error

    assert healthcheck.DagsterGrpcClient is client.DagsterGrpcClient
    assert healthcheck.deserialize_value is deserialize_value
    assert healthcheck.SerializableErrorInfo is error.SerializableErrorInfo
    assert list(inspect.signature(client.DagsterGrpcClient.list_repositories).parameters) == [
        "self"]
    assert "repository_symbols" in inspect.signature(
        types.ListRepositoriesResponse.__new__).parameters
    assert "message" in inspect.signature(error.SerializableErrorInfo.__new__).parameters


def test_main_exit_status(monkeypatch, capsys):
    monkeypatch.setattr(healthcheck, "problem", lambda client: None)
    assert healthcheck.main([]) == 0
    monkeypatch.setattr(healthcheck, "problem", lambda client: "worker unreachable")
    assert healthcheck.main([]) == 1
    assert "worker unreachable" in capsys.readouterr().err


def test_alive_passes_on_a_load_error():
    # The watchdog's probe: a definitions error is served and shown in Dagster; restarting
    # the code server wouldn't fix it.
    error = SerializableErrorInfo(message="ImportError: no module x", stack=[], cls_name="E")
    assert healthcheck.alive(Client(reply=serialize_value(error))) is None
    assert healthcheck.alive(Client(reply=_listing([]))) is None


def test_alive_fails_when_unreachable():
    err = Exception("failed to connect to all addresses")
    assert healthcheck.alive(Client(error=err)).startswith("code location unreachable")


def test_main_alive_flag_uses_alive(monkeypatch, capsys):
    monkeypatch.setattr(healthcheck, "problem", lambda client: "failed to load")
    monkeypatch.setattr(healthcheck, "alive", lambda client: None)
    assert healthcheck.main(["--alive"]) == 0
    monkeypatch.setattr(healthcheck, "alive", lambda client: "code location unreachable: x")
    assert healthcheck.main(["--alive"]) == 1
    assert "unreachable" in capsys.readouterr().err


def test_main_targets_port_4000_by_default(monkeypatch):
    seen = []
    monkeypatch.setattr(healthcheck, "problem", lambda client: seen.append(client))
    healthcheck.main([])
    assert (seen[0].host, seen[0].port) == ("localhost", 4000)


DEFS = "import dagster as dg\n\n@dg.asset\ndef a():\n    return 1\n\ndefs = dg.Definitions(assets=[a])\n"


def _wait_for(sock, proc, seconds=60):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"server exited: {proc.stderr.read()}")
        try:
            DagsterGrpcClient(socket=str(sock)).ping("x")
            return
        except Exception:
            time.sleep(0.5)
    pytest.fail("server didn't start")


def test_a_real_lazy_server_with_broken_definitions_stays_up_and_is_unhealthy(tmp_path):
    (tmp_path / "defs.py").write_text("raise ValueError('REFRESH_INTERVAL_MINUTES is bad')\n")
    sock = tmp_path / "s"
    proc = subprocess.Popen([sys.executable, "-m", "dagster", "api", "grpc", "-s", str(sock),
                             "--lazy-load-user-code", "-f", str(tmp_path / "defs.py")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        _wait_for(sock, proc)
        reason = healthcheck.problem(DagsterGrpcClient(socket=str(sock)))
        assert "failed to load" in reason and "REFRESH_INTERVAL_MINUTES" in reason
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()


def test_against_a_real_server_then_after_it_died(tmp_path):
    (tmp_path / "defs.py").write_text(DEFS)
    sock = tmp_path / "s"
    proc = subprocess.Popen([sys.executable, "-m", "dagster", "api", "grpc", "-s", str(sock),
                             "-f", str(tmp_path / "defs.py")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        _wait_for(sock, proc)
        assert healthcheck.problem(DagsterGrpcClient(socket=str(sock))) is None
    finally:
        proc.kill()
        proc.wait()
    assert "unreachable" in healthcheck.problem(DagsterGrpcClient(socket=str(sock)))
