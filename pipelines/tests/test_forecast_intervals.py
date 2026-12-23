import pytest

from data_dashboards.forecast.intervals import (
    beta_interval,
    coverage_too_low,
    poisson_gamma_interval,
    poisson_gamma_pgf,
    prob_any_hit,
)


def test_poisson_gamma_wider_than_plain_poisson():
    lo, hi = poisson_gamma_interval(80, 8, 0.80)  # mean about 10.06
    assert lo <= 6 and hi >= 14  # plain Poisson(10) 80% is (6, 14)


def test_poisson_gamma_zero_history_is_finite():
    lo, hi = poisson_gamma_interval(0, 8, 0.90)
    assert lo == 0 and 0 <= hi <= 2


def test_poisson_gamma_bounds_are_ordered_and_grow_with_level():
    lo80, hi80 = poisson_gamma_interval(120, 8, 0.80)
    lo95, hi95 = poisson_gamma_interval(120, 8, 0.95)
    assert lo95 <= lo80 <= hi80 <= hi95


def test_pgf_at_one_is_one_and_at_zero_is_p0():
    assert abs(poisson_gamma_pgf(80, 8, 1.0) - 1.0) < 1e-12
    assert 0 < poisson_gamma_pgf(80, 8, 0.0) < 1e-3


def test_beta_interval_contains_share_and_prior_pulls_toward_prior():
    lo, hi = beta_interval(30, 100, 0.80)
    assert lo < 0.30 < hi
    lo_p, hi_p = beta_interval(30, 100, 0.80, prior_a=10, prior_b=10)
    assert lo_p > lo


def test_beta_interval_extremes_stay_inside_zero_one():
    lo, hi = beta_interval(0, 50, 0.90)
    assert lo == pytest.approx(0, abs=1e-4) and 0 < hi < 0.1
    lo, hi = beta_interval(50, 50, 0.90)
    assert 0.9 < lo < 1 and hi == pytest.approx(1, abs=1e-4)


def test_prob_any_hit_bounded_and_monotone_in_matches():
    a = prob_any_hit(600, 8, 2, 600, 0.90)
    b = prob_any_hit(600, 8, 10, 600, 0.90)
    assert 0 < a[0] < a[1] < 1 and b[0] > a[0]


def test_coverage_too_low_binomial():
    assert coverage_too_low(8, 12, 0.90) is True  # P(X <= 8) about 0.026
    assert coverage_too_low(9, 12, 0.90) is False  # P(X <= 9) about 0.111
    assert coverage_too_low(12, 12, 0.90) is False  # high coverage is never flagged
    assert coverage_too_low(0, 0, 0.90) is False


@pytest.mark.parametrize("call", [
    lambda: poisson_gamma_interval(-1, 8, 0.9),
    lambda: poisson_gamma_interval(10, 0, 0.9),
    lambda: poisson_gamma_interval(10, 8, 1.0),
    lambda: beta_interval(5, 4, 0.9),
    lambda: prob_any_hit(10, 8, 11, 10, 0.9),
    lambda: coverage_too_low(5, 4, 0.9),
])
def test_bad_arguments_raise(call):
    with pytest.raises(ValueError):
        call()
