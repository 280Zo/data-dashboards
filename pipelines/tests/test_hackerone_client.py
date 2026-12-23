import json
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from data_dashboards.framework.ratelimit import MultiBucket
from data_dashboards.sources.hackerone.client import HackerOneClient, UnsafeNextLink

BASE = "https://api.hackerone.com/v1"


class FakeSession:
    """Routes by path + sorted query. Each route returns a JSON body (status 200)."""

    def __init__(self, routes: dict) -> None:
        self.routes = routes
        self.auth = None
        self.headers: dict = {}
        self.calls: list[tuple[str, dict]] = []

    def request(self, method, url, params=None, **kwargs):
        prepared = requests.Request(method, url, params=params).prepare()
        parts = urlsplit(prepared.url)
        query = {k: v for k, v in parse_qs(parts.query).items()}
        self.calls.append((parts.scheme + "://" + parts.netloc + parts.path, query))
        self.kwargs = kwargs
        key = parts.path
        body = self.routes[key](query) if callable(self.routes[key]) else self.routes[key]
        status = 200
        if isinstance(body, tuple):
            status, body = body
        resp = requests.Response()
        resp.status_code = status
        resp._content = json.dumps(body).encode()
        return resp


def make(routes, **kwargs):
    session = FakeSession(routes)
    return HackerOneClient("user", "tok", session=session, sleep=lambda s: None, **kwargs), session


def page(n, count, next_url=None):
    body = {"data": [{"id": f"{n}-{i}", "type": "x"} for i in range(count)], "links": {}}
    if next_url:
        body["links"]["next"] = next_url
    return body


def test_paginates_until_next_absent():
    def programs(q):
        num = q.get("page[number]", ["1"])[0]
        return {
            "1": page(1, 100, f"{BASE}/me/programs?page%5Bsize%5D=100&page%5Bnumber%5D=2"),
            "2": page(2, 100, f"{BASE}/me/programs?page%5Bsize%5D=100&page%5Bnumber%5D=3"),
            "3": page(3, 50),
        }[num]

    client, session = make({"/v1/me/programs": programs})
    items = list(client.paginate("/me/programs"))
    assert len(items) == 250
    assert session.calls[0][1]["page[size]"] == ["100"]
    assert len(session.calls) == 3


def test_rejects_foreign_next_link():
    client, _ = make({"/v1/me/programs": page(1, 1, "https://evil.example/v1/me/programs?page%5Bnumber%5D=2")})
    with pytest.raises(UnsafeNextLink):
        list(client.paginate("/me/programs"))


def test_rejects_http_downgrade_next_link():
    client, _ = make({"/v1/me/programs": page(1, 1, "http://api.hackerone.com/v1/me/programs?page%5Bnumber%5D=2")})
    with pytest.raises(UnsafeNextLink):
        list(client.paginate("/me/programs"))


def test_rejects_insecure_base_url():
    with pytest.raises(ValueError):
        HackerOneClient("u", "t", base_url="http://api.hackerone.com/v1")


def test_report_calls_use_report_bucket():
    client, _ = make({"/v1/reports/42": {"data": {"id": "42", "type": "report"}}})
    client.report("42")
    assert client.reports.stats.requests == 1
    assert client.general.stats.requests == 0
    assert isinstance(client.reports.bucket, MultiBucket)
    assert client.general.bucket in client.reports.bucket.buckets


def _per_minute(client):
    general = client.general.bucket
    reports = [b for b in client.reports.bucket.buckets if b is not general]
    tx = [b for b in client.transactions.bucket.buckets if b is not general]
    return round(general.rate * 60, 3), round(reports[0].rate * 60, 3), round(tx[0].rate * 60, 3)


def test_default_rate_share_is_90_percent_of_published_limits():
    # HackerOne publishes 600 reads/min and 300 report pages/min; the 10/min for payment
    # transactions isn't published, so that budget stays at 5/min whatever the share.
    client, _ = make({})
    assert _per_minute(client) == (540.0, 270.0, 5.0)


def test_rate_share_scales_reads_and_report_pages_only():
    client, _ = make({}, rate_share=45)
    assert _per_minute(client) == (270.0, 135.0, 5.0)
    client, _ = make({}, rate_share=1)
    assert _per_minute(client) == (6.0, 3.0, 5.0)


@pytest.mark.parametrize("raw, expected", [(None, 90), ("", 90), (" ", 90), ("90", 90),
                                           ("1", 1), (" 45 ", 45)])
def test_rate_share_setting(raw, expected):
    from data_dashboards.sources.hackerone.client import rate_share

    assert rate_share(raw) == expected


@pytest.mark.parametrize("raw", ["0", "91", "100", "-5", "abc", "45%", "4.5", "1e1", "٤٥"])
def test_rate_share_rejects_other_values(raw):
    from data_dashboards.sources.hackerone.client import rate_share

    with pytest.raises(ValueError, match="HACKERONE_RATE_SHARE must be a whole percent, 1 to 90"):
        rate_share(raw)


def test_client_rejects_an_out_of_range_share():
    with pytest.raises(ValueError, match="HACKERONE_RATE_SHARE"):
        make({}, rate_share=91)


def test_unwraps_data():
    client, _ = make({"/v1/reports/42": {"data": {"id": "42", "type": "report"}}})
    assert client.report("42") == {"id": "42", "type": "report"}


def test_report_listing_omits_filter_on_first_run():
    client, session = make({"/v1/reports": page(1, 2)})
    listed = list(client.report_listing("acme", None))
    assert [r["id"] for r in listed] == ["1-0", "1-1"]
    query = session.calls[0][1]
    assert query["filter[program][]"] == ["acme"]
    assert "filter[last_activity_at__gt]" not in query
    list(client.report_listing("acme", "2026-11-01T00:00:00Z"))
    assert session.calls[1][1]["filter[last_activity_at__gt]"] == ["2026-11-01T00:00:00Z"]
    assert client.reports.stats.requests == 2


def test_requests_never_follow_redirects():
    client, session = make({"/v1/programs/1": (302, {})})
    from data_dashboards.framework.http import ApiError

    with pytest.raises(ApiError) as err:
        client.program("1")
    assert err.value.status == 302
    assert session.kwargs.get("allow_redirects") is False


def test_program_records_by_kind():
    client, session = make({
        "/v1/programs/1/billing/balance": {"data": {"id": "1", "type": "program-balance"}},
        "/v1/programs/1/scope_exclusions": {"data": [{"id": "e1"}]},
        "/v1/programs/1/swag": page(1, 2),
    })
    assert list(client.program_records("1", "billing/balance", "object")) == [
        {"id": "1", "type": "program-balance"}]
    assert [r["id"] for r in client.program_records("1", "scope_exclusions", "list")] == ["e1"]
    assert "page[size]" not in session.calls[-1][1]
    assert len(list(client.program_records("1", "swag", "paged"))) == 2
    assert session.calls[-1][1]["page[size]"] == ["100"]


def test_billing_transactions_use_their_own_budget():
    client, session = make({"/v1/programs/1/billing/transactions": page(1, 1)})
    list(client.billing_transactions("1", 2026, 3))
    query = session.calls[0][1]
    assert (query["year"], query["month"]) == (["2026"], ["3"])
    assert isinstance(client.transactions.bucket, MultiBucket)
    assert client.general.bucket in client.transactions.bucket.buckets
    tx_bucket = [b for b in client.transactions.bucket.buckets if b is not client.general.bucket]
    assert [round(b.rate * 60, 3) for b in tx_bucket] == [5.0]
    assert client.stats().requests == 1


def test_bounty_suggestions_use_the_report_budget():
    client, _ = make({"/v1/reports/7/bounty_suggestions": {"data": [{"id": "b1"}]}})
    assert [r["id"] for r in client.bounty_suggestions("7")] == ["b1"]
    assert client.reports.stats.requests == 1


def test_basic_auth_header_value_is_redacted(caplog):
    import base64
    import logging

    caplog.set_level(logging.DEBUG)
    HackerOneClient("user", "h1-token-SECRET-123", session=FakeSession({}))
    encoded = base64.b64encode(b"user:h1-token-SECRET-123").decode()
    logging.getLogger("urllib3.connectionpool").warning("Authorization: Basic %s", encoded)
    assert encoded not in caplog.text


def test_activities_sorted_ascending_from_cursor():
    client, session = make({"/v1/incremental/activities": page(1, 1)})
    list(client.activities("acme", "2026-11-01T00:00:00Z"))
    query = session.calls[0][1]
    assert query["handle"] == ["acme"]
    assert query["updated_at_after"] == ["2026-11-01T00:00:00Z"]
    assert query["order"] == ["asc"]


def test_program_summaries_and_detail():
    client, session = make({
        "/v1/me/programs": page(1, 1),
        "/v1/programs/1-0": {"data": {"id": "1-0", "type": "program", "attributes": {"handle": "acme"}}},
    })
    assert [s["id"] for s in client.program_summaries()] == ["1-0"]
    assert client.program("1-0") == {"id": "1-0", "type": "program", "attributes": {"handle": "acme"}}


def test_basic_auth_is_set():
    client, session = make({})
    assert session.auth == ("user", "tok")
    assert session.headers["Accept"] == "application/json"


class ForbiddenSession(FakeSession):
    def __init__(self, body: bytes) -> None:
        super().__init__({})
        self.body = body

    def request(self, method, url, params=None, **kwargs):
        resp = requests.Response()
        resp.status_code = 403
        resp._content = self.body
        return resp


@pytest.mark.parametrize("detail", ["This API user does not have permission to access weaknesses",
                                    "Your organization's plan does not include API access"])
def test_403_detail_is_surfaced_without_credentials(detail):
    from data_dashboards.framework.http import ApiError

    body = json.dumps({"errors": [{"status": 403, "title": "Forbidden", "detail": detail}]})
    client = HackerOneClient("user", "s3cret-tok", session=ForbiddenSession(body.encode()),
                             sleep=lambda s: None)
    with pytest.raises(ApiError) as err:
        list(client.weaknesses("1"))
    assert err.value.status == 403
    assert err.value.detail == detail
    assert "s3cret-tok" not in str(err.value) + repr(err.value.__dict__)


def test_stats_sum_both_clients():
    client, _ = make({"/v1/reports/1": {"data": {"id": "1"}}, "/v1/me/programs": page(1, 0)})
    client.report("1")
    list(client.paginate("/me/programs"))
    assert client.stats().requests == 2


def test_token_redacted_in_log_lines(caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    HackerOneClient("user", "h1-token-SECRET-123", session=FakeSession({}))
    for name in ("data_dashboards.sources.hackerone.collect", "data_dashboards.framework.http"):
        logging.getLogger(name).warning("auth failed with %s", "h1-token-SECRET-123")
    assert "h1-token-SECRET-123" not in caplog.text
    assert caplog.text.count("[REDACTED]") == 2
