"""The demo source's asset (template P7.1): always configured, one collection run per dataset,
teams listed in full and the moving-window datasets not."""

from contextlib import contextmanager
from datetime import date

import dagster as dg
import pytest

from data_dashboards.sources.demo import assets as a


def test_always_configured_with_four_raw_tables():
    assert a.is_configured() is True
    keys = {k.to_user_string() for asset in a.ASSETS for k in asset.keys}
    assert keys == {"raw_demo/teams", "raw_demo/tickets", "raw_demo/ticket_events",
                    "raw_demo/csat"}
    from pathlib import Path

    from data_dashboards import discovery

    m = discovery.load_manifest("platform", Path(a.__file__).parent, "data_dashboards.sources")
    assert (m.pool, m.raw_schema, m.secrets, m.schedule.kind) == (
        "source_demo", "raw_demo", (), "interval")
    assert [s.name for s in m.settings] == ["DEMO_SEED", "DEMO_MONTHS",
                                            "DEMO_REFRESH_INTERVAL_MINUTES"]


@pytest.mark.parametrize("env, expected", [({}, (42, 18)), ({"DEMO_SEED": " 7 ", "DEMO_MONTHS": "3"},
                                                             (7, 3)),
                                           ({"DEMO_SEED": "", "DEMO_MONTHS": ""}, (42, 18))])
def test_settings(env, expected):
    assert a.load_settings(env) == expected


@pytest.mark.parametrize("env", [{"DEMO_SEED": "-1"}, {"DEMO_SEED": "x"}, {"DEMO_MONTHS": "0"},
                                 {"DEMO_MONTHS": "37"}, {"DEMO_MONTHS": "1.5"}])
def test_bad_settings_named(env):
    with pytest.raises(ValueError, match=next(iter(env))):
        a.load_settings(env)


def _fake(monkeypatch, fail_on=None):
    log = {"runs": [], "stored": {}, "listed": {}}

    @contextmanager
    def run(conn, run_id, source, dataset):
        r = type("Run", (), {"records_seen": 0, "records_new": 0})()
        yield r
        log["runs"].append((source, dataset, r.records_seen, r.records_new))

    def store(conn, source, dataset, rows):
        if dataset == fail_on:
            raise RuntimeError("boom")
        log["stored"][dataset] = len(rows)
        return len(rows)

    def listing(conn, **kw):
        log["listed"][kw["dataset"]] = (kw["scope_id"], kw["complete"], len(kw["current"]))

    monkeypatch.setattr(a, "collection_run", run)
    monkeypatch.setattr(a, "store_raw", store)
    monkeypatch.setattr(a, "record_listing", listing)
    return log


def test_collect_stores_and_lists_each_dataset(monkeypatch):
    log = _fake(monkeypatch)
    results = a.collect(object(), "run-1", date(2026, 12, 16), 42, 2)
    assert [r[:2] for r in log["runs"]] == [("demo", d) for d in a.DATASETS]
    assert set(results) == set(a.DATASETS)
    assert all(r["status"] == "success" and r["seen"] == r["new"] > 0 for r in results.values())
    assert log["listed"]["teams"][:2] == ("demo", True)
    for d in ("tickets", "ticket_events", "csat"):
        assert log["listed"][d][:2] == ("demo", False), d


def test_a_failure_keeps_what_finished(monkeypatch):
    log = _fake(monkeypatch, fail_on="ticket_events")
    results = {}
    with pytest.raises(RuntimeError):
        a.collect(object(), "run-1", date(2026, 12, 16), 42, 2, results)
    assert set(results) == {"teams", "tickets"} and "ticket_events" not in log["stored"]


def test_the_asset_reports_bad_settings_without_raising(monkeypatch):
    log = _fake(monkeypatch)

    @contextmanager
    def warehouse():
        yield object()

    monkeypatch.setattr(a, "warehouse", warehouse)
    monkeypatch.setenv("DEMO_MONTHS", "99")
    result = dg.materialize(a.ASSETS, raise_on_error=False)
    assert result.success
    metas = [m.metadata for m in result.asset_materializations_for_node("demo_collect")]
    assert len(metas) == 4
    assert {m["error_class"].value for m in metas} == {"invalid_configuration"}
    assert log["runs"] == [("demo", "all", 0, 0)]
