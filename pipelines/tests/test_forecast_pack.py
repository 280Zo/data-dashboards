"""Forecast series come from packs (template plan, Task 4.2): the engine (data_dashboards.forecast)
knows no series; each enabled pack's forecast_series module lists its own."""

from contextlib import contextmanager
from pathlib import Path

import dagster as dg


def test_the_engine_names_no_series():
    from data_dashboards.forecast import series

    assert not hasattr(series, "SERIES") and not hasattr(series, "_inputs")
    for path in (Path(series.__file__).parent).glob("*.py"):
        text = path.read_text()
        for word in ("h1_", "kev_", "w" + "iz_", "exploit_prioritized"):
            assert word not in text, (path.name, word)


def test_the_platform_packs_forecast_only_the_demo():
    from data_dashboards import discovery as d

    sources = d.load_sources([d.PLATFORM_ROOT], None)
    series = d.forecast_series(d.load_packs([d.PLATFORM_PACK_ROOT], None, sources))
    assert [s.series_id for s, _ in series] == ["demo_new_tickets"]
    assert d.forecast_series(d.load_packs([d.PLATFORM_PACK_ROOT], [], sources)) == []


def test_forecasts_with_no_packs_writes_nothing(monkeypatch):
    from data_dashboards import definitions as mod

    touched = []

    @contextmanager
    def fake_warehouse():
        touched.append("warehouse")
        yield None

    monkeypatch.setattr(mod, "warehouse", fake_warehouse)
    monkeypatch.setattr(mod, "forecast_specs", lambda: [])
    result = mod.forecasts(dg.build_asset_context())
    assert touched == []
    assert result.metadata["status"].data == {} and result.metadata["failed"] == ""
