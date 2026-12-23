"""toolkit.api: the dry-run recorder, configure(), and the helpers instance builders use
(ported from the instance's builder tests, template P5). Plain test functions; run with pytest
(pipelines/tests/test_toolkit.py runs them in the test image)."""

import inspect
import io
from contextlib import redirect_stdout

import pytest
import requests

from toolkit import api as tk


@pytest.fixture(autouse=True)
def _neutral_config():
    saved = {k: getattr(tk, k) for k in (*tk.CONFIG_KEYS, "_RENAMED")}
    yield
    for k, v in saved.items():
        setattr(tk, k, v)
    import toolkit.page as page
    for k, v in saved.items():
        setattr(page, k, v)


class FakeApi:
    """find() and call() over an in-memory set of charts, datasets and dashboards."""

    def __init__(self, charts=(), datasets=(), dashboards=()):
        self.charts = {c["slice_name"]: c for c in charts}
        self.datasets = list(datasets)
        self.dashboards = list(dashboards)
        self.calls = []

    def find(self, resource, col, value):
        if resource == "chart":
            return [c for c in self.charts.values() if c[col] == value]
        if resource == "dataset":
            return [d for d in self.datasets if d[col] == value]
        return [d for d in self.dashboards if d[col] == value]

    def call(self, method, path, **kw):
        self.calls.append((method, path, kw.get("json")))
        if method == "GET" and path.startswith("/api/v1/chart/"):
            cid = int(path.rsplit("/", 1)[1])
            chart = next(c for c in self.charts.values() if c["id"] == cid)
            return {"result": {"dashboards": [{"id": i} for i in chart["dashboards"]]}}
        if method == "GET" and path.startswith("/api/v1/dataset/"):
            return {"result": {"columns": [{"column_name": "a", "type": "TEXT"}]}}
        if method == "GET" and path.startswith("/api/v1/dashboard/?"):
            return {"result": self.dashboards}
        return {"id": 500}


def test_dry_run_records_and_sends_nothing(monkeypatch):
    def refuse(*a, **kw):
        raise AssertionError("dry run sent a request")

    monkeypatch.setattr(requests.Session, "request", refuse)
    monkeypatch.delenv("SUPERSET_BUILDER_PASSWORD", raising=False)
    api = tk.Api(dry_run=True)
    assert api.find("chart", "slice_name", "x") == []
    created = api.call("POST", "/api/v1/chart/", json={"slice_name": "x"})
    api.call("PUT", f"/api/v1/chart/{created['id']}", json={"description": "d"})
    api.s.get(f"{tk.BASE}/api/v1/chart/1/data/?format=json&force=true")
    assert api.web_session() is api.s
    methods = [(m, p.split("?")[0]) for m, p, _ in api.recorded]
    assert methods == [("GET", "/api/v1/chart/"), ("POST", "/api/v1/chart/"),
                       ("PUT", "/api/v1/chart/900002"), ("GET", "/api/v1/chart/1/data/")]
    assert api.recorded[1][2] == {"slice_name": "x"}


def test_a_whole_chart_upsert_in_dry_run(monkeypatch):
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("sent"))
    api = tk.Api(dry_run=True)
    with redirect_stdout(io.StringIO()):
        ds = tk.upsert_dataset(api, 1, "my_mart")
        tk.upsert_chart(api, "A chart", "table", ds, {}, None, "", 3)
    kinds = [(m, p) for m, p, _ in api.recorded if m != "GET"]
    assert kinds[0] == ("POST", "/api/v1/dataset/") and kinds[-1] == ("POST", "/api/v1/chart/")


def test_live_api_needs_the_password(monkeypatch):
    monkeypatch.delenv("SUPERSET_BUILDER_PASSWORD", raising=False)
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("sent"))
    with pytest.raises(SystemExit, match="SUPERSET_BUILDER_PASSWORD is not set"):
        tk.Api()


def test_configure_sets_every_toolkit_module_and_refuses_unknown_keys():
    import toolkit.page as page

    tk.configure(DB_NAME="Example warehouse", LEGACY_TITLES={"New": "Old"})
    assert tk.DB_NAME == page.DB_NAME == "Example warehouse"
    assert tk.current_title("Old") == "New" and tk.current_title("Other") == "Other"
    with pytest.raises(TypeError, match="unknown keys: DB_NAMES"):
        tk.configure(DB_NAMES="x")
    # no anonymous access (template P5.R): nothing to grant, no signed-in-only pages
    for gone in ("SIGNED_IN_ONLY", "GRANT", "PUBLIC_ROLE"):
        assert gone not in tk.CONFIG_KEYS
        with pytest.raises(TypeError, match=f"unknown keys: {gone}"):
            tk.configure(**{gone: None})
    assert not hasattr(tk, "keep_public")


def test_neutral_defaults_name_no_install():
    text = inspect.getsource(tk).lower()
    for word in ("app" + "sec", "w" + "iz", "hackerone"):
        assert word not in text, word
    assert tk.DB_NAME == "Warehouse" and tk.LEGACY_TITLES == {}
    assert tk.preview.enabled() is False


def test_the_warehouse_label_is_the_platforms_setting():
    import os
    import subprocess
    import sys

    def label(value):
        env = {k: v for k, v in os.environ.items() if k != "DD_WAREHOUSE_LABEL"}
        if value is not None:
            env["DD_WAREHOUSE_LABEL"] = value
        env["PYTHONPATH"] = os.pathsep.join(sys.path)
        return subprocess.run([sys.executable, "-c", "import toolkit.api as a; print(a.DB_NAME)"],
                              env=env, capture_output=True, text=True, check=True).stdout.strip()

    assert label("Example warehouse") == "Example warehouse"
    assert label("  ") == "Warehouse" and label(None) == "Warehouse"
    assert not hasattr(tk, "platform_constant")


def test_find_dashboard_finds_a_renamed_one():
    tk.configure(LEGACY_TITLES={"New title": "Old title"})
    api = FakeApi(dashboards=[{"id": 4, "dashboard_title": "Old title"}])
    assert [d["id"] for d in tk.find_dashboard(api, "New title")] == [4]


def test_a_preview_refuses_a_physical_dataset_before_any_request():
    class On:
        @staticmethod
        def enabled():
            return True

        @staticmethod
        def dataset_name(name):
            return name + "_preview"

    api = FakeApi(datasets=[])
    tk.configure(preview=On)
    try:
        with pytest.raises(SystemExit, match="needs SQL datasets"):
            tk.upsert_dataset(api, 1, "some_table")
        assert api.calls == []
        with redirect_stdout(io.StringIO()):
            tk.upsert_dataset(api, 1, "q", sql="select 1")  # a SQL dataset is fine
        assert ("POST", "/api/v1/dataset/") in [c[:2] for c in api.calls]
    finally:
        tk.configure(preview=tk._NoPreview())
    with redirect_stdout(io.StringIO()):
        tk.upsert_dataset(FakeApi(datasets=[]), 1, "some_table")  # live: a physical one is fine


def test_every_dataset_caches_seven_days():
    # the cache key carries the refresh generation, so a week can't serve pre-refresh data
    assert tk.DATASET_CACHE_SECONDS == tk.DATA_CACHE_SECONDS == 604800
    api = FakeApi(datasets=[{"id": 9, "table_name": "m", "schema": "marts"}])
    with redirect_stdout(io.StringIO()):
        assert tk.upsert_dataset(api, 1, "m", sql="select 1") == 9
    assert ("PUT", "/api/v1/dataset/9", {"cache_timeout": 604800}) in api.calls
    assert ("PUT", "/api/v1/dataset/9", {"sql": "select 1"}) in api.calls


def test_upsert_chart_never_takes_another_dashboards_chart():
    # charts are found by name across Superset; the helper refuses before writing
    api = FakeApi(charts=[{"id": 263, "slice_name": "The question", "dashboards": [7]}])
    with pytest.raises(SystemExit, match="already on dashboard"):
        tk.upsert_chart(api, "The question", "handlebars", 1, {}, None, "", 10)
    assert not [c for c in api.calls if c[0] in ("PUT", "POST")]
    with redirect_stdout(io.StringIO()):
        tk.upsert_chart(api, "The question", "handlebars", 1, {}, None, "", 7)
    assert [c[1] for c in api.calls if c[0] == "PUT"] == ["/api/v1/chart/263"]


def test_text_links_reach_every_published_page_but_no_draft():
    api = FakeApi(dashboards=[
        {"id": 1, "dashboard_title": "First", "published": True},
        {"id": 2, "dashboard_title": "Second", "published": True},
        {"id": 3, "dashboard_title": "Draft", "published": False}])
    assert [i for i, _ in tk.published_dashboards(api)] == [1, 2]


def test_color_drift_counts_only_changed():
    prev = {"label_colors": {"A": "#111111", "B": "#222222"}, "color_scheme": ""}
    assert tk.color_drift(prev, {"A": "#111111", "B": "#333333", "C": "#444444"}) == (
        ["B"], ["C"])
    assert tk.color_drift({}, {"A": "#111111"}) == ([], ["A"])


def test_band_em_css_uses_the_configured_colors():
    from types import SimpleNamespace

    tk.configure(sc=SimpleNamespace(INK="#000001", BAD="#000002", CAUTION_TEXT="#000003",
                                    GOOD="#000004"))
    css = tk.band_em_css(lambda ids, s="": "X" + s, [1])
    assert "X h1 strong { color: #000001" in css and "X em.bad { color: #000002" in css
    assert "X em.caution { color: #000003" in css and "X em.good { color: #000004" in css


def test_sidebar_edge_only_on_charts_the_filters_change():
    filters = [{"targets": [{"column": {"name": "team"}}], "chartsInScope": [1, 2, 3]}]
    assert tk.sidebar_chart_ids(filters, {1: {"team"}, 2: {"other"}, 3: {"team"}}, (3,)) == [1]
    css = tk.sidebar_border_css(filters, {1: {"team"}})
    assert ".dashboard-chart-id-1" in css and "border-left: 3px solid" in css
    assert tk.sidebar_border_css([], {}) == ""


def test_render_and_template_columns():
    body = "<h1>{{a}} of {{#if b}}{{b}}{{else}}none{{/if}}</h1>"
    assert tk.template_columns(body) == ["a", "b"]
    assert "rison" in tk.__all__ and tk.rison("it's!") == "'it!'s!!'"


def test_new_pages_use_no_legacy_chart_types():
    assert {"bubble", "world_map"} <= tk.LEGACY_VIZ
