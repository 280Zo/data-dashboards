"""The demo pack's overview page (template P7): how much comes in, how fast it's resolved, how
customers rate it. Reads the demo pack's marts only. Inside the Superset container:
  python -m toolkit.preview build demo/overview   # then check it, then
  python -m toolkit.preview promote demo/overview
"""

import re

from toolkit import api, preview
from toolkit.api import axis_col, query, simple_filter, sql_metric
from toolkit.page import Page

from .palette import PALETTE, TEAM_QUERY, TEAMS

TITLE = "Support desk: how much comes in, how fast it is resolved, and how customers rate it"
SLUG = "demo_overview"
PREVIEW = True
SERIES_LABELS = (*TEAMS, "Within target", "Satisfied")
COLOR_LABEL_QUERIES = [TEAM_QUERY]
# No number is typed into a title or the band's text; every number there comes from data.
ALLOWED = re.compile(r"(?!)")

DAILY_SQL = """SELECT day, team_name, opened, resolved, open_at_end
FROM marts.demo_ticket_backlog_daily"""
WEEKLY_SQL = """SELECT week_start, team_name, responses, satisfied, resolved, within_target
FROM marts.demo_csat_weekly
WHERE NOT is_partial_week"""
SUMMARY_SQL = """WITH w AS (
    SELECT * FROM marts.demo_csat_weekly
    WHERE NOT is_partial_week
      AND week_start >= (SELECT max(week_start) FROM marts.demo_csat_weekly
                         WHERE NOT is_partial_week) - interval '3 weeks')
SELECT
    (SELECT count(*) FROM marts.demo_ticket_age) AS open_now,
    (SELECT coalesce(sum(opened), 0) FROM marts.demo_ticket_backlog_daily
     WHERE day > (SELECT max(day) FROM marts.demo_ticket_backlog_daily) - interval '7 days')
        AS opened_week,
    (SELECT round(100.0 * sum(within_target) / nullif(sum(resolved), 0)) FROM w) AS within_pct,
    (SELECT round(100.0 * sum(satisfied) / nullif(sum(responses), 0)) FROM w) AS satisfied_pct"""
SUMMARY = ("<h3>Support desk</h3>"
           "<h1>{{open_now}} tickets open now; {{opened_week}} came in over the last seven "
           "days.</h1>"
           "<p>Over the last four whole weeks, {{within_pct}}% of resolved tickets were resolved "
           "within their team's target, and {{satisfied_pct}}% of survey answers scored four or "
           "five. Every number on these pages is made up by the demo source.</p>")


def build():
    api.configure(preview=preview)
    from toolkit.colors import assert_colored

    assert_colored(SERIES_LABELS, PALETTE, TITLE)
    p = Page(TITLE, ALLOWED)
    p.dataset("daily", "demo_overview_daily", sql=DAILY_SQL, dttm=("day",),
              verbose={"team_name": "Team", "day": "Day"})
    p.dataset("weekly", "demo_overview_weekly", sql=WEEKLY_SQL, dttm=("week_start",),
              verbose={"team_name": "Team", "week_start": "Week"})
    p.story("summary", "Support desk", SUMMARY, "band", SUMMARY_SQL, SLUG)

    m_new = sql_metric("New tickets", "SUM(opened)")
    p.chart("new", "New tickets per week, by team", "echarts_timeseries_bar", "daily",
            {"x_axis": "day", "time_grain_sqla": "P1W", "metrics": [m_new],
             "groupby": ["team_name"], "adhoc_filters": [], "time_range": "No filter",
             "stack": "Stack", "row_limit": 10000, "y_axis_format": ",d",
             "x_axis_time_format": "%d %b %Y", "show_legend": True, "legendOrientation": "top",
             "legendType": "plain", "rich_tooltip": True},
            [query([axis_col("day", "P1W"), "team_name"], [m_new], [], [], 10000)],
            "Source: marts.demo_ticket_backlog_daily (made-up data). Tickets opened per week "
            "(weeks start on Monday), stacked by team. Denominator: none, a count.")

    m_target = sql_metric("Within target", "SUM(within_target) * 1.0 / NULLIF(SUM(resolved), 0)")
    p.chart("target", "Share of resolved tickets resolved within their team's target, per week",
            "echarts_timeseries_line", "weekly",
            {"x_axis": "week_start", "time_grain_sqla": "P1W", "metrics": [m_target],
             "groupby": [], "adhoc_filters": [], "time_range": "No filter",
             "row_limit": 10000, "y_axis_format": ".0%", "y_axis_bounds": [0, 1],
             "x_axis_time_format": "%d %b %Y", "show_legend": False, "rich_tooltip": True,
             "markerEnabled": False},
            [query([axis_col("week_start", "P1W")], [m_target], [], [], 10000)],
            "Source: marts.demo_csat_weekly (made-up data). Of the tickets resolved for good "
            "each whole week, the share resolved within their team's target hours. "
            "Denominator: tickets resolved that week.")

    m_sat = sql_metric("Satisfied", "SUM(satisfied) * 1.0 / NULLIF(SUM(responses), 0)")
    p.chart("csat", "Share of survey answers scoring four or five, per week",
            "echarts_timeseries_line", "weekly",
            {"x_axis": "week_start", "time_grain_sqla": "P1W", "metrics": [m_sat],
             "groupby": [], "adhoc_filters": [simple_filter("responses", ">", 0)],
             "time_range": "No filter", "row_limit": 10000, "y_axis_format": ".0%",
             "y_axis_bounds": [0, 1], "x_axis_time_format": "%d %b %Y", "show_legend": False,
             "rich_tooltip": True, "markerEnabled": False},
            [query([axis_col("week_start", "P1W")], [m_sat],
                   [simple_filter("responses", ">", 0)], [], 10000)],
            "Source: marts.demo_csat_weekly (made-up data). Survey answers each whole week "
            "that scored four or five out of five. Denominator: answers that week.")

    rows = [[("summary", 12, None)], [("new", 12, 50)], [("target", 6, 50), ("csat", 6, 50)]]
    p.finish(rows, PALETTE.colors_for(SERIES_LABELS))
    return 0
