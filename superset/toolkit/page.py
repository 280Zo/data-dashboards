"""The dashboard toolkit's page builder (template P5): a Page creates (or finds) a dashboard by
title, upserts its datasets and charts through Superset's REST API as the dashboard builder,
lays them out in rows, writes the page CSS (heading bands, receipt rows), deletes charts the
layout no longer uses, verifies every chart returns data, keeps the published state (a new
dashboard starts as a draft; the owner publishes), and warms the data cache.

Public API: Page and PAGE_CACHE_SECONDS. The install's values come from toolkit.api.configure().
"""

import json
import re
import sys
import urllib.parse

from toolkit import api as _api
from toolkit.api import *  # noqa: F401,F403


# The install's values, kept current by configure().
_api._CONFIGURED.append(sys.modules[__name__])
for _key in (*_api.CONFIG_KEYS, "_RENAMED"):
    globals()[_key] = getattr(_api, _key)

__all__ = ["Page", "PAGE_CACHE_SECONDS"]


PAGE_CACHE_SECONDS = DATASET_CACHE_SECONDS


class Page:
    def __init__(self, title, allowed_numbers):
        # Preview mode: a separate unpublished copy, " (preview)" on its title, chart and
        # dataset names (new pages only; an old page's title exits here)
        preview.activate(title)
        self.live_title = title
        self.title = preview.title(title)
        self.preview_slug = preview.active_slug() if preview.enabled() else None
        self.allowed = allowed_numbers
        self.api = Api()
        dbs = [d for d in self.api.find("database", "database_name", DB_NAME)
               if d["database_name"] == DB_NAME]
        if not dbs:
            sys.exit(f"database '{DB_NAME}' not found")
        self.db_id = dbs[0]["id"]
        # under its title or its old one (the rename keeps the id); finish() saves the title
        found = find_dashboard(self.api, self.title)
        if found:
            self.dash_id = found[0]["id"]
            print(f"dashboard {self.dash_id} (found)")
        else:
            self.dash_id = self.api.call("POST", "/api/v1/dashboard/", json={
                "dashboard_title": self.title, "published": False})["id"]
            print(f"dashboard {self.dash_id} (created, draft)")
        self.ds, self.charts, self.verify = {}, {}, {}
        self.text_ids, self.text_style, self.text_h, self.sentences = [], {}, {}, {}
        boot = self.api.web_session().get(f"{BASE}/superset/welcome/", timeout=60).text
        self.brand = {"color_scheme": "brand" if ('"brand"' in boot or "&#34;brand&#34;" in boot)
                      else SCHEME}

    # -------------------------------------------------------------- data
    def dataset(self, key, name, sql=None, dttm=(), verbose=None, calculated=None):
        self.ds[key] = upsert_dataset(self.api, self.db_id, name, sql=sql, dttm=dttm,
                                      verbose=verbose, calculated=calculated)
        self.api.call("PUT", f"/api/v1/dataset/{self.ds[key]}",
                      json={"cache_timeout": PAGE_CACHE_SECONDS})
        return self.ds[key]

    def rows_of(self, ds_key, columns, metrics=None, filters=(), limit=10000):
        qc = {"datasource": {"id": self.ds[ds_key], "type": "table"}, "result_format": "json",
              "result_type": "full",
              "queries": [query(columns, metrics, list(filters), [], limit)]}
        return self.api.call("POST", "/api/v1/chart/data", json=qc)["result"][0]["data"] or []

    # -------------------------------------------------------------- charts
    def chart(self, key, name, viz, ds_key, params, queries, desc):
        if viz in LEGACY_VIZ:
            sys.exit(f"{key}: {viz} is a legacy chart type; the viewer login can't load it")
        cid, qc = upsert_chart(self.api, name, viz, self.ds[ds_key], params, queries, desc,
                               self.dash_id)
        self.charts[key] = {"id": cid, "name": name, "viz": viz}
        self.verify[key] = {"qc": qc, "params": params}
        return cid

    def story(self, key, title, body, style, sql, slug):
        """A Handlebars band or receipt row on its own small read-only dataset."""
        self.dataset(f"story_{key}", f"{slug}_story_{key}", sql=sql)
        # a band with no live number still needs one column to query (SQL "SELECT 1 AS one")
        cols = template_columns(body) or ["one"]
        # links to other published dashboards (@@DASH:<title>@@) get their ids now
        if "@@DASH:" in body and not hasattr(self, "_dash_ids"):
            self._dash_ids = {t: i for i, t in published_dashboards(self.api)}
        linked = resolve_dash_links(body, getattr(self, "_dash_ids", {}))
        self.chart(key, title, "handlebars", f"story_{key}",
                   {"query_mode": "raw", "all_columns": cols, "row_limit": 1,
                    "adhoc_filters": [], "time_range": "No filter",
                    "handlebarsTemplate": "{{#each data}}" + linked + "{{/each}}",
                    "styleTemplate": "", "order_by_cols": []},
                   [query(cols, None, [], [], 1)],
                   f"Source: the marts schema, read when the page loads (dataset "
                   f"{slug}_story_{key}). Each number names its denominator in the text.")
        row = (self.rows_of(f"story_{key}", cols, None, (), 1) or [{}])[0]
        self.verify[key]["row"] = row
        cid = self.charts[key]["id"]
        self.text_ids.append(cid)
        self.text_style[cid] = style
        self.sentences[key] = body
        # sized for about 1,100 px of text width (a narrow window), so a sentence or a
        # receipt with its denominator never clips; wider windows get a little space
        self.text_h[key] = text_height(body, row, style, text_px=1100)

    def box(self, key, title, ds_key, metric, unit_col, group_col, filters, desc,
            time_range="No filter", ticks="flat"):
        self.chart(key, title, "box_plot", ds_key,
                   {"columns": [unit_col], "groupby": [group_col], "metrics": [metric],
                    "adhoc_filters": filters, "row_limit": 100000,
                    "whiskerOptions": "5/95 percentiles", "number_format": ",d",
                    "time_range": time_range, "x_ticks_layout": ticks,
                    "show_legend": False, **self.brand},
                   [query([group_col, unit_col], [metric], filters, [], 100000,
                          post_processing=[{"operation": "boxplot", "options": {
                              "groupby": [group_col], "metrics": [metric["label"]],
                              "whisker_type": "percentile", "percentiles": [5, 95]}}],
                          time_range=time_range)],
                   desc)

    # -------------------------------------------------------------- layout and save
    def finish(self, rows, label_colors, extra_css="", filters=()):
        """Lay out, check and save the page. `filters`: native filter dicts with their
        chartsInScope (only charts whose dataset has the filter's column); each is scoped to
        exactly those charts, and they get the dark left edge. Without filters (dashboards 5
        and 6) the saved page is as before: no filters, the empty bar hidden."""
        pos = {"DASHBOARD_VERSION_KEY": "v2",
               "ROOT_ID": {"type": "ROOT", "id": "ROOT_ID", "children": ["GRID_ID"]},
               "GRID_ID": {"type": "GRID", "id": "GRID_ID", "children": [],
                           "parents": ["ROOT_ID"]},
               "HEADER_ID": {"id": "HEADER_ID", "type": "HEADER",
                             "meta": {"text": self.title}}}
        for items in rows:
            items = [i for i in items if i[0] in self.charts]
            if not items:
                continue
            rid = f"ROW-{len(pos['GRID_ID']['children'])}"
            parents = ["ROOT_ID", "GRID_ID"]
            pos[rid] = {"type": "ROW", "id": rid, "children": [], "parents": parents,
                        "meta": {"background": "BACKGROUND_TRANSPARENT"}}
            pos["GRID_ID"]["children"].append(rid)
            for ref, width, height in items:
                c = self.charts[ref]
                height = self.text_h.get(ref, height) if height is None else height
                eid = f"CHART-{ref}"
                pos[eid] = {"type": "CHART", "id": eid, "children": [],
                            "parents": parents + [rid],
                            "meta": {"chartId": c["id"], "width": width, "height": height,
                                     "sliceName": c["name"]}}
                pos[rid]["children"].append(eid)
        placed = {c["meta"]["chartId"] for c in pos.values()
                  if isinstance(c, dict) and c.get("type") == "CHART"}
        filters = [dict(f, scope={"rootPath": ["ROOT_ID"],
                                  "excluded": sorted(placed - set(f["chartsInScope"]))})
                   for f in filters]

        # No count typed into a title or text; no dashes; never "production".
        def visible(t):
            return re.sub(r"<[^>]+>", " ", t)
        texts = ([c["name"] for c in self.charts.values()]
                 + [re.sub(r"\{\{[^}]*\}\}", "", visible(b)) for b in self.sentences.values()])
        stale = [t for t in texts if re.search(r"\d", self.allowed.sub("", t))]
        if stale:
            sys.exit(f"hard-coded numbers in titles or text: {stale}")
        if [t for t in texts if "—" in t or "–" in t]:
            sys.exit("dashes in visible text")
        if any("production" in t.lower() for t in texts):
            sys.exit("say 'cloud environment', never 'production'")

        def sel(cids, suffix=""):
            return ", ".join(f".dashboard-chart-id-{i}{suffix}" for i in cids)
        bands = [i for i in self.text_ids if self.text_style[i] in ("band", "small")]
        small = [i for i in self.text_ids if self.text_style[i] == "small"]
        grids = [i for i in self.text_ids if self.text_style[i] == "grid"]
        css = f"""
/* quiet frames */
.dashboard-component-chart-holder, .grid-row {{ box-shadow: none !important; border: none !important; }}
.dashboard {{ color: {INK}; }}
.header-title, .header-title span {{ font-size: 15px !important; font-weight: 600; color: {INK}; }}
/* text charts: no title bar, no inner scrollbars */
{sel(self.text_ids, ' [data-test="slice-header"]')} {{ display: none !important; }}
{sel(self.text_ids, ' *')} {{ overflow: hidden !important; }}
/* section heading bands */
{sel(bands)} {{ background: {PALE_BLUE} !important; padding: 16px 20px !important; }}
{sel(bands, ' h3')} {{ font-size: 13px; font-weight: 600; color: {SLATE}; margin: 0 0 6px 0; }}
{sel(bands, ' h1')} {{ font-size: 30px; font-weight: 600; line-height: 1.25; color: {INK}; margin: 0 0 10px 0; }}
{sel(bands, ' p')} {{ font-size: 15px; line-height: 1.5; color: {SLATE}; margin: 0 0 6px 0; }}
{band_em_css(sel, bands)}{definitions_css(sel, bands)}
{sel(small, ' h1')} {{ font-size: 22px; }}
/* receipt rows: columns, 44 px numbers, 14 px labels; em marks a missed target */
{sel(grids)} {{ padding: 8px 0 !important; background: transparent !important; }}
{sel(grids, ' table')} {{ width: 100%; border-collapse: collapse; table-layout: fixed; }}
{sel(grids, ' td')} {{ vertical-align: top; padding: 0 24px 0 0; border: none; }}
{sel(grids, ' h1')} {{ font-size: 32px; font-weight: 600; line-height: 1.1; color: {INK}; margin: 0 0 6px 0; white-space: nowrap; }}
{sel(grids, ' h1 em')} {{ color: {RED}; font-style: normal; }}
{sel(grids, ' p')} {{ font-size: 14px; line-height: 1.4; color: {SLATE}; margin: 0; }}
/* no filters on this page: hide the empty horizontal filter bar ("No filters are currently
   added", Apply, Clear All) and keep its horizontal layout, which fixed the half-width charts */
[data-test="filter-bar"]:has([data-test="horizontal-filterbar-empty"]) {{ display: none !important; }}
""" + extra_css
        if filters:
            css += sidebar_border_css(filters)

        # no link bar: readers use Superset's Dashboards tab
        prev = self.api.call("GET", f"/api/v1/dashboard/{self.dash_id}")["result"]
        meta = {
            "color_scheme": "", "label_colors": label_colors, "shared_label_colors": [],
            "map_label_colors": dict(label_colors), "color_scheme_domain": [],
            "refresh_frequency": 0, "timed_refresh_immune_slices": [], "expanded_slices": {},
            "default_filters": "{}", "cross_filters_enabled": False,
            "native_filter_configuration": list(filters),
            # without filters: a horizontal (empty) filter bar instead of the vertical panel,
            # whose width change while the page loads left the first charts drawn at half
            # width (browser check 2026-12-12); with filters, the sidebar
            "filter_bar_orientation": "VERTICAL" if filters else "HORIZONTAL",
            "global_chart_configuration": {
                "scope": {"rootPath": ["ROOT_ID"], "excluded": list(placed)},
                "chartsInScope": []},
            "chart_configuration": {}, "positions": pos,
        }
        body = {
            # keep the published state; the owner publishes. A preview is never published.
            "dashboard_title": self.title,
            "published": False if preview.enabled() else bool(prev.get("published")),
            "css": css, "position_json": json.dumps(pos), "json_metadata": json.dumps(meta)}
        if self.preview_slug:
            # the slug carries the code fingerprint promote checks
            body["slug"] = self.preview_slug
        self.api.call("PUT", f"/api/v1/dashboard/{self.dash_id}", json=body)
        print(f"dashboard {self.dash_id} updated: {len(placed)} charts on one page, "
              f"{'published' if body['published'] else 'draft'}; heights {self.text_h}")

        # charts this layout no longer uses (attached, or owned on this page's datasets)
        keep = {c["id"] for c in self.charts.values()}
        attached = self.api.call("GET", f"/api/v1/dashboard/{self.dash_id}/charts")["result"]
        me = self.api.call("GET", "/api/v1/me/")["result"]["id"]
        q = (f"(columns:!(id,slice_name,datasource_id),filters:!((col:owners,opr:rel_m_m,"
             f"value:{me})),page_size:100)")
        owned = self.api.call("GET", f"/api/v1/chart/?q={urllib.parse.quote(q)}")["result"]
        ours = set(self.ds.values())
        stale = {c["id"]: c["slice_name"] for c in attached if c["id"] not in keep}
        stale.update({c["id"]: c["slice_name"] for c in owned
                      if c["id"] not in keep and c.get("datasource_id") in ours})
        for cid, name in sorted(stale.items()):
            self.api.call("DELETE", f"/api/v1/chart/{cid}")
            print(f"deleted stale chart {cid}: {name}")

        print("--- verification")
        for key, v in self.verify.items():
            cid = self.charts[key]["id"]
            if "row" in v:
                print(f"[{self.charts[key]['name']}] "
                      + render("{{#each data}}" + self.sentences[key] + "{{/each}}", v["row"]))
            r = self.api.s.get(f"{BASE}/api/v1/chart/{cid}/data/?format=json&force=true",
                               timeout=180)
            res = r.json().get("result", [{}]) if r.ok else [{}]
            rows_ = res[0].get("data") or []
            print(f"{key} (chart {cid}, {self.charts[key]['viz']}): HTTP {r.status_code}, "
                  f"{len(rows_)} rows")
            for x in rows_[:3]:
                print("    " + json.dumps(x, default=str)[:220])
        warm_cache(self.api, self.dash_id)
        print(f"URL: http://127.0.0.1:8088/superset/dashboard/{self.dash_id}/")
