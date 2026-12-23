"""Helpers for scripts/go-live.sh (runs on the host with python3; standard library only).

  python3 -m data_dashboards.devtools.golive services <service>...
  python3 -m data_dashboards.devtools.golive needs-build <deployed rev> <head rev> <file>...
  python3 -m data_dashboards.devtools.golive non-dbt <file>...
  python3 -m data_dashboards.devtools.golive keys <migrations 0|1> <extra keys, comma-separated> < dbt-ls-json
  python3 -m data_dashboards.devtools.golive instance-dir
  python3 -m data_dashboards.devtools.golive instance-fingerprint <instance dir>
  python3 -m data_dashboards.devtools.golive needs-recreate <deployed fingerprint> <current>
  python3 -m data_dashboards.devtools.golive project-name     # the compose project's name
  python3 -m data_dashboards.devtools.golive warehouse-db     # the warehouse database's name
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

ALLOWED_SERVICES = ("pipelines", "dagster-webserver", "dagster-daemon")
ALWAYS = ["platform/dashboard_data_generation", "platform/dashboard_warmup"]
# warehouse_schema (definitions.PLATFORM_TABLES): applies pending migrations.
WAREHOUSE_SCHEMA_KEYS = ["observations/presence_events", "observations/scope_listings",
                         "ops/collection_runs", "ops/refresh_runs", "ops/schema_drift"]
LIMIT = 40


class GoLiveError(Exception):
    pass


def check_services(services: list[str]) -> list[str]:
    for service in services:
        if service not in ALLOWED_SERVICES:
            raise GoLiveError(f"go-live restarts only {', '.join(ALLOWED_SERVICES)}, not {service}")
    return list(services)


def needs_image_build(deployed_rev: str, head_rev: str, changed: list[str]) -> bool:
    if deployed_rev.strip() in ("", "unknown"):
        return True
    if deployed_rev == head_rev:
        return False
    return any(p.startswith("pipelines/") or p == "compose.yaml" for p in changed)


def non_dbt_code(changed: list[str]) -> list[str]:
    """Changed platform code whose assets go-live can't derive from dbt (name them: --assets)."""
    return [p for p in changed if p.startswith("pipelines/data_dashboards/")
            and not p.startswith("pipelines/data_dashboards/devtools/")
            and not _PACKAGE_DBT.fullmatch(p)]


# A source's or pack's dbt package: selected through dbt ls, like the root project.
_PACKAGE_DBT = re.compile(r"pipelines/data_dashboards/(sources|packs)/[^/]+/dbt/.+")


def parse_dbt_ls(output: str) -> list[dict]:
    nodes = []
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        node = json.loads(line)
        if node.get("resource_type") in ("model", "seed", "snapshot"):
            nodes.append(node)
    return nodes


def asset_keys_for(nodes: list[dict], migrations_changed: bool = False,
                   extra: list[str] | None = None, limit: int = LIMIT) -> list[str]:
    """Dagster keys (<schema>/<model name>; dagster-dbt ignores an alias) for the changed dbt nodes
    and their children, plus the data generation and warm-up whenever anything is refreshed."""
    keys = set()
    for node in nodes:
        config = node.get("config") or {}
        keys.add(f"{config.get('schema') or 'staging'}/{node['name']}")
    if len(keys) > limit:
        raise GoLiveError(f"{len(keys)} models changed (state:modified+), over go-live's limit of "
                          f"{limit}: name the assets with --assets, or run the refresh deliberately")
    keys.update(extra or [])
    if migrations_changed:
        keys.update(WAREHOUSE_SCHEMA_KEYS)
    if keys:
        keys.update(ALWAYS)
    return sorted(keys)


_GENERATED = {"__pycache__", "target", "dbt_packages", "logs"}


def instance_fingerprint(base: Path) -> str:
    """A hash of the instance's code (every file under sources/ and packs/, by path and
    content; generated folders skipped, links never followed), or "none" without a folder.
    Compose doesn't recreate a container when a mounted file changes: go-live compares this
    with the fingerprint saved at the last deploy and recreates the services when it differs."""
    if not base.is_dir():
        return "none"
    digest = hashlib.sha256()
    for kind in ("sources", "packs"):
        top = base / kind
        if not top.is_dir():
            continue
        for here, dirs, files in os.walk(top, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in _GENERATED)
            for name in sorted(files):
                if name.endswith(".pyc"):
                    continue
                path = Path(here) / name
                rel = path.relative_to(base).as_posix().encode()
                body = (b"link:" + os.readlink(path).encode() if path.is_symlink()
                        else path.read_bytes())
                digest.update(len(rel).to_bytes(4, "big") + rel)
                digest.update(len(body).to_bytes(8, "big") + body)
    return digest.hexdigest()


def needs_recreate(deployed: str, current: str) -> bool:
    """The instance code differs from what the running services were started with (or that's
    unknown)."""
    deployed = deployed.strip()
    return not re.fullmatch(r"[0-9a-f]{64}|none", deployed) or deployed != current


def project_name(repo: Path, env=os.environ) -> str:
    """The compose project's name as compose takes it: COMPOSE_PROJECT_NAME from the environment,
    else from .env, else compose.yaml's name (template P6: an install may keep its old one)."""
    from .sync import parse_env_file

    name = (env.get("COMPOSE_PROJECT_NAME") or "").strip()
    if not name and (repo / ".env").is_file():
        name = (parse_env_file((repo / ".env").read_text()).get("COMPOSE_PROJECT_NAME") or "").strip()
    if not name:
        found = re.search(r"^name:\s*([a-z0-9][a-z0-9_-]*)\s*$", (repo / "compose.yaml").read_text(),
                          re.MULTILINE)
        name = found.group(1) if found else ""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
        raise GoLiveError(f"compose project name {name!r} isn't one compose accepts")
    return name


LISTS = ("ENABLED_SOURCES", "ENABLED_PACKS")


def empty_lists(repo: Path) -> list[str]:
    """The lists .env leaves empty or unset. An empty list means the demo (template P7), so a
    deploy that left one empty would swap an install's sources or packs for the demo's."""
    from .sync import parse_env_file

    dotenv = repo / ".env"
    env = parse_env_file(dotenv.read_text()) if dotenv.is_file() else {}
    return [key for key in LISTS if not (env.get(key) or "").strip(" ,")]


def report(lines: dict) -> str:
    return "\n".join(f"{k}: {v}" for k, v in list(lines.items())[:8])


def main(argv: list[str]) -> int:
    command, args = argv[0], argv[1:]
    try:
        if command == "services":
            print(" ".join(check_services(args)))
        elif command == "needs-build":
            return 0 if needs_image_build(args[0], args[1], args[2:]) else 1
        elif command == "non-dbt":
            print(" ".join(non_dbt_code(args)))
        elif command == "keys":
            extra = [k for k in args[1].split(",") if k] if len(args) > 1 else []
            if any(not re.fullmatch(r"[a-z0-9_]+/[a-z0-9_]+", k) for k in extra):
                raise GoLiveError("--assets takes keys like marts/findings, comma-separated")
            print(" ".join(asset_keys_for(parse_dbt_ls(sys.stdin.read()), args[0] == "1", extra)))
        elif command == "instance-dir":
            from .sync import instance_dir, parse_env_file

            repo = Path.cwd()
            dotenv = repo / ".env"
            env = parse_env_file(dotenv.read_text()) if dotenv.is_file() else {}
            print(instance_dir(repo, env))
        elif command == "project-name":
            print(project_name(Path.cwd()))
        elif command == "enabled-lists":
            missing = empty_lists(Path(args[0]) if args else Path.cwd())
            if missing:
                raise GoLiveError(
                    f"{' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} empty in "
                    ".env, which now means the demo; list this install's own (for a demo "
                    "install: ENABLED_SOURCES=demo and ENABLED_PACKS=demo)")
            print("ENABLED_SOURCES and ENABLED_PACKS are listed")
        elif command == "warehouse-db":
            from .baseline import warehouse_db

            print(warehouse_db(Path.cwd()))
        elif command == "instance-fingerprint":
            print(instance_fingerprint(Path(args[0])))
        elif command == "needs-recreate":
            return 0 if needs_recreate(args[0], args[1]) else 1
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except GoLiveError as exc:
        print(f"go-live: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
