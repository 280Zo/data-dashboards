"""HTTP client for source APIs: rate limited, retries 429/5xx with backoff, counts what it does."""

import email.utils
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass

import requests

from .ratelimit import TokenBucket

log = logging.getLogger(__name__)

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


@dataclass
class RequestStats:
    requests: int = 0
    retries: int = 0
    http_429: int = 0
    http_errors: int = 0


class ApiError(RuntimeError):
    def __init__(self, status: int, url: str, detail: str | None = None,
                 title: str | None = None) -> None:
        super().__init__(f"HTTP {status} from {url}")
        self.status = status
        self.url = url
        # The API's own explanation from the response body (never request headers).
        self.detail = detail
        self.title = title


def _error_field(resp: requests.Response, keys: tuple[str, ...], limit: int) -> str | None:
    try:
        body = resp.json()
    except ValueError:
        return None
    errors = body.get("errors") if isinstance(body, dict) else None
    if not isinstance(errors, list):
        return None
    for err in errors:
        if isinstance(err, dict):
            text = next((err[k] for k in keys if err.get(k)), None)
            if isinstance(text, str) and text:
                return text[:limit]
    return None


def error_detail(resp: requests.Response, limit: int = 500) -> str | None:
    """First `errors[].detail` (JSON:API) or `errors[].message` from a JSON error body."""
    return _error_field(resp, ("detail", "message"), limit)


def error_title(resp: requests.Response, limit: int = 200) -> str | None:
    """First `errors[].title` (JSON:API) from a JSON error body."""
    return _error_field(resp, ("title",), limit)


def parse_retry_after(value: str | None, now: float | None = None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    current = time.time() if now is None else now
    return max(0.0, when.timestamp() - current)


class ApiClient:
    def __init__(
        self,
        bucket: TokenBucket,
        session: requests.Session | None = None,
        max_retries: int = 6,
        base_backoff: float = 2.0,
        max_backoff: float = 300.0,
        timeout: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
        max_429_wait: float = 1800.0,
        passthrough: frozenset[int] = frozenset(),
    ) -> None:
        self.bucket = bucket
        # Error statuses returned to the caller instead of raised, for APIs whose error bodies
        # need reading (429 and 5xx are always retried first).
        self.passthrough = passthrough - RETRY_STATUSES
        self.session = session or requests.Session()
        self.max_retries = max_retries
        # 429 means "slow down", not "broken": keep waiting up to this many seconds per request.
        self.max_429_wait = max_429_wait
        self.base_backoff = base_backoff
        self.max_backoff = max_backoff
        self.timeout = timeout
        self._sleep = sleep
        self.stats = RequestStats()

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(retry_after, self.max_backoff)
        delay = min(self.max_backoff, self.base_backoff * (2**attempt))
        return delay * (0.5 + random.random() / 2)

    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        kwargs.setdefault("timeout", self.timeout)
        attempt = 0
        throttles = 0
        waited_429 = 0.0
        while True:
            self.bucket.acquire()
            self.stats.requests += 1
            try:
                resp = self.session.request(method, url, **kwargs)
            except (requests.ConnectionError, requests.Timeout) as exc:
                if attempt >= self.max_retries:
                    raise
                self.stats.retries += 1
                delay = self._backoff(attempt, None)
                attempt += 1
                log.warning("%s on %s; retrying in %.1fs", type(exc).__name__, url, delay)
                self._sleep(delay)
                continue
            retry_after = parse_retry_after(resp.headers.get("Retry-After"))
            if resp.status_code == 429:
                self.stats.http_429 += 1
                delay = self._backoff(throttles, retry_after)
                if waited_429 + delay <= self.max_429_wait:
                    throttles += 1
                    waited_429 += delay
                    self.stats.retries += 1
                    log.warning("HTTP 429 from %s; waiting %.1fs", url, delay)
                    self._sleep(delay)
                    continue
            elif resp.status_code in RETRY_STATUSES and attempt < self.max_retries:
                self.stats.retries += 1
                delay = self._backoff(attempt, retry_after)
                attempt += 1
                log.warning("HTTP %s from %s; retrying in %.1fs", resp.status_code, url, delay)
                self._sleep(delay)
                continue
            if resp.status_code in self.passthrough:
                return resp
            if resp.status_code >= 400:
                self.stats.http_errors += 1
                raise ApiError(resp.status_code, url, error_detail(resp), error_title(resp))
            return resp

    def get(self, url: str, **kwargs) -> requests.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs) -> requests.Response:
        return self.request("POST", url, **kwargs)


class RedactingFilter(logging.Filter):
    """Masks known secret values in log records before any handler sees them.

    `secrets` is a list, or a callable returning one (for values such as access tokens that
    are only known later)."""

    def __init__(self, secrets: list[str] | Callable[[], list], key: str | None = None) -> None:
        super().__init__()
        self._secrets = secrets
        self.key = key

    def _values(self) -> list[str]:
        values = self._secrets() if callable(self._secrets) else self._secrets
        return [s for s in values if isinstance(s, str) and len(s) >= 4]

    def redact(self, text: str) -> str:
        for s in self._values():
            text = text.replace(s, "[REDACTED]")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self.redact(record.getMessage())
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self.redact(record.exc_text)
        return True


def install_redaction(logger_names: list[str], secrets: list[str] | Callable[[], list],
                      key: str) -> None:
    """Put one RedactingFilter per `key` on each named logger, replacing an earlier one (a
    filter on a logger only sees that logger's own records, so each logger needs its own)."""
    for name in logger_names:
        logger = logging.getLogger(name)
        for old in [f for f in logger.filters
                    if isinstance(f, RedactingFilter) and f.key == key]:
            logger.removeFilter(old)
        logger.addFilter(RedactingFilter(secrets, key=key))
