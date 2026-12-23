import os
from datetime import UTC, datetime

import dagster as dg

from ...framework.db import warehouse
from ...framework.runs import collection_run
from ...framework.secrets import SecretError, read_source_secret
from .client import HackerOneClient, rate_share
from .collect import SOURCE, TABLES, CollectionFailed, collect, disabled_datasets

_DEPS = [dg.AssetKey(["ops", "collection_runs"]), dg.AssetKey(["observations", "presence_events"])]


def is_configured() -> bool:
    """Whether HackerOne's credentials are filled in (the values themselves aren't returned)."""
    try:
        read_source_secret("hackerone_api_username")
        read_source_secret("hackerone_api_token")
    except SecretError:
        return False
    return True


@dg.multi_asset(
    name="hackerone_collect",
    group_name="hackerone",
    pool="source_hackerone",
    specs=[dg.AssetSpec(["raw_hackerone", t], deps=_DEPS, group_name="hackerone") for t in TABLES],
    description=("Pull HackerOne program datasets (except those in HACKERONE_DISABLED_DATASETS), "
                 "activities, reports, report listings and bounty suggestions into raw history. "
                 "Attachment files aren't downloaded."),
)
def hackerone_collect(context: dg.AssetExecutionContext):
    run_id = context.run.run_id
    # Checked before the credentials, so a typo shows even while HackerOne isn't set up.
    try:
        disabled = disabled_datasets(os.environ.get("HACKERONE_DISABLED_DATASETS"))
        share = rate_share(os.environ.get("HACKERONE_RATE_SHARE"))
    except ValueError as err:
        context.log.error(f"HackerOne configuration is invalid: {err}")
        with warehouse() as conn, collection_run(conn, run_id, SOURCE, "all") as run:
            run.status_override, run.error_class = "failure", "invalid_configuration"
        for t in TABLES:
            yield dg.MaterializeResult(
                asset_key=["raw_hackerone", t],
                metadata={"configured": True, "status": "failure",
                          "error_class": "invalid_configuration", "records_seen": 0,
                          "records_new": 0})
        return
    try:
        username = read_source_secret("hackerone_api_username")
        token = read_source_secret("hackerone_api_token")
    except SecretError:
        context.log.info("HackerOne credentials are not configured; skipping.")
        with warehouse() as conn, collection_run(conn, run_id, SOURCE, "all") as run:
            run.status_override, run.error_class = "skipped", "not_configured"
        for t in TABLES:
            yield dg.MaterializeResult(asset_key=["raw_hackerone", t], metadata={"configured": False})
        return

    client = HackerOneClient(username, token, rate_share=share)
    with warehouse() as conn:
        try:
            results = collect(conn, client, run_id, datetime.now(UTC), disabled=disabled)
        except CollectionFailed as err:
            # Recorded in ops.collection_runs and in each asset's status metadata. Raising here
            # would skip dbt, freezing the other source's models too.
            context.log.error(f"{err}; see ops.collection_runs and marts.source_freshness")
            results = err.results
    for t in TABLES:
        r = results.get(t) or {"status": "not_run", "seen": 0, "new": 0}
        yield dg.MaterializeResult(
            asset_key=["raw_hackerone", t],
            metadata={"configured": True, "status": r["status"],
                      "error_class": r.get("error_class") or "",
                      "records_seen": r["seen"], "records_new": r["new"]},
        )


ASSETS = [hackerone_collect]
