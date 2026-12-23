from datetime import date

import pytest

from data_dashboards.forecast.backtest import rolling_backtest
from data_dashboards.forecast.intervals import beta_interval, poisson_gamma_interval, prob_any_hit
from data_dashboards.forecast.series import (
    Period,
    Prior,
    PriorsInvalid,
    SeriesSpec,
    validate_priors,
    add_grain,
    forecast_series,
    period_start,
)

TODAY = date(2026, 12, 12)
COUNT = SeriesSpec("test_count", "quarter", "count", "select 1", window=8, min_origins=6)
SHARE = SeriesSpec("test_share", "quarter", "share", "select 1", window=8, min_origins=0)
HITS = SeriesSpec("test_hits", "quarter", "hit_probability", "select 1", window=8, min_origins=6)
WEEKLY = SeriesSpec("test_weekly", "week", "readiness_only", "select 1", window=26, min_origins=8)


def quarters(values, trials=None, partial_last=True, end=date(2026, 10, 1)):
    """Quarterly periods ending at `end` (the current quarter on TODAY), the last partial."""
    n = len(values)
    starts = [add_grain(end, "quarter", i - n + 1) for i in range(n)]
    return [Period(s, v, None if trials is None else trials[i],
                   partial_last and i == n - 1)
            for i, (s, v) in enumerate(zip(starts, values))]


def test_grain_helpers():
    assert period_start(TODAY, "quarter") == date(2026, 10, 1)
    assert period_start(TODAY, "month") == date(2026, 12, 1)
    assert period_start(TODAY, "week") == date(2026, 12, 7)
    assert add_grain(date(2026, 10, 1), "quarter", 1) == date(2027, 1, 1)
    assert add_grain(date(2026, 12, 7), "week", -2) == date(2026, 11, 23)


def test_rolling_backtest_one_step_ahead():
    rows = rolling_backtest([10] * 10, 8, 0.90)
    assert [r.origin_index for r in rows] == [8, 9]
    lo, hi = poisson_gamma_interval(80, 8, 0.90)
    assert all((r.lower, r.upper, r.inside) == (lo, hi, True) for r in rows)


def test_partial_period_excluded():
    # The partial last quarter (999) is never fitted, never an actual, never counted.
    r = forecast_series(COUNT, quarters([10] * 20 + [999]), {}, 0.90, TODAY)
    assert r.readiness.periods_have == 20
    assert all(b.actual == 10 for b in r.backtests)
    assert (r.range.window_periods, r.range.window_events) == (8, 80)
    assert r.range.origin_period == date(2026, 7, 1)
    assert r.range.target_period == date(2027, 1, 1)


def test_constant_series_covers_fully_and_reports_k_of_n():
    r = forecast_series(COUNT, quarters([10] * 21), {}, 0.90, TODAY)
    assert (r.range.backtest_inside, r.range.backtest_origins) == (12, 12)
    assert r.range.status == "ok"
    assert (r.range.lower, r.range.upper) == poisson_gamma_interval(80, 8, 0.90)


def test_unreliable_only_when_coverage_clearly_low():
    values = [10] * 8 + [100] * 12 + [0]
    r = forecast_series(COUNT, quarters(values), {}, 0.90, TODAY)
    assert r.range.status == "not_reliable"
    assert r.range.backtest_origins == 12 and r.range.backtest_inside < 9
    assert r.range.lower is None and r.range.upper is None


def test_readiness_flips_when_periods_reached():
    r = forecast_series(COUNT, quarters([10] * 14), {}, 0.90, TODAY)  # 13 complete
    assert r.range.status == "not_ready" and r.range.lower is None
    assert (r.readiness.periods_have, r.readiness.periods_needed) == (13, 14)
    assert r.readiness.status == "not_ready"
    assert r.readiness.earliest_ready == date(2027, 1, 1)  # once 2026-Q4 is complete
    r = forecast_series(COUNT, quarters([10] * 15), {}, 0.90, TODAY)  # 14 complete
    assert r.range.status == "ok" and r.readiness.status == "ready"
    assert r.readiness.earliest_ready is None


def test_insufficient_data_under_ten_events_in_window():
    r = forecast_series(COUNT, quarters([1] * 21), {}, 0.90, TODAY)
    assert r.range.status == "insufficient_data" and r.range.window_events == 8
    assert r.range.lower is None


def test_share_range_ours_only_always_present():
    r = forecast_series(SHARE, quarters([3] * 9, trials=[10] * 9), {}, 0.90, TODAY)
    assert r.range.status == "ok"
    assert (r.range.lower, r.range.upper) == pytest.approx(beta_interval(24, 80, 0.90))
    assert r.range.lower_with_prior is None and r.range.backtest_origins is None
    assert "no approved industry prior" in r.range.note


def _prior(**kw):
    base = dict(prior_id="p1", applies_to="test_share", value_low=0.30, value_high=0.30,
                published_date=date(2025, 6, 1), approved=True)
    base.update(kw)
    return Prior(**base)


def test_prior_weight_capped_at_quarter_of_own_trials():
    r = forecast_series(SHARE, quarters([3] * 9, trials=[10] * 9), {"p1": _prior()},
                        0.90, TODAY)
    # 80 own trials: the prior counts as 20 reports at its midpoint 0.30.
    expected = beta_interval(24, 80, 0.90, prior_a=20 * 0.30, prior_b=20 * 0.70)
    assert (r.range.lower_with_prior, r.range.upper_with_prior) == pytest.approx(expected)
    assert r.range.prior_id == "p1"
    assert (r.range.lower, r.range.upper) == pytest.approx(beta_interval(24, 80, 0.90))


@pytest.mark.parametrize("prior,why", [
    (None, "no approved industry prior"),
    (_prior(approved=False), "not approved"),
    (_prior(published_date=date(2023, 1, 1)), "older than 3 years"),
    (_prior(applies_to="another_series"), "no approved industry prior"),
])
def test_prior_missing_or_stale_is_not_used(prior, why):
    priors = {} if prior is None else {prior.prior_id: prior}
    r = forecast_series(SHARE, quarters([3] * 9, trials=[10] * 9), priors, 0.90, TODAY)
    assert r.range.lower_with_prior is None and r.range.prior_id is None
    assert why in r.range.note
    assert r.range.lower is not None


def test_prior_tie_break_is_deterministic():
    # Same publication date: the lower prior_id wins, whatever the dict order.
    a = _prior(prior_id="b_prior", value_low=0.5, value_high=0.5)
    b = _prior(prior_id="a_prior", value_low=0.2, value_high=0.2)
    for priors in ({"b_prior": a, "a_prior": b}, {"a_prior": b, "b_prior": a}):
        r = forecast_series(SHARE, quarters([3] * 9, trials=[10] * 9), priors, 0.90, TODAY)
        assert r.range.prior_id == "a_prior"
    newer = _prior(prior_id="z_prior", published_date=date(2026, 1, 1))
    r = forecast_series(SHARE, quarters([3] * 9, trials=[10] * 9),
                        {"a_prior": b, "z_prior": newer}, 0.90, TODAY)
    assert r.range.prior_id == "z_prior"


def test_validate_priors_allows_one_approved_prior_per_blending_series():
    one = {"p1": _prior(), "p2": _prior(prior_id="p2", approved=False),
           "p3": _prior(prior_id="p3", applies_to="other")}
    validate_priors(one, blending={"test_share"})
    two = {"p1": _prior(), "p2": _prior(prior_id="p2")}
    with pytest.raises(PriorsInvalid, match="test_share.*p1, p2"):
        validate_priors(two, blending={"test_share"})


def test_reference_only_series_may_have_several_approved_rows():
    # code_fix_outlook only shows its industry figures beside ours: several approved is fine
    refs = {p: _prior(prior_id=p, applies_to="code_fix_outlook", value_low=252,
                      value_high=307) for p in ("veracode_a", "veracode_b")}
    blending = {s.series_id for s in (COUNT, SHARE, HITS, WEEKLY) if s.kind == "share"}
    validate_priors(refs, blending)
    # a share series still blends, so two approved there are refused
    shares = {p: _prior(prior_id=p, applies_to="test_share") for p in ("s1", "s2")}
    with pytest.raises(PriorsInvalid, match="test_share"):
        validate_priors(shares, blending)


def test_hit_probability_uses_kev_rate_and_current_share():
    # value = additions matching our open CVEs, trials = all additions.
    r = forecast_series(HITS, quarters([1] * 21, trials=[70] * 21), {}, 0.90, TODAY)
    assert r.range.status == "ok"
    assert (r.range.lower, r.range.upper) == pytest.approx(prob_any_hit(560, 8, 8, 560, 0.90))
    assert r.range.window_events == 8
    assert (r.range.backtest_inside, r.range.backtest_origins) == (12, 12)


def test_hit_probability_inherits_the_additions_forecast_status():
    # The additions (trials) jump tenfold: their own forecast isn't reliable, so neither is
    # the chance one of them hits us.
    trials = [10] * 8 + [100] * 12 + [0]
    r = forecast_series(HITS, quarters([1] * 21, trials=trials), {}, 0.90, TODAY)
    assert r.range.status == "not_reliable"
    assert r.range.lower is None and r.range.upper is None
    k, n = r.range.backtest_inside, r.range.backtest_origins
    assert n == 12 and k < 9
    assert f"not reliable yet ({k} of {n}" in r.range.note
    assert r.backtests == []  # the additions' own series stores them


def test_readiness_only_weekly_has_no_range():
    periods = [Period(add_grain(date(2026, 11, 23), "week", i), 0, None, i == 2)
               for i in range(3)]
    r = forecast_series(WEEKLY, periods, {}, 0.90, TODAY)
    assert r.range is None and r.backtests == []
    assert (r.readiness.periods_have, r.readiness.periods_needed) == (2, 34)
    # Last complete week starts 2026-11-30; ready once the 34th complete week has ended.
    assert r.readiness.earliest_ready == date(2027, 7, 19)


def test_readiness_counts_from_a_first_partial_period():
    # Only the current (partial) week so far: ready once 34 complete weeks follow its start.
    r = forecast_series(WEEKLY, [Period(date(2026, 12, 7), 0, None, True)], {}, 0.90, TODAY)
    assert r.readiness.periods_have == 0
    assert r.readiness.earliest_ready == date(2027, 8, 2)


def test_no_history_is_not_ready():
    r = forecast_series(COUNT, [], {}, 0.90, TODAY)
    assert r.range.status == "not_ready" and r.readiness.periods_have == 0
    assert r.readiness.earliest_ready is None
