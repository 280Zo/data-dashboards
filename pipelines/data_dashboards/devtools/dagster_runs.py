"""Dagster runs, for scripts/test-changed.sh and scripts/go-live.sh. Standard library only: the
scripts send this file to the webserver container's python (which may run older code), which
asks Dagster's GraphQL API on localhost:3000.

  docker compose exec -T dagster-webserver python - active < dagster_runs.py
  docker compose exec -T dagster-webserver python - since <unix seconds> < dagster_runs.py
  docker compose exec -T dagster-webserver python - assets < dagster_runs.py
  docker compose exec -T dagster-webserver python - instigators < dagster_runs.py

active and since print the matching run ids, space-separated (nothing when there are none).
assets prints JSON {asset key: latest materialization time (unix seconds) or null}; instigators
prints JSON [{kind, name, status, cursor}] for the repository, its jobs, sensors and schedules
(baseline.py, template plan P0). All read-only queries.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request


def graphql_host(env=os.environ) -> str:
    """Where Dagster's webserver answers: localhost inside its own container (the default), or
    DAGSTER_GRAPHQL_HOST (dagster-webserver, from the pipelines container; go-live)."""
    host = (env.get("DAGSTER_GRAPHQL_HOST") or "localhost").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", host):
        raise ValueError("DAGSTER_GRAPHQL_HOST must be a plain host name")
    return host


URL = f"http://{graphql_host()}:3000/graphql"
_RESULTS = "{ ... on Runs { results { runId jobName status } } ... on PythonError { message } }"
ACTIVE_QUERY = ("{ runsOrError(filter: {statuses: [QUEUED, NOT_STARTED, STARTING, STARTED, "
                "CANCELING]}) " + _RESULTS + " }")


class DagsterQueryError(Exception):
    pass


def since_query(created_after: float) -> str:
    return "{ runsOrError(filter: {createdAfter: " + repr(float(created_after)) + "}) " + _RESULTS + " }"


def run_ids(answer: dict) -> list[str]:
    runs = ((answer or {}).get("data") or {}).get("runsOrError") or {}
    if "results" not in runs:
        raise DagsterQueryError(f"Dagster refused the run query: {runs.get('message', runs)}")
    return [r["runId"] for r in runs["results"]]


ASSETS_QUERY = ("{ assetNodes { assetKey { path } assetMaterializations(limit: 1) { timestamp } } }")
INSTIGATORS_QUERY = (
    "{ repositoriesOrError { ... on RepositoryConnection { nodes { name location { name } "
    "jobs { name } sensors { name sensorState { status typeSpecificData { "
    "... on SensorData { lastCursor } } } } schedules { name scheduleState { status } } } } "
    "... on PythonError { message } } }")


def asset_times(answer: dict) -> dict:
    nodes = ((answer or {}).get("data") or {}).get("assetNodes")
    if nodes is None:
        raise DagsterQueryError("Dagster refused the asset query")
    out = {}
    for node in nodes:
        key = "/".join(node["assetKey"]["path"])
        events = node.get("assetMaterializations") or []
        out[key] = float(events[0]["timestamp"]) / 1000 if events else None
    return out


def instigators(answer: dict) -> list[dict]:
    repos = ((answer or {}).get("data") or {}).get("repositoriesOrError") or {}
    if "nodes" not in repos:
        raise DagsterQueryError(f"Dagster refused the repository query: {repos.get('message', repos)}")
    out = []
    for repo in repos["nodes"]:
        location = (repo.get("location") or {}).get("name")
        out.append({"kind": "repository", "name": f"{location}/{repo['name']}", "status": None,
                    "cursor": None})
        out += [{"kind": "job", "name": j["name"], "status": None, "cursor": None}
                for j in repo.get("jobs") or []]
        for s in repo.get("sensors") or []:
            state = s.get("sensorState") or {}
            out.append({"kind": "sensor", "name": s["name"], "status": state.get("status"),
                        "cursor": (state.get("typeSpecificData") or {}).get("lastCursor")})
        for s in repo.get("schedules") or []:
            out.append({"kind": "schedule", "name": s["name"],
                        "status": (s.get("scheduleState") or {}).get("status"), "cursor": None})
    return out


def query(text: str, url: str = URL) -> dict:
    request = urllib.request.Request(url, json.dumps({"query": text}).encode(),
                                     {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def main(argv: list[str]) -> int:
    if argv[:1] == ["active"]:
        print(" ".join(run_ids(query(ACTIVE_QUERY))))
    elif argv[:1] == ["since"] and len(argv) == 2:
        print(" ".join(run_ids(query(since_query(float(argv[1]))))))
    elif argv[:1] == ["assets"]:
        print(json.dumps(asset_times(query(ASSETS_QUERY))))
    elif argv[:1] == ["instigators"]:
        print(json.dumps(instigators(query(INSTIGATORS_QUERY))))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
