"""Reading forecast inputs from the warehouse and writing the results (marts.forecast_*)."""

from datetime import datetime

from .series import (
    BacktestOut,
    Period,
    Prior,
    RangeRow,
    ReadinessRow,
    SeriesResult,
    SeriesSpec,
    validate_priors,
)

PRIORS_SQL = """
    select prior_id, applies_to, value_low, value_high, published_date, approved_by,
           approved_date
    from reference.industry_priors"""

RANGE_COLUMNS = ("made_at", *RangeRow._fields)


def _insert(table: str, columns: tuple[str, ...]) -> str:
    return (f"INSERT INTO marts.{table} ({', '.join(columns)}) "
            f"VALUES ({', '.join(['%s'] * len(columns))})")


def read_periods(conn, spec: SeriesSpec) -> list[Period]:
    with conn.cursor() as cur:
        cur.execute(spec.source_sql)
        return [Period(start, int(value), None if trials is None else int(trials),
                       bool(partial))
                for start, value, trials, partial in cur.fetchall()]


def read_priors(conn, blending: set[str]) -> dict[str, Prior]:
    """The industry priors, checked against `blending`: the share series the packs run. Only a
    share series uses them, so without one the table isn't read: it comes from a pack's seed,
    and an install whose packs forecast only counts may not have it."""
    if not blending:
        return {}
    with conn.cursor() as cur:
        cur.execute(PRIORS_SQL)
        rows = cur.fetchall()
    priors = {pid: Prior(pid, applies_to, float(low), float(high), published,
                         bool((approved_by or "").strip()) and approved_date is not None)
              for pid, applies_to, low, high, published, approved_by, approved_date in rows}
    validate_priors(priors, blending)
    return priors


def write_forecasts(conn, results: list[SeriesResult], made_at: datetime) -> None:
    """Replace all three tables. Commit (or roll back) is the caller's: warehouse() does it
    once, so readers see either the old rows or the new ones."""
    with conn.cursor() as cur:
        for table in ("forecast_ranges", "forecast_backtests", "forecast_readiness"):
            cur.execute(f"DELETE FROM marts.{table}")
        for result in results:
            if result.range is not None:
                cur.execute(_insert("forecast_ranges", RANGE_COLUMNS),
                            (made_at, *result.range))
            for row in result.backtests:
                cur.execute(_insert("forecast_backtests", BacktestOut._fields), tuple(row))
            cur.execute(_insert("forecast_readiness", ReadinessRow._fields),
                        tuple(result.readiness))
