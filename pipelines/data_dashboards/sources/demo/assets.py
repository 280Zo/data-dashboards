import os
from datetime import UTC, date, datetime

import dagster as dg

from ...framework.db import warehouse
from ...framework.presence import record_listing
from ...framework.raw_store import raw_rows, store_raw
from ...framework.runs import collection_run
from .generate import DATASETS, NATURAL_ID, generate

SOURCE = "demo"
SCOPE = "demo"
_DEPS = [dg.AssetKey(["ops", "collection_runs"]), dg.AssetKey(["observations", "presence_events"])]


def is_configured() -> bool:
    """The demo needs no credentials: it's always on once enabled."""
    return True


def load_settings(env) -> tuple[int, int]:
    """(DEMO_SEED, DEMO_MONTHS); a bad value raises ValueError naming the setting."""
    out = []
    for name, default, low, high in (("DEMO_SEED", "42", 0, 2**31 - 1),
                                     ("DEMO_MONTHS", "18", 1, 36)):
        raw = (env.get(name) or "").strip() or default
        if not raw.isdigit() or not low <= int(raw) <= high:
            raise ValueError(f"{name} must be a whole number from {low} to {high}")
        out.append(int(raw))
    return out[0], out[1]


def collect(conn, run_id: str, today: date, seed: int, months: int,
            results: dict | None = None) -> dict[str, dict]:
    """Generates the demo's records as of today and stores the new ones, one collection run per
    dataset, into `results` as each finishes. Teams are listed in full; tickets, events and
    surveys aren't, since the generator keeps a moving window and a ticket leaving it isn't a
    deletion."""
    data = generate(seed, months, today)
    fetched_at = datetime.now(UTC)
    results = {} if results is None else results
    for dataset in DATASETS:
        key = NATURAL_ID[dataset]
        with collection_run(conn, run_id, SOURCE, dataset) as run:
            rows = list(raw_rows(dataset, data[dataset], lambda r, k=key: r[k], run_id,
                                 scope_id=SCOPE, fetched_at=fetched_at))
            run.records_seen = len(rows)
            run.records_new = store_raw(conn, SOURCE, dataset, rows)
            record_listing(conn, run_id=run_id, source=SOURCE, dataset=dataset, scope_id=SCOPE,
                           current={r["natural_id"]: r["content_hash"] for r in rows},
                           complete=dataset == "teams")
        results[dataset] = {"status": "success", "seen": run.records_seen,
                            "new": run.records_new}
    return results


@dg.multi_asset(
    name="demo_collect",
    group_name="demo",
    pool="source_demo",
    specs=[dg.AssetSpec(["raw_demo", d], deps=_DEPS, group_name="demo") for d in DATASETS],
    description=("Generate the demo's made-up support desk (teams, tickets, ticket events, "
                 "satisfaction surveys) from DEMO_SEED, DEMO_MONTHS back, and store what's new."),
)
def demo_collect(context: dg.AssetExecutionContext):
    run_id = context.run.run_id
    try:
        seed, months = load_settings(os.environ)
    except ValueError as err:
        context.log.error(f"Demo configuration is invalid: {err}")
        with warehouse() as conn, collection_run(conn, run_id, SOURCE, "all") as run:
            run.status_override, run.error_class = "failure", "invalid_configuration"
        results, default = {}, {"status": "failure", "error_class": "invalid_configuration"}
    else:
        default, results = {"status": "failure", "error_class": "generation_failed"}, {}
        try:
            with warehouse() as conn:
                collect(conn, run_id, datetime.now(UTC).date(), seed, months, results)
        except Exception as err:
            # collection_run recorded it in ops.collection_runs; raising would skip dbt for
            # every source.
            context.log.error(f"Demo generation failed ({type(err).__name__}); see "
                              "ops.collection_runs")
    for d in DATASETS:
        r = results.get(d) or default
        yield dg.MaterializeResult(
            asset_key=["raw_demo", d],
            metadata={"configured": True, "status": r["status"],
                      "error_class": r.get("error_class") or "",
                      "records_seen": r.get("seen", 0), "records_new": r.get("new", 0)})


ASSETS = [demo_collect]
