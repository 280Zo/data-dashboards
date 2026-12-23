"""Behavior of scripts/watchdog.sh, the supervisor between tini and each long-running service.
Runs the real script; needs the repo mounted (REPO_ROOT), like test_repo_files.py."""

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

ROOT = os.environ.get("REPO_ROOT")
pytestmark = pytest.mark.skipif(not ROOT, reason="REPO_ROOT not set (repo not mounted)")

FAST = {"WATCHDOG_INTERVAL": "1", "WATCHDOG_START_SECONDS": "0", "WATCHDOG_KILL_AFTER": "2"}


def _script():
    return str(Path(ROOT) / "scripts" / "watchdog.sh")


def _env(tmp_path, **settings):
    env = {"PATH": os.environ["PATH"], "WATCHDOG_STATE_DIR": str(tmp_path / "state"), **FAST}
    env.update(settings)
    return env


def _argv(probe, cmd):
    return ["bash", _script(), *probe, "--", *cmd]


def _run(tmp_path, probe, cmd, timeout=20, **settings):
    start = time.monotonic()
    done = subprocess.run(_argv(probe, cmd), env=_env(tmp_path, **settings), cwd=tmp_path,
                          capture_output=True, text=True, timeout=timeout)
    return done, time.monotonic() - start


def _start(tmp_path, probe, cmd, **settings):
    return subprocess.Popen(_argv(probe, cmd), env=_env(tmp_path, **settings), cwd=tmp_path,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _child_pid(tmp_path, seconds=10):
    path = tmp_path / "state" / "child.pid"
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.is_file() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(0.05)
    pytest.fail("watchdog wrote no child.pid")


def _gone(pid):
    # A zombie counts as gone: pytest may be PID 1 in the test container and never reap.
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return True
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


def test_disabled_runs_command_directly(tmp_path):
    done, _ = _run(tmp_path, ["true"], ["sh", "-c", "exit 3"], WATCHDOG_ENABLED="false")
    assert done.returncode == 3
    assert "watchdog:" not in done.stderr
    assert not (tmp_path / "state").exists()


def test_child_exit_code_passes_through(tmp_path):
    # A long interval: the child's exit is seen at once, not at the next probe.
    done, elapsed = _run(tmp_path, ["true"], ["sh", "-c", "sleep 1; exit 4"],
                         WATCHDOG_INTERVAL="30")
    assert done.returncode == 4
    assert elapsed < 5


def test_failed_probes_stop_the_child(tmp_path):
    proc = _start(tmp_path, ["false"], ["sleep", "100"], WATCHDOG_FAILURES="2")
    child = _child_pid(tmp_path)
    _, err = proc.communicate(timeout=10)
    assert proc.returncode == 70
    assert "2 probes failed in a row" in err
    assert _gone(child)


def test_ok_codes_are_not_failures(tmp_path):
    done, _ = _run(tmp_path, ["sh", "-c", "exit 1"], ["sleep", "5"],
                   WATCHDOG_OK_CODES="0 1", WATCHDOG_FAILURES="2")
    assert done.returncode == 0, done.stderr


def test_start_grace_ignores_failures(tmp_path):
    done, _ = _run(tmp_path, ["false"], ["sleep", "3"],
                   WATCHDOG_START_SECONDS="4", WATCHDOG_FAILURES="2")
    assert done.returncode == 0, done.stderr


def test_success_resets_the_count(tmp_path):
    (tmp_path / "codes").write_text("1\n0\n1\n0\n1\n0\n")
    probe = ["sh", "-c", 'n=$(cat i 2>/dev/null || echo 0); echo $((n + 1)) > i; '
                         'c=$(sed -n "$((n + 1))p" codes); exit "${c:-0}"']
    done, _ = _run(tmp_path, probe, ["sleep", "6"], WATCHDOG_FAILURES="2")
    assert done.returncode == 0, done.stderr
    assert int((tmp_path / "i").read_text()) >= 4


def test_hung_probe_counts_as_failure(tmp_path):
    done, elapsed = _run(tmp_path, ["sleep", "30"], ["sleep", "100"],
                         WATCHDOG_PROBE_TIMEOUT="1", WATCHDOG_FAILURES="2")
    assert done.returncode == 70
    assert elapsed < 10


def test_stopped_child_is_killed(tmp_path):
    cmd = ["bash", "-c", "while :; do touch hb; sleep 0.2; done"]
    probe = ["bash", "-c", 'test $(( $(date +%s) - $(stat -c %Y hb) )) -lt 2']
    proc = _start(tmp_path, probe, cmd, WATCHDOG_FAILURES="2")
    child = _child_pid(tmp_path)
    time.sleep(2)
    assert proc.poll() is None
    start = time.monotonic()
    os.kill(child, signal.SIGSTOP)
    _, err = proc.communicate(timeout=15)
    assert proc.returncode == 70, err
    assert "killing" in err
    assert time.monotonic() - start < 15
    assert _gone(child)


def test_ignored_stop_signal_gets_kill(tmp_path):
    done, elapsed = _run(tmp_path, ["false"],
                         ["bash", "-c", "trap '' TERM; exec sleep 100"], WATCHDOG_FAILURES="1")
    assert done.returncode == 70
    assert "killing" in done.stderr
    assert elapsed < 2 + 5


def test_stop_signal_int_reaches_the_child(tmp_path):
    # Bash starts background jobs with SIGINT ignored; postgres is stopped with INT.
    done, _ = _run(tmp_path, ["false"], ["sleep", "100"],
                   WATCHDOG_FAILURES="1", WATCHDOG_STOP_SIGNAL="INT")
    assert done.returncode == 70
    assert "SIGINT" in done.stderr
    assert "killing" not in done.stderr


def test_sigterm_is_forwarded(tmp_path):
    proc = _start(tmp_path, ["true"], ["sleep", "100"])
    child = _child_pid(tmp_path)
    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=10)
    assert proc.returncode == 143
    assert _gone(child)


def test_bad_setting_refuses_to_start(tmp_path):
    done, _ = _run(tmp_path, ["true"], ["true"], WATCHDOG_FAILURES="abc")
    assert done.returncode == 64
    assert "WATCHDOG_FAILURES" in done.stderr


@pytest.mark.parametrize("name, value", [
    ("WATCHDOG_ENABLED", "yes"), ("WATCHDOG_INTERVAL", "0"), ("WATCHDOG_FAILURES", "101"),
    ("WATCHDOG_START_SECONDS", "-1"), ("WATCHDOG_PROBE_TIMEOUT", "601"),
    ("WATCHDOG_KILL_AFTER", "1.5"), ("WATCHDOG_STOP_SIGNAL", "KILL"),
    ("WATCHDOG_OK_CODES", "0 x"), ("WATCHDOG_OK_CODES", ""),
])
def test_each_bad_setting_is_named(tmp_path, name, value):
    done, _ = _run(tmp_path, ["true"], ["true"], **{name: value})
    assert done.returncode == 64
    assert name in done.stderr


@pytest.mark.parametrize("argv", [["true"], ["--", "true"], ["true", "--"]])
def test_needs_a_probe_and_a_command(tmp_path, argv):
    done = subprocess.run(["bash", _script(), *argv], env=_env(tmp_path), cwd=tmp_path,
                          capture_output=True, text=True, timeout=10)
    assert done.returncode == 64


def test_log_holds_no_env_values(tmp_path):
    done, _ = _run(tmp_path, ["false"], ["sleep", "100"], WATCHDOG_FAILURES="1",
                   SECRET_X="s3cr3t")
    assert done.returncode == 70
    assert "watchdog:" in done.stderr
    assert "s3cr3t" not in done.stderr


def test_script_is_executable():
    # compose runs it directly as the command, mounted read-only.
    assert os.access(_script(), os.X_OK)
