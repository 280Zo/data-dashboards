import csv
import json
import os
import re
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import dagster as dg
import yaml
from dagster_dbt import DbtCliResource, DbtProject, dbt_assets

from .forecast import store as forecast_store
from .forecast.series import PriorsInvalid, failed_results, forecast_series
from . import dashboard_warmup as dashboard_warmup_mod
from .framework.db import apply_migrations, warehouse
from .framework.settings import env
from .prod_state import STATE_DIR as PROD_STATE_DIR
from .prod_state import record_prod_state
from . import discovery
from .dbt_translator import PinnedKeyTranslator
from .sources import ASSETS as SOURCE_ASSETS
from .sources import ASSETS_BY_SOURCE, CONFIGURED, DAILY_ASSETS_BY_SOURCE

REFRESH_JOB = "refresh"
# Sources with a daily schedule (source.toml): each gets its own job, asset group (the source's
# name) and sensor <name>_when_due. Today that's the reference catalogs.
DAILY_SOURCES = {m.name: m for m in discovery.sources() if m.schedule.kind == "daily"}
REFERENCE_JOB = "reference"
# Sources collected by their own job, whose failures show in their own runs, not refresh's.
SEPARATE_SOURCES = frozenset(DAILY_SOURCES)
RETRY_AFTER_FAILURE_SECONDS = int(os.environ.get("RETRY_AFTER_FAILURE_MINUTES", "15")) * 60


def _minutes(name: str, raw: str) -> float:
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a whole number of minutes") from None
    if value <= 0:
        raise ValueError(f"{name} must be more than 0")
    return value * 60.0


REFRESH_INTERVAL_SECONDS = int(_minutes(
    "REFRESH_INTERVAL_MINUTES", (os.environ.get("REFRESH_INTERVAL_MINUTES") or "").strip() or "240"))


def source_intervals(env=os.environ) -> dict[str, float]:
    """Seconds between collections, per source: <SOURCE>_REFRESH_INTERVAL_MINUTES, or
    REFRESH_INTERVAL_MINUTES (default 240) when that's empty."""
    shared = _minutes("REFRESH_INTERVAL_MINUTES",
                      (env.get("REFRESH_INTERVAL_MINUTES") or "").strip() or "240")
    out = {}
    for source in sorted(ASSETS_BY_SOURCE):
        name = f"{source.upper()}_REFRESH_INTERVAL_MINUTES"
        raw = (env.get(name) or "").strip()
        out[source] = _minutes(name, raw) if raw else shared
    return out


def daily_hour(setting: str, default: int, env=os.environ) -> int:
    """A daily source's start hour (0..23, the containers' TZ) from its hour setting; empty
    means the manifest's default_hour."""
    raw = (env.get(setting) or "").strip() or str(default)
    if not raw.isdigit() or not 0 <= int(raw) <= 23:
        raise ValueError(f"{setting} must be a whole hour, 0 to 23")
    return int(raw)


def reference_hour(env=os.environ) -> int:
    """REFERENCE_HOUR: the hour the daily reference job starts; empty means 3."""
    return daily_hour("REFERENCE_HOUR", 3, env)


def epss_priority_threshold(env=os.environ) -> float:
    """EPSS_PRIORITY_THRESHOLD: the EPSS percentage (0..100, not EPSS's 0..1) at or above
    which a finding is a priority; empty means 10. Only dbt reads it (macro
    epss_priority_threshold), so it's checked when the dbt step starts, never at load: a bad
    value fails the model build, and collection still runs."""
    raw = (env.get("EPSS_PRIORITY_THRESHOLD") or "").strip() or "10"
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", raw) or float(raw) > 100:
        raise ValueError("EPSS_PRIORITY_THRESHOLD must be a number from 0 to 100 "
                         "(an EPSS percentage)")
    return float(raw)


# A bad setting stops the code location from loading. The code server (--lazy-load-user-code)
# stays up and serves the error, so a running Dagster UI shows it at once; on a cold start the
# webserver and daemon wait for a healthy `pipelines`, so read it in `docker compose logs pipelines`.
SOURCE_INTERVALS = source_intervals()
DAILY_HOURS = {name: daily_hour(m.schedule.hour_setting, m.schedule.default_hour)
               for name, m in DAILY_SOURCES.items()}
REFERENCE_HOUR = reference_hour()
# When this code location loaded (a deploy or a restart of the stack).
LOADED_AT = datetime.now(UTC)


def reference_slot(now: datetime, hour: int) -> datetime:
    """Today's `hour` (in now's time zone), or yesterday's when it hasn't come yet today."""
    slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return slot - timedelta(days=1) if slot > now else slot


def reference_due(now: datetime, last_started: datetime | None, hour: int) -> bool:
    """Whether the reference job should start: no successful run has started since the
    current slot (reference_slot). A laptop asleep at that hour catches up once on waking."""
    return last_started is None or last_started < reference_slot(now, hour)


# After a failed daily run: no new one for this long, and at most this many failed runs
# per slot (day); then it waits for the next day's slot.
REFERENCE_RETRY_AFTER = timedelta(hours=4)
REFERENCE_FAILURES_PER_DAY = 2


def daily_label(m: discovery.SourceManifest) -> str:
    """How skip messages name a daily source: its title up to the first " ("."""
    return m.title.split(" (", 1)[0]


def plan_daily(now: datetime, last_success_start: datetime | None,
               last_run: tuple[str, datetime | None] | None, failures_today: int,
               refresh_ends, loaded_at: datetime, hour: int, name: str = "reference",
               label: str = "Reference catalogs") -> str | None:
    """None to start a daily source's job (`name`), else why not.

    Due once a day (reference_due, counting successful runs only, so a failed run can be
    retried the same day). After a failed or canceled run, at most REFERENCE_FAILURES_PER_DAY
    failures since the slot (failures_today) and none in the last REFERENCE_RETRY_AFTER. The
    job reads staging views the refresh builds, and a deploy can add migrations and columns,
    so it also waits for a refresh (successful or degraded) that finished after: the code
    location loaded, when no run of the job has finished yet; or its last run, when that one
    failed. last_run is (status, end time) of the job's last finished run; refresh_ends
    returns refresh end times, and is only called when that wait applies."""
    if not reference_due(now, last_success_start, hour):
        return f"{label} already loaded today."
    if last_run is None:
        after = loaded_at
    elif last_run[0] != "success":
        after = last_run[1] or now
        if failures_today >= REFERENCE_FAILURES_PER_DAY:
            return (f"{failures_today} {name} runs failed today; the next try is at "
                    f"tomorrow's {hour:02d}:00.")
        if now - after < REFERENCE_RETRY_AFTER:
            return f"The last {name} run failed less than 4 hours ago."
    else:
        return None
    if any(end > after for end in refresh_ends()):
        return None
    return f"Waiting for a refresh to finish after {after.isoformat(timespec='seconds')}."


def plan_reference(now, last_success_start, last_run, failures_today, refresh_ends, loaded_at,
                   hour) -> str | None:
    """plan_daily for the reference catalogs."""
    return plan_daily(now, last_success_start, last_run, failures_today, refresh_ends,
                      loaded_at, hour)


def plan_refresh(now: float, last_collected: dict[str, float | None],
                 intervals: dict[str, float],
                 last_run: tuple[str, float | None] | None) -> list[str] | None:
    """Which sources the next refresh collects ([] = rebuild models only), or None to wait.

    A source is due when it was never collected or its interval has passed. After a refresh
    that really failed (not just degraded), nothing starts until the retry delay has passed;
    then the models are rebuilt even if no source is due."""
    failed = bool(last_run) and last_run[0] == "failure"
    if failed and last_run[1] is not None and now - last_run[1] < RETRY_AFTER_FAILURE_SECONDS:
        return None
    due = [s for s in sorted(intervals)
           if last_collected.get(s) is None or now - last_collected[s] >= intervals[s]]
    if due:
        return due
    return [] if failed else None

DBT_DIR = Path(__file__).resolve().parent.parent / "dbt"
# startup.py parses the instance's dbt packages before this loads; a failure is served here.
if os.environ.get("DD_DBT_PARSE_ERROR"):
    raise RuntimeError(os.environ["DD_DBT_PARSE_ERROR"])
dbt_project = DbtProject(project_dir=DBT_DIR, profiles_dir=DBT_DIR)
MANIFEST_PATH = Path(dbt_project.manifest_path)
# The root project's name, as the image rendered it from DBT_PROJECT_NAME.
ROOT_PACKAGE = yaml.safe_load((DBT_DIR / "dbt_project.yml").read_text())["name"]


# Each dbt package's seeds folder, as compose.yaml mounts the instance's flat seeds folder: the
# root project's (dashboard_markers.csv, news_watch.csv) and the HackerOne package's
# (asset_map.csv); an instance pack keeps its own seeds in its package.
def package_seed_dir(package: Path, base: Path) -> tuple[str, Path] | None:
    """(dbt package name, its seeds folder) from its dbt_project.yml (seed-paths, default
    seeds), or None when that folder doesn't exist. The folder must resolve inside `base` (the
    platform package, or the instance folder for an instance package)."""
    project = yaml.safe_load((package / "dbt_project.yml").read_text())
    paths = project.get("seed-paths") or ["seeds"]
    if len(paths) != 1 or not isinstance(paths[0], str):
        raise ValueError(f"{package}/dbt_project.yml: seed-paths must name one folder")
    folder = (package / paths[0]).resolve()
    if not folder.is_relative_to(base.resolve()):
        raise ValueError(f"{package}/dbt_project.yml: seed-paths leaves {base}")
    return (project["name"], folder) if folder.is_dir() else None


def seed_dirs() -> dict[str, Path]:
    """{dbt package name: its seeds folder}: the root project's, then every enabled source's and
    pack's dbt package that has one."""
    out = {ROOT_PACKAGE: DBT_DIR / "seeds"}
    for m in [*discovery.sources(), *discovery.packs()]:
        if m.dbt_package is not None:
            found = package_seed_dir(m.dbt_package, m.path.parents[1])
            if found:
                out[found[0]] = found[1]
    return out


SEEDS_DIRS = seed_dirs()
# Run tag naming the seed files a dbt step skipped (see unknown_seeds).
UNKNOWN_SEEDS_TAG = "dd/dbt_unknown_seeds"
_SEED_FILE = re.compile(r"[A-Za-z0-9_]+\.csv")


class UnknownSeeds(NamedTuple):
    excluded: list[str]  # identifier names the dbt step skips with --exclude
    ignored: list[str]   # other names, which dbt never reads (dbt/.dbtignore)


def _draft_or_dotfile(name: str) -> bool:
    return name.startswith(".") or name.endswith(".draft.csv")


def _seed_files(manifest: dict, section: str) -> dict[str, set[str]]:
    """Seed file names by dbt package, from the manifest's nodes or its disabled nodes."""
    nodes = manifest.get(section) or {}
    items = nodes.items() if section == "nodes" else (
        (uid, n) for uid, versions in nodes.items() for n in versions)
    out: dict[str, set[str]] = {}
    for uid, n in items:
        if n.get("resource_type") == "seed":
            package = n.get("package_name") or uid.split(".")[1]
            out.setdefault(package, set()).add(Path(n["original_file_path"]).name)
    return out


def unknown_seeds(manifest_path: Path, seeds_dirs) -> UnknownSeeds:
    """Seed CSVs in the mounted seeds folders that this image's dbt manifest doesn't know,
    sorted. seeds_dirs maps each dbt package to its seeds folder (one folder alone means the
    root project's); names come back as package/file then, as plain file names for one folder.
    The folders are mounted live, so a new seed can arrive before the image that knows it: dbt
    would build it, and dagster-dbt fails the whole step on a node it has no asset for. The
    dbt step skips those with identifier names (--exclude). Other names (a copy, an -old file,
    spaces) can't be named in a dbt selector safely, so each package's .dbtignore keeps dbt
    from reading them, and they are only reported. Dotfiles (macOS ._x.csv) and *.draft.csv
    files are ignored silently, and never stand in for a seed. A file another package owns,
    or one the package turned off (the pack's copy of dashboard_markers.csv in a flat instance
    folder), isn't reported.

    A seed the manifest knows but its folder lacks raises ValueError naming the file: dbt
    can't even parse a project whose models use a missing seed, so skipping can't help, and
    failing leaves the last good marts in place."""
    single = not isinstance(seeds_dirs, dict)
    manifest = json.loads(Path(manifest_path).read_text())
    known = _seed_files(manifest, "nodes")
    disabled = _seed_files(manifest, "disabled")
    if single:
        seeds_dirs = {"": seeds_dirs}
        known = {"": set().union(*known.values())}
    anywhere = set().union(*known.values(), *disabled.values())
    missing, excluded, ignored = [], [], []
    for package, folder in sorted(seeds_dirs.items()):
        present = {p.name for p in Path(folder).glob("*.csv")
                   if p.is_file() and not _draft_or_dotfile(p.name)}
        missing += sorted(known.get(package, set()) - present)
        label = "" if single else f"{package}/"
        for name in sorted(present - known.get(package, set()) - anywhere):
            (excluded if _SEED_FILE.fullmatch(name) else ignored).append(label + name)
    if missing:
        files = ", ".join(f"seeds/{m}" for m in sorted(set(missing)))
        raise ValueError(
            f"Seed file{'s' if len(missing) > 1 else ''} {files} "
            f"{'are' if len(missing) > 1 else 'is'} missing from the instance folder "
            "(INSTANCE_DIR/seeds), so the models that use it can't be built. Add it (its "
            "header row is enough, see instance-example/seeds); the next refresh picks it up.")
    return UnknownSeeds(excluded=sorted(excluded), ignored=sorted(ignored))


def seed_dir(name: str, manifest_path: Path | None = None) -> Path:
    """The seeds folder of the package that owns seed `name` (by the manifest)."""
    manifest = json.loads(Path(manifest_path or MANIFEST_PATH).read_text())
    for package, files in _seed_files(manifest, "nodes").items():
        if f"{name}.csv" in files and package in SEEDS_DIRS:
            return SEEDS_DIRS[package]
    return SEEDS_DIRS[ROOT_PACKAGE]


# Where dbt puts the seed tables (dbt_project.yml, seeds: +schema).
SEED_SCHEMA = "reference"


def _seed_header(path: Path) -> list[str]:
    with Path(path).open(newline="", encoding="utf-8-sig") as f:
        return [c.strip().lower() for c in next(csv.reader(f), [])]


def changed_seeds(seeds_dir: Path, names: list[str], table_columns: dict[str, list[str]]
                  ) -> list[str]:
    """The seeds (by name) whose CSV header names other columns than their table in the
    warehouse has, sorted. Order, case and surrounding spaces don't count. A seed without a
    table yet isn't listed: dbt creates it."""
    changed = []
    for name in sorted(names):
        if name not in table_columns:
            continue
        header = set(_seed_header(Path(seeds_dir) / f"{name}.csv"))
        if header != {c.strip().lower() for c in table_columns[name]}:
            changed.append(name)
    return changed


def seed_table_columns(names: list[str]) -> dict[str, list[str]]:
    """The columns of the existing seed tables among `names`, from information_schema."""
    with warehouse() as conn, conn.cursor() as cur:
        cur.execute("""SELECT table_name, column_name FROM information_schema.columns
                       WHERE table_schema = %s AND table_name = ANY(%s)
                       ORDER BY table_name, ordinal_position""",
                    (SEED_SCHEMA, list(names)))
        out: dict[str, list[str]] = {}
        for table, column in cur.fetchall():
            out.setdefault(table, []).append(column)
        return out


def seed_downstream_models(manifest_path: Path, seeds: list[str]) -> list[str]:
    """Names of the models built from the given seeds, directly or not (what `dbt ls --select
    <seed>+ --resource-type model` lists), sorted; read from the manifest's child map."""
    manifest = json.loads(Path(manifest_path).read_text())
    nodes, children = manifest["nodes"], manifest.get("child_map") or {}
    todo = [uid for uid, n in nodes.items()
            if n.get("resource_type") == "seed" and n.get("name") in set(seeds)]
    seen: set[str] = set()
    while todo:
        for child in children.get(todo.pop(), []):
            if child not in seen:
                seen.add(child)
                todo.append(child)
    return sorted(nodes[uid]["name"] for uid in seen
                  if uid in nodes and nodes[uid].get("resource_type") == "model")


def _failed_nodes(invocation) -> list[tuple[str, str]]:
    """(resource type, name) of each node the dbt run reports as failed."""
    nodes = json.loads(MANIFEST_PATH.read_text())["nodes"]
    try:
        results = (invocation.get_artifact("run_results.json") or {}).get("results") or []
    except Exception:  # noqa: BLE001 (dbt stopped before writing it: nothing to recover)
        return []
    failed = []
    for r in results:
        if r.get("status") in ("error", "fail", "runtime error"):
            node = nodes.get(r.get("unique_id"), {})
            failed.append((node.get("resource_type", "?"), node.get("name", r.get("unique_id"))))
    return failed


_CHECK_EVENTS = tuple(t for t in (getattr(dg, "AssetCheckResult", None),
                                  getattr(dg, "AssetCheckEvaluation", None)) if t is not None)


class _YieldOnce:
    """Passes dbt's Dagster events through, dropping any output, materialization or check
    result already passed: Dagster aborts a step that yields one twice. The seed recovery's
    rebuild needs it: in a call with the context, dagster-dbt adds the run's own selection to
    a runtime --select, so the rebuild runs (and streams) more than <seed>+ (refresh efb5ee3b).
    dagster-dbt's outputs are optional, so a node that never succeeded simply yields none."""

    def __init__(self):
        self.seen: set[tuple] = set()

    @staticmethod
    def _key(event) -> tuple | None:
        if isinstance(event, dg.Output):
            return ("output", event.output_name)
        if isinstance(event, dg.AssetMaterialization):
            return ("materialization", event.asset_key)
        if isinstance(event, _CHECK_EVENTS):
            return ("check", event.asset_key, event.check_name)
        return None

    def __call__(self, events):
        for event in events:
            key = self._key(event)
            if key is not None:
                if key in self.seen:
                    continue
                self.seen.add(key)
            yield event


def _recover_changed_seeds(context, dbt, invocation, once):
    """After a failed build. A plain `dbt seed` inserts into the existing table, so a seed whose
    CSV gained or lost a column fails the build (refresh b740fa8a) while every view keeps its
    last data. Only then, only for a failed seed whose header differs from its table, and only
    in a full run: `dbt seed --full-refresh` (it drops with CASCADE) and straight away `dbt build
    --select <seed>+`, which recreates the dropped views. If either fails, the models that may
    now be missing or stale are named and the step fails. Any other failure fails the step."""
    failed = _failed_nodes(invocation)
    seeds = sorted(name for kind, name in failed if kind == "seed")
    reload: list[str] = []
    if seeds:
        try:
            columns = seed_table_columns(seeds)
            reload = sorted(n for n in seeds if changed_seeds(seed_dir(n), [n], columns))
        except Exception as exc:  # noqa: BLE001
            context.log.warning(f"Couldn't compare the failed seeds' columns with the warehouse "
                                f"({type(exc).__name__}); nothing is reloaded.")
    if not reload:
        raise dg.Failure("dbt build failed; see the dbt output in this step's logs.")
    files = ", ".join(f"{n}.csv" for n in reload)
    if context.is_subset:
        context.log.warning(
            f"Seed files whose columns changed failed to load: {files}. This run builds only "
            "part of the models, so they aren't reloaded with a full refresh; a full refresh "
            "run (the refresh job) reloads them.")
        raise dg.Failure(f"dbt build failed on seeds whose columns changed: {files}.")
    affected = seed_downstream_models(MANIFEST_PATH, reload)
    context.log.warning(
        f"Seed files whose columns changed failed to load: {files}. Reloading them with "
        "`dbt seed --full-refresh` and rebuilding what reads them "
        f"({', '.join(affected) or 'no models'}).")
    with _pgoptions(f"-c statement_timeout={dbt_session_timeout()}"):
        reloaded = dbt.cli(["seed", "--full-refresh", "--select",
                            *[f"path:seeds/{n}.csv" for n in reload]], raise_on_error=False)
    reloaded.wait()
    ok = reloaded.is_successful()
    if ok:
        with _pgoptions(f"-c statement_timeout={dbt_session_timeout()}"):
            rebuild = dbt.cli(["build", "--select", *[f"{n}+" for n in reload]],
                              context=context, raise_on_error=False)
        yield from once(rebuild.stream())
        ok = rebuild.is_successful()
    if not ok:
        models = ", ".join(affected) or "none"
        context.log.warning(
            f"Reloading {files} failed after its table was dropped. These models may be "
            f"missing (views) or out of date (tables) until a refresh succeeds: {models}.")
        raise dg.Failure(f"Reloading {files} failed; models that may be missing or out of "
                         f"date: {models}.")
    others = [f"{kind} {name}" for kind, name in failed
              if not (kind == "seed" and name in reload)]
    if others:
        raise dg.Failure(f"dbt build failed on {', '.join(others)}; {files} were reloaded.")


_DURATION = re.compile(r"[1-9][0-9]*(ms|s|min|h|d)?")


def dbt_session_timeout(project_file: Path | None = None) -> str:
    """The dbt var dbt_statement_timeout (empty means 15min), checked like the macro
    dbt_statement_timeout: a whole number with an optional unit, above 0."""
    project = yaml.safe_load(Path(project_file or DBT_DIR / "dbt_project.yml").read_text())
    raw = str((project.get("vars") or {}).get("dbt_statement_timeout") or "").strip() or "15min"
    if not _DURATION.fullmatch(raw):
        raise ValueError("dbt_statement_timeout must be a duration such as 15min, 90s or 2h "
                         f"(above 0), not {raw[:40]!r}")
    return raw


@contextmanager
def _pgoptions(option: str):
    """Adds `option` to PGOPTIONS while the dbt process starts (dagster-dbt copies os.environ
    then), so libpq sets it on every connection dbt opens; then restores PGOPTIONS."""
    before = os.environ.get("PGOPTIONS")
    os.environ["PGOPTIONS"] = f"{before} {option}" if before else option
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("PGOPTIONS", None)
        else:
            os.environ["PGOPTIONS"] = before


PLATFORM_TABLES = [
    ("ops", "refresh_runs"),
    ("ops", "collection_runs"),
    ("ops", "schema_drift"),
    ("observations", "scope_listings"),
    ("observations", "presence_events"),
]


@dg.multi_asset(
    name="warehouse_schema",
    group_name="platform",
    specs=[dg.AssetSpec([schema, table], group_name="platform") for schema, table in PLATFORM_TABLES],
    description="Applies versioned warehouse migrations: core (ops and observations tables), "
                "then each enabled source's folder. A baseline an existing install already has "
                "is recorded without running.",
)
def warehouse_schema():
    with warehouse() as conn:
        applied = apply_migrations(conn, discovery.migration_folders(discovery.sources(),
                                                                     discovery.packs()))
    for schema, table in PLATFORM_TABLES:
        yield dg.MaterializeResult(
            asset_key=[schema, table],
            metadata={"migrations_applied": dg.MetadataValue.json(applied)},
        )


@dbt_assets(manifest=dbt_project.manifest_path, dagster_dbt_translator=PinnedKeyTranslator())
def dbt_models(context: dg.AssetExecutionContext, dbt: DbtCliResource):
    epss_priority_threshold()
    args = ["build"]
    found = unknown_seeds(MANIFEST_PATH, SEEDS_DIRS)
    if found.excluded:
        context.log.warning(
            f"Skipped seed files this image doesn't know yet: {', '.join(found.excluded)}. "
            "Deploy the platform version that adds them; until then they aren't loaded.")
    if found.ignored:
        context.log.warning(
            f"Ignored seed files whose names aren't seed names (letters, digits and _): "
            f"{', '.join(found.ignored)}. They aren't loaded; rename or remove them.")
    if found.excluded or found.ignored:
        listed = ", ".join(sorted([*found.excluded, *found.ignored]))
        context.instance.add_run_tags(context.run.run_id, {UNKNOWN_SEEDS_TAG: listed})
    for name in found.excluded:
        # path: matches seeds/<file> in whichever package holds it.
        args += ["--exclude", f"path:seeds/{name.rsplit('/', 1)[-1]}"]
    # Data tests run no hooks, so the models' `set local statement_timeout` misses them, and
    # dbt-postgres has no profile setting for connection options: a session-wide timeout
    # (the same var) on every dbt connection covers them. Models still set their own.
    with _pgoptions(f"-c statement_timeout={dbt_session_timeout()}"):
        invocation = dbt.cli(args, context=context, raise_on_error=False)
    once = _YieldOnce()
    yield from once(invocation.stream())
    if invocation.is_successful():
        # The comparison state for scripts/test-changed.sh and go-live.sh (prod_state.py).
        context.log.info(record_prod_state(True, invocation.target_path, PROD_STATE_DIR,
                                           env("DD_REVISION")))
    else:
        yield from _recover_changed_seeds(context, dbt, invocation, once)


# The asset's op (and step) name: Dagster prefixes the function name with the key prefix.
SOURCE_HEALTH_STEP = "platform__source_health"


def run_lineage(run) -> list[str]:
    """This run, then the run it re-executes and the original one (Dagster's parent/root run
    tags). A re-execution from failure doesn't rerun the collect steps, so their results are
    recorded under the original run id."""
    ids = [run.run_id]
    for tag in ("dagster/parent_run_id", "dagster/root_run_id"):
        value = (run.tags or {}).get(tag)
        if value and value not in ids:
            ids.append(value)
    return ids


Phase = tuple[str, str, str, str | None]


def latest_phases(conn, run_ids: list[str]) -> list[Phase]:
    """(source, dataset, status, error_class): the latest attempt of each source dataset among
    the given runs."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT DISTINCT ON (source, dataset) source, dataset, status, error_class
               FROM ops.collection_runs WHERE run_id = ANY(%s)
               ORDER BY source, dataset, started_at DESC, id DESC""",
            (list(run_ids),),
        )
        return [(r[0], r[1], r[2], r[3]) for r in cur.fetchall()]


def failing_datasets(conn) -> set[tuple[str, str]]:
    """Source datasets marts.source_freshness calls failing (e.g. repeated refusals)."""
    with conn.cursor() as cur:
        cur.execute("SELECT source, dataset FROM marts.source_freshness WHERE is_failing")
        return {(r[0], r[1]) for r in cur.fetchall()}


def source_problems(phases: list[Phase], failing: set[tuple[str, str]]
                    ) -> list[tuple[str, str, str]]:
    """(source, dataset, reason) for everything that should turn the refresh red.

    A source whose only record is 'all' skipped/not_configured (no credentials) is fine. Any
    other source fails when a phase failed, when no dataset other than 'all' succeeded (an
    outage made only of skips: refused introspection, no programs, everything not_entitled),
    or when marts.source_freshness calls one of its attempted datasets failing. Sources with
    their own job (SEPARATE_SOURCES) are left out."""
    phases = [p for p in phases if p[0] not in SEPARATE_SOURCES]
    failing = {f for f in failing if f[0] not in SEPARATE_SOURCES}
    problems: list[tuple[str, str, str]] = []
    by_source: dict[str, list[Phase]] = {}
    for phase in phases:
        by_source.setdefault(phase[0], []).append(phase)
    for source in sorted(by_source):
        rows = by_source[source]
        if all(d == "all" and s == "skipped" and e == "not_configured" for _, d, s, e in rows):
            continue
        failed = [(source, d, e or "error") for _, d, s, e in rows if s == "failure"]
        problems += failed
        if not failed and not any(s == "success" and d != "all" for _, d, s, _ in rows):
            problems.append((source, "all", "no_successful_dataset"))
        reported = {d for _, d, _ in failed}
        problems += [(source, d, "failing_in_source_freshness") for _, d, _, _ in rows
                     if (source, d) in failing and d not in reported]
    # A refresh that didn't collect a source (it wasn't due) still mustn't look healthy while
    # that source is failing.
    problems += [(s, d, "failing_in_source_freshness") for s, d in sorted(failing)
                 if s not in by_source]
    return problems


@dg.asset(
    key_prefix=["platform"],
    group_name="platform",
    deps=[dbt_models],
    description=(
        "Runs after dbt. Fails the refresh when a configured source had a failed phase, "
        "collected nothing (only skips), or shows as failing in marts.source_freshness, in "
        "this run or the run it re-executes, so the run shows red (recorded as 'degraded' "
        "when dbt itself succeeded)."
    ),
)
def source_health(context: dg.AssetExecutionContext):
    run_ids = run_lineage(context.run)
    with warehouse() as conn:
        problems = source_problems(latest_phases(conn, run_ids), failing_datasets(conn))
    if problems:
        listed = ", ".join(f"{s}/{d} ({e})" for s, d, e in problems)
        raise dg.Failure(
            description=f"Sources unhealthy in this run: {listed}. Models were still rebuilt; "
                        "see ops.collection_runs and marts.source_freshness.",
            metadata={"problems": dg.MetadataValue.json(
                [{"source": s, "dataset": d, "reason": e} for s, d, e in problems]),
                "run_ids": dg.MetadataValue.json(run_ids)},
        )
    return dg.MaterializeResult(metadata={"problems": 0,
                                          "run_ids": dg.MetadataValue.json(run_ids)})


def forecast_specs() -> list[tuple]:
    """(SeriesSpec, interval level) for every series the enabled packs list."""
    return discovery.forecast_series(discovery.packs())


@dg.asset(
    key_prefix=["platform"],
    group_name="platform",
    deps=[dbt_models],
    description=(
        "Runs after dbt: next-quarter forecast ranges (90% intervals, never a single number) "
        "for the series the enabled packs list (pack.toml forecast_series), their backtests, "
        "and how close the others are (marts.forecast_ranges, forecast_backtests, "
        "forecast_readiness; data_dashboards/forecast). Rewritten whole in one transaction. "
        "Never fails the run: an error writes failed status rows (the pages say so) and is "
        "logged, so the dashboards' cache stamp after it always runs. With no series, it "
        "writes nothing."
    ),
)
def forecasts(context: dg.AssetExecutionContext):
    today = datetime.now(UTC).date()
    specs = forecast_specs()
    if not specs:
        # No enabled pack forecasts anything: nothing to write, the tables are left as they are.
        return dg.MaterializeResult(metadata={"failed": "", "status": dg.MetadataValue.json({})})
    failed = None
    try:
        with warehouse() as conn:
            blending = {spec.series_id for spec, _ in specs if spec.kind == "share"}
            priors = forecast_store.read_priors(conn, blending)
            results = [forecast_series(spec, forecast_store.read_periods(conn, spec), priors,
                                       level, today) for spec, level in specs]
    except Exception as exc:  # noqa: BLE001 (any failure: say so on the pages, keep the run)
        # our own validation message is safe to show; anything else by its class only
        failed = str(exc) if isinstance(exc, PriorsInvalid) else type(exc).__name__
        context.log.error(f"Forecasts failed ({failed}); writing failed status rows.")
        results = [r for spec, level in specs
                   for r in failed_results([spec], today, failed, level)]
    try:
        with warehouse() as conn:
            forecast_store.write_forecasts(conn, results, datetime.now(UTC))
    except Exception as exc:  # noqa: BLE001
        context.log.error(f"Writing the forecasts failed ({type(exc).__name__}); the pages "
                          "keep the last rows written.")
        failed = failed or f"write failed: {type(exc).__name__}"
    return dg.MaterializeResult(metadata={
        "failed": failed or "",
        "status": dg.MetadataValue.json(
            {r.readiness.series_id: (r.range.status if r.range else r.readiness.status)
             for r in results})})


DASHBOARD_GENERATION_SQL = """
    INSERT INTO marts.dashboard_data_generation (id, generation, set_at)
    VALUES (1, %s, now())
    ON CONFLICT (id) DO UPDATE SET generation = EXCLUDED.generation, set_at = now()"""


@dg.asset(
    key_prefix=["platform"],
    group_name="platform",
    deps=[dbt_models, forecasts],
    description=(
        "Runs after dbt and the forecasts: renews the dashboards' data generation (marts.dashboard_data_generation) "
        "to this run's id. Superset keys its chart-data cache to it, so no chart serves a result "
        "cached before this refresh (each Superset worker reads it at most every 15 seconds)."
    ),
)
def dashboard_data_generation(context: dg.AssetExecutionContext):
    with warehouse() as conn:
        with conn.cursor() as cur:
            cur.execute(DASHBOARD_GENERATION_SQL, (context.run.run_id,))
    return dg.MaterializeResult(metadata={"generation": context.run.run_id})


WARMUP_ROW_SQL = """
    INSERT INTO ops.dashboard_warmup_runs
        (run_id, status, dashboards, charts, warmed, failed, skipped, sampled, cache_hits,
         seconds, detail)
    VALUES (%(run_id)s, %(status)s, %(dashboards)s, %(charts)s, %(warmed)s, %(failed)s,
            %(skipped)s, %(sampled)s, %(cache_hits)s, %(seconds)s, %(detail)s)"""


def record_warmup(row: dict) -> None:
    with warehouse() as conn, conn.cursor() as cur:
        cur.execute(WARMUP_ROW_SQL, row)


@dg.asset(
    key_prefix=["platform"],
    group_name="platform",
    deps=[dashboard_data_generation],
    description=(
        "Runs after the new data generation: requests every chart of every published dashboard, "
        "signed in as the read-only warm-up bot, with the page's default filters, so Superset's "
        "shared chart-data cache holds them before the first visitor. Bounded in time, never fails the "
        "refresh; each run's outcome is a row in ops.dashboard_warmup_runs."
    ),
)
def dashboard_warmup(context: dg.AssetExecutionContext):
    try:
        summary = dashboard_warmup_mod.run()
    except Exception as exc:  # noqa: BLE001 (the refresh goes on; logged by class only)
        context.log.warning(f"Dashboard warm-up failed ({type(exc).__name__}); visitors get "
                            "uncached charts until the next refresh.")
        summary = dashboard_warmup_mod.Summary(status="error")
        detail = type(exc).__name__
    else:
        detail = summary.detail
        log = context.log.info if summary.status == "success" else context.log.warning
        log(f"Dashboard warm-up: {summary.warmed} of {summary.charts} charts, "
            f"{summary.cache_hits} of {summary.sampled} repeats from the cache, on "
            f"{summary.dashboards} dashboards ({detail}).")
    row = {"run_id": context.run.run_id, "status": summary.status,
           "dashboards": summary.dashboards, "charts": summary.charts, "warmed": summary.warmed,
           "failed": summary.failed, "skipped": summary.skipped, "sampled": summary.sampled,
           "cache_hits": summary.cache_hits, "seconds": summary.seconds, "detail": detail}
    try:
        record_warmup(row)
    except Exception as exc:  # noqa: BLE001
        context.log.warning(f"Couldn't record the warm-up ({type(exc).__name__}).")
    return dg.MaterializeResult(metadata={k: v for k, v in row.items() if k != "run_id"})


# Both jobs carry this tag; dagster.yaml limits it to one run at a time, so the run queue
# serializes them in arrival order.
WAREHOUSE_WRITER_TAG = {"dd/warehouse-writer": "1"}

def check_daily_group(name: str, assets: list) -> None:
    """A daily source's job selects its asset group, so every one of its assets must be in
    the group named after it; otherwise the job would silently miss them."""
    for a in assets:
        for key, group in a.group_names_by_key.items():
            if group != name:
                raise ValueError(f"source {name}: asset {key.to_user_string()} is in group "
                                 f"{group}; a daily source's assets belong in group {name}")


for _name, _assets in DAILY_ASSETS_BY_SOURCE.items():
    check_daily_group(_name, _assets)

refresh_job = dg.define_asset_job(
    REFRESH_JOB,
    selection=dg.AssetSelection.all() - dg.AssetSelection.groups(*DAILY_SOURCES),
    tags={"dd/job": REFRESH_JOB, **WAREHOUSE_WRITER_TAG},
    description="Collect from every source, then rebuild models and run data tests. The "
                "refresh sensor runs it with only the sources that are due. Sources with a "
                "daily schedule (the reference catalogs) have their own job.",
)


def _daily_job(m: discovery.SourceManifest):
    return dg.define_asset_job(
        m.schedule.job,
        selection=dg.AssetSelection.groups(m.name),
        tags={"dd/job": m.schedule.job, **WAREHOUSE_WRITER_TAG},
        description=f"Load {m.title} into {m.raw_schema}, once a day. Its staging views read "
                    "raw directly, so no rebuild is needed.",
    )


DAILY_JOBS = {name: _daily_job(m) for name, m in DAILY_SOURCES.items()}

SOURCE_KEYS = {source: [k for a in assets for k in a.keys]
               for source, assets in ASSETS_BY_SOURCE.items()}
NON_SOURCE_KEYS = [*warehouse_schema.keys, *dbt_models.keys, *source_health.keys,
                   *forecasts.keys, *dashboard_data_generation.keys, *dashboard_warmup.keys]
# One key per source whose latest materialization says when it was last collected.
SOURCE_MARKERS = {source: sorted(keys, key=lambda k: k.to_user_string())[0]
                  for source, keys in SOURCE_KEYS.items()}


def collected_at(instance, key: dg.AssetKey, configured_now: bool = False) -> float | None:
    """When the source behind `key` was last collected: the start of the run that collected
    it, so sources collected in one run share one schedule. None when it never was, or when
    it was skipped as not configured but is configured now (new credentials are used at once;
    a source that's still unconfigured keeps its schedule instead of refreshing nonstop)."""
    event = instance.get_latest_materialization_event(key)
    if event is None:
        return None
    materialization = event.asset_materialization
    configured = (materialization.metadata or {}).get("configured") if materialization else None
    if (configured_now and configured is not None
            and getattr(configured, "value", configured) is False):
        return None
    record = instance.get_run_record_by_id(event.run_id) if event.run_id else None
    return (record.start_time if record and record.start_time else None) or event.timestamp


def refresh_request(sources: list[str]) -> dg.RunRequest:
    """A refresh collecting `sources`, plus migrations, dbt and source health."""
    tags = {"dd/sources": ",".join(sources)}
    if set(sources) == set(SOURCE_KEYS):
        return dg.RunRequest(tags=tags)
    keys = [*NON_SOURCE_KEYS, *(k for s in sources for k in SOURCE_KEYS[s])]
    return dg.RunRequest(asset_selection=keys, tags=tags)

_IN_FLIGHT = [
    dg.DagsterRunStatus.QUEUED,
    dg.DagsterRunStatus.NOT_STARTED,
    dg.DagsterRunStatus.STARTING,
    dg.DagsterRunStatus.STARTED,
    dg.DagsterRunStatus.CANCELING,
]


@dg.sensor(
    job=refresh_job,
    minimum_interval_seconds=60,
    default_status=dg.DefaultSensorStatus.RUNNING,
    description=(
        "Refreshes the sources whose own interval has passed (<SOURCE>_REFRESH_INTERVAL_MINUTES, "
        "else REFRESH_INTERVAL_MINUTES), then rebuilds the models. Covers 'pull on startup' "
        "and 'every interval after', and needs no catch-up after the laptop sleeps. A "
        "reference run in flight doesn't stop it: the shared dd/warehouse-writer run tag "
        "queues the two jobs one at a time."
    ),
)
def refresh_when_stale(context: dg.SensorEvaluationContext):
    instance = context.instance
    if instance.get_run_records(
        filters=dg.RunsFilter(job_name=REFRESH_JOB, statuses=_IN_FLIGHT), limit=1
    ):
        return dg.SkipReason("A refresh is already queued or running.")

    finished = instance.get_run_records(
        filters=dg.RunsFilter(job_name=REFRESH_JOB, statuses=[dg.DagsterRunStatus.SUCCESS,
                                                              dg.DagsterRunStatus.FAILURE]),
        limit=1,
    )
    # A degraded run (only source_health failed) rebuilt everything: it isn't retried, so a
    # long outage of one source doesn't make every source refresh every 15 minutes.
    last_run = last_refresh_state(finished[0] if finished else None,
                                  lambda run_id: _failed_steps(instance, run_id))
    collected = {source: collected_at(instance, key, configured_now=CONFIGURED[source]())
                 for source, key in SOURCE_MARKERS.items()}
    plan = plan_refresh(time.time(), collected, SOURCE_INTERVALS, last_run)
    if plan is None:
        if last_run and last_run[0] == "failure":
            return dg.SkipReason("Last refresh failed recently; waiting before retrying.")
        return dg.SkipReason("Every source is fresh.")
    return refresh_request(plan)


def _started_at(record) -> datetime | None:
    if record.start_time:
        return datetime.fromtimestamp(record.start_time, UTC)
    created = getattr(record, "create_timestamp", None)
    if isinstance(created, datetime):
        return created if created.tzinfo else created.replace(tzinfo=UTC)
    return None


def _ended_at(record) -> datetime | None:
    return datetime.fromtimestamp(record.end_time, UTC) if record.end_time else None


def refresh_ok_ends(records, failed_steps) -> list[datetime]:
    """End times of finished refreshes that rebuilt the models (successful or degraded)."""
    ends = []
    for record in records:
        state = last_refresh_state(record, failed_steps)
        if state and state[0] == "ok" and state[1]:
            ends.append(datetime.fromtimestamp(state[1], UTC))
    return ends


def _daily_sensor(m: discovery.SourceManifest):
    job_name, label = m.schedule.job, daily_label(m)

    @dg.sensor(
        name=f"{m.name}_when_due",
        job=DAILY_JOBS[m.name],
        minimum_interval_seconds=300,
        default_status=dg.DefaultSensorStatus.RUNNING,
        description=(
            f"Runs the {job_name} job once a day at {m.schedule.hour_setting} (default "
            f"{m.schedule.default_hour:02d}:00, the containers' TZ), or on waking if the laptop "
            f"slept through it; not while another {job_name} run is queued or running. A "
            "refresh in flight doesn't stop it: the shared dd/warehouse-writer run tag "
            "queues the jobs one at a time. Its first run ever waits for a refresh to finish "
            "after the code location loaded, and a retry after a failed run for one to finish "
            "after that run, at least 4 hours later and at most twice a day (plan_daily)."
        ),
    )
    def _sensor(context: dg.SensorEvaluationContext):
        instance = context.instance
        hour = DAILY_HOURS[m.name]
        if instance.get_run_records(
            filters=dg.RunsFilter(job_name=job_name, statuses=_IN_FLIGHT), limit=1
        ):
            return dg.SkipReason(f"A {job_name} run is already queued or running.")
        S = dg.DagsterRunStatus
        now = datetime.now().astimezone()
        succeeded = instance.get_run_records(
            filters=dg.RunsFilter(job_name=job_name, statuses=[S.SUCCESS]), limit=1)
        last_success = _started_at(succeeded[0]) if succeeded else None
        # Most ticks end here, having read only the last success.
        if not reference_due(now, last_success, hour):
            return dg.SkipReason(f"{label} already loaded today.")
        slot = reference_slot(now, hour)
        # The limit must stay REFERENCE_FAILURES_PER_DAY + 1: with fewer rows the count below
        # could never reach the cap, and the cap would silently stop working.
        recent = instance.get_run_records(
            filters=dg.RunsFilter(job_name=job_name,
                                  statuses=[S.SUCCESS, S.FAILURE, S.CANCELED]),
            limit=REFERENCE_FAILURES_PER_DAY + 1)
        last_run = None
        if recent:
            status = "success" if recent[0].dagster_run.status == S.SUCCESS else "failure"
            last_run = (status, _ended_at(recent[0]))
        failures_today = sum(1 for r in recent if r.dagster_run.status != S.SUCCESS
                             and (_started_at(r) or slot) >= slot)

        def refresh_ends():
            records = instance.get_run_records(
                filters=dg.RunsFilter(job_name=REFRESH_JOB, statuses=[S.SUCCESS, S.FAILURE]),
                limit=10)
            return refresh_ok_ends(records, lambda run_id: _failed_steps(instance, run_id))

        reason = plan_daily(now, last_success, last_run, failures_today, refresh_ends,
                            LOADED_AT, hour, job_name, label)
        if reason:
            return dg.SkipReason(reason)
        return dg.RunRequest()

    return _sensor


DAILY_SENSORS = {name: _daily_sensor(m) for name, m in DAILY_SOURCES.items()}
reference_when_due = DAILY_SENSORS.get("reference")


# A refresh starts as soon as any source is due, so its cadence is the shortest interval.
REFRESH_OVERDUE_AFTER = 2 * min(SOURCE_INTERVALS.values())


def _success_time(record) -> float:
    """When a successful run ended; its last update when no end time was recorded (a naive
    update time is UTC, as in _started_at)."""
    if record.end_time:
        return record.end_time
    updated = record.update_timestamp
    return (updated if updated.tzinfo else updated.replace(tzinfo=UTC)).timestamp()


class RefreshOverdue(Exception):
    """Raised by the refresh_overdue sensor, so its tick shows as failed in Dagster."""


def refresh_overdue(now: float, last_success_end: float | None, loaded_at: float,
                    in_flight_start: float | None, limit: float) -> str | None:
    """Why the refresh is overdue, or None. Overdue when no refresh has succeeded for more
    than `limit` seconds, counted from the later of the last success and when the code
    location loaded (so a stack that was off for days isn't red the moment it starts), unless
    a refresh is in flight that started less than `limit` ago (a laptop waking from sleep)."""
    since = max(last_success_end or loaded_at, loaded_at)
    if now - since <= limit:
        return None
    if in_flight_start is not None and now - in_flight_start <= limit:
        return None
    return (f"No successful refresh for more than {limit / 3600:.1f} hours (twice the "
            "refresh interval). Check the refresh runs and the code location in Dagster.")


@dg.sensor(
    name="refresh_overdue",
    minimum_interval_seconds=300,
    default_status=dg.DefaultSensorStatus.RUNNING,
    description=(
        "Fails its tick (red in Dagster's Automation page and the daemon log) when no refresh "
        "has succeeded for more than twice the shortest refresh interval since the code "
        "location loaded, unless a refresh started within that time is still in flight. "
        "A degraded refresh is not a success here."
    ),
)
def refresh_overdue_check(context: dg.SensorEvaluationContext):
    instance = context.instance
    S = dg.DagsterRunStatus
    succeeded = instance.get_run_records(
        filters=dg.RunsFilter(job_name=REFRESH_JOB, statuses=[S.SUCCESS]), limit=1)
    last_success = _success_time(succeeded[0]) if succeeded else None
    in_flight = instance.get_run_records(
        filters=dg.RunsFilter(job_name=REFRESH_JOB, statuses=_IN_FLIGHT), limit=1)
    in_flight_start = None
    if in_flight:
        started = _started_at(in_flight[0])
        in_flight_start = started.timestamp() if started else None
    reason = refresh_overdue(time.time(), last_success, LOADED_AT.timestamp(), in_flight_start,
                             REFRESH_OVERDUE_AFTER)
    if reason:
        raise RefreshOverdue(reason)
    return dg.SkipReason("A refresh succeeded recently enough.")


def refresh_status(label: str, failed_steps: set[str]) -> str:
    """'degraded' when the only failed step is source_health: dbt rebuilt everything, but a
    source phase failed."""
    if label == "failure" and failed_steps == {SOURCE_HEALTH_STEP}:
        return "degraded"
    return label


def _failed_steps(instance, run_id: str) -> set[str]:
    return {s.step_key for s in instance.get_run_step_stats(run_id)
            if getattr(s.status, "value", s.status) == "FAILURE"}


def last_refresh_state(record, failed_steps) -> tuple[str, float | None] | None:
    """("failure" or "ok", end time) of the last finished refresh; a degraded run is "ok"."""
    if record is None:
        return None
    run = record.dagster_run
    failed = (run.status == dg.DagsterRunStatus.FAILURE
              and refresh_status("failure", failed_steps(run.run_id)) != "degraded")
    return ("failure" if failed else "ok", record.end_time)


def _record_refresh(context: dg.RunStatusSensorContext, label: str) -> None:
    run = context.dagster_run
    status = refresh_status(label, _failed_steps(context.instance, run.run_id)
                            if label == "failure" else set())
    record = context.instance.get_run_record_by_id(run.run_id)
    started = record.start_time if record else None
    ended = (record.end_time if record else None) or time.time()
    with warehouse() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO ops.refresh_runs (run_id, job_name, status, started_at, ended_at)
               VALUES (%s, %s, %s, to_timestamp(%s), to_timestamp(%s))
               ON CONFLICT (run_id) DO NOTHING""",
            (run.run_id, run.job_name, status, started, ended),
        )


def _status_sensor(status: dg.DagsterRunStatus, label: str):
    @dg.run_status_sensor(
        name=f"record_refresh_{label}",
        run_status=status,
        monitored_jobs=[refresh_job],
        default_status=dg.DefaultSensorStatus.RUNNING,
    )
    def _sensor(context: dg.RunStatusSensorContext):
        _record_refresh(context, label)

    return _sensor


defs = dg.Definitions(
    assets=[warehouse_schema, dbt_models, source_health, forecasts, dashboard_data_generation,
            dashboard_warmup, *SOURCE_ASSETS,
            *(a for assets in DAILY_ASSETS_BY_SOURCE.values() for a in assets)],
    jobs=[refresh_job, *DAILY_JOBS.values()],
    sensors=[
        refresh_when_stale,
        *DAILY_SENSORS.values(),
        refresh_overdue_check,
        _status_sensor(dg.DagsterRunStatus.SUCCESS, "success"),
        _status_sensor(dg.DagsterRunStatus.FAILURE, "failure"),
        _status_sensor(dg.DagsterRunStatus.CANCELED, "canceled"),
    ],
    resources={"dbt": DbtCliResource(project_dir=dbt_project)},
)
