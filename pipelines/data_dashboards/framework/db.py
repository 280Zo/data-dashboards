"""Warehouse connections and versioned schema migrations."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg2

from .secrets import read_secret

_MIGRATION_LOCK_ID = 7_310_001


def warehouse_dsn() -> dict:
    return {
        "host": os.environ.get("PG_HOST", "postgres"),
        "port": int(os.environ.get("PG_PORT", "5432")),
        "dbname": os.environ.get("WAREHOUSE_DB") or "warehouse",
        "user": os.environ.get("WAREHOUSE_USER", "etl"),
        "password": read_secret("etl_db_password"),
        "application_name": "dd-pipelines",
    }


@contextmanager
def warehouse() -> Iterator[psycopg2.extensions.connection]:
    conn = psycopg2.connect(**warehouse_dsn())
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


class MigrationError(RuntimeError):
    pass


def _plan(folders, done: set[str]) -> list[tuple[str, Path, bool]]:
    """(stem, file, run) for every migration not yet applied, in order; run False means a
    baseline recorded without running. Every check happens here, before anything runs."""
    seen: dict[str, Path] = {}
    steps = []
    for folder in folders:
        files = sorted(folder.path.glob("*.sql")) if folder.path.is_dir() else []
        stems = {p.stem for p in files}
        missing = sorted(set(folder.replaces) - stems)
        if missing:
            raise MigrationError(f"{folder.owner}: replaces names {', '.join(missing)}, but "
                                 f"{folder.path} has no such file")
        for path in files:
            stem = path.stem
            if stem in seen:
                raise MigrationError(f"migration {stem} is in both {seen[stem]} and {path}; "
                                     "stems must be unique across folders")
            seen[stem] = path
            if stem in done:
                continue
            replaced = tuple(folder.replaces.get(stem, ()))
            have = [s for s in replaced if s in done]
            if replaced and len(have) == len(replaced):
                steps.append((stem, path, False))
            elif have:
                raise MigrationError(f"baseline {stem} replaces {', '.join(replaced)}; only "
                                     f"{', '.join(have)} {'is' if len(have) == 1 else 'are'} "
                                     "applied")
            else:
                steps.append((stem, path, True))
    return steps


def apply_migrations(conn, folders=None) -> list[str]:
    """Apply each folder's NNNN_name.sql exactly once: core, then sources, then packs
    (discovery.migration_folders; None means the enabled sources and packs). A baseline whose replaced
    legacy stems are all applied (an existing install) is recorded without running and
    returned as "<stem> (recorded)"; on a fresh database it runs; when only some are applied
    nothing runs and MigrationError says which. Returns the stems applied, in order."""
    if folders is None:
        from .. import discovery

        folders = discovery.migration_folders(discovery.sources(), discovery.packs())
    applied: list[str] = []
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK_ID,))
        cur.execute(
            """CREATE TABLE IF NOT EXISTS ops.schema_migrations (
                   version text PRIMARY KEY,
                   applied_at timestamptz NOT NULL DEFAULT now())"""
        )
        cur.execute("SELECT version FROM ops.schema_migrations")
        done = {row[0] for row in cur.fetchall()}
        for stem, path, run in _plan(folders, done):
            if run:
                cur.execute(path.read_text(encoding="utf-8"))
            cur.execute("INSERT INTO ops.schema_migrations (version) VALUES (%s)", (stem,))
            applied.append(stem if run else f"{stem} (recorded)")
    conn.commit()
    return applied
