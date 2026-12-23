"""Builds Superset's application-wide rate limit (Flask-Limiter's RATELIMIT_APPLICATION). Kept
free of Superset imports so it can be tested on its own."""

import re
from typing import Callable

SETTING = "SUPERSET_CHART_DATA_RATE_LIMIT"
DEFAULT = "200 per second"
MAX_COUNT = 10000
_LIMIT = re.compile(r"([0-9]+) per (second|minute|hour)")
_CHART_DATA = re.compile(r"/api/v1/chart/(data(/[^/]+)?/?|[0-9]+/data/?)")


def parse_rate_limit(raw: str | None) -> str:
    """'<count> per second|minute|hour', count 1 to MAX_COUNT; empty is DEFAULT."""
    value = " ".join((raw or "").split()).lower()
    if not value:
        return DEFAULT
    match = _LIMIT.fullmatch(value)
    if not match or not 1 <= int(match.group(1)) <= MAX_COUNT:
        raise ValueError(
            f"{SETTING} must be '<1 to {MAX_COUNT}> per second|minute|hour' (got {raw!r})")
    return value


def is_chart_data_request(path: str, authenticated: bool) -> bool:
    return authenticated and bool(_CHART_DATA.fullmatch(path))


def build_application_limit(
        default_limit: str, raw: str | None,
        request_info: Callable[[], tuple[str, bool]]) -> Callable[[], str]:
    """A callable Flask-Limiter evaluates per request: the chart-data limit for a signed-in
    user's chart-data request (a dashboard fires one per chart at once); Superset's default for
    everything else. A different limit string is a separate counter in Flask-Limiter."""
    chart_data_limit = parse_rate_limit(raw)

    def limit() -> str:
        path, authenticated = request_info()
        return chart_data_limit if is_chart_data_request(path, authenticated) else default_limit

    return limit
