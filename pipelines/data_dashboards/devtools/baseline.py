"""The template plan's baseline (P0): what the live install must keep through every phase, taken
read-only, and the check each phase gate runs against it. Runs on the host with python3
(standard library only); every read goes through `docker compose exec -T`:
- warehouse row counts as etl, through psql, inside a read-only transaction, SELECT only;
- asset keys, latest materialization times and sensor/schedule/job/repository names and states
  from Dagster's GraphQL API (dagster_runs.py, sent to the webserver container's python);
- Superset dashboard ids, slugs and published flags (no titles) from the superset container.

  python3 -m data_dashboards.devtools.baseline snapshot --label L --out FILE
  python3 -m data_dashboards.devtools.baseline compare FILE [--pre FILE]

compare prints OK, or one line per problem, and exits 0 or 1. The snapshot holds counts, names
and times only; store it in the instance repo (it describes one install).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# The platform's own marts; an install adds its packs' with --key-marts. compare counts the
# marts its reference snapshot lists.
KEY_MARTS = ("marts.source_freshness", "marts.forecast_ranges", "marts.platform_refresh_history")
RAW_SCHEMAS_QUERY = ("SELECT table_schema, table_name FROM information_schema.tables "
                     "WHERE table_schema LIKE 'raw\\_%' AND table_type = 'BASE TABLE' ORDER BY 1, 2")
MARTS_PRESENT_QUERY = ("SELECT table_schema, table_name FROM information_schema.tables "
                       "WHERE table_schema = 'marts' ORDER BY 1, 2")
_IDENT = re.compile(r"[a-z_][a-z0-9_]*")
_WRITES = re.compile(
    r"\b(insert|update|delete|merge|truncate|drop|alter|create|grant|revoke|copy|call|do|vacuum|"
    r"analyze|cluster|reindex|refresh|lock|set_config|nextval|setval|pg_terminate_backend|"
    r"pg_cancel_backend|pg_reload_conf|lo_\w+|dblink\w*|pg_read_\w+|pg_write_\w+)\b", re.I)
REPO = Path(__file__).resolve().parents[3]


def warehouse_db(repo: Path = REPO) -> str:
    """The warehouse database's name: WAREHOUSE_DB from the environment, else from the repo's
    .env, else the default, warehouse."""
    import os

    from .sync import parse_env_file

    if os.environ.get("WAREHOUSE_DB"):
        return os.environ["WAREHOUSE_DB"]
    dotenv = repo / ".env"
    env = parse_env_file(dotenv.read_text()) if dotenv.is_file() else {}
    return env.get("WAREHOUSE_DB") or "warehouse"


def is_read_only(sql: str) -> bool:
    """One SELECT (or WITH … SELECT) statement, nothing that writes or acts."""
    text = sql.strip().rstrip(";").strip()
    if ";" in text or not re.match(r"(select|with)\b", text, re.I):
        return False
    return not _WRITES.search(text)


class Psql:
    """Warehouse reads as etl through the postgres container, in a READ ONLY transaction."""

    def query(self, sql: str) -> list[tuple]:
        if not is_read_only(sql):
            raise ValueError("baseline sends SELECT statements only")
        script = f"BEGIN READ ONLY;\n{sql};\nROLLBACK;\n"
        out = subprocess.run(
            ["docker", "compose", "exec", "-T", "postgres", "psql", "-q", "-At", "-F", "\t",
             "-v", "ON_ERROR_STOP=1", "-U", "etl", "-d", warehouse_db()],
            input=script, capture_output=True, text=True, check=True, cwd=REPO).stdout
        rows = []
        for line in out.splitlines():
            if line:
                rows.append(tuple(_number(v) for v in line.split("\t")))
        return rows


def _number(value: str):
    return int(value) if re.fullmatch(r"-?\d+", value) else value


def _count_query(tables: list[str]) -> str:
    parts = []
    for name in tables:
        schema, table = name.split(".", 1)
        if not (_IDENT.fullmatch(schema) and _IDENT.fullmatch(table)):
            raise ValueError(f"unexpected table name {name!r}")
        parts.append(f"SELECT '{schema}.{table}', count(*) FROM \"{schema}\".\"{table}\"")
    return " UNION ALL ".join(parts)


def key_marts(extra: str | None) -> tuple[str, ...]:
    """KEY_MARTS plus a comma-separated list of schema.table names, each checked."""
    names = [*KEY_MARTS, *(n.strip() for n in (extra or "").split(",") if n.strip())]
    for name in names:
        schema, _, table = name.partition(".")
        if not (_IDENT.fullmatch(schema) and _IDENT.fullmatch(table)):
            raise ValueError(f"unexpected table name {name!r}")
    return tuple(dict.fromkeys(names))


def snapshot(conn, superset_rows: list[dict], asset_keys: list[str], collected: dict[str, float],
             label: str = "snapshot", instigators: list[dict] | None = None,
             marts_wanted: tuple[str, ...] = KEY_MARTS) -> dict:
    raw = [f"{s}.{t}" for s, t in conn.query(RAW_SCHEMAS_QUERY)]
    present = {f"{s}.{t}" for s, t in conn.query(MARTS_PRESENT_QUERY)}
    marts = [m for m in marts_wanted if m in present]
    counts = dict(conn.query(_count_query(raw + marts))) if raw or marts else {}
    return {
        "label": label,
        "taken_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "raw_counts": {t: counts[t] for t in sorted(raw)},
        "mart_counts": {m: counts.get(m) for m in marts_wanted},
        "asset_keys": sorted(asset_keys),
        "collected": dict(sorted(collected.items())),
        "dashboards": sorted(({"id": d["id"], "slug": d.get("slug"),
                               "published": bool(d.get("published"))} for d in superset_rows),
                             key=lambda d: d["id"]),
        "instigators": sorted(instigators or [], key=lambda i: (i["kind"], i["name"])),
    }


def compare(base: dict, now: dict, pre: dict | None) -> list[str]:
    problems = []
    for table, was in base.get("raw_counts", {}).items():
        is_ = now.get("raw_counts", {}).get(table)
        if is_ is None:
            problems.append(f"{table}: missing (was {was})")
        elif is_ < was:
            problems.append(f"{table}: {is_} < {was}")
    if pre is not None:
        for mart, was in pre.get("mart_counts", {}).items():
            is_ = now.get("mart_counts", {}).get(mart)
            if is_ != was:
                problems.append(f"{mart}: {is_} rows, pre-snapshot had {was}")
    keys_then, keys_now = set(base.get("asset_keys", [])), set(now.get("asset_keys", []))
    problems += [f"asset key added: {k}" for k in sorted(keys_now - keys_then)]
    problems += [f"asset key removed: {k}" for k in sorted(keys_then - keys_now)]
    then = {(i["kind"], i["name"]): i for i in base.get("instigators", [])}
    later = {(i["kind"], i["name"]): i for i in now.get("instigators", [])}
    for kind, name in sorted(set(then) | set(later)):
        a, b = then.get((kind, name)), later.get((kind, name))
        if a is None:
            problems.append(f"{kind} {name}: added")
        elif b is None:
            problems.append(f"{kind} {name}: missing")
        elif a.get("status") != b.get("status"):
            problems.append(f"{kind} {name}: {a.get('status')} -> {b.get('status')}")
    boards = {d["id"]: d for d in now.get("dashboards", [])}
    for d in base.get("dashboards", []):
        n = boards.get(d["id"])
        if n is None:
            problems.append(f"dashboard {d['id']}: missing")
            continue
        for field in ("slug", "published"):
            if n.get(field) != d.get(field):
                problems.append(f"dashboard {d['id']}: {field} {d.get(field)} -> {n.get(field)}")
    for source, at in base.get("collected", {}).items():
        later_at = now.get("collected", {}).get(source)
        if later_at is not None and later_at < at:
            problems.append(f"{source}: last collected earlier than at {base.get('label')}")
    return problems


def _exec_python(service: str, program: str, args: list[str], entrypoint: bool = False) -> str:
    cmd = ["docker", "compose", "exec", "-T", service]
    if entrypoint:
        cmd.append("/usr/local/bin/entrypoint.sh")
    return subprocess.run([*cmd, "python", "-", *args], input=program, capture_output=True,
                          text=True, check=True, cwd=REPO).stdout


_SUPERSET_DASHBOARDS = """
import json
from superset.app import create_app
app = create_app()
with app.app_context():
    from superset import db
    from superset.models.dashboard import Dashboard
    rows = [{"id": d.id, "slug": d.slug, "published": bool(d.published)}
            for d in db.session.query(Dashboard).all()]
print("BASELINE_JSON " + json.dumps(rows))
"""


def _json_line(output: str, marker: str = "BASELINE_JSON "):
    for line in reversed(output.splitlines()):
        if line.startswith(marker):
            return json.loads(line[len(marker):])
    raise RuntimeError("no result line in the container's output")


def gather(label: str, marts_wanted: tuple[str, ...] = KEY_MARTS) -> dict:
    runs = (REPO / "pipelines" / "data_dashboards" / "devtools" / "dagster_runs.py").read_text()
    assets = json.loads(_exec_python("dagster-webserver", runs, ["assets"]).strip())
    instigators = json.loads(_exec_python("dagster-webserver", runs, ["instigators"]).strip())
    dashboards = _json_line(_exec_python("superset", _SUPERSET_DASHBOARDS, []))
    collected: dict[str, float] = {}
    for key, at in assets.items():
        top = key.split("/", 1)[0]
        if top.startswith("raw_") and at is not None:
            source = top[len("raw_"):]
            collected[source] = max(collected.get(source, 0.0), at)
    return snapshot(Psql(), dashboards, list(assets), collected, label=label,
                    instigators=instigators, marts_wanted=marts_wanted)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="baseline")
    sub = parser.add_subparsers(dest="command", required=True)
    snap = sub.add_parser("snapshot")
    snap.add_argument("--label", required=True)
    snap.add_argument("--out", required=True, type=Path)
    snap.add_argument("--key-marts", help="more marts to count, comma-separated schema.table")
    cmp_ = sub.add_parser("compare")
    cmp_.add_argument("file", type=Path)
    cmp_.add_argument("--pre", type=Path)
    args = parser.parse_args(argv)
    if args.command == "snapshot":
        result = gather(args.label, key_marts(args.key_marts))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")
        print(f"{args.out}: {len(result['raw_counts'])} raw tables, "
              f"{sum(v is not None for v in result['mart_counts'].values())} key marts, "
              f"{len(result['asset_keys'])} asset keys, {len(result['instigators'])} instigators, "
              f"{len(result['dashboards'])} dashboards")
        return 0
    base = json.loads(args.file.read_text())
    pre = json.loads(args.pre.read_text()) if args.pre else None
    wanted = key_marts(",".join((pre or base).get("mart_counts", {})))
    problems = compare(base, gather("now", wanted), pre)
    print("\n".join(problems) if problems else "OK")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
