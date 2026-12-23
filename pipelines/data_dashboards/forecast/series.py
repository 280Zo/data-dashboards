"""The forecast series: where each reads its history, and how each becomes a range.

Kinds:
- count: next-period count, Poisson–Gamma predictive over the last `window` complete
  periods, with a rolling backtest ("k of n past periods inside their range").
- share: successes / trials over the last `window` complete periods, Beta interval; our own
  data first, then, when an approved and current industry prior exists, the same with that
  prior added (weight capped at a quarter of our own trials).
- hit_probability: chance at least one new catalog entry next period hits us (value =
  entries matching us now, trials = all entries; see intervals.prob_any_hit).
- readiness_only: not forecast yet; only how many periods exist against how many are needed.
"""

from datetime import date, timedelta
from typing import NamedTuple

from .backtest import rolling_backtest
from .intervals import beta_interval, coverage_too_low, poisson_gamma_interval, prob_any_hit

MIN_EVENTS = 10
PRIOR_MAX_AGE_YEARS = 3
PRIOR_WEIGHT_CAP = 0.25


class Period(NamedTuple):
    start: date
    value: int
    trials: int | None
    is_partial: bool


class Prior(NamedTuple):
    prior_id: str
    applies_to: str
    value_low: float
    value_high: float
    published_date: date
    approved: bool


class SeriesSpec(NamedTuple):
    series_id: str
    grain: str  # quarter, month or week
    kind: str  # count, share, hit_probability or readiness_only
    source_sql: str  # selects (period_start, value, trials, is_partial), oldest first
    window: int
    min_origins: int


class RangeRow(NamedTuple):
    series_id: str
    origin_period: date | None
    target_period: date
    grain: str
    interval_level: float
    lower: float | None
    upper: float | None
    lower_with_prior: float | None
    upper_with_prior: float | None
    prior_id: str | None
    window_periods: int
    window_events: int | None
    window_trials: int | None
    backtest_inside: int | None
    backtest_origins: int | None
    status: str  # ok, not_ready, insufficient_data or not_reliable
    note: str


class BacktestOut(NamedTuple):
    series_id: str
    origin_period: date
    target_period: date
    actual: int
    lower: int
    upper: int
    inside: bool


class ReadinessRow(NamedTuple):
    series_id: str
    grain: str
    periods_have: int
    periods_needed: int
    earliest_ready: date | None
    status: str  # ready or not_ready
    reason: str


class SeriesResult(NamedTuple):
    range: RangeRow | None
    backtests: list[BacktestOut]
    readiness: ReadinessRow


def period_start(d: date, grain: str) -> date:
    if grain == "quarter":
        return date(d.year, 3 * ((d.month - 1) // 3) + 1, 1)
    if grain == "month":
        return date(d.year, d.month, 1)
    if grain == "week":
        return d - timedelta(days=d.weekday())
    raise ValueError(f"unknown grain {grain!r}")


def add_grain(d: date, grain: str, n: int) -> date:
    if grain == "week":
        return d + timedelta(weeks=n)
    months = {"quarter": 3, "month": 1}[grain] * n
    total = d.year * 12 + (d.month - 1) + months
    return date(total // 12, total % 12 + 1, d.day)


def _readiness(spec: SeriesSpec, complete: list[Period], periods: list[Period]
               ) -> ReadinessRow:
    need = spec.window + spec.min_origins
    have = len(complete)
    if have >= need:
        return ReadinessRow(spec.series_id, spec.grain, have, need, None, "ready",
                            f"{have} complete {spec.grain}s of history")
    if complete:
        earliest = add_grain(complete[-1].start, spec.grain, need - have + 1)
    elif periods:
        # only a period still running: ready once `need` complete periods follow its start
        earliest = add_grain(min(p.start for p in periods), spec.grain, need)
    else:
        earliest = None
    return ReadinessRow(spec.series_id, spec.grain, have, need, earliest, "not_ready",
                        f"{have} of {need} complete {spec.grain}s needed")


class PriorsInvalid(ValueError):
    """The industry_priors seed breaks a rule; the message is ours and safe to show."""


def validate_priors(priors: dict[str, Prior], blending: set[str]) -> None:
    """At most one approved prior per series that blends one (`blending`: the share series the
    packs run): two would make the blend depend on which one is picked. Series that only show
    industry figures beside ours (a fix outlook) may have several."""
    by_series: dict[str, list[str]] = {}
    for p in priors.values():
        if p.approved and p.applies_to in blending:
            by_series.setdefault(p.applies_to, []).append(p.prior_id)
    clashes = {s: sorted(ids) for s, ids in by_series.items() if len(ids) > 1}
    if clashes:
        listed = "; ".join(f"{s}: {', '.join(ids)}" for s, ids in sorted(clashes.items()))
        raise PriorsInvalid(f"more than one approved industry prior for a series that blends "
                            f"one ({listed}); approve one per series")


def failed_results(specs: list[SeriesSpec], today: date, why: str, level: float
                   ) -> list[SeriesResult]:
    """Rows saying the forecast step failed, so the pages show that instead of old ranges;
    `level` is the interval level the specs' pack forecasts at."""
    out = []
    for spec in specs:
        note = f"forecast step failed: {why}"
        readiness = ReadinessRow(spec.series_id, spec.grain, 0, spec.window + spec.min_origins,
                                 None, "failed", note)
        rng = None if spec.kind == "readiness_only" else RangeRow(
            spec.series_id, None, add_grain(period_start(today, spec.grain), spec.grain, 1),
            spec.grain, level, None, None, None, None, None, 0, None, None, None, None,
            "failed", note)
        out.append(SeriesResult(rng, [], readiness))
    return out


def _pick_prior(series_id: str, priors: dict[str, Prior], today: date
                ) -> tuple[Prior | None, str]:
    mine = [p for p in priors.values() if p.applies_to == series_id]
    if not mine:
        return None, "no approved industry prior"
    approved = [p for p in mine if p.approved]
    if not approved:
        return None, "industry prior not approved by the owner yet"
    cutoff = date(today.year - PRIOR_MAX_AGE_YEARS, today.month, min(today.day, 28))
    current = [p for p in approved if p.published_date >= cutoff]
    if not current:
        return None, f"industry prior older than {PRIOR_MAX_AGE_YEARS} years, not used"
    # newest first, then prior_id: the same pick whatever order the seed rows come in
    best = sorted(current, key=lambda p: (-p.published_date.toordinal(), p.prior_id))[0]
    return best, f"industry prior {best.prior_id}"


def forecast_series(spec: SeriesSpec, periods: list[Period], priors: dict[str, Prior],
                    level: float, today: date) -> SeriesResult:
    complete = sorted((p for p in periods if not p.is_partial), key=lambda p: p.start)
    readiness = _readiness(spec, complete, periods)
    if spec.kind == "readiness_only":
        return SeriesResult(None, [], readiness)
    target = add_grain(period_start(today, spec.grain), spec.grain, 1)
    window = complete[-spec.window:]
    base = dict(series_id=spec.series_id, origin_period=complete[-1].start if complete else None,
                target_period=target, grain=spec.grain, interval_level=level, lower=None,
                upper=None, lower_with_prior=None, upper_with_prior=None, prior_id=None,
                window_periods=len(window), window_events=None, window_trials=None,
                backtest_inside=None, backtest_origins=None)
    if readiness.status != "ready":
        return SeriesResult(RangeRow(**base, status="not_ready", note=readiness.reason), [],
                            readiness)
    events = sum(p.value for p in window)
    trials = sum(p.trials or 0 for p in window)
    base.update(window_events=events, window_trials=trials if spec.kind != "count" else None)

    if spec.kind == "count":
        values = [p.value for p in complete]
        bt = rolling_backtest(values, spec.window, level)
        backtests = [BacktestOut(spec.series_id, complete[r.origin_index - 1].start,
                                 complete[r.origin_index].start, r.actual, r.lower, r.upper,
                                 r.inside) for r in bt]
        inside = sum(r.inside for r in bt)
        base.update(backtest_inside=inside, backtest_origins=len(bt))
        if events < MIN_EVENTS:
            return SeriesResult(RangeRow(**base, status="insufficient_data",
                                         note=f"too few events (n = {events})"),
                                backtests, readiness)
        if coverage_too_low(inside, len(bt), level):
            return SeriesResult(RangeRow(**base, status="not_reliable",
                                         note=f"{inside} of {len(bt)} past {spec.grain}s inside "
                                              "their range: clearly too few"),
                                backtests, readiness)
        lower, upper = poisson_gamma_interval(events, spec.window, level)
        return SeriesResult(RangeRow(**{**base, "lower": lower, "upper": upper}, status="ok",
                                     note=f"{inside} of {len(bt)} past {spec.grain}s inside "
                                          "their range"),
                            backtests, readiness)

    if trials < MIN_EVENTS:
        return SeriesResult(RangeRow(**base, status="insufficient_data",
                                     note=f"too few trials (n = {trials})"), [], readiness)
    if spec.kind == "hit_probability":
        # Rests on the additions forecast (trials are the additions per period): blank, with
        # that forecast's k of n, when it isn't reliable.
        bt = rolling_backtest([p.trials or 0 for p in complete], spec.window, level)
        inside = sum(r.inside for r in bt)
        base.update(backtest_inside=inside, backtest_origins=len(bt))
        if coverage_too_low(inside, len(bt), level):
            return SeriesResult(RangeRow(**base, status="not_reliable",
                                         note=f"not reliable yet ({inside} of {len(bt)} past "
                                              f"{spec.grain}s of additions inside their range)"),
                                [], readiness)
        lower, upper = prob_any_hit(trials, spec.window, events, trials, level)
        return SeriesResult(RangeRow(**{**base, "lower": lower, "upper": upper}, status="ok",
                                     note="assumes new entries hit us as often as recent ones"),
                            [], readiness)

    lower, upper = beta_interval(events, trials, level)
    prior, why = _pick_prior(spec.series_id, priors, today)
    if prior is not None:
        mid, width = (prior.value_low + prior.value_high) / 2, prior.value_high - prior.value_low
        weight = PRIOR_WEIGHT_CAP * trials
        if width > 0:
            weight = min(weight, 4 / width ** 2)
        lo_p, hi_p = beta_interval(events, trials, level, prior_a=weight * mid,
                                   prior_b=weight * (1 - mid))
        base.update(lower_with_prior=lo_p, upper_with_prior=hi_p, prior_id=prior.prior_id)
    return SeriesResult(RangeRow(**{**base, "lower": lower, "upper": upper}, status="ok",
                                 note=why), [], readiness)
