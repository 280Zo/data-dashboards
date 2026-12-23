"""toolkit.preview: preview copies of pack pages (ported from the instance's preview tests,
template P5)."""

import pytest

from toolkit import preview


@pytest.fixture(autouse=True)
def _off(monkeypatch):
    monkeypatch.delenv(preview.ENV, raising=False)
    monkeypatch.delenv(preview.PAGE_ENV, raising=False)
    preview._reset()
    yield
    preview._reset()


class FakeApi:
    def __init__(self, dashboards):
        self.dashboards = dashboards
        self.calls = []

    def call(self, method, path, **kw):
        self.calls.append((method, path))
        if path.startswith("/api/v1/dashboard/?"):
            return {"result": self.dashboards}
        if path.endswith("/datasets"):
            return {"result": [{"id": 30, "table_name": "first_counts_preview"}]}
        if path.endswith("/charts"):
            return {"result": [{"id": 20, "slice_name": "A chart (preview)"},
                               {"id": 21, "slice_name": "A live chart"}]}
        if path.startswith("/api/v1/chart/?"):
            return {"result": []}
        return {}


def test_names_unchanged_when_off():
    preview.activate("Anything")
    assert preview.enabled() is False
    assert preview.title("T") == "T" and preview.dataset_name("d") == "d"


def test_preview_finds_instance_pack(pack_env, monkeypatch):
    monkeypatch.setenv(preview.ENV, "1")
    monkeypatch.setenv(preview.PAGE_ENV, "main/first")
    preview.activate("First page")
    assert preview.enabled() is True
    assert preview.title("First page") == "First page (preview)"
    assert preview.chart_name("c (preview)") == "c (preview)"
    assert preview.dataset_name("d") == "d_preview"
    assert preview.active_slug().startswith("preview-main-first-")


@pytest.mark.parametrize("page, title", [("main/frozen", "Frozen page"),
                                         ("main/first", "Another title"), ("", "First page")])
def test_a_page_without_preview_is_refused_before_any_request(pack_env, monkeypatch, page,
                                                              title):
    monkeypatch.setenv(preview.ENV, "1")
    monkeypatch.setenv(preview.PAGE_ENV, page)
    with pytest.raises(SystemExit) as exc:
        preview.activate(title)
    assert exc.value.code == 2


def test_helpers_never_write_a_live_page_half_named(monkeypatch):
    monkeypatch.setenv(preview.ENV, "1")
    with pytest.raises(SystemExit):
        preview.enabled()


def test_slug_round_trip_and_fingerprint_covers_toolkit_and_pack(pack_env):
    fp = "0123456789abcdef" * 4
    slug = preview.preview_slug("main/first", fp)
    assert slug == "preview-main-first-0123456789abcdef"
    assert preview.slug_fingerprint(slug) == fp[:16]
    assert preview.slug_fingerprint(None) is None and preview.slug_fingerprint("x") is None
    names = [p.name for p in preview.paths_for("main/first")]
    assert names == ["api.py", "page.py", "packs.py", "preview.py", "__init__.py",
                     "first_page.py", "frozen_page.py"]
    before = preview.fingerprint(preview.paths_for("main/first"))
    (pack_env / "first_page.py").write_text((pack_env / "first_page.py").read_text() + "# x\n")
    assert preview.fingerprint(preview.paths_for("main/first")) != before


def test_build_sets_preview_mode_and_refuses_a_frozen_page(pack_env):
    seen = []
    assert preview.build("main/first", run=lambda spec, env: seen.append(
        (spec, env[preview.ENV], env[preview.PAGE_ENV])) or 0) == 0
    assert seen == [("main/first", "1", "main/first")]
    assert preview.build("main/frozen", run=lambda *a: 0) == 2


def test_promote_checks_the_code_then_rebuilds_live_and_drops_the_preview(pack_env):
    slug = preview.preview_slug("main/first", preview.fingerprint(preview.paths_for(
        "main/first")))
    api = FakeApi([{"id": 9, "dashboard_title": "First page (preview)", "slug": slug}])
    runs = []
    assert preview.promote("main/first", api, run=lambda spec, env: runs.append(
        preview.ENV in env) or 0) == 0
    assert runs == [False]  # the live build runs without preview mode
    assert ("DELETE", "/api/v1/chart/20") in api.calls and ("DELETE", "/api/v1/chart/21") \
        not in api.calls
    assert ("DELETE", "/api/v1/dashboard/9") in api.calls
    assert ("DELETE", "/api/v1/dataset/30") in api.calls


def test_promote_refuses_changed_code_and_keeps_preview_on_failed_build(pack_env, capsys):
    stale = FakeApi([{"id": 9, "dashboard_title": "First page (preview)",
                      "slug": "preview-main-first-0000000000000000"}])
    assert preview.promote("main/first", stale, run=lambda *a: 0) == 1
    assert "code changed" in capsys.readouterr().out
    slug = preview.preview_slug("main/first", preview.fingerprint(preview.paths_for(
        "main/first")))
    api = FakeApi([{"id": 9, "dashboard_title": "First page (preview)", "slug": slug}])
    assert preview.promote("main/first", api, run=lambda *a: 3) == 3
    assert not [c for c in api.calls if c[0] == "DELETE"]
    assert preview.promote("main/frozen", api, run=lambda *a: 0) == 2
    assert preview.promote("main/first", FakeApi([]), run=lambda *a: 0) == 1


def test_check_none(capsys):
    preview.check_none(FakeApi([{"id": 1, "dashboard_title": "Live"}]))
    assert "no previews" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        preview.check_none(FakeApi([{"id": 2, "dashboard_title": "X (preview)"}]))
