"""Superset's first start (template P7.3, superset/first_start.py): a new install builds its
enabled packs' pages after the first refresh; an install with its own pages is left alone."""

import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])


def _module():
    spec = importlib.util.spec_from_file_location("first_start", ROOT / "superset" / "first_start.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _steps(log, **over):
    def step(name, value):
        def run(*args):
            log.append((name, *args))
            return value
        return run

    steps = {"has_bundle": step("bundle", False), "superset_ready": step("ready", True),
             "has_dashboards": step("dashboards", False), "data_ready": step("data", True),
             "page_specs": step("specs", ["demo/overview", "demo/backlog"]),
             "build": step("build", 0), "sync_roles": step("sync", None),
             "wait_for": lambda check, what: log.append(("wait", what)) or check()}
    steps.update(over)
    return steps


def test_a_new_install_builds_its_pages_after_the_first_refresh():
    log = []
    assert _module().main(_steps(log)) == 0
    names = [e[0] for e in log]
    assert names.index("data") < names.index("build")  # only once the data is there
    assert [e for e in log if e[0] == "build"] == [("build", "demo/overview"),
                                                   ("build", "demo/backlog")]
    assert names[-1] == "sync"  # the roles are listed on the new pages


def test_an_install_with_a_bundle_is_left_alone_before_any_request():
    log = []
    m = _module()
    steps = _steps(log, has_bundle=lambda: log.append(("bundle",)) or True)
    assert m.main(steps) == 0
    assert log == [("bundle",)]


def test_an_install_with_dashboards_is_left_alone():
    log = []
    m = _module()
    assert m.main(_steps(log, has_dashboards=lambda: log.append(("dashboards",)) or True)) == 0
    assert not [e for e in log if e[0] in ("data", "build", "sync")]


def test_a_failed_page_is_named_and_the_rest_still_build(capsys):
    log = []
    m = _module()
    builds = []
    steps = _steps(log, build=lambda spec: builds.append(spec) or (1 if "overview" in spec else 0))
    assert m.main(steps) == 1
    assert builds == ["demo/overview", "demo/backlog"]
    assert "demo/overview" in capsys.readouterr().err
    assert ("sync",) in log


def test_waiting_gives_up_after_the_limit(capsys):
    m = _module()
    t = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        t[0] += seconds

    assert m.wait_for(lambda: False, "the first refresh", sleep=sleep, clock=lambda: t[0],
                      limit=100) is False
    assert sleeps and all(s == m.POLL_SECONDS for s in sleeps)
    assert "the first refresh" in capsys.readouterr().err
    assert m.wait_for(lambda: True, "x", sleep=pytest.fail, clock=lambda: 0) is True


def test_bundles_and_page_specs(tmp_path, monkeypatch):
    m = _module()
    assert m.has_bundle(tmp_path) is False
    (tmp_path / "dashboards.zip").write_bytes(b"")
    assert m.has_bundle(tmp_path) is True
    import sys

    monkeypatch.syspath_prepend(str(ROOT / "superset"))
    from toolkit import packs

    monkeypatch.setitem(packs.ROOTS, "platform", ROOT / "pipelines" / "data_dashboards" / "packs")
    specs = m.page_specs([{"name": "demo", "root": "platform", "title": "Demo",
                           "dashboards": True},
                          {"name": "pipeline_health", "root": "platform", "title": "Health",
                           "dashboards": True}])
    assert specs == ["demo/overview", "demo/backlog", "demo/forecast",
                     "pipeline_health/data_health"]
    for name in [n for n in sys.modules if n == "dd_pages" or n.startswith("dd_pages.")]:
        del sys.modules[name]


def test_bootstrap_starts_it_in_the_background_before_the_server():
    text = (ROOT / "superset" / "bootstrap.sh").read_text()
    assert "python /app/platform/first_start.py &\n" in text
    assert text.index("first_start.py &") < text.index("exec /usr/bin/run-server.sh")
    assert text.index("viewer_access.py sync") < text.index("first_start.py &")
    dockerfile = (ROOT / "superset" / "Dockerfile").read_text()
    assert "COPY first_start.py /app/platform/first_start.py" in dockerfile
    assert "COPY --from=packs demo/dashboards/ /app/packs/demo/dashboards/" in dockerfile
