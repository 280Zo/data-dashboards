"""Scope listings against a real scratch warehouse (WAREHOUSE_DB, never the live one)."""

import os

import pytest

from data_dashboards.framework.db import apply_migrations, warehouse
from data_dashboards.framework.presence import record_listing

pytestmark = pytest.mark.integration

if not os.environ.get("WAREHOUSE_DB", "").endswith("_test"):
    pytest.skip("integration tests need a scratch WAREHOUSE_DB named *_test", allow_module_level=True)


def listing_rows(conn, scope_id):
    with conn.cursor() as cur:
        cur.execute("""SELECT run_id, complete, confirmed_run_id FROM observations.scope_listings
                       WHERE source = 'scanner' AND dataset = 'issues' AND scope_id = %s
                       ORDER BY id""", (scope_id,))
        return cur.fetchall()


def test_unchanged_listing_confirms_the_latest_row_instead_of_adding_one():
    scope = dict(source="scanner", dataset="issues", scope_id="presence-p1")
    with warehouse() as conn:
        apply_migrations(conn)
        record_listing(conn, run_id="pl-1", current={"a": "h1"}, complete=True, **scope)
        record_listing(conn, run_id="pl-2", current={"a": "h1"}, complete=True, **scope)
        record_listing(conn, run_id="pl-3", current={"a": "h1"}, complete=False, **scope)
        record_listing(conn, run_id="pl-4", current={"a": "h1"}, complete=True, **scope)
        record_listing(conn, run_id="pl-5", current={"a": "h1"}, complete=True, **scope)
        gone = record_listing(conn, run_id="pl-6", current={}, complete=True, **scope)
        rows = listing_rows(conn, "presence-p1")
        conn.rollback()
    # a new row only when something changed (events, completeness); else the latest row is
    # confirmed; the run that records a disappearance always has its complete listing row
    assert rows == [("pl-1", True, "pl-2"), ("pl-3", False, None), ("pl-4", True, "pl-5"),
                    ("pl-6", True, None)]
    assert [e.event for e in gone] == ["disappeared"]


def test_an_unchanged_listing_still_gets_a_row_once_a_day():
    scope = dict(source="scanner", dataset="issues", scope_id="presence-p2")
    with warehouse() as conn:
        apply_migrations(conn)
        record_listing(conn, run_id="pd-1", current={"a": "h1"}, complete=True, **scope)
        with conn.cursor() as cur:
            cur.execute("""UPDATE observations.scope_listings
                           SET listed_at = listed_at - interval '25 hours'
                           WHERE scope_id = 'presence-p2'""")
        record_listing(conn, run_id="pd-2", current={"a": "h1"}, complete=True, **scope)
        record_listing(conn, run_id="pd-3", current={"a": "h1"}, complete=True, **scope)
        rows = listing_rows(conn, "presence-p2")
        conn.rollback()
    assert rows == [("pd-1", True, None), ("pd-2", True, "pd-3")]
