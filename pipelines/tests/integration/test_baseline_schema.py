"""The per-folder baselines (template plan, Task 2.2) build exactly the schema the legacy
migration chain built: a scratch warehouse (WAREHOUSE_DB, never the live one) migrated from
baselines is described from the catalog and compared with golden/schema_public.txt, which was
described the same way from the live database. An install's own sources and packs check their
tables with their own tests."""

import os
from pathlib import Path

import pytest

from data_dashboards.devtools import schema_diff as sd
from data_dashboards.framework.db import apply_migrations, warehouse

pytestmark = pytest.mark.integration

if not os.environ.get("WAREHOUSE_DB", "").endswith("_test"):
    pytest.skip("integration tests need a scratch WAREHOUSE_DB named *_test", allow_module_level=True)

GOLDEN = Path(__file__).resolve().parent.parent / "golden" / "schema_public.txt"


def _describe(scope):
    with warehouse() as conn:
        apply_migrations(conn)

        def query(sql):
            with conn.cursor() as cur:
                cur.execute(sql)
                return cur.fetchall()

        return sd.describe(query, scope)


def _diff(expected: str, actual: str) -> list[str]:
    import difflib

    return list(difflib.unified_diff(expected.splitlines(), actual.splitlines(), "expected",
                                     "baselines", lineterm="", n=0))


def test_baselines_build_the_public_schema_exactly():
    assert _diff(GOLDEN.read_text(), _describe(sd.PUBLIC_SCOPE)) == []


def test_every_migration_on_a_fresh_database_is_a_baseline_that_ran():
    with warehouse() as conn, conn.cursor() as cur:
        cur.execute("SELECT version FROM ops.schema_migrations ORDER BY version")
        versions = [row[0] for row in cur.fetchall()]
    assert {"0000_core_baseline", "0000_hackerone_baseline", "0000_github_baseline",
            "0000_reference_baseline"} <= set(versions)
    # Besides the baselines, only the enabled packs' own migrations.
    from data_dashboards import discovery

    pack_stems = {p.stem for pack in discovery.packs() if pack.migrations
                  for p in pack.migrations.glob("*.sql")}
    assert not [v for v in versions if not v.startswith("0000_") and v not in pack_stems]
