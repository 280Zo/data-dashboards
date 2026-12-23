"""scripts/go-live.sh's warm-up readout: one run's row of ops.dashboard_warmup_runs, read as the
warehouse writer inside the pipelines container (never as the Postgres superuser), with a bound
parameter and schema-qualified names and operators.

  docker compose exec -T pipelines /usr/local/bin/entrypoint.sh \\
      python -m data_dashboards.devtools.warmup_status <run id>
"""

import re
import sys

QUERY = ("SELECT status, warmed, charts, cache_hits, sampled FROM ops.dashboard_warmup_runs "
         "WHERE run_id OPERATOR(pg_catalog.=) %s ORDER BY id DESC LIMIT 1")
_RUN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def check_run_id(run_id: str) -> str:
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("not a Dagster run id")
    return run_id


def describe(row) -> str:
    if row is None:
        return "no warm-up row for this run"
    status, warmed, charts, hits, sampled = row
    return f"{status} {warmed}/{charts}, cache hits {hits}/{sampled}"


def main(argv: list[str]) -> int:
    from data_dashboards.framework.db import warehouse

    run_id = check_run_id(argv[0] if argv else "")
    with warehouse() as conn, conn.cursor() as cur:
        cur.execute(QUERY, (run_id,))
        print(describe(cur.fetchone()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
