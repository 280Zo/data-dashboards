"""The pipeline_health page (template P5.4): inside Superset,
  python -m toolkit.run_tests pipeline_health"""

from toolkit.colors import unmapped

from dd_pages.pipeline_health import data_health as page


def test_title_preview_and_build():
    assert page.TITLE == "Data pipeline health: freshness, refreshes, gaps and source changes"
    assert page.PREVIEW is True and callable(page.build)


def test_every_fixed_label_has_a_color():
    assert unmapped(page.SERIES_LABELS, page.PALETTE) == []
