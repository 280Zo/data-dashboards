"""The instance root (template plan, Task 4a.1): sources and packs in the install's own folder
(INSTANCE_CODE_DIR, mounted read-only at /opt/instance), loaded under the dd_instance prefix.
Instance code runs with the pipelines container's secrets, so the root is checked strictly."""

import sys
from pathlib import Path

import pytest

from data_dashboards import discovery as d

SOURCE = """\
name = "{name}"
title = "{name}"
raw_schema = "raw_{name}"
pool = "source_{name}"
schedule = {{ kind = "interval" }}
"""


def _instance(tmp_path, name="secret", assets="ASSETS = ['instance-asset']\n"):
    base = tmp_path / "instance"
    folder = base / "sources" / name
    folder.mkdir(parents=True)
    (folder / "source.toml").write_text(SOURCE.format(name=name))
    (folder / "__init__.py").write_text("")
    (folder / "assets.py").write_text(assets)
    return base


@pytest.fixture(autouse=True)
def _clean_modules():
    # Each test registers dd_instance at its own tmp folder: put back whatever was there (the
    # real instance's, when instance tests run in the same session).
    before = {m: mod for m, mod in sys.modules.items()
              if m == "dd_instance" or m.startswith("dd_instance.")}
    yield
    for name in [m for m in sys.modules if m == "dd_instance" or m.startswith("dd_instance.")]:
        del sys.modules[name]
    sys.modules.update(before)


def test_instance_source_loads_under_prefix(tmp_path):
    base = _instance(tmp_path)
    roots = [d.PLATFORM_ROOT, *d.instance_roots(base)[0]]
    (m,) = [m for m in d.load_sources(roots, ["secret"])]
    assert (m.root, m.module, m.assets_module) == ("instance", "dd_instance.sources.secret",
                                                   "dd_instance.sources.secret.assets")
    assets, configured = d.import_assets(m)
    assert assets == ["instance-asset"] and configured() is True
    assert sys.modules["dd_instance.sources.secret.assets"].__file__ == str(
        base / "sources" / "secret" / "assets.py")


def test_instance_roots_without_a_folder():
    assert d.instance_roots(None) == ([], [])
    assert d.instance_roots(Path("/nonexistent/instance")) == ([], [])


def test_duplicate_across_roots_fails(tmp_path):
    base = _instance(tmp_path, name="github")
    with pytest.raises(d.ManifestError, match="duplicate source github"):
        d.load_sources([d.PLATFORM_ROOT, *d.instance_roots(base)[0]], ["github"])


def test_symlink_outside_root_refused(tmp_path):
    # Review Focus 4: a mounted folder can't point discovery at code elsewhere.
    base = _instance(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "evil.py").write_text("raise SystemExit")
    (base / "sources" / "secret" / "evil.py").symlink_to(tmp_path / "elsewhere" / "evil.py")
    with pytest.raises(d.ManifestError, match="symlink"):
        d.load_sources([d.PLATFORM_ROOT, *d.instance_roots(base)[0]], ["secret"])


def test_any_symlink_inside_an_instance_folder_is_refused(tmp_path):
    # P1 review leftover: not even a link that stays inside the folder.
    base = _instance(tmp_path)
    folder = base / "sources" / "secret"
    (folder / "sub").mkdir()
    (folder / "sub" / "link.py").symlink_to(folder / "assets.py")
    with pytest.raises(d.ManifestError, match="sub/link.py is a symlink"):
        d.load_sources([d.PLATFORM_ROOT, *d.instance_roots(base)[0]], ["secret"])


def test_symlinked_instance_root_folder_is_refused(tmp_path):
    real = _instance(tmp_path / "real")
    (tmp_path / "linked").mkdir()
    (tmp_path / "linked" / "instance").symlink_to(real)
    with pytest.raises(d.ManifestError, match="symlink"):
        d.instance_roots(tmp_path / "linked" / "instance")


def test_dotdot_in_manifest_path_refused(tmp_path):
    base = _instance(tmp_path)
    toml = base / "sources" / "secret" / "source.toml"
    toml.write_text('dbt_package = "../../elsewhere"\n' + toml.read_text())
    with pytest.raises(d.ManifestError, match="dbt_package"):
        d.load_sources([d.PLATFORM_ROOT, *d.instance_roots(base)[0]], ["secret"])


def test_missing_instance_dir_with_pack_needing_it_fails_plainly(monkeypatch):
    # Review Focus 1: the live install lists scanner; without the mount, the code location must
    # stop and say why, never run on without Scanner and an instance pack.
    monkeypatch.delenv(d.INSTANCE_ROOT_ENV, raising=False)
    monkeypatch.setenv("ENABLED_SOURCES", "hackerone,scanner")
    d.sources.cache_clear()
    try:
        with pytest.raises(d.ManifestError) as err:
            d.sources()
    finally:
        d.sources.cache_clear()
    assert str(err.value) == ("ENABLED_SOURCES lists unknown source scanner (is INSTANCE_DIR "
                              "mounted?)")


def test_an_empty_instance_mount_fails_the_same_way(tmp_path, monkeypatch):
    (tmp_path / "instance").mkdir()
    monkeypatch.setenv(d.INSTANCE_ROOT_ENV, str(tmp_path / "instance"))
    monkeypatch.setenv("ENABLED_SOURCES", "secret")
    d.sources.cache_clear()
    try:
        with pytest.raises(d.ManifestError, match=r"unknown source secret \(is INSTANCE_DIR mounted"):
            d.sources()
    finally:
        d.sources.cache_clear()


def test_public_pack_cannot_require_instance_source(tmp_path):
    base = _instance(tmp_path)
    packs = tmp_path / "packs"
    (packs / "main").mkdir(parents=True)
    (packs / "main" / "pack.toml").write_text(
        'name = "main"\ntitle = "M"\nrequires_sources = ["secret"]\n')
    sources = d.load_sources([d.PLATFORM_ROOT, *d.instance_roots(base)[0]], ["secret"])
    with pytest.raises(d.ManifestError, match="public pack main can't require instance source"):
        d.load_packs([("platform", packs, "p.packs")], ["main"], sources)


def test_every_manifest_includes_the_instance_ones(tmp_path):
    # pipelines.env and its check at load allow the settings of every source and pack in both
    # roots, enabled or not, so an instance source's settings (SCANNER_* on the live install) are
    # never dropped or refused.
    base = _instance(tmp_path)
    toml = base / "sources" / "secret" / "source.toml"
    toml.write_text(toml.read_text() + '[[settings]]\nname = "SECRET_URL"\ndefault = ""\n')
    names = {m.name for m in d.all_manifests(base)}
    assert {"secret", "github", "hackerone", "reference", "pipeline_health"} <= names
    assert "SECRET_URL" in d.env_settings(d.all_manifests(base))
    assert "secret" not in {m.name for m in d.all_manifests(None)}


def _with_dbt(tmp_path, project="name: secret\nmodel-paths: [\"models\"]\n"):
    base = _instance(tmp_path)
    folder = base / "sources" / "secret"
    toml = folder / "source.toml"
    toml.write_text('dbt_package = "dbt"\n' + toml.read_text())
    (folder / "dbt" / "models").mkdir(parents=True)
    (folder / "dbt" / "dbt_project.yml").write_text(project)
    return base, folder / "dbt"


def _load(base):
    return d.load_sources([d.PLATFORM_ROOT, *d.instance_roots(base)[0]], ["secret"])


def test_an_instance_dbt_package_loads(tmp_path):
    base, dbt = _with_dbt(tmp_path, 'name: secret\nmodel-paths: ["models"]\n'
                                    'seed-paths: ["seeds", "more/seeds"]\ntarget-path: target\n')
    (m,) = _load(base)
    assert m.dbt_package == dbt


@pytest.mark.parametrize("name", ["packages.yml", "dependencies.yml"])
def test_instance_dbt_package_may_not_declare_dependencies(tmp_path, name):
    # Security review P4a, finding 2: dbt deps would fetch a hub, git or tarball entry.
    base, dbt = _with_dbt(tmp_path)
    (dbt / name).write_text("packages:\n  - git: https://example.invalid/x.git\n")
    with pytest.raises(d.ManifestError, match=f"{name}: an instance dbt package may not declare"):
        _load(base)


@pytest.mark.parametrize("line", [
    'seed-paths: ["/opt/instance/seeds"]',
    'seed-paths: ["../../../seeds"]',
    'model-paths: ["models", "models/../../x"]',
    "macro-paths: ['~/macros']",
    'seed-paths: ["{{ env_var(\'INSTANCE_CODE_DIR\') }}/seeds"]',
    "target-path: /tmp/target",
    "packages-install-path: ../elsewhere",
    'test-paths: ["C:/tests"]',
    "snapshot-paths: [7]",
])
def test_instance_dbt_project_paths_stay_inside(tmp_path, line):
    # Security review P4a, finding 4: no absolute path, '..', ~ or Jinja in a *-path(s) key.
    base, _ = _with_dbt(tmp_path, f"name: secret\n{line}\n")
    with pytest.raises(d.ManifestError, match="must hold plain relative paths"):
        _load(base)


def test_platform_dbt_packages_are_not_held_to_the_instance_rules():
    # The checks are for instance code; the platform's own packages load as they are.
    assert d.load_sources([d.PLATFORM_ROOT], None)


def test_dd_instance_itself_imports_nothing_from_the_folder(tmp_path):
    # Security review P4a, finding 3: only dd_instance.sources and dd_instance.packs have a
    # path; seeds/, docs/ or a stray module at the instance root can't be imported.
    import importlib

    base = _instance(tmp_path)
    (base / "packs").mkdir()
    (base / "stray.py").write_text("raise SystemExit('imported')\n")
    (base / "docs").mkdir()
    (base / "docs" / "__init__.py").write_text("raise SystemExit('imported')\n")
    d.instance_roots(base)
    assert list(sys.modules["dd_instance"].__path__) == []
    assert list(sys.modules["dd_instance.sources"].__path__) == [str((base / "sources").resolve())]
    assert list(sys.modules["dd_instance.packs"].__path__) == [str((base / "packs").resolve())]
    for name in ("dd_instance.stray", "dd_instance.docs"):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(name)
    assert importlib.import_module("dd_instance.sources.secret.assets").ASSETS == [
        "instance-asset"]


def test_instance_prefix_never_shadows_the_platform():
    assert d.INSTANCE_PREFIX == "dd_instance"
    assert not d.INSTANCE_PREFIX.startswith("data_dashboards")
    with pytest.raises(ValueError):
        d.register_instance_package("data_dashboards", Path("/tmp"))
