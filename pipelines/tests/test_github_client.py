import base64
import json
import logging
from datetime import UTC, datetime

import pytest
import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from data_dashboards.sources.github.client import (
    API_VERSION,
    BudgetReserved,
    GitHubClient,
    GraphQLError,
    GraphQLTimeout,
    NotEntitled,
    RateLimited,
    RequestCapReached,
    UnsafeNextLink,
    app_jwt,
)

API = "https://api.github.com"
TOKEN_URL = f"{API}/app/installations/42/access_tokens"
NOW = 1_800_000_000.0


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeSession:
    """The token URL answers with a fresh token each time (valid an hour from `clock`); every
    other URL answers from `answers`, each (status, body, headers)."""

    def __init__(self, clock, answers=()) -> None:
        self.clock = clock
        self.answers = list(answers)
        self.calls: list[dict] = []
        self.headers: dict = {}

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if url == TOKEN_URL:
            n = len(self.token_calls())
            status, body, headers = 201, {"token": f"ghs_TOKEN{n:04d}",
                                          "expires_at": iso(self.clock() + 3600)}, {}
        else:
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            status, body, headers = answer
        resp = requests.Response()
        resp.status_code = status
        resp.headers.update(headers)
        resp._content = json.dumps(body).encode()
        resp.url = url
        return resp

    def token_calls(self):
        return [c for c in self.calls if c["url"] == TOKEN_URL]

    def api_calls(self):
        return [c for c in self.calls if c["url"] != TOKEN_URL]


def make(pem, answers=(), clock=None, **kwargs):
    clock = clock or Clock()
    session = FakeSession(clock, answers)
    sleeps: list[float] = []
    client = GitHubClient("123", "42", pem, session=session, sleep=sleeps.append, clock=clock,
                          rate_per_second=1000.0, **kwargs)
    return client, session, sleeps


def limits(remaining, resource="core", limit=5000, reset=NOW + 600):
    return {"x-ratelimit-limit": str(limit), "x-ratelimit-remaining": str(remaining),
            "x-ratelimit-reset": str(int(reset)), "x-ratelimit-resource": resource}


def ok(body, headers=None):
    return (200, body, headers if headers is not None else limits(4000))


def unb64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def test_app_jwt_is_rs256_with_iat_60s_back_and_exp_9min(key, pem):
    token = app_jwt("123", pem, NOW)
    header, payload, signature = token.split(".")
    for part in (header, payload, signature):
        assert "=" not in part and "+" not in part and "/" not in part
    assert json.loads(unb64(header)) == {"alg": "RS256", "typ": "JWT"}
    assert json.loads(unb64(payload)) == {"iat": int(NOW) - 60, "exp": int(NOW) + 540,
                                          "iss": "123"}
    key.public_key().verify(unb64(signature), f"{header}.{payload}".encode(),
                            padding.PKCS1v15(), hashes.SHA256())


def test_app_jwt_rejects_a_key_that_is_not_rsa():
    from cryptography.hazmat.primitives.asymmetric import ec

    ec_pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption())
    with pytest.raises(ValueError):
        app_jwt("123", ec_pem, NOW)


def test_installation_token_is_fetched_and_reused_until_near_expiry(pem):
    clock = Clock()
    client, session, _ = make(pem, [ok({}) for _ in range(4)], clock=clock)
    client.get("/orgs/acme")
    client.get("/orgs/acme")
    [tok] = session.token_calls()
    assert tok["method"] == "POST"
    jwt = tok["headers"]["Authorization"].removeprefix("Bearer ")
    assert jwt.count(".") == 2
    assert all(c["headers"]["Authorization"] == "Bearer ghs_TOKEN0001"
               for c in session.api_calls())

    clock.now = NOW + 3600 - 301
    client.get("/orgs/acme")
    assert len(session.token_calls()) == 1
    clock.now = NOW + 3600 - 299
    client.get("/orgs/acme")
    assert len(session.token_calls()) == 2
    assert session.api_calls()[-1]["headers"]["Authorization"] == "Bearer ghs_TOKEN0002"


def test_rate_limit_403_waits_for_reset_then_retries(pem):
    client, session, sleeps = make(pem, [
        (403, {"message": "API rate limit exceeded"}, limits(0, reset=NOW + 120)),
        ok({"login": "acme"}),
    ])
    assert client.get("/orgs/acme").json() == {"login": "acme"}
    assert len(session.api_calls()) == 2
    assert sleeps == [121.0]
    assert client.stats().retries == 1


def test_rate_limit_429_honors_retry_after(pem):
    client, session, sleeps = make(pem, [
        (429, {"message": "You have exceeded a secondary rate limit"}, {"retry-after": "7"}),
        ok({}),
    ])
    client.get("/orgs/acme")
    assert sleeps == [7.0]
    assert client.stats().http_429 == 1


def test_permission_403_is_not_entitled(pem):
    client, _, sleeps = make(pem, [
        (403, {"message": "Resource not accessible by integration"}, limits(4000)),
    ])
    with pytest.raises(NotEntitled) as err:
        client.get("/repos/acme/x/actions/runs")
    assert err.value.error_class == "not_entitled"
    assert err.value.status == 403
    assert err.value.detail == "Resource not accessible by integration"
    assert sleeps == []


def test_paginate_follows_link_next(pem):
    nxt = f'<{API}/orgs/acme/repos?per_page=100&page=2>; rel="next", <{API}/x>; rel="last"'
    client, session, _ = make(pem, [
        ok([{"id": 1}, {"id": 2}], {**limits(4000), "link": nxt}),
        ok([{"id": 3}]),
    ])
    assert [r["id"] for r in client.paginate("/orgs/acme/repos")] == [1, 2, 3]
    first, second = session.api_calls()
    assert first["url"] == f"{API}/orgs/acme/repos"
    assert first["params"] == {"per_page": 100}
    assert second["url"] == f"{API}/orgs/acme/repos?per_page=100&page=2"
    assert second["params"] is None


def test_paginate_calls_before_page_only_before_following_a_next_link(pem):
    nxt = f'<{API}/orgs/acme/repos?per_page=100&page=2>; rel="next"'
    client, session, _ = make(pem, [ok([{"id": 1}], {**limits(4000), "link": nxt})])

    class Stop(Exception):
        pass

    def stop():
        raise Stop

    got = []
    with pytest.raises(Stop):
        for record in client.paginate("/orgs/acme/repos", before_page=stop):
            got.append(record["id"])
    assert got == [1] and len(session.api_calls()) == 1
    # A last page never calls it.
    client, session, _ = make(pem, [ok([{"id": 1}])])
    assert [r["id"] for r in client.paginate("/orgs/acme/repos", before_page=stop)] == [1]


def test_paginate_rejects_a_next_link_to_another_host(pem):
    client, _, _ = make(pem, [
        ok([{"id": 1}], {**limits(4000), "link": '<https://evil.example/x?page=2>; rel="next"'}),
    ])
    with pytest.raises(UnsafeNextLink):
        list(client.paginate("/orgs/acme/repos"))


def test_requests_carry_api_version_and_never_log_the_token(pem, caplog):
    caplog.set_level(logging.DEBUG)
    client, session, _ = make(pem, [ok({})])
    client.get("/orgs/acme", {"a": "b"})
    [call] = session.api_calls()
    assert call["headers"]["Accept"] == "application/vnd.github+json"
    assert call["headers"]["X-GitHub-Api-Version"] == API_VERSION == "2026-03-10"
    assert call["allow_redirects"] is False
    jwt = session.token_calls()[0]["headers"]["Authorization"].removeprefix("Bearer ")
    assert session.token_calls()[0]["headers"]["X-GitHub-Api-Version"] == API_VERSION
    for name in ("data_dashboards.framework.http", "urllib3.connectionpool",
                 "data_dashboards.sources.github.client"):
        logging.getLogger(name).warning("Authorization: Bearer %s / %s", "ghs_TOKEN0001", jwt)
    assert "ghs_TOKEN0001" not in caplog.text
    assert jwt not in caplog.text
    assert caplog.text.count("[REDACTED]") == 6


def test_rate_limits_are_kept_per_resource(pem):
    client, _, _ = make(pem, [
        ok({}, limits(4321, "core", 5000)),
        ok({"data": {"x": 1}}, limits(4999, "graphql", 5000)),
    ])
    client.get("/orgs/acme")
    assert client.graphql("query { x }") == {"x": 1}
    seen = client.rate_limits()
    assert (seen["core"].limit, seen["core"].remaining) == (5000, 4321)
    assert (seen["graphql"].limit, seen["graphql"].remaining) == (5000, 4999)
    assert seen["graphql"].resource == "graphql"


def test_stops_at_ten_percent_remaining(pem):
    client, session, _ = make(pem, [ok({}, limits(500, "core", 5000)), ok({})])
    client.get("/orgs/acme")
    with pytest.raises(BudgetReserved) as err:
        client.get("/orgs/acme")
    assert err.value.resource == "core"
    assert len(session.api_calls()) == 1


def test_graphql_posts_variables_and_raises_on_errors(pem):
    client, session, _ = make(pem, [
        ok({"data": None, "errors": [{"message": "Field 'x' doesn't exist"}]},
           limits(4999, "graphql")),
    ])
    with pytest.raises(GraphQLError) as err:
        client.graphql("query($a: Int) { x }", {"a": 1})
    assert "doesn't exist" in str(err.value)
    [call] = session.api_calls()
    assert call["method"] == "POST"
    assert call["url"] == f"{API}/graphql"
    assert call["json"] == {"query": "query($a: Int) { x }", "variables": {"a": 1}}


def test_graphql_timeout_is_its_own_error_and_not_retried(pem):
    client, session, _ = make(pem, [
        ok({"data": None, "errors": [{"message": "Something went wrong while executing your "
                                                 "query. This may be the result of a timeout"}]},
           limits(4999, "graphql")),
        (502, {"message": "Server Error"}, {}),
        (504, {"message": "Gateway Timeout"}, {}),
    ])
    for _ in range(3):
        with pytest.raises(GraphQLTimeout):
            client.graphql("query { x }")
    assert len(session.api_calls()) == 3


def test_graphql_retries_other_server_errors_and_dropped_connections(pem):
    client, session, _ = make(pem, [
        (503, {"message": "Unavailable"}, {}),
        requests.ConnectionError("reset"),
        ok({"data": {"x": 1}}, limits(4999, "graphql")),
    ])
    assert client.graphql("query { x }") == {"x": 1}
    assert len(session.api_calls()) == 3


def test_request_cap_counts_retries_and_token_requests(pem):
    client, session, _ = make(pem, [
        (429, {"message": "slow down"}, {"retry-after": "1"}),
        ok({}),
        ok({}),
    ], max_requests=3)
    client.get("/orgs/acme")
    assert len(session.calls) == 3
    with pytest.raises(RequestCapReached):
        client.get("/orgs/acme")
    assert len(session.calls) == 3


def test_sent_counts_only_requests_that_went_out(pem):
    client, session, _ = make(pem, [ok({}), ok({})], max_requests=2)
    client.get("/orgs/acme")
    with pytest.raises(RequestCapReached):
        client.get("/orgs/acme")
    assert client.sent == len(session.calls) == 2
    # ApiClient counts the refused attempt in its stats before the cap stops it.
    assert client.stats().requests == 3


def test_graphql_rate_limited_backs_off_like_a_secondary_limit_then_gives_up(pem):
    limited = ok({"data": None, "errors": [{"type": "RATE_LIMITED",
                                            "message": "API rate limit exceeded"}]},
                 limits(4000, "graphql"))
    client, session, sleeps = make(pem, [limited] * 4 + [ok({"data": {"x": 1}})])
    with pytest.raises(RateLimited):
        client.graphql("query { x }")
    assert sleeps == [60.0, 120.0, 240.0]
    assert len(session.api_calls()) == 4


def test_graphql_rate_limited_waits_for_the_reset_when_headers_name_it(pem):
    limited = ok({"data": None, "errors": [{"type": "RATE_LIMITED", "message": "exceeded"}]},
                 limits(0, "graphql", reset=NOW + 30))
    client, _, sleeps = make(pem, [limited, ok({"data": {"x": 1}}, limits(4999, "graphql"))])
    assert client.graphql("query { x }") == {"x": 1}
    assert sleeps == [31.0]


def test_request_cap_counts_a_401_token_refresh(pem):
    client, session, _ = make(pem, [(401, {"message": "Bad credentials"}, {}), ok({})],
                              max_requests=3)
    with pytest.raises(RequestCapReached):
        client.get("/orgs/acme")
    assert len(session.token_calls()) == 2
    assert len(session.calls) == 3


def test_secondary_rate_limit_backs_off_exponentially_then_gives_up(pem):
    secondary = (429, {"message": "You have exceeded a secondary rate limit"}, {})
    client, session, sleeps = make(pem, [secondary] * 4 + [ok({})])
    with pytest.raises(RateLimited):
        client.get("/orgs/acme")
    assert sleeps == [60.0, 120.0, 240.0]
    assert len(session.api_calls()) == 4


def test_secondary_rate_limit_counter_is_per_request(pem):
    secondary = (403, {"message": "You have exceeded a secondary rate limit"}, limits(4000))
    client, _, sleeps = make(pem, [secondary, ok({}), secondary, ok({})])
    client.get("/orgs/acme")
    client.get("/orgs/acme")
    assert sleeps == [60.0, 60.0]


def test_rejects_insecure_api_url_and_bad_installation_id(pem):
    with pytest.raises(ValueError):
        GitHubClient("123", "42", pem, api_url="http://api.github.com")
    with pytest.raises(ValueError):
        GitHubClient("123", "42/../x", pem)
