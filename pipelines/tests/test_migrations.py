"""The migration runner with per-folder migrations and baselines (template plan, Task 2.1).
A fake connection records the SQL; nothing touches a database."""

from pathlib import Path

import pytest

from data_dashboards import discovery
from data_dashboards.discovery import MigrationFolder
from data_dashboards.framework.db import MigrationError, apply_migrations

LOCK = "SELECT pg_advisory_xact_lock(%s)"


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.sql.append((sql, params))
        if sql.startswith("SELECT version FROM ops.schema_migrations"):
            self._rows = [(v,) for v in sorted(self.conn.done)]
        elif sql.startswith("INSERT INTO ops.schema_migrations"):
            self.conn.done.add(params[0])

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self, done=()):
        self.done = set(done)
        self.sql = []
        self.commits = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def ran(self):
        """The migration files' SQL that was executed, in order."""
        return [s for s, _ in self.sql if s.startswith("-- ")]


def _folder(tmp_path, owner, *stems, replaces=None):
    path = tmp_path / owner
    path.mkdir(parents=True)
    for stem in stems:
        (path / f"{stem}.sql").write_text(f"-- {stem}\nSELECT 1;\n")
    return MigrationFolder(owner, path, replaces or {})


def test_order_core_sources_packs(tmp_path):
    core = _folder(tmp_path, "core", "0002_core_b", "0001_core_a")
    scanner = _folder(tmp_path, "scanner", "0001_scanner_a")
    pack = _folder(tmp_path, "legacy", "0001_legacy_a")
    conn = FakeConn()
    assert apply_migrations(conn, [core, scanner, pack]) == [
        "0001_core_a", "0002_core_b", "0001_scanner_a", "0001_legacy_a"]
    assert conn.ran() == ["-- 0001_core_a\nSELECT 1;\n", "-- 0002_core_b\nSELECT 1;\n",
                          "-- 0001_scanner_a\nSELECT 1;\n", "-- 0001_legacy_a\nSELECT 1;\n"]
    assert conn.commits == 1
    # Applied once: a second run does nothing.
    assert apply_migrations(conn, [core, scanner, pack]) == []


def test_duplicate_stem_fails(tmp_path):
    core = _folder(tmp_path, "core", "0001_same")
    scanner = _folder(tmp_path, "scanner", "0001_same")
    conn = FakeConn()
    with pytest.raises(MigrationError) as err:
        apply_migrations(conn, [core, scanner])
    assert str(core.path / "0001_same.sql") in str(err.value)
    assert str(scanner.path / "0001_same.sql") in str(err.value)
    assert conn.ran() == []


def test_baseline_recorded_when_all_replaced_applied(tmp_path):
    scanner = _folder(tmp_path, "scanner", "0000_scanner_baseline", "0001_scanner_next",
                  replaces={"0000_scanner_baseline": ("0003_scanner", "0004_scanner_more")})
    conn = FakeConn(done={"0003_scanner", "0004_scanner_more"})
    assert apply_migrations(conn, [scanner]) == ["0000_scanner_baseline (recorded)", "0001_scanner_next"]
    assert conn.ran() == ["-- 0001_scanner_next\nSELECT 1;\n"]  # the baseline itself never ran
    assert {"0000_scanner_baseline", "0001_scanner_next"} <= conn.done


def test_baseline_runs_on_fresh_db(tmp_path):
    scanner = _folder(tmp_path, "scanner", "0000_scanner_baseline",
                  replaces={"0000_scanner_baseline": ("0003_scanner", "0004_scanner_more")})
    conn = FakeConn()
    assert apply_migrations(conn, [scanner]) == ["0000_scanner_baseline"]
    assert conn.ran() == ["-- 0000_scanner_baseline\nSELECT 1;\n"]


def test_partial_replacement_fails_closed(tmp_path):
    core = _folder(tmp_path, "core", "0001_core_new")
    scanner = _folder(tmp_path, "scanner", "0000_scanner_baseline",
                  replaces={"0000_scanner_baseline": ("0003_scanner", "0004_scanner_more")})
    conn = FakeConn(done={"0003_scanner"})
    with pytest.raises(MigrationError,
                       match="baseline 0000_scanner_baseline replaces 0003_scanner, 0004_scanner_more; "
                             "only 0003_scanner is applied"):
        apply_migrations(conn, [core, scanner])
    # Checked before anything runs, so nothing is half-applied.
    assert conn.ran() == [] and conn.commits == 0


def test_advisory_lock_taken_first(tmp_path):
    conn = FakeConn()
    apply_migrations(conn, [_folder(tmp_path, "core", "0001_a")])
    assert conn.sql[0] == (LOCK, (7_310_001,))


def test_an_already_applied_baseline_is_skipped(tmp_path):
    scanner = _folder(tmp_path, "scanner", "0000_scanner_baseline",
                  replaces={"0000_scanner_baseline": ("0003_scanner",)})
    conn = FakeConn(done={"0000_scanner_baseline"})  # a fresh install that ran the baseline
    assert apply_migrations(conn, [scanner]) == []


def test_a_replaces_entry_without_its_file_fails(tmp_path):
    scanner = _folder(tmp_path, "scanner", "0001_scanner_a", replaces={"0000_scanner_baseline": ("0003_scanner",)})
    with pytest.raises(MigrationError, match="0000_scanner_baseline"):
        apply_migrations(FakeConn(), [scanner])


def test_migration_folders_order(tmp_path):
    def manifest(name, root, has_migrations=True, replaces=None):
        path = tmp_path / root / name
        (path / "migrations").mkdir(parents=True, exist_ok=True)
        return discovery.SourceManifest(
            name=name, title=name, root=root, path=path, module=f"x.{name}",
            assets_module=f"x.{name}.assets", raw_schema=f"raw_{name}", pool=f"source_{name}",
            schedule=discovery.Schedule("interval"),
            migrations=path / "migrations" if has_migrations else None, dbt_package=None,
            secrets=(), settings=(), replaces=replaces or {})

    sources = [manifest("scanner", "instance"), manifest("zeta", "platform"),
               manifest("alpha", "platform", replaces={"0000_alpha_baseline": ("0002_x",)}),
               manifest("none", "platform", has_migrations=False)]
    folders = discovery.migration_folders(sources, [manifest("legacy", "instance")])
    assert [f.owner for f in folders] == ["core", "alpha", "zeta", "scanner", "legacy"]
    assert folders[0].path == discovery.CORE_MIGRATIONS
    assert folders[0].replaces == discovery.CORE_REPLACES
    assert folders[1].replaces == {"0000_alpha_baseline": ("0002_x",)}


def test_default_folders_are_the_enabled_sources():
    assert [f.owner for f in discovery.migration_folders(discovery.sources())][0] == "core"


def test_replaces_must_name_migration_stems(tmp_path):
    folder = tmp_path / "github"
    folder.mkdir()
    (folder / "source.toml").write_text(
        'name = "github"\ntitle = "GitHub"\nraw_schema = "raw_github"\npool = "source_github"\n'
        'schedule = { kind = "interval" }\n'
        '[replaces]\n"0000_github_baseline" = ["../etc"]\n')
    with pytest.raises(discovery.ManifestError, match="replaces"):
        discovery.load_sources([("platform", tmp_path, "x")], None)


def test_core_folder_is_the_platform_migrations_folder():
    assert discovery.CORE_MIGRATIONS == (Path(discovery.__file__).parent / "migrations")
