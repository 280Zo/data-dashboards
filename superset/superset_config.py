"""Superset configuration for the data and dashboards platform. Secrets come from Docker secret files."""

import importlib.util
import os
import sys
from pathlib import Path
from urllib.parse import quote_plus

from flask import abort, has_request_context, request
from flask_jwt_extended import verify_jwt_in_request
from flask_login import current_user
from superset.config import DISALLOWED_SQL_FUNCTIONS as _DEFAULT_DISALLOWED
from superset.config import RATELIMIT_APPLICATION as _DEFAULT_RATELIMIT_APPLICATION
from superset.config import TALISMAN_CONFIG as _DEFAULT_TALISMAN_CONFIG


def _secret(name: str) -> str:
    return Path("/run/secrets", name).read_text(encoding="utf-8").strip()


def _load_sibling(name: str):
    # Superset loads this file by path, so its folder isn't on sys.path.
    spec = importlib.util.spec_from_file_location(
        f"dd_{name}", Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_talisman_policy():
    return _load_sibling("talisman_policy")


SECRET_KEY = _secret("superset_secret_key")
SQLALCHEMY_DATABASE_URI = (
    f"postgresql+psycopg2://superset:{quote_plus(_secret('superset_db_password'))}"
    "@postgres:5432/superset"
)
# Metadata pool of one connection per thread, and SUPERSET_WORKERS checked against
# POSTGRES_MAX_CONNECTIONS: a count that could exhaust Postgres stops Superset at startup.
SQLALCHEMY_ENGINE_OPTIONS = _load_sibling("connection_budget").check_connection_budget(
    os.environ.get("SERVER_WORKER_AMOUNT"), os.environ.get("SERVER_THREADS_AMOUNT"),
    os.environ.get("POSTGRES_MAX_CONNECTIONS"))

# Metadata cache (dashboard and chart metadata, five minutes): per worker. An edit made in one
# worker can show stale metadata in another for up to five minutes; chart data isn't affected.
CACHE_CONFIG = {"CACHE_TYPE": "SimpleCache", "CACHE_DEFAULT_TIMEOUT": 300}
# FILTER_STATE_CACHE_CONFIG and EXPLORE_FORM_DATA_CACHE_CONFIG stay Superset's defaults: the
# metadata database (SupersetMetastoreCache), already shared by every worker.
# Chart data: files on the superset_data_cache volume, shared by every worker and filled by the
# warm-up after each refresh (D53), one folder per warehouse dashboard data generation, which
# every refresh renews after dbt: nothing cached before a refresh is served after it, and older
# generations' folders are deleted (refresh_cache.py). Kept two days, past the next refresh.
# Threshold: files per generation, about 94 default chart queries on the published dashboards
# plus visited filter states (dashboard 1: 35 charts x ~40 states). Flask-Caching imports
# CACHE_TYPE by name, so the module is registered under one.
from flask_caching.backends.base import BaseCache as _BaseCache  # noqa: E402
from flask_caching.backends.filesystemcache import FileSystemCache as _FileSystemCache  # noqa: E402

_refresh_cache = _load_sibling("refresh_cache")
_refresh_cache.RefreshKeyedFileSystemCache = _refresh_cache.generation_directories(
    _BaseCache, _FileSystemCache,
    _refresh_cache.Generation(_refresh_cache.warehouse_fetch(
        _secret("reader_db_password"), dbname=os.environ.get("WAREHOUSE_DB") or "warehouse")))
sys.modules["dd_refresh_cache"] = _refresh_cache
DATA_CACHE_CONFIG = {"CACHE_TYPE": "dd_refresh_cache.RefreshKeyedFileSystemCache",
                     "CACHE_DIR": "/app/superset_data_cache",
                     "CACHE_THRESHOLD": 2000,
                     "CACHE_DEFAULT_TIMEOUT": 172800}
RATELIMIT_STORAGE_URI = "memory://"


def _request_info() -> tuple[str, bool]:
    if not has_request_context():
        return "", False
    return request.path, bool(current_user and current_user.is_authenticated)


# Superset's "50 per second" for all requests turns a dashboard's burst of chart-data requests
# into 429s. SUPERSET_CHART_DATA_RATE_LIMIT ('<n> per second|minute|hour', default 200 per
# second) applies to signed-in users' chart-data requests; everything else stays Superset's.
# A bad value stops Superset at startup.
RATELIMIT_APPLICATION = _load_sibling("rate_limits").build_application_limit(
    _DEFAULT_RATELIMIT_APPLICATION, os.environ.get("SUPERSET_CHART_DATA_RATE_LIMIT"),
    _request_info)

# Served over plain HTTP on 127.0.0.1 only.
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = False
TALISMAN_ENABLED = True
# Strict by default; SUPERSET_ALLOW_UNSAFE_EVAL=true adds 'unsafe-eval' for Handlebars charts.
# Any other value stops Superset at startup.
TALISMAN_CONFIG = _load_talisman_policy().build_talisman_config(
    _DEFAULT_TALISMAN_CONFIG, os.environ.get("SUPERSET_ALLOW_UNSAFE_EVAL"))
# SUPERSET_BRAND_COLORS (#RRGGBB list) adds the "brand" and "brand_single" color schemes; empty
# adds none. A bad value stops Superset at startup.
EXTRA_CATEGORICAL_COLOR_SCHEMES = _load_sibling("brand_colors").build_color_schemes(
    os.environ.get("SUPERSET_BRAND_COLORS"))
# Themes are chosen in Superset: an admin adds them under Settings > Themes and sets the default
# light and dark ones there. Superset lays that choice over THEME_DEFAULT/THEME_DARK, so those stay
# Superset's own. The removed SUPERSET_THEME_FILE / SUPERSET_DARK_THEME_FILE stop Superset at
# startup when still set, rather than being ignored.
ENABLE_UI_THEME_ADMINISTRATION = True
_load_sibling("theme_settings").reject_removed_settings(os.environ)
# Superset 6.1's dataset datetime-format detector passes the schema where the catalog belongs, so on
# Postgres it tries to log in to a database named after the schema and fails on every dataset
# refresh. Formats are still detected when a query runs.
DATASET_AUTO_DETECT_DATETIME_FORMATS = False
# SUPERSET_ENABLE_TEMPLATE_PROCESSING=true turns on Jinja in SQL (virtual datasets, SQL Lab).
# Any value other than true/false/1/0/yes/no stops Superset at startup.
FEATURE_FLAGS = _load_sibling("feature_flags").build_feature_flags(
    {},
    _load_talisman_policy().parse_bool(
        "SUPERSET_ENABLE_TEMPLATE_PROCESSING",
        os.environ.get("SUPERSET_ENABLE_TEMPLATE_PROCESSING")))
# No anonymous access: AUTH_ROLE_PUBLIC and PUBLIC_ROLE_LIKE are never set here, so anonymous
# visitors get Superset's default, an empty Public role, and nothing but the login page
# (viewer_access.py check-public). Always on: the viewer login and the warm-up bot open
# dashboards through the roles each lists.
FEATURE_FLAGS["DASHBOARD_RBAC"] = True


def _signed_in() -> bool:
    if current_user and current_user.is_authenticated:
        return True
    try:  # API clients sign in with a JWT instead of the session cookie
        return verify_jwt_in_request(optional=True) is not None
    except Exception:  # noqa: BLE001 - a bad or expired token is the same as none
        return False


# The shared analyst account (analyst_access.py).
_analyst = _load_sibling("analyst_access")
_PLATFORM_USERS = _analyst.platform_users()


def _request_username() -> str | None:
    if current_user and current_user.is_authenticated:
        return current_user.username
    try:
        from flask_jwt_extended import get_jwt_identity
        from superset import security_manager

        verify_jwt_in_request(optional=True)
        identity = get_jwt_identity()
        user = security_manager.get_user_by_id(int(identity)) if identity else None
        return user.username if user else None
    except Exception:  # noqa: BLE001 - no usable token: not a platform account
        return None


def _blocked_functions() -> set[str]:
    blocked = DISALLOWED_SQL_FUNCTIONS
    return set(blocked.get("postgresql", set())) if isinstance(blocked, dict) else set(blocked)


def _own_dashboard_ids(username: str) -> set[int]:
    from superset import db
    from superset.models.dashboard import Dashboard

    return {d.id for d in db.session.query(Dashboard).all()
            if username in {o.username for o in d.owners}}


def _warehouse_db_id():
    from superset import db
    from superset.models.core import Database

    found = db.session.query(Database).filter_by(database_name=_analyst.WAREHOUSE_DB).one_or_none()
    return found.id if found else None


def _refuse_analyst_requests(app) -> None:
    """Signed-in accounts other than the platform's (the shared analyst, the viewer): no
    imports; charts only on dashboards they own; SQL Lab and new datasets on their own
    connection, one plain SELECT; no password or profile changes. Every refusal is a 403 before
    Superset's own checks."""
    @app.before_request
    def _refuse_analyst():
        if not _signed_in():
            return
        user = _request_username()
        if user in _PLATFORM_USERS:
            return
        method, path = request.method, request.path
        payload = request.get_json(silent=True)
        sql_paths = ("/api/v1/sqllab", "/api/v1/dataset", "/superset/sql_json")
        warehouse = _warehouse_db_id() if path.startswith(sql_paths) else None
        refused = (
            _analyst.import_refused(method, path, user, _PLATFORM_USERS)
            or _analyst.profile_write_refused(method, path, user)
            or (isinstance(payload, dict) and "dashboards" in payload
                and _analyst.chart_dashboards_refused(method, path, payload, user,
                                                      _PLATFORM_USERS, _own_dashboard_ids(user)))
            or _analyst.sqllab_refused(method, path, payload, user, _PLATFORM_USERS,
                                       warehouse, _blocked_functions())
            or _analyst.dataset_write_refused(method, path, payload, user, _PLATFORM_USERS,
                                              warehouse, _blocked_functions()))
        if refused:
            abort(403)


def _app_mutator(app) -> None:
    _refuse_analyst_requests(app)


FLASK_APP_MUTATOR = _app_mutator
WTF_CSRF_ENABLED = True
PREVENT_UNSAFE_DB_CONNECTIONS = True
# Superset's list plus PostgreSQL's XML, dblink, file and large-object functions. Superset 6.1
# checks it in SQL Lab only; charts' ad hoc SQL isn't checked against it.
DISALLOWED_SQL_FUNCTIONS = _load_sibling("sql_functions").build_disallowed_functions(
    _DEFAULT_DISALLOWED)
DEBUG = False
