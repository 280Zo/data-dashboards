from contextlib import contextmanager

import dagster as dg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from data_dashboards.framework.runs import CollectionRun
from data_dashboards.sources.github import assets as mod
from data_dashboards.sources.github.collect import TABLES


@pytest.fixture(scope="module")
def pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


def _credentials(tmp_path, pem):
    (tmp_path / "github_app_id").write_text("123\n")
    (tmp_path / "github_installation_id").write_text("42\n")
    (tmp_path / "github_app_private_key").write_text(pem)


def _record(monkeypatch):
    recorded: list[CollectionRun] = []

    @contextmanager
    def fake_warehouse():
        yield object()

    @contextmanager
    def fake_run(conn, run_id, source, dataset):
        run = CollectionRun(run_id, source, dataset)
        yield run
        recorded.append(run)

    monkeypatch.setattr(mod, "warehouse", fake_warehouse)
    monkeypatch.setattr(mod, "collection_run", fake_run)
    return recorded


def _never(*a, **k):
    raise AssertionError("collect called")


@pytest.mark.parametrize("org, files", [("", True), ("acme", False), ("", False)])
def test_not_configured_records_skipped(monkeypatch, tmp_path, pem, org, files):
    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_ORG", org)
    if files:
        _credentials(tmp_path, pem)
    recorded = _record(monkeypatch)
    monkeypatch.setattr(mod, "collect", _never)
    assert not mod.is_configured()
    result = dg.materialize([mod.github_collect], raise_on_error=True)
    assert [(r.dataset, r.status_override, r.error_class) for r in recorded] == [
        ("all", "skipped", "not_configured")]
    mats = result.asset_materializations_for_node("github_collect")
    assert sorted(m.asset_key.path[-1] for m in mats) == sorted(TABLES)
    assert all(m.metadata["configured"].value is False for m in mats)


@pytest.mark.parametrize("name, value", [("GITHUB_ORG", "bad org"),
                                         ("GITHUB_BACKFILL_MONTHS", "0"),
                                         ("GITHUB_COLLECT_MINUTES_PER_RUN", "abc")])
def test_invalid_settings_are_invalid_configuration(monkeypatch, tmp_path, pem, name, value):
    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_ORG", "acme")
    monkeypatch.setenv(name, value)
    _credentials(tmp_path, pem)
    recorded = _record(monkeypatch)
    monkeypatch.setattr(mod, "collect", _never)
    result = dg.materialize([mod.github_collect], raise_on_error=False)
    assert result.success
    assert [(r.dataset, r.status_override, r.error_class) for r in recorded] == [
        ("all", "failure", "invalid_configuration")]
    mats = result.asset_materializations_for_node("github_collect")
    assert all(m.metadata["error_class"].value == "invalid_configuration" for m in mats)


def test_settings_reach_collect(monkeypatch, tmp_path, pem):
    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_ORG", "acme")
    monkeypatch.setenv("GITHUB_BACKFILL_MONTHS", "6")
    monkeypatch.setenv("GITHUB_COLLECT_MINUTES_PER_RUN", "45")
    _credentials(tmp_path, pem)
    _record(monkeypatch)
    seen = {}

    def fake_collect(conn, client, run_id, now, org, months, budget_seconds):
        seen.update(org=org, months=months, seconds=budget_seconds,
                    cap=client.max_requests)
        return {t: {"status": "success", "seen": 1, "new": 1, "error_class": None}
                for t in TABLES}

    monkeypatch.setattr(mod, "collect", fake_collect)
    result = dg.materialize([mod.github_collect], raise_on_error=True)
    assert seen == {"org": "acme", "months": 6, "seconds": 45 * 60,
                    "cap": mod.MAX_REQUESTS_PER_RUN}
    mats = {m.asset_key.path[-1]: m for m in result.asset_materializations_for_node(
        "github_collect")}
    assert mats["commits"].metadata["status"].value == "success"


def test_failed_phases_yield_failure_metadata_instead_of_raising(monkeypatch, tmp_path, pem):
    from data_dashboards.sources.github.collect import CollectionFailed

    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_ORG", "acme")
    _credentials(tmp_path, pem)
    _record(monkeypatch)

    def fake_collect(*a, **k):
        raise CollectionFailed(["commits"], {"commits": {"status": "failure", "seen": 0,
                                                         "new": 0, "error_class": "ApiError"}})

    monkeypatch.setattr(mod, "collect", fake_collect)
    result = dg.materialize([mod.github_collect], raise_on_error=False)
    assert result.success
    mats = {m.asset_key.path[-1]: m for m in result.asset_materializations_for_node(
        "github_collect")}
    assert mats["commits"].metadata["status"].value == "failure"
    assert mats["repositories"].metadata["status"].value == "not_run"
