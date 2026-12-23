"""Pack manifests (pack.toml), ENABLED_PACKS and the required-source check (template plan,
Task 4.1)."""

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

PACK = """\
name = "{name}"
title = "{title}"
requires_sources = {requires}
"""


def _write(root: Path, folder: str, manifest: str, text: str) -> Path:
    path = root / folder
    path.mkdir(parents=True, exist_ok=True)
    (path / manifest).write_text(text)
    return path


def _setup(tmp_path, packs: dict[str, str], instance_sources=(), instance_packs=None):
    srcs = tmp_path / "sources"
    for name in ("alpha", "beta"):
        _write(srcs, name, "source.toml", SOURCE.format(name=name))
    roots = [("platform", srcs, "p.sources")]
    if instance_sources:
        for name in instance_sources:
            _write(tmp_path / "isources", name, "source.toml", SOURCE.format(name=name))
        roots.append(("instance", tmp_path / "isources", "i.sources"))
    pack_root = tmp_path / "packs"
    for name, text in packs.items():
        _write(pack_root, name, "pack.toml", text)
    pack_roots = [("platform", pack_root, "p.packs")]
    if instance_packs:
        for name, text in instance_packs.items():
            _write(tmp_path / "ipacks", name, "pack.toml", text)
        pack_roots.append(("instance", tmp_path / "ipacks", "i.packs"))
    return roots, pack_roots


def test_loads_a_pack_manifest(tmp_path):
    roots, pack_roots = _setup(tmp_path, {"main": PACK.format(
        name="main", title="Main", requires='["alpha"]') +
        'forecast_series = "forecast_series:SERIES"\n[[settings]]\nname = "MAIN_LEVEL"\n'
        'default = "10"\nhelp = "A level."\n'})
    sources = d.load_sources(roots, None)
    (pack,) = d.load_packs(pack_roots, ["main"], sources)
    assert (pack.name, pack.title, pack.root, pack.module) == ("main", "Main", "platform",
                                                               "p.packs.main")
    assert pack.requires_sources == ("alpha",) and not hasattr(pack, "never_public_marts")
    assert pack.forecast_series == "forecast_series:SERIES" and not pack.always_on
    assert pack.settings == (d.Setting("MAIN_LEVEL", "10", "A level."),)


def test_pack_requires_enabled_source(tmp_path):
    roots, pack_roots = _setup(tmp_path, {"legacy": PACK.format(
        name="legacy", title="Legacy", requires='["alpha", "scanner"]')})
    with pytest.raises(d.ManifestError) as err:
        d.load_packs(pack_roots, ["legacy"], d.load_sources(roots, None))
    assert str(err.value) == "pack legacy needs source scanner; add it to ENABLED_SOURCES"


def test_pack_requires_a_source_that_is_present_but_not_enabled(tmp_path):
    roots, pack_roots = _setup(tmp_path, {"main": PACK.format(
        name="main", title="Main", requires='["beta"]')})
    with pytest.raises(d.ManifestError, match="pack main needs source beta"):
        d.load_packs(pack_roots, ["main"], d.load_sources(roots, ["alpha"]))


def test_always_on_pack_loaded_without_listing(tmp_path):
    roots, pack_roots = _setup(tmp_path, {
        "health": PACK.format(name="health", title="Health", requires="[]") + "always_on = true\n",
        "main": PACK.format(name="main", title="Main", requires="[]")})
    sources = d.load_sources(roots, None)
    assert [p.name for p in d.load_packs(pack_roots, ["main"], sources)] == ["health", "main"]
    assert [p.name for p in d.load_packs(pack_roots, [], sources)] == ["health"]


def test_enabled_none_means_only_the_always_on_packs(tmp_path):
    roots, pack_roots = _setup(tmp_path, {
        "legacy": PACK.format(name="legacy", title="Legacy", requires="[]"),
        "health": PACK.format(name="health", title="Health", requires="[]") + "always_on = true\n",
        "other": PACK.format(name="other", title="Other", requires="[]")})
    names = [p.name for p in d.load_packs(pack_roots, None, d.load_sources(roots, None))]
    assert names == ["health"]


def test_enabled_unknown_pack_fails(tmp_path):
    roots, pack_roots = _setup(tmp_path, {"main": PACK.format(name="main", title="M",
                                                              requires="[]")})
    with pytest.raises(d.ManifestError, match="ENABLED_PACKS lists unknown pack x"):
        d.load_packs(pack_roots, ["main", "x"], d.load_sources(roots, None))


def test_public_pack_cannot_require_instance_source(tmp_path):
    # Spec call 6: the platform's CI never sees the instance root, so a public pack may not
    # depend on a private source; a private pack may.
    roots, pack_roots = _setup(
        tmp_path, {"main": PACK.format(name="main", title="M", requires='["secret"]')},
        instance_sources=["secret"],
        instance_packs={"own": PACK.format(name="own", title="Own", requires='["secret"]')})
    sources = d.load_sources(roots, ["alpha", "secret"])
    with pytest.raises(d.ManifestError, match="public pack main can't require instance source "
                                              "secret"):
        d.load_packs(pack_roots, ["main"], sources)
    assert [p.name for p in d.load_packs(pack_roots, ["own"], sources)] == ["own"]


@pytest.mark.parametrize("extra,match", [
    ('colour = "x"\n', "colour"),
    # no anonymous access (template P5.R): the old never-public list is an unknown key now
    ('never_public_marts = ["m1"]\n', "never_public_marts"),
    ('forecast_series = "../x:SERIES"\n', "forecast_series"),
    ('always_on = "yes"\n', "always_on"),
    ('[[settings]]\nname = "MAIN_TOKEN"\ndefault = ""\n', "reserved"),
])
def test_bad_pack_manifests_fail(tmp_path, extra, match):
    text = PACK.format(name="main", title="M", requires="[]")
    text = extra + text if not extra.startswith("[[") else text + extra
    roots, pack_roots = _setup(tmp_path, {"main": text})
    with pytest.raises(d.ManifestError, match=match):
        d.load_packs(pack_roots, ["main"], d.load_sources(roots, None))


def test_symlinked_pack_folder_fails(tmp_path):
    roots, pack_roots = _setup(tmp_path, {})
    real = _write(tmp_path / "elsewhere", "main", "pack.toml",
                  PACK.format(name="main", title="M", requires="[]"))
    (tmp_path / "packs").mkdir(exist_ok=True)
    (tmp_path / "packs" / "main").symlink_to(real)
    with pytest.raises(d.ManifestError, match="symlink"):
        d.load_packs(pack_roots, ["main"], d.load_sources(roots, None))


def test_a_setting_declared_twice_across_manifests_fails(tmp_path):
    roots, pack_roots = _setup(tmp_path, {"main": PACK.format(
        name="main", title="M", requires="[]") + '[[settings]]\nname = "ALPHA_X"\ndefault = ""\n'})
    (tmp_path / "sources" / "alpha" / "source.toml").write_text(
        SOURCE.format(name="alpha") + '[[settings]]\nname = "ALPHA_X"\ndefault = "1"\n')
    with pytest.raises(d.ManifestError, match="setting ALPHA_X is declared by both"):
        d.load_packs(pack_roots, ["main"], d.load_sources(roots, None))


def test_the_platform_packs():
    # every platform source: the default pack (demo) comes with its source
    sources = d.load_sources([d.PLATFORM_ROOT], None)
    packs = {p.name: p for p in d.load_packs([d.PLATFORM_PACK_ROOT], None, sources)}
    assert set(packs) == {"demo", "pipeline_health"}
    health = packs["pipeline_health"]
    assert health.always_on and health.dbt_package is None and not health.requires_sources
    assert not packs["demo"].always_on and list(packs["demo"].requires_sources) == ["demo"]


def test_a_default_pack_comes_only_with_its_sources():
    sources = d.load_sources([d.PLATFORM_ROOT], ["github"])
    assert [p.name for p in d.load_packs([d.PLATFORM_PACK_ROOT], None, sources)] == [
        "pipeline_health"]
    with pytest.raises(d.ManifestError, match="needs source demo"):
        d.load_packs([d.PLATFORM_PACK_ROOT], ["demo"], sources)  # named: refused, as before


def _fresh(monkeypatch, **env):
    for key in ("ENABLED_SOURCES", "ENABLED_PACKS", d.INSTANCE_ROOT_ENV):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    d.sources.cache_clear()
    d.packs.cache_clear()


def test_empty_lists_mean_the_demo(monkeypatch):
    # template P7.3: a new install with nothing set gets the demo source and its pack
    try:
        _fresh(monkeypatch, ENABLED_SOURCES="", ENABLED_PACKS=" ")
        assert [m.name for m in d.sources()] == ["demo"]
        assert [p.name for p in d.packs()] == ["demo", "pipeline_health"]
        _fresh(monkeypatch, ENABLED_SOURCES="github,reference")
        assert [m.name for m in d.sources()] == ["github", "reference"]
        assert [p.name for p in d.packs()] == ["pipeline_health"]  # no demo source: no pack
        _fresh(monkeypatch, ENABLED_SOURCES="demo,github", ENABLED_PACKS="")
        assert [p.name for p in d.packs()] == ["demo", "pipeline_health"]
    finally:
        d.sources.cache_clear()
        d.packs.cache_clear()


def test_pack_off_means_no_package_in_packages_yml(tmp_path):
    from data_dashboards.devtools import sync

    sources = d.load_sources([d.PLATFORM_ROOT], None)
    packs = d.load_packs([d.PLATFORM_PACK_ROOT], [], sources)  # only always-on packs
    text = sync.render_packages_yml(sources, packs, tmp_path)
    assert "packs/" not in text and "sources/hackerone/dbt" in text


def test_packs_reads_enabled_packs(monkeypatch):
    d.packs.cache_clear()
    d.sources.cache_clear()
    monkeypatch.delenv(d.INSTANCE_ROOT_ENV, raising=False)
    monkeypatch.delenv("ENABLED_PACKS", raising=False)
    try:
        assert [p.name for p in d.packs()] == ["pipeline_health"]
    finally:
        d.packs.cache_clear()
    monkeypatch.setenv("ENABLED_PACKS", "legacy")
    try:
        with pytest.raises(d.ManifestError, match=r"unknown pack legacy \(is INSTANCE_DIR"):
            d.packs()
    finally:
        d.packs.cache_clear()
        d.sources.cache_clear()
