import re
from datetime import date, datetime, UTC
from pathlib import Path

import pytest

from data_dashboards.forecast import store
from data_dashboards.forecast.series import (
    BacktestOut,
    Period,
    RangeRow,
    ReadinessRow,
    SeriesSpec,
    forecast_series,
)

MIGRATION = (Path(__file__).resolve().parent.parent / "data_dashboards" / "migrations"
             / "0000_core_baseline.sql")
# The engine's own tests use these; a pack's series are tested with the pack.
SERIES = [SeriesSpec("alpha_count", "quarter", "count", "select 1", 8, 6),
          SeriesSpec("alpha_share", "quarter", "share", "select 1", 8, 0)]
TABLES = {"forecast_ranges": ("made_at", *RangeRow._fields),
          "forecast_backtests": BacktestOut._fields,
          "forecast_readiness": ReadinessRow._fields}


def _migration_columns(table: str) -> list[str]:
    sql = MIGRATION.read_text()
    body = re.search(rf"CREATE TABLE marts\.{table} \((.*?)\);", sql, re.S).group(1)
    cols = []
    for line in body.splitlines():
        line = line.strip()
        if line and not line.startswith(("PRIMARY KEY", "--")):
            cols.append(line.split()[0])
    return cols


@pytest.mark.parametrize("table", sorted(TABLES))
def test_forecast_tables_match_the_rows_written(table):
    assert _migration_columns(table) == list(TABLES[table])


def test_no_identifier_columns_in_forecast_tables():
    banned = re.compile(r"cve|report|reporter|repo|url|user|email|title|asset|finding_id")
    for table, cols in TABLES.items():
        assert not [c for c in cols if banned.search(c)], table


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        flat = " ".join(sql.split())
        self.conn.executed.append((flat, params))
        if self.conn.fail_on and self.conn.fail_on in flat:
            raise RuntimeError("insert failed")
        self._rows = self.conn.answer(flat)

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self, answer=lambda sql: [], fail_on=None):
        self.executed, self.answer, self.fail_on, self.commits = [], answer, fail_on, 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1


def _results():
    spec = SeriesSpec("s", "quarter", "count", "select 1", 8, 6)
    periods = [Period(date(2023 + i // 4, 3 * (i % 4) + 1, 1), 10, None, False) for i in range(16)]
    return [forecast_series(spec, periods, {}, 0.90, date(2026, 12, 12))]


def test_write_replaces_every_table_before_inserting_and_leaves_commit_to_the_caller():
    conn = FakeConn()
    store.write_forecasts(conn, _results(), datetime(2026, 12, 12, tzinfo=UTC))
    sqls = [s for s, _ in conn.executed]
    deletes = [i for i, s in enumerate(sqls) if s.startswith("DELETE FROM marts.forecast_")]
    inserts = [i for i, s in enumerate(sqls) if s.startswith("INSERT INTO marts.forecast_")]
    assert len(deletes) == 3 and inserts and max(deletes) < min(inserts)
    assert conn.commits == 0  # warehouse() commits once, or rolls everything back
    ranges = [p for s, p in conn.executed if s.startswith("INSERT INTO marts.forecast_ranges")]
    assert len(ranges) == 1 and ranges[0][1] == "s"


def test_write_failure_propagates_so_the_transaction_rolls_back():
    conn = FakeConn(fail_on="INSERT INTO marts.forecast_backtests")
    with pytest.raises(RuntimeError):
        store.write_forecasts(conn, _results(), datetime(2026, 12, 12, tzinfo=UTC))
    assert conn.commits == 0


def test_read_periods_and_priors():
    def answer(sql):
        if "from reference.industry_priors" in sql:
            return [("p1", "h1_critical_high_share", 0.2, 0.3, date(2025, 1, 1), "owner",
                     date(2026, 12, 1)),
                    ("p2", "h1_critical_high_share", 0.2, 0.3, date(2025, 1, 1), " ", None)]
        return [(date(2026, 7, 1), 3, None, False), (date(2026, 10, 1), 1, 5, True)]

    conn = FakeConn(answer)
    periods = store.read_periods(conn, SERIES[0])
    assert periods == [Period(date(2026, 7, 1), 3, None, False),
                       Period(date(2026, 10, 1), 1, 5, True)]
    priors = store.read_priors(conn, {s.series_id for s in SERIES if s.kind == "share"})
    assert priors["p1"].approved is True and priors["p2"].approved is False


def test_no_share_series_reads_no_priors():
    # The priors table is a pack's seed; the demo pack forecasts a count and has none.
    def answer(sql):
        raise AssertionError(f"read {sql.split()[-1]}")

    assert store.read_priors(FakeConn(answer), set()) == {}
