"""Source discovery (template plan P1, spec section 5): every folder under a source root that holds
a `source.toml` is a source. The manifests are validated strictly (unknown keys, bad names,
duplicates, missing folders, symlinks, control characters and reserved or clashing names fail
the code location with a plain message), and everything that used to be wired by hand asks this
module instead.

A root is (root name, folder, import prefix). Only the platform root exists until P4a.
"""

from __future__ import annotations

import fnmatch
import functools
import importlib
import os
import re
import sys
import tomllib
import types
import unicodedata
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

NAME = re.compile(r"[a-z][a-z0-9_]*")
SETTING_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
PLATFORM_ROOT = ("platform", Path(__file__).parent / "sources", "data_dashboards.sources")
PLATFORM_PACK_ROOT = ("platform", Path(__file__).parent / "packs", "data_dashboards.packs")
# The install's own folder (compose mounts INSTANCE_DIR read-only at /opt/instance): its
# sources/ and packs/ load as dd_instance.sources.<name> and dd_instance.packs.<name>. Its code
# runs with the pipelines container's secrets, so only the owner's trusted code belongs there.
INSTANCE_ROOT_ENV = "INSTANCE_CODE_DIR"
INSTANCE_PREFIX = "dd_instance"
PLATFORM_PACKAGE = __name__.split(".")[0]
# A new install with nothing set gets the demo (template P7): ENABLED_SOURCES empty means the
# demo source, ENABLED_PACKS empty means the demo pack when its source is enabled (else only
# the always-on packs). Every other source and pack loads only when listed.
DEFAULT_SOURCES: tuple[str, ...] = ("demo",)
DEFAULT_PACKS: tuple[str, ...] = ("demo",)
FORECAST_SERIES = re.compile(r"[a-z][a-z0-9_]*:[A-Z][A-Z0-9_]*")
# Core secret files (secrets/<name>); a source may not declare one of these names.
CORE_SECRETS = (
    "postgres_password", "dagster_db_password", "superset_db_password", "etl_db_password",
    "reader_db_password", "superset_secret_key", "superset_admin_password",
    "superset_analyst_password", "ci_db_password", "superset_warmup_password",
    "superset_viewer_password",
)
# Settings the code location takes from .env (through pipelines.env) besides the sources' and
# packs' own.
CORE_ENV_SETTINGS = ("ENABLED_SOURCES", "ENABLED_PACKS")
# Names no source may use as a setting, and pipelines.env never carries (except
# CORE_ENV_SETTINGS): credentials, proxies and TLS trust, interpreter and loader paths, where
# secrets are read from, and the platform's own connection and identity settings.
RESERVED_SETTINGS = ("*_PASSWORD", "*_TOKEN", "*_SECRET", "*_KEY", "*PROXY*", "SSL_*",
                     "REQUESTS_*", "PYTHON*", "LD_*", "*SECRETS_DIR", "SUPERSET_URL",
                     "WAREHOUSE_*", "PG*", "DD_*", "DAGSTER_*")
# Where compose mounts pipelines.env (read-only) so the code location can check its keys.
ENV_FILE = Path("/run/config/pipelines.env")
# The platform's own (core) migrations: ops and observations tables. CORE_REPLACES lists, for
# each core baseline, the legacy stems whose end state it creates (Task 2.2 fills it in).
CORE_MIGRATIONS = Path(__file__).parent / "migrations"
CORE_REPLACES: dict[str, tuple[str, ...]] = {
    "0000_core_baseline": ("0001_ops_and_observations", "0002_hackerone_and_cursors",
                           "0006_refresh_degraded", "0007_hackerone_store_all",
                           "0008_parent_refusals", "0009_listing_confirmations",
                           "0017_dashboard_data_generation", "0018_forecasts",
                           "0019_dashboard_warmup"),
}
MIGRATION_STEM = re.compile(r"[0-9]{4}_[a-z0-9_]+")

_TOP_KEYS = {"name", "title", "assets_module", "raw_schema", "pool", "schedule", "migrations",
             "dbt_package", "secrets", "settings", "replaces", "vulnerability_ids"}
_VULN_ID_KEYS = {"relation", "column", "separator"}
_PACK_KEYS = {"name", "title", "requires_sources", "dbt_package", "migrations", "forecast_series",
              "dashboards", "settings", "always_on", "replaces"}
_REQUIRED = ("name", "title", "raw_schema", "pool", "schedule")
_SCHEDULE_KEYS = {"kind", "hour_setting", "default_hour", "job"}
_SETTING_KEYS = {"name", "default", "help"}
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class Setting:
    name: str
    default: str
    help: str = ""


@dataclass(frozen=True)
class Schedule:
    kind: Literal["interval", "daily"]
    hour_setting: str | None = None
    default_hour: int | None = None
    job: str | None = None


@dataclass(frozen=True)
class SourceManifest:
    name: str
    title: str
    root: Literal["platform", "instance"]
    path: Path
    module: str
    assets_module: str
    raw_schema: str
    pool: str
    schedule: Schedule
    migrations: Path | None
    dbt_package: Path | None
    secrets: tuple[str, ...]
    settings: tuple[Setting, ...]
    replaces: dict[str, tuple[str, ...]] = field(default_factory=dict)
    vulnerability_ids: tuple["VulnerabilityIds", ...] = ()


@dataclass(frozen=True)
class VulnerabilityIds:
    """A staging column that names CVE or GHSA ids (the reference catalogs fetch those):
    staging.<relation>.<column>, one id per row, or several split on `separator`."""
    relation: str
    column: str
    separator: str | None = None


@dataclass(frozen=True)
class PackManifest:
    """A pack (pack.toml): meaning on top of sources: dbt models, seeds, forecast series and
    dashboards."""
    name: str
    title: str
    root: Literal["platform", "instance"]
    path: Path
    module: str
    requires_sources: tuple[str, ...]
    dbt_package: Path | None
    migrations: Path | None
    forecast_series: str | None
    dashboards: str | None
    settings: tuple[Setting, ...]
    always_on: bool
    replaces: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class MigrationFolder:
    """One folder of NNNN_name.sql migrations and the legacy stems each of its baselines
    replaces (framework.db.apply_migrations)."""
    owner: str
    path: Path
    replaces: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


def migration_folders(sources, packs=()) -> list[MigrationFolder]:
    """The migration folders in the order they apply: core, then sources, then packs; within
    each, platform before instance, then by name. Sources and packs without one are left out."""
    def layer(items):
        ordered = sorted((m for m in items if m.migrations is not None),
                         key=lambda m: (m.root != "platform", m.name))
        return [MigrationFolder(m.name, m.migrations, dict(m.replaces)) for m in ordered]

    return [MigrationFolder("core", CORE_MIGRATIONS, dict(CORE_REPLACES)),
            *layer(sources), *layer(packs)]


def reserved_setting(name: str) -> bool:
    return name in CORE_ENV_SETTINGS or any(fnmatch.fnmatchcase(name, p)
                                             for p in RESERVED_SETTINGS)


def _unknown(file: Path, table: str, data: dict, allowed: set[str]) -> None:
    extra = sorted(set(data) - allowed)
    if extra:
        names = ", ".join(f"{table}{k}" for k in extra)
        raise ManifestError(f"{file}: unknown key {names}")


def _string(file: Path, what: str, value, pattern: re.Pattern | None = None) -> str:
    if not isinstance(value, str) or (pattern is not None and not pattern.fullmatch(value)):
        rule = f" matching {pattern.pattern}" if pattern is not None else ""
        raise ManifestError(f"{file}: {what} must be a string{rule}, got {value!r}")
    return value


def _text(file: Path, what: str, value) -> str:
    """Free text (title, help): no control or format characters (a newline, an escape sequence
    or a bidi override could forge lines or hide text in generated files and terminals)."""
    value = _string(file, what, value)
    if any(unicodedata.category(c) in ("Cc", "Cf") for c in value):
        raise ManifestError(f"{file}: {what} holds a control character (write it on one line; "
                            "in TOML end a line with \\ to continue it)")
    return value


def _default(file: Path, name: str, value) -> str:
    """A setting default: printable characters only, and not starting with '='."""
    value = _string(file, f"setting {name} default", value)
    if not value.isprintable() or value.startswith("="):
        raise ManifestError(f"{file}: setting {name} default must be printable text that "
                            "doesn't start with '='")
    return value


def _schedule(file: Path, data) -> Schedule:
    if not isinstance(data, dict):
        raise ManifestError(f"{file}: schedule must be a table")
    _unknown(file, "schedule.", data, _SCHEDULE_KEYS)
    kind = data.get("kind")
    if kind == "interval":
        if set(data) != {"kind"}:
            raise ManifestError(f"{file}: an interval schedule takes no hour_setting, "
                                "default_hour or job")
        return Schedule("interval")
    if kind == "daily":
        if set(data) != _SCHEDULE_KEYS:
            raise ManifestError(f"{file}: a daily schedule needs hour_setting, default_hour "
                                "and job")
        hour = data["default_hour"]
        if not isinstance(hour, int) or isinstance(hour, bool) or not 0 <= hour <= 23:
            raise ManifestError(f"{file}: schedule.default_hour must be 0-23, got {hour!r}")
        hour_setting = _string(file, "schedule.hour_setting", data["hour_setting"], SETTING_NAME)
        if reserved_setting(hour_setting):
            raise ManifestError(f"{file}: schedule.hour_setting {hour_setting} is a reserved "
                                "name")
        return Schedule("daily", hour_setting, hour,
                        _string(file, "schedule.job", data["job"], NAME))
    raise ManifestError(f"{file}: schedule.kind must be interval or daily, got {kind!r}")


def _settings(file: Path, items) -> tuple[Setting, ...]:
    if not isinstance(items, list):
        raise ManifestError(f"{file}: settings must be a list of [[settings]] tables")
    out = []
    for item in items:
        if not isinstance(item, dict):
            raise ManifestError(f"{file}: settings must be a list of [[settings]] tables")
        _unknown(file, "settings.", item, _SETTING_KEYS)
        name = _string(file, "settings.name", item.get("name"), SETTING_NAME)
        if reserved_setting(name):
            raise ManifestError(f"{file}: setting {name} is a reserved name (credentials, "
                                "proxies, interpreter paths and platform settings can't be "
                                "source settings)")
        out.append(Setting(name, _default(file, name, item.get("default")),
                           _text(file, f"setting {name} help", item.get("help", ""))))
    if len({s.name for s in out}) != len(out):
        raise ManifestError(f"{file}: a setting is listed twice")
    return tuple(out)


def _inside(path: Path, root: Path, what: str) -> None:
    """Refuses a symlink, and anything that doesn't resolve inside the root: a mounted folder
    must not be able to point discovery at code or files elsewhere."""
    if path.is_symlink():
        raise ManifestError(f"{what} {path} is a symlink; sources must be real folders and files")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ManifestError(f"{what} {path} resolves outside its root {root}")


def _no_symlinks(folder: Path) -> None:
    """An instance folder may hold no symlink at all, anywhere inside it (followed or not): a
    link could make discovery load code or files from outside the instance root."""
    for here, dirs, files in os.walk(folder, followlinks=False):
        for name in [*dirs, *files]:
            path = Path(here) / name
            if path.is_symlink():
                raise ManifestError(f"{folder}: {path.relative_to(folder)} is a symlink; an "
                                    "instance folder may hold only real files and folders")


def register_instance_package(prefix: str, folder: Path | None) -> None:
    """Makes `prefix` an importable package whose modules come from `folder` (a namespace
    package: no __init__.py needed), or an empty package when folder is None (nothing can be
    imported from it but the subpackages registered under it). Never the platform's own
    package name."""
    if prefix == PLATFORM_PACKAGE or prefix.startswith(PLATFORM_PACKAGE + "."):
        raise ValueError(f"instance prefix {prefix} would shadow the platform package")
    wanted = [] if folder is None else [str(folder)]
    module = sys.modules.get(prefix)
    if module is None or list(getattr(module, "__path__", [None])) != wanted:
        module = types.ModuleType(prefix)
        module.__path__ = wanted
        module.__package__ = prefix
        sys.modules[prefix] = module
        parent, _, child = prefix.rpartition(".")
        if parent in sys.modules:
            setattr(sys.modules[parent], child, module)


def instance_roots(base: Path | None) -> tuple[list, list]:
    """The instance's (source roots, pack roots), registered for import, or empty lists when
    there's no instance folder. A symlinked instance folder, sources/ or packs/ is refused."""
    if base is None or not base.exists():
        return [], []
    for path in (base, base / "sources", base / "packs"):
        if path.is_symlink():
            raise ManifestError(f"{path} is a symlink; the instance folder must be a real "
                                "folder")
    base.resolve(strict=True)
    # dd_instance itself imports nothing from the folder (not seeds/, docs/ or superset/):
    # only dd_instance.sources and dd_instance.packs have a path.
    register_instance_package(INSTANCE_PREFIX, None)
    found: tuple[list, list] = ([], [])
    for kind, out in (("sources", found[0]), ("packs", found[1])):
        folder = base / kind
        if folder.is_dir():
            register_instance_package(f"{INSTANCE_PREFIX}.{kind}", folder.resolve(strict=True))
            out.append(("instance", folder, f"{INSTANCE_PREFIX}.{kind}"))
    return found


def _instance_base() -> Path | None:
    value = os.environ.get(INSTANCE_ROOT_ENV, "").strip()
    return Path(value) if value else None


def _folder(file: Path, base: Path, key: str, value, root: Path) -> Path | None:
    if value is None:
        return None
    path = base / _string(file, key, value, NAME)
    _inside(path, root, f"{file}: {key} folder")
    if not path.is_dir():
        raise ManifestError(f"{file}: {key} folder {path} doesn't exist")
    return path


# dbt deps fetches from the network for a hub, git or tarball entry in either file; an
# instance package's dependencies come only from the platform's generated packages.yml.
DBT_DEPENDENCY_FILES = ("packages.yml", "dependencies.yml")


def _dbt_package(file: Path, folder: Path, data: dict, root: Path, root_name: str
                 ) -> Path | None:
    path = _folder(file, folder, "dbt_package", data.get("dbt_package"), root)
    if path is not None and root_name == "instance":
        check_instance_dbt_package(path)
    return path


def check_instance_dbt_package(path: Path) -> None:
    """An instance dbt package may declare no dependencies of its own (packages.yml,
    dependencies.yml), and every *-path / *-paths value in its dbt_project.yml must be a plain
    relative path inside it: no absolute path, no '..', no ~ and no Jinja. (dbt writes run
    output under its target folder by a node's path, and an absolute seed path once pointed it
    at the seed file itself.)"""
    for name in DBT_DEPENDENCY_FILES:
        if (path / name).exists() or (path / name).is_symlink():
            raise ManifestError(f"{path / name}: an instance dbt package may not declare "
                                "dependencies (dbt deps would fetch them)")
    project_file = path / "dbt_project.yml"
    if not project_file.is_file():
        raise ManifestError(f"{project_file}: missing")
    try:
        import yaml
    except ImportError:
        # The host's scripts (sync, go-live) never run dbt; every container that does has
        # PyYAML, so the check always runs where it matters.
        return
    try:
        project = yaml.safe_load(project_file.read_text()) or {}
    except yaml.YAMLError as err:
        raise ManifestError(f"{project_file}: not valid YAML ({type(err).__name__})") from None
    if not isinstance(project, dict):
        raise ManifestError(f"{project_file}: not a mapping")
    for key, value in project.items():
        if not (isinstance(key, str) and (key.endswith("-path") or key.endswith("-paths"))):
            continue
        values = value if isinstance(value, list) else [value]
        for v in values:
            if not _plain_relative(v):
                raise ManifestError(f"{project_file}: {key} must hold plain relative paths "
                                    f"inside the package, got {v!r}")


def _plain_relative(value) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    if "{{" in value or "{%" in value or value.startswith(("/", "\\", "~")) or ":" in value:
        return False
    parts = value.replace("\\", "/").split("/")
    return ".." not in parts


def _secret(file: Path, value) -> str:
    name = _string(file, "secret name", value, NAME)
    if name in CORE_SECRETS:
        raise ManifestError(f"{file}: secret {name} is a core secret's name; source "
                            "credentials need their own names")
    return name


def _replaces(file: Path, data) -> dict[str, tuple[str, ...]]:
    if not isinstance(data, dict):
        raise ManifestError(f"{file}: replaces must be a table of lists")
    out = {}
    for stem, legacy in data.items():
        if (not MIGRATION_STEM.fullmatch(stem) or not isinstance(legacy, list) or not legacy
                or not all(isinstance(s, str) and MIGRATION_STEM.fullmatch(s) for s in legacy)):
            raise ManifestError(f"{file}: replaces.{stem} must be a migration stem with a "
                                "non-empty list of migration stems (NNNN_name)")
        out[stem] = tuple(legacy)
    return out


def _vulnerability_ids(file: Path, items) -> tuple[VulnerabilityIds, ...]:
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ManifestError(f"{file}: vulnerability_ids must be a list of [[vulnerability_ids]] "
                            "tables")
    out = []
    for item in items:
        _unknown(file, "vulnerability_ids.", item, _VULN_ID_KEYS)
        separator = item.get("separator")
        if separator is not None and separator != ",":
            raise ManifestError(f"{file}: vulnerability_ids.separator can only be \",\"")
        out.append(VulnerabilityIds(
            _string(file, "vulnerability_ids.relation", item.get("relation"), NAME),
            _string(file, "vulnerability_ids.column", item.get("column"), NAME), separator))
    return tuple(out)


def load_manifest(root_name: str, folder: Path, prefix: str, root: Path | None = None
                  ) -> SourceManifest:
    root = folder.parent if root is None else root
    file = folder / "source.toml"
    _inside(folder, root, "source folder")
    _inside(file, root, "manifest")
    if root_name == "instance":
        _no_symlinks(folder)
    try:
        data = tomllib.loads(file.read_text())
    except tomllib.TOMLDecodeError as err:
        raise ManifestError(f"{file}: {err}") from None
    _unknown(file, "", data, _TOP_KEYS)
    for key in _REQUIRED:
        if key not in data:
            raise ManifestError(f"{file}: missing key {key}")
    name = _string(file, "name", data["name"], NAME)
    if name != folder.name:
        raise ManifestError(f"{file}: source {name} sits in folder {folder.name}; they must match")
    secrets = data.get("secrets", [])
    if not isinstance(secrets, list):
        raise ManifestError(f"{file}: secrets must be a list of file names")
    module = f"{prefix}.{name}"
    return SourceManifest(
        name=name, title=_text(file, "title", data["title"]), root=root_name, path=folder,
        module=module,
        assets_module=f"{module}.{_string(file, 'assets_module', data.get('assets_module', 'assets'), NAME)}",
        raw_schema=_string(file, "raw_schema", data["raw_schema"], NAME),
        pool=_string(file, "pool", data["pool"], NAME),
        schedule=_schedule(file, data["schedule"]),
        migrations=_folder(file, folder, "migrations", data.get("migrations"), root),
        dbt_package=_dbt_package(file, folder, data, root, root_name),
        secrets=tuple(_secret(file, s) for s in secrets),
        settings=_settings(file, data.get("settings", [])),
        replaces=_replaces(file, data.get("replaces", {})),
        vulnerability_ids=_vulnerability_ids(file, data.get("vulnerability_ids", [])))


def load_sources(roots: list[tuple[str, Path, str]],
                 enabled: list[str] | None) -> list[SourceManifest]:
    """Every manifest under the roots, in root order then by name, kept when enabled.
    enabled=None means every platform source."""
    found: dict[str, SourceManifest] = {}
    ordered = []
    for root_name, folder, prefix in roots:
        if not folder.is_dir():
            raise ManifestError(f"source root {folder} ({root_name}) doesn't exist")
        # A symlinked folder or manifest is picked up here so load_manifest refuses it, instead
        # of it being followed or silently skipped.
        children = (p for p in folder.iterdir()
                    if (p / "source.toml").is_file() or (p / "source.toml").is_symlink())
        for child in sorted(children):
            m = load_manifest(root_name, child, prefix, folder)
            if m.name in found:
                raise ManifestError(f"duplicate source {m.name}: {found[m.name].path} and "
                                    f"{m.path}")
            found[m.name] = m
            ordered.append(m)
    owners: dict[str, str] = {}
    for m in ordered:
        for secret in m.secrets:
            if secret in owners:
                raise ManifestError(f"secret {secret} is declared by both {owners[secret]} "
                                    f"and {m.name}; each source needs its own names")
            owners[secret] = m.name
    if enabled is None:
        return [m for m in ordered if m.root == "platform"]
    unknown = [n for n in enabled if n not in found]
    if unknown:
        raise ManifestError(f"ENABLED_SOURCES lists unknown source {', '.join(unknown)}")
    return [m for m in ordered if m.name in set(enabled)]


def _names(file: Path, key: str, value) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ManifestError(f"{file}: {key} must be a list of names")
    return tuple(_string(file, key, v, NAME) for v in value)


def load_pack(root_name: str, folder: Path, prefix: str, root: Path | None = None
              ) -> PackManifest:
    root = folder.parent if root is None else root
    file = folder / "pack.toml"
    _inside(folder, root, "pack folder")
    _inside(file, root, "manifest")
    if root_name == "instance":
        _no_symlinks(folder)
    try:
        data = tomllib.loads(file.read_text())
    except tomllib.TOMLDecodeError as err:
        raise ManifestError(f"{file}: {err}") from None
    _unknown(file, "", data, _PACK_KEYS)
    for key in ("name", "title"):
        if key not in data:
            raise ManifestError(f"{file}: missing key {key}")
    name = _string(file, "name", data["name"], NAME)
    if name != folder.name:
        raise ManifestError(f"{file}: pack {name} sits in folder {folder.name}; they must match")
    always_on = data.get("always_on", False)
    if not isinstance(always_on, bool):
        raise ManifestError(f"{file}: always_on must be true or false")
    series = data.get("forecast_series")
    if series is not None:
        series = _string(file, "forecast_series", series, FORECAST_SERIES)
    dashboards = data.get("dashboards")
    if dashboards is not None:
        dashboards = _string(file, "dashboards", dashboards, NAME)
    return PackManifest(
        name=name, title=_text(file, "title", data["title"]), root=root_name, path=folder,
        module=f"{prefix}.{name}",
        requires_sources=_names(file, "requires_sources", data.get("requires_sources")),
        dbt_package=_dbt_package(file, folder, data, root, root_name),
        migrations=_folder(file, folder, "migrations", data.get("migrations"), root),
        forecast_series=series,
        dashboards=dashboards, settings=_settings(file, data.get("settings", [])),
        always_on=always_on, replaces=_replaces(file, data.get("replaces", {})))


def load_packs(roots: list[tuple[str, Path, str]], enabled: list[str] | None,
               sources: list[SourceManifest]) -> list[PackManifest]:
    """The enabled packs (enabled=None: DEFAULT_PACKS) plus every always-on pack, in root order
    then by name. Each pack's required sources must be among `sources` (the enabled ones), and
    a platform (public) pack may not require an instance (private) source. A setting name is
    declared by one source or pack only."""
    found: dict[str, PackManifest] = {}
    ordered = []
    for root_name, folder, prefix in roots:
        if not folder.is_dir():
            raise ManifestError(f"pack root {folder} ({root_name}) doesn't exist")
        children = (p for p in folder.iterdir()
                    if (p / "pack.toml").is_file() or (p / "pack.toml").is_symlink())
        for child in sorted(children):
            pack = load_pack(root_name, child, prefix, folder)
            if pack.name in found:
                raise ManifestError(f"duplicate pack {pack.name}: {found[pack.name].path} and "
                                    f"{pack.path}")
            found[pack.name] = pack
            ordered.append(pack)
    by_name = {s.name: s for s in sources}
    if enabled is None:
        # a default pack comes only with its required sources
        wanted = [n for n in DEFAULT_PACKS
                  if n in found and set(found[n].requires_sources) <= set(by_name)]
    else:
        wanted = list(enabled)
    unknown = [n for n in wanted if n not in found]
    if unknown:
        raise ManifestError(f"ENABLED_PACKS lists unknown pack {', '.join(unknown)}")
    chosen = [p for p in ordered if p.name in set(wanted) or p.always_on]
    for pack in chosen:
        for need in pack.requires_sources:
            source = by_name.get(need)
            if source is None:
                raise ManifestError(f"pack {pack.name} needs source {need}; add it to "
                                    "ENABLED_SOURCES")
            if pack.root == "platform" and source.root == "instance":
                raise ManifestError(f"public pack {pack.name} can't require instance source "
                                    f"{need}: the platform's CI never sees the instance root")
    owners: dict[str, str] = {}
    for item in [*sources, *chosen]:
        for setting in item.settings:
            if setting.name in owners:
                raise ManifestError(f"setting {setting.name} is declared by both "
                                    f"{owners[setting.name]} and {item.name}")
            owners[setting.name] = item.name
    return chosen


def forecast_series(packs_: list[PackManifest]) -> list[tuple]:
    """(SeriesSpec, interval level) for every series the packs list (pack.toml forecast_series =
    "module:ATTR"; the module's INTERVAL_LEVEL, 0.90 when it sets none), in pack order."""
    out = []
    for pack in packs_:
        if pack.forecast_series is None:
            continue
        module_name, attr = pack.forecast_series.split(":")
        module = importlib.import_module(f"{pack.module}.{module_name}")
        level = getattr(module, "INTERVAL_LEVEL", 0.90)
        out += [(spec, level) for spec in getattr(module, attr)]
    return out


@functools.cache
def packs() -> list[PackManifest]:
    """The enabled packs (ENABLED_PACKS; empty means DEFAULT_PACKS whose sources are enabled)
    and the always-on ones, from the platform and the instance folder."""
    roots = [PLATFORM_PACK_ROOT, *instance_roots(_instance_base())[1]]
    return _with_mount_hint(lambda: load_packs(roots, enabled_list(os.environ, "ENABLED_PACKS"),
                                               sources()))


def all_manifests(instance: Path | None) -> list:
    """Every source and pack in the platform and the instance folder, enabled or not (packs'
    required sources unchecked): what pipelines.env may carry, and its check at load."""
    def children(folder: Path, manifest: str) -> list[Path]:
        return sorted(p for p in folder.iterdir()
                      if (p / manifest).is_file() or (p / manifest).is_symlink())

    source_roots, pack_roots = instance_roots(instance)
    found: list = []
    for root_name, folder, prefix in [PLATFORM_ROOT, *source_roots]:
        found += [load_manifest(root_name, c, prefix, folder)
                  for c in children(folder, "source.toml")]
    for root_name, folder, prefix in [PLATFORM_PACK_ROOT, *pack_roots]:
        found += [load_pack(root_name, c, prefix, folder) for c in children(folder, "pack.toml")]
    return found


def _with_mount_hint(load):
    """An enabled name that no root holds most likely lives in an instance folder that isn't
    mounted: say so, rather than load without it."""
    try:
        return load()
    except ManifestError as err:
        if re.match(r"ENABLED_(SOURCES|PACKS) lists unknown ", str(err)):
            raise ManifestError(f"{err} (is INSTANCE_DIR mounted?)") from None
        raise


def enabled_list(env: Mapping[str, str], key: str) -> list[str] | None:
    """A comma-separated list from the environment, trimmed; unset or empty means None."""
    names = [n.strip() for n in env.get(key, "").split(",") if n.strip()]
    return names or None


def env_settings(manifests) -> list[str]:
    """Every name pipelines.env may carry: the core allow-list, then each source's settings
    and daily hour setting."""
    names = list(CORE_ENV_SETTINGS)
    for m in manifests:
        names += [s.name for s in m.settings]
        if getattr(m, "schedule", None) is not None and m.schedule.kind == "daily":
            names.append(m.schedule.hour_setting)
    return names


def env_file_problems(text: str, manifests) -> list[str]:
    """What's wrong with a pipelines.env: a key that is reserved (unless in the core
    allow-list) or isn't a setting any source declares. Keys only; values are never echoed."""
    allowed = set(env_settings(manifests))
    problems = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, _ = line.partition("=")
        if not sep or not _ENV_KEY.fullmatch(key):
            problems.append(f"line {number}: not KEY=VALUE")
        elif key in CORE_ENV_SETTINGS:
            continue
        elif reserved_setting(key):
            problems.append(f"{key}: reserved name")
        elif key not in allowed:
            problems.append(f"{key}: not a source setting")
    return problems


def check_env_file(manifests, path: Path = ENV_FILE) -> None:
    """At load: the mounted pipelines.env (compose's env_file for this service) may carry only
    source settings and the core allow-list; anything else stops the code location. Not
    mounted (tests, CI): nothing to check."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return
    except OSError:
        raise ManifestError(f"{path} can't be read; the code location won't load unchecked "
                            "settings") from None
    problems = env_file_problems(text, manifests)
    if problems:
        raise ManifestError(f"{path} holds settings the code location refuses: "
                            f"{'; '.join(problems)}. Run scripts/sync (it writes only source "
                            "settings) and recreate pipelines.")


def apply_setting_defaults(env: MutableMapping[str, str], manifests) -> None:
    """Each manifest setting (and a daily schedule's hour setting) that is missing or empty
    (blank) gets its default, as compose's ${X:-default} does."""
    for m in manifests:
        pairs = [(s.name, s.default) for s in m.settings]
        if getattr(m, "schedule", None) is not None and m.schedule.kind == "daily":
            pairs.append((m.schedule.hour_setting, str(m.schedule.default_hour)))
        for name, default in pairs:
            if not (env.get(name) or "").strip():
                env[name] = default


@functools.cache
def sources() -> list[SourceManifest]:
    """The enabled sources (ENABLED_SOURCES; empty means DEFAULT_SOURCES, the demo), from the
    platform and the instance folder, read once."""
    roots = [PLATFORM_ROOT, *instance_roots(_instance_base())[0]]
    enabled = enabled_list(os.environ, "ENABLED_SOURCES") or list(DEFAULT_SOURCES)
    return _with_mount_hint(lambda: load_sources(roots, enabled))


def _configured() -> bool:
    return True


def import_assets(m: SourceManifest) -> tuple[list, Callable[[], bool]]:
    """The source's ASSETS and is_configured; a source without is_configured counts as
    configured once enabled (the public reference catalogs)."""
    module = importlib.import_module(m.assets_module)
    return list(module.ASSETS), getattr(module, "is_configured", _configured)
