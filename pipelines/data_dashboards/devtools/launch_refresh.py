"""scripts/go-live.sh's refresh: ONE run of the refresh job with an explicit asset list, submitted
through Dagster's run launcher (so it runs in the code location, with its credentials), then
waited for. Refuses unknown keys and any source collection asset. Run inside pipelines (it
loads the definitions, which need the instance folder and its parsed dbt manifest) through the
image's entrypoint, asking the webserver over GraphQL:

  docker compose exec -T -e DAGSTER_GRAPHQL_HOST=dagster-webserver pipelines \\
      /usr/local/bin/entrypoint.sh python - <tag> <key>... < launch_refresh.py

Prints one JSON line: run id, final status, failed asset checks, and the dbt tests Dagster logged
as observations (singular tests with several parents), which a failed build still fails.
"""

from __future__ import annotations

import json
import re
import sys
import time

_OBSERVED = re.compile(r"instead of an `AssetCheckResult` for dbt test `([^`]+)`")


class LaunchError(Exception):
    pass


def check_keys(keys: list[str], known: set[str], collect: set[str]) -> list[str]:
    if not keys:
        raise LaunchError("no assets to refresh")
    for key in keys:
        if key not in known:
            raise LaunchError(f"unknown asset key {key!r}")
        if key.split("/")[0].startswith("raw_") or key in collect:
            raise LaunchError(f"{key} is a source collection asset; go-live never pulls sources")
    return list(keys)


_EVENTS = """{ runOrError(runId: "%s") { ... on Run { status
  eventConnection(afterCursor: null, limit: 5000) { events { __typename
    ... on MessageEvent { message }
    ... on AssetCheckEvaluationEvent { evaluation { checkName success } } } } } } }"""


def main(argv: list[str]) -> int:
    import dagster as dg
    from dagster_graphql import DagsterGraphQLClient

    from data_dashboards import definitions as d
    from data_dashboards.devtools.dagster_runs import query
    from data_dashboards.sources import ASSETS as SOURCE_ASSETS

    tag, keys = argv[0], argv[1:]
    graph = d.defs.resolve_asset_graph()
    known = {k.to_user_string() for k in graph.get_all_asset_keys()}
    collect = {k.to_user_string() for a in SOURCE_ASSETS for k in getattr(a, "keys", [])}
    try:
        keys = check_keys(keys, known, collect)
    except LaunchError as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    from data_dashboards.devtools.dagster_runs import graphql_host

    from data_dashboards.framework.settings import env

    client = DagsterGraphQLClient(graphql_host(), port_number=3000)
    # the code location's name, as entrypoint.sh renders it into the workspace (template P6)
    location = env("DAGSTER_LOCATION_NAME", default="data_dashboards")
    run_id = client.submit_job_execution(
        d.REFRESH_JOB, repository_location_name=location, repository_name="__repository__",
        asset_selection=[dg.AssetKey(k.split("/")) for k in keys],
        tags={"dd/deploy": tag[:60]})
    print(f"run {run_id}", file=sys.stderr, flush=True)
    deadline, status = time.time() + 3 * 3600, None
    while time.time() < deadline:
        status = client.get_run_status(run_id).value
        if status in ("SUCCESS", "FAILURE", "CANCELED"):
            break
        time.sleep(20)
    run = query(_EVENTS % run_id)["data"]["runOrError"]
    events = run["eventConnection"]["events"]
    checks = [e["evaluation"] for e in events if e["__typename"] == "AssetCheckEvaluationEvent"]
    observed = sorted({hit.group(1) for e in events
                       if (hit := _OBSERVED.search(e.get("message") or ""))})
    print(json.dumps({"run_id": run_id, "status": status, "assets": len(keys),
                      "checks": len(checks),
                      "failed_checks": [c["checkName"] for c in checks if not c["success"]],
                      "observation_tests": observed}))
    return 0 if status == "SUCCESS" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
