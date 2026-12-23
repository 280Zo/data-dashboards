"""Superset's chart-data cache, keyed to the warehouse's dashboard data generation.

Every refresh ends by writing a new generation (its run id) to
marts.dashboard_data_generation, after dbt. Each cache entry's key starts with the generation
it was stored under, so after a refresh no Superset worker serves a result cached before it,
whatever a dataset's own cache timeout says. When the generation can't be read (the table isn't
there yet, the warehouse is down), nothing is cached: charts are slower, never stale.

Superset's data cache is files on a volume every worker shares (generation_directories): one
folder per generation, so a result stored by one worker (or by the warm-up after a refresh)
serves the others. A worker that sees a new generation deletes the folders of older ones once
they have had no write for a grace period (other workers move to a new generation within
CHECK_EVERY_SECONDS), so the volume holds about two generations at most, each capped at the
cache's threshold of files.
"""

import hashlib
import logging
import os
import shutil
import time
from collections.abc import Callable

log = logging.getLogger(__name__)

GENERATION_SQL = "SELECT generation FROM marts.dashboard_data_generation WHERE id = 1"
# Longest a worker keeps using a generation it read: a refresh shows within this many seconds.
CHECK_EVERY_SECONDS = 15.0


class Generation:
    """The current generation, read through `fetch` at most every CHECK_EVERY_SECONDS."""

    def __init__(self, fetch: Callable[[], str | None],
                 clock: Callable[[], float] = time.monotonic,
                 every: float = CHECK_EVERY_SECONDS) -> None:
        self._fetch, self._clock, self._every = fetch, clock, every
        self._value: str | None = None
        self._read_at: float | None = None

    def current(self) -> str | None:
        now = self._clock()
        if self._read_at is None or now - self._read_at >= self._every:
            self._read_at = now
            try:
                value = self._fetch()
                self._value = str(value) if value not in (None, "") else None
            except Exception as err:  # never let the cache break a chart
                log.warning("Dashboard data generation unreadable (%s); not caching chart data",
                            type(err).__name__)
                self._value = None
        return self._value


def keyed(base: type, generation) -> type:
    """A subclass of the cache class `base` whose keys start with the current generation."""

    class GenerationKeyedCache(base):
        def _key(self, key: str) -> str | None:
            value = generation.current()
            return None if value is None else f"gen:{value}:{key}"

        def get(self, key):
            k = self._key(key)
            return None if k is None else super().get(k)

        def set(self, key, value, timeout=None):
            k = self._key(key)
            return False if k is None else super().set(k, value, timeout)

        def add(self, key, value, timeout=None):
            k = self._key(key)
            return False if k is None else super().add(k, value, timeout)

        def delete(self, key):
            k = self._key(key)
            return False if k is None else super().delete(k)

        def has(self, key):
            k = self._key(key)
            return False if k is None else super().has(k)

    GenerationKeyedCache.__name__ = f"GenerationKeyed{base.__name__}"
    return GenerationKeyedCache


def generation_directories(base: type, make: Callable, generation, grace_seconds: float = 120.0,
                           clock: Callable[[], float] = time.time) -> type:
    """A cache class (subclass of `base`, Flask-Caching's BaseCache) storing each generation's
    entries in its own folder under CACHE_DIR, through `make(folder, threshold=,
    default_timeout=)` (Flask-Caching's FileSystemCache). Keys keep the gen:<generation>:
    prefix. Any file-system error is a miss, never a broken chart."""

    class GenerationDirectoryCache(base):
        def __init__(self, cache_dir, threshold=500, default_timeout=300, **_ignored):
            super().__init__(default_timeout=default_timeout)
            self._root, self._threshold = str(cache_dir), threshold
            self._timeout = default_timeout
            self._gen: str | None = None
            self._inner = None
            os.makedirs(self._root, mode=0o700, exist_ok=True)

        @classmethod
        def factory(cls, app, config, args, kwargs):
            return cls(config["CACHE_DIR"], threshold=config.get("CACHE_THRESHOLD", 500),
                       default_timeout=config.get("CACHE_DEFAULT_TIMEOUT", 300))

        def _prune(self, keep: str) -> None:
            now = clock()
            try:
                entries = list(os.scandir(self._root))
            except OSError:
                return
            for entry in entries:
                try:
                    if (entry.is_dir(follow_symlinks=False) and entry.name != keep
                            and now - entry.stat(follow_symlinks=False).st_mtime > grace_seconds):
                        shutil.rmtree(entry.path, ignore_errors=True)
                except OSError:
                    continue

        def _for(self, key: str):
            """(inner cache, prefixed key) for the current generation, else (None, None)."""
            value = generation.current()
            if value is None:
                return None, None
            if value != self._gen:
                folder = hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]
                self._inner = make(os.path.join(self._root, folder), threshold=self._threshold,
                                   default_timeout=self._timeout)
                self._gen = value
                self._prune(keep=folder)
            return self._inner, f"gen:{value}:{key}"

        def _call(self, method: str, key: str, *args, miss=None):
            try:
                inner, k = self._for(key)
                if inner is None:
                    return miss
                return getattr(inner, method)(k, *args)
            except OSError as err:  # a full or broken volume: no cache, never a broken chart
                log.warning("Chart-data cache unavailable (%s); not caching", type(err).__name__)
                self._gen = None  # the next call makes the folder again
                return miss

        def get(self, key):
            return self._call("get", key)

        def set(self, key, value, timeout=None):
            return self._call("set", key, value, timeout, miss=False)

        def add(self, key, value, timeout=None):
            return self._call("add", key, value, timeout, miss=False)

        def delete(self, key):
            return self._call("delete", key, miss=False)

        def has(self, key):
            return self._call("has", key, miss=False)

        def clear(self):
            try:
                inner, _ = self._for("")
                return False if inner is None else inner.clear()
            except OSError:
                return False

    GenerationDirectoryCache.__name__ = "GenerationDirectoryCache"
    return GenerationDirectoryCache


def warehouse_fetch(password: str, host: str = "postgres", dbname: str = "warehouse",
                    user: str = "reader") -> Callable[[], str | None]:
    """Reads the generation with Superset's own read-only warehouse login."""

    def fetch() -> str | None:
        import psycopg2

        conn = psycopg2.connect(host=host, dbname=dbname, user=user, password=password,
                                connect_timeout=3, application_name="superset-cache-generation")
        try:
            with conn.cursor() as cur:
                cur.execute(GENERATION_SQL)
                row = cur.fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    return fetch
