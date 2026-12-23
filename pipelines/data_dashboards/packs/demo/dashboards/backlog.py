"""The demo pack's backlog page (template P7): how many tickets are open, how old they are, and
in which team. Reads the demo pack's marts only. Inside the Superset container:
  python -m toolkit.preview build demo/backlog   # then check it, then
  python -m toolkit.preview promote demo/backlog
"""

import json
import re

from toolkit import api, preview
from toolkit.api import axis_col, query, sql_metric
from toolkit.page import Page

from .palette import AGE_BANDS, AGE_QUERY, PALETTE, TEAM_QUERY, TEAMS

TITLE = "Support backlog: how many tickets are open, how old they are, and in which team"
SLUG = "demo_backlog"
PREVIEW = True
SERIES_LABELS = (*TEAMS, *AGE_BANDS)
COLOR_LABEL_QUERIES = [TEAM_QUERY, AGE_QUERY]
ALLOWED = re.compile(r"(?!)")

DAILY_SQL = """SELECT day, team_name, open_at_end
FROM marts.demo_ticket_backlog_daily"""
AGE_SQL = """SELECT ticket_id, team_name, priority, category, opened_at, age_days, age_band,
       age_order
FROM marts.demo_ticket_age"""
SUMMARY_SQL = """SELECT count(*) AS open_now,
       count(*) FILTER (WHERE age_order = 4) AS over_week,
       coalesce(round(max(age_days)), 0) AS oldest_days
FROM marts.demo_ticket_age"""
SUMMARY = ("<h3>Support backlog</h3>"
           "<h1>{{open_now}} tickets open; {{over_week}} of them for over a week.</h1>"
           "<p>The oldest has waited {{oldest_days}} days. A reopened ticket counts as open "
           "until it is resolved again.</p>")


def build():
    api.configure(preview=preview)
    from toolkit.colors import assert_colored

    assert_colored(SERIES_LABELS, PALETTE, TITLE)
    p = Page(TITLE, ALLOWED)
    p.dataset("daily", "demo_backlog_daily", sql=DAILY_SQL, dttm=("day",),
              verbose={"team_name": "Team", "day": "Day", "open_at_end": "Open"})
    p.dataset("age", "demo_backlog_age", sql=AGE_SQL, dttm=("opened_at",),
              verbose={"ticket_id": "Ticket", "team_name": "Team", "priority": "Priority",
                       "category": "Category", "opened_at": "Opened", "age_days": "Age (days)",
                       "age_band": "Age"})
    p.story("summary", "Support backlog", SUMMARY, "band", SUMMARY_SQL, SLUG)

    m_open = sql_metric("Open", "SUM(open_at_end)")
    p.chart("open", "Tickets open at the end of each day, by team", "echarts_timeseries_line",
            "daily",
            {"x_axis": "day", "time_grain_sqla": "P1D", "metrics": [m_open],
             "groupby": ["team_name"], "adhoc_filters": [], "time_range": "No filter",
             "row_limit": 10000, "y_axis_format": ",d", "x_axis_time_format": "%d %b %Y",
             "show_legend": True, "legendOrientation": "top", "legendType": "plain",
             "rich_tooltip": True, "markerEnabled": False},
            [query([axis_col("day", "P1D"), "team_name"], [m_open], [], [], 10000)],
            "Source: marts.demo_ticket_backlog_daily (made-up data). Tickets opened and not yet "
            "resolved for good at the end of each day, per team. Denominator: none, a count.")

    m_count = sql_metric("Open tickets", "COUNT(*)")
    p.chart("ages", "Open tickets by team and age", "echarts_timeseries_bar", "age",
            {"x_axis": "team_name", "metrics": [m_count], "groupby": ["age_band"],
             "adhoc_filters": [], "time_range": "No filter", "stack": "Stack",
             "row_limit": 1000, "y_axis_format": ",d", "show_legend": True,
             "legendOrientation": "top", "legendType": "plain", "rich_tooltip": True,
             "x_axis_sort_asc": True},
            [query(["team_name", "age_band"], [m_count], [], [], 1000)],
            "Source: marts.demo_ticket_age (made-up data). Tickets open at the start of today, "
            "per team, split by how long they have waited. Denominator: open tickets.")

    cols = ["ticket_id", "team_name", "priority", "category", "age_days"]
    p.chart("oldest", "The oldest open tickets", "table", "age",
            {"query_mode": "raw", "all_columns": cols,
             "order_by_cols": [json.dumps(["age_days", False])], "adhoc_filters": [],
             "row_limit": 50, "time_range": "No filter", "include_search": False,
             "server_pagination": False, "show_cell_bars": False,
             "column_config": {"age_days": {"d3NumberFormat": ",.1f"}}},
            [query(cols, None, [], [["age_days", False]], 50)],
            "Source: marts.demo_ticket_age (made-up data). The open tickets that have waited "
            "longest, oldest first. Denominator: none, a list.")

    rows = [[("summary", 12, None)], [("open", 12, 50)], [("ages", 6, 50), ("oldest", 6, 50)]]
    p.finish(rows, PALETTE.colors_for(SERIES_LABELS))
    return 0
