from contextlib import contextmanager

import dagster as dg
import pytest

from data_dashboards.framework.runs import CollectionRun
from data_dashboards.sources.hackerone import assets as mod


def test_missing_credentials_records_skipped_and_succeeds(monkeypatch, tmp_path):
    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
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
    monkeypatch.setattr(mod, "collect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))

    result = dg.materialize([mod.hackerone_collect], raise_on_error=True)
    assert result.success
    assert [(r.dataset, r.status_override, r.error_class) for r in recorded] == [
        ("all", "skipped", "not_configured")]
    mats = result.asset_materializations_for_node("hackerone_collect")
    from data_dashboards.sources.hackerone.collect import TABLES

    assert sorted(m.asset_key.path[-1] for m in mats) == sorted(TABLES)
    assert all(m.metadata["configured"].value is False for m in mats)


def test_failed_phases_yield_failure_metadata_instead_of_raising(monkeypatch, tmp_path):
    from data_dashboards.sources.hackerone.collect import CollectionFailed

    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
    (tmp_path / "hackerone_api_username").write_text("user\n")
    (tmp_path / "hackerone_api_token").write_text("token-value\n")

    @contextmanager
    def fake_warehouse():
        yield object()

    def fake_collect(conn, client, run_id, now, disabled=frozenset()):
        # programs failed, so nothing else ran
        raise CollectionFailed(["programs"], {"programs": {"status": "failure", "seen": 0,
                                                           "new": 0, "error_class": "ApiError"}})

    monkeypatch.setattr(mod, "warehouse", fake_warehouse)
    monkeypatch.setattr(mod, "collect", fake_collect)
    # One source failing must not stop dbt from rebuilding the other source's models.
    result = dg.materialize([mod.hackerone_collect], raise_on_error=False)
    assert result.success
    mats = {m.asset_key.path[-1]: m for m in result.asset_materializations_for_node(
        "hackerone_collect")}
    assert mats["programs"].metadata["status"].value == "failure"
    assert mats["programs"].metadata["error_class"].value == "ApiError"
    assert mats["reports"].metadata["status"].value == "not_run"
    assert mats["bounty_suggestions"].metadata["error_class"].value == ""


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




@pytest.mark.parametrize("configured", [True, False])
def test_invalid_disabled_datasets_is_invalid_configuration(monkeypatch, tmp_path, configured):
    from data_dashboards.sources.hackerone.collect import TABLES

    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
    if configured:
        (tmp_path / "hackerone_api_username").write_text("user\n")
        (tmp_path / "hackerone_api_token").write_text("token-value\n")
    monkeypatch.setenv("HACKERONE_DISABLED_DATASETS", "nope")
    recorded = _record(monkeypatch)
    monkeypatch.setattr(mod, "collect", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    result = dg.materialize([mod.hackerone_collect], raise_on_error=False)
    assert result.success
    assert [(r.dataset, r.status_override, r.error_class) for r in recorded] == [
        ("all", "failure", "invalid_configuration")]
    mats = result.asset_materializations_for_node("hackerone_collect")
    assert sorted(m.asset_key.path[-1] for m in mats) == sorted(TABLES)
    assert all(m.metadata["error_class"].value == "invalid_configuration" for m in mats)
    # The same metadata as Scanner's invalid_configuration path.
    assert all(m.metadata["configured"].value is True and m.metadata["records_seen"].value == 0
               and m.metadata["records_new"].value == 0 for m in mats)


@pytest.mark.parametrize("configured", [True, False])
def test_invalid_rate_share_is_invalid_configuration(monkeypatch, tmp_path, configured):
    # Only HackerOne is skipped; the code location and the other sources carry on.
    from data_dashboards.sources.hackerone.collect import TABLES

    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
    if configured:
        (tmp_path / "hackerone_api_username").write_text("user\n")
        (tmp_path / "hackerone_api_token").write_text("token-value\n")
    monkeypatch.setenv("HACKERONE_RATE_SHARE", "100")
    recorded = _record(monkeypatch)
    monkeypatch.setattr(mod, "collect", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    result = dg.materialize([mod.hackerone_collect], raise_on_error=False)
    assert result.success
    assert [(r.dataset, r.status_override, r.error_class) for r in recorded] == [
        ("all", "failure", "invalid_configuration")]
    mats = result.asset_materializations_for_node("hackerone_collect")
    assert sorted(m.asset_key.path[-1] for m in mats) == sorted(TABLES)
    assert all(m.metadata["error_class"].value == "invalid_configuration" for m in mats)


def test_rate_share_reaches_the_client(monkeypatch, tmp_path):
    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
    (tmp_path / "hackerone_api_username").write_text("user\n")
    (tmp_path / "hackerone_api_token").write_text("token-value\n")
    monkeypatch.setenv("HACKERONE_RATE_SHARE", "30")
    _record(monkeypatch)
    seen = {}

    def fake_collect(conn, client, run_id, now, disabled=frozenset()):
        seen["general"] = round(client.general.bucket.rate * 60, 3)
        return {}

    monkeypatch.setattr(mod, "collect", fake_collect)
    assert dg.materialize([mod.hackerone_collect], raise_on_error=True).success
    assert seen["general"] == 180.0


def test_default_passes_the_eleven_to_collect(monkeypatch, tmp_path):
    from data_dashboards.sources.hackerone.collect import DEFAULT_DISABLED

    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
    (tmp_path / "hackerone_api_username").write_text("user\n")
    (tmp_path / "hackerone_api_token").write_text("token-value\n")
    monkeypatch.delenv("HACKERONE_DISABLED_DATASETS", raising=False)
    _record(monkeypatch)
    seen = {}

    def fake_collect(conn, client, run_id, now, disabled=frozenset()):
        seen["disabled"] = disabled
        return {}

    monkeypatch.setattr(mod, "collect", fake_collect)
    assert dg.materialize([mod.hackerone_collect], raise_on_error=True).success
    assert seen["disabled"] == DEFAULT_DISABLED
