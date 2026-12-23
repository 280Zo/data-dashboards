"""Source manifests (source.toml) and their discovery (template plan, P1)."""

import re
from pathlib import Path

import pytest

from data_dashboards import discovery as d

GITHUB = """\
name = "github"
title = "GitHub (repositories, pull requests, commits)"
assets_module = "assets"
raw_schema = "raw_github"
pool = "source_github"
schedule = { kind = "interval" }
secrets = ["github_app_id", "github_app_private_key"]

[[settings]]
name = "GITHUB_ORG"
default = ""
help = "The org the GitHub App is installed on. Empty = GitHub off."
[[settings]]
name = "GITHUB_BACKFILL_MONTHS"
default = "12"
"""

REFERENCE = """\
name = "reference"
title = "Reference catalogs"
raw_schema = "raw_reference"
pool = "source_reference"
schedule = { kind = "daily", hour_setting = "REFERENCE_HOUR", default_hour = 3, job = "reference" }
"""


def _source(root: Path, folder: str, text: str) -> Path:
    path = root / folder
    path.mkdir(parents=True)
    (path / "source.toml").write_text(text)
    return path


def _roots(root: Path, name: str = "platform", prefix: str = "pkg.sources"):
    return [(name, root, prefix)]


def test_loads_valid_manifest(tmp_path):
    folder = _source(tmp_path, "github", GITHUB)
    (m,) = d.load_sources(_roots(tmp_path), None)
    assert m == d.SourceManifest(
        name="github", title="GitHub (repositories, pull requests, commits)", root="platform",
        path=folder, module="pkg.sources.github", assets_module="pkg.sources.github.assets",
        raw_schema="raw_github", pool="source_github",
        schedule=d.Schedule(kind="interval", hour_setting=None, default_hour=None, job=None),
        migrations=None, dbt_package=None, secrets=("github_app_id", "github_app_private_key"),
        settings=(d.Setting("GITHUB_ORG", "", "The org the GitHub App is installed on. "
                            "Empty = GitHub off."),
                  d.Setting("GITHUB_BACKFILL_MONTHS", "12", "")),
        replaces={})


def test_folders_without_a_manifest_are_not_sources(tmp_path):
    _source(tmp_path, "github", GITHUB)
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__init__.py").write_text("")
    assert [m.name for m in d.load_sources(_roots(tmp_path), None)] == ["github"]


@pytest.mark.parametrize("text,key", [
    ('colour = "blue"\n' + GITHUB, "colour"),
    (GITHUB.replace('kind = "interval"', 'kind = "interval", every = 5'), "schedule.every"),
    (GITHUB + '[[settings]]\nname = "GITHUB_X"\ndefault = "1"\nsecret = true\n', "settings.secret"),
])
def test_unknown_key_fails(tmp_path, text, key):
    _source(tmp_path, "github", text)
    with pytest.raises(d.ManifestError) as err:
        d.load_sources(_roots(tmp_path), None)
    assert key in str(err.value) and str(tmp_path / "github" / "source.toml") in str(err.value)


def test_vulnerability_ids_load(tmp_path):
    _source(tmp_path, "github", GITHUB + '[[vulnerability_ids]]\nrelation = "stg_x"\n'
            'column = "ids"\nseparator = ","\n[[vulnerability_ids]]\nrelation = "stg_y"\n'
            'column = "cve"\n')
    (m,) = d.load_sources(_roots(tmp_path), None)
    assert m.vulnerability_ids == (d.VulnerabilityIds("stg_x", "ids", ","),
                                   d.VulnerabilityIds("stg_y", "cve", None))


@pytest.mark.parametrize("entry,problem", [
    ('relation = "staging.x"\ncolumn = "c"\n', "vulnerability_ids.relation"),
    ('relation = "x"\ncolumn = "c; drop"\n', "vulnerability_ids.column"),
    ('relation = "x"\ncolumn = "c"\nseparator = "\'"\n', "separator can only be"),
    ('relation = "x"\ncolumn = "c"\nschema = "raw"\n', "vulnerability_ids.schema"),
    ('column = "c"\n', "vulnerability_ids.relation"),
])
def test_bad_vulnerability_ids_fail(tmp_path, entry, problem):
    _source(tmp_path, "github", GITHUB + "[[vulnerability_ids]]\n" + entry)
    with pytest.raises(d.ManifestError, match=re.escape(problem)):
        d.load_sources(_roots(tmp_path), None)


def test_duplicate_name_fails(tmp_path):
    _source(tmp_path / "a", "github", GITHUB)
    _source(tmp_path / "b", "github", GITHUB)
    roots = [("platform", tmp_path / "a", "a"), ("instance", tmp_path / "b", "b")]
    with pytest.raises(d.ManifestError, match="duplicate source github"):
        d.load_sources(roots, None)


@pytest.mark.parametrize("bad", ["Scanner", "1x", "a-b"])
def test_bad_name_fails(tmp_path, bad):
    _source(tmp_path, bad, GITHUB.replace('name = "github"', f'name = "{bad}"', 1))
    with pytest.raises(d.ManifestError, match="name"):
        d.load_sources(_roots(tmp_path), None)


def test_name_must_match_folder(tmp_path):
    _source(tmp_path, "gh", GITHUB)
    with pytest.raises(d.ManifestError, match="folder gh"):
        d.load_sources(_roots(tmp_path), None)


@pytest.mark.parametrize("secret", ["../etc/passwd", "a/b", "Token", ""])
def test_secret_names_are_plain_file_names(tmp_path, secret):
    _source(tmp_path, "github", GITHUB.replace('"github_app_id"', f'"{secret}"'))
    with pytest.raises(d.ManifestError, match="secret"):
        d.load_sources(_roots(tmp_path), None)


def test_setting_values_are_strings(tmp_path):
    _source(tmp_path, "github", GITHUB.replace('default = "12"', "default = 12"))
    with pytest.raises(d.ManifestError, match="GITHUB_BACKFILL_MONTHS"):
        d.load_sources(_roots(tmp_path), None)


def test_missing_required_key_fails(tmp_path):
    _source(tmp_path, "github", GITHUB.replace('pool = "source_github"\n', ""))
    with pytest.raises(d.ManifestError, match="pool"):
        d.load_sources(_roots(tmp_path), None)


def test_named_folders_must_exist(tmp_path):
    folder = _source(tmp_path, "github", 'migrations = "migrations"\n' + GITHUB)
    with pytest.raises(d.ManifestError, match="migrations"):
        d.load_sources(_roots(tmp_path), None)
    (folder / "migrations").mkdir()
    (m,) = d.load_sources(_roots(tmp_path), None)
    assert m.migrations == folder / "migrations"


def test_enabled_unknown_source_fails(tmp_path):
    _source(tmp_path, "github", GITHUB)
    with pytest.raises(d.ManifestError, match="ENABLED_SOURCES lists unknown source x"):
        d.load_sources(_roots(tmp_path), ["github", "x"])


def test_enabled_none_means_all_platform_sources(tmp_path):
    _source(tmp_path / "p", "reference", REFERENCE)
    _source(tmp_path / "p", "github", GITHUB)
    _source(tmp_path / "i", "scanner", GITHUB.replace("github", "scanner"))
    roots = [("platform", tmp_path / "p", "p"), ("instance", tmp_path / "i", "i")]
    assert [m.name for m in d.load_sources(roots, None)] == ["github", "reference"]
    assert [m.name for m in d.load_sources(roots, ["scanner", "github"])] == ["github", "scanner"]


def test_daily_schedule_needs_hour_setting_and_job(tmp_path):
    (m,) = d.load_sources(_roots(_source(tmp_path, "reference", REFERENCE).parent), None)
    assert m.schedule == d.Schedule("daily", "REFERENCE_HOUR", 3, "reference")
    for drop in (', hour_setting = "REFERENCE_HOUR"', ', job = "reference"',
                 ", default_hour = 3"):
        other = tmp_path / drop.split("=")[0].strip(", ").strip()
        _source(other, "reference", REFERENCE.replace(drop, ""))
        with pytest.raises(d.ManifestError, match="daily"):
            d.load_sources(_roots(other), None)


def test_interval_schedule_takes_no_hour_or_job(tmp_path):
    _source(tmp_path, "github", GITHUB.replace('kind = "interval"',
                                               'kind = "interval", job = "x"'))
    with pytest.raises(d.ManifestError, match="interval"):
        d.load_sources(_roots(tmp_path), None)


@pytest.mark.parametrize("value,expected", [
    (None, None), ("", None), ("  ", None), ("scanner", ["scanner"]),
    (" scanner, github ,", ["scanner", "github"]),
])
def test_enabled_list(value, expected):
    env = {} if value is None else {"ENABLED_SOURCES": value}
    assert d.enabled_list(env, "ENABLED_SOURCES") == expected


def test_secret_name_of_a_core_secret_fails(tmp_path):
    _source(tmp_path, "github", GITHUB.replace('"github_app_id"', '"etl_db_password"'))
    with pytest.raises(d.ManifestError, match="etl_db_password.*core secret"):
        d.load_sources(_roots(tmp_path), None)


def test_secret_declared_by_two_sources_fails(tmp_path):
    _source(tmp_path, "github", GITHUB)
    _source(tmp_path, "gitlab", GITHUB.replace('name = "github"', 'name = "gitlab"', 1)
            .replace("GITHUB_", "GITLAB_"))
    with pytest.raises(d.ManifestError, match="github_app_id.*github and gitlab"):
        d.load_sources(_roots(tmp_path), None)


def test_symlinked_source_folder_fails(tmp_path):
    real = _source(tmp_path / "elsewhere", "github", GITHUB)
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "github").symlink_to(real)
    with pytest.raises(d.ManifestError, match="symlink"):
        d.load_sources(_roots(tmp_path / "root"), None)


def test_symlinked_manifest_fails(tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "source.toml").write_text(GITHUB)
    (tmp_path / "root" / "github").mkdir(parents=True)
    (tmp_path / "root" / "github" / "source.toml").symlink_to(tmp_path / "elsewhere" / "source.toml")
    with pytest.raises(d.ManifestError, match="symlink"):
        d.load_sources(_roots(tmp_path / "root"), None)


def test_dangling_symlinked_manifest_fails(tmp_path):
    (tmp_path / "root" / "github").mkdir(parents=True)
    (tmp_path / "root" / "github" / "source.toml").symlink_to(tmp_path / "nowhere.toml")
    with pytest.raises(d.ManifestError, match="symlink"):
        d.load_sources(_roots(tmp_path / "root"), None)


@pytest.mark.parametrize("key", ["migrations", "dbt_package"])
def test_symlinked_named_folder_fails(tmp_path, key):
    folder = _source(tmp_path / "root", "github", f'{key} = "extra"\n' + GITHUB)
    (tmp_path / "outside").mkdir()
    (folder / "extra").symlink_to(tmp_path / "outside")
    with pytest.raises(d.ManifestError, match="symlink"):
        d.load_sources(_roots(tmp_path / "root"), None)


def test_root_containment_is_checked(tmp_path, monkeypatch):
    # Belt and braces: even without a symlink, a folder must resolve inside its root (a bind
    # mount or a hard-linked tree could otherwise point elsewhere).
    _source(tmp_path / "root", "github", GITHUB)
    real_resolve = Path.resolve

    def moved(self, *a, **k):
        p = real_resolve(self, *a, **k)
        return Path("/somewhere/else") / p.name if p.name == "github" else p

    monkeypatch.setattr(Path, "resolve", moved)
    with pytest.raises(d.ManifestError, match="outside"):
        d.load_sources(_roots(tmp_path / "root"), None)


@pytest.mark.parametrize("field,value", [
    ("title", "GitHub\\u001b[31m"), ("title", "GitHub\\u202e"), ("help", "line\\none"),
    ("default", "a\\tb"), ("default", "x\\u007f"), ("default", "=x"),
])
def test_control_characters_and_leading_equals_fail(tmp_path, field, value):
    text = {"title": GITHUB.replace('title = "GitHub (repositories, pull requests, commits)"',
                                    f'title = "{value}"'),
            "help": GITHUB.replace('help = "The org', f'help = "{value} The org'),
            "default": GITHUB.replace('default = "12"', f'default = "{value}"')}[field]
    _source(tmp_path, "github", text)
    with pytest.raises(d.ManifestError, match=field):
        d.load_sources(_roots(tmp_path), None)


@pytest.mark.parametrize("name", ["GITHUB_PASSWORD", "GITHUB_TOKEN", "GITHUB_SECRET",
                                  "GITHUB_KEY", "HTTPS_PROXY", "GITHUB_PROXY_URL", "SSL_CERT_FILE",
                                  "REQUESTS_CA_BUNDLE", "PYTHONPATH", "LD_PRELOAD", "SECRETS_DIR",
                                  "SOURCE_SECRETS_DIR", "SUPERSET_URL", "WAREHOUSE_DB", "PGHOST",
                                  "DD_REVISION", "DAGSTER_LOCATION_NAME",
                                  "ENABLED_SOURCES"])
def test_reserved_setting_names_fail(tmp_path, name):
    _source(tmp_path, "github", GITHUB.replace('name = "GITHUB_ORG"', f'name = "{name}"'))
    with pytest.raises(d.ManifestError, match=f"{name}.*reserved"):
        d.load_sources(_roots(tmp_path), None)


def test_reserved_hour_setting_fails(tmp_path):
    _source(tmp_path, "reference", REFERENCE.replace('"REFERENCE_HOUR"', '"PGPORT"'))
    with pytest.raises(d.ManifestError, match="PGPORT.*reserved"):
        d.load_sources(_roots(tmp_path), None)


def test_platform_manifests_pass_the_stricter_checks():
    assert [m.name for m in d.load_sources([d.PLATFORM_ROOT], None)] == [
        "demo", "github", "hackerone", "reference"]


def test_check_env_file_stops_the_load_on_a_refused_key(tmp_path):
    _source(tmp_path, "github", GITHUB)
    manifests = d.load_sources(_roots(tmp_path), None)
    env_file = tmp_path / "pipelines.env"
    d.check_env_file(manifests, tmp_path / "missing.env")  # not mounted: nothing to check
    env_file.write_text("# header\nGITHUB_ORG='acme'\nENABLED_SOURCES='github'\n")
    d.check_env_file(manifests, env_file)
    for line, problem in (("LD_PRELOAD='/x.so'", "LD_PRELOAD: reserved name"),
                          ("ETL_DB_PASSWORD='pw'", "ETL_DB_PASSWORD: reserved name"),
                          ("SOMETHING_ELSE='1'", "SOMETHING_ELSE: not a source setting"),
                          ("junk", "line 2: not KEY=VALUE")):
        env_file.write_text(f"GITHUB_ORG='acme'\n{line}\n")
        with pytest.raises(d.ManifestError, match=problem) as err:
            d.check_env_file(manifests, env_file)
        for value in ("acme", "/x.so", "'pw'"):
            assert value not in str(err.value)


def test_sources_init_checks_the_env_file_before_defaults():
    text = (Path(d.__file__).parent / "sources" / "__init__.py").read_text()
    assert text.index("check_env_file(") < text.index("apply_setting_defaults(")


def test_empty_setting_gets_default(tmp_path):
    # Review Focus 2: a setting present in .env but empty takes the manifest default, as
    # compose's ${X:-default} does today; a value that's set is kept.
    _source(tmp_path, "github", GITHUB)
    _source(tmp_path, "reference", REFERENCE)
    manifests = d.load_sources(_roots(tmp_path), None)
    env = {"GITHUB_BACKFILL_MONTHS": "", "GITHUB_ORG": "acme", "REFERENCE_HOUR": " "}
    d.apply_setting_defaults(env, manifests)
    assert env == {"GITHUB_BACKFILL_MONTHS": "12", "GITHUB_ORG": "acme", "REFERENCE_HOUR": "3"}
    env = {}
    d.apply_setting_defaults(env, manifests)
    assert env == {"GITHUB_BACKFILL_MONTHS": "12", "GITHUB_ORG": "", "REFERENCE_HOUR": "3"}


def test_import_assets_reads_assets_and_is_configured(tmp_path, monkeypatch):
    pkg = tmp_path / "fakepkg"
    _source(pkg, "github", GITHUB)
    _source(pkg, "reference", REFERENCE)
    for folder in (pkg, pkg / "github", pkg / "reference"):
        (folder / "__init__.py").write_text("")
    (pkg / "github" / "assets.py").write_text("ASSETS = ['a']\ndef is_configured():\n"
                                              "    return False\n")
    (pkg / "reference" / "assets.py").write_text("ASSETS = ['b']\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    github, reference = d.load_sources([("platform", pkg, "fakepkg")], None)
    assets, configured = d.import_assets(github)
    assert assets == ["a"] and configured() is False
    # A source without is_configured (the public catalogs) counts as configured once enabled.
    assets, configured = d.import_assets(reference)
    assert assets == ["b"] and configured() is True


def test_sources_reads_enabled_sources(monkeypatch):
    d.sources.cache_clear()
    monkeypatch.setenv("ENABLED_SOURCES", "github, reference")
    try:
        assert [m.name for m in d.sources()] == ["github", "reference"]
    finally:
        d.sources.cache_clear()
    monkeypatch.delenv("ENABLED_SOURCES")
    monkeypatch.delenv(d.INSTANCE_ROOT_ENV, raising=False)
    try:
        # empty: the demo alone (template P7.3); every other source only when listed
        assert [m.name for m in d.sources()] == ["demo"]
    finally:
        d.sources.cache_clear()


def test_platform_root():
    name, folder, prefix = d.PLATFORM_ROOT
    assert (name, prefix) == ("platform", "data_dashboards.sources")
    assert folder.name == "sources" and (folder / "__init__.py").exists()
