"""The demo pack's pages (template P7.2): inside Superset, python -m toolkit.run_tests demo.
Each page's dry run (toolkit.dryrun: every request recorded, nothing sent) must match its golden
file; UPDATE_GOLDEN=1 rewrites them from today's code."""

import os
import re
from pathlib import Path

from toolkit.colors import unmapped
from toolkit.dryrun import as_text, record

from dd_pages.demo import backlog, forecast, overview
from dd_pages.demo.palette import PALETTE

PAGES = {"overview": overview, "backlog": backlog, "forecast": forecast}
GOLDEN = Path(__file__).resolve().parent / "golden"


def test_titles_are_drafts_with_previews():
    titles = [m.TITLE for m in PAGES.values()]
    assert len(set(titles)) == 3 and all(m.PREVIEW is True for m in PAGES.values())


def test_every_fixed_label_has_a_color():
    for m in PAGES.values():
        assert unmapped(m.SERIES_LABELS, PALETTE) == [], m.TITLE


def test_the_pages_read_only_the_demo_marts_and_the_forecast_results():
    for name, m in PAGES.items():
        sql = " ".join(v for k, v in vars(m).items() if k.endswith("_SQL") and isinstance(v, str))
        tables = set(re.findall(r"marts\.([a-z_]+)", sql))
        assert tables and all(t.startswith("demo_") or t.startswith("forecast_")
                              for t in tables), (name, tables)


def test_demo_pages_payloads():
    update = os.environ.get("UPDATE_GOLDEN") == "1"
    for name, m in PAGES.items():
        text = as_text(record(m.build))
        path = GOLDEN / f"{name}.jsonl"
        if update:
            GOLDEN.mkdir(exist_ok=True)
            path.write_text(text)
        assert path.is_file(), f"{name}: no golden file yet (UPDATE_GOLDEN=1)"
        assert path.read_text() == text, f"{name}: the page's requests changed (UPDATE_GOLDEN=1)"
