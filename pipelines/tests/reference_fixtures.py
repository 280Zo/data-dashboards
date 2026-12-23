"""Fakes shared by the reference-catalog tests: a downloader serving local bytes and a store
that keeps what the collectors write."""

import gzip
import io
import zipfile
from datetime import UTC, datetime

from data_dashboards.framework.http import RequestStats
from data_dashboards.framework.runs import CollectionRun
from data_dashboards.sources.reference import common
from data_dashboards.sources.reference.download import Fetched

NOW = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)


class FakeDownloader:
    """url -> bytes, an exception to raise, or "unchanged" (as a 304 would be)."""

    def __init__(self, files: dict, store=None):
        self.files = files
        # With a store: a download while a transaction is open fails the test, since a long
        # download would hold its locks (e.g. on staging views dbt rebuilds).
        self.store = store
        self.calls: list[tuple[str, dict | None]] = []
        self.stats = RequestStats()

    def fetch(self, url, dest, max_bytes, validators=None, headers=None):
        if self.store is not None and self.store.open_txn:
            raise AssertionError(f"download inside an open transaction: {url}")
        self.calls.append((url, validators))
        self.stats.requests += 1
        body = self.files.get(url)
        if body is None:
            raise AssertionError(f"unexpected download: {url}")
        if isinstance(body, Exception):
            raise body
        if body == "unchanged":
            return Fetched(None, True, dict(validators or {}), 0)
        dest.write_bytes(body)
        return Fetched(dest, False, {"etag": f'"{len(body)}"'}, len(body))

    def urls(self):
        return [u for u, _ in self.calls]


class Store:
    def __init__(self):
        self.rows: dict[str, list] = {}
        self.listings: list[dict] = []
        self.cursors: dict[str, str] = {}
        self.latest: dict[str, dict[str, dict]] = {}
        self.stored: dict[str, set] = {}
        # Stored OSV advisories: id -> aliases (latest version).
        self.osv_aliases: dict[str, list] = {}
        self.events: list = []
        # A warehouse call started a transaction that no commit or rollback has ended yet.
        self.open_txn = False


class FakeConn:
    def __init__(self, store):
        self.store = store

    def commit(self):
        self.store.events.append("commit")
        self.store.open_txn = False

    def rollback(self):
        self.store.events.append("rollback")
        self.store.open_txn = False


def install_store(monkeypatch) -> Store:
    s = Store()

    def store_raw(conn, source, dataset, rows, volatile_keys=frozenset()):
        assert source == common.SOURCE
        rows = list(rows)
        s.rows.setdefault(dataset, []).extend(rows)
        return len(rows)

    def record_listing(conn, **kw):
        s.listings.append(kw)
        return []

    def set_cursor(conn, source, key, value):
        assert source == common.SOURCE
        s.cursors[key] = value

    def in_txn(fn):
        # Like psycopg2: any statement opens a transaction that lasts until commit/rollback.
        def call(*args, **kwargs):
            s.open_txn = True
            return fn(*args, **kwargs)
        return call

    monkeypatch.setattr(common, "store_raw", in_txn(store_raw))
    monkeypatch.setattr(common, "record_listing", in_txn(record_listing))
    monkeypatch.setattr(common, "get_cursor",
                        in_txn(lambda conn, source, key: s.cursors.get(key)))
    monkeypatch.setattr(common, "set_cursor", in_txn(set_cursor))
    monkeypatch.setattr(common, "latest_payloads",
                        in_txn(lambda conn, dataset, ids: {i: p for i, p in
                                                           s.latest.get(dataset, {}).items()
                                                           if i in set(ids)}))
    monkeypatch.setattr(common, "stored_ids",
                        in_txn(lambda conn, dataset: set(s.stored.get(dataset, ()))))
    monkeypatch.setattr(common, "osv_aliases", in_txn(lambda conn: dict(s.osv_aliases)))
    return s


def new_run(dataset: str) -> CollectionRun:
    return CollectionRun("run1", common.SOURCE, dataset)


def payloads(store: Store, dataset: str) -> list:
    return [r["payload"] for r in store.rows.get(dataset, [])]


def gz(text: str) -> bytes:
    return gzip.compress(text.encode())


def zipped(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()
