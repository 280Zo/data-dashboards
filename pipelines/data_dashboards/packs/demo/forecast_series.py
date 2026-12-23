"""The demo pack's forecast series (pack.toml: forecast_series = "forecast_series:SERIES"): new
tickets per week, forecast as a count with a 90% range and checked against the weeks already
past. The engine (data_dashboards.forecast) writes marts.forecast_ranges, forecast_backtests
and forecast_readiness; the forecast page reads them."""

from data_dashboards.forecast.series import SeriesSpec

INTERVAL_LEVEL = 0.90

SERIES: list[SeriesSpec] = [
    # The last 8 whole weeks set the range; 6 past weeks are needed before it's backtested.
    SeriesSpec("demo_new_tickets", "week", "count", """
        select period_start, value, trials, is_partial
        from marts.demo_forecast_inputs_weekly
        where series_id = 'demo_new_tickets'
        order by period_start""", 8, 6),
]
