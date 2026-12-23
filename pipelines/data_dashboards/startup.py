"""Runs before the code server starts (compose.yaml), then replaces itself with it:

    python -m data_dashboards.startup dagster api grpc ...

With Dagster's default run launcher every run is a subprocess of the code server, so a run
still STARTING, STARTED or CANCELING when the code server starts again (after a reboot or a
killed container) has no worker left. Dagster can't tell, so such a run would hold its pool
and the warehouse-writer slot until run monitoring times it out. They are marked failed here
instead. Any other launcher may run workers that outlive the code server, so nothing is
changed then.

The same goes for the phases those runs were writing: a killed process leaves its
ops.collection_runs row at 'running'. Once the runs are failed, a row still 'running' is
closed as failure / error_class 'abandoned' only when nothing can still be writing it: it
started before this process did (the watchdog restarts the whole container, so every earlier
worker is gone) and Dagster says its run has finished. A row whose run Dagster still calls in
flight, or doesn't know (a deleted run, a phase written outside Dagster), is left alone, and
so is a row of a run this startup has just failed (a run started with the dagster CLI in
another container may still be going): by the next start a live run has written its own
status, and a dead one's row is closed then."""

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import dagster as dg
from dagster._core.launcher import DefaultRunLauncher

from .framework.db import warehouse

LOST_MESSAGE = "Run worker lost: code server restarted"
LOST_STATUSES = [dg.DagsterRunStatus.STARTING, dg.DagsterRunStatus.STARTED,
                 dg.DagsterRunStatus.CANCELING]
ABANDONED = "abandoned"
FINISHED_STATUSES = frozenset({dg.DagsterRunStatus.SUCCESS, dg.DagsterRunStatus.FAILURE,
                               dg.DagsterRunStatus.CANCELED})


def fail_lost_runs(instance) -> list[str]:
    """Marks every in-flight run failed when the instance uses the default run launcher;
    returns their run ids."""
    if not isinstance(instance.run_launcher, DefaultRunLauncher):
        return []
    runs = instance.get_runs(filters=dg.RunsFilter(statuses=LOST_STATUSES))
    for run in runs:
        instance.report_run_failed(run, LOST_MESSAGE)
    return [run.run_id for run in runs]


def close_abandoned_collection_runs(instance, conn, started_before: datetime,
                                    keep_run_ids=()) -> list[int]:
    """Closes ops.collection_runs rows left at 'running' that no process can still be writing
    (see the module docstring): started strictly before `started_before` and of a run Dagster
    has finished. Only with the default run launcher. Rows of `keep_run_ids` (the runs this
    startup just failed: one started with the dagster CLI in another container may still be
    going) wait for the next start. Returns the closed rows' ids."""
    if not isinstance(instance.run_launcher, DefaultRunLauncher):
        return []
    keep = set(keep_run_ids)
    with conn.cursor() as cur:
        cur.execute("SELECT id, run_id, started_at FROM ops.collection_runs "
                    "WHERE status = 'running' ORDER BY id")
        rows = cur.fetchall()
    finished: dict[str, bool] = {}
    closed = []
    for row_id, run_id, started_at in rows:
        if started_at is None or started_at >= started_before or run_id in keep:
            continue
        if run_id not in finished:
            run = instance.get_run_by_id(run_id)
            finished[run_id] = run is not None and run.status in FINISHED_STATUSES
        if finished[run_id]:
            closed.append(row_id)
    if closed:
        with conn.cursor() as cur:
            cur.execute("""UPDATE ops.collection_runs
                           SET status = 'failure', error_class = %s, ended_at = now()
                           WHERE id = ANY(%s) AND status = 'running'""",
                        (ABANDONED, closed))
        conn.commit()
    return closed


DBT_DIR = Path(__file__).resolve().parent.parent / "dbt"
DBT_PARSE_ERROR_ENV = "DD_DBT_PARSE_ERROR"


def _enabled():
    from . import discovery

    return discovery.sources(), discovery.packs()


def prepare_dbt() -> str:
    """When the image's dbt/packages.yml doesn't list exactly the enabled packages: rewrite it
    for them, then dbt deps and dbt parse, so the code location loads a manifest with those
    and no others. That's the case when an enabled source or pack keeps its package in the
    instance folder (mounted at run time, so not in the image's manifest), and when the image
    lists a package that isn't enabled (it lists every platform source's and the default
    packs': a source never enabled has no raw tables, so its models would fail the refresh).
    A dbt failure is kept in DBT_PARSE_ERROR_ENV for the code server it execs: definitions.py
    raises it at load, so Dagster and the healthcheck show it, as for any definitions error
    (no restart loop). Returns "parsed", "skipped" or "failed"."""
    from . import discovery
    from .devtools.sync import render_packages_yml

    os.environ.pop(DBT_PARSE_ERROR_ENV, None)
    try:
        sources, packs = _enabled()
    except discovery.ManifestError as exc:
        # The code location reports it when it loads (a clear error in Dagster).
        print(f"startup: no dbt parse ({exc})", file=sys.stderr)
        return "skipped"
    wanted = render_packages_yml(sources, packs, DBT_DIR)
    current = DBT_DIR / "packages.yml"
    if current.is_file() and current.read_text() == wanted:
        return "skipped"
    current.write_text(wanted)
    env = {**os.environ, "ETL_DB_PASSWORD": os.environ.get("ETL_DB_PASSWORD") or "parse-only"}
    for command in ("deps", "parse"):
        try:
            done = subprocess.run(["dbt", command, "--profiles-dir", ".",
                                   "--no-send-anonymous-usage-stats"], cwd=DBT_DIR, env=env,
                                  capture_output=True, text=True, timeout=600)
            output = f"{(done.stdout or '')[-2000:]}{(done.stderr or '')[-1000:]}"
            failed = done.returncode != 0
        except subprocess.TimeoutExpired:
            output, failed = "timed out after 600 s", True
        if failed:
            message = f"dbt {command} failed for the enabled packages:\n{output}"
            print(f"startup: {message}", file=sys.stderr)
            os.environ[DBT_PARSE_ERROR_ENV] = message
            return "failed"
    print("startup: dbt parsed for the enabled packages", file=sys.stderr)
    return "parsed"


def _instance():
    return dg.DagsterInstance.get()


def _warehouse():
    return warehouse()


def main(argv: list[str]) -> None:
    if not argv:
        sys.exit("usage: python -m data_dashboards.startup <command> [args...]")
    started = datetime.now(UTC)
    prepare_dbt()
    # A failed cleanup mustn't keep the code location down: say so and start it anyway.
    try:
        instance = _instance()
        lost = fail_lost_runs(instance)
        if lost:
            print(f"startup: marked {len(lost)} run(s) failed ({LOST_MESSAGE}): "
                  f"{', '.join(lost)}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"startup: couldn't check for lost runs: {exc}", file=sys.stderr)
    else:
        try:
            with _warehouse() as conn:
                closed = close_abandoned_collection_runs(instance, conn, started, lost or [])
            if closed:
                print(f"startup: closed {len(closed)} collection run row(s) left 'running' "
                      f"as failure/{ABANDONED}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"startup: couldn't close abandoned collection runs: {exc}", file=sys.stderr)
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    main(sys.argv[1:])
