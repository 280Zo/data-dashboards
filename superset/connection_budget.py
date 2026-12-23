"""Keeps Superset's Postgres connections inside max_connections. Kept free of Superset imports so
it can be tested on its own.

Each gunicorn worker holds at most:
  - its metadata pool (pool_size + max_overflow, set here to the thread count), and
  - one warehouse connection per thread: Superset opens analytics databases with NullPool, so a
    connection exists only while a request thread runs a query.
So a worker needs 2 x threads connections at worst, and the whole of Superset needs
workers x 2 x threads. OTHER_SERVICES_RESERVE is left for Dagster (webserver, daemon, code
server, runs and dbt) and the backup, and Postgres keeps SUPERUSER_RESERVED for superusers."""

WORKERS_SETTING = "SUPERSET_WORKERS"
THREADS_SETTING = "SERVER_THREADS_AMOUNT"
MAX_CONNECTIONS_SETTING = "POSTGRES_MAX_CONNECTIONS"

DEFAULT_WORKERS = 4
DEFAULT_THREADS = 10
DEFAULT_MAX_CONNECTIONS = 150
MAX_WORKERS = 32
MAX_THREADS = 64
MIN_MAX_CONNECTIONS = 70
MAX_MAX_CONNECTIONS = 5000
METADATA_POOL_SIZE = 5
# Measured, not enforced: on 2026-12-09 18:10-18:15 a full refresh with both dashboards loading
# every minute (pg_stat_activity every 2 s, 120 samples) peaked at etl 20, dagster 2 and postgres
# (admin, monitoring, backup) 2 = 24. 40 leaves room for a second concurrent job.
OTHER_SERVICES_RESERVE = 40
# Postgres's superuser_reserved_connections default.
SUPERUSER_RESERVED = 3


def _parse_int(setting: str, raw: str | None, default: int, low: int, high: int) -> int:
    value = (raw or "").strip()
    if not value:
        return default
    if not value.isdigit() or not low <= int(value) <= high:
        raise ValueError(f"{setting} must be a whole number from {low} to {high} (got {raw!r})")
    return int(value)


def metadata_engine_options(threads: int) -> dict:
    """SQLALCHEMY_ENGINE_OPTIONS for Superset's metadata database: one connection per thread at
    most, so a thread never waits for the pool and the pool never outgrows the budget."""
    pool_size = min(METADATA_POOL_SIZE, threads)
    return {"pool_size": pool_size, "max_overflow": threads - pool_size}


def check_connection_budget(workers_raw: str | None, threads_raw: str | None,
                            max_connections_raw: str | None) -> dict:
    """Validates the three settings and that Superset's worst case fits; returns the metadata
    engine options. Raises ValueError naming the setting to change."""
    workers = _parse_int(WORKERS_SETTING, workers_raw, DEFAULT_WORKERS, 1, MAX_WORKERS)
    threads = _parse_int(THREADS_SETTING, threads_raw, DEFAULT_THREADS, 1, MAX_THREADS)
    max_connections = _parse_int(MAX_CONNECTIONS_SETTING, max_connections_raw,
                                 DEFAULT_MAX_CONNECTIONS, MIN_MAX_CONNECTIONS,
                                 MAX_MAX_CONNECTIONS)
    options = metadata_engine_options(threads)
    per_worker = options["pool_size"] + options["max_overflow"] + threads
    needed = workers * per_worker + OTHER_SERVICES_RESERVE + SUPERUSER_RESERVED
    if needed > max_connections:
        fits = (max_connections - OTHER_SERVICES_RESERVE - SUPERUSER_RESERVED) // per_worker
        raise ValueError(
            f"{WORKERS_SETTING}={workers} can open {workers} x {per_worker} = "
            f"{workers * per_worker} Postgres connections, plus {OTHER_SERVICES_RESERVE} for "
            f"the pipelines and {SUPERUSER_RESERVED} reserved: {needed}, more than "
            f"{MAX_CONNECTIONS_SETTING}={max_connections}. Set {MAX_CONNECTIONS_SETTING}="
            f"{needed} or higher in .env, or {WORKERS_SETTING} to {max(fits, 0)} or fewer.")
    return options
