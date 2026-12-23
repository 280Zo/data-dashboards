"""Runs the collector against a real scratch warehouse (WAREHOUSE_DB, never the live one)."""

import os
from datetime import UTC, datetime, timedelta

import pytest

from data_dashboards.framework.db import apply_migrations, warehouse
from data_dashboards.framework.http import RequestStats
from data_dashboards.sources.hackerone.collect import (
    PHASES,
    collect,
    record_availability,
    unavailable_records,
)

pytestmark = pytest.mark.integration

if not os.environ.get("WAREHOUSE_DB", "").endswith("_test"):
    pytest.skip("integration tests need a scratch WAREHOUSE_DB named *_test", allow_module_level=True)

PROGRAM = {"id": "1", "type": "program",
           "attributes": {"handle": "acme", "name": "Acme", "created_at": "2026-10-01T00:00:00Z"}}


class StaticClient:
    def stats(self):
        return RequestStats()

    def program_summaries(self):
        yield PROGRAM

    def program(self, program_id):
        return PROGRAM

    def structured_scopes(self, program_id):
        yield {"id": "s1", "type": "structured-scope", "attributes": {"asset_identifier": "app.acme.test"}}

    def weaknesses(self, program_id):
        yield {"id": "w1", "type": "weakness", "attributes": {"external_id": "cwe-79"}}

    def program_records(self, program_id, path, kind):
        if kind == "object":
            return iter([{"id": program_id, "type": path}])
        return iter([{"id": f"{path}-1", "type": path, "attributes": {"user_id": "55"}}])

    def billing_transactions(self, program_id, year, month):
        return iter([{"id": int(f"{year}{month:02d}"), "balance": "-1.00"}])

    def activities(self, handle, updated_after):
        yield {"id": "a1", "type": "activity-bug-filed",
               "attributes": {"report_id": 7, "created_at": "2026-11-01T00:00:00.000Z",
                              "updated_at": "2026-11-01T00:00:00.000Z"}}

    def report_listing(self, handle, since):
        return iter([{"id": "7", "type": "report", "attributes": {"title": "XSS"}}])

    def report(self, report_id):
        return {"id": report_id, "type": "report",
                "attributes": {"title": "XSS", "state": "new", "created_at": "2026-11-01T00:00:00.000Z"}}

    def bounty_suggestions(self, report_id):
        return iter([{"id": "b1", "type": "bounty", "attributes": {"amount": "50.00"}}])


def test_second_identical_pull_inserts_nothing():
    now = datetime(2026, 11, 4, 12, tzinfo=UTC)
    with warehouse() as conn:
        apply_migrations(conn)
        first = collect(conn, StaticClient(), "it-run-1", now)
        second = collect(conn, StaticClient(), "it-run-2", now + timedelta(hours=1))
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM observations.presence_events "
                        "WHERE source = 'hackerone' AND event = 'disappeared'")
            disappeared = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM ops.collection_runs WHERE run_id = 'it-run-2' "
                        "AND status = 'success'")
            ok_runs = cur.fetchone()[0]
            cur.execute("SELECT payload->'attributes'->>'title' FROM raw_hackerone.reports")
            titles = [r[0] for r in cur.fetchall()]
    assert all(v["new"] > 0 for v in first.values()), first
    assert all(v["new"] == 0 for v in second.values()), second
    assert disappeared == 0
    assert ok_runs == len(PHASES)
    assert titles == ["XSS"]


def test_availability_markers_round_trip():
    with warehouse() as conn:
        apply_migrations(conn)
        record_availability(conn, "av-1", "reports", "acme-av", [
            ("70", "unavailable", 404, None), ("71", "unavailable", 403, "no permission")])
        record_availability(conn, "av-2", "reports", "acme-av", [("70", "available", 200, None)])
        still = unavailable_records(conn, "reports", "acme-av")
        conn.rollback()  # leave nothing behind for dbt
    assert still == {"71"}
