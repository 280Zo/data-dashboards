"""Runs the GitHub collector against a real scratch warehouse (WAREHOUSE_DB, never the live one)."""

import os
from datetime import UTC, datetime, timedelta

import pytest

from data_dashboards.framework.db import apply_migrations, warehouse
from data_dashboards.framework.http import RequestStats
from data_dashboards.sources.github.collect import collect

pytestmark = pytest.mark.integration

if not os.environ.get("WAREHOUSE_DB", "").endswith("_test"):
    pytest.skip("integration tests need a scratch WAREHOUSE_DB named *_test", allow_module_level=True)

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)


class Response:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


class StaticClient:
    def __init__(self, name="app", updated="2026-12-08T10:00:00Z",
                 pushed="2026-12-08T10:00:00Z"):
        self.name = name
        self.updated = updated
        self.pushed = pushed

    def stats(self):
        return RequestStats()

    # Same signature as GitHubClient.paginate; one page per listing, so before_page never runs.
    def paginate(self, path, params=None, before_page=None):
        if path == "/orgs/it-org/repos":
            yield {"id": 9001, "name": self.name, "full_name": f"it-org/{self.name}",
                   "default_branch": "main", "archived": False, "disabled": False,
                   "fork": False, "visibility": "private", "created_at": "2024-01-01T00:00:00Z",
                   "pushed_at": self.pushed, "updated_at": self.updated}
        elif path.endswith("/pulls"):
            yield {"id": 77, "number": 1, "state": "open", "draft": False,
                   "created_at": "2026-12-01T00:00:00Z", "updated_at": self.updated,
                   "closed_at": None, "merged_at": None, "merge_commit_sha": "t",
                   "base": {"ref": "main"}, "head": {"ref": "x"}, "user": {"login": "dev"}}
        elif path.endswith("/commits"):
            yield {"sha": "c1", "commit": {"author": {"name": "Dev", "email": "d@example.com",
                                                      "date": "2026-12-01T00:00:00Z"},
                                           "committer": {"name": "Dev", "email": "d@example.com",
                                                         "date": "2026-12-01T00:00:00Z"},
                                           "message": "secret message"},
                   "author": {"login": "dev"}, "committer": {"login": "dev"}, "parents": []}

    def get(self, path, params=None):
        return Response({"object": {"sha": "c1"}})

    def graphql(self, query, variables=None):
        return {"search": {"issueCount": 0, "pageInfo": {"hasNextPage": False},
                           "nodes": []}}


def _count(cur, table):
    cur.execute(f"SELECT count(*) FROM raw_github.{table}")  # noqa: S608 (fixed names)
    return cur.fetchone()[0]


def test_github_pulls_store_versions_and_cursors():
    with warehouse() as conn:
        apply_migrations(conn)
        first = collect(conn, StaticClient(), "it-gh-1", NOW, org="it-org", months=12)
        assert {r["status"] for r in first.values()} == {"success"}
        with conn.cursor() as cur:
            counts = [_count(cur, t) for t in ("repositories", "pull_requests", "commits")]
            cur.execute("SELECT payload::text FROM raw_github.commits")
            commit_text = cur.fetchone()[0]
            cur.execute("SELECT cursor_key FROM ops.source_cursors WHERE source = 'github' "
                        "ORDER BY cursor_key")
            keys = [r[0] for r in cur.fetchall()]
        assert counts == [1, 1, 1]
        assert "secret message" not in commit_text and "example.com" not in commit_text
        assert keys == ["commits:9001", "pull_requests:backfill:9001", "pull_requests:search"]

        # A push (pushed_at, updated_at) is no new version, but its time is kept in ops; a
        # rename is a new version of the same id.
        collect(conn, StaticClient(updated="2026-12-08T11:00:00Z",
                                   pushed="2026-12-08T11:00:00Z"), "it-gh-2",
                NOW + timedelta(hours=4), org="it-org", months=12)
        with conn.cursor() as cur:
            cur.execute("SELECT pushed_at, run_id FROM ops.github_repository_activity "
                        "WHERE repository_id = 9001")
            activity = cur.fetchone()
        assert activity == (datetime(2026, 12, 8, 11, tzinfo=UTC), "it-gh-2")
        collect(conn, StaticClient(name="renamed"), "it-gh-3", NOW + timedelta(hours=8),
                org="it-org", months=12)
        with conn.cursor() as cur:
            cur.execute("SELECT natural_id, payload->>'full_name' FROM raw_github.repositories "
                        "ORDER BY first_fetched_at")
            versions = cur.fetchall()
            cur.execute("SELECT count(*) FROM observations.presence_events "
                        "WHERE source = 'github' AND event = 'disappeared'")
            gone = cur.fetchone()[0]
        assert versions == [("9001", "it-org/app"), ("9001", "it-org/renamed")]
        assert gone == 0
