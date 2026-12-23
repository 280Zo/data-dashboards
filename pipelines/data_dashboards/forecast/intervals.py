"""Exact intervals for counts, shares and hit probabilities.

Counts: a Poisson rate with a Jeffreys-style Gamma(0.5, 0) prior; after `periods` periods
holding `total` events the rate is Gamma(total + 0.5, periods) and the next period's count is
negative binomial with r = total + 0.5, p = periods / (periods + 1). Shares: Beta with
Jeffreys (0.5, 0.5) added. Every interval is equal-tailed at `level`.
"""

import math


def _check_level(level: float) -> None:
    if not 0 < level < 1:
        raise ValueError("level must be between 0 and 1 (exclusive)")


def _check_counts(total: int, periods: int) -> None:
    if total < 0:
        raise ValueError("total must not be negative")
    if periods < 1:
        raise ValueError("periods must be at least 1")


def _nb_params(total: int, periods: int) -> tuple[float, float]:
    return total + 0.5, periods / (periods + 1)


def _nb_quantiles(r: float, p: float, targets: list[float]) -> list[int]:
    """Smallest k whose CDF reaches each target (targets ascending)."""
    log_p, log_q = math.log(p), math.log1p(-p)
    out, cdf, k, i = [], 0.0, 0, 0
    while i < len(targets):
        cdf += math.exp(math.lgamma(k + r) - math.lgamma(r) - math.lgamma(k + 1)
                        + r * log_p + k * log_q)
        while i < len(targets) and cdf >= targets[i] - 1e-12:
            out.append(k)
            i += 1
        k += 1
    return out


def poisson_gamma_interval(total: int, periods: int, level: float) -> tuple[int, int]:
    """Equal-tailed predictive interval for the next period's count."""
    _check_counts(total, periods)
    _check_level(level)
    r, p = _nb_params(total, periods)
    tail = (1 - level) / 2
    lo, hi = _nb_quantiles(r, p, [tail, 1 - tail])
    return lo, hi


def poisson_gamma_pgf(total: int, periods: int, s: float) -> float:
    """Probability generating function of the next period's count, at s in [0, 1]."""
    _check_counts(total, periods)
    if not 0 <= s <= 1:
        raise ValueError("s must be between 0 and 1")
    r, p = _nb_params(total, periods)
    return (p / (1 - (1 - p) * s)) ** r


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta (modified Lentz)."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1, a - 1
    c, d = 1.0, 1 - qab * x / qap
    d = 1 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 1000):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1 + aa * d
        d = 1 / (d if abs(d) > tiny else tiny)
        c = 1 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1 + aa * d
        d = 1 / (d if abs(d) > tiny else tiny)
        c = 1 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1) < 1e-14:
            break
    return h


def _beta_cdf(a: float, b: float, x: float) -> float:
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                     + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1) / (a + b + 2):
        return front * _betacf(a, b, x) / a
    return 1 - front * _betacf(b, a, 1 - x) / b


def _beta_quantile(a: float, b: float, target: float) -> float:
    lo, hi = 0.0, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if _beta_cdf(a, b, mid) < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def beta_interval(successes: int, trials: int, level: float,
                  prior_a: float = 0.0, prior_b: float = 0.0) -> tuple[float, float]:
    """Equal-tailed interval for a share: Beta(successes + 0.5 + prior_a,
    trials - successes + 0.5 + prior_b)."""
    _check_level(level)
    if successes < 0 or trials < successes:
        raise ValueError("need 0 <= successes <= trials")
    if prior_a < 0 or prior_b < 0:
        raise ValueError("prior weights must not be negative")
    a, b = successes + 0.5 + prior_a, trials - successes + 0.5 + prior_b
    tail = (1 - level) / 2
    return _beta_quantile(a, b, tail), _beta_quantile(a, b, 1 - tail)


def prob_any_hit(catalog_total: int, periods: int, matches: int, additions: int,
                 level: float) -> tuple[float, float]:
    """Chance at least one new catalog entry next period hits us: the next period's
    additions follow the Poisson–Gamma predictive (catalog_total over periods); each hits with
    share p, Beta over matches of additions. P(any | p) = 1 - G(1 - p), evaluated at p's
    interval bounds."""
    if matches < 0 or additions < matches:
        raise ValueError("need 0 <= matches <= additions")
    p_lo, p_hi = beta_interval(matches, additions, level)
    return (1 - poisson_gamma_pgf(catalog_total, periods, 1 - p_lo),
            1 - poisson_gamma_pgf(catalog_total, periods, 1 - p_hi))


def coverage_too_low(k: int, n: int, level: float, alpha: float = 0.05) -> bool:
    """Whether k of n past intervals holding the actual is clearly too few for intervals at
    `level`: one-sided exact binomial P(X <= k | n, level) < alpha. Too many is never
    flagged."""
    _check_level(level)
    if k < 0 or n < k:
        raise ValueError("need 0 <= k <= n")
    if n == 0:
        return False
    tail = sum(math.comb(n, i) * level ** i * (1 - level) ** (n - i) for i in range(k + 1))
    return tail < alpha
