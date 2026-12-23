"""Raw storage against a real scratch warehouse (WAREHOUSE_DB, never the live one)."""

import os
from datetime import UTC, datetime, timedelta

import pytest

from data_dashboards.framework.db import apply_migrations, warehouse
from data_dashboards.framework.raw_store import raw_rows, store_raw

pytestmark = pytest.mark.integration

if not os.environ.get("WAREHOUSE_DB", "").endswith("_test"):
    pytest.skip("integration tests need a scratch WAREHOUSE_DB named *_test", allow_module_level=True)

T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize("source,table", [("hackerone", "programs")])
def test_reverted_content_is_stored_again(source, table):
    nid = f"revert-{table}"
    a, b = {"id": nid, "name": "A"}, {"id": nid, "name": "B"}
    with warehouse() as conn:
        apply_migrations(conn)
        new = []
        for i, payload in enumerate([a, b, a, a]):
            rows = list(raw_rows(table, [payload], lambda r: r["id"], f"run-{i}",
                                 fetched_at=T0 + timedelta(hours=i)))
            new.append(store_raw(conn, source, table, rows))
        # the same payload twice in one batch is one row
        rows = list(raw_rows(table, [b, b], lambda r: r["id"], "run-x",
                             fetched_at=T0 + timedelta(hours=9)))
        new.append(store_raw(conn, source, table, rows))
        with conn.cursor() as cur:
            cur.execute(f"SELECT payload->>'name' FROM raw_{source}.{table} "
                        "WHERE natural_id = %s ORDER BY first_fetched_at", (nid,))
            names = [r[0] for r in cur.fetchall()]
    assert new == [1, 1, 1, 0, 1]
    assert names == ["A", "B", "A", "B"]


@pytest.mark.parametrize("source,table", [("hackerone", "thanks")])
def test_one_record_in_two_scopes_does_not_grow(source, table):
    nid = f"scoped-{table}"
    payloads = {"s1": {"id": nid, "name": "in s1"}, "s2": {"id": nid, "name": "in s2"},
                None: {"id": nid, "name": "in s1"}}
    with warehouse() as conn:
        apply_migrations(conn)
        new = []
        for run in range(2):
            count = 0
            for scope, payload in payloads.items():
                rows = list(raw_rows(table, [payload], lambda r: r["id"], f"run-{run}",
                                     scope_id=scope, fetched_at=T0 + timedelta(hours=run)))
                count += store_raw(conn, source, table, rows)
            new.append(count)
    # run 1 stores each distinct payload once; run 2 (nothing changed in any scope) stores none
    assert new == [2, 0]
