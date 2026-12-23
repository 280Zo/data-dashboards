"""The production dbt manifest scripts/test-changed.sh and scripts/go-live.sh compare against: saved
after a successful dbt build, atomically, only when the running code is the deployed revision."""

import json
from pathlib import Path

import pytest

from data_dashboards import prod_state as ps

DEFINITIONS = Path(ps.__file__).resolve().parent / "definitions.py"


def _target(tmp_path: Path, nodes: int = 3) -> Path:
    target = tmp_path / "target"
    target.mkdir()
    (target / "manifest.json").write_text(json.dumps({"nodes": {str(i): {} for i in range(nodes)}}))
    return target


def _deployed(state: Path, revision: str) -> None:
    state.mkdir(exist_ok=True)
    (state / "deployed_revision").write_text(revision + "\n")


def test_saves_manifest_and_version_atomically(tmp_path):
    state = tmp_path / "state"
    _deployed(state, "abc1234")
    saved = ps.save_prod_state(_target(tmp_path), state, "abc1234")
    assert saved == state / "manifest.json"
    assert json.loads(saved.read_text())["nodes"]
    assert (state / "version").read_text().strip() == "abc1234"
    assert not [p for p in state.iterdir() if p.name.endswith(".tmp")]


def test_record_saves_when_the_run_is_the_deployed_revision(tmp_path):
    state = tmp_path / "state"
    _deployed(state, "abc1234")
    note = ps.record_prod_state(True, _target(tmp_path), state, "abc1234")
    assert "saved" in note and (state / "manifest.json").exists()


@pytest.mark.parametrize("successful,deployed,revision,why", [
    (False, "abc1234", "abc1234", "failed"),
    (True, "abc1234", "def5678", "not the deployed"),
    (True, None, "abc1234", "no deployed revision"),
    (True, "unknown", "unknown", "unknown"),
    (True, "abc1234", "", "unknown"),
])
def test_record_saves_nothing_otherwise(tmp_path, successful, deployed, revision, why):
    state = tmp_path / "state"
    state.mkdir()
    if deployed is not None:
        _deployed(state, deployed)
    note = ps.record_prod_state(successful, _target(tmp_path), state, revision)
    assert why in note
    assert not (state / "manifest.json").exists()


def test_a_later_save_replaces_the_earlier_one(tmp_path):
    state = tmp_path / "state"
    _deployed(state, "abc1234")
    ps.save_prod_state(_target(tmp_path, nodes=1), state, "abc1234")
    other = tmp_path / "other"
    other.mkdir()
    (other / "manifest.json").write_text(json.dumps({"nodes": {"a": {}, "b": {}}}))
    ps.save_prod_state(other, state, "abc1234")
    assert len(json.loads((state / "manifest.json").read_text())["nodes"]) == 2


def test_read_prod_state(tmp_path):
    state = tmp_path / "state"
    _deployed(state, "abc1234")
    ps.save_prod_state(_target(tmp_path), state, "abc1234")
    assert ps.read_prod_state(state) == (state / "manifest.json", "abc1234")


@pytest.mark.parametrize("setup,reason", [
    ("missing", "no production manifest"),
    ("bad_json", "unreadable"),
    ("no_version", "no version"),
])
def test_read_prod_state_reasons(tmp_path, setup, reason):
    state = tmp_path / "state"
    state.mkdir()
    if setup != "missing":
        (state / "manifest.json").write_text("{not json" if setup == "bad_json" else "{}")
    if setup == "bad_json":
        (state / "version").write_text("abc1234")
    with pytest.raises(ps.ProdStateError, match=reason):
        ps.read_prod_state(state)


def test_the_dbt_step_records_the_state_after_a_successful_build():
    source = DEFINITIONS.read_text()
    body = source[source.index("def dbt_models("):source.index("SOURCE_HEALTH_STEP =")]
    assert "record_prod_state(" in body
    assert "invocation.target_path" in body
    assert body.index("invocation.is_successful()") < body.index("record_prod_state(")
