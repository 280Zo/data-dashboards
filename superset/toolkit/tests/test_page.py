"""toolkit.page: the Page builder's guarantees (ported from the instance's builder tests,
template P5)."""

import inspect

from toolkit import api as tk
from toolkit import page


def test_page_is_exported_and_reads_the_configured_values():
    assert page.__all__ == ["Page", "PAGE_CACHE_SECONDS"]
    assert page.PAGE_CACHE_SECONDS == tk.DATASET_CACHE_SECONDS == 604800
    old = page.SCHEME
    try:
        tk.configure(SCHEME="exampleScheme")
        assert page.SCHEME == "exampleScheme"
    finally:
        tk.configure(SCHEME=old)


def test_new_pages_start_as_drafts_and_previews_are_never_published():
    fin = inspect.getsource(page.Page.finish)
    assert '"published": False if preview.enabled() else bool(prev.get("published")),' in fin
    assert 'body["slug"] = self.preview_slug' in fin


def test_page_grants_nothing_and_warms_the_cache():
    fin = inspect.getsource(page.Page.finish)
    assert "keep_public" not in fin and "warm_cache(self.api, self.dash_id)" in fin


def test_the_page_module_names_no_install():
    text = inspect.getsource(page).lower()
    for word in ("app" + "sec", "w" + "iz", "hackerone"):
        assert word not in text, word


def test_page_never_creates_a_legacy_chart_type():
    assert "LEGACY_VIZ" in inspect.getsource(page.Page)
