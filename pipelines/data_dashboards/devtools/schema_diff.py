"""Schema comparison for the per-folder migration baselines (template plan, Task 2.2).

- normalize_schema_dump(text): a `pg_dump --schema-only` without comments, settings, ownership,
  privileges or restrict keys, its statements sorted, so two dumps of the same end state
  compare equal (column order still counts). Used host-side to compare a database built
  through the legacy migrations with one built from the baselines.
- describe(query, scope): the same end state from the catalog with SELECTs only (columns with
  type, nullability and default; constraints; indexes; sequences), for the integration test,
  whose container has no pg_dump. golden/schema_public.txt is PUBLIC_SCOPE described from the
  live database; an instance describes its own tables with a custom scope into its baselines.

  python3 -m data_dashboards.devtools.schema_diff describe public --db NAME
  python3 -m data_dashboards.devtools.schema_diff describe custom --db NAME \\
      --schemas S1,S2 [--only S1.TABLE,...]
  python3 -m data_dashboards.devtools.schema_diff dump-diff DB_A DB_B SCHEMA...

Both read through `docker compose exec -T postgres psql/pg_dump`, inside a read-only
transaction for describe. Standard library only.
"""

from __future__ import annotations

import argparse
import difflib
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

_IDENT = re.compile(r"[a-z_][a-z0-9_]*")
_DROP_PREFIXES = ("--", "SET ", "SELECT pg_catalog.set_config", "\\restrict", "\\unrestrict")
_DROP_STATEMENT = re.compile(
    r"^(GRANT |REVOKE |ALTER DEFAULT PRIVILEGES |COMMENT ON |ALTER .+ OWNER TO \S+;$)")
REPO = Path(__file__).resolve().parents[3]


def normalize_schema_dump(text: str) -> str:
    statements, current = [], []
    for line in text.splitlines():
        if not current and (not line.strip() or line.startswith(_DROP_PREFIXES)):
            continue
        current.append(line.rstrip())
        if line.rstrip().endswith(";"):
            statement = "\n".join(current)
            current = []
            if not _DROP_STATEMENT.match(" ".join(statement.split())):
                statements.append(statement)
    if current:
        statements.append("\n".join(current))
    return "\n\n".join(sorted(statements)) + "\n"


@dataclass(frozen=True)
class Scope:
    """Which tables a description covers: every table in `schemas`, except `exclude`; for a
    schema in `only`, just the tables named there."""
    schemas: tuple[str, ...]
    only: dict[str, frozenset[str]] = field(default_factory=dict)
    exclude: frozenset[tuple[str, str]] = frozenset()

    def __post_init__(self):
        for name in self.schemas:
            if not _IDENT.fullmatch(name):
                raise ValueError(f"unexpected schema name {name!r}")

    def keeps(self, schema: str, table: str) -> bool:
        if schema not in self.schemas or (schema, table) in self.exclude:
            return False
        return schema not in self.only or table in self.only[schema]

    def sql_list(self) -> str:
        return ", ".join(f"'{s}'" for s in self.schemas)


# Tables the platform's own migrations create (core and public sources), not an instance
# source's, and not dbt's (marts holds both: only the four the core migrations create are
# compared; ops can hold an instance source's tables, so its platform tables are named).
PUBLIC_SCOPE = Scope(
    ("marts", "observations", "ops", "raw_github", "raw_hackerone", "raw_reference"),
    only={"marts": frozenset({"dashboard_data_generation", "forecast_backtests",
                              "forecast_ranges", "forecast_readiness"}),
          "ops": frozenset({"collection_runs", "dashboard_warmup_runs",
                            "github_repository_activity", "parent_refusals", "refresh_runs",
                            "schema_drift", "schema_migrations", "source_cursors"})})


def custom_scope(schemas: str, only: str = "") -> Scope:
    """A scope from the command line: schemas comma-separated; only as schema.table entries,
    comma-separated (an instance's tables, described into its own baselines folder)."""
    picked: dict[str, set[str]] = {}
    for entry in (e.strip() for e in only.split(",") if e.strip()):
        schema, _, table = entry.partition(".")
        if not (_IDENT.fullmatch(schema) and _IDENT.fullmatch(table)):
            raise ValueError(f"unexpected table name {entry!r}")
        picked.setdefault(schema, set()).add(table)
    return Scope(tuple(s.strip() for s in schemas.split(",") if s.strip()),
                 only={s: frozenset(t) for s, t in picked.items()})


def _queries(scope: Scope) -> dict[str, str]:
    schemas = scope.sql_list()
    return {
        "columns": (
            "SELECT n.nspname, c.relname, a.attnum, a.attname, "
            "format_type(a.atttypid, a.atttypmod), a.attnotnull, pg_get_expr(d.adbin, d.adrelid) "
            "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
            f"WHERE n.nspname IN ({schemas}) AND c.relkind IN ('r', 'p') AND a.attnum > 0 "
            "AND NOT a.attisdropped ORDER BY 1, 2, 3"),
        "constraints": (
            "SELECT n.nspname, c.relname, con.conname, pg_get_constraintdef(con.oid) "
            "FROM pg_constraint con JOIN pg_class c ON c.oid = con.conrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            f"WHERE n.nspname IN ({schemas}) AND con.contype IN ('p', 'u', 'c', 'f', 'x') "
            "ORDER BY 1, 2, 3"),
        "indexes": (
            "SELECT schemaname, tablename, indexname, indexdef FROM pg_indexes "
            f"WHERE schemaname IN ({schemas}) ORDER BY 1, 2, 3"),
        "sequences": (
            "SELECT sn.nspname, s.relname, format_type(seq.seqtypid, NULL), seq.seqstart, "
            "seq.seqincrement, t.relname FROM pg_sequence seq "
            "JOIN pg_class s ON s.oid = seq.seqrelid "
            "JOIN pg_namespace sn ON sn.oid = s.relnamespace "
            "LEFT JOIN pg_depend dep ON dep.objid = s.oid AND dep.deptype = 'a' "
            "AND dep.classid = 'pg_class'::regclass AND dep.refclassid = 'pg_class'::regclass "
            "LEFT JOIN pg_class t ON t.oid = dep.refobjid "
            f"WHERE sn.nspname IN ({schemas}) ORDER BY 1, 2"),
    }


def describe(query, scope: Scope) -> str:
    """query(sql) -> rows. Returns one block per table, then the sequences, all sorted."""
    sql = _queries(scope)
    tables: dict[tuple[str, str], list[str]] = {}
    for schema, table, num, name, type_, notnull, default in query(sql["columns"]):
        if scope.keeps(schema, table):
            line = f"  column {num} {name} {type_}"
            if notnull in (True, "t"):
                line += " not null"
            if default not in (None, ""):
                line += f" default {default}"
            tables.setdefault((schema, table), []).append(line)
    for schema, table, name, definition in query(sql["constraints"]):
        if scope.keeps(schema, table):
            tables.setdefault((schema, table), []).append(f"  constraint {name} {definition}")
    for schema, table, name, definition in query(sql["indexes"]):
        if scope.keeps(schema, table):
            tables.setdefault((schema, table), []).append(f"  index {name} {definition}")
    out = []
    for (schema, table), lines in sorted(tables.items()):
        out.append(f"table {schema}.{table}")
        out += lines
    for schema, name, type_, start, step, owner in query(sql["sequences"]):
        if owner is None or scope.keeps(schema, owner):
            out.append(f"sequence {schema}.{name} {type_} start {start} increment {step}")
    return "".join(f"{line}\n" for line in out)


def _psql_query(db: str):
    if not _IDENT.fullmatch(db):
        raise ValueError(f"unexpected database name {db!r}")

    def query(sql: str) -> list[tuple]:
        if not sql.lstrip().upper().startswith("SELECT") or ";" in sql:
            raise ValueError("describe sends one SELECT at a time")
        out = subprocess.run(
            ["docker", "compose", "exec", "-T", "postgres", "psql", "-q", "-At", "-F", "\t",
             "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", db],
            input=f"BEGIN READ ONLY;\n{sql};\nROLLBACK;\n", capture_output=True, text=True,
            check=True, cwd=REPO).stdout
        rows = []
        for line in out.splitlines():
            if line:
                rows.append(tuple(None if v == "" else _value(v) for v in line.split("\t")))
        return rows

    return query


def _value(v: str):
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    return {"t": True, "f": False}.get(v, v)


def _pg_dump(db: str, schema: str) -> str:
    for name in (db, schema):
        if not _IDENT.fullmatch(name):
            raise ValueError(f"unexpected name {name!r}")
    return subprocess.run(
        ["docker", "compose", "exec", "-T", "postgres", "pg_dump", "-U", "postgres",
         "--schema-only", "-n", schema, db], capture_output=True, text=True, check=True,
        cwd=REPO).stdout


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="schema_diff")
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("describe")
    d.add_argument("scope", choices=["public", "custom"])
    d.add_argument("--db", required=True)
    d.add_argument("--schemas", help="custom: schemas, comma-separated")
    d.add_argument("--only", default="", help="custom: schema.table entries, comma-separated")
    diff = sub.add_parser("dump-diff")
    diff.add_argument("db_a")
    diff.add_argument("db_b")
    diff.add_argument("schemas", nargs="+")
    args = parser.parse_args(argv)
    if args.command == "describe":
        if args.scope == "custom" and not args.schemas:
            parser.error("describe custom needs --schemas")
        scope = PUBLIC_SCOPE if args.scope == "public" else custom_scope(args.schemas, args.only)
        sys.stdout.write(describe(_psql_query(args.db), scope))
        return 0
    differs = 0
    for schema in args.schemas:
        a = normalize_schema_dump(_pg_dump(args.db_a, schema)).splitlines()
        b = normalize_schema_dump(_pg_dump(args.db_b, schema)).splitlines()
        lines = list(difflib.unified_diff(a, b, args.db_a, args.db_b, lineterm="", n=1))
        print(f"{schema}: {'identical' if not lines else f'{len(lines)} diff lines'}")
        if lines:
            differs = 1
            print("\n".join(lines[:60]))
    return differs


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
