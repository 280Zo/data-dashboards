"""Read-only HackerOne API client: JSON:API pagination, rate budgets, pinned host.

Endpoints and parameters follow the official reference, https://api.hackerone.com/customer-resources/
(see docs/superpowers/specs/2026-11-04-hackerone-api-reference.md).
"""

import base64
import time
from collections.abc import Callable, Iterator
from typing import Literal
from urllib.parse import urlsplit

import requests

from ...framework.http import ApiClient, ApiError, RequestStats, install_redaction
from ...framework.ratelimit import MultiBucket, per_minute

DEFAULT_BASE_URL = "https://api.hackerone.com/v1"
# Loggers whose lines could carry the API token.
REDACTED_LOGGERS = [
    "data_dashboards.sources.hackerone.client",
    "data_dashboards.sources.hackerone.collect",
    "data_dashboards.sources.hackerone.assets",
    "data_dashboards.framework.http",
    "urllib3.connectionpool",
]
PAGE_SIZE = 100
# HackerOne's published limits; one token shares them, however many installs use it.
PUBLISHED_GENERAL_PER_MINUTE = 600
PUBLISHED_REPORTS_PER_MINUTE = 300
# HACKERONE_RATE_SHARE: the percent of those this install uses, 1..90, default 90.
DEFAULT_RATE_SHARE = 90
MAX_RATE_SHARE = 90
# Payment transactions: 10 requests/min per the owner's brief, not HackerOne's docs; we keep
# half, whatever the share.
TRANSACTIONS_PER_MINUTE = 5


def rate_share(raw: str | None) -> int:
    """HACKERONE_RATE_SHARE: a whole percent, 1..90; empty means 90."""
    value = (raw or "").strip() or str(DEFAULT_RATE_SHARE)
    if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= MAX_RATE_SHARE:
        raise ValueError(f"HACKERONE_RATE_SHARE must be a whole percent, 1 to {MAX_RATE_SHARE} "
                         f"(got {value[:20]!r})")
    return int(value)

# paged: page[number]/page[size] listing; list: a listing without page parameters (links.next
# is still followed if present); object: one object.
Kind = Literal["paged", "list", "object"]


class UnsafeNextLink(RuntimeError):
    """A pagination link pointed somewhere other than the configured API host."""


class HackerOneClient:
    def __init__(
        self,
        username: str,
        token: str,
        base_url: str = DEFAULT_BASE_URL,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        allow_insecure: bool = False,
        rate_share: int = DEFAULT_RATE_SHARE,
    ) -> None:
        if not 1 <= rate_share <= MAX_RATE_SHARE:
            raise ValueError(f"HACKERONE_RATE_SHARE must be 1 to {MAX_RATE_SHARE}")
        parts = urlsplit(base_url)
        if parts.scheme != "https" and not allow_insecure:
            raise ValueError("HackerOne base URL must use https")
        self.base_url = base_url.rstrip("/")
        self._origin = (parts.scheme, parts.netloc)
        # The Basic auth header carries base64(username:token); mask that too.
        basic = base64.b64encode(f"{username}:{token}".encode()).decode()
        install_redaction(REDACTED_LOGGERS, [token, basic], key="hackerone")

        session = session or requests.Session()
        session.auth = (username, token)
        session.headers["Accept"] = "application/json"

        general_bucket = per_minute(PUBLISHED_GENERAL_PER_MINUTE * rate_share / 100)
        reports_bucket = MultiBucket(
            general_bucket, per_minute(PUBLISHED_REPORTS_PER_MINUTE * rate_share / 100))
        transactions_bucket = MultiBucket(general_bucket, per_minute(TRANSACTIONS_PER_MINUTE))
        self.general = ApiClient(general_bucket, session=session, sleep=sleep)
        self.reports = ApiClient(reports_bucket, session=session, sleep=sleep)
        self.transactions = ApiClient(transactions_bucket, session=session, sleep=sleep)

    def stats(self) -> RequestStats:
        parts = (self.general.stats, self.reports.stats, self.transactions.stats)
        return RequestStats(
            requests=sum(p.requests for p in parts),
            retries=sum(p.retries for p in parts),
            http_429=sum(p.http_429 for p in parts),
            http_errors=sum(p.http_errors for p in parts),
        )

    def _check_next(self, url: str) -> str:
        parts = urlsplit(url)
        if (parts.scheme, parts.netloc) != self._origin:
            raise UnsafeNextLink("pagination link left the configured API host")
        return url

    def _get(self, api: ApiClient, url: str, params: dict | None = None) -> dict:
        # Never follow a redirect: the Basic auth credentials must not go anywhere else.
        resp = api.get(url, params=params, allow_redirects=False)
        if resp.status_code != 200:
            api.stats.http_errors += 1
            raise ApiError(resp.status_code, url)
        return resp.json()

    def _pages(self, api: ApiClient, path: str, params: dict | None, paged: bool) -> Iterator[dict]:
        url: str | None = self.base_url + path
        query: dict | None = {**(params or {}), **({"page[size]": PAGE_SIZE} if paged else {})}
        while url:
            body = self._get(api, url, query or None)
            data = body.get("data", body) if isinstance(body, dict) else body
            if isinstance(data, dict):
                yield data
            else:
                yield from data or []
            next_url = ((body.get("links") or {}).get("next")
                        if isinstance(body, dict) else None)
            url = self._check_next(next_url) if next_url else None
            query = None

    def paginate(self, path: str, params: dict | None = None, reports: bool = False) -> Iterator[dict]:
        return self._pages(self.reports if reports else self.general, path, params, True)

    def get_object(self, path: str, reports: bool = False) -> dict:
        body = self._get(self.reports if reports else self.general, self.base_url + path)
        return body.get("data", body)

    def program_summaries(self) -> Iterator[dict]:
        return self.paginate("/me/programs")

    def program(self, program_id: str) -> dict:
        return self.get_object(f"/programs/{program_id}")

    def structured_scopes(self, program_id: str) -> Iterator[dict]:
        return self.paginate(f"/programs/{program_id}/structured_scopes")

    def weaknesses(self, program_id: str) -> Iterator[dict]:
        return self.paginate(f"/programs/{program_id}/weaknesses")

    def program_records(self, program_id: str, path: str, kind: Kind) -> Iterator[dict]:
        """Everything at /programs/{id}/{path}."""
        full = f"/programs/{program_id}/{path}"
        if kind == "object":
            return iter([self.get_object(full)])
        return self._pages(self.general, full, None, kind == "paged")

    def billing_transactions(self, program_id: str, year: int, month: int) -> Iterator[dict]:
        return self._pages(self.transactions, f"/programs/{program_id}/billing/transactions",
                           {"year": year, "month": month}, True)

    def activities(self, handle: str, updated_after: str | None) -> Iterator[dict]:
        params = {"handle": handle, "sort": "updated_at", "order": "asc"}
        if updated_after:
            params["updated_at_after"] = updated_after
        return self.paginate("/incremental/activities", params)

    def report_listing(self, handle: str, since: str | None) -> Iterator[dict]:
        """The /reports listing (report objects) for a program, changed after `since`."""
        params = {"filter[program][]": handle, "sort": "reports.last_activity_at"}
        if since:
            params["filter[last_activity_at__gt]"] = since
        return self.paginate("/reports", params, reports=True)

    def report(self, report_id: str) -> dict:
        return self.get_object(f"/reports/{report_id}", reports=True)

    def bounty_suggestions(self, report_id: str) -> Iterator[dict]:
        return self._pages(self.reports, f"/reports/{report_id}/bounty_suggestions", None, False)
