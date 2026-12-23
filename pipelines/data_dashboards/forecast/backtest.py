"""Rolling-origin backtest: each past period predicted from the `window` periods before it."""

from typing import NamedTuple

from .intervals import poisson_gamma_interval


class BacktestRow(NamedTuple):
    origin_index: int  # index of the predicted period in `values`
    actual: int
    lower: int
    upper: int
    inside: bool


def rolling_backtest(values: list[int], window: int, level: float) -> list[BacktestRow]:
    """One period ahead, for every period with `window` periods before it."""
    rows = []
    for i in range(window, len(values)):
        lower, upper = poisson_gamma_interval(sum(values[i - window:i]), window, level)
        rows.append(BacktestRow(i, values[i], lower, upper, lower <= values[i] <= upper))
    return rows
