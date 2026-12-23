import logging

import pytest
import requests

from data_dashboards.framework.http import ApiClient, ApiError, RedactingFilter, parse_retry_after
from data_dashboards.framework.ratelimit import TokenBucket


class FakeSession:
    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.calls = 0

    def request(self, method, url, **kwargs):
        self.calls += 1
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        resp = requests.Response()
        resp.status_code, headers, *body = item
        resp.headers.update(headers)
        resp._content = body[0] if body else b"{}"
        return resp


def make_client(responses, max_retries=3):
    sleeps: list[float] = []
    client = ApiClient(
        TokenBucket(1000, burst=1000),
        session=FakeSession(responses),
        max_retries=max_retries,
        sleep=sleeps.append,
    )
    return client, sleeps


def test_honors_retry_after_on_429():
    client, sleeps = make_client([(429, {"Retry-After": "7"}), (200, {})])
    assert client.get("https://api.example/x").status_code == 200
    assert sleeps == [7.0]
    assert client.stats.http_429 == 1
    assert client.stats.retries == 1
    assert client.stats.requests == 2


def test_backs_off_on_5xx_without_header():
    client, sleeps = make_client([(503, {}), (502, {}), (200, {})])
    client.get("https://api.example/x")
    assert len(sleeps) == 2
    assert sleeps[1] > 0


def test_gives_up_after_max_retries_on_5xx():
    client, _ = make_client([(503, {})] * 3, max_retries=2)
    with pytest.raises(ApiError) as err:
        client.get("https://api.example/x")
    assert err.value.status == 503


def test_long_429_storm_slows_down_instead_of_failing():
    client, sleeps = make_client([(429, {"Retry-After": "30"})] * 12 + [(200, {})], max_retries=3)
    assert client.get("https://api.example/x").status_code == 200
    assert client.stats.http_429 == 12
    assert sum(sleeps) == 360


def test_429_storm_gives_up_after_time_budget():
    client, _ = make_client([(429, {"Retry-After": "300"})] * 20, max_retries=3)
    client.max_429_wait = 900
    with pytest.raises(ApiError) as err:
        client.get("https://api.example/x")
    assert err.value.status == 429


def test_client_errors_are_not_retried():
    client, sleeps = make_client([(403, {})])
    with pytest.raises(ApiError):
        client.get("https://api.example/x")
    assert sleeps == []
    assert client.stats.http_errors == 1


def test_passthrough_statuses_are_returned_for_the_caller_to_read():
    client = ApiClient(TokenBucket(1000, burst=1000), session=FakeSession([(400, {}, b"{}")]),
                       sleep=lambda s: None, passthrough=frozenset({400}))
    assert client.get("https://api.example/x").status_code == 400
    assert client.stats.http_errors == 0


def test_passthrough_does_not_cover_429_or_5xx():
    sleeps: list[float] = []
    client = ApiClient(TokenBucket(1000, burst=1000),
                       session=FakeSession([(429, {"Retry-After": "1"}), (503, {}), (200, {})]),
                       sleep=sleeps.append, passthrough=frozenset({400}))
    assert client.get("https://api.example/x").status_code == 200
    assert len(sleeps) == 2


def test_error_detail_parsed_from_json_body():
    body = b'{"errors":[{"status":403,"detail":"This API user does not have permission"}]}'
    client, _ = make_client([(403, {}, body)])
    with pytest.raises(ApiError) as err:
        client.get("https://api.example/x")
    assert err.value.detail == "This API user does not have permission"


def test_error_title_parsed_from_json_body():
    body = b'{"errors":[{"status":403,"title":"Forbidden","detail":"Access denied"}]}'
    client, _ = make_client([(403, {}, body)])
    with pytest.raises(ApiError) as err:
        client.get("https://api.example/x")
    assert (err.value.title, err.value.detail) == ("Forbidden", "Access denied")
    assert ApiError(404, "https://x").title is None


def test_error_detail_none_for_non_json_body():
    client, _ = make_client([(403, {}, b"<html>Forbidden</html>")])
    with pytest.raises(ApiError) as err:
        client.get("https://api.example/x")
    assert err.value.detail is None
    assert ApiError(404, "https://x").detail is None


def test_retries_connection_errors():
    client, sleeps = make_client([requests.ConnectionError("boom"), (200, {})])
    assert client.get("https://api.example/x").status_code == 200
    assert len(sleeps) == 1


def test_parse_retry_after_http_date():
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:10 GMT", now=1445412480.0) == pytest.approx(10.0)
    assert parse_retry_after("garbage") is None
    assert parse_retry_after(None) is None


def test_redacting_filter_masks_secrets():
    secret = "s3cr3t-token-value"
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "auth=%s", (secret,), None)
    RedactingFilter([secret]).filter(record)
    assert secret not in record.getMessage()
    assert "[REDACTED]" in record.getMessage()
