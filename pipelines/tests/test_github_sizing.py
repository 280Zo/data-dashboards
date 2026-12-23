import io
import json
from datetime import date

import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from data_dashboards.framework.http import RequestStats
from data_dashboards.sources.github import sizing
from data_dashboards.sources.github.client import BudgetReserved, GraphQLTimeout, RateLimit
from data_dashboards.sources.github.sizing import (
    Measurements,
    SettingsError,
    Sizer,
    estimate_commits,
    estimate_pr_commits,
    estimate_pull_requests,
    estimate_repositories,
    estimate_reviews,
    load_settings,
    percentile,
    render,
    window_start,
)

TODAY = date(2026, 12, 3)
SINCE = date(2025, 12, 3)
SECRET_TEXT = "TOP-SECRET-COMMIT-MESSAGE"


def repo(i, commits=None, pushed="2026-11-01T00:00:00Z", archived=False, fork=False):
    ref = None if commits is None else {"target": {"history": {"totalCount": commits}}}
    return {"name": f"hidden-repo-{i}", "isArchived": archived, "isFork": fork,
            "pushedAt": pushed, "defaultBranchRef": ref}


def response(body):
    resp = requests.Response()
    resp.status_code = 200
    resp._content = json.dumps(body).encode()
    return resp


class FakeClient:
    """Answers the sizing queries from lists. Repository cursors are offsets into `repos`;
    `timeouts` holds (offset, page size) pairs whose full query times out."""

    def __init__(self, repos, timeouts=(), pr_count=500, pr_nodes=None, limits=None,
                 budget_after=None, fail=None) -> None:
        # fail(kind, variables_or_path) -> an exception to raise for that call, or None.
        self.fail = fail or (lambda kind, arg: None)
        self.repos = repos
        self.timeouts = set(timeouts)
        self.pr_count = pr_count
        self.pr_nodes = pr_nodes if pr_nodes is not None else [
            {"commits": {"totalCount": c}, "reviews": {"totalCount": r}}
            for c, r in [(1, 0), (3, 2), (300, 2), (4, 0)]]
        self.limits = limits if limits is not None else {
            "core": RateLimit("core", 5000, 4900, 0.0),
            "graphql": RateLimit("graphql", 5000, 4990, 0.0)}
        self.budget_after = budget_after
        self.calls: list[tuple] = []

    def stats(self):
        return RequestStats(requests=len(self.calls))

    @property
    def sent(self):
        return len(self.calls)

    def rate_limits(self):
        return dict(self.limits)

    def _count(self):
        if self.budget_after is not None and len(self.calls) >= self.budget_after:
            raise BudgetReserved("core", 0.0)

    def graphql(self, query, variables=None):
        self._count()
        v = variables or {}
        self.calls.append(("graphql", query, v))
        kind = ("repos" if "history(" in query else "names" if "repositories(" in query
                else "count" if "issueCount" in query else "sample")
        if (exc := self.fail(kind, v)) is not None:
            raise exc
        if "repositories(" in query:
            offset, first = int(v.get("after") or 0), v["first"]
            full = "history(" in query
            if full and (offset, first) in self.timeouts:
                raise GraphQLTimeout([{"message": "timeout"}])
            nodes = self.repos[offset:offset + first]
            if not full:
                nodes = [{"name": n["name"]} for n in nodes]
            end = offset + len(nodes)
            return {"organization": {"repositories": {
                "totalCount": len(self.repos), "nodes": nodes,
                "pageInfo": {"hasNextPage": end < len(self.repos), "endCursor": str(end)}}}}
        if "issueCount" in query:
            return {"search": {"issueCount": self.pr_count}}
        if "PullRequest" in query:
            offset, first = int(v.get("after") or 0), v["first"]
            nodes = self.pr_nodes[offset:offset + first]
            end = offset + len(nodes)
            return {"search": {"nodes": nodes, "pageInfo": {
                "hasNextPage": end < len(self.pr_nodes), "endCursor": str(end)}}}
        raise AssertionError(query)

    def get(self, path, params=None):
        self._count()
        self.calls.append(("get", path, params))
        if (exc := self.fail("get", path)) is not None:
            raise exc
        if path.endswith("/repos"):
            return response([{"name": "hidden-repo-x", "description": SECRET_TEXT}] * 2)
        if path.endswith("/commits"):
            return response([{"sha": "a" * 40, "commit": {"message": SECRET_TEXT}}] * 3)
        if path.endswith("/reviews"):
            return response([{"id": 1, "body": SECRET_TEXT}])
        if path.endswith("/pulls"):
            return response([{"number": n, "title": SECRET_TEXT} for n in (1, 2)])
        raise AssertionError(path)

    def graphql_calls(self, kind):
        return [c for c in self.calls if c[0] == "graphql" and kind in c[1]]


def measure(client, **kwargs):
    return Sizer(client, "acme", SINCE, TODAY, **kwargs).measure()


# --- settings ---------------------------------------------------------------------------


@pytest.fixture
def secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (tmp_path / "github_app_id").write_text("123\n")
    (tmp_path / "github_installation_id").write_text("42\n")
    (tmp_path / "github_app_private_key").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption()))
    return tmp_path


def test_settings_read_org_window_and_secrets(secrets):
    s = load_settings({"GITHUB_ORG": "acme-corp", "GITHUB_BACKFILL_MONTHS": "3"})
    assert (s.org, s.months, s.app_id, s.installation_id) == ("acme-corp", 3, "123", "42")
    assert s.private_key.startswith(b"-----BEGIN RSA PRIVATE KEY-----")
    assert load_settings({"GITHUB_ORG": "acme"}).months == 12
    assert load_settings({"GITHUB_ORG": "acme", "GITHUB_BACKFILL_MONTHS": ""}).months == 12


@pytest.mark.parametrize("org", ["", "acme corp", "acme type:pr", "a" * 40, "acme/x", "ac\nme"])
def test_org_is_validated_before_it_goes_into_a_search_string(secrets, org):
    with pytest.raises(SettingsError) as err:
        load_settings({"GITHUB_ORG": org})
    assert err.value.name == "GITHUB_ORG"


@pytest.mark.parametrize("months", ["0", "61", "1.5", "abc", "-3", " 12"])
def test_backfill_months_must_be_a_whole_number_from_1_to_60(secrets, months):
    with pytest.raises(SettingsError) as err:
        load_settings({"GITHUB_ORG": "acme", "GITHUB_BACKFILL_MONTHS": months})
    assert err.value.name == "GITHUB_BACKFILL_MONTHS"


@pytest.mark.parametrize("name", ["github_app_id", "github_installation_id",
                                  "github_app_private_key"])
def test_missing_settings_name_the_setting_and_exit_2(secrets, name):
    (secrets / name).write_text("")
    out, err = io.StringIO(), io.StringIO()
    made = []
    code = sizing.main([], env={"GITHUB_ORG": "acme"}, make_client=made.append,
                       today=TODAY, out=out, err=err)
    assert code == 2
    assert name in err.getvalue()
    assert made == []


def test_invalid_secrets_name_the_setting(secrets):
    (secrets / "github_installation_id").write_text("42; rm -rf /")
    with pytest.raises(SettingsError) as err:
        load_settings({"GITHUB_ORG": "acme"})
    assert err.value.name == "github_installation_id"
    (secrets / "github_installation_id").write_text("42")
    (secrets / "github_app_private_key").write_text("not a key")
    with pytest.raises(SettingsError) as err:
        load_settings({"GITHUB_ORG": "acme"})
    assert err.value.name == "github_app_private_key"
    assert "not a key" not in str(err.value)


def test_missing_org_exits_2(secrets):
    err = io.StringIO()
    assert sizing.main([], env={}, make_client=lambda s: None, today=TODAY,
                       out=io.StringIO(), err=err) == 2
    assert "GITHUB_ORG" in err.getvalue()


# --- pure functions ---------------------------------------------------------------------


def test_window_date_from_backfill_months():
    assert window_start(TODAY, 12) == date(2025, 12, 3)
    assert window_start(TODAY, 3) == date(2026, 9, 3)
    assert window_start(date(2026, 3, 31), 1) == date(2026, 2, 28)
    assert window_start(date(2026, 1, 15), 60) == date(2021, 1, 15)


def test_percentiles():
    values = [1, 3, 300, 4]
    assert percentile(values, 50) == 3
    assert percentile(values, 95) == 300
    assert percentile(list(range(1, 201)), 95) == 190
    assert percentile([], 95) is None


def sample_measurements(**overrides):
    m = Measurements(window_days=365)
    m.repos_total = 250
    m.repos_pushed = 2
    m.repo_commits = [("a", 250, True), ("b", 0, True), ("c", 10, False)]
    m.prs_in_window = 730
    m.pr_commit_counts = [1, 3, 300, 4]
    m.pr_review_counts = [0, 2, 2, 0]
    m.sizes = {"repository": 1000.0, "commit": 400.0, "pull_request": 2000.0, "review": 500.0}
    for k, v in overrides.items():
        setattr(m, k, v)
    return m


def test_each_estimate_line_is_computed_separately():
    m = sample_measurements()
    r = estimate_repositories(m, refreshes_per_day=6)
    assert (r.first_requests, r.first_bytes, r.daily_requests) == (3, 625_000, 18)
    assert r.daily_bytes == pytest.approx(2 / 365 * 1000 * 2.5)
    c = estimate_commits(m, refreshes_per_day=6)
    assert (c.first_requests, c.first_bytes, c.daily_requests) == (4, 260_000, 1)
    assert c.daily_bytes == pytest.approx(260 / 365 * 400 * 2.5)
    p = estimate_pull_requests(m, refreshes_per_day=6)
    assert (p.first_requests, p.first_bytes, p.daily_requests) == (10, 3_650_000, 12)
    assert p.daily_bytes == pytest.approx(10_000)
    # PR commits are capped at 250 (REST pulls/{n}/commits): 300 counts as 250.
    pc = estimate_pr_commits(m, refreshes_per_day=6)
    assert (pc.first_requests, pc.first_bytes, pc.daily_requests) == (1095, 47_085_000, 3)
    assert pc.daily_bytes == pytest.approx(129_000)
    rv = estimate_reviews(m, refreshes_per_day=6)
    assert (rv.first_requests, rv.first_bytes, rv.daily_requests) == (730, 912_500, 2)
    assert rv.daily_bytes == pytest.approx(2_500)


def test_a_missing_size_only_blanks_its_own_line():
    m = sample_measurements(sizes={"repository": 1000.0, "commit": 400.0,
                                   "pull_request": 2000.0})
    assert estimate_reviews(m, 6).first_bytes is None
    assert estimate_reviews(m, 6).first_requests == 730
    assert estimate_pull_requests(m, 6).first_bytes == 3_650_000


# --- measuring --------------------------------------------------------------------------


def test_counts_are_summed_across_pages():
    repos = ([repo(i, commits=i) for i in range(150)]
             + [repo(150, archived=True, pushed="2024-01-01T00:00:00Z"),
                repo(151, fork=True, commits=5, pushed=None)])
    client = FakeClient(repos)
    m = measure(client)
    assert m.repos_total == 152
    assert (m.repos_archived, m.repos_forks, m.repos_pushed) == (1, 1, 150)
    assert sum(c for _, c, _ in m.repo_commits) == sum(range(150)) + 5
    pages = client.graphql_calls("repositories(")
    assert [c[2]["first"] for c in pages] == [100, 100]
    assert pages[0][2]["since"] == "2025-12-03T00:00:00Z"
    assert pages[0][2]["org"] == "acme"


def test_history_is_queried_with_first_1():
    # GitHub requires first/last between 1 and 100; only totalCount is read.
    client = FakeClient([repo(0, commits=1)])
    measure(client)
    [(_, query, _)] = client.graphql_calls("repositories(")
    assert "history(first: 1, since: $since)" in query
    assert "nodes" not in query.split("history(")[1].split("}")[0]
    assert "totalCount" in query


def test_a_timed_out_page_is_retried_at_25_and_its_failing_repos_reported():
    repos = [repo(i, commits=1) for i in range(130)]
    client = FakeClient(repos, timeouts={(0, 100), (25, 25)})
    m = measure(client)
    sent = [(int(c[2].get("after") or 0), c[2]["first"], "history(" in c[1])
            for c in client.graphql_calls("repositories(")]
    assert sent == [(0, 100, True), (0, 25, True), (25, 25, True), (25, 25, False),
                    (50, 25, True), (75, 25, True), (100, 100, True)]
    assert m.history_failed == [f"hidden-repo-{i}" for i in range(25, 50)]
    assert m.repos_total == 130
    assert sum(c for _, c, _ in m.repo_commits) == 105


def test_pull_requests_counted_and_sampled():
    client = FakeClient([repo(0, commits=1)], pr_count=12_345)
    m = measure(client)
    assert m.prs_in_window == 12_345
    [(_, _, v)] = client.graphql_calls("issueCount")
    assert v["q"] == "org:acme type:pr created:>=2025-12-03"
    samples = client.graphql_calls("PullRequest")
    assert samples[0][2]["q"] == "org:acme type:pr created:>=2025-12-03 sort:created-desc"
    assert m.pr_commit_counts == [1, 3, 300, 4]
    assert m.pr_review_counts == [0, 2, 2, 0]


def test_pr_sample_percentiles_and_over_250_in_the_report():
    client = FakeClient([repo(0, commits=1)])
    text = render(measure(client))
    assert "median 3.5, 95th percentile 300, over 250: 1" in text


def test_both_budgets_are_read_and_reported_with_the_10_percent_rule():
    client = FakeClient([repo(0, commits=1)], limits={
        "core": RateLimit("core", 15000, 14000, 0.0),
        "graphql": RateLimit("graphql", 5000, 4990, 0.0)})
    m = measure(client)
    assert set(m.budgets) == {"core", "graphql"}
    text = render(m)
    assert "core: limit 15,000 an hour (x-ratelimit-resource: core), usable 13,500" in text
    assert "graphql: limit 5,000 an hour (x-ratelimit-resource: graphql), usable 4,500" in text


def test_record_sizes_from_rest_samples_with_overhead():
    client = FakeClient([repo(0, commits=7), repo(1, commits=1)])
    m = measure(client)
    commit = len(json.dumps({"sha": "a" * 40, "commit": {"message": SECRET_TEXT}},
                            separators=(",", ":")).encode())
    assert m.sizes["commit"] == commit
    gets = [c[1] for c in client.calls if c[0] == "get"]
    assert gets[0] == "/orgs/acme/repos"
    assert gets[1] == "/repos/acme/hidden-repo-0/commits"
    assert all(c[2]["per_page"] == 20 for c in client.calls if c[0] == "get")
    text = render(m)
    assert "x2.5" in text and "estimate" in text


def test_requests_stop_at_the_cap_and_say_so():
    repos = [repo(i, commits=1) for i in range(5000)]
    client = FakeClient(repos)
    m = measure(client, max_requests=20)
    assert len(client.calls) <= 20
    assert "request limit" in m.stopped
    assert "request limit" in render(m)


def test_a_budget_at_its_reserve_stops_the_run_with_partial_numbers():
    client = FakeClient([repo(i, commits=1) for i in range(300)], budget_after=2)
    m = measure(client)
    assert m.repos_total == 200
    assert "10%" in m.stopped


def test_output_has_no_record_contents():
    client = FakeClient([repo(i, commits=i + 1) for i in range(40)],
                        timeouts={(0, 100), (0, 25)})
    m = measure(client)
    assert len(m.history_failed) == 25
    text = render(m)
    assert "history timed out for 25 repositories" in text
    assert "hidden-repo" not in text
    assert SECRET_TEXT not in text
    assert "10 largest" in text
    assert "--show-names" in text
    named = render(measure(FakeClient([repo(0, commits=3)])), show_names=True)
    assert "hidden-repo-0" in named
    assert SECRET_TEXT not in named


def test_report_lists_every_item_and_other_sources_counts():
    client = FakeClient([repo(i, commits=i) for i in range(3)])
    text = render(measure(client))
    for needle in ["Repositories: 3", "Repositories other sources list: not available",
                   "archived", "forks",
                   "pushed within the window", "Default-branch commits within the window: 3",
                   "Pull requests created within the window: 500", "repositories:",
                   "default-branch commits:", "pull requests:", "pull-request commits:",
                   "reviews:", "volatile"]:
        assert needle in text, needle
    lines = [line for line in text.splitlines() if "first pull" in line]
    assert len(lines) == 5


def test_main_prints_the_report(secrets):
    client = FakeClient([repo(0, commits=1)])
    out, err = io.StringIO(), io.StringIO()
    code = sizing.main([], env={"GITHUB_ORG": "acme", "GITHUB_BACKFILL_MONTHS": "3"},
                       make_client=lambda s: client, today=TODAY, out=out, err=err,
                       other_counts=lambda: {"alpha": 10_000, "beta": 3})
    assert code == 0
    assert client.graphql_calls("repositories(")[0][2]["since"] == "2026-09-03T00:00:00Z"
    assert "Repositories: 1" in out.getvalue()
    assert ("Repositories other sources list: alpha 10,000 (current), beta 3 (current)"
            in out.getvalue())


def test_no_other_source_lists_repositories(secrets):
    out = io.StringIO()
    sizing.main([], env={"GITHUB_ORG": "acme"}, make_client=lambda s: FakeClient(
        [repo(0, commits=1)]), today=TODAY, out=out, err=io.StringIO(), other_counts=dict)
    assert "Repositories other sources list: none" in out.getvalue()


# --- Other sources' repository counts from the warehouse ---------------------------------


class FakeCursor:
    def __init__(self, conn) -> None:
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if self.conn.error:
            raise self.conn.error
        self.conn.executed.append((sql, params))

    def fetchall(self):
        return [("alpha", 4321)]


class FakeConnection:
    def __init__(self, error=None) -> None:
        self.error = error
        self.executed: list = []
        self.session: dict = {}
        self.closed = False

    def set_session(self, **kwargs):
        self.session.update(kwargs)

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = True


def test_other_repository_counts_are_read_only_from_current_presence():
    conn = FakeConnection()
    assert sizing.other_repository_counts(connect=lambda: conn) == {"alpha": 4321}
    [(sql, params)] = conn.executed
    assert sql.lstrip().upper().startswith("SELECT")
    assert "observations.presence_events" in sql and "disappeared" in sql
    assert "source <> %s" in sql and "GROUP BY source" in sql
    assert params == ("github", "repositories")
    assert conn.session.get("readonly") is True
    assert conn.closed


@pytest.mark.parametrize("failure", ["connect", "query", "secret"])
def test_other_repository_count_unavailable_is_not_fatal(failure):
    import psycopg2

    from data_dashboards.framework.secrets import SecretError

    def connect():
        if failure == "connect":
            raise psycopg2.OperationalError("could not translate host name")
        if failure == "secret":
            raise SecretError("secret 'etl_db_password' is not mounted")
        return FakeConnection(error=psycopg2.errors.UndefinedTable("no such table"))

    assert sizing.other_repository_counts(connect=connect) is None


def test_other_count_connection_has_statement_timeout_and_keepalives(monkeypatch):
    seen = {}

    def fake_connect(**kwargs):
        seen.update(kwargs)
        return FakeConnection()

    monkeypatch.setattr(sizing, "warehouse_dsn", lambda: {"host": "postgres", "dbname": "legacy"})
    monkeypatch.setattr(sizing.psycopg2, "connect", fake_connect)
    assert sizing.other_repository_counts() == {"alpha": 4321}
    assert seen["host"] == "postgres"
    assert seen["connect_timeout"] == 5
    assert seen["options"] == "-c statement_timeout=10000 -c lock_timeout=2000"
    assert (seen["keepalives"], seen["keepalives_idle"], seen["keepalives_interval"],
            seen["keepalives_count"]) == (1, 5, 2, 2)


@pytest.mark.parametrize("error", ["QueryCanceled", "OperationalError"])
def test_other_count_query_cancelled_or_dropped_returns_none(error):
    import psycopg2

    exc = (psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
           if error == "QueryCanceled" else psycopg2.OperationalError("server closed"))
    conn = FakeConnection(error=exc)
    assert sizing.other_repository_counts(connect=lambda: conn) is None
    assert conn.closed


def test_other_count_unavailable_prints_not_available(secrets):
    out = io.StringIO()
    code = sizing.main([], env={"GITHUB_ORG": "acme"}, make_client=lambda s: FakeClient(
        [repo(0, commits=1)]), today=TODAY, out=out, err=io.StringIO(), other_counts=lambda: None)
    assert code == 0
    assert "Repositories other sources list: not available" in out.getvalue()


def test_no_fixed_tenant_numbers_in_the_module():
    import inspect

    assert "10,239" not in inspect.getsource(sizing)


# --- stops that aren't failures, and failures that leak nothing --------------------------


def test_the_clients_request_cap_is_a_stop_with_partial_numbers(secrets):
    from data_dashboards.sources.github.client import RequestCapReached

    client = FakeClient([repo(0, commits=1)],
                        fail=lambda kind, arg: RequestCapReached() if kind == "count" else None)
    out = io.StringIO()
    code = sizing.main([], env={"GITHUB_ORG": "acme"}, make_client=lambda s: client,
                       today=TODAY, out=out, err=io.StringIO(), other_counts=lambda: None)
    assert code == 3
    assert "Repositories: 1" in out.getvalue()
    assert "request limit (600 requests)" in out.getvalue()


def test_a_budget_reserve_stop_exits_3_with_partial_numbers(secrets):
    client = FakeClient([repo(i, commits=1) for i in range(300)], budget_after=2)
    out = io.StringIO()
    code = sizing.main([], env={"GITHUB_ORG": "acme"}, make_client=lambda s: client,
                       today=TODAY, out=out, err=io.StringIO(), other_counts=lambda: None)
    assert code == 3
    assert "Repositories: 200" in out.getvalue()
    assert "10% reserve" in out.getvalue()


def test_an_incomplete_part_without_a_stop_still_exits_0(secrets):
    client = FakeClient([repo(0, commits=1)],
                        fail=lambda kind, v: GraphQLTimeout([{"message": "timeout"}])
                        if kind == "sample" else None)
    code = sizing.main([], env={"GITHUB_ORG": "acme"}, make_client=lambda s: client,
                       today=TODAY, out=io.StringIO(), err=io.StringIO(),
                       other_counts=lambda: None)
    assert code == 0


def test_requests_used_is_what_was_sent_not_what_was_attempted():
    class Overcounting(FakeClient):
        # Like ApiClient, whose stats count an attempt the cap refused.
        def stats(self):
            return RequestStats(requests=len(self.calls) + 1)

    client = Overcounting([repo(i, commits=1) for i in range(5000)])
    m = measure(client, max_requests=20)
    assert m.requests == len(client.calls) == 20
    assert "Requests used: 20 (limit 600)" in render(m)


def test_the_real_client_gets_the_600_request_cap(secrets):
    settings = load_settings({"GITHUB_ORG": "acme"})
    assert sizing._make_client(settings).max_requests == 600


def test_a_page_that_times_out_even_without_commit_counts_doesnt_end_the_run():
    client = FakeClient([repo(i, commits=1) for i in range(130)], timeouts={(0, 100), (25, 25)},
                        fail=lambda kind, v: GraphQLTimeout([{"message": "timeout"}])
                        if kind == "names" else None)
    m = measure(client)
    assert m.repos_total == 25
    assert m.prs_in_window == 500
    assert m.pr_commit_counts
    assert "repository" in " ".join(m.notes)
    assert not m.failed and m.stopped is None
    assert "repository listing" in render(m)


def test_a_pr_sample_timeout_stops_only_the_sample():
    client = FakeClient([repo(0, commits=1)],
                        fail=lambda kind, v: GraphQLTimeout([{"message": "timeout"}])
                        if kind == "sample" else None)
    m = measure(client)
    assert [c[2]["first"] for c in client.graphql_calls("PullRequest")] == [100, 25]
    assert m.pr_commit_counts == []
    assert "commit" in m.sizes
    assert not m.failed
    assert "pull-request sample" in " ".join(m.notes)


@pytest.mark.parametrize("error", [
    RuntimeError("pagination for hidden-repo-0 did not advance"),
    requests.ConnectionError("https://api.github.com/repos/acme/hidden-repo-0/commits"),
    ValueError("Expecting value: hidden-repo-0"),
])
def test_an_unexpected_error_prints_only_its_type(secrets, error):
    client = FakeClient([repo(0, commits=1)],
                        fail=lambda kind, arg: error if kind == "get" else None)
    out, err = io.StringIO(), io.StringIO()
    code = sizing.main([], env={"GITHUB_ORG": "acme"}, make_client=lambda s: client,
                       today=TODAY, out=out, err=err, other_counts=lambda: None)
    assert code == 1
    text = out.getvalue() + err.getvalue()
    assert "hidden-repo" not in text
    assert type(error).__name__ in text


def test_urls_in_log_lines_are_hidden_during_the_command(secrets, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    url = "https://api.github.com/repos/acme/hidden-repo-0/commits"

    class LoggingClient(FakeClient):
        def get(self, path, params=None):
            logging.getLogger("data_dashboards.framework.http").warning(
                "HTTP %s from %s; retrying in %.1fs", 502, url, 2.0)
            logging.getLogger("urllib3.connectionpool").warning("Retrying %s", url)
            return super().get(path, params)

    sizing.main([], env={"GITHUB_ORG": "acme"},
                make_client=lambda s: LoggingClient([repo(0, commits=1)]), today=TODAY,
                out=io.StringIO(), err=io.StringIO(), other_counts=lambda: None)
    assert "HTTP 502 from" in caplog.text
    assert "hidden-repo" not in caplog.text
    caplog.clear()
    # Only during the command: other sources' log lines are left alone afterwards.
    logging.getLogger("data_dashboards.framework.http").warning("HTTP 502 from %s", url)
    assert url in caplog.text
