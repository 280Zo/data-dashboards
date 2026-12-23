"""The platform's data pipeline health page (template P5): is the data fresh, do the refreshes
succeed, when did collection stop, did the sources' APIs change. Reads only the platform's own
marts (source_freshness, platform_refresh_history, source_coverage_gaps,
source_collection_daily, source_api_changes_daily), so it works whatever sources and packs are
enabled. Sources are named by their manifest names.

Starts as a draft; the owner publishes. Inside the Superset container:
  python -m toolkit.preview build pipeline_health/data_health   # then check it, then
  python -m toolkit.preview promote pipeline_health/data_health
"""

import json
import re

from toolkit import api, preview
from toolkit.api import axis_col, query, sql_metric
from toolkit.colors import Palette
from toolkit.page import Page

TITLE = "Data pipeline health: freshness, refreshes, gaps and source changes"
SLUG = "pipeline_health"
PREVIEW = True

PALETTE = Palette({
    "Succeeded": "good", "Degraded": "caution", "Failed": "bad", "Cancelled": "unknown",
    "Removed or retyped": "caution", "API warning": "guard", "Other": "unknown",
})
SERIES_LABELS = tuple(PALETTE.labels)

# Numbers allowed in visible text: the freshness thresholds and the gap rule.
ALLOWED = re.compile(r"(?<![\w.-])(8|24|75)(?![\w-]|\.\d)")

ENABLED = ("coalesce(last_error_class, '') NOT IN ('turned_off', 'not_configured') "
           "AND dataset <> 'all'")
STATUS_LABEL = ("CASE status WHEN 'success' THEN 'Succeeded' WHEN 'degraded' THEN 'Degraded' "
                "WHEN 'failure' THEN 'Failed' WHEN 'canceled' THEN 'Cancelled' "
                "ELSE initcap(status) END")

FRESH_SQL = f"""SELECT source, dataset, last_status,
       round(minutes_since_success / 60.0, 1) AS hours_since_success,
       CASE WHEN is_failing THEN 'failing' ELSE '' END AS failing,
       row_number() OVER (ORDER BY is_failing DESC, minutes_since_success DESC NULLS FIRST,
                          source, dataset) AS rk
FROM marts.source_freshness
WHERE {ENABLED}
  AND NOT (last_success_at IS NULL AND last_status = 'running')"""

# A SQL dataset, not the table itself: a preview copies every dataset under a "_preview" name.
RUNS_SQL = f"""SELECT started_at, ended_at, {STATUS_LABEL} AS status_label
FROM marts.platform_refresh_history"""

GAPS_SQL = """SELECT source, gap_start, gap_end, gap_hours, is_ongoing
FROM marts.source_coverage_gaps"""

COLL_SQL = """SELECT source, run_date::timestamp AS run_day,
       coalesce(sum(runs) FILTER (WHERE status = 'failure'), 0) AS failed,
       coalesce(sum(runs) FILTER (WHERE status IN ('success', 'failure')), 0) AS runs
FROM marts.source_collection_daily
GROUP BY 1, 2"""

KIND_LABEL = ("CASE WHEN change_kind IN ('type_removed', 'field_removed', "
              "'field_type_changed') THEN 'Removed or retyped' "
              "WHEN change_kind = 'api_warning' THEN 'API warning' ELSE 'Other' END")
CHG_SQL = f"""SELECT source, dataset, change_date::timestamp AS change_day,
       {KIND_LABEL} AS kind_label, changes
FROM marts.source_api_changes_daily
WHERE change_kind NOT IN ('type_added', 'field_added', 'auto_reduced')"""

REFUSED_SQL = """WITH d AS (
    SELECT generate_series((SELECT min(change_date) FROM marts.source_api_changes_daily),
                           current_date, interval '1 day')::date AS day),
r AS (
    SELECT change_date, sum(changes) AS changes FROM marts.source_api_changes_daily
    WHERE change_kind = 'auto_reduced' GROUP BY change_date)
SELECT d.day::timestamp AS change_day, coalesce(r.changes, 0) AS changes
FROM d LEFT JOIN r ON r.change_date = d.day"""

SUMMARY_SQL = f"""SELECT
    count(*) FILTER (WHERE {ENABLED}) AS datasets,
    count(*) FILTER (WHERE {ENABLED} AND is_failing) AS failing,
    (SELECT {STATUS_LABEL} FROM marts.platform_refresh_history
     ORDER BY started_at DESC LIMIT 1) AS last_refresh
FROM marts.source_freshness"""
SUMMARY = ("<h3>Data pipeline health</h3>"
           "<h1>{{datasets}} enabled datasets; {{failing}} failing now. The last refresh: "
           "{{last_refresh}}.</h1>"
           "<p>Every number on this page comes from the platform's own records of its "
           "collections and refreshes, whatever the sources are.</p>")

# Series names that come from data (python -m toolkit.color_preflight reads them).
COLOR_LABEL_QUERIES = [
    f"SELECT DISTINCT {STATUS_LABEL} FROM marts.platform_refresh_history",
    f"SELECT DISTINCT kind_label FROM ({CHG_SQL}) q",
]


def build():
    api.configure(preview=preview)
    from toolkit.colors import assert_colored

    assert_colored(SERIES_LABELS, PALETTE, TITLE)
    good, caution, bad = (PALETTE.roles[r] for r in ("good", "caution", "bad"))
    p = Page(TITLE, ALLOWED)
    p.dataset("fresh", "pipeline_health_freshness", sql=FRESH_SQL,
              verbose={"source": "Source", "dataset": "Dataset", "last_status": "Last status",
                       "hours_since_success": "Hours since success", "failing": "Failing"})
    p.dataset("runs", "pipeline_health_refresh_runs", sql=RUNS_SQL, dttm=("started_at", "ended_at"),
              verbose={"status_label": "Outcome"})
    p.dataset("gaps", "pipeline_health_collection_gaps", sql=GAPS_SQL,
              dttm=("gap_start", "gap_end"), verbose={"source": "Source", "gap_hours": "Hours"})
    p.dataset("coll", "pipeline_health_collection_runs", sql=COLL_SQL, dttm=("run_day",),
              verbose={"source": "Source", "run_day": "Day"})
    p.dataset("chg", "pipeline_health_api_changes", sql=CHG_SQL, dttm=("change_day",),
              verbose={"kind_label": "Change", "change_day": "Day"})
    p.dataset("refused", "pipeline_health_refused_queries", sql=REFUSED_SQL,
              dttm=("change_day",), verbose={"change_day": "Day", "changes": "Refused queries"})
    p.story("summary", "Data pipeline health", SUMMARY, "band", SUMMARY_SQL, SLUG)

    cols = ["source", "dataset", "last_status", "hours_since_success", "failing"]
    p.chart("fresh", "Enabled datasets, hours since last success (under 8 h, 8 to 24 h, over "
            "24 h)", "table", "fresh",
            {"query_mode": "raw", "all_columns": cols,
             "order_by_cols": [json.dumps(["rk", True])], "adhoc_filters": [],
             "row_limit": 500, "time_range": "No filter", "include_search": False,
             "server_pagination": False, "show_cell_bars": False,
             "column_config": {"hours_since_success": {"d3NumberFormat": ",.1f"}},
             "conditional_formatting": [
                 {"column": "hours_since_success", "operator": ">", "targetValue": 24,
                  "colorScheme": bad, "useGradient": False},
                 {"column": "hours_since_success", "operator": "≤ x ≤",
                  "targetValueLeft": 8, "targetValueRight": 24, "colorScheme": caution,
                  "useGradient": False},
                 {"column": "hours_since_success", "operator": "<", "targetValue": 8,
                  "colorScheme": good, "useGradient": False}]},
            [query(cols, None, [], [["rk", True]], 500)],
            "Source: marts.source_freshness. Every enabled dataset, worst first: failing ones, "
            "then the longest since their last success. Denominator: all enabled datasets.")

    m_runs = sql_metric("Runs", "COUNT(*)")
    p.chart("runs_daily", "Platform refresh runs per day, by outcome", "echarts_timeseries_bar",
            "runs",
            {"x_axis": "started_at", "time_grain_sqla": "P1D", "metrics": [m_runs],
             "groupby": ["status_label"], "adhoc_filters": [], "time_range": "No filter",
             "stack": "Stack", "row_limit": 10000, "y_axis_format": ",d",
             "x_axis_time_format": "%d %b", "show_legend": True, "legendOrientation": "top",
             "legendType": "plain", "rich_tooltip": True},
            [query([axis_col("started_at", "P1D"), "status_label"], [m_runs], [], [], 10000)],
            "Source: marts.platform_refresh_history. Refresh runs per day by outcome: "
            "succeeded, degraded (a source failed, the rest finished), failed, cancelled. "
            "Denominator: all runs that day.")

    p.chart("gaps", "Collection gaps per source: stretches with no data collected", "gantt_chart",
            "gaps",
            {"start_time": "gap_start", "end_time": "gap_end", "y_axis": "source",
             "series": [], "tooltip_columns": ["gap_hours"], "tooltip_metrics": [],
             "order_by_cols": [], "adhoc_filters": [], "time_range": "No filter",
             "row_limit": 10000, "zoomable": True, "y_axis_title": "Source",
             "y_axis_title_margin": 110, "y_axis_title_position": "Left"},
            [query(["gap_start", "gap_end", "source", "gap_hours"], [], [], [], 10000)],
            "Source: marts.source_coverage_gaps. Each bar is a stretch of 75 minutes or more "
            "with no successful collection for that source; the hover gives its hours. "
            "Denominator: none, a timeline.")

    m_failed = sql_metric("Failed runs", "SUM(failed)")
    p.chart("coll", "Collection runs that failed, per day and source", "echarts_timeseries_bar",
            "coll",
            {"x_axis": "run_day", "time_grain_sqla": "P1D", "metrics": [m_failed],
             "groupby": ["source"], "adhoc_filters": [], "time_range": "No filter",
             "stack": "Stack", "row_limit": 10000, "y_axis_format": ",d",
             "x_axis_time_format": "%d %b", "show_legend": True, "legendOrientation": "top",
             "legendType": "plain", "rich_tooltip": True, "sort_series_type": "sum",
             "sort_series_ascending": False},
            [query([axis_col("run_day", "P1D"), "source"], [m_failed], [], [], 10000)],
            "Source: marts.source_collection_daily. Collection runs that failed, per day and "
            "source; runs a source skips on purpose are left out. Denominator: that source's "
            "runs that day.")

    m_chg = sql_metric("Changes", "SUM(changes)")
    p.chart("chg", "API removals and retypes per day", "echarts_timeseries_bar", "chg",
            {"x_axis": "change_day", "time_grain_sqla": "P1D", "metrics": [m_chg],
             "groupby": ["kind_label"], "adhoc_filters": [], "time_range": "No filter",
             "stack": "Stack", "row_limit": 10000, "y_axis_format": ",d",
             "x_axis_time_format": "%d %b", "show_legend": True, "legendOrientation": "top",
             "legendType": "plain", "rich_tooltip": True, "sort_series_type": "name",
             "sort_series_ascending": True},
            [query([axis_col("change_day", "P1D"), "kind_label"], [m_chg], [], [], 10000)],
            "Source: marts.source_api_changes_daily. Types or fields a source's API removed or "
            "retyped since the previous collection, per day; additions are left out. "
            "Denominator: none, a count of changes.")
    m_ref = sql_metric("Refused queries", "SUM(changes)")
    p.chart("refused", "Queries a source refused per day", "echarts_timeseries_bar", "refused",
            {"x_axis": "change_day", "time_grain_sqla": "P1D", "metrics": [m_ref],
             "groupby": [], "adhoc_filters": [], "time_range": "No filter",
             "row_limit": 10000, "y_axis_format": ",d", "x_axis_time_format": "%d %b",
             "show_legend": False, "show_value": False, "rich_tooltip": True},
            [query([axis_col("change_day", "P1D")], [m_ref], [], [], 10000)],
            "Source: marts.source_api_changes_daily. Each time a source refused a query and "
            "the collector asked for less. Denominator: none, a count of events.")

    rows = [[("summary", 12, None)], [("fresh", 12, 70)], [("runs_daily", 12, 56)],
            [("gaps", 12, 40)], [("coll", 12, 50)], [("chg", 8, 50), ("refused", 4, 50)]]
    p.finish(rows, PALETTE.colors_for(SERIES_LABELS))
    return 0
