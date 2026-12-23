"""Measure the GitHub org before a collector is built: counts, record sizes and estimates.

Run in the pipelines container: `python -m data_dashboards.sources.github.sizing`. It only
reads (REST GETs and GraphQL queries), sends at most MAX_REQUESTS requests, stores nothing,
and prints counts and sizes, never record contents. Repository names only with --show-names.
"""

import argparse
import calendar
import json
import logging
import math
import os
import re
import statistics
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from contextlib import contextmanager
from urllib.parse import quote

import psycopg2

from ...framework.db import warehouse_dsn
from ...framework.http import ApiError
from ...framework.secrets import SecretError, read_source_secret
from .client import (
    APP_ID_PATTERN,
    INSTALLATION_ID_PATTERN,
    RESERVE_FRACTION,
    BudgetReserved,
    GitHubClient,
    GraphQLError,
    GraphQLTimeout,
    REDACTED_LOGGERS,
    RateLimit,
    RateLimited,
    RequestCapReached,
    load_app_key,
)

log = logging.getLogger(__name__)

ORG_PATTERN = re.compile(r"[A-Za-z0-9-]{1,39}")
MONTHS_PATTERN = re.compile(r"[0-9]{1,2}")
DEFAULT_MONTHS = 12
MAX_MONTHS = 60
# Every request sent, retries and token requests included (enforced by the client).
MAX_REQUESTS = 600
PAGE = 100
SMALL_PAGE = 25
PR_SAMPLE = 200
SIZE_SAMPLE = 20
MAX_REVIEW_REQUESTS = 5
# REST `pulls/{n}/commits` returns at most 250 commits.
PR_COMMITS_CAP = 250
# PostgreSQL storage and index overhead on top of the JSON size; an estimate.
STORAGE_OVERHEAD = 2.5
DEFAULT_REFRESH_MINUTES = 240
DB_CONNECT_TIMEOUT_SECONDS = 5
DB_SESSION_OPTIONS = "-c statement_timeout=10000 -c lock_timeout=2000"
# Repositories other sources list now, per source: each record's latest presence event, per
# listing scope, isn't a disappearance (as framework.presence.known_scopes reads it).
OTHER_REPOSITORIES_SQL = """
SELECT source, count(DISTINCT natural_id) FROM (
    SELECT DISTINCT ON (source, scope_id, natural_id) source, natural_id, event
    FROM observations.presence_events
    WHERE source <> %s AND dataset = %s
    ORDER BY source, scope_id, natural_id, id DESC) latest
WHERE event <> 'disappeared'
GROUP BY source
ORDER BY source
"""
# Log lines from the HTTP layer name request URLs, which carry repository names.
_URL = re.compile(r"https?://\S+")

REPOS_QUERY = """
query($org: String!, $first: Int!, $after: String, $since: GitTimestamp!) {
  organization(login: $org) {
    repositories(first: $first, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        name isArchived isFork pushedAt
        defaultBranchRef { target { ... on Commit {
          history(first: 1, since: $since) { totalCount }
        } } }
      }
    }
  }
}
"""
# The same page without commit counts, for a page whose counts time out even at SMALL_PAGE.
REPO_NAMES_QUERY = """
query($org: String!, $first: Int!, $after: String) {
  organization(login: $org) {
    repositories(first: $first, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { name isArchived isFork pushedAt }
    }
  }
}
"""
PR_COUNT_QUERY = """
query($q: String!) { search(query: $q, type: ISSUE, first: 1) { issueCount } }
"""
PR_SAMPLE_QUERY = """
query($q: String!, $first: Int!, $after: String) {
  search(query: $q, type: ISSUE, first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest { commits { totalCount } reviews { totalCount } } }
  }
}
"""


class SettingsError(RuntimeError):
    def __init__(self, name: str, reason: str) -> None:
        super().__init__(f"{name} {reason}")
        self.name = name


@dataclass
class Settings:
    org: str
    months: int
    app_id: str
    installation_id: str
    private_key: bytes


def load_settings(env: Mapping[str, str]) -> Settings:
    """GITHUB_ORG and GITHUB_BACKFILL_MONTHS from the environment, credentials from secrets/.
    Raises SettingsError naming the first one that is missing or invalid."""
    org = env.get("GITHUB_ORG") or ""
    if not ORG_PATTERN.fullmatch(org):
        raise SettingsError("GITHUB_ORG", "is missing or not a GitHub org name "
                                          "(letters, digits and '-', at most 39)")
    raw_months = env.get("GITHUB_BACKFILL_MONTHS") or ""
    if raw_months == "":
        months = DEFAULT_MONTHS
    elif MONTHS_PATTERN.fullmatch(raw_months) and 1 <= int(raw_months) <= MAX_MONTHS:
        months = int(raw_months)
    else:
        raise SettingsError("GITHUB_BACKFILL_MONTHS", f"must be a whole number from 1 to "
                                                      f"{MAX_MONTHS}")
    values = {}
    for name in ("github_app_id", "github_installation_id", "github_app_private_key"):
        try:
            values[name] = read_source_secret(name)
        except SecretError:
            raise SettingsError(name, f"is missing or empty (secrets/{name})") from None
    if not APP_ID_PATTERN.fullmatch(values["github_app_id"]):
        raise SettingsError("github_app_id", "is not a GitHub App ID")
    if not INSTALLATION_ID_PATTERN.fullmatch(values["github_installation_id"]):
        raise SettingsError("github_installation_id", "is not a number")
    key = values["github_app_private_key"].encode() + b"\n"
    try:
        load_app_key(key)
    except ValueError:
        raise SettingsError("github_app_private_key", "is not a readable RSA private key") \
            from None
    return Settings(org, months, values["github_app_id"], values["github_installation_id"], key)


def window_start(today: date, months: int) -> date:
    """`months` calendar months before `today`, on the same day or the month's last day."""
    year, month0 = divmod(today.year * 12 + today.month - 1 - months, 12)
    day = min(today.day, calendar.monthrange(year, month0 + 1)[1])
    return date(year, month0 + 1, day)


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(1, math.ceil(p / 100 * len(ordered))) - 1]


def refreshes_per_day(env: Mapping[str, str]) -> float:
    raw = env.get("REFRESH_INTERVAL_MINUTES") or ""
    minutes = int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_REFRESH_MINUTES
    return 1440 / minutes


@dataclass
class Measurements:
    window_days: int
    since: date | None = None
    today: date | None = None
    repos_total: int = 0
    repos_archived: int = 0
    repos_forks: int = 0
    repos_pushed: int = 0
    # (name, default-branch commits in the window, pushed in the window), per repository.
    repo_commits: list[tuple[str, int, bool]] = field(default_factory=list)
    history_failed: list[str] = field(default_factory=list)
    prs_in_window: int | None = None
    pr_commit_counts: list[int] = field(default_factory=list)
    pr_review_counts: list[int] = field(default_factory=list)
    # Average JSON bytes per record: repository, commit, pull_request, review.
    sizes: dict[str, float] = field(default_factory=dict)
    size_notes: dict[str, str] = field(default_factory=dict)
    budgets: dict[str, RateLimit] = field(default_factory=dict)
    requests: int = 0
    # Parts left incomplete without stopping the run.
    notes: list[str] = field(default_factory=list)
    stopped: str | None = None
    # Stopped by the request cap or a budget's 10% reserve: the numbers are partial (exit 3).
    partial: bool = False
    failed: bool = False
    # Repositories other sources list now, {source: count}, from the warehouse; None when it
    # couldn't be read.
    other_repositories: dict[str, int] | None = None


def _json_size(record) -> int:
    return len(json.dumps(record, separators=(",", ":")).encode())


class Sizer:
    def __init__(self, client: GitHubClient, org: str, since: date, today: date,
                 max_requests: int = MAX_REQUESTS) -> None:
        if not ORG_PATTERN.fullmatch(org):
            raise ValueError("invalid GitHub org name")
        self.client = client
        self.org = org
        self.since = since
        self.today = today
        self.since_ts = f"{since.isoformat()}T00:00:00Z"
        self.max_requests = max_requests

    def _guard(self) -> None:
        # The GitHub client enforces the cap on every send; this also covers other clients.
        if self.client.sent >= self.max_requests:
            raise RequestCapReached()

    def _graphql(self, query: str, variables: dict) -> dict:
        self._guard()
        return self.client.graphql(query, variables)

    def _get_list(self, path: str, params: dict) -> list:
        self._guard()
        body = self.client.get(path, params).json()
        return body if isinstance(body, list) else []

    def measure(self) -> Measurements:
        m = Measurements(window_days=(self.today - self.since).days, since=self.since,
                         today=self.today)
        steps = [("repository listing", self._repositories),
                 ("pull-request count", self._pull_request_count),
                 ("pull-request sample", self._pull_request_sample),
                 ("record sizes", self._record_sizes)]
        try:
            for label, step in steps:
                try:
                    step(m)
                except GraphQLTimeout:
                    # Already asked for less; keep what this step got and go on.
                    m.notes.append(f"{label} timed out even at {SMALL_PAGE} per page, so it "
                                   f"is incomplete")
        except RequestCapReached:
            m.stopped = f"reached the request limit ({self.max_requests} requests)"
            m.partial = True
        except BudgetReserved as exc:
            m.stopped = f"the GitHub {exc.resource} budget reached its 10% reserve"
            m.partial = True
        except RateLimited:
            m.stopped = ("GitHub kept rate-limiting (a secondary limit 4 times in a row, or "
                         "more than an hour of waiting)")
            m.failed = True
        except (ApiError, GraphQLError) as exc:
            # Only the kind of error: GitHub's message can name a repository.
            status = getattr(exc, "status", None)
            kind = getattr(exc, "error_class", None) or type(exc).__name__
            m.stopped = f"GitHub answered with an error ({kind}{f', HTTP {status}' if status else ''})"
            m.failed = True
        except Exception as exc:
            # Only the type: messages (connection errors, bad JSON) can carry URLs or names.
            m.stopped = f"an unexpected error ({type(exc).__name__})"
            m.failed = True
        m.budgets = self.client.rate_limits()
        m.requests = self.client.sent
        return m

    def _repositories(self, m: Measurements) -> None:
        after: str | None = None
        small_pages_left = 0
        while True:
            size = SMALL_PAGE if small_pages_left else PAGE
            history_failed = False
            try:
                data = self._graphql(REPOS_QUERY, {"org": self.org, "first": size,
                                                   "after": after, "since": self.since_ts})
            except GraphQLTimeout:
                if size == PAGE:
                    # Cover the same 100 repositories in pages of 25, then go back to 100.
                    small_pages_left = PAGE // SMALL_PAGE
                    log.warning("GitHub repository page timed out; retrying at %d per page",
                                SMALL_PAGE)
                    continue
                data = self._graphql(REPO_NAMES_QUERY, {"org": self.org, "first": size,
                                                        "after": after})
                history_failed = True
            conn = ((data.get("organization") or {}).get("repositories")) or {}
            for node in conn.get("nodes") or []:
                if isinstance(node, dict):
                    self._count_repository(m, node, history_failed)
            if small_pages_left:
                small_pages_left -= 1
            page = conn.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                return
            cursor = page.get("endCursor")
            if not cursor or cursor == after:
                raise RuntimeError("GitHub repository pagination did not advance")
            after = cursor

    def _count_repository(self, m: Measurements, node: dict, history_failed: bool) -> None:
        m.repos_total += 1
        m.repos_archived += bool(node.get("isArchived"))
        m.repos_forks += bool(node.get("isFork"))
        pushed_at = node.get("pushedAt")
        pushed = isinstance(pushed_at, str) and pushed_at >= self.since_ts
        m.repos_pushed += pushed
        name = str(node.get("name") or "")
        if history_failed:
            m.history_failed.append(name)
            return
        target = ((node.get("defaultBranchRef") or {}).get("target")) or {}
        commits = (target.get("history") or {}).get("totalCount") or 0
        m.repo_commits.append((name, int(commits), pushed))

    def _search_query(self) -> str:
        return f"org:{self.org} type:pr created:>={self.since.isoformat()}"

    def _pull_request_count(self, m: Measurements) -> None:
        data = self._graphql(PR_COUNT_QUERY, {"q": self._search_query()})
        m.prs_in_window = int((data.get("search") or {}).get("issueCount") or 0)

    def _pull_request_sample(self, m: Measurements) -> None:
        q = self._search_query() + " sort:created-desc"
        after: str | None = None
        size = PAGE
        while len(m.pr_commit_counts) < PR_SAMPLE:
            try:
                data = self._graphql(PR_SAMPLE_QUERY, {"q": q, "first": size, "after": after})
            except GraphQLTimeout:
                if size == SMALL_PAGE:
                    raise
                size = SMALL_PAGE
                continue
            conn = data.get("search") or {}
            for node in conn.get("nodes") or []:
                if isinstance(node, dict) and "commits" in node:
                    m.pr_commit_counts.append(int((node["commits"] or {}).get("totalCount") or 0))
                    m.pr_review_counts.append(int((node.get("reviews") or {}).get("totalCount")
                                                  or 0))
            page = conn.get("pageInfo") or {}
            cursor = page.get("endCursor")
            if not page.get("hasNextPage") or not cursor or cursor == after:
                return
            after = cursor

    def _record_sizes(self, m: Measurements) -> None:
        def average(kind: str, records: list) -> None:
            records = [r for r in records if isinstance(r, dict)][:SIZE_SAMPLE]
            if records:
                m.sizes[kind] = sum(_json_size(r) for r in records) / len(records)
            else:
                m.size_notes.setdefault(kind, "nothing to sample")

        def sample(kind: str, path: str, params: dict) -> list:
            try:
                return self._get_list(path, {"per_page": SIZE_SAMPLE, **params})
            except ApiError as exc:
                if exc.status in (403, 404):
                    m.size_notes[kind] = getattr(exc, "error_class", f"HTTP {exc.status}")
                    return []
                raise

        average("repository", sample("repository", f"/orgs/{self.org}/repos", {"type": "all"}))
        largest = max(m.repo_commits, key=lambda r: r[1], default=None)
        if not largest or largest[1] == 0:
            for kind in ("commit", "pull_request", "review"):
                m.size_notes[kind] = "no repository with commits in the window"
            return
        repo = f"/repos/{self.org}/{quote(largest[0], safe='')}"
        average("commit", sample("commit", f"{repo}/commits", {"since": self.since_ts}))
        pulls = sample("pull_request", f"{repo}/pulls",
                       {"state": "all", "sort": "created", "direction": "desc"})
        average("pull_request", pulls)
        reviews: list = []
        numbers = [p.get("number") for p in pulls if isinstance(p, dict)]
        for number in [n for n in numbers if isinstance(n, int)][:MAX_REVIEW_REQUESTS]:
            if len(reviews) >= SIZE_SAMPLE:
                break
            reviews += sample("review", f"{repo}/pulls/{number}/reviews", {})
        average("review", reviews)


@dataclass
class Estimate:
    first_requests: int
    first_bytes: float | None
    daily_requests: int
    daily_bytes: float | None


def _stored(count: float, size: float | None) -> float | None:
    return None if size is None else count * size * STORAGE_OVERHEAD


def _pushed_counts(m: Measurements) -> list[int]:
    return [c for _, c, pushed in m.repo_commits if pushed]


def estimate_repositories(m: Measurements, refreshes_per_day: float) -> Estimate:
    """Listing every repository each refresh; a repository's record changes when it's pushed."""
    pages = math.ceil(m.repos_total / PAGE)
    size = m.sizes.get("repository")
    return Estimate(pages, _stored(m.repos_total, size), math.ceil(pages * refreshes_per_day),
                    _stored(m.repos_pushed / m.window_days, size))


def estimate_commits(m: Measurements, refreshes_per_day: float) -> Estimate:
    """At least one request per repository pushed in the window, 100 commits a page; after
    that, one per repository pushed since the last refresh (at most one per new commit)."""
    total = sum(c for _, c, _ in m.repo_commits)
    first = sum(max(1, math.ceil(c / PAGE)) for c in _pushed_counts(m))
    per_day = total / m.window_days
    # A push moves the repository's pushedAt, so only pushed repositories are asked again.
    daily = min(math.ceil(m.repos_pushed * refreshes_per_day), math.ceil(per_day))
    size = m.sizes.get("commit")
    return Estimate(first, _stored(total, size), daily, _stored(per_day, size))


def estimate_pull_requests(m: Measurements, refreshes_per_day: float) -> Estimate | None:
    """A listing per active repository plus 100 a page; after that, an "updated since" listing
    per active repository each refresh. New pull requests only; updates add versions."""
    if m.prs_in_window is None:
        return None
    first = math.ceil(m.prs_in_window / PAGE) + m.repos_pushed
    per_day = m.prs_in_window / m.window_days
    size = m.sizes.get("pull_request")
    # Unlike commits, a pull request changes (comments, reviews, labels) without a push, so
    # every active repository is asked each refresh: an upper bound, not tied to new records.
    return Estimate(first, _stored(m.prs_in_window, size),
                    math.ceil(m.repos_pushed * refreshes_per_day), _stored(per_day, size))


def _per_pull_request(m: Measurements, counts: list[int], size: float | None,
                      cap: int | None = None) -> Estimate | None:
    if m.prs_in_window is None or not counts:
        return None
    if cap is not None:
        counts = [min(c, cap) for c in counts]
    requests_each = statistics.mean(max(1, math.ceil(c / PAGE)) for c in counts)
    records_each = statistics.mean(counts)
    per_day = m.prs_in_window / m.window_days
    return Estimate(math.ceil(m.prs_in_window * requests_each),
                    _stored(m.prs_in_window * records_each, size),
                    math.ceil(per_day * requests_each), _stored(per_day * records_each, size))


def estimate_pr_commits(m: Measurements, refreshes_per_day: float) -> Estimate | None:
    """Each pull request's own commits (REST, 100 a page, at most 250)."""
    return _per_pull_request(m, m.pr_commit_counts, m.sizes.get("commit"), cap=PR_COMMITS_CAP)


def estimate_reviews(m: Measurements, refreshes_per_day: float) -> Estimate | None:
    """Each pull request's reviews (REST, 100 a page)."""
    return _per_pull_request(m, m.pr_review_counts, m.sizes.get("review"))


ESTIMATES: list[tuple[str, Callable[[Measurements, float], Estimate | None], str]] = [
    ("repositories", estimate_repositories, ""),
    ("default-branch commits", estimate_commits, ""),
    ("pull requests", estimate_pull_requests, ""),
    ("pull-request commits", estimate_pr_commits,
     "only needed for hook trailers on squash merges; no commit has trailers until the hook "
     "exists (step 11)"),
    ("reviews", estimate_reviews, ""),
]


def _num(value: float) -> str:
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.1f}"


def _bytes(value: float | None) -> str:
    if value is None:
        return "size not measured"
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:,.1f} {unit}" if unit != "B" else f"{value:,.0f} B"
        value /= 1024
    return f"{value:,.1f} TiB"


def _usable(limit: RateLimit) -> int:
    return math.floor(limit.limit * (1 - RESERVE_FRACTION))


def render(m: Measurements, show_names: bool = False, refreshes_per_day: float = 6.0) -> str:
    out: list[str] = []
    add = out.append
    if m.since and m.today:
        add(f"GitHub sizing, window {m.since.isoformat()} to {m.today.isoformat()} "
            f"({m.window_days} days). Read only; nothing stored.")
    add(f"Requests used: {m.requests} (limit {MAX_REQUESTS})")
    add("")
    add(f"Repositories: {m.repos_total:,}")
    if m.other_repositories is None:
        add("Repositories other sources list: not available")
    else:
        add("Repositories other sources list: " + (", ".join(
            f"{source} {count:,} (current)" for source, count in m.other_repositories.items())
            or "none"))
    add(f"  archived {m.repos_archived:,}, forks {m.repos_forks:,}, "
        f"pushed within the window {m.repos_pushed:,}")
    add(f"Default-branch commits within the window: "
        f"{sum(c for _, c, _ in m.repo_commits):,}")
    largest = sorted(m.repo_commits, key=lambda r: r[1], reverse=True)[:10]
    if largest:
        if show_names:
            add("  10 largest: " + ", ".join(f"{n} {c:,}" for n, c, _ in largest))
        else:
            add("  10 largest: " + ", ".join(f"{c:,}" for _, c, _ in largest)
                + " (names with --show-names)")
    if m.history_failed:
        line = (f"  history timed out for {len(m.history_failed)} repositories, not counted")
        add(line + (": " + ", ".join(m.history_failed) if show_names
                    else " (names with --show-names)"))
    if m.prs_in_window is not None:
        add(f"Pull requests created within the window: {m.prs_in_window:,}")
    if m.pr_commit_counts:
        c, r = m.pr_commit_counts, m.pr_review_counts
        over = sum(1 for x in c if x > PR_COMMITS_CAP)
        add(f"Pull-request sample ({len(c)} most recent): commits median "
            f"{_num(statistics.median(c))}, 95th percentile {_num(percentile(c, 95))}, "
            f"over {PR_COMMITS_CAP}: {over}; reviews median {_num(statistics.median(r))}, "
            f"95th percentile {_num(percentile(r, 95))}")
    add(f"Average record size, from up to {SIZE_SAMPLE} of each (x{STORAGE_OVERHEAD:g} for "
        f"PostgreSQL storage and indexes; an estimate):")
    for kind in ("repository", "commit", "pull_request", "review"):
        label = kind.replace("_", " ")
        if kind in m.sizes:
            size = m.sizes[kind]
            add(f"  {label}: {_bytes(size)} -> {_bytes(size * STORAGE_OVERHEAD)} stored")
        else:
            add(f"  {label}: not measured ({m.size_notes.get(kind, 'not reached')})")
    add(f"Budgets per hour, shared by every install using this app (stop at "
        f"{RESERVE_FRACTION:.0%} left):")
    for resource in ("core", "graphql"):
        seen = m.budgets.get(resource)
        if seen:
            add(f"  {resource}: limit {seen.limit:,} an hour (x-ratelimit-resource: "
                f"{seen.resource}), usable {_usable(seen):,}, {seen.remaining:,} left now")
        else:
            add(f"  {resource}: not seen")
    core = m.budgets.get("core")
    add(f"Estimates, each on its own so any can be dropped ({refreshes_per_day:g} refreshes "
        f"a day):")
    for label, fn, note in ESTIMATES:
        est = fn(m, refreshes_per_day)
        if est is None:
            add(f"  {label}: not measured")
            continue
        hours = (f" (~{est.first_requests / _usable(core):,.1f} hours of core)"
                 if core and _usable(core) else "")
        add(f"  {label}: first pull ~{est.first_requests:,} requests{hours}, "
            f"{_bytes(est.first_bytes)}; then ~{est.daily_requests:,} requests a day, "
            f"{_bytes(est.daily_bytes)} a day" + (f"; {note}" if note else ""))
    if m.notes:
        add("")
        for note in m.notes:
            add(f"Incomplete: {note}.")
    if m.stopped:
        add("")
        add(f"Stopped early: {m.stopped}. The numbers above are partial.")
    add("")
    add("For Part B: fields that change without meaning (pull-request updated_at, review "
        "edits) become volatile keys from the start.")
    return "\n".join(out)


def _connect_read_only():
    # Bounded on every side: connecting, the query itself, waiting on locks, and a server or
    # network that goes silent mid-query (TCP keepalives).
    return psycopg2.connect(**warehouse_dsn(), connect_timeout=DB_CONNECT_TIMEOUT_SECONDS,
                            options=DB_SESSION_OPTIONS, keepalives=1, keepalives_idle=5,
                            keepalives_interval=2, keepalives_count=2)


def other_repository_counts(connect: Callable[[], object] = _connect_read_only
                            ) -> dict[str, int] | None:
    """How many repositories each other source lists now, from the warehouse; None when the
    warehouse, its password or the table isn't there. Never fatal: the counts are only
    context."""
    try:
        conn = connect()
    except Exception:
        return None
    try:
        conn.set_session(readonly=True)
        with conn.cursor() as cur:
            cur.execute(OTHER_REPOSITORIES_SQL, ("github", "repositories"))
            rows = cur.fetchall()
        return {str(source): int(count) for source, count in rows}
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


class _HideUrls(logging.Filter):
    """Replaces URLs in log lines (and their tracebacks) with [url]."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _URL.sub("[url]", record.getMessage())
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = _URL.sub("[url]", record.exc_text)
        return True


@contextmanager
def _urls_hidden(logger_names: list[str]):
    """While the command runs, request URLs (which carry repository names) stay out of the
    logs; the loggers are shared with other sources, so the filter comes off afterwards."""
    hide = _HideUrls()
    loggers = [logging.getLogger(name) for name in logger_names]
    for logger in loggers:
        logger.addFilter(hide)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(hide)


def _make_client(settings: Settings) -> GitHubClient:
    return GitHubClient(settings.app_id, settings.installation_id, settings.private_key,
                        max_requests=MAX_REQUESTS)


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None,
         make_client: Callable[[Settings], GitHubClient] | None = None,
         today: date | None = None, out=None, err=None,
         other_counts: Callable[[], dict[str, int] | None] = other_repository_counts) -> int:
    env = os.environ if env is None else env
    out = out or sys.stdout
    err = err or sys.stderr
    parser = argparse.ArgumentParser(
        prog="python -m data_dashboards.sources.github.sizing",
        description="Count the GitHub org's repositories, commits and pull requests in the "
                    "backfill window and estimate what collecting them would take.")
    parser.add_argument("--show-names", action="store_true",
                        help="also print repository names (largest, and those that timed out)")
    args = parser.parse_args(argv)
    try:
        settings = load_settings(env)
    except SettingsError as exc:
        print(f"GitHub sizing: {exc}", file=err)
        return 2
    with _urls_hidden(REDACTED_LOGGERS):
        try:
            client = (make_client or _make_client)(settings)
            today = today or datetime.now(UTC).date()
            since = window_start(today, settings.months)
            m = Sizer(client, settings.org, since, today).measure()
            m.other_repositories = other_counts()
        except Exception as exc:
            # Only the type: a message can carry a URL or a repository name.
            print(f"GitHub sizing stopped: an unexpected error ({type(exc).__name__})", file=err)
            return 1
    print(render(m, show_names=args.show_names, refreshes_per_day=refreshes_per_day(env)),
          file=out)
    if m.failed:
        return 1
    return 3 if m.partial else 0


if __name__ == "__main__":
    sys.exit(main())
