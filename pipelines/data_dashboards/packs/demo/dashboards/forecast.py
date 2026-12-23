"""The demo pack's forecast page (template P7): how many new tickets to expect next week, and
how often the range made a week before held. Reads the demo pack's weekly history and the
platform's forecast results (marts.forecast_*, series demo_new_tickets). Inside Superset:
  python -m toolkit.preview build demo/forecast   # then check it, then
  python -m toolkit.preview promote demo/forecast
"""

import json
import re

from toolkit import api, preview
from toolkit.api import axis_col, query, simple_filter, sql_metric
from toolkit.page import Page

from .palette import PALETTE

TITLE = "Support demand: how many new tickets to expect next week"
SLUG = "demo_forecast"
PREVIEW = True
SERIES_LABELS = ("New tickets",)
COLOR_LABEL_QUERIES = []
ALLOWED = re.compile(r"(?!)")
SERIES = "demo_new_tickets"

HISTORY_SQL = f"""SELECT period_start::timestamp AS week_start, value AS new_tickets, is_partial
FROM marts.demo_forecast_inputs_weekly
WHERE series_id = '{SERIES}'"""
BACKTEST_SQL = f"""SELECT target_period::timestamp AS week_start, actual, lower, upper,
       CASE WHEN inside THEN 'yes' ELSE 'no' END AS inside
FROM marts.forecast_backtests
WHERE series_id = '{SERIES}'"""
# One row even before the first forecast is made.
SUMMARY_SQL = f"""SELECT
    coalesce(max(r.status), 'not made yet') AS status,
    coalesce(max(r.note), 'the first refresh makes it') AS note,
    max(round(r.lower))::int AS lower,
    max(round(r.upper))::int AS upper,
    to_char(max(r.target_period), 'DD Mon YYYY') AS target_week,
    max(r.backtest_inside) AS inside,
    max(r.backtest_origins) AS origins,
    (SELECT value FROM marts.demo_forecast_inputs_weekly
     WHERE series_id = '{SERIES}' AND NOT is_partial
     ORDER BY period_start DESC LIMIT 1) AS last_week
FROM (SELECT 1) one
LEFT JOIN marts.forecast_ranges r ON r.series_id = '{SERIES}'"""
# Without a range (none made yet, or one that failed its backtest) the band says why.
SUMMARY = ("<h3>Next week's new tickets</h3>"
           "{{#if upper}}<h1>Between {{lower}} and {{upper}} new tickets in the week of "
           "{{target_week}}.</h1>"
           "<p>The last whole week had {{last_week}}. The range is meant to hold nine weeks in "
           "ten; made a week ahead, it held {{inside}} of the last {{origins}} weeks it was "
           "checked against.</p>"
           "{{else}}<h1>No range for next week yet.</h1>"
           "<p>Forecast status: {{status}} ({{note}}). The last whole week had "
           "{{last_week}}.</p>{{/if}}")


def build():
    api.configure(preview=preview)
    from toolkit.colors import assert_colored

    assert_colored(SERIES_LABELS, PALETTE, TITLE)
    p = Page(TITLE, ALLOWED)
    p.dataset("history", "demo_forecast_history", sql=HISTORY_SQL, dttm=("week_start",),
              verbose={"week_start": "Week", "new_tickets": "New tickets"})
    p.dataset("backtest", "demo_forecast_backtest", sql=BACKTEST_SQL, dttm=("week_start",),
              verbose={"week_start": "Week", "actual": "Came in", "lower": "Range from",
                       "upper": "Range to", "inside": "Inside the range"})
    p.story("summary", "Next week's new tickets", SUMMARY, "band", SUMMARY_SQL, SLUG)

    whole = [simple_filter("is_partial", "IS FALSE")]
    m_new = sql_metric("New tickets", "SUM(new_tickets)")
    p.chart("history", "New tickets per whole week", "echarts_timeseries_line", "history",
            {"x_axis": "week_start", "time_grain_sqla": "P1W", "metrics": [m_new],
             "groupby": [], "adhoc_filters": whole, "time_range": "No filter",
             "row_limit": 10000, "y_axis_format": ",d", "x_axis_time_format": "%d %b %Y",
             "show_legend": False, "rich_tooltip": True, "markerEnabled": True,
             "markerSize": 4},
            [query([axis_col("week_start", "P1W")], [m_new], whole, [], 10000)],
            "Source: marts.demo_forecast_inputs_weekly (made-up data). New tickets per week "
            "(weeks start on Monday); the current week is left out until it ends. Denominator: "
            "none, a count.")

    cols = ["week_start", "actual", "lower", "upper", "inside"]
    p.chart("backtest", "Past weeks: the range made the week before, and what came in", "table",
            "backtest",
            {"query_mode": "raw", "all_columns": cols,
             "order_by_cols": [json.dumps(["week_start", False])], "adhoc_filters": [],
             "row_limit": 100, "time_range": "No filter", "include_search": False,
             "server_pagination": False, "show_cell_bars": False},
            [query(cols, None, [], [["week_start", False]], 100)],
            "Source: marts.forecast_backtests, series demo_new_tickets. For each past week, the "
            "range the forecast gave from the weeks before it, the count that came in, and "
            "whether it fell inside. Denominator: the weeks listed.")

    rows = [[("summary", 12, None)], [("history", 12, 50)], [("backtest", 12, 50)]]
    p.finish(rows, PALETTE.colors_for(SERIES_LABELS))
    return 0
