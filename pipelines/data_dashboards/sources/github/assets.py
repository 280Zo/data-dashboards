import os
from datetime import UTC, datetime

import dagster as dg

from ...framework.db import warehouse
from ...framework.runs import collection_run
from ...framework.secrets import SecretError, read_source_secret
from .client import GitHubClient
from .collect import SOURCE, TABLES, CollectionFailed, collect, collect_seconds
from .sizing import SettingsError, load_settings

_DEPS = [dg.AssetKey(["ops", "collection_runs"]), dg.AssetKey(["observations", "presence_events"])]
_SECRETS = ("github_app_id", "github_installation_id", "github_app_private_key")
# Requests one run may send, retries and token requests included: about 80% of an hour of the
# installation's 15,000, so one run never takes the whole budget other installs share.
MAX_REQUESTS_PER_RUN = 12_000


def is_configured() -> bool:
    """Whether GITHUB_ORG and the app's three secrets are filled in (values not returned)."""
    if not (os.environ.get("GITHUB_ORG") or "").strip():
        return False
    try:
        for name in _SECRETS:
            read_source_secret(name)
    except SecretError:
        return False
    return True


@dg.multi_asset(
    name="github_collect",
    group_name="github",
    pool="source_github",
    specs=[dg.AssetSpec(["raw_github", t], deps=_DEPS, group_name="github") for t in TABLES],
    description=("Pull the GitHub org's repositories, pull requests and default-branch commits "
                 "(GITHUB_BACKFILL_MONTHS back) into raw history, at most "
                 "GITHUB_COLLECT_MINUTES_PER_RUN minutes a run: updates first, then the "
                 "backfill, which resumes next run."),
)
def github_collect(context: dg.AssetExecutionContext):
    run_id = context.run.run_id
    if not is_configured():
        context.log.info("GitHub is not configured (GITHUB_ORG or secrets missing); skipping.")
        with warehouse() as conn, collection_run(conn, run_id, SOURCE, "all") as run:
            run.status_override, run.error_class = "skipped", "not_configured"
        for t in TABLES:
            yield dg.MaterializeResult(asset_key=["raw_github", t], metadata={"configured": False})
        return

    client = None
    with warehouse() as conn:
        with collection_run(conn, run_id, SOURCE, "all") as run:
            try:
                settings = load_settings(os.environ)
                seconds = collect_seconds(os.environ)
                client = GitHubClient(settings.app_id, settings.installation_id,
                                      settings.private_key, max_requests=MAX_REQUESTS_PER_RUN)
            except (SettingsError, ValueError) as err:
                # Names the setting, never a value.
                context.log.error(f"GitHub configuration is invalid: {err}")
                run.status_override, run.error_class = "failure", "invalid_configuration"
        if client is None:
            results = {}
            default = {"status": "failure", "error_class": "invalid_configuration"}
        else:
            default = {"status": "not_run"}
            try:
                results = collect(conn, client, run_id, datetime.now(UTC), org=settings.org,
                                  months=settings.months, budget_seconds=seconds)
            except CollectionFailed as err:
                # Recorded in ops.collection_runs and each asset's metadata; raising would
                # skip dbt for every source.
                context.log.error(f"{err}; see ops.collection_runs and marts.source_freshness")
                results = err.results
    for t in TABLES:
        r = results.get(t) or default
        yield dg.MaterializeResult(
            asset_key=["raw_github", t],
            metadata={"configured": True, "status": r.get("status", "unknown"),
                      "error_class": r.get("error_class") or "",
                      "records_seen": r.get("seen", 0), "records_new": r.get("new", 0)},
        )


ASSETS = [github_collect]
