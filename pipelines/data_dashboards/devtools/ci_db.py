"""The CI database side of scripts/test-changed.sh, run in the ci container as ci_builder: refuse
any other role, drop this run's ci_<id>_* schemas, and sweep CI schemas older than a day. It only
ever drops schemas the connected role owns, so it can't touch production.

  python -m data_dashboards.devtools.ci_db check-role
  python -m data_dashboards.devtools.ci_db drop-run <ci_id>
  python -m data_dashboards.devtools.ci_db sweep
"""

import os
import re
import sys
from datetime import datetime, timezone

import psycopg2

from data_dashboards.devtools.changed import stale_ci_schemas

_RUN_ID = re.compile(r"ci_[a-z0-9][a-z0-9_]{0,39}")


class CIError(Exception):
    pass


def connect():
    conn = psycopg2.connect(
        host=os.environ.get("PG_HOST", "postgres"), port=int(os.environ.get("PG_PORT", "5432")),
        dbname=os.environ.get("WAREHOUSE_DB") or "warehouse",
        user=os.environ.get("CI_DB_USER", "ci_builder"),
        password=os.environ["DBT_ENV_SECRET_CI_DB_PASSWORD"],
        application_name="dd-ci")
    conn.autocommit = True
    return conn


def check_role(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT current_user, rolsuper, pg_has_role(current_user, 'etl', 'MEMBER') "
                    "FROM pg_roles WHERE rolname = current_user")
        user, superuser, writer = cur.fetchone()
    if superuser or writer or user in ("etl", "postgres"):
        raise CIError(f"CI must run as ci_builder, not {user}: that role can write production")


def _own_schemas(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT nspname FROM pg_namespace WHERE nspowner = "
                    "(SELECT oid FROM pg_roles WHERE rolname = current_user) "
                    "AND nspname LIKE 'ci\\_%' ORDER BY 1")
        return [r[0] for r in cur.fetchall()]


def _drop(conn, names: list[str]) -> list[str]:
    # Through the superuser-owned function: it drops only ci_* schemas ci_builder owns.
    with conn.cursor() as cur:
        for name in names:
            cur.execute("SELECT ci_admin.drop_schema(%s)", (name,))
    return names


def check_reader_sees_no_ci_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT nspname FROM pg_catalog.pg_namespace WHERE nspname LIKE 'ci\\_%' "
                    "AND pg_catalog.has_schema_privilege('reader', oid, 'USAGE') ORDER BY 1")
        visible = [r[0] for r in cur.fetchall()]
    if visible:
        raise CIError(f"reader (Superset) can use CI schemas {', '.join(visible)}: someone granted "
                      "it; revoke that as the superuser, CI schemas must stay private")


def drop_run_schemas(conn, run_id: str) -> list[str]:
    if not _RUN_ID.fullmatch(run_id):
        return []
    return _drop(conn, [n for n in _own_schemas(conn)
                        if n == run_id or n.startswith(run_id + "_")])


def sweep(conn, now: datetime) -> list[str]:
    check_reader_sees_no_ci_schema(conn)
    return _drop(conn, stale_ci_schemas(_own_schemas(conn), now))


def main(argv: list[str]) -> int:
    conn = connect()
    try:
        check_role(conn)
        if argv[:1] == ["check-role"]:
            print("ci role ok")
        elif argv[:1] == ["drop-run"] and len(argv) == 2:
            print(f"dropped {len(drop_run_schemas(conn, argv[1]))} CI schemas")
        elif argv[:1] == ["sweep"]:
            print(f"swept {len(sweep(conn, datetime.now(timezone.utc)))} stale CI schemas")
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except CIError as exc:
        print(exc, file=sys.stderr)
        return 3
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
