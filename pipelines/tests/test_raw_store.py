from datetime import UTC, datetime

import pytest

from data_dashboards.framework.raw_store import content_hash, raw_rows, store_raw


class RecordingConn:
    def __init__(self, returned_rows=0) -> None:
        self.executed: list = []
        self.returned_rows = returned_rows

    def cursor(self):
        conn = self

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                conn.executed.append((sql, params))

            def fetchall(self):
                return [(1,)] * conn.returned_rows

        return Cur()


def test_hash_ignores_key_order():
    assert content_hash("d", "1", {"a": 1, "b": 2}) == content_hash("d", "1", {"b": 2, "a": 1})


def test_hash_changes_with_content_id_and_dataset():
    base = content_hash("d", "1", {"a": 1})
    assert base != content_hash("d", "1", {"a": 2})
    assert base != content_hash("d", "2", {"a": 1})
    assert base != content_hash("e", "1", {"a": 1})


def test_raw_rows_keep_full_payload():
    payload = {"id": "f-1", "nested": {"deep": [1, 2, {"x": None}]}}
    ts = datetime(2026, 10, 30, tzinfo=UTC)
    [row] = list(raw_rows("findings", [payload], lambda r: r["id"], run_id="r1", fetched_at=ts))
    assert row["payload"] is payload
    assert row["natural_id"] == "f-1"
    assert row["first_fetched_at"] == ts
    assert row["content_hash"] == content_hash("findings", "f-1", payload)


def test_raw_rows_carry_scope_id():
    [row] = list(raw_rows("reports", [{"id": "9"}], lambda r: r["id"], run_id="r1", scope_id="acme"))
    assert row["scope_id"] == "acme"
    [row] = list(raw_rows("reports", [{"id": "9"}], lambda r: r["id"], run_id="r1"))
    assert row["scope_id"] is None


VOLATILE = frozenset({"expiring_url"})


def _report(url: str, reputation: int) -> dict:
    return {"id": "9", "relationships": {
        "reporter": {"data": {"attributes": {"reputation": reputation}}},
        "attachments": {"data": [{"id": "a1", "attributes": {"file_name": "poc.png",
                                                              "expiring_url": url}}]}}}


def test_hash_ignores_volatile_keys_at_any_depth():
    a = _report("https://h1.example/a?sig=1", 10)
    b = _report("https://h1.example/a?sig=2", 10)
    assert content_hash("reports", "9", a, VOLATILE) == content_hash("reports", "9", b, VOLATILE)
    assert content_hash("reports", "9", a) != content_hash("reports", "9", b)


def test_hash_still_tracks_reputation():
    a = _report("https://h1.example/a?sig=1", 10)
    b = _report("https://h1.example/a?sig=1", 11)
    assert content_hash("reports", "9", a, VOLATILE) != content_hash("reports", "9", b, VOLATILE)


def test_raw_rows_store_volatile_keys_unchanged():
    payload = _report("https://h1.example/a?sig=1", 10)
    [row] = list(raw_rows("reports", [payload], lambda r: r["id"], run_id="r",
                          volatile_keys=VOLATILE))
    assert row["payload"] is payload
    assert row["payload"]["relationships"]["attachments"]["data"][0]["attributes"]["expiring_url"]
    assert row["content_hash"] == content_hash("reports", "9", payload, VOLATILE)


@pytest.mark.parametrize("source,dataset", [("hackerone", "raw;drop"), ("hackerone", "Reports"),
                                            ("x y", "reports"), ("", "reports")])
def test_store_raw_rejects_bad_identifiers(source, dataset):
    conn = RecordingConn()
    with pytest.raises(ValueError):
        store_raw(conn, source, dataset, [])
    assert conn.executed == []


def test_store_raw_empty_rows_runs_no_sql():
    conn = RecordingConn()
    assert store_raw(conn, "hackerone", "reports", []) == 0
    assert conn.executed == []


def test_store_raw_returns_new_row_count_and_skips_conflicts():
    conn = RecordingConn(returned_rows=2)
    rows = list(raw_rows("reports", [{"id": "1"}, {"id": "2"}, {"id": "3"}], lambda r: r["id"], run_id="r"))
    assert store_raw(conn, "hackerone", "reports", rows) == 2
    sql = str(conn.executed[0][0])
    assert "ON CONFLICT" in sql and "DO NOTHING" in sql


# The statement store_raw ran before volatile keys could be passed (2026-12-02). HackerOne never
# passes them, so its statement and parameters must stay exactly this.
STATEMENT_WITHOUT_VOLATILE_KEYS = (
    "Composed([SQL('WITH incoming (content_hash, natural_id, scope_id, payload, first_fetched_at, "
    "run_id) AS ( SELECT * FROM unnest(%s::text[], %s::text[], %s::text[], %s::jsonb[], "
    "%s::timestamptz[], %s::text[])), latest AS (SELECT DISTINCT ON (natural_id, scope_id) "
    "natural_id, content_hash FROM '), Identifier('raw_hackerone'), SQL('.'), "
    "Identifier('reports'), SQL(' WHERE natural_id IN (SELECT natural_id FROM incoming) ORDER BY "
    "natural_id, scope_id, first_fetched_at DESC, content_hash) INSERT INTO '), "
    "Identifier('raw_hackerone'), SQL('.'), Identifier('reports'), SQL(' (content_hash, "
    "natural_id, scope_id, payload, first_fetched_at, run_id) SELECT DISTINCT ON "
    "(i.content_hash) i.content_hash, i.natural_id, i.scope_id, i.payload, i.first_fetched_at, "
    "i.run_id FROM incoming i WHERE NOT EXISTS (SELECT 1 FROM latest l WHERE l.natural_id = "
    "i.natural_id AND l.content_hash = i.content_hash) ORDER BY i.content_hash ON CONFLICT "
    "(content_hash, first_fetched_at) DO NOTHING RETURNING 1')])")


def test_store_raw_sql_without_volatile_keys_is_unchanged():
    conn = RecordingConn(returned_rows=1)
    rows = list(raw_rows("reports", [{"id": "1"}], lambda r: r["id"], run_id="r"))
    store_raw(conn, "hackerone", "reports", rows)
    sql, params = conn.executed[0]
    assert str(sql) == STATEMENT_WITHOUT_VOLATILE_KEYS
    assert len(params) == 6


def test_store_raw_binds_volatile_keys_as_a_parameter():
    conn = RecordingConn(returned_rows=0)
    rows = list(raw_rows("issues", [{"id": "1"}], lambda r: r["id"], run_id="r"))
    store_raw(conn, "scanner", "issues", rows, volatile_keys=frozenset({"updatedAt"}))
    sql, params = conn.executed[0]
    assert "updatedAt" not in str(sql)
    assert ["updatedAt"] in params


def test_store_raw_compares_with_the_latest_version_per_record():
    # A -> B -> A must store A again, so the check is "differs from the latest stored version",
    # not "this hash was ever stored". Behavior is covered by tests/integration/test_raw_store_db.py.
    conn = RecordingConn(returned_rows=1)
    rows = list(raw_rows("reports", [{"id": "1"}], lambda r: r["id"], run_id="r"))
    store_raw(conn, "hackerone", "reports", rows)
    sql = str(conn.executed[0][0])
    # latest version per (natural_id, scope_id); a row equal to the latest of any scope is
    # not stored again, so one record listed in several scopes doesn't grow
    assert "DISTINCT ON (natural_id, scope_id)" in sql
    assert "ORDER BY natural_id, scope_id, first_fetched_at DESC" in sql
    assert "l.content_hash = i.content_hash" in sql
    assert "ON CONFLICT (content_hash, first_fetched_at) DO NOTHING" in sql
