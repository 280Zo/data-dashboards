"""The shared analyst account (D55): one Superset login (DD_ANALYST_USER, default analyst) for
the team that works with the data.

It reads every dashboard, chart and dataset (the marts schema: Superset's warehouse login,
Postgres role reader, can read nothing else), runs read-only SQL in SQL Lab on its own
connection, and creates and edits its own charts and dashboards. Superset's ownership checks
keep it from changing, deleting or taking over anything the platform accounts own (admin and
the dashboard builder). Accepted by the owner: a shared password, so no per-person audit trail.

Kept free of Superset imports at module level so the rules can be tested on their own. Runs
inside the Superset container:

  python /app/platform/analyst_access.py sync          (bootstrap.sh, on every start)
  python /app/platform/analyst_access.py export --file /tmp/dashboards.zip
  python /app/platform/analyst_access.py check-bundle --file /app/assets/dashboards.zip

sync keeps the account, its custom role (superset init resyncs Gamma and sql_lab but never a
custom role) and its connection as below; with no password secret it does nothing. export
writes only dashboards owned by platform accounts alone and checks the result: the startup
import runs as admin and overwrites (and co-owns) whatever the bundle holds, so an analyst
object in it would be taken over at the next restart. Output is counts, kinds and uuids only.
"""

import argparse
import importlib.util
import json
import os
import re
import sys
import zipfile
from pathlib import Path
from urllib.parse import quote_plus


def _sibling(name: str):
    # Loaded by path (superset_config.py, the tests, the container scripts), so the folder isn't
    # always on sys.path.
    spec = importlib.util.spec_from_file_location(f"dd_{name}",
                                                  Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VIEWER_USER = _sibling("viewer_access").VIEWER_USER


def setting(name: str, default: str, env=os.environ) -> str:
    """A name an install may keep from before (template P6): the setting if set, else the
    neutral default."""
    return (env.get(name) or "").strip() or default


ANALYST_USER = setting("DD_ANALYST_USER", "analyst")
ANALYST_ROLE = setting("DD_ANALYST_ROLE", "Analyst")
ANALYST_ROLES = ("Gamma", "sql_lab", ANALYST_ROLE)
SECRET_FILE = Path("/run/secrets/superset_analyst_password")
READER_SECRET_FILE = Path("/run/secrets/reader_db_password")
# The warehouse connection's label in Superset (bootstrap.sh creates it), and the analyst's own.
WAREHOUSE_DB = setting("DD_WAREHOUSE_LABEL", "Warehouse")
ANALYST_DB = f"{WAREHOUSE_DB} (analyst SQL)"
# The warehouse database in Postgres (a plain name: it goes into a connection URI).
WAREHOUSE_DATABASE = setting("WAREHOUSE_DB", "warehouse")
if not re.fullmatch(r"[a-z_][a-z0-9_]*", WAREHOUSE_DATABASE):
    raise ValueError("WAREHOUSE_DB must be a plain database name ([a-z_][a-z0-9_]*)")
DATASET_WRITE = ("can_write", "Dataset")
# The warm-up bot (P-B3): the refresh's warm-up signs in as this account, never as a person's, to
# cache the signed-in dashboards' charts. Read-only: platform dashboards, their charts, the
# datasets behind them; no SQL Lab, no writes, no Gamma or sql_lab role.
WARMUP_USER = "warmup_bot"
WARMUP_ROLE = setting("DD_WARMUP_ROLE", "Warm-up")
WARMUP_SECRET_FILE = Path("/run/secrets/superset_warmup_password")
WARMUP_READS = {("can_read", "Dashboard"), ("can_read", "Chart"), ("can_dashboard", "Superset")}
_KINDS = {"dashboards": "dashboard", "charts": "chart", "datasets": "dataset",
          "databases": "database"}


def platform_users(env=os.environ) -> set[str]:
    """The accounts whose work is the platform's (exported, re-imported, never the analyst's)."""
    return {"admin", (env.get("SUPERSET_BUILDER_USER") or "dashboard_builder").strip()}


def read_secret(path: Path) -> str | None:
    try:
        value = Path(path).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return value or None


def role_permissions(dataset_perms: list[str], analyst_db_perm: str) -> set[tuple[str, str]]:
    """Everything the custom role holds: SQL Lab on the analyst connection, read access to each
    warehouse dataset by name (never all datasets or the warehouse connection as a whole), and
    dataset write (needed to save SQL Lab results as a dataset; ownership still guards the
    platform's datasets)."""
    return ({("database_access", analyst_db_perm), DATASET_WRITE}
            | {("datasource_access", p) for p in dataset_perms})


def check_role_permissions(perms: set[tuple[str, str]], analyst_db_perm: str) -> None:
    for name, view in perms:
        if (name, view) == DATASET_WRITE or name == "datasource_access":
            continue
        if name == "database_access" and view == analyst_db_perm:
            continue
        raise ValueError(f"the analyst role must not hold {name} on {view}")


def warmup_role_permissions(dataset_perms: list[str]) -> set[tuple[str, str]]:
    """The warm-up bot's role: read platform dashboards and charts, and each dataset behind them
    by name."""
    return WARMUP_READS | {("datasource_access", p) for p in dataset_perms}


def check_warmup_role_permissions(perms: set[tuple[str, str]]) -> None:
    for name, view in perms:
        if (name, view) in WARMUP_READS or name == "datasource_access":
            continue
        raise ValueError(f"the warm-up role must not hold {name} on {view}")


def warmup_dataset_perms(dashboards, platform: set[str]) -> list[str]:
    """[(owners, [dataset perm of each chart])] -> the datasets behind platform dashboards."""
    return sorted({p for owners, perms in dashboards if owners and set(owners) <= platform
                   for p in perms if p})


def grant_diff(current: set, wanted: set) -> tuple[set, set]:
    return wanted - current, current - wanted


def analyst_connection_fields() -> dict:
    """The analyst's SQL connection, without its URI (and so without the password)."""
    return {
        "database_name": ANALYST_DB,
        "expose_in_sqllab": True,
        "allow_dml": False,
        "allow_ctas": False,
        "allow_cvas": False,
        "allow_file_upload": False,
        "allow_run_async": False,
        "extra": {
            "schemas_allowed_for_file_upload": [],
            "metadata_params": {},
            "engine_params": {"connect_args": {
                "application_name": "superset-analyst",
                # reader can't write anyway; this also ends runaway queries.
                "options": "-c statement_timeout=120s -c default_transaction_read_only=on",
            }},
        },
    }


def analyst_uri(password: str, user: str = "reader") -> str:
    return (f"postgresql+psycopg2://{user}:{quote_plus(password)}@postgres:5432/"
            f"{WAREHOUSE_DATABASE}")


_IMPORT = re.compile(r"/api/v1/(dashboard|chart|dataset|assets|saved_query|database)/import/?")
_CHART_WRITE = re.compile(r"/api/v1/chart/(\d+)?/?")
_SQLLAB = re.compile(r"/api/v1/sqllab/(execute|estimate)/?|/superset/sql_json/?")
_DATASET_CREATE = re.compile(r"/api/v1/dataset/?")
_DATASET_EDIT = re.compile(r"/api/v1/dataset/\d+/?")
_DATASET_DUPLICATE = re.compile(r"/api/v1/dataset/duplicate/?")
_PROFILE = re.compile(r"/(resetmypassword|userinfoeditview|resetpassword)/.*|/api/v1/me/.*"
                      r"|/api/v1/security/(users|roles|permissions)(/.*)?")


def import_refused(method: str, path: str, username: str | None, platform: set[str]) -> bool:
    """Bundle imports overwrite objects by uuid and can bring roles, databases and charts on
    any dashboard: platform accounts only."""
    return method == "POST" and bool(_IMPORT.fullmatch(path)) and username not in platform


def chart_dashboards_refused(method: str, path: str, payload, username: str | None,
                             platform: set[str], own_dashboard_ids) -> bool:
    """A chart create or edit that puts the chart on a dashboard its editor doesn't own.
    Superset checks only view access to the dashboards listed, so without this the analyst
    could add its chart (and dataset) to a platform dashboard the viewer opens."""
    if (method not in ("POST", "PUT") or not _CHART_WRITE.fullmatch(path)
            or not isinstance(payload, dict) or "dashboards" not in payload
            or username in platform):
        return False
    listed = payload["dashboards"]
    if not isinstance(listed, list):
        return True
    own = {int(i) for i in own_dashboard_ids}
    return any(not isinstance(d, int) or isinstance(d, bool) or d not in own for d in listed)


def foreign_charts(dashboards, platform: set[str]) -> list[tuple[int, int]]:
    """[(dashboard id, owners, [(chart id, chart owners)])] -> (dashboard, chart) for charts
    on platform dashboards that the platform accounts don't own alone."""
    out = []
    for dash_id, owners, charts in dashboards:
        if owners and set(owners) <= platform:
            out += [(dash_id, cid) for cid, cowners in charts if not set(cowners) <= platform]
    return sorted(out)


def mixed_ownership(objects, platform: set[str]) -> list[tuple[str, int]]:
    """[(kind, id, owners)] -> objects owned by a platform account and someone else."""
    return [(kind, oid) for kind, oid, owners in objects
            if set(owners) & platform and set(owners) - platform]


_COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)


def sql_refused(sql, blocked: set[str]) -> str | None:
    """Why `sql` isn't one plain read query (SELECT or WITH ... SELECT), else None. No other
    statement (SET, RESET, BEGIN, DO, COPY, EXPLAIN), no second statement, no set_config()
    (it changes the session's timeout too), no blocked function."""
    if not isinstance(sql, str):
        return "no SQL"
    text = _COMMENTS.sub(" ", sql).strip().rstrip(";").strip()
    if not text:
        return "no SQL"
    if ";" in text:
        return "more than one statement"
    first = text.split(None, 1)[0].lower()
    if first not in ("select", "with"):
        return f"{first.upper()} isn't a plain SELECT"
    lowered = text.lower()
    for name in sorted({"set_config", *blocked}):
        if re.search(rf"\b{re.escape(name.lower())}\s*\(", lowered):
            return f"function {name} isn't allowed"
    return None


def _id(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def sqllab_refused(method: str, path: str, payload, username: str | None, platform: set[str],
                   warehouse_db_id, blocked: set[str]) -> str | None:
    """SQL Lab for accounts other than the platform's: never on the dashboards' connection
    (its own connection has the timeout and connection limit), and one plain SELECT only."""
    if method != "POST" or not _SQLLAB.fullmatch(path) or username in platform:
        return None
    if not isinstance(payload, dict):
        return "no request body"
    if _id(payload.get("database_id")) == _id(warehouse_db_id):
        return "SQL Lab on the dashboards' connection is for platform accounts"
    return sql_refused(payload.get("sql"), blocked)


def dataset_write_refused(method: str, path: str, payload, username: str | None,
                          platform: set[str], warehouse_db_id, blocked: set[str]) -> str | None:
    """New or edited datasets for accounts other than the platform's: never on the dashboards'
    connection, never duplicated from another dataset, and their SQL one plain SELECT (chart
    queries on a saved dataset skip SQL Lab's own function check)."""
    if username in platform or method not in ("POST", "PUT"):
        return None
    if method == "POST" and _DATASET_DUPLICATE.fullmatch(path):
        return "duplicating datasets is for platform accounts"
    create = method == "POST" and _DATASET_CREATE.fullmatch(path)
    edit = method == "PUT" and _DATASET_EDIT.fullmatch(path)
    if not (create or edit):
        return None
    if not isinstance(payload, dict):
        return "no request body"
    for key in ("database", "database_id"):
        if key in payload and _id(payload[key]) == _id(warehouse_db_id):
            return "datasets on the dashboards' connection are for platform accounts"
    if payload.get("sql"):
        return sql_refused(payload["sql"], blocked)
    return None


def profile_write_refused(method: str, path: str, username: str | None,
                          analyst: str = ANALYST_USER) -> bool:
    """The shared accounts (the analyst's, the viewer's) and the warm-up bot may not change a
    password or profile (one person would lock the others out); their passwords come from the
    secret files."""
    return (username in (analyst, WARMUP_USER, VIEWER_USER)
            and method in ("POST", "PUT", "PATCH", "DELETE")
            and bool(_PROFILE.fullmatch(path)))


def account_action(secret_present: bool, user_exists: bool, user_active: bool) -> str:
    if secret_present:
        return "update" if user_exists else "create"
    return "deactivate" if user_exists and user_active else "none"


def dashboards_missing_role(dashboards: list[tuple[int, set[str], set[str]]], platform: set[str],
                            role: str) -> list[int]:
    """(id, owners, role names) -> the platform dashboards that don't list `role` yet. With
    DASHBOARD_RBAC a dashboard that lists roles opens only to them (and its owners), so every
    platform dashboard lists the analyst's role; the analyst's own dashboards are left as they
    are."""
    return sorted(i for i, owners, roles in dashboards
                  if owners and set(owners) <= platform and role not in roles)


PREVIEW_SUFFIX = " (preview)"


def is_preview(title: str | None) -> bool:
    """A page builder's unpublished copy, "<title> (preview)" (any case): never exported."""
    return (title or "").rstrip().lower().endswith(PREVIEW_SUFFIX)


def exportable_dashboards(dashboards: list[tuple], platform: set[str]) -> list[int]:
    """(id, owners) or (id, owners, title): dashboards the platform accounts own alone, never a
    preview."""
    return sorted(d[0] for d in dashboards
                  if d[1] and set(d[1]) <= platform and not is_preview(d[2] if len(d) > 2 else None))


def bundle_objects(bundle: zipfile.ZipFile) -> list[tuple[str, str]]:
    import yaml

    found = []
    for name in bundle.namelist():
        # <root>/<kind>/<name>.yaml, and datasets/<database>/<name>.yaml: the kind is the
        # second part, whatever the depth.
        parts = name.split("/")
        if len(parts) >= 3 and parts[1] in _KINDS and name.endswith(".yaml"):
            uuid = (yaml.safe_load(bundle.read(name)) or {}).get("uuid")
            if uuid:
                found.append((_KINDS[parts[1]], str(uuid)))
    return found


def bundle_problems(objects: list[tuple[str, str]], owners: dict[str, set[str]],
                    platform: set[str], analyst_db_uuid: str | None) -> list[str]:
    problems = []
    for kind, uuid in objects:
        if kind == "database":
            if analyst_db_uuid and uuid == analyst_db_uuid:
                problems.append(f"database {uuid} is the analyst connection")
            continue
        held = owners.get(uuid)
        if held is not None and not set(held) <= platform:
            others = ", ".join(sorted(set(held) - platform))
            problems.append(f"{kind} {uuid} is owned by {others}")
    return problems


# In the Superset container


def _app():
    from superset.app import create_app

    return create_app()


def _pvms(sm, wanted):
    out = []
    for name, view in sorted(wanted):
        pvm = sm.find_permission_view_menu(name, view) or sm.add_permission_view_menu(name, view)
        out.append(pvm)
    return out


def _deactivate_if_present() -> int:
    """No secret: an existing account is switched off (its sessions can't sign in again)."""
    app = _app()
    with app.app_context():
        from superset import db, security_manager as sm

        user = sm.find_user(username=ANALYST_USER)
        action = account_action(False, user is not None, bool(user and user.active))
        if action == "deactivate":
            user.active = False
            db.session.commit()
            print(f"analyst account: no superset_analyst_password secret; {ANALYST_USER} "
                  "deactivated")
        else:
            print("analyst account: no superset_analyst_password secret; not set up")
    return 0


def _report_ownership(db, sm, role, platform: set[str]) -> None:
    """Platform dashboards keep only platform charts (an analyst chart there would serve its
    dataset to every role the dashboard lists and break the export); log mixed ownership."""
    from superset.connectors.sqla.models import SqlaTable
    from superset.models.dashboard import Dashboard
    from superset.models.slice import Slice

    def owners(obj):
        return {o.username for o in obj.owners}

    dashboards = db.session.query(Dashboard).all()
    foreign = foreign_charts([(d.id, owners(d), [(c.id, owners(c)) for c in d.slices])
                              for d in dashboards], platform)
    by_id = {d.id: d for d in dashboards}
    for dash_id, chart_id in foreign:
        dash = by_id[dash_id]
        dash.slices = [c for c in dash.slices if c.id != chart_id]
    if foreign:
        print(f"analyst account: took {len(foreign)} chart(s) not owned by platform accounts off "
              f"platform dashboards: {foreign}")
    mixed = mixed_ownership(
        [("dashboard", d.id, owners(d)) for d in dashboards]
        + [("chart", c.id, owners(c)) for c in db.session.query(Slice).all()]
        + [("dataset", t.id, owners(t)) for t in db.session.query(SqlaTable).all()], platform)
    if mixed:
        print(f"analyst account: objects owned by a platform account and someone else: {mixed}")


def _sync_warmup() -> int:
    """The warm-up bot: created or updated from WARMUP_SECRET_FILE, with only its read role, and
    that role listed on every platform dashboard (with DASHBOARD_RBAC a dashboard that lists roles
    opens only to them). No secret: an existing bot is deactivated."""
    password = read_secret(WARMUP_SECRET_FILE)
    app = _app()
    with app.app_context():
        from superset import db, security_manager as sm
        from superset.models.dashboard import Dashboard
        from werkzeug.security import check_password_hash

        user = sm.find_user(username=WARMUP_USER)
        if password is None:
            if user is not None and user.active:
                user.active = False
                db.session.commit()
                print(f"warm-up bot: no superset_warmup_password secret; {WARMUP_USER} deactivated")
            else:
                print("warm-up bot: no superset_warmup_password secret; not set up")
            return 0
        platform = platform_users()
        dashboards = db.session.query(Dashboard).all()
        perms = warmup_dataset_perms(
            [({o.username for o in d.owners}, [c.datasource.perm for c in d.slices
                                               if c.datasource is not None]) for d in dashboards],
            platform)
        wanted = warmup_role_permissions(perms)
        check_warmup_role_permissions(wanted)
        role = sm.find_role(WARMUP_ROLE) or sm.add_role(WARMUP_ROLE)
        role.permissions = _pvms(sm, wanted)
        if user is None:
            user = sm.add_user(WARMUP_USER, "Warm-up", "Bot", f"{WARMUP_USER}@localhost", [role],
                               password=password)
            if not user:
                print("warm-up bot: couldn't create the user", file=sys.stderr)
                return 1
            state = "created"
        else:
            state = "kept"
            if not check_password_hash(user.password or "", password):
                sm.reset_password(user.id, password)
                state = "reset from the secret"
        user.roles = [role]
        user.active = True
        missing = set(dashboards_missing_role(
            [(d.id, {o.username for o in d.owners}, {r.name for r in d.roles}) for d in dashboards],
            platform, WARMUP_ROLE))
        for d in dashboards:
            if d.id in missing:
                d.roles = [*d.roles, role]
        db.session.commit()
        print(f"warm-up bot: {WARMUP_USER} ({state}); role {WARMUP_ROLE}: {len(wanted)} read "
              f"permissions, {len(perms)} datasets; listed on {len(missing)} more platform dashboards")
    return 0


def sync() -> int:
    warmup = _sync_warmup()
    password = read_secret(SECRET_FILE)
    if password is None:
        return _deactivate_if_present() or warmup
    # The analyst's SQL connection logs in as reader (marts only; the owner chose no separate
    # login, 2026-12-13), with reader's own statement_timeout (postgres/init/02-reader-timeout.sh).
    db_user, db_password = "reader", read_secret(READER_SECRET_FILE)
    if db_password is None:
        print("analyst account: no reader_db_password secret; not set up", file=sys.stderr)
        return 1
    app = _app()
    with app.app_context():
        from superset import db, security_manager as sm
        from superset.connectors.sqla.models import SqlaTable
        from superset.models.core import Database
        from werkzeug.security import check_password_hash

        fields = analyst_connection_fields()
        database = db.session.query(Database).filter_by(database_name=ANALYST_DB).one_or_none()
        if database is None:
            database = Database(database_name=ANALYST_DB)
            db.session.add(database)
        for key, value in fields.items():
            setattr(database, key, json.dumps(value) if key == "extra" else value)
        database.set_sqlalchemy_uri(analyst_uri(db_password, user=db_user))
        db.session.flush()

        warehouse = db.session.query(Database).filter_by(database_name=WAREHOUSE_DB).one_or_none()
        datasets = [] if warehouse is None else db.session.query(SqlaTable).filter_by(
            database_id=warehouse.id).all()
        wanted = role_permissions([t.perm for t in datasets], database.perm)
        check_role_permissions(wanted, database.perm)
        role = sm.find_role(ANALYST_ROLE) or sm.add_role(ANALYST_ROLE)
        current = {(p.permission.name, p.view_menu.name) for p in role.permissions}
        add, remove = grant_diff(current, wanted)
        role.permissions = _pvms(sm, wanted)

        roles = [sm.find_role(name) for name in ANALYST_ROLES]
        if any(r is None for r in roles):
            print("analyst account: Gamma or sql_lab role missing; run superset init", file=sys.stderr)
            return 1
        user = sm.find_user(username=ANALYST_USER)
        if user is None:
            user = sm.add_user(ANALYST_USER, "Shared", "Analyst", f"{ANALYST_USER}@localhost",
                               roles, password=password)
            if not user:
                print("analyst account: couldn't create the user", file=sys.stderr)
                return 1
            password_set = "created"
        else:
            password_set = "kept"
            if not check_password_hash(user.password or "", password):
                sm.reset_password(user.id, password)
                password_set = "reset from the secret"
        user.roles = roles
        user.active = True

        from superset.models.dashboard import Dashboard

        dashboards = db.session.query(Dashboard).all()
        missing = set(dashboards_missing_role(
            [(d.id, {o.username for o in d.owners}, {r.name for r in d.roles}) for d in dashboards],
            platform_users(), ANALYST_ROLE))
        for d in dashboards:
            if d.id in missing:
                d.roles = [*d.roles, role]
        _report_ownership(db, sm, role, platform_users())
        db.session.commit()
        print(f"analyst account: {ANALYST_USER} ({password_set}); role {ANALYST_ROLE}: "
              f"{len(wanted)} permissions ({len(add)} added, {len(remove)} removed), "
              f"{len(datasets)} datasets; listed on {len(missing)} more platform dashboards; "
              f"connection '{ANALYST_DB}' read-only, logs in as {db_user}")
    return warmup


def _owners_by_uuid(db, models) -> dict[str, set[str]]:
    owners: dict[str, set[str]] = {}
    for model in models:
        for obj in db.session.query(model).all():
            owners[str(obj.uuid)] = {o.username for o in obj.owners}
    return owners


def check_bundle(path: Path) -> int:
    app = _app()
    with app.app_context():
        from superset import db
        from superset.connectors.sqla.models import SqlaTable
        from superset.models.core import Database
        from superset.models.dashboard import Dashboard
        from superset.models.slice import Slice

        analyst = db.session.query(Database).filter_by(database_name=ANALYST_DB).one_or_none()
        with zipfile.ZipFile(path) as bundle:
            objects = bundle_objects(bundle)
        problems = bundle_problems(objects, _owners_by_uuid(db, (Dashboard, Slice, SqlaTable)),
                                   platform_users(), str(analyst.uuid) if analyst else None)
    for p in problems:
        print(f"NOT EXPORTABLE: {p}")
    kinds = {}
    for kind, _ in objects:
        kinds[kind] = kinds.get(kind, 0) + 1
    print(f"bundle {Path(path).name}: " + ", ".join(f"{v} {k}s" for k, v in sorted(kinds.items()))
          + (f"; {len(problems)} problem(s)" if problems else "; only platform-owned objects"))
    return 1 if problems else 0


def export(path: Path) -> int:
    from datetime import datetime

    app = _app()
    with app.app_context():
        from superset import db, security_manager as sm
        from superset.commands.dashboard.export import ExportDashboardsCommand
        from superset.models.dashboard import Dashboard
        from superset.utils.core import override_user

        platform = platform_users()
        dashboards = db.session.query(Dashboard).all()
        ids = exportable_dashboards(
            [(d.id, {o.username for o in d.owners}, d.dashboard_title) for d in dashboards],
            platform)
        left_out = len(dashboards) - len(ids)
        root = f"dashboard_export_{datetime.now().strftime('%Y%m%dT%H%M%S')}"
        with override_user(sm.find_user(username="admin")):
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as bundle:
                for file_name, content in ExportDashboardsCommand(ids).run():
                    bundle.writestr(f"{root}/{file_name}",
                                    content() if callable(content) else content)
    print(f"exported {len(ids)} platform-owned dashboards; left out {left_out}")
    if check_bundle(path) != 0:
        Path(path).unlink(missing_ok=True)
        print("export removed: the bundle held objects the platform accounts don't own")
        return 1
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="analyst_access.py")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sync")
    for name in ("export", "check-bundle"):
        sub.add_parser(name).add_argument("--file", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "sync":
        return sync()
    if args.command == "export":
        return export(args.file)
    return check_bundle(args.file)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
