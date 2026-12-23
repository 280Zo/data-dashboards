"""The four platform sources' manifests (template plan, Task 1.2): their settings and defaults are
the ones compose.yaml sets today, so moving the defaults out of compose (Task 1.4) changes
nothing. golden/source_settings.txt keeps the list once compose no longer has it."""

import os
import re
from pathlib import Path

import pytest

from data_dashboards import discovery

GOLDEN = Path(__file__).resolve().parent / "golden" / "source_settings.txt"
ROOT = os.environ.get("REPO_ROOT")
COMPOSE_DEFAULT = re.compile(r"^\s+([A-Z][A-Z0-9_]*): \$\{\1:-([^}]*)\}\s*$", re.M)
SOURCE_PREFIXES = ("HACKERONE_", "GITHUB_", "REFERENCE_")

EXPECTED = {
    "hackerone": {"settings": {"HACKERONE_TRANSACTION_MONTHS_PER_RUN", "HACKERONE_DISABLED_DATASETS",
                               "HACKERONE_RATE_SHARE", "HACKERONE_REFRESH_INTERVAL_MINUTES"},
                  "secrets": ("hackerone_api_username", "hackerone_api_token")},
    "github": {"settings": {"GITHUB_ORG", "GITHUB_BACKFILL_MONTHS",
                            "GITHUB_COLLECT_MINUTES_PER_RUN", "GITHUB_REFRESH_INTERVAL_MINUTES"},
               "secrets": ("github_app_id", "github_installation_id", "github_app_private_key")},
    "reference": {"settings": {"REFERENCE_DATASETS", "REFERENCE_OSV_ECOSYSTEMS"},
                  "secrets": ()},
    "demo": {"settings": {"DEMO_SEED", "DEMO_MONTHS", "DEMO_REFRESH_INTERVAL_MINUTES"},
             "secrets": ()},
}


def _manifests():
    return discovery.load_sources([discovery.PLATFORM_ROOT], None)


def _defaults() -> dict[str, str]:
    """Every default a manifest sets, a daily schedule's hour setting included."""
    out = {}
    for m in _manifests():
        out.update({s.name: s.default for s in m.settings})
        if m.schedule.kind == "daily":
            out[m.schedule.hour_setting] = str(m.schedule.default_hour)
    return out


def _lines() -> list[str]:
    lines = []
    for m in _manifests():
        lines += [f"{m.name}\t{s.name}\t{s.default}" for s in m.settings]
        if m.schedule.kind == "daily":
            lines.append(f"{m.name}\t{m.schedule.hour_setting}\t{m.schedule.default_hour}")
    return sorted(lines)


def test_the_platform_sources_and_their_settings_and_secrets():
    found = {m.name: m for m in _manifests()}
    assert set(found) == set(EXPECTED)
    for name, want in EXPECTED.items():
        m = found[name]
        assert {s.name for s in m.settings} == want["settings"], name
        assert m.secrets == want["secrets"], name
        assert (m.raw_schema, m.pool) == (f"raw_{name}", f"source_{name}")
        assert m.assets_module == f"data_dashboards.sources.{name}.assets"
        assert all(s.help for s in m.settings), name
    assert found["reference"].schedule == discovery.Schedule("daily", "REFERENCE_HOUR", 3,
                                                             "reference")
    assert all(found[n].schedule.kind == "interval" for n in ("hackerone", "github"))
    # EPSS_PRIORITY_THRESHOLD belongs to an instance pack (P4), not to a source.
    assert "EPSS_PRIORITY_THRESHOLD" not in _defaults()


def test_manifest_settings_match_golden():
    lines = _lines()
    if os.environ.get("UPDATE_GOLDEN") == "1" or not GOLDEN.exists():
        GOLDEN.write_text("".join(f"{line}\n" for line in lines))
    assert GOLDEN.read_text().splitlines() == lines


@pytest.mark.skipif(not ROOT, reason="REPO_ROOT not set (repo not mounted)")
def test_manifest_settings_match_compose_defaults():
    compose = dict(COMPOSE_DEFAULT.findall((Path(ROOT) / "compose.yaml").read_text()))
    defaults = _defaults()
    in_compose = {k: v for k, v in compose.items() if k.startswith(SOURCE_PREFIXES)}
    # Every per-source setting compose still sets has the same default in a manifest.
    assert {k: defaults.get(k) for k in in_compose} == in_compose
