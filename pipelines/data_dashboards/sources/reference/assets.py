import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import dagster as dg

from ...framework.db import apply_migrations, warehouse
from ...framework.runs import collection_run
from .collect import collect, parse_datasets
from .common import DATASETS, SOURCE
from .download import Downloader
from .osv import parse_ecosystems

_DEPS = [dg.AssetKey(["ops", "collection_runs"]), dg.AssetKey(["observations", "presence_events"])]
TABLES = DATASETS


@dg.multi_asset(
    name="reference_collect",
    group_name="reference",
    pool="source_reference",
    specs=[dg.AssetSpec(["raw_reference", t], deps=_DEPS, group_name="reference")
           for t in TABLES],
    description=("Load the public reference catalogs in REFERENCE_DATASETS (CISA KEV, EPSS, "
                 "CWE, OWASP Top 10 2025, OSV) into raw history. Files are downloaded to a "
                 "temporary directory and deleted after the run."),
)
def reference_collect(context: dg.AssetExecutionContext):
    run_id = context.run.run_id
    # This job doesn't run warehouse_schema; migrations apply once, so this is a no-op when a
    # refresh already applied them (it may not have, right after a deploy).
    with warehouse() as conn:
        apply_migrations(conn)
    try:
        datasets = parse_datasets(os.environ.get("REFERENCE_DATASETS"))
        ecosystems = parse_ecosystems(os.environ.get("REFERENCE_OSV_ECOSYSTEMS"))
    except ValueError as err:
        context.log.error(f"Reference configuration is invalid: {err}")
        with warehouse() as conn, collection_run(conn, run_id, SOURCE, "all") as run:
            run.status_override, run.error_class = "failure", "invalid_configuration"
        results = {t: {"status": "failure", "error_class": "invalid_configuration"}
                   for t in TABLES}
    else:
        with tempfile.TemporaryDirectory(prefix="reference-") as tmp, warehouse() as conn:
            results = collect(conn, Downloader(), run_id, datetime.now(UTC), datasets,
                              ecosystems, Path(tmp))
    for t in TABLES:
        r = results.get(t) or {"status": "not_run"}
        yield dg.MaterializeResult(
            asset_key=["raw_reference", t],
            metadata={"status": r.get("status", "unknown"),
                      "error_class": r.get("error_class") or "",
                      "records_seen": r.get("seen", 0), "records_new": r.get("new", 0)},
        )
    failed = {t: r.get("error_class") or "error" for t, r in results.items()
              if r.get("status") == "failure"}
    # Nothing runs after this job, so a failure can turn its run red (unlike refresh sources,
    # which mustn't hold back dbt).
    if failed:
        raise dg.Failure(
            description="Reference datasets failed: " + ", ".join(
                f"{t} ({e})" for t, e in sorted(failed.items()))
            + ". See ops.collection_runs and marts.source_freshness.",
            metadata={"failed": dg.MetadataValue.json(failed)})


ASSETS = [reference_collect]
