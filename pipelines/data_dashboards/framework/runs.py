"""Per-source collection run records in ops.collection_runs."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from .http import RequestStats


@dataclass
class CollectionRun:
    run_id: str
    source: str
    dataset: str
    stats: RequestStats = field(default_factory=RequestStats)
    records_seen: int = 0
    records_new: int = 0
    status_override: str | None = None
    error_class: str | None = None


@contextmanager
def collection_run(conn, run_id: str, source: str, dataset: str) -> Iterator[CollectionRun]:
    run = CollectionRun(run_id, source, dataset)
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO ops.collection_runs (run_id, source, dataset, status)
               VALUES (%s, %s, %s, 'running')
               ON CONFLICT (run_id, source, dataset)
               DO UPDATE SET status = 'running', started_at = now(), ended_at = NULL""",
            (run_id, source, dataset),
        )
    conn.commit()
    status, error_class = "success", None
    try:
        yield run
        if run.status_override:
            status, error_class = run.status_override, run.error_class
    except BaseException as exc:
        # BaseException too: Dagster cancellation and max-runtime kills must not commit half a phase.
        conn.rollback()
        # An exception may say what failed more precisely (e.g. "failed_programs:2").
        own = getattr(exc, "error_class", None)
        status, error_class = "failure", own if isinstance(own, str) and own else type(exc).__name__
        raise
    finally:
        s = run.stats
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE ops.collection_runs
                   SET status = %s, ended_at = now(), requests = %s, retries = %s,
                       http_429 = %s, http_errors = %s, records_seen = %s,
                       records_new = %s, error_class = %s
                   WHERE run_id = %s AND source = %s AND dataset = %s""",
                (status, s.requests, s.retries, s.http_429, s.http_errors,
                 run.records_seen, run.records_new, error_class, run_id, source, dataset),
            )
        conn.commit()
