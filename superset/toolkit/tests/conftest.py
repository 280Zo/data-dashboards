"""A made-up enabled instance pack with two pages, in a temporary folder, for the toolkit's
pack-aware modules (packs, preview, run, run_tests, color_preflight)."""

import json
import sys

import pytest

PAGES_INIT = '''PAGES = {"first": "first_page", "frozen": "frozen_page"}
'''
FIRST = '''TITLE = "First page"
PREVIEW = True
BUILT = []


def build():
    BUILT.append("first")
    return 0
'''
FROZEN = 'TITLE = "Frozen page"\n\n\ndef build():\n    return 0\n'


@pytest.fixture
def pack_env(tmp_path, monkeypatch):
    from toolkit import packs

    instance = tmp_path / "instance_packs"
    folder = instance / "main" / "dashboards"
    (folder / "tests").mkdir(parents=True)
    (folder / "__init__.py").write_text(PAGES_INIT)
    (folder / "first_page.py").write_text(FIRST)
    (folder / "frozen_page.py").write_text(FROZEN)
    (folder / "tests" / "test_first.py").write_text(
        "from dd_pages.main import first_page\n\n\ndef test_title():\n"
        "    assert first_page.TITLE == 'First page'\n\n\ndef test_fails():\n"
        "    raise AssertionError('on purpose')\n")
    packs_file = tmp_path / "packs.json"
    packs_file.write_text(json.dumps({"packs": [
        {"name": "pipeline_health", "root": "platform", "title": "Health",
         "dashboards": False},
        {"name": "main", "root": "instance", "title": "Main", "dashboards": True}]}))
    monkeypatch.setattr(packs, "PACKS_FILE", str(packs_file))
    monkeypatch.setitem(packs.ROOTS, "instance", instance)
    monkeypatch.setitem(packs.ROOTS, "platform", tmp_path / "platform_packs")
    yield folder
    for name in [m for m in sys.modules if m == "dd_pages" or m.startswith("dd_pages.")]:
        del sys.modules[name]
