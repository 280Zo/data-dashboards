"""The demo pack (template P7.2): its manifest and forecast series, its marts parsing with the
demo source and pack enabled, and its page tests (the dry-run goldens) run as Superset runs them."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from data_dashboards import discovery as d

ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])
PACKS = ROOT / "pipelines" / "data_dashboards" / "packs"
MARTS = {"demo_ticket_backlog_daily", "demo_ticket_age", "demo_csat_weekly",
         "demo_forecast_inputs_weekly"}


def _demo():
    sources = d.load_sources([d.PLATFORM_ROOT], ["demo"])
    return sources, d.load_packs([d.PLATFORM_PACK_ROOT], ["demo"], sources)


def test_the_pack_needs_the_demo_source_and_lists_one_series():
    sources, packs = _demo()
    demo = next(p for p in packs if p.name == "demo")
    assert list(demo.requires_sources) == ["demo"]
    series = d.forecast_series([demo])
    assert [(s.series_id, s.grain, s.kind, level) for s, level in series] == [
        ("demo_new_tickets", "week", "count", 0.90)]
    assert "marts.demo_forecast_inputs_weekly" in series[0][0].source_sql
    with pytest.raises(d.ManifestError, match="needs source demo"):
        d.load_packs([d.PLATFORM_PACK_ROOT], ["demo"], [])


@pytest.mark.parametrize("seed", [42, 7, 1234])
def test_the_demo_forecast_holds_its_backtest(seed):
    # The weekly counts as demo_forecast_inputs_weekly makes them (whole weeks from the first
    # whole one, the current one partial), through the engine: a range, not "not reliable".
    from collections import Counter
    from datetime import date, timedelta

    from data_dashboards.forecast.series import Period, forecast_series
    from data_dashboards.sources.demo.generate import generate

    today = date(2026, 12, 16)
    weeks = Counter()
    for t in generate(seed, 18, today)["tickets"]:
        day = date.fromisoformat(t["opened_at"][:10])
        weeks[day - timedelta(days=day.weekday())] += 1
    this_week = today - timedelta(days=today.weekday())
    periods = [Period(w, weeks[w], None, w >= this_week) for w in sorted(weeks)[1:]]
    _, packs = _demo()
    (spec, level), = d.forecast_series([p for p in packs if p.name == "demo"])
    r = forecast_series(spec, periods, {}, level, today).range
    assert r.status == "ok" and r.lower < r.upper, (r.status, r.note)


def test_demo_marts_parse(tmp_path, monkeypatch):
    # ENABLED_SOURCES=demo ENABLED_PACKS=demo, laid out as CI and the image lay it out.
    from data_dashboards.devtools import dbt_workdir

    sources, packs = _demo()
    monkeypatch.setattr(d, "sources", lambda: sources)
    monkeypatch.setattr(d, "packs", lambda: packs)
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    for name in dbt_workdir.SINGLE_SEEDS:
        (seeds / name).write_text("h\n")
    project = dbt_workdir.prepare(tmp_path / "work", ROOT / "pipelines" / "dbt", seeds)
    env = {**os.environ, "ETL_DB_PASSWORD": "parse-only"}
    for command in ("deps", "parse"):
        done = subprocess.run(["dbt", command, "--profiles-dir", ".",
                               "--no-send-anonymous-usage-stats"], cwd=project, env=env,
                              capture_output=True, text=True, timeout=300)
        assert done.returncode == 0, done.stdout[-1500:]
    nodes = json.loads((project / "target" / "manifest.json").read_text())["nodes"].values()
    models = {n["name"]: n for n in nodes if n["resource_type"] == "model"}
    pack = {n for n, m in models.items() if m["package_name"] == "demo_pack"}
    assert pack == MARTS | {"demo_tickets"}
    assert {models[n]["config"]["schema"] for n in MARTS} == {"marts"}
    assert models["demo_tickets"]["config"]["schema"] == "core"
    assert {n["package_name"] for n in nodes} >= {"demo", "demo_pack"}
    assert not {n["package_name"] for n in nodes} & {"github", "hackerone", "reference"}


def test_the_page_tests_pass_as_superset_runs_them(tmp_path):
    packs_file = tmp_path / "packs.json"
    packs_file.write_text(json.dumps({"packs": [
        {"name": "demo", "root": "platform", "title": "Demo", "dashboards": True}]}))
    env = {**os.environ, "PYTHONPATH": str(ROOT / "superset"), "DD_PACKS_FILE": str(packs_file),
           "DD_PLATFORM_PACKS": str(PACKS), "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("UPDATE_GOLDEN", None)
    done = subprocess.run([sys.executable, "-m", "toolkit.run_tests", "demo"], env=env,
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-1000:]
    assert "4 of 4 tests ok for demo" in done.stdout


def test_the_pages_name_no_install():
    for path in (PACKS / "demo").rglob("*.py"):
        text = path.read_text().lower()
        for word in ("app" + "sec", "w" + "iz", "hackerone", "public"):
            assert word not in text, (path.name, word)
