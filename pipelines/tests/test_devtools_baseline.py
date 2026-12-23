"""The baseline tool (template plan, P0): a snapshot of what the live install must keep (raw row
counts, key mart counts, asset keys, sensor states, Superset dashboards, last collection times)
and a compare against it, for each phase's gate."""

import pytest

from data_dashboards.devtools import baseline as bl


def _snap(**overrides):
    base = {
        "label": "p0",
        "raw_counts": {"raw_scanner.issues": 12, "raw_github.commits": 100},
        "mart_counts": {m: 5 for m in bl.KEY_MARTS},
        "asset_keys": ["marts/findings", "raw_scanner/issues"],
        "collected": {"scanner": 1000.0, "github": 2000.0},
        "dashboards": [{"id": 1, "slug": "backlog", "published": True},
                       {"id": 4, "slug": None, "published": True}],
        "instigators": [{"kind": "sensor", "name": "refresh_when_stale", "status": "RUNNING",
                         "cursor": None}],
    }
    base.update(overrides)
    return base


def test_compare_ok_when_equal():
    assert bl.compare(_snap(), _snap(), _snap(label="pre-p1")) == []


def test_raw_count_drop_is_a_problem():
    now = _snap(raw_counts={"raw_scanner.issues": 10, "raw_github.commits": 120})
    assert bl.compare(_snap(), now, None) == ["raw_scanner.issues: 10 < 12"]


def test_raw_table_missing_is_a_problem():
    now = _snap(raw_counts={"raw_scanner.issues": 12})
    assert bl.compare(_snap(), now, None) == ["raw_github.commits: missing (was 100)"]


def test_key_mart_change_vs_pre_is_a_problem():
    pre = _snap(label="pre-p1")
    now = _snap(mart_counts={**{m: 5 for m in bl.KEY_MARTS}, "marts.source_freshness": 6})
    assert bl.compare(_snap(), now, pre) == ["marts.source_freshness: 6 rows, pre-snapshot had 5"]
    # without a pre-snapshot, marts aren't compared (a refresh may change them)
    assert bl.compare(_snap(), now, None) == []


def test_asset_key_added_or_removed_is_a_problem():
    now = _snap(asset_keys=["marts/findings", "marts/new_one"])
    assert bl.compare(_snap(), now, None) == ["asset key added: marts/new_one",
                                              "asset key removed: raw_scanner/issues"]


def test_dashboard_slug_change_is_a_problem():
    now = _snap(dashboards=[{"id": 1, "slug": "backlog-2", "published": True},
                            {"id": 4, "slug": None, "published": True}])
    assert bl.compare(_snap(), now, None) == [
        "dashboard 1: slug backlog -> backlog-2"]
    gone = _snap(dashboards=[{"id": 1, "slug": "backlog", "published": False}])
    assert bl.compare(_snap(), gone, None) == ["dashboard 1: published True -> False",
                                               "dashboard 4: missing"]


def test_collected_earlier_is_a_problem():
    now = _snap(collected={"scanner": 900.0, "github": 2500.0})
    assert bl.compare(_snap(), now, None) == ["scanner: last collected earlier than at p0"]


def test_instigator_names_and_states_are_compared():
    renamed = _snap(instigators=[{"kind": "sensor", "name": "refresh_when_old",
                                  "status": "RUNNING", "cursor": None}])
    assert bl.compare(_snap(), renamed, None) == ["sensor refresh_when_old: added",
                                                  "sensor refresh_when_stale: missing"]
    stopped = _snap(instigators=[{"kind": "sensor", "name": "refresh_when_stale",
                                  "status": "STOPPED", "cursor": None}])
    assert bl.compare(_snap(), stopped, None) == [
        "sensor refresh_when_stale: RUNNING -> STOPPED"]


def test_snapshot_gathers_counts_with_select_only():
    class Conn:
        def __init__(self):
            self.sql = []

        def query(self, sql):
            self.sql.append(sql)
            if sql == bl.RAW_SCHEMAS_QUERY:
                return [("raw_scanner", "issues"), ("raw_github", "commits")]
            if sql == bl.MARTS_PRESENT_QUERY:
                return [tuple(m.split(".")) for m in bl.KEY_MARTS if m != "marts.forecast_ranges"]
            return [("raw_scanner.issues", 12), ("raw_github.commits", 100),
                    *((m, 5) for m in bl.KEY_MARTS if m != "marts.forecast_ranges")]

    conn = Conn()
    snap = bl.snapshot(conn, [{"id": 1, "slug": "x", "published": True, "dashboard_title": "T"}],
                       ["b/x", "a/y"], {"scanner": 1.0}, label="p0")
    assert snap["raw_counts"] == {"raw_github.commits": 100, "raw_scanner.issues": 12}
    # a key mart that doesn't exist is recorded as missing (None), never counted or guessed
    assert snap["mart_counts"] == {m: (None if m == "marts.forecast_ranges" else 5)
                                   for m in bl.KEY_MARTS}
    assert snap["asset_keys"] == ["a/y", "b/x"]
    assert snap["dashboards"] == [{"id": 1, "slug": "x", "published": True}]  # no titles kept
    assert all(bl.is_read_only(s) for s in conn.sql)


@pytest.mark.parametrize("sql,ok", [
    ("SELECT 1", True),
    ("select count(*) from marts.findings", True),
    ("WITH x AS (SELECT 1) SELECT * FROM x", True),
    ("DELETE FROM marts.findings", False),
    ("SELECT 1; DROP TABLE x", False),
    ("UPDATE x SET y = 1", False),
    ("SELECT pg_terminate_backend(1)", False),
])
def test_only_select_statements_are_sent(sql, ok):
    assert bl.is_read_only(sql) is ok


def test_the_psql_runner_refuses_a_write(monkeypatch):
    calls = []
    monkeypatch.setattr(bl.subprocess, "run", lambda *a, **k: calls.append(a) or None)
    with pytest.raises(ValueError):
        bl.Psql().query("DELETE FROM marts.findings")
    assert calls == []


def test_dagster_asset_times_from_graphql():
    from data_dashboards.devtools import dagster_runs as dr

    answer = {"data": {"assetNodes": [
        {"assetKey": {"path": ["raw_scanner", "issues"]},
         "assetMaterializations": [{"timestamp": "1765713600000"}]},
        {"assetKey": {"path": ["marts", "findings"]}, "assetMaterializations": []}]}}
    assert dr.asset_times(answer) == {"raw_scanner/issues": 1765713600.0, "marts/findings": None}
    assert "assetMaterializations(limit: 1)" in dr.ASSETS_QUERY


def test_dagster_instigators_from_graphql():
    from data_dashboards.devtools import dagster_runs as dr

    answer = {"data": {"repositoriesOrError": {"nodes": [{
        "name": "__repository__", "location": {"name": "legacy"},
        "jobs": [{"name": "refresh"}, {"name": "reference"}],
        "sensors": [{"name": "refresh_when_stale", "sensorState": {
            "status": "RUNNING", "typeSpecificData": {"lastCursor": "c1"}}}],
        "schedules": [{"name": "nightly", "scheduleState": {"status": "STOPPED"}}]}]}}}
    assert dr.instigators(answer) == [
        {"kind": "repository", "name": "legacy/__repository__", "status": None, "cursor": None},
        {"kind": "job", "name": "refresh", "status": None, "cursor": None},
        {"kind": "job", "name": "reference", "status": None, "cursor": None},
        {"kind": "sensor", "name": "refresh_when_stale", "status": "RUNNING", "cursor": "c1"},
        {"kind": "schedule", "name": "nightly", "status": "STOPPED", "cursor": None}]


def test_the_raw_query_and_key_marts():
    assert "information_schema.tables" in bl.RAW_SCHEMAS_QUERY and "raw\\_%" in bl.RAW_SCHEMAS_QUERY
    assert bl.KEY_MARTS == ("marts.source_freshness", "marts.forecast_ranges",
                            "marts.platform_refresh_history")


def test_key_marts_adds_an_installs_and_checks_names():
    assert bl.key_marts("marts.findings, marts.source_freshness") == (
        *bl.KEY_MARTS, "marts.findings")
    for bad in ("marts.x;drop", "findings", "marts.\"x\""):
        with pytest.raises(ValueError):
            bl.key_marts(bad)


def test_snapshot_counts_the_marts_asked_for():
    class Conn:
        def query(self, sql):
            if "LIKE 'raw" in sql:
                return []
            if "table_schema = 'marts'" in sql:
                return [("marts", "findings")]
            return [("marts.findings", 7)]

    snap = bl.snapshot(Conn(), [], [], {}, marts_wanted=("marts.findings", "marts.gone"))
    assert snap["mart_counts"] == {"marts.findings": 7, "marts.gone": None}
