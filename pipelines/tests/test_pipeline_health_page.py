"""The pipeline_health pack's page (template P5.4): generic, platform marts only, baked into the
Superset image. Static checks; the toolkit is imported from superset/ as in the image."""

import importlib.util
import os
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])
PAGES = ROOT / "pipelines" / "data_dashboards" / "packs" / "pipeline_health" / "dashboards"
PLATFORM_MARTS = {"source_freshness", "platform_refresh_history", "source_coverage_gaps",
                  "source_collection_daily", "source_api_changes_daily"}


def _page():
    sys.path.insert(0, str(ROOT / "superset"))
    spec = importlib.util.spec_from_file_location("ph_data_health", PAGES / "data_health.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_pack_names_its_pages_folder():
    text = (PAGES.parent / "pack.toml").read_text()
    assert 'dashboards = "dashboards"' in text and "always_on = true" in text
    assert 'PAGES = {"data_health": "data_health"}' in (PAGES / "__init__.py").read_text()


def test_the_page_reads_platform_marts_only_and_names_no_install():
    m = _page()
    sql = " ".join(v for k, v in vars(m).items() if k.endswith("_SQL")) + " ".join(
        m.COLOR_LABEL_QUERIES)
    assert set(re.findall(r"marts\.([a-z_]+)", sql)) == PLATFORM_MARTS
    text = (PAGES / "data_health.py").read_text().lower()
    for word in ("app" + "sec", "w" + "iz", "hackerone", "github", "public"):
        assert word not in text, word


def test_the_page_is_a_previewable_draft_with_colored_labels():
    m = _page()
    from toolkit.colors import unmapped

    assert m.PREVIEW is True and m.TITLE and callable(m.build)
    assert unmapped(m.SERIES_LABELS, m.PALETTE) == []
    assert "repository" not in " ".join(v for k, v in vars(m).items() if k.endswith("_SQL"))


def test_every_dataset_is_sql_so_the_preview_can_copy_it():
    # a preview names its datasets "<name>_preview": a physical table has no such copy
    src = (PAGES / "data_health.py").read_text()
    calls = re.findall(r"p\.dataset\((.*?)\)\n", src, re.S)
    assert calls and all("sql=" in c for c in calls), [c[:60] for c in calls if "sql=" not in c]


def test_chart_names_are_the_pages_own():
    # Superset finds charts by name across every dashboard; the toolkit refuses to take over one
    # on another page, so a page's names must be its own (live, 2026-12-16: three of this page's
    # names were an install page's)
    src = (PAGES / "data_health.py").read_text()
    for name in ("Platform refresh runs per day, by outcome",
                 "Collection gaps per source: stretches with no data collected",
                 "Collection runs that failed, per day and source"):
        assert f'"{name}"' in src, name
    for old in ('"Refresh runs per day, by outcome"', '"Collection gaps per source (no data',
                '"Failed collection runs per day, by source"'):
        assert old not in src, old


def test_the_superset_image_bakes_in_the_platform_pages():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    build = compose["services"]["superset"]["build"]
    assert build["additional_contexts"] == {"packs": "./pipelines/data_dashboards/packs"}
    dockerfile = (ROOT / "superset" / "Dockerfile").read_text()
    assert ("COPY --from=packs pipeline_health/dashboards/ /app/packs/pipeline_health/dashboards/"
            in dockerfile)
