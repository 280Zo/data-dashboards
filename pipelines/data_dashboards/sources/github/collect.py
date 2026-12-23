"""Collect the GitHub org into raw history: repositories, pull requests, default-branch commits.

One ops.collection_runs row per dataset (plan 2026-12-04-github-collector):

- repositories: the whole org listing every run, with presence (a deleted or transferred-out
  repository shows as disappeared). A rename keeps the id, so it's a new version.
- pull_requests: each repository once, back to the window start (REST, newest update first),
  then never again; after the first run, one org-wide GraphQL search for pull requests updated
  since the last search. The search cursor starts when the first run starts, so updates made
  while the backfill spreads over several runs are caught.
- commits: for each repository that isn't archived or disabled and was pushed within the
  window, only when its pushed_at moved since its cursor: the default branch's head is read
  (one request) and, when it moved, the commits between the stored head and the new one
  (compare), or the branch back to the window start on a first pull or when the stored head
  is gone (force push). Insert-only; nothing ever claims a commit is gone.

Fixed field lists: no commit message, and no author or committer names or email addresses
(people details, and messages may carry pasted secrets); logins are kept.

One wall-clock budget (`budget_seconds`, GITHUB_COLLECT_MINUTES_PER_RUN) covers the whole
collection. Updates come first (the pull-request search, then commits of repositories already
pulled), then the backfill (pull requests, then commits, of repositories not pulled yet). The
budget is checked between repositories and before each further page of a listing; a pull
stopped between pages commits what it has with its next page number (`<cursor>:resume`) and
carries on there next run, so no single repository can hold a run past its budget or restart
from scratch. When the budget runs out, or GitHub's budget reaches its 10% reserve, or the
client's request cap is reached, the run stops cleanly with a note (time_budget_reached,
budget_reserved, request_cap) and status success: nothing is lost, the next run continues.
Each repository commits on its own, so a failure in one is counted and the others carry on.
"""

import json
import logging
import os
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from psycopg2.extras import execute_values

from ...framework.cursors import get_cursor, set_cursor
from ...framework.http import ApiError, RequestStats
from ...framework.presence import known_scopes, record_listing
from ...framework.raw_store import raw_rows, store_raw
from ...framework.runs import CollectionRun, collection_run
from .client import (
    _DENIED_TEXT,
    BudgetReserved,
    GraphQLTimeout,
    NotEntitled,
    RateLimited,
    RequestCapReached,
)
from .sizing import ORG_PATTERN, window_start

log = logging.getLogger(__name__)

SOURCE = "github"
TABLES = ("repositories", "pull_requests", "commits")
# Keys that, changing alone, aren't a new version (left out of the content hash, stored as
# received). A repository's pushed_at and updated_at change on every push (owner ruling
# 2026-12-08): their latest values are kept in ops.github_repository_activity instead, and the
# commit pull reads pushed_at from each run's listing. A pull request's updated_at changes on
# comments and labels, which aren't collected.
VOLATILE_KEYS: dict[str, frozenset[str]] = {
    "repositories": frozenset({"pushed_at", "updated_at"}),
    "pull_requests": frozenset({"updated_at"}),
    "commits": frozenset(),
}
REPOSITORY_FIELDS = ("id", "name", "full_name", "default_branch", "archived", "disabled", "fork",
                     "visibility", "created_at", "pushed_at", "updated_at")
OVERLAP = timedelta(minutes=10)
CHUNK = 500
# GitHub search returns at most 1,000 results per query; a window with more is split in two.
SEARCH_LIMIT = 1000
SEARCH_PAGE = 100
SMALL_SEARCH_PAGE = 25
MIN_SEARCH_WINDOW = timedelta(minutes=1)
DEFAULT_COLLECT_MINUTES = 20
MIN_COLLECT_MINUTES = 5
MAX_COLLECT_MINUTES = 150

SEARCH_QUERY = """
query($q: String!, $first: Int!, $after: String) {
  search(query: $q, type: ISSUE, first: $first, after: $after) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        databaseId number state isDraft createdAt updatedAt closedAt mergedAt
        mergeCommit { oid }
        baseRefName headRefName
        author { __typename login }
        repository { databaseId }
      }
    }
  }
}
"""


class CollectionFailed(RuntimeError):
    def __init__(self, failed: list[str], results: dict | None = None) -> None:
        super().__init__(f"GitHub phases failed: {', '.join(failed)}")
        self.failed = failed
        self.results = results or {}


class Skip(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _OutOfTime(Exception):
    """The run's wall-clock budget is spent."""


_STOPS = (BudgetReserved, RequestCapReached, _OutOfTime)


def _stop_note(exc: Exception) -> str:
    if isinstance(exc, _OutOfTime):
        return "time_budget_reached"
    return "request_cap" if isinstance(exc, RequestCapReached) else "budget_reserved"


def collect_seconds(env: Mapping[str, str] = os.environ) -> int:
    """GITHUB_COLLECT_MINUTES_PER_RUN (5..150, empty = 20), in seconds."""
    raw = (env.get("GITHUB_COLLECT_MINUTES_PER_RUN") or "").strip() or str(
        DEFAULT_COLLECT_MINUTES)
    if not raw.isdigit() or not MIN_COLLECT_MINUTES <= int(raw) <= MAX_COLLECT_MINUTES:
        raise ValueError(f"GITHUB_COLLECT_MINUTES_PER_RUN must be a whole number of minutes, "
                         f"{MIN_COLLECT_MINUTES} to {MAX_COLLECT_MINUTES}")
    return int(raw) * 60


# --- records ---

def _login(user) -> str | None:
    return user.get("login") if isinstance(user, dict) else None


def repository_record(api: dict) -> dict:
    return {k: api.get(k) for k in REPOSITORY_FIELDS}


def commit_record(api: dict, repository_id: int) -> dict:
    """The commit's sha, dates, GitHub logins and parent count. Never its message, nor the
    author's or committer's name or email address."""
    commit = api.get("commit") if isinstance(api.get("commit"), dict) else {}
    return {"sha": api.get("sha"), "repository_id": repository_id,
            "author_date": (commit.get("author") or {}).get("date"),
            "committer_date": (commit.get("committer") or {}).get("date"),
            "author_login": _login(api.get("author")),
            "committer_login": _login(api.get("committer")),
            "parent_count": len(api.get("parents") or [])}


def _pull_request(pid, number, repository_id, state, draft, created_at, updated_at, closed_at,
                  merged_at, merge_commit_sha, base_ref, head_ref, user_login) -> dict:
    # The merge commit only once merged: before that REST reports a test merge that changes on
    # every push, and GraphQL reports none.
    return {"id": pid, "number": number, "repository_id": repository_id, "state": state,
            "draft": bool(draft), "created_at": created_at, "updated_at": updated_at,
            "closed_at": closed_at, "merged_at": merged_at,
            "merge_commit_sha": merge_commit_sha if merged_at else None,
            "base_ref": base_ref, "head_ref": head_ref, "user_login": user_login}


def pull_request_record(api: dict, repository_id: int) -> dict:
    """A REST pull request, field-listed (no title, body or labels)."""
    return _pull_request(api.get("id"), api.get("number"), repository_id, api.get("state"),
                         api.get("draft"), api.get("created_at"), api.get("updated_at"),
                         api.get("closed_at"), api.get("merged_at"),
                         api.get("merge_commit_sha"), (api.get("base") or {}).get("ref"),
                         (api.get("head") or {}).get("ref"), _login(api.get("user")))


def pull_request_from_search(node: dict) -> dict:
    """A GraphQL search node in the same shape as pull_request_record, so a pull request seen
    both ways is one version: state open/closed (MERGED is closed), and a bot's login with
    REST's "[bot]" suffix."""
    state = str(node.get("state") or "").lower()
    author = node.get("author") if isinstance(node.get("author"), dict) else {}
    login = author.get("login")
    if author.get("__typename") == "Bot" and login and not login.endswith("[bot]"):
        login = f"{login}[bot]"
    return _pull_request(node.get("databaseId"), node.get("number"),
                         (node.get("repository") or {}).get("databaseId"),
                         "closed" if state == "merged" else state, node.get("isDraft"),
                         node.get("createdAt"), node.get("updatedAt"), node.get("closedAt"),
                         node.get("mergedAt"), (node.get("mergeCommit") or {}).get("oid"),
                         node.get("baseRefName"), node.get("headRefName"), login)


# --- paths ---

def repo_path(full_name: str) -> str:
    return "/repos/" + "/".join(quote(part, safe="") for part in full_name.split("/"))


def ref_path(full_name: str, branch: str) -> str:
    return f"{repo_path(full_name)}/git/ref/heads/{quote(branch, safe='/')}"


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _delta(before: RequestStats, after: RequestStats) -> RequestStats:
    return RequestStats(requests=after.requests - before.requests,
                        retries=after.retries - before.retries,
                        http_429=after.http_429 - before.http_429,
                        http_errors=after.http_errors - before.http_errors)


def _note(run: CollectionRun, note: str) -> None:
    parts = [p for p in (run.error_class or "").split(";") if p]
    if note not in parts:
        parts.append(note)
    run.error_class = ";".join(parts)
    run.status_override = run.status_override or "success"


def _load_commit_cursor(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        value = json.loads(raw)
        if isinstance(value, dict) and (value.get("head") is None
                                        or isinstance(value.get("head"), str)):
            return {"head": value.get("head"), "pushed_at": value.get("pushed_at")}
    except ValueError:
        pass
    log.warning("GitHub: ignoring an unreadable commit cursor")
    return None


class UnexpectedAnswer(ValueError):
    """GitHub answered in a shape the collector doesn't know (a repository error, not a bug)."""


def _head_sha(body) -> str:
    target = body.get("object") if isinstance(body, dict) else None
    sha = target.get("sha") if isinstance(target, dict) else None
    if not isinstance(sha, str) or not sha:
        raise UnexpectedAnswer("the branch head answer has no commit sha")
    return sha


# --- warehouse helpers (patched in unit tests) ---

def record_activity(conn, run_id: str, records: list[dict]) -> None:
    """Each listed repository's latest pushed_at and updated_at, one row per repository
    (overwritten each listing): the raw store keeps them only as of a real change."""
    # A repository can appear twice when the listing shifts between pages; one row each.
    records = list({r["id"]: r for r in records}.values())
    if not records:
        return
    with conn.cursor() as cur:
        execute_values(
            cur,
            """INSERT INTO ops.github_repository_activity
                   (repository_id, pushed_at, updated_at, listed_at, run_id)
               VALUES %s
               ON CONFLICT (repository_id) DO UPDATE
               SET pushed_at = EXCLUDED.pushed_at, updated_at = EXCLUDED.updated_at,
                   listed_at = EXCLUDED.listed_at, run_id = EXCLUDED.run_id""",
            [(r["id"], r.get("pushed_at"), r.get("updated_at"), run_id) for r in records],
            template="(%s, %s::timestamptz, %s::timestamptz, now(), %s)",
        )


def _add(a: RequestStats, b: RequestStats) -> RequestStats:
    return RequestStats(requests=a.requests + b.requests, retries=a.retries + b.retries,
                        http_429=a.http_429 + b.http_429,
                        http_errors=a.http_errors + b.http_errors)


def _load_resume(raw: str | None) -> dict | None:
    """Where an interrupted pull carries on: {"page": n, ...}."""
    if not raw:
        return None
    try:
        value = json.loads(raw)
        if isinstance(value, dict) and isinstance(value.get("page"), int) and value["page"] > 1:
            return value
    except ValueError:
        pass
    log.warning("GitHub: ignoring an unreadable resume position")
    return None


@dataclass
class _Tally:
    """One dataset's collection_runs row, filled in by several steps of a run."""

    run: CollectionRun
    attempted: int = 0
    denied: int = 0
    errors: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    skip: str | None = None
    failure: Exception | None = None

    @property
    def closed(self) -> bool:
        return self.skip is not None or self.failure is not None

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)


# --- collection ---

def collect(conn, client, run_id: str, now: datetime, org: str, months: int = 12,
            budget_seconds: float = DEFAULT_COLLECT_MINUTES * 60,
            monotonic: Callable[[], float] = time.monotonic) -> dict[str, dict]:
    if not ORG_PATTERN.fullmatch(org or ""):
        raise ValueError("invalid GitHub org name")
    began = monotonic()
    since = datetime.combine(window_start(now.date(), months), datetime.min.time(), UTC)
    since_iso = _iso(since)
    now_iso = _iso(now)
    results: dict[str, dict] = {}
    failed: list[str] = []
    pending = {"seen": 0, "new": 0}

    def out_of_time() -> bool:
        return monotonic() - began >= budget_seconds

    def check_time() -> None:
        if out_of_time():
            raise _OutOfTime()

    def commit(run: CollectionRun) -> None:
        conn.commit()
        run.records_seen += pending["seen"]
        run.records_new += pending["new"]
        pending["seen"] = pending["new"] = 0

    def rollback() -> None:
        conn.rollback()
        pending["seen"] = pending["new"] = 0

    def store(dataset: str, records: Iterable[dict], natural_id: Callable[[dict], str],
              scope_id: str) -> dict[str, str]:
        current: dict[str, str] = {}
        chunk: list[dict] = []
        keys = VOLATILE_KEYS[dataset]

        def flush() -> None:
            rows = list(raw_rows(dataset, chunk, natural_id, run_id, scope_id, now,
                                 volatile_keys=keys))
            pending["seen"] += len(rows)
            pending["new"] += store_raw(conn, SOURCE, dataset, rows, volatile_keys=keys)
            current.update({r["natural_id"]: r["content_hash"] for r in rows})
            chunk.clear()

        for record in records:
            chunk.append(record)
            if len(chunk) >= CHUNK:
                flush()
        if chunk:
            flush()
        return current

    # --- steps and their collection_runs rows ---

    def step(t: _Tally, body: Callable[[_Tally], None]) -> None:
        """Run one step of a dataset; a skip or failure closes the dataset for this run."""
        if t.closed:
            return
        before = client.stats()
        try:
            body(t)
            commit(t.run)
        except Skip as skip:
            rollback()
            t.skip = skip.reason
        except NotEntitled:
            rollback()
            t.skip = "not_entitled"
        except Exception as exc:
            rollback()
            log.exception("GitHub %s failed", t.run.dataset)
            t.failure = exc
        finally:
            t.run.stats = _add(t.run.stats, _delta(before, client.stats()))

    def finish(t: _Tally) -> None:
        run = t.run
        if t.failure is not None:
            run.status_override = "failure"
            run.error_class = (getattr(t.failure, "error_class", None)
                               or type(t.failure).__name__)
            return
        if t.skip is not None:
            run.status_override, run.error_class = "skipped", t.skip
            return
        if t.attempted and t.denied == t.attempted and not t.errors:
            run.status_override, run.error_class = "skipped", "not_entitled"
            return
        for name, n in sorted(t.counts.items()):
            _note(run, f"{name}:{n}")
        if t.denied:
            _note(run, f"denied_repositories:{t.denied}")
        for text in t.notes:
            _note(run, text)
        if t.errors:
            run.status_override = "failure"
            run.error_class = ";".join([f"failed_repositories:{t.errors}",
                                        *[p for p in (run.error_class or "").split(";") if p]])

    def run_phases(names: list[str], steps: list[tuple[str, Callable[[_Tally], None]]]) -> None:
        """Open one collection_runs row per name, run the steps in order (steps of different
        datasets may interleave), then close the rows."""
        tallies: dict[str, _Tally] = {}
        try:
            with ExitStack() as stack:
                for name in names:
                    tallies[name] = _Tally(stack.enter_context(
                        collection_run(conn, run_id, SOURCE, name)))
                for name, body in steps:
                    step(tallies[name], body)
                for name in names:
                    finish(tallies[name])
        except Exception as exc:
            log.exception("GitHub %s failed", ", ".join(names))
            for name in names:
                t = tallies.get(name)
                failed.append(name)
                results[name] = {"status": "failure",
                                 "seen": t.run.records_seen if t else 0,
                                 "new": t.run.records_new if t else 0,
                                 "error_class": type(exc).__name__}
            return
        for name in names:
            run = tallies[name].run
            status = run.status_override or "success"
            if status == "failure":
                failed.append(name)
            results[name] = {"status": status, "seen": run.records_seen,
                             "new": run.records_new, "error_class": run.error_class}

    def per_repository(t: _Tally, units: list[dict],
                       work: Callable[[_Tally, dict], str | None], backfill: bool) -> None:
        """work(t, repo) for each repository, each committed on its own, until the run's time
        or GitHub's budget runs out. work returns a note to count, or None."""

        def stop(text: str) -> None:
            t.note(text)
            if backfill:
                t.note("backfill_in_progress")

        for repo in units:
            if out_of_time():
                stop("time_budget_reached")
                return
            t.attempted += 1
            try:
                note = work(t, repo)
                commit(t.run)
            except _STOPS as exc:
                rollback()
                stop(_stop_note(exc))
                return
            except RateLimited:
                rollback()
                raise
            except ApiError as err:
                rollback()
                if isinstance(err, NotEntitled) and _DENIED_TEXT.search(err.detail or ""):
                    t.denied += 1
                    continue
                if err.status in (403, 451):
                    # Blocked or disabled by GitHub: a 403 without permission wording, or 451.
                    note = "blocked_repositories"
                else:
                    log.warning("GitHub %s for repository %s failed: HTTP %s", t.run.dataset,
                                repo["id"], err.status)
                    t.errors += 1
                    continue
            except Exception as exc:
                rollback()
                log.warning("GitHub %s for repository %s failed: %s", t.run.dataset,
                            repo["id"], type(exc).__name__)
                t.errors += 1
                continue
            if note:
                t.counts[note] = t.counts.get(note, 0) + 1

    def pull_pages(t: _Tally, resume_key: str, resume: dict, path: str, params: dict | None,
                   extract: Callable[[dict], tuple[list, bool]],
                   save: Callable[[list], None]) -> None:
        """Read a listing from resume["page"], saving and committing each page as the next one
        is asked for. Before each further page the run's time is checked; a stop (time,
        GitHub's budget, the request cap) saves the next page's number under resume_key and is
        raised. extract(item) gives (records, stop_listing)."""
        first = resume["page"]
        query = {**(params or {}), "page": first} if first > 1 else params
        state = {"page": first}
        buffer: list = []

        def boundary() -> None:
            save(list(buffer))
            buffer.clear()
            state["page"] += 1
            commit(t.run)
            check_time()

        try:
            for item in client.paginate(path, query, before_page=boundary):
                records, done = extract(item)
                buffer.extend(records)
                if done:
                    break
            save(list(buffer))
            buffer.clear()
        except _STOPS:
            rollback()
            if state["page"] > first:
                set_cursor(conn, SOURCE, resume_key, json.dumps({**resume,
                                                                 "page": state["page"]}))
                commit(t.run)
            raise

    repos: list[dict] | None = None

    # --- repositories ---

    def do_repositories(t: _Tally) -> None:
        nonlocal repos
        records: list[dict] = []

        def listed():
            for api in client.paginate(f"/orgs/{org}/repos", {"type": "all"}):
                if isinstance(api, dict) and api.get("id") is not None:
                    record = repository_record(api)
                    records.append(record)
                    yield record

        try:
            current = store("repositories", listed(), lambda r: str(r["id"]), org)
        except (BudgetReserved, RequestCapReached) as exc:
            raise Skip(_stop_note(exc)) from None
        if not records and org in known_scopes(conn, SOURCE, "repositories"):
            # Repositories were listed before and now none are: far more likely lost access
            # than every repository deleted. Mark nothing gone.
            log.warning("GitHub listed no repositories for the org (it did before); skipping")
            raise Skip("no_repositories")
        record_listing(conn, run_id=run_id, source=SOURCE, dataset="repositories",
                       scope_id=org, current=current, complete=True)
        record_activity(conn, run_id, records)
        commit(t.run)
        repos = sorted(records, key=lambda r: r["id"])

    # --- pull requests ---

    searches = {"sent": 0}

    def search(t: _Tally, start: datetime, end: datetime) -> None:
        """Store every pull request updated in [start, end], splitting windows GitHub's search
        can't return whole."""
        q = f"org:{org} is:pr updated:{_iso(start)}..{_iso(end)}"
        after: str | None = None
        size = SEARCH_PAGE
        first_page = True
        while True:
            if searches["sent"]:
                check_time()
            try:
                searches["sent"] += 1
                data = client.graphql(SEARCH_QUERY, {"q": q, "first": size, "after": after})
            except GraphQLTimeout:
                if size == SMALL_SEARCH_PAGE:
                    raise
                size = SMALL_SEARCH_PAGE
                continue
            found = data.get("search") or {}
            count = int(found.get("issueCount") or 0)
            if first_page and count > SEARCH_LIMIT:
                if end - start > MIN_SEARCH_WINDOW:
                    middle = start + (end - start) / 2
                    search(t, start, middle)
                    search(t, middle, end)
                    return
                t.note("search_capped")
            first_page = False
            by_repository: dict[str, list[dict]] = {}
            for node in found.get("nodes") or []:
                if isinstance(node, dict) and node.get("databaseId") is not None:
                    record = pull_request_from_search(node)
                    by_repository.setdefault(str(record["repository_id"]), []).append(record)
            for scope_id, records in by_repository.items():
                store("pull_requests", records, lambda r: str(r["id"]), scope_id)
            page = found.get("pageInfo") or {}
            cursor = page.get("endCursor")
            if not page.get("hasNextPage") or not cursor or cursor == after:
                return
            after = cursor

    def pull_request_updates(t: _Tally) -> None:
        key = "pull_requests:search"
        last = get_cursor(conn, SOURCE, key)
        if last is None:
            # The first run: every repository's backfill reaches now, so the search starts here.
            set_cursor(conn, SOURCE, key, now_iso)
            commit(t.run)
            return
        try:
            search(t, _parse(last) - OVERLAP, now)
            set_cursor(conn, SOURCE, key, now_iso)
            commit(t.run)
        except _STOPS as exc:
            # The search cursor keeps its place.
            rollback()
            t.note(_stop_note(exc))

    def backfill_pulls(t: _Tally, repo: dict) -> None:
        rkey = f"pull_requests:backfill:{repo['id']}:resume"
        saved = get_cursor(conn, SOURCE, rkey)
        resume = _load_resume(saved) or {"page": 1}

        def extract(api) -> tuple[list, bool]:
            updated = api.get("updated_at") if isinstance(api, dict) else None
            if updated and _parse(updated) < since:
                return [], True
            return [pull_request_record(api, repo["id"])], False

        pull_pages(t, rkey, resume, f"{repo_path(repo['full_name'])}/pulls",
                   {"state": "all", "sort": "updated", "direction": "desc"}, extract,
                   lambda records: store("pull_requests", records, lambda r: str(r["id"]),
                                         str(repo["id"])))
        set_cursor(conn, SOURCE, f"pull_requests:backfill:{repo['id']}", now_iso)
        if saved:
            set_cursor(conn, SOURCE, rkey, "")

    def pull_request_backfill(t: _Tally) -> None:
        if repos is None:
            t.note("repositories_unavailable")
            return
        due = [r for r in repos if not r.get("disabled")
               and get_cursor(conn, SOURCE, f"pull_requests:backfill:{r['id']}") is None]
        per_repository(t, due, backfill_pulls, backfill=True)

    # --- commits ---

    def pull_commits(t: _Tally, repo: dict) -> str | None:
        key = f"commits:{repo['id']}"
        rkey = f"{key}:resume"
        full = repo["full_name"]
        cursor = _load_commit_cursor(get_cursor(conn, SOURCE, key))
        saved = get_cursor(conn, SOURCE, rkey)
        resume = _load_resume(saved)
        note = None
        if resume is None:
            try:
                head = _head_sha(client.get(ref_path(full, repo["default_branch"])).json())
            except ApiError as err:
                if err.status not in (404, 409):
                    raise
                # 409: GitHub's "Git Repository is empty"; 404: no such default branch.
                kept = cursor["head"] if cursor and err.status == 404 else None
                set_cursor(conn, SOURCE, key, json.dumps({"head": kept,
                                                          "pushed_at": repo["pushed_at"]}))
                return "empty_repositories" if err.status == 409 else "no_default_branch"
            old = cursor["head"] if cursor else None
            if old and old == head:
                set_cursor(conn, SOURCE, key, json.dumps({"head": head,
                                                          "pushed_at": repo["pushed_at"]}))
                return None
            resume = {"mode": "compare" if old else "list", "old": old, "head": head,
                      "since": since_iso, "pushed_at": repo["pushed_at"], "page": 1}

        def save(items: list) -> None:
            store("commits", [commit_record(a, repo["id"]) for a in items
                              if isinstance(a, dict) and a.get("sha")],
                  lambda r: f"{repo['id']}:{r['sha']}", str(repo["id"]))

        def one(item) -> tuple[list, bool]:
            return [item], False

        def page_commits(page) -> tuple[list, bool]:
            return list((page or {}).get("commits") or []), False

        listing = (f"{repo_path(full)}/commits", {"sha": resume["head"],
                                                  "since": resume["since"]})
        if resume["mode"] == "compare":
            path = (f"{repo_path(full)}/compare/{quote(resume['old'], safe='')}..."
                    f"{quote(resume['head'], safe='')}")
            try:
                pull_pages(t, rkey, resume, path, None, page_commits, save)
            except ApiError as err:
                if err.status != 404 or resume["page"] != 1:
                    raise
                # The stored head is gone (a force push, then garbage collection): list the
                # branch again. Stored commits stay.
                note = "relisted_after_force_push"
                resume = {**resume, "mode": "list", "old": None}
                pull_pages(t, rkey, resume, *listing, one, save)
        else:
            pull_pages(t, rkey, resume, *listing, one, save)
        set_cursor(conn, SOURCE, key, json.dumps({"head": resume["head"],
                                                  "pushed_at": resume["pushed_at"]}))
        if saved:
            set_cursor(conn, SOURCE, rkey, "")
        return note

    commit_backfill: list[dict] = []

    def commit_updates(t: _Tally) -> None:
        if repos is None:
            raise Skip("repositories_unavailable")
        updates = []
        for repo in repos:
            pushed = repo.get("pushed_at")
            if (repo.get("archived") or repo.get("disabled") or not repo.get("default_branch")
                    or not pushed or _parse(pushed) < since):
                continue
            cursor = _load_commit_cursor(get_cursor(conn, SOURCE, f"commits:{repo['id']}"))
            if cursor is None:
                commit_backfill.append(repo)
            elif cursor["pushed_at"] != pushed:
                updates.append(repo)
        per_repository(t, updates, pull_commits, backfill=False)

    def commits_backfill(t: _Tally) -> None:
        per_repository(t, commit_backfill, pull_commits, backfill=True)

    run_phases(["repositories"], [("repositories", do_repositories)])
    # Fresh data first: updates of both datasets, then the backfill of both.
    run_phases(["pull_requests", "commits"], [
        ("pull_requests", pull_request_updates),
        ("commits", commit_updates),
        ("pull_requests", pull_request_backfill),
        ("commits", commits_backfill),
    ])
    if failed:
        raise CollectionFailed(failed, results)
    return results

