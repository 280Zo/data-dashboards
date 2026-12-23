"""Superset's data cache keyed to the warehouse's dashboard data generation (D48a): a refresh
sets a new generation after dbt, so every Superset worker stops serving results cached before
it, whatever a dataset's own cache timeout says."""

import importlib.util
import logging
import os
from pathlib import Path

import pytest

ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])
SUPERSET = Path(__file__).resolve().parents[2] / "superset"


def _module():
    folder = ROOT / "superset" if (ROOT / "superset").is_dir() else SUPERSET
    if not folder.is_dir():
        pytest.skip("superset folder not mounted")
    path = folder / "refresh_cache.py"
    spec = importlib.util.spec_from_file_location("refresh_cache", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DictCache:
    """Stands in for Flask-Caching's SimpleCache."""

    def __init__(self, *args, **kwargs):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, timeout=None):
        self.store[key] = value
        return True

    def add(self, key, value, timeout=None):
        if key in self.store:
            return False
        self.store[key] = value
        return True

    def delete(self, key):
        return self.store.pop(key, None) is not None

    def has(self, key):
        return key in self.store


def test_generation_is_read_at_most_every_15_seconds():
    m = _module()
    now = {"t": 0.0}
    values = iter(["g1", "g2"])
    calls = []

    def fetch():
        calls.append(now["t"])
        return next(values)

    gen = m.Generation(fetch, clock=lambda: now["t"])
    assert gen.current() == "g1"
    now["t"] = 14.9
    assert gen.current() == "g1"
    now["t"] = 15.0
    assert gen.current() == "g2"
    assert calls == [0.0, 15.0]


def test_an_unreadable_generation_is_none_and_retried(caplog):
    m = _module()
    now = {"t": 0.0}
    answers = [RuntimeError("table missing"), "g1"]

    def fetch():
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    gen = m.Generation(fetch, clock=lambda: now["t"])
    with caplog.at_level(logging.WARNING):
        assert gen.current() is None
    assert any("generation" in r.getMessage() for r in caplog.records)
    now["t"] = 15.0
    assert gen.current() == "g1"


def test_cache_entries_belong_to_their_generation():
    m = _module()
    state = {"g": "run-1"}
    gen = type("G", (), {"current": lambda self: state["g"]})()
    cache = m.keyed(DictCache, gen)()
    assert cache.set("chart", "old result")
    assert cache.get("chart") == "old result" and cache.has("chart")
    # After a refresh every worker reads the new generation: the old result isn't served.
    state["g"] = "run-2"
    assert cache.get("chart") is None and not cache.has("chart")
    assert cache.add("chart", "new result") and cache.get("chart") == "new result"
    assert cache.delete("chart") and cache.get("chart") is None


def test_without_a_generation_nothing_is_cached():
    m = _module()
    gen = type("G", (), {"current": lambda self: None})()
    cache = m.keyed(DictCache, gen)()
    assert cache.set("chart", "result") is False
    assert cache.add("chart", "result") is False
    assert cache.store == {} and cache.get("chart") is None and not cache.has("chart")
    assert cache.delete("chart") is False


def test_generation_query_reads_the_one_row():
    m = _module()
    assert m.GENERATION_SQL == ("SELECT generation FROM marts.dashboard_data_generation "
                                "WHERE id = 1")


class FakeBase:
    """Stands in for Flask-Caching's BaseCache."""

    def __init__(self, default_timeout=300):
        self.default_timeout = default_timeout


class DirCache:
    """Stands in for Flask-Caching's FileSystemCache: one file per key in its folder."""

    made = []

    def __init__(self, cache_dir, threshold=500, default_timeout=300):
        self.dir = Path(cache_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.threshold, self.default_timeout = threshold, default_timeout
        DirCache.made.append(self)

    def _f(self, key):
        return self.dir / key.replace("/", "_").replace(":", "_")

    def get(self, key):
        f = self._f(key)
        return f.read_text() if f.exists() else None

    def set(self, key, value, timeout=None):
        self._f(key).write_text(value)
        return True

    def add(self, key, value, timeout=None):
        return False if self._f(key).exists() else self.set(key, value, timeout)

    def delete(self, key):
        f = self._f(key)
        if f.exists():
            f.unlink()
            return True
        return False

    def has(self, key):
        return self._f(key).exists()

    def clear(self):
        for f in self.dir.iterdir():
            f.unlink()
        return True


def _dirs_cache(m, tmp_path, state, clock):
    gen = type("G", (), {"current": lambda self: state["g"]})()
    cls = m.generation_directories(FakeBase, DirCache, gen, grace_seconds=120, clock=clock)
    return cls(str(tmp_path / "cache"), threshold=2000, default_timeout=172800)


def test_each_generation_has_its_own_folder_shared_by_every_worker(tmp_path):
    m = _module()
    state, now = {"g": "run-1"}, {"t": 1000.0}
    worker_a = _dirs_cache(m, tmp_path, state, lambda: now["t"])
    worker_b = _dirs_cache(m, tmp_path, state, lambda: now["t"])
    assert worker_a.set("chart", "result")
    # Another worker (another process in production) reads what the first one stored.
    assert worker_b.get("chart") == "result" and worker_b.has("chart")
    assert worker_b.add("chart", "other") is False
    folders = [p for p in (tmp_path / "cache").iterdir() if p.is_dir()]
    assert len(folders) == 1 and "run-1" not in folders[0].name  # hashed, never the raw id
    assert DirCache.made[-1].threshold == 2000 and DirCache.made[-1].default_timeout == 172800
    # The key keeps the generation prefix too.
    assert any("gen_run-1_chart" in f.name for f in folders[0].iterdir())


def test_a_new_generation_misses_and_prunes_old_folders_after_the_grace(tmp_path):
    m = _module()
    state, now = {"g": "run-1"}, {"t": 1000.0}
    cache = _dirs_cache(m, tmp_path, state, lambda: now["t"])
    cache.set("chart", "old")
    old = next(p for p in (tmp_path / "cache").iterdir() if p.is_dir())
    os.utime(old, (1000.0, 1000.0))
    state["g"] = "run-2"
    now["t"] = 1060.0  # inside the grace: a worker may still be on run-1
    assert cache.get("chart") is None
    assert old.exists()
    cache.set("chart", "new")
    now["t"] = 1121.0
    state["g"] = "run-3"
    assert cache.get("chart") is None  # a new generation prunes folders idle past the grace
    assert not old.exists()
    names = {p.name for p in (tmp_path / "cache").iterdir() if p.is_dir()}
    assert len(names) >= 1


def test_the_folder_cache_without_a_generation_stores_nothing(tmp_path):
    m = _module()
    state, now = {"g": None}, {"t": 0.0}
    cache = _dirs_cache(m, tmp_path, state, lambda: now["t"])
    assert cache.set("chart", "r") is False and cache.add("chart", "r") is False
    assert cache.get("chart") is None and not cache.has("chart") and cache.delete("chart") is False
    assert not any(p.is_dir() for p in (tmp_path / "cache").iterdir())


def test_a_broken_cache_folder_is_a_miss_never_an_error(tmp_path, caplog):
    m = _module()
    state, now = {"g": "run-1"}, {"t": 0.0}
    cache = _dirs_cache(m, tmp_path, state, lambda: now["t"])
    cache.set("chart", "r")
    for p in (tmp_path / "cache").iterdir():
        if p.is_dir():
            for f in p.iterdir():
                f.unlink()
            p.rmdir()
    (tmp_path / "cache").chmod(0o500)
    try:
        with caplog.at_level(logging.WARNING):
            assert cache.set("chart", "r") is False
            assert cache.get("chart") is None
    finally:
        (tmp_path / "cache").chmod(0o700)


def _root():
    return ROOT if (ROOT / "superset" / "superset_config.py").exists() else SUPERSET.parent


def test_superset_uses_the_shared_generation_folder_data_cache():
    config = (_root() / "superset" / "superset_config.py").read_text()
    assert '"CACHE_TYPE": "dd_refresh_cache.RefreshKeyedFileSystemCache"' in config
    assert '"CACHE_DIR": "/app/superset_data_cache"' in config
    assert '"CACHE_THRESHOLD": 2000' in config
    # Kept until the next refresh replaces it (refreshes run every 4 hours by default).
    assert '"CACHE_DEFAULT_TIMEOUT": 172800' in config
    assert "RefreshKeyedSimpleCache" not in config
    assert 'sys.modules["dd_refresh_cache"]' in config
    assert '_secret("reader_db_password")' in config
    dockerfile = (_root() / "superset" / "Dockerfile").read_text()
    assert "COPY refresh_cache.py /app/platform/refresh_cache.py" in dockerfile
    assert "chown superset:superset /app/superset_data_cache" in dockerfile
    assert dockerfile.index("chown superset:superset /app/superset_data_cache") < \
        dockerfile.index("USER superset")


def test_the_data_cache_volume_is_mounted_into_superset_only():
    import yaml

    compose = yaml.safe_load((_root() / "compose.yaml").read_text())
    assert "superset_data_cache" in compose["volumes"]
    users = {name for name, svc in compose["services"].items()
             if any(str(v).startswith("superset_data_cache:") for v in svc.get("volumes") or [])}
    assert users == {"superset"}
    assert "superset_data_cache:/app/superset_data_cache" in compose["services"]["superset"]["volumes"]
