"""source_health's warehouse query against a real scratch warehouse (never the live one)."""

import os

import pytest

from data_dashboards.definitions import latest_phases
from data_dashboards.framework.db import apply_migrations, warehouse

pytestmark = pytest.mark.integration

if not os.environ.get("WAREHOUSE_DB", "").endswith("_test"):
    pytest.skip("integration tests need a scratch WAREHOUSE_DB named *_test", allow_module_level=True)


def test_latest_attempt_per_dataset_across_the_run_lineage():
    rows = [("health-root", "scanner", "issues", "failure", "2026-01-01 10:00+00"),
            ("health-root", "scanner", "schema", "success", "2026-01-01 10:00+00"),
            ("health-new", "scanner", "issues", "success", "2026-01-01 11:00+00"),
            ("health-other", "scanner", "projects", "failure", "2026-01-01 11:00+00")]
    with warehouse() as conn:
        apply_migrations(conn)
        with conn.cursor() as cur:
            for run_id, source, dataset, status, started in rows:
                cur.execute("""INSERT INTO ops.collection_runs
                                   (run_id, source, dataset, status, started_at)
                               VALUES (%s, %s, %s, %s, %s)""",
                            (run_id, source, dataset, status, started))
        got = latest_phases(conn, ["health-new", "health-root"])
    assert got == [("scanner", "issues", "success", None), ("scanner", "schema", "success", None)]
