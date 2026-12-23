"""Read-only GitHub client: authenticates as a GitHub App installation, paces on GitHub's
`x-ratelimit-*` headers, follows Link pagination on the pinned API host.

Authentication follows GitHub's "Authenticating as a GitHub App installation": a JWT signed
with the app's private key (RS256, valid at most 10 minutes, `iat` 60 s in the past) is
exchanged for an installation token that lasts an hour.
"""

import base64
import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

import requests
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from ...framework.http import (
    ApiClient,
    ApiError,
    RequestStats,
    install_redaction,
    parse_retry_after,
)
from ...framework.ratelimit import TokenBucket

log = logging.getLogger(__name__)

DEFAULT_API_URL = "https://api.github.com"
API_VERSION = "2026-03-10"
ACCEPT = "application/vnd.github+json"
# GitHub: set iat 60 s in the past against clock drift; exp at most 10 minutes ahead.
JWT_BACKDATE_SECONDS = 60
JWT_LIFETIME_SECONDS = 540
# Installation tokens last an hour; get a new one this long before it expires.
TOKEN_MARGIN_SECONDS = 300
DEFAULT_TOKEN_LIFETIME = 3600
PAGE_SIZE = 100
# Design §11: stop at 10% of a budget left. Every install using the app shares the budget.
RESERVE_FRACTION = 0.10
# Well under GitHub's secondary limit of 900 REST points a minute.
REQUESTS_PER_SECOND = 10.0
# GitHub's advice for a secondary limit that names no wait: at least a minute, then longer
# (60, 120, 240 s); a request that hits it more often than that in a row gives up.
SECONDARY_WAIT_SECONDS = 60.0
MAX_SECONDARY_WAITS = 3
# Longest total wait for one request: a whole primary-limit hour, plus margin.
MAX_RATE_LIMIT_WAIT = 3900.0
RESET_MARGIN_SECONDS = 1.0
# A GraphQL timeout (502/504) isn't asked again: the caller asks for less. Other server errors
# and dropped connections are retried this many times by graphql() itself.
GRAPHQL_RETRIES = 3
# 4xx answers are read here (GitHub's message is top-level, not in `errors[]`); 429 is a wait.
_READ_HERE = frozenset(range(400, 500)) - {429}
# Loggers whose lines could carry the installation token or the app JWT.
REDACTED_LOGGERS = [
    "data_dashboards.sources.github.client",
    "data_dashboards.sources.github.sizing",
    "data_dashboards.framework.http",
    "urllib3.connectionpool",
]

APP_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
INSTALLATION_ID_PATTERN = re.compile(r"^[0-9]{1,20}$")
_TIMEOUT_TEXT = re.compile(r"timeout|timed out|in time", re.IGNORECASE)
_RATE_LIMIT_TEXT = re.compile(r"rate limit", re.IGNORECASE)
_DENIED_TEXT = re.compile(r"not accessible by integration|forbidden|permission", re.IGNORECASE)


class NotEntitled(ApiError):
    """A 403 that isn't a rate limit: the app lacks a permission or isn't installed there."""

    error_class = "not_entitled"


class RateLimited(RuntimeError):
    """A rate limit that would need more than MAX_RATE_LIMIT_WAIT of waiting."""

    error_class = "rate_limited"


class RequestCapReached(RuntimeError):
    """The client has sent its `max_requests`, retries and token requests included."""

    error_class = "request_cap"


class BudgetReserved(RuntimeError):
    """The last answer left 10% or less of this budget; requests stop until it resets."""

    error_class = "rate_limited"

    def __init__(self, resource: str, reset: float) -> None:
        super().__init__(f"GitHub {resource} budget at its 10% reserve until {reset:.0f}")
        self.resource = resource
        self.reset = reset


class UnsafeNextLink(RuntimeError):
    """A pagination link pointed somewhere other than the configured API host."""


class GraphQLError(RuntimeError):
    """`errors` in a GraphQL response. Any data in the same response is discarded."""

    def __init__(self, errors: list) -> None:
        self.errors = errors if isinstance(errors, list) else [errors]
        messages = [str(e.get("message", ""))[:300] if isinstance(e, dict) else str(e)[:300]
                    for e in self.errors]
        self.types = [str(e.get("type")) for e in self.errors
                      if isinstance(e, dict) and e.get("type")]
        super().__init__("GraphQL errors: " + "; ".join(m for m in messages[:3] if m))
        self.rate_limited = "RATE_LIMITED" in self.types
        self.not_entitled = "FORBIDDEN" in self.types or any(
            _DENIED_TEXT.search(m) for m in messages)
        self.error_class = "not_entitled" if self.not_entitled else "graphql_error"


class GraphQLTimeout(GraphQLError):
    """GitHub stopped the query at its ~10-second limit: ask for less."""


def graphql_error(errors: list) -> GraphQLError:
    messages = [str(e.get("message", "")) if isinstance(e, dict) else str(e)
                for e in (errors if isinstance(errors, list) else [errors])]
    if any(_TIMEOUT_TEXT.search(m) for m in messages):
        return GraphQLTimeout(errors)
    return GraphQLError(errors)


@dataclass
class RateLimit:
    resource: str
    limit: int
    remaining: int
    reset: float


def read_rate_limit(headers) -> RateLimit | None:
    try:
        limit = int(headers["x-ratelimit-limit"])
        remaining = int(headers["x-ratelimit-remaining"])
        reset = float(headers["x-ratelimit-reset"])
    except (KeyError, TypeError, ValueError):
        return None
    return RateLimit(headers.get("x-ratelimit-resource") or "core", limit, remaining, reset)


def _message(resp: requests.Response) -> str | None:
    try:
        body = resp.json()
    except ValueError:
        return None
    text = body.get("message") if isinstance(body, dict) else None
    return text[:500] if isinstance(text, str) and text else None


def rate_limit_wait(resp: requests.Response, now: float) -> tuple[float, bool] | None:
    """(seconds to wait before asking again, whether it's an unnamed secondary-limit wait), or
    None when the answer isn't a rate limit. GitHub: honor `retry-after`; with
    `x-ratelimit-remaining: 0` wait for `x-ratelimit-reset` (up to an hour); a secondary limit
    that names neither means at least a minute, growing on each repeat."""
    if resp.status_code not in (403, 429):
        return None
    retry_after = parse_retry_after(resp.headers.get("retry-after"), now)
    if retry_after is not None:
        return retry_after, False
    if resp.headers.get("x-ratelimit-remaining") == "0":
        try:
            reset = float(resp.headers["x-ratelimit-reset"])
        except (KeyError, TypeError, ValueError):
            return SECONDARY_WAIT_SECONDS, True
        return max(0.0, reset - now) + RESET_MARGIN_SECONDS, False
    if resp.status_code == 429 or _RATE_LIMIT_TEXT.search(_message(resp) or ""):
        return SECONDARY_WAIT_SECONDS, True
    return None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def load_app_key(private_key_pem: bytes) -> rsa.RSAPrivateKey:
    try:
        key = serialization.load_pem_private_key(private_key_pem, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        # The parser's message could quote the key; say only what failed.
        raise ValueError("the GitHub App private key could not be read") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("the GitHub App private key must be an RSA key")
    return key


def _sign_jwt(app_id: str, key: rsa.RSAPrivateKey, now: float) -> str:
    compact = {"separators": (",", ":")}
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, **compact).encode())
    payload = _b64url(json.dumps({"iat": int(now) - JWT_BACKDATE_SECONDS,
                                  "exp": int(now) + JWT_LIFETIME_SECONDS,
                                  "iss": app_id}, **compact).encode())
    signature = key.sign(f"{header}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64url(signature)}"


def app_jwt(app_id: str, private_key_pem: bytes, now: float) -> str:
    """The app's own JWT (RS256, base64url without padding), for getting installation tokens."""
    return _sign_jwt(app_id, load_app_key(private_key_pem), now)


class _PacedSession:
    """Sits between an ApiClient and the network: notes each answer's budget headers, and waits
    out GitHub's rate limits and asks again, so the ApiClient sees only the final answer."""

    def __init__(self, owner: "GitHubClient", session: requests.Session, record: bool) -> None:
        self._owner = owner
        self._session = session
        self._record = record
        self.stats = RequestStats()

    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        waited = 0.0
        secondary = 0
        while True:
            self._owner._count_send()
            resp = self._session.request(method, url, **kwargs)
            if self._record:
                self._owner._note_limits(resp)
            wait = rate_limit_wait(resp, self._owner._clock())
            if wait is None:
                return resp
            delay, unnamed = wait
            if resp.status_code == 429:
                self.stats.http_429 += 1
            if unnamed:
                if secondary >= MAX_SECONDARY_WAITS:
                    self.stats.http_errors += 1
                    raise RateLimited(f"GitHub secondary rate limit {secondary + 1} times in a row")
                delay *= 2 ** secondary
                secondary += 1
            else:
                secondary = 0
            if waited + delay > MAX_RATE_LIMIT_WAIT:
                self.stats.http_errors += 1
                raise RateLimited(f"GitHub rate limit would need {waited + delay:.0f}s of waiting")
            waited += delay
            self.stats.retries += 1
            self.stats.requests += 1
            log.warning("GitHub rate limit (HTTP %s); waiting %.1fs", resp.status_code, delay)
            self._owner._sleep(delay)


class GitHubClient:
    def __init__(
        self,
        app_id: str,
        installation_id: str,
        private_key_pem: bytes,
        api_url: str = DEFAULT_API_URL,
        rate_per_second: float = REQUESTS_PER_SECOND,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        max_requests: int | None = None,
    ) -> None:
        parts = urlsplit(api_url)
        if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment:
            raise ValueError("GitHub API URL must be an https URL")
        if not APP_ID_PATTERN.fullmatch(app_id or ""):
            raise ValueError("GitHub App ID must be the app's ID or client ID")
        if not INSTALLATION_ID_PATTERN.fullmatch(installation_id or ""):
            raise ValueError("GitHub installation ID must be a number")
        self.api_url = api_url.rstrip("/")
        self._origin = (parts.scheme, parts.netloc)
        self._base_path = urlsplit(self.api_url).path
        self._app_id = app_id
        self._installation_id = installation_id
        self._key = load_app_key(private_key_pem)
        self._clock = clock
        self._sleep = sleep
        self._token: str | None = None
        self._token_refresh_at = 0.0
        self._jwt: str | None = None
        self._limits: dict[str, RateLimit] = {}
        # Every request sent counts: retries, rate-limit re-sends and token requests too.
        self.max_requests = max_requests
        self._sent = 0
        install_redaction(REDACTED_LOGGERS, self._secret_values, key="github")

        session = session or requests.Session()
        bucket = TokenBucket(rate_per_second)
        self._paced = [_PacedSession(self, session, record=True),
                       _PacedSession(self, session, record=True),
                       _PacedSession(self, session, record=False)]
        self.api = ApiClient(bucket, session=self._paced[0], sleep=sleep, passthrough=_READ_HERE)
        # No retries here: graphql() retries itself, except timeouts.
        self.graphql_api = ApiClient(bucket, session=self._paced[1], sleep=sleep,
                                     passthrough=_READ_HERE, max_retries=0)
        # Token requests count against the app's own budget, so their headers aren't kept.
        self.token_api = ApiClient(bucket, session=self._paced[2], sleep=sleep,
                                   passthrough=_READ_HERE)

    def _secret_values(self) -> list:
        return [self._token, self._jwt]

    @property
    def sent(self) -> int:
        """Requests that actually went out. stats().requests can be one higher: ApiClient
        counts an attempt before the cap refuses it."""
        return self._sent

    def _count_send(self) -> None:
        if self.max_requests is not None and self._sent >= self.max_requests:
            raise RequestCapReached(f"sent {self._sent} GitHub requests, the limit")
        self._sent += 1

    def stats(self) -> RequestStats:
        parts = [c.stats for c in (self.api, self.graphql_api, self.token_api)]
        parts += [p.stats for p in self._paced]
        return RequestStats(
            requests=sum(p.requests for p in parts),
            retries=sum(p.retries for p in parts),
            http_429=sum(p.http_429 for p in parts),
            http_errors=sum(p.http_errors for p in parts),
        )

    def rate_limits(self) -> dict[str, RateLimit]:
        """The last budget headers seen per resource (core, graphql, search, ...)."""
        return dict(self._limits)

    def _note_limits(self, resp: requests.Response) -> None:
        seen = read_rate_limit(resp.headers)
        if seen is not None:
            self._limits[seen.resource] = seen

    def _check_reserve(self, resource: str) -> None:
        seen = self._limits.get(resource)
        if (seen and seen.limit > 0 and seen.remaining <= seen.limit * RESERVE_FRACTION
                and self._clock() < seen.reset):
            raise BudgetReserved(resource, seen.reset)

    def _headers(self, bearer: str) -> dict:
        return {"Accept": ACCEPT, "X-GitHub-Api-Version": API_VERSION,
                "Authorization": f"Bearer {bearer}"}

    def _installation_token(self) -> str:
        if self._token and self._clock() < self._token_refresh_at:
            return self._token
        now = self._clock()
        self._jwt = _sign_jwt(self._app_id, self._key, now)
        url = f"{self.api_url}/app/installations/{self._installation_id}/access_tokens"
        resp = self.token_api.post(url, headers=self._headers(self._jwt), allow_redirects=False)
        self._raise_for_status(self.token_api, resp, url)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        token = body.get("token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise RuntimeError("GitHub token response had no token")
        try:
            expires = datetime.fromisoformat(
                str(body.get("expires_at")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            expires = now + DEFAULT_TOKEN_LIFETIME
        self._token = token
        self._token_refresh_at = expires - TOKEN_MARGIN_SECONDS
        return token

    def _invalidate_token(self) -> None:
        self._token = None
        self._token_refresh_at = 0.0

    def _raise_for_status(self, api: ApiClient, resp: requests.Response, url: str) -> None:
        if resp.status_code < 300:
            return
        api.stats.http_errors += 1
        error = NotEntitled if resp.status_code == 403 else ApiError
        raise error(resp.status_code, url, _message(resp))

    def _resource(self, url: str) -> str:
        path = urlsplit(url).path[len(self._base_path):]
        if path == "/graphql":
            return "graphql"
        if path.startswith("/search/"):
            return "search"
        return "core"

    def _send(self, api: ApiClient, method: str, url: str, **kwargs) -> requests.Response:
        refreshed = False
        resource = self._resource(url)
        while True:
            self._check_reserve(resource)
            token = self._installation_token()
            # Never follow a redirect: the token must not go anywhere else.
            resp = api.request(method, url, headers=self._headers(token), allow_redirects=False,
                               **kwargs)
            if resp.status_code == 401 and not refreshed:
                refreshed = True
                self._invalidate_token()
                continue
            self._raise_for_status(api, resp, url)
            return resp

    def _url(self, path: str) -> str:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("GitHub API path must start with a single '/'")
        return self.api_url + path

    def _check_next(self, url: str) -> str:
        parts = urlsplit(url)
        if (parts.scheme, parts.netloc) != self._origin or not parts.path.startswith(
                self._base_path):
            raise UnsafeNextLink("pagination link left the configured API host")
        return url

    def get(self, path: str, params: dict | None = None) -> requests.Response:
        return self._send(self.api, "GET", self._url(path), params=params)

    def paginate(self, path: str, params: dict | None = None,
                 before_page: Callable[[], None] | None = None) -> Iterator[dict]:
        """Every record of a REST listing, following Link rel="next". A search answer's `items`
        are the records. `before_page` runs before each request after the first (only when
        there is a next page); it may raise to stop the listing there."""
        url: str | None = self._url(path)
        query: dict | None = {"per_page": PAGE_SIZE, **(params or {})}
        first = True
        while url:
            if not first and before_page is not None:
                before_page()
            first = False
            resp = self._send(self.api, "GET", url, params=query)
            body = resp.json()
            if isinstance(body, list):
                yield from body
            elif isinstance(body, dict) and isinstance(body.get("items"), list):
                yield from body["items"]
            else:
                yield body
            next_url = (resp.links.get("next") or {}).get("url")
            url = self._check_next(next_url) if next_url else None
            query = None

    def _retry_graphql(self, attempt: int, what: str) -> None:
        delay = self.graphql_api._backoff(attempt - 1, None)
        self.graphql_api.stats.retries += 1
        log.warning("%s from GitHub GraphQL; retrying in %.1fs", what, delay)
        self._sleep(delay)

    def graphql(self, query: str, variables: dict | None = None) -> dict:
        # github.com only for now: GitHub Enterprise Server serves GraphQL at /api/graphql, not
        # under its REST base /api/v3.
        url = self.api_url + "/graphql"
        waited = 0.0
        failures = 0
        secondary = 0
        while True:
            try:
                resp = self._send(self.graphql_api, "POST", url,
                                  json={"query": query, "variables": variables or {}})
            except ApiError as err:
                if err.status in (502, 504):
                    raise GraphQLTimeout([{"message": f"HTTP {err.status}: timeout"}]) from None
                if err.status not in (500, 503) or failures >= GRAPHQL_RETRIES:
                    raise
                failures += 1
                self._retry_graphql(failures, f"HTTP {err.status}")
                continue
            except (requests.ConnectionError, requests.Timeout) as err:
                if failures >= GRAPHQL_RETRIES:
                    raise
                failures += 1
                self._retry_graphql(failures, type(err).__name__)
                continue
            try:
                body = resp.json()
            except ValueError:
                raise RuntimeError("GitHub returned a GraphQL response that is not JSON") from None
            errors = body.get("errors") if isinstance(body, dict) else None
            if errors:
                err = graphql_error(errors)
                if err.rate_limited:
                    # Wait for the reset when the headers say the budget is spent; otherwise
                    # it's a secondary limit: 60, 120, 240 s, then give up.
                    seen = self._limits.get("graphql")
                    now = self._clock()
                    if seen and seen.remaining == 0 and seen.reset > now:
                        delay = seen.reset - now + RESET_MARGIN_SECONDS
                        secondary = 0
                    elif secondary >= MAX_SECONDARY_WAITS:
                        self.graphql_api.stats.http_errors += 1
                        raise RateLimited(f"GitHub GraphQL rate limit {secondary + 1} times "
                                          f"in a row") from None
                    else:
                        delay = SECONDARY_WAIT_SECONDS * 2 ** secondary
                        secondary += 1
                    if waited + delay > MAX_RATE_LIMIT_WAIT:
                        self.graphql_api.stats.http_errors += 1
                        raise RateLimited(f"GitHub GraphQL rate limit would need "
                                          f"{waited + delay:.0f}s of waiting") from None
                    waited += delay
                    self.graphql_api.stats.retries += 1
                    log.warning("GitHub GraphQL rate limit; waiting %.1fs", delay)
                    self._sleep(delay)
                    # The wait is the reset; the reserve check would otherwise stop it.
                    self._limits.pop("graphql", None)
                    continue
                raise err
            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, dict):
                raise GraphQLError([{"message": "response has no data"}])
            return data
