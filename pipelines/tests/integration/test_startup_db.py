"""The startup's collection-run cleanup against a real scratch warehouse (never the live one)."""

import os
from datetime import UTC, datetime

import dagster as dg
import pytest

from data_dashboards import startup
from data_dashboards.framework.db import apply_migrations, warehouse

pytestmark = pytest.mark.integration

if not os.environ.get("WAREHOUSE_DB", "").endswith("_test"):
    pytest.skip("integration tests need a scratch WAREHOUSE_DB named *_test", allow_module_level=True)

BOOT = datetime(2026, 1, 2, 6, 0, tzinfo=UTC)


def test_only_rows_of_finished_runs_started_before_the_boot_are_closed():
    rows = [("abandon-dead", "scanner", "issues", "running", "2026-01-02 05:00+00"),
            ("abandon-dead", "scanner", "projects", "success", "2026-01-02 05:00+00"),
            ("abandon-dead", "scanner", "schema", "running", "2026-01-02 06:00+00"),
            ("abandon-live", "scanner", "issues", "running", "2026-01-02 05:00+00"),
            ("abandon-unknown", "scanner", "issues", "running", "2026-01-02 05:00+00")]
    with dg.instance_for_test() as instance, warehouse() as conn:
        instance.add_run(dg.DagsterRun(job_name="refresh", run_id="abandon-dead",
                                       status=dg.DagsterRunStatus.FAILURE))
        instance.add_run(dg.DagsterRun(job_name="refresh", run_id="abandon-live",
                                       status=dg.DagsterRunStatus.STARTED))
        apply_migrations(conn)
        with conn.cursor() as cur:
            cur.execute("DELETE FROM ops.collection_runs WHERE run_id LIKE 'abandon-%%'")
            for run_id, source, dataset, status, started in rows:
                cur.execute("""INSERT INTO ops.collection_runs
                                   (run_id, source, dataset, status, started_at)
                               VALUES (%s, %s, %s, %s, %s)""",
                            (run_id, source, dataset, status, started))
        conn.commit()
        closed = startup.close_abandoned_collection_runs(instance, conn, BOOT)
        with conn.cursor() as cur:
            cur.execute("""SELECT run_id, dataset, status, error_class, ended_at IS NOT NULL
                           FROM ops.collection_runs WHERE run_id LIKE 'abandon-%%'
                           ORDER BY run_id, dataset""")
            got = cur.fetchall()
    assert len(closed) == 1
    assert got == [("abandon-dead", "issues", "failure", "abandoned", True),
                   ("abandon-dead", "projects", "success", None, False),
                   ("abandon-dead", "schema", "running", None, False),
                   ("abandon-live", "issues", "running", None, False),
                   ("abandon-unknown", "issues", "running", None, False)]


def test_dashboard_data_generation_is_one_row_renewed_by_each_refresh():
    from data_dashboards.definitions import DASHBOARD_GENERATION_SQL

    with warehouse() as conn:
        apply_migrations(conn)
        with conn.cursor() as cur:
            cur.execute(DASHBOARD_GENERATION_SQL, ("run-a",))
            cur.execute(DASHBOARD_GENERATION_SQL, ("run-b",))
            cur.execute("SELECT id, generation FROM marts.dashboard_data_generation")
            rows = cur.fetchall()
    assert rows == [(1, "run-b")]
