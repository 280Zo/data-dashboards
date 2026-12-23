"""GitHub collector (plan 2026-12-04-github-collector): repositories with presence, pull
requests (per-repository backfill, then one org-wide search), default-branch commits (by head
moves), stored with fixed field lists and no commit messages, names or email addresses."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from data_dashboards.framework.http import ApiError, RequestStats
from data_dashboards.framework.raw_store import content_hash
from data_dashboards.framework.runs import CollectionRun
from data_dashboards.sources.github import collect as mod
from data_dashboards.sources.github.client import (
    BudgetReserved,
    GraphQLTimeout,
    NotEntitled,
    RequestCapReached,
)

ORG = "acme"
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
WINDOW = "2025-12-08T00:00:00Z"


def repo(rid, name, pushed="2026-12-08T10:00:00Z", **over):
    record = {"id": rid, "node_id": f"R_{rid}", "name": name, "full_name": f"{ORG}/{name}",
              "owner": {"login": ORG, "id": 1}, "description": "text", "default_branch": "main",
              "archived": False, "disabled": False, "fork": False, "visibility": "private",
              "created_at": "2024-01-01T00:00:00Z", "pushed_at": pushed,
              "updated_at": "2026-12-08T10:00:00Z", "stargazers_count": 3, "size": 100}
    record.update(over)
    return record


def commit(sha, date="2026-12-01T00:00:00Z", login="dev1", parents=1):
    return {"sha": sha, "node_id": f"C_{sha}", "html_url": f"https://github.com/{sha}",
            "commit": {"author": {"name": "Dev One", "email": "dev1@example.com", "date": date},
                       "committer": {"name": "GitHub", "email": "noreply@github.com",
                                     "date": date},
                       "message": "fix\n\nCo-authored-by: Someone <someone@example.com>\n"
                                  "token=ghp_notarealtoken",
                       "tree": {"sha": "t"}, "verification": {"verified": False}},
            "author": {"login": login, "id": 7, "avatar_url": "https://x"},
            "committer": {"login": "web-flow", "id": 8},
            "parents": [{"sha": f"p{i}"} for i in range(parents)]}


def pull(pid, number, updated="2026-12-01T00:00:00Z", merged=None, state="closed",
         user="dev1", merge_sha="m1"):
    return {"id": pid, "number": number, "state": state, "draft": False, "title": "Title",
            "body": "body text", "created_at": "2026-11-01T00:00:00Z", "updated_at": updated,
            "closed_at": merged, "merged_at": merged, "merge_commit_sha": merge_sha,
            "base": {"ref": "main", "sha": "b"}, "head": {"ref": "feature/x", "sha": "h"},
            "user": {"login": user, "id": 9}, "labels": [{"name": "bug"}]}


def search_node(pid, number, repo_id, updated="2026-12-08T11:00:00Z", **over):
    node = {"databaseId": pid, "number": number, "state": "OPEN", "isDraft": False,
            "createdAt": "2026-12-08T09:00:00Z", "updatedAt": updated, "closedAt": None,
            "mergedAt": None, "mergeCommit": None, "baseRefName": "main",
            "headRefName": "feature/y", "author": {"__typename": "User", "login": "dev2"},
            "repository": {"databaseId": repo_id}}
    node.update(over)
    return node


class Response:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


class FakeClient:
    """Routes the collector's calls by path. Each request (a call, or a later page of a
    listing, 100 records a page) counts as one, and moves `time` on by seconds_per_request."""

    def __init__(self, repos, pulls=None, commits=None, heads=None, compares=None,
                 searches=None, errors=None, budget_after=None, seconds_per_request=0.0):
        self.repos = repos
        self.pulls = pulls or {}
        self.commits = commits or {}
        self.heads = heads or {}
        self.compares = compares or {}
        # list of (query substring match ignored) answers: callable(variables) -> search dict
        self.searches = searches
        self.errors = errors or {}
        self.budget_after = budget_after
        self.seconds_per_request = seconds_per_request
        self.time = 0.0
        self.calls: list = []

    def stats(self):
        return RequestStats(requests=len(self.calls))

    def _call(self, kind, path, params=None):
        if self.budget_after is not None and len(self.calls) >= self.budget_after:
            raise BudgetReserved("core", 0)
        self.calls.append((kind, path, params))
        self.time += self.seconds_per_request
        err = self.errors.get(path)
        if err is not None and kind != "page":
            raise err

    def paginate(self, path, params=None, before_page=None):
        self._call("paginate", path, params)
        compare = "/compare/" in path
        if path == f"/orgs/{ORG}/repos":
            records = self.repos
        elif path.endswith("/pulls"):
            records = self.pulls.get(path.split("/")[3], [])
        elif compare:
            records = self.compares[path]
        elif path.endswith("/commits"):
            records = self.commits.get(path.split("/")[3], [])
        else:
            raise AssertionError(path)
        start = (params or {}).get("page", 1)
        pages = [records[i:i + 100] for i in range(0, len(records), 100)] or [[]]
        for number, page in enumerate(pages[start - 1:], start):
            if number > start:
                if before_page is not None:
                    before_page()
                self._call("page", path, {"page": number})
            if compare:
                yield {"status": "ahead", "commits": page}
            else:
                yield from page

    def get(self, path, params=None):
        self._call("get", path, params)
        name = path.split("/")[3]
        return Response({"ref": "refs/heads/main", "object": {"sha": self.heads[name]}})

    def graphql(self, query, variables=None):
        self._call("graphql", "/graphql", variables)
        return {"search": self.searches(variables)}


class Store:
    def __init__(self):
        self.rows: dict[str, list] = {}
        self.listings: list = []
        self.cursors: dict = {}
        self.runs: dict[str, CollectionRun] = {}
        self.events: list = []
        self.known: dict[str, set] = {}
        self.volatile: dict[str, frozenset] = {}
        self.activity: list = []


class FakeConn:
    def __init__(self, store):
        self.store = store

    def commit(self):
        self.store.events.append("commit")

    def rollback(self):
        self.store.events.append("rollback")


@pytest.fixture
def store(monkeypatch):
    s = Store()
    pending: dict = {"rows": [], "cursors": {}}

    def store_raw(conn, source, dataset, rows, volatile_keys=frozenset()):
        assert source == "github"
        s.volatile[dataset] = volatile_keys
        rows = list(rows)
        pending["rows"].extend((dataset, r) for r in rows)
        return len(rows)

    def record_listing(conn, **kw):
        s.listings.append(kw)
        return []

    @contextmanager
    def collection_run(conn, run_id, source, dataset):
        run = CollectionRun(run_id, source, dataset)
        s.runs[dataset] = run
        yield run

    def set_cursor(conn, source, key, value):
        assert source == "github"
        pending["cursors"][key] = value

    class Conn(FakeConn):
        def commit(self):
            for dataset, row in pending["rows"]:
                s.rows.setdefault(dataset, []).append(row)
            s.cursors.update(pending["cursors"])
            pending["rows"].clear()
            pending["cursors"].clear()
            super().commit()

        def rollback(self):
            pending["rows"].clear()
            pending["cursors"].clear()
            super().rollback()

    s.conn = Conn(s)
    monkeypatch.setattr(mod, "store_raw", store_raw)
    monkeypatch.setattr(mod, "record_listing", record_listing)
    monkeypatch.setattr(mod, "collection_run", collection_run)
    monkeypatch.setattr(mod, "get_cursor", lambda conn, source, key: s.cursors.get(key))
    monkeypatch.setattr(mod, "set_cursor", set_cursor)
    monkeypatch.setattr(mod, "known_scopes",
                        lambda conn, source, dataset: s.known.get(dataset, set()))
    monkeypatch.setattr(mod, "record_activity", lambda conn, run_id, records: s.activity.extend(
        (r["id"], r["pushed_at"], r["updated_at"]) for r in records))
    return s


PROGRAMMING_ERRORS = ("TypeError", "AttributeError", "NameError", "UnboundLocalError")


def programming_errors(records) -> list[str]:
    """Log lines where the collector caught a bug of its own (or of a fake) and carried on:
    a repository's "failed: TypeError" warning, or a phase's exception."""
    found = []
    for r in records:
        text = r.getMessage()
        if r.exc_info and r.exc_info[0].__name__ in PROGRAMMING_ERRORS:
            found.append(f"{text}: {r.exc_info[0].__name__}")
        elif "failed:" in text and text.rsplit(" ", 1)[-1] in PROGRAMMING_ERRORS:
            found.append(text)
    return found


@pytest.fixture(autouse=True)
def no_swallowed_bugs(caplog):
    yield
    assert not programming_errors(caplog.records)


def run(store, client, now=NOW, **kw):
    # Time passes only as the fake client answers (seconds_per_request).
    kw.setdefault("monotonic", lambda: client.time)
    return mod.collect(store.conn, client, "run1", now, org=ORG, months=12, **kw)


def payloads(store, dataset):
    return [r["payload"] for r in store.rows.get(dataset, [])]


def search_answer(nodes, count=None):
    return {"issueCount": len(nodes) if count is None else count,
            "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}


def backfilled(store, *repos):
    """Cursors as after a finished first run: search started, every repository backfilled."""
    store.cursors["pull_requests:search"] = "2026-12-08T08:00:00Z"
    for r in repos:
        store.cursors[f"pull_requests:backfill:{r['id']}"] = "2026-12-08T08:00:00Z"


# --- records: fixed fields, no people details ---

def test_repository_record_keeps_only_the_field_list():
    assert mod.repository_record(repo(1, "app")) == {
        "id": 1, "name": "app", "full_name": "acme/app", "default_branch": "main",
        "archived": False, "disabled": False, "fork": False, "visibility": "private",
        "created_at": "2024-01-01T00:00:00Z", "pushed_at": "2026-12-08T10:00:00Z",
        "updated_at": "2026-12-08T10:00:00Z"}


def test_commit_record_never_keeps_message_names_or_emails():
    record = mod.commit_record(commit("abc", parents=2), 5)
    assert record == {"sha": "abc", "repository_id": 5,
                      "author_date": "2026-12-01T00:00:00Z",
                      "committer_date": "2026-12-01T00:00:00Z",
                      "author_login": "dev1", "committer_login": "web-flow", "parent_count": 2}
    text = json.dumps(record)
    for leaked in ("Dev One", "dev1@example.com", "noreply@github.com", "Co-authored-by",
                   "ghp_notarealtoken", "fix", "message", "email"):
        assert leaked not in text


def test_commit_without_github_users_keeps_null_logins():
    c = commit("abc")
    c["author"] = None
    c["committer"] = None
    record = mod.commit_record(c, 5)
    assert record["author_login"] is None and record["committer_login"] is None


def test_pull_request_record_keeps_only_the_field_list():
    assert mod.pull_request_record(pull(11, 3, merged="2026-12-02T00:00:00Z"), 5) == {
        "id": 11, "number": 3, "repository_id": 5, "state": "closed", "draft": False,
        "created_at": "2026-11-01T00:00:00Z", "updated_at": "2026-12-01T00:00:00Z",
        "closed_at": "2026-12-02T00:00:00Z", "merged_at": "2026-12-02T00:00:00Z",
        "merge_commit_sha": "m1", "base_ref": "main", "head_ref": "feature/x",
        "user_login": "dev1"}


def test_unmerged_pull_request_has_no_merge_commit_sha():
    # REST gives a test-merge sha that changes on every push; GraphQL gives none.
    assert mod.pull_request_record(pull(11, 3, state="open"), 5)["merge_commit_sha"] is None


@pytest.mark.parametrize("graphql, rest", [
    (dict(state="MERGED", mergedAt="2026-12-02T00:00:00Z", closedAt="2026-12-02T00:00:00Z",
          mergeCommit={"oid": "m1"}),
     dict(state="closed", merged="2026-12-02T00:00:00Z")),
    (dict(state="OPEN", author={"__typename": "Bot", "login": "dependabot"}),
     dict(state="open", user="dependabot[bot]")),
])
def test_search_and_rest_records_are_identical(graphql, rest):
    node = search_node(11, 3, 5, updated="2026-12-01T00:00:00Z",
                       createdAt="2026-11-01T00:00:00Z", headRefName="feature/x",
                       author=graphql.pop("author", {"__typename": "User", "login": "dev1"}),
                       **graphql)
    rest_pr = pull(11, 3, state=rest["state"], merged=rest.get("merged"),
                   user=rest.get("user", "dev1"))
    assert mod.pull_request_from_search(node) == mod.pull_request_record(rest_pr, 5)


def test_a_push_is_not_a_new_repository_version():
    # Owner ruling 2026-12-08: pushed_at and updated_at change on every push; the latest
    # values go to ops.github_repository_activity instead.
    keys = mod.VOLATILE_KEYS["repositories"]
    a = mod.repository_record(repo(1, "app"))
    h = lambda r: content_hash("repositories", "1", r, keys)  # noqa: E731
    assert h(a) == h({**a, "pushed_at": "2026-12-09T00:00:00Z",
                      "updated_at": "2026-12-09T00:00:00Z"})
    assert h(a) != h({**a, "archived": True})
    assert h(a) != h({**a, "full_name": "acme/renamed"})


def test_pull_request_updated_at_alone_is_not_a_new_version():
    keys = mod.VOLATILE_KEYS["pull_requests"]
    a = mod.pull_request_record(pull(11, 3), 5)
    h = lambda r: content_hash("pull_requests", "11", r, keys)  # noqa: E731
    assert h(a) == h({**a, "updated_at": "2026-12-09T00:00:00Z"})
    assert h(a) != h({**a, "state": "open"})
    assert mod.VOLATILE_KEYS["commits"] == frozenset()


def test_each_dataset_is_stored_with_its_own_volatile_keys(store):
    client = FakeClient([repo(5, "app")], pulls={"app": [pull(11, 3)]}, heads={"app": "h"},
                        commits={"app": [commit("h")]})
    run(store, client)
    assert store.volatile == {"repositories": frozenset({"pushed_at", "updated_at"}),
                              "pull_requests": frozenset({"updated_at"}),
                              "commits": frozenset()}


def test_the_latest_push_times_are_recorded_for_every_listed_repository(store):
    client = FakeClient([repo(5, "app"), repo(6, "old", archived=True,
                                              pushed="2024-01-01T00:00:00Z")],
                        heads={"app": "h"})
    run(store, client)
    assert store.activity == [
        (5, "2026-12-08T10:00:00Z", "2026-12-08T10:00:00Z"),
        (6, "2024-01-01T00:00:00Z", "2026-12-08T10:00:00Z")]


def test_a_push_still_triggers_the_commit_pull(store):
    # The stored version keeps the old pushed_at; the trigger reads the listing's.
    r = repo(5, "app", pushed="2026-12-08T11:00:00Z")
    backfilled(store, r)
    store.cursors["commits:5"] = json.dumps({"head": "h1", "pushed_at": "2026-12-08T10:00:00Z"})
    client = FakeClient([r], heads={"app": "h1"}, searches=lambda v: search_answer([]))
    run(store, client)
    assert ("get", "/repos/acme/app/git/ref/heads/main", None) in client.calls


# --- repositories ---

def test_repositories_are_listed_with_presence_by_id(store):
    client = FakeClient([repo(1, "app"), repo(2, "old", archived=True),
                         repo(3, "off", disabled=True)], heads={"app": "h"})
    result = run(store, client)
    assert result["repositories"]["status"] == "success"
    listing = [x for x in store.listings if x["dataset"] == "repositories"]
    assert len(listing) == 1
    assert listing[0]["scope_id"] == ORG and listing[0]["complete"] is True
    assert set(listing[0]["current"]) == {"1", "2", "3"}
    assert [r["natural_id"] for r in store.rows["repositories"]] == ["1", "2", "3"]
    assert all(set(p) == set(mod.REPOSITORY_FIELDS) for p in payloads(store, "repositories"))


def test_renamed_repository_keeps_its_id(store):
    run(store, FakeClient([repo(1, "app")], heads={"app": "h"}))
    store.rows.clear()
    run(store, FakeClient([repo(1, "app-renamed")], searches=lambda v: search_answer([])),
        now=NOW + timedelta(hours=4))
    [row] = store.rows["repositories"]
    assert row["natural_id"] == "1" and row["payload"]["full_name"] == "acme/app-renamed"


def test_an_empty_listing_after_a_full_one_marks_nothing_gone(store):
    store.known = {"repositories": {ORG}}
    result = run(store, FakeClient([]))
    assert (result["repositories"]["status"], result["repositories"]["error_class"]) == (
        "skipped", "no_repositories")
    assert not [x for x in store.listings if x["dataset"] == "repositories"]


def test_repositories_listing_stopped_by_the_budget_records_no_listing(store):
    result = run(store, FakeClient([repo(1, "app")], budget_after=0))
    assert (result["repositories"]["status"], result["repositories"]["error_class"]) == (
        "skipped", "budget_reserved")
    assert not store.listings
    # Without this run's listing there is nothing to pull commits for.
    assert result["commits"]["error_class"] == "repositories_unavailable"


def test_no_permission_for_the_org_is_not_entitled(store):
    client = FakeClient([], errors={f"/orgs/{ORG}/repos": NotEntitled(403, "u", "denied")})
    result = run(store, client)
    assert (result["repositories"]["status"], result["repositories"]["error_class"]) == (
        "skipped", "not_entitled")


# --- pull requests ---

def test_first_run_backfills_each_repository_to_the_window_and_starts_the_search(store):
    old = pull(1, 1, updated="2025-11-30T00:00:00Z")
    client = FakeClient([repo(5, "app")],
                        pulls={"app": [pull(3, 3, updated="2026-12-05T00:00:00Z"),
                                       pull(2, 2, updated="2026-01-01T00:00:00Z"), old],
                               },
                        commits={"app": []}, heads={"app": "h1"},
                        searches=lambda v: pytest.fail("no search on the first run"))
    result = run(store, client)
    assert result["pull_requests"]["status"] == "success"
    assert [p["id"] for p in payloads(store, "pull_requests")] == [3, 2]
    [(kind, path, params)] = [c for c in client.calls if c[1].endswith("/pulls")]
    assert path == "/repos/acme/app/pulls"
    assert params == {"state": "all", "sort": "updated", "direction": "desc"}
    assert store.cursors["pull_requests:backfill:5"] == "2026-12-08T12:00:00Z"
    assert store.cursors["pull_requests:search"] == "2026-12-08T12:00:00Z"
    assert all(r["scope_id"] == "5" and r["natural_id"] == str(r["payload"]["id"])
               for r in store.rows["pull_requests"])


def test_later_runs_use_one_org_search_and_no_repository_calls(store):
    r = repo(5, "app")
    backfilled(store, r)
    store.cursors["commits:5"] = json.dumps({"head": "h1", "pushed_at": r["pushed_at"]})
    queries = []

    def searches(variables):
        queries.append(variables)
        return search_answer([search_node(21, 4, 5)])

    client = FakeClient([r], searches=searches)
    result = run(store, client)
    assert result["pull_requests"]["status"] == "success"
    assert [c[0] for c in client.calls] == ["paginate", "graphql"]
    assert queries[0]["q"] == ("org:acme is:pr "
                               "updated:2026-12-08T07:50:00Z..2026-12-08T12:00:00Z")
    [row] = store.rows["pull_requests"]
    assert row["natural_id"] == "21" and row["scope_id"] == "5"
    assert store.cursors["pull_requests:search"] == "2026-12-08T12:00:00Z"


def test_a_search_over_github_s_1000_limit_is_split(store):
    r = repo(5, "app")
    backfilled(store, r)
    store.cursors["commits:5"] = json.dumps({"head": "h1", "pushed_at": r["pushed_at"]})
    seen = []

    def searches(variables):
        seen.append(variables["q"])
        span = variables["q"].split("updated:")[1]
        start, end = (datetime.fromisoformat(x.replace("Z", "+00:00"))
                      for x in span.split(".."))
        if end - start > timedelta(hours=2):
            return search_answer([], count=1500)
        return search_answer([search_node(len(seen), 1, 5)])

    result = run(store, FakeClient([r], searches=searches))
    assert result["pull_requests"]["status"] == "success"
    # 4h10m window: too many, so halves (2h05m: too many), then quarters.
    assert len(store.rows["pull_requests"]) == 4
    assert store.cursors["pull_requests:search"] == "2026-12-08T12:00:00Z"


def test_a_search_still_over_the_limit_at_the_smallest_window_is_noted(store, monkeypatch):
    monkeypatch.setattr(mod, "MIN_SEARCH_WINDOW", timedelta(hours=8))
    r = repo(5, "app")
    backfilled(store, r)
    store.cursors["commits:5"] = json.dumps({"head": "h1", "pushed_at": r["pushed_at"]})
    result = run(store, FakeClient([r], searches=lambda v: search_answer(
        [search_node(1, 1, 5)], count=1001)))
    assert result["pull_requests"]["status"] == "success"
    assert "search_capped" in result["pull_requests"]["error_class"]


def test_a_search_page_that_times_out_is_asked_again_smaller(store):
    r = repo(5, "app")
    backfilled(store, r)
    store.cursors["commits:5"] = json.dumps({"head": "h1", "pushed_at": r["pushed_at"]})
    sizes = []

    def searches(variables):
        sizes.append(variables["first"])
        if variables["first"] == 100:
            raise GraphQLTimeout([{"message": "timeout"}])
        return search_answer([search_node(1, 1, 5)])

    assert run(store, FakeClient([r], searches=searches))["pull_requests"]["status"] == "success"
    assert sizes == [100, 25]


def test_budget_mid_backfill_keeps_finished_repositories_and_resumes(store):
    repos = [repo(i, f"r{i}", pushed="2024-01-01T00:00:00Z") for i in (1, 2, 3)]
    pulls = {f"r{i}": [pull(100 + i, 1)] for i in (1, 2, 3)}
    # listing, r1 pulls, then the reserve.
    first = run(store, FakeClient(repos, pulls=pulls, budget_after=2))
    assert first["pull_requests"]["status"] == "success"
    assert "budget_reserved" in first["pull_requests"]["error_class"]
    assert "pull_requests:backfill:1" in store.cursors
    assert "pull_requests:backfill:2" not in store.cursors
    assert [p["id"] for p in payloads(store, "pull_requests")] == [101]

    client = FakeClient(repos, pulls=pulls,
                        searches=lambda v: search_answer([]))
    second = run(store, client, now=NOW + timedelta(hours=4))
    assert second["pull_requests"]["error_class"] in (None, "")
    pulled = [c[1] for c in client.calls if c[1].endswith("/pulls")]
    assert pulled == ["/repos/acme/r2/pulls", "/repos/acme/r3/pulls"]


def test_out_of_time_backfill_pauses_but_the_search_still_runs(store):
    repos = [repo(i, f"r{i}", pushed="2024-01-01T00:00:00Z") for i in (1, 2)]
    store.cursors["pull_requests:search"] = "2026-12-08T08:00:00Z"
    searched = []
    client = FakeClient(repos, pulls={"r1": [], "r2": []}, seconds_per_request=60,
                        searches=lambda v: searched.append(v) or search_answer([]))
    # Listing and search take 2 minutes, r1 a third: the 150 s allowance ends before r2.
    result = run(store, client, budget_seconds=150)
    assert searched
    assert result["pull_requests"]["status"] == "success"
    notes = result["pull_requests"]["error_class"].split(";")
    assert "time_budget_reached" in notes and "backfill_in_progress" in notes
    assert "pull_requests:backfill:1" in store.cursors
    assert "pull_requests:backfill:2" not in store.cursors


def test_one_repository_failing_does_not_stop_the_others(store):
    repos = [repo(1, "r1", pushed="2024-01-01T00:00:00Z"),
             repo(2, "r2", pushed="2024-01-01T00:00:00Z")]
    client = FakeClient(repos, pulls={"r2": [pull(7, 1)]},
                        errors={"/repos/acme/r1/pulls": ApiError(500, "u")})
    with pytest.raises(mod.CollectionFailed) as err:
        run(store, client)
    result = err.value.results
    assert err.value.failed == ["pull_requests"]
    assert result["pull_requests"]["status"] == "failure"
    assert result["pull_requests"]["error_class"] == "failed_repositories:1"
    assert "pull_requests:backfill:2" in store.cursors
    assert [p["id"] for p in payloads(store, "pull_requests")] == [7]


def test_disabled_repositories_get_no_calls(store):
    client = FakeClient([repo(1, "off", disabled=True)])
    run(store, client)
    assert [c[1] for c in client.calls] == [f"/orgs/{ORG}/repos"]


# --- commits ---

def test_first_commit_pull_lists_the_head_back_to_the_window(store):
    r = repo(5, "app")
    client = FakeClient([r], pulls={"app": []}, heads={"app": "h2"},
                        commits={"app": [commit("h2"), commit("h1")]})
    result = run(store, client)
    assert result["commits"]["status"] == "success"
    calls = [c for c in client.calls if "/git/" in c[1] or c[1].endswith("/commits")]
    assert calls == [("get", "/repos/acme/app/git/ref/heads/main", None),
                     ("paginate", "/repos/acme/app/commits", {"sha": "h2", "since": WINDOW})]
    assert [r["natural_id"] for r in store.rows["commits"]] == ["5:h2", "5:h1"]
    assert all(r["scope_id"] == "5" for r in store.rows["commits"])
    assert json.loads(store.cursors["commits:5"]) == {"head": "h2",
                                                      "pushed_at": "2026-12-08T10:00:00Z"}
    # Commits have no presence: nothing claims a commit is gone.
    assert not [x for x in store.listings if x["dataset"] == "commits"]


def test_stored_commits_never_hold_messages_names_or_emails(store):
    client = FakeClient([repo(5, "app")], pulls={"app": []}, heads={"app": "h2"},
                        commits={"app": [commit("h2")]})
    run(store, client)
    text = json.dumps(payloads(store, "commits"))
    for leaked in ("Dev One", "@example.com", "noreply@github.com", "Co-authored-by",
                   "ghp_notarealtoken"):
        assert leaked not in text


def test_unchanged_pushed_at_makes_no_commit_call(store):
    r = repo(5, "app")
    backfilled(store, r)
    store.cursors["commits:5"] = json.dumps({"head": "h1", "pushed_at": r["pushed_at"]})
    client = FakeClient([r], searches=lambda v: search_answer([]))
    run(store, client)
    assert not [c for c in client.calls if "/repos/" in c[1]]


def test_a_moved_head_is_compared_with_the_last_one(store):
    r = repo(5, "app", pushed="2026-12-08T11:00:00Z")
    backfilled(store, r)
    store.cursors["commits:5"] = json.dumps({"head": "h1",
                                             "pushed_at": "2026-12-08T10:00:00Z"})
    client = FakeClient([r], heads={"app": "h3"}, searches=lambda v: search_answer([]),
                        compares={"/repos/acme/app/compare/h1...h3": [commit("h2"),
                                                                      commit("h3")]})
    run(store, client)
    assert [r["natural_id"] for r in store.rows["commits"]] == ["5:h2", "5:h3"]
    assert json.loads(store.cursors["commits:5"])["head"] == "h3"


def test_a_push_to_another_branch_only_updates_the_cursor(store):
    r = repo(5, "app", pushed="2026-12-08T11:00:00Z")
    backfilled(store, r)
    store.cursors["commits:5"] = json.dumps({"head": "h1",
                                             "pushed_at": "2026-12-08T10:00:00Z"})
    client = FakeClient([r], heads={"app": "h1"}, searches=lambda v: search_answer([]))
    run(store, client)
    assert [c[1] for c in client.calls if "/repos/" in c[1]] == [
        "/repos/acme/app/git/ref/heads/main"]
    assert json.loads(store.cursors["commits:5"]) == {"head": "h1",
                                                      "pushed_at": "2026-12-08T11:00:00Z"}


def test_force_push_lists_again_and_keeps_stored_commits(store):
    r = repo(5, "app", pushed="2026-12-08T11:00:00Z")
    backfilled(store, r)
    store.cursors["commits:5"] = json.dumps({"head": "gone",
                                             "pushed_at": "2026-12-08T10:00:00Z"})
    client = FakeClient([r], heads={"app": "n1"}, searches=lambda v: search_answer([]),
                        commits={"app": [commit("n1")]},
                        errors={"/repos/acme/app/compare/gone...n1": ApiError(404, "u")})
    result = run(store, client)
    assert result["commits"]["status"] == "success"
    assert ("paginate", "/repos/acme/app/commits", {"sha": "n1", "since": WINDOW}) in client.calls
    assert [r["natural_id"] for r in store.rows["commits"]] == ["5:n1"]
    assert not [x for x in store.listings if x["dataset"] == "commits"]


@pytest.mark.parametrize("status, note", [(409, "empty_repositories:1"),
                                          (404, "no_default_branch:1")])
def test_empty_repository_or_missing_branch_is_skipped_with_a_note(store, status, note):
    r = repo(5, "app")
    client = FakeClient([r], pulls={"app": []},
                        errors={"/repos/acme/app/git/ref/heads/main": ApiError(status, "u")})
    result = run(store, client)
    assert result["commits"]["status"] == "success"
    assert note in result["commits"]["error_class"]
    assert json.loads(store.cursors["commits:5"]) == {"head": None,
                                                      "pushed_at": r["pushed_at"]}


def test_repository_without_a_default_branch_is_not_asked(store):
    client = FakeClient([repo(5, "app", default_branch=None)], pulls={"app": []})
    result = run(store, client)
    assert result["commits"]["status"] == "success"
    assert not [c for c in client.calls if "/git/" in c[1]]


def test_blocked_repository_is_skipped_not_failed(store):
    client = FakeClient([repo(5, "app")], pulls={"app": []},
                        errors={"/repos/acme/app/git/ref/heads/main": ApiError(451, "u")})
    result = run(store, client)
    assert result["commits"]["status"] == "success"
    assert "blocked_repositories:1" in result["commits"]["error_class"]
    assert "commits:5" not in store.cursors


def test_every_repository_denied_is_not_entitled(store):
    client = FakeClient([repo(5, "app")], pulls={"app": []},
                        errors={"/repos/acme/app/git/ref/heads/main":
                                NotEntitled(403, "u", "Resource not accessible by integration")})
    result = run(store, client)
    assert (result["commits"]["status"], result["commits"]["error_class"]) == (
        "skipped", "not_entitled")


def test_archived_and_long_idle_repositories_get_no_commit_calls(store):
    client = FakeClient([repo(1, "old", archived=True),
                         repo(2, "idle", pushed="2025-01-01T00:00:00Z")],
                        pulls={"old": [], "idle": []})
    run(store, client)
    assert not [c for c in client.calls if "/git/" in c[1] or c[1].endswith("/commits")]


def test_commit_budget_stop_keeps_the_cursor_of_the_unfinished_repository(store):
    repos = [repo(1, "r1"), repo(2, "r2")]
    for r in repos:
        store.cursors[f"pull_requests:backfill:{r['id']}"] = "x"
    store.cursors["pull_requests:search"] = "2026-12-08T08:00:00Z"
    client = FakeClient(repos, heads={"r1": "a", "r2": "b"},
                        commits={"r1": [commit("a")], "r2": [commit("b")]},
                        searches=lambda v: search_answer([]), budget_after=5)
    # listing, search, r1 ref, r1 commits, r2 ref, then the reserve on r2's commits.
    result = run(store, client)
    assert result["commits"]["status"] == "success"
    assert "budget_reserved" in result["commits"]["error_class"]
    assert "commits:1" in store.cursors and "commits:2" not in store.cursors
    assert [r["natural_id"] for r in store.rows["commits"]] == ["1:a"]


def test_request_cap_pauses_like_the_budget(store):
    repos = [repo(1, "r1")]
    client = FakeClient(repos, pulls={"r1": []}, heads={"r1": "a"},
                        errors={"/repos/acme/r1/commits": RequestCapReached("cap")},
                        commits={"r1": []})
    result = run(store, client)
    assert result["commits"]["status"] == "success"
    assert "request_cap" in result["commits"]["error_class"]
    assert "commits:1" not in store.cursors


def test_incremental_commits_run_even_when_the_backfill_time_is_spent(store):
    done = repo(1, "done", pushed="2026-12-08T11:00:00Z")
    new = repo(2, "new")
    backfilled(store, done, new)
    store.cursors["commits:1"] = json.dumps({"head": "a", "pushed_at": "2026-12-08T10:00:00Z"})
    client = FakeClient([done, new], heads={"done": "b", "new": "x"},
                        searches=lambda v: search_answer([]),
                        compares={"/repos/acme/done/compare/a...b": [commit("b")]},
                        commits={"new": [commit("x")]}, seconds_per_request=60)
    # Listing, search, done's ref and compare take 4 minutes: the 200 s budget is spent
    # before the backfill, but the update came first.
    result = run(store, client, budget_seconds=200)
    assert "commits:1" in store.cursors and json.loads(store.cursors["commits:1"])["head"] == "b"
    assert "commits:2" not in store.cursors
    assert result["commits"]["status"] == "success"
    notes = result["commits"]["error_class"].split(";")
    assert "time_budget_reached" in notes and "backfill_in_progress" in notes


def test_updates_come_before_any_backfill(store):
    # done: commits already pulled, pushed since. new: needs both backfills.
    done = repo(1, "done", pushed="2026-12-08T11:00:00Z")
    new = repo(2, "new")
    store.cursors["pull_requests:search"] = "2026-12-08T08:00:00Z"
    store.cursors["pull_requests:backfill:1"] = "2026-12-08T08:00:00Z"
    store.cursors["commits:1"] = json.dumps({"head": "a", "pushed_at": "2026-12-08T10:00:00Z"})
    client = FakeClient([done, new], heads={"done": "b", "new": "x"}, pulls={"new": []},
                        searches=lambda v: search_answer([]), commits={"new": [commit("x")]},
                        compares={"/repos/acme/done/compare/a...b": [commit("b")]})
    run(store, client)
    order = [c[1] for c in client.calls]
    assert order == ["/orgs/acme/repos", "/graphql", "/repos/acme/done/git/ref/heads/main",
                     "/repos/acme/done/compare/a...b", "/repos/acme/new/pulls",
                     "/repos/acme/new/git/ref/heads/main", "/repos/acme/new/commits"]


def test_the_budget_stops_a_long_listing_between_pages_and_it_resumes(store):
    r = repo(5, "app")
    backfilled(store, r)
    many = [commit(f"c{i:03d}") for i in range(250)]
    client = FakeClient([r], heads={"app": "c000"}, commits={"app": many},
                        searches=lambda v: search_answer([]), seconds_per_request=60)
    # listing 60, search 120, ref 180, page 1 240: over the 200 s budget before page 2.
    result = run(store, client, budget_seconds=200)
    assert result["commits"]["status"] == "success"
    assert "time_budget_reached" in result["commits"]["error_class"]
    assert len(store.rows["commits"]) == 100
    assert "commits:5" not in store.cursors
    assert json.loads(store.cursors["commits:5:resume"]) == {
        "mode": "list", "old": None, "head": "c000", "since": WINDOW,
        "pushed_at": r["pushed_at"], "page": 2}
    assert not [c for c in client.calls if c[0] == "page"]

    later = FakeClient([r], heads={"app": "zzz"}, commits={"app": many},
                       searches=lambda v: search_answer([]))
    run(store, later, now=NOW + timedelta(hours=4))
    # The interrupted pull continues where it stopped, on the same head; no ref read.
    assert [c for c in later.calls if "/repos/" in c[1]] == [
        ("paginate", "/repos/acme/app/commits", {"sha": "c000", "since": WINDOW, "page": 2}),
        ("page", "/repos/acme/app/commits", {"page": 3})]
    assert len(store.rows["commits"]) == 250
    assert json.loads(store.cursors["commits:5"]) == {"head": "c000",
                                                      "pushed_at": r["pushed_at"]}
    assert store.cursors["commits:5:resume"] == ""


def test_an_interrupted_compare_resumes_and_then_moves_the_head(store):
    r = repo(5, "app", pushed="2026-12-08T11:00:00Z")
    backfilled(store, r)
    store.cursors["commits:5"] = json.dumps({"head": "h1", "pushed_at": "2026-12-08T10:00:00Z"})
    path = "/repos/acme/app/compare/h1...h9"
    ahead = [commit(f"n{i:03d}") for i in range(150)]
    client = FakeClient([r], heads={"app": "h9"}, compares={path: ahead},
                        searches=lambda v: search_answer([]), seconds_per_request=60)
    run(store, client, budget_seconds=200)
    assert len(store.rows["commits"]) == 100
    assert json.loads(store.cursors["commits:5"])["head"] == "h1"
    assert json.loads(store.cursors["commits:5:resume"])["page"] == 2

    later = FakeClient([repo(5, "app", pushed="2026-12-08T15:00:00Z")], compares={path: ahead},
                       searches=lambda v: search_answer([]))
    run(store, later, now=NOW + timedelta(hours=4))
    assert ("paginate", path, {"page": 2}) in later.calls
    assert len(store.rows["commits"]) == 150
    # The head pulled through, with the push time seen when it was read: the newer push is
    # picked up next run.
    assert json.loads(store.cursors["commits:5"]) == {"head": "h9",
                                                      "pushed_at": "2026-12-08T11:00:00Z"}


def test_a_long_pull_request_backfill_resumes_by_page(store):
    r = repo(5, "app", pushed="2024-01-01T00:00:00Z")
    many = [pull(1000 - i, i, updated="2026-12-01T00:00:00Z") for i in range(150)]
    client = FakeClient([r], pulls={"app": many}, seconds_per_request=60)
    run(store, client, budget_seconds=90)
    assert len(store.rows["pull_requests"]) == 100
    assert json.loads(store.cursors["pull_requests:backfill:5:resume"]) == {"page": 2}
    later = FakeClient([r], pulls={"app": many}, searches=lambda v: search_answer([]))
    run(store, later, now=NOW + timedelta(hours=4))
    assert ("paginate", "/repos/acme/app/pulls",
            {"state": "all", "sort": "updated", "direction": "desc", "page": 2}) in later.calls
    assert len(store.rows["pull_requests"]) == 150
    assert "pull_requests:backfill:5" in store.cursors


def test_a_budget_stop_never_fails_the_refresh(store):
    repos = [repo(i, f"r{i}") for i in range(1, 6)]
    client = FakeClient(repos, pulls={f"r{i}": [] for i in range(1, 6)},
                        heads={f"r{i}": "h" for i in range(1, 6)}, seconds_per_request=60)
    result = run(store, client, budget_seconds=1)
    assert {r["status"] for r in result.values()} == {"success"}


def test_a_client_without_the_page_hook_is_caught_as_a_bug(store, caplog):
    # The integration test's fake once lacked paginate(before_page=...): every repository
    # "failed: TypeError" as a warning. The guard above must see that.
    class OldClient(FakeClient):
        def paginate(self, path, params=None):
            yield from super().paginate(path, params)

    with pytest.raises(mod.CollectionFailed):
        run(store, OldClient([repo(5, "app")], heads={"app": "h"}, commits={"app": []}))
    found = programming_errors(caplog.records)
    assert found and all("TypeError" in f for f in found)
    caplog.clear()


def test_a_malformed_branch_head_answer_is_a_repository_error_not_a_bug(store, caplog):
    class Odd(FakeClient):
        def get(self, path, params=None):
            self._call("get", path, params)
            return Response({"object": None})

    with pytest.raises(mod.CollectionFailed) as err:
        run(store, Odd([repo(5, "app")], pulls={"app": []}))
    assert err.value.results["commits"]["error_class"] == "failed_repositories:1"
    assert not programming_errors(caplog.records)


def test_the_fakes_take_the_real_client_s_arguments():
    import ast
    import inspect
    from pathlib import Path

    from data_dashboards.sources.github.client import GitHubClient

    for name in ("paginate", "get"):
        real = list(inspect.signature(getattr(GitHubClient, name)).parameters)
        assert list(inspect.signature(getattr(FakeClient, name)).parameters) == real, name
        # The integration test's fake skips its module without a scratch database, so its
        # source is read instead.
        source = (Path(__file__).parent / "integration" / "test_github_collect_db.py").read_text()
        fake = next(n for n in ast.walk(ast.parse(source))
                    if isinstance(n, ast.FunctionDef) and n.name == name)
        assert [a.arg for a in fake.args.args] == real, f"integration {name}"


def test_names_in_paths_are_quoted():
    assert mod.repo_path("acme/a b#c") == "/repos/acme/a%20b%23c"
    assert mod.ref_path("acme/app", "feat/x#1") == "/repos/acme/app/git/ref/heads/feat/x%231"


def test_migration_creates_a_raw_table_per_github_table():
    import re
    from pathlib import Path

    sql = (Path(mod.__file__).resolve().parent / "migrations"
           / "0000_github_baseline.sql").read_text()
    assert "CREATE SCHEMA raw_github" in sql
    assert set(re.findall(r"'([a-z_]+)'", sql.split("LOOP")[0].split("ARRAY[")[1])) == set(
        mod.TABLES)
    assert "PRIMARY KEY (content_hash, first_fetched_at)" in sql
    assert "CREATE TABLE ops.github_repository_activity" in sql
    assert "GRANT" not in sql


def test_dbt_sources_list_every_github_table():
    import re
    from pathlib import Path

    sources = Path(mod.__file__).resolve().parent / "dbt" / "models" / "sources.yml"
    raw = sources.read_text().split("- name: raw_github")[1]
    assert set(re.findall(r"- name: ([a-z_]+)", raw.split("\n  - name:")[0])) == set(mod.TABLES)


def test_collect_minutes_setting():
    assert mod.collect_seconds({}) == 20 * 60
    assert mod.collect_seconds({"GITHUB_COLLECT_MINUTES_PER_RUN": " "}) == 20 * 60
    assert mod.collect_seconds({"GITHUB_COLLECT_MINUTES_PER_RUN": "90"}) == 90 * 60
    for bad in ("0", "4", "abc", "151", "-1", "1.5"):
        with pytest.raises(ValueError, match="GITHUB_COLLECT_MINUTES_PER_RUN"):
            mod.collect_seconds({"GITHUB_COLLECT_MINUTES_PER_RUN": bad})
