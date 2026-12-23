"""toolkit.packs: the enabled packs from the packs file and their pages."""

import json

import pytest

from toolkit import packs


def test_no_packs_file_means_no_packs(tmp_path):
    assert packs.enabled_packs(tmp_path / "missing.json") == []
    # no anonymous access (template P5.R): no public-view settings, no never-public lists
    assert not hasattr(packs, "public_view") and not hasattr(packs, "never_public_marts")


def test_a_bad_packs_file_is_refused(tmp_path):
    bad = tmp_path / "packs.json"
    bad.write_text("not json")
    with pytest.raises(packs.PackError, match="not a packs file"):
        packs.enabled_packs(bad)
    bad.write_text(json.dumps({"packs": [{"name": "../x", "root": "instance"}]}))
    with pytest.raises(packs.PackError, match="bad pack entry"):
        packs.enabled_packs(bad)
    bad.write_text(json.dumps({"packs": [{"name": "x", "root": "elsewhere"}]}))
    with pytest.raises(packs.PackError, match="bad pack entry"):
        packs.enabled_packs(bad)


def test_page_lookup_and_files(pack_env):
    module = packs.page_module("main/first")
    assert module.TITLE == "First page" and module.__name__ == "dd_pages.main.first_page"
    assert [p.name for p in packs.page_files("main/first")] == [
        "__init__.py", "first_page.py", "frozen_page.py"]
    for spec, problem in (("main/none", "has no page"), ("other/first", "isn't enabled"),
                          ("main", "<pack>/<page>"), ("main/../x", "<pack>/<page>"),
                          ("pipeline_health/x", "has no page")):
        with pytest.raises(packs.PackError, match=problem):
            packs.page_module(spec)


def test_a_pack_without_pages_folder_has_none(pack_env):
    entry = packs.find_pack("pipeline_health")
    assert packs.dashboards_dir(entry) is None and packs.pack_pages(entry) is None


def test_run_and_run_tests(pack_env, capsys):
    from toolkit import run, run_tests

    assert run.main(["main/first"]) == 0
    assert packs.page_module("main/first").BUILT == ["first"]
    assert run.main(["main/none"]) == 2
    assert run_tests.suites("main/first") == ["dd_pages.main.tests.test_first"]
    assert run_tests.suites("main/frozen") == []
    assert run_tests.main(["main", "-k", "title"]) == 0
    assert run_tests.main(["main"]) == 1
    out = capsys.readouterr().out
    assert "ok   test_first.test_title" in out and "FAIL test_first.test_fails" in out
