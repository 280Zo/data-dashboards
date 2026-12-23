"""The dashboard toolkit's Superset client and helpers (template P5): the REST client (`Api`,
with a dry-run recorder), dataset and chart upserts, query and filter builders, Handlebars
rendering and text sizing, the cache warm-up, and the page CSS helpers. Builders in an
instance pack import these; `configure()` sets the install's values (its warehouse label,
renamed titles, colors and preview mode).

Public API: everything in __all__. Names starting with _ are internal.
"""

import json
import os
import re
import sys
import urllib.parse
from types import SimpleNamespace

import requests


# --- the install's values (configure()); neutral defaults ------------------------------
BASE = os.environ.get("SUPERSET_URL", "http://localhost:8088")
USER = os.environ.get("SUPERSET_BUILDER_USER", "dashboard_builder")
# The warehouse connection's name in Superset: DD_WAREHOUSE_LABEL (compose passes the same
# setting bootstrap.sh names the connection with), else "Warehouse".
DB_NAME = (os.environ.get("DD_WAREHOUSE_LABEL") or "").strip() or "Warehouse"
SCHEMA = "marts"
SCHEME = "supersetColors"
# {current title: title before a rename}: a build finds a dashboard under either title.
LEGACY_TITLES: dict[str, str] = {}
_RENAMED: dict[str, str] = {}
# Page chrome colors: text, secondary text, heading band, a missed target.
INK, SLATE, PALE_BLUE, RED = "#1F2328", "#57606A", "#EAEEF2", "#CF222E"
# Semantic colors for band numbers and the sidebar edge (INK, BAD, CAUTION_TEXT, GOOD).
sc = SimpleNamespace(INK=INK, BAD=RED, CAUTION_TEXT="#9A6700", GOOD="#1A7F37")


class _NoPreview:
    """Preview mode off: live names, nothing skipped."""

    @staticmethod
    def enabled():
        return False

    @staticmethod
    def activate(title):
        return None

    @staticmethod
    def active_slug():
        return None

    @staticmethod
    def title(title):
        return title

    @staticmethod
    def chart_name(name):
        return name

    @staticmethod
    def dataset_name(name):
        return name

    @staticmethod
    def is_preview_title(title):
        return False


preview = _NoPreview()


CONFIG_KEYS = ("BASE", "USER", "DB_NAME", "SCHEMA", "SCHEME", "LEGACY_TITLES",
               "INK", "SLATE", "PALE_BLUE", "RED", "sc", "preview")
# Modules that read these values as their own globals (toolkit.page registers itself).
_CONFIGURED = []


def configure(**values):
    """Set the install's values (keys in CONFIG_KEYS) for every toolkit module."""
    unknown = sorted(set(values) - set(CONFIG_KEYS))
    if unknown:
        raise TypeError(f"configure() got unknown keys: {', '.join(unknown)}")
    if "LEGACY_TITLES" in values:
        values["_RENAMED"] = {old: new for new, old in values["LEGACY_TITLES"].items()}
    for module in [sys.modules[__name__], *_CONFIGURED]:
        for key, value in values.items():
            setattr(module, key, value)


__all__ = [
    "Api", "configure", "CONFIG_KEYS", "LEGACY_VIZ", "GRID_CHAR_PX", "DATASET_CACHE_SECONDS",
    "DATA_CACHE_SECONDS", "current_title", "find_dashboard", "resolve_dash_links",
    "definitions_css", "template_columns", "text_height", "band_em_css",
    "published_dashboards", "color_drift", "add_legend_row", "sidebar_chart_ids",
    "sidebar_border_css", "warm_cache", "rison", "table_columns", "upsert_dataset",
    "sql_metric", "simple_filter", "to_query_filter", "axis_col", "query", "upsert_chart",
    "render",
]


def current_title(title):
    """A dashboard's title as it is now named (an old title maps to its new one)."""
    return _RENAMED.get(title, title)


def find_dashboard(api, title):
    """The dashboards titled `title`, or still titled its old name before the rename."""
    names = {title, LEGACY_TITLES.get(title, title)}
    return [d for n in names for d in api.find("dashboard", "dashboard_title", n)
            if d["dashboard_title"] == n]


# Chart types served by the legacy explore_json path (viz.py), per the 6.1 chart catalog.
# The viewer login has no explore_json permission, so no page may create one.
LEGACY_VIZ = {"bubble", "bullet", "cal_heatmap", "chord", "compare", "country_map", "horizon",
              "mapbox", "paired_ttest", "para", "partition", "rose", "time_pivot",
              "time_table", "world_map"}


def resolve_dash_links(body, ids):
    """Replace @@DASH:<title>@@ with that dashboard's address (ids: title -> id)."""
    return re.sub(r"@@DASH:([^@]+)@@",
                  lambda m: f"/superset/dashboard/{ids[m.group(1)]}/" if m.group(1) in ids
                  else "#", body)


def definitions_css(sel, bands):
    """The definitions table inside a band: term column narrow, top-aligned rows."""
    return (f"{sel(bands, ' table.defs')} {{ width: 100%; border-collapse: collapse; "
            f"margin: 4px 0 0 0; }}\n"
            f"{sel(bands, ' table.defs td')} {{ vertical-align: top; padding: 4px 16px 6px 0; "
            f"font-size: 14px; line-height: 1.45; color: {SLATE}; border: none; }}\n"
            f"{sel(bands, ' table.defs td:first-child')} {{ width: 220px; color: {INK}; }}\n"
            # Code Health and R2 tables: the same quiet rows
            f"{sel(bands, ' table.health')}, {sel(bands, ' table.r2')} {{ width: 100%; "
            f"border-collapse: collapse; margin: 6px 0 0 0; }}\n"
            f"{sel(bands, ' table.health td')}, {sel(bands, ' table.r2 td')} {{ "
            f"vertical-align: top; padding: 4px 14px 6px 0; font-size: 14px; line-height: 1.4; "
            f"color: {SLATE}; border: none; border-bottom: 1px solid #E4E8EE; }}\n"
            f"{sel(bands, ' table.health td strong')}, {sel(bands, ' table.r2 td strong')} {{ "
            f"color: {INK}; }}\n")


# Average width of a receipt label character, in px, when sizing receipt rows.
GRID_CHAR_PX = 9


# Data cache on this page's datasets (seconds), as on the other pages: the warm-up after each
# build fills it, so the first visitor doesn't wait on every query. A week: the platform keys
# Superset's chart-data cache to the refresh generation, so no entry outlives a refresh.
# Every dataset's cache timeout, in seconds: one week, set by upsert_dataset.
DATASET_CACHE_SECONDS = 7 * 24 * 3600


DATA_CACHE_SECONDS = DATASET_CACHE_SECONDS


def template_columns(body):
    return sorted(set(re.findall(r"\{\{(?:#if )?(\w+)\}\}", body)) - {"else"})


def text_height(body, row, style, width_cols=12, text_px=1240):
    """Grid units (8 px) that fit the rendered text plus about one line, so a band has no
    scrollbar and little empty space under it. text_px: the band's text width (about
    1,240 px with the filter sidebar open, about 1,530 px without it)."""
    t = render("{{#each data}}" + body + "{{/each}}", row, keep_blocks=True)
    lines = [x for x in t.split("\n") if x.strip()]
    if style == "grid":
        # Receipt row: one cell per <td>; a 44 px number, then a 14 px label (about 7 px a
        # character) wrapping in the cell's share of the row width.
        # Sized for a 1440 px desktop window (about 1,300 px of row width without the filter
        # sidebar, 1,040 with it) at about 8 px a character, so a label that wraps gets its
        # second line instead of being clipped (2026-12-09 capture).
        cells = max(body.count("<td>"), 1)
        row_px = min(text_px, 1300) if text_px > 1240 else 1040
        # GRID_CHAR_PX: 8 px a character clipped labels (2026-12-11); 9 leaves room
        cpl = max(int(row_px * width_cols / 12 / cells / GRID_CHAR_PX) - 2, 12)
        labels = lines[1::2] or [""]
        # at least two lines: a label that wraps once is never clipped
        label_lines = max([2] + [-(-len(lab) // cpl) for lab in labels])
        # + 40: the chart holder's own padding, which clipped the labels on 2026-12-09
        px = 16 + 55 + label_lines * 20 + 20 + 40
        return -(-px // 8)
    has_label = body.startswith("<h3>")
    label, head, caps = ((lines[0], lines[1], lines[2:]) if has_label
                         else (None, lines[0], lines[1:]))
    # Measured on the 2026-12-09 captures (Inter): a 30 px semibold heading averages about
    # 17 px a character (73 a line with the filter sidebar, 90 without), a 15 px caption about
    # 8.5 px (149 and 180). The one spare line comes at the end.
    head_chars = int(text_px / 17) if style == "band" else int(text_px / 12.5)
    cap_chars = int(text_px / 8.5)
    h_size = 30 if style == "band" else 22
    px = 32 + 16  # band padding and chart-holder padding
    px += 22 if label else 0
    px += -(-len(head) // head_chars) * round(h_size * 1.25) + 10
    px += sum(-(-len(c) // cap_chars) * 23 + 6 for c in caps)
    px += 23  # one line of slack
    return -(-px // 8)


# ---------------------------------------------------------------- API client
class _DryRunResponse:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)
        self.ok = status < 400

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


class _DryRunSession:
    """Stands in for requests.Session in dry-run mode: records every request as (method, path,
    json) and answers it without sending anything. Lists come back empty, so a builder
    creates what it would create on an empty Superset; a create gets a new id from 900001."""

    def __init__(self, recorded):
        self.recorded = recorded
        self.headers = {}
        self._next_id = 900000

    def request(self, method, url, **kw):
        path = url[len(BASE):] if url.startswith(BASE) else url
        self.recorded.append((method.upper(), path, kw.get("json")))
        self._next_id += 1
        if method.upper() == "GET" and re.fullmatch(r"/api/v1/\w+/\d+/?", path):
            # one object: no columns, on no dashboard
            result = {"id": int(path.rstrip("/").rsplit("/", 1)[1]), "columns": [],
                      "dashboards": [], "json_metadata": "{}", "position_json": "{}"}
            return _DryRunResponse(200, {"id": result["id"], "result": result})
        return _DryRunResponse(200, {"id": self._next_id, "result": [], "count": 0})

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)

    def put(self, url, **kw):
        return self.request("PUT", url, **kw)

    def delete(self, url, **kw):
        return self.request("DELETE", url, **kw)


class Api:
    """Superset's REST API as the dashboard builder (password from SUPERSET_BUILDER_PASSWORD).
    Api(dry_run=True) signs in to nothing and sends nothing: every request is appended to
    .recorded as (method, path, json) and answered with a canned reply."""

    def __init__(self, dry_run=False):
        self.recorded = []
        self.dry_run = dry_run
        if dry_run:
            self.s = _DryRunSession(self.recorded)
            return
        # preview mode on a page that has none stops here, before any request
        preview.enabled()
        password = os.environ.get("SUPERSET_BUILDER_PASSWORD")
        if not password:
            sys.exit("SUPERSET_BUILDER_PASSWORD is not set")
        self.s = requests.Session()
        self.s.headers["Referer"] = BASE
        r = self.s.post(
            f"{BASE}/api/v1/security/login",
            json={"username": USER, "password": password, "provider": "db", "refresh": True},
            timeout=30,
        )
        if r.status_code != 200:
            sys.exit(f"login failed: HTTP {r.status_code}")
        self.s.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
        r = self.s.get(f"{BASE}/api/v1/security/csrf_token/", timeout=30)
        r.raise_for_status()
        self.s.headers["X-CSRFToken"] = r.json()["result"]

    def web_session(self):
        """Form login, for legacy endpoints (explore_json) that ignore the API token."""
        if self.dry_run:
            return self.s
        w = requests.Session()
        w.headers["Referer"] = BASE
        page = w.get(f"{BASE}/login/", timeout=30).text
        m = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page)
        w.post(f"{BASE}/login/", data={"csrf_token": m.group(1) if m else "", "username": USER,
                                       "password": os.environ["SUPERSET_BUILDER_PASSWORD"]},
               timeout=30)
        return w

    def call(self, method, path, **kw):
        r = self.s.request(method, f"{BASE}{path}", timeout=180, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:800]}")
        return r.json() if r.text else {}

    def find(self, resource, col, value):
        q = f"(filters:!((col:{col},opr:eq,value:{rison(value)})),page_size:100)"
        return self.call("GET", f"/api/v1/{resource}/?q={urllib.parse.quote(q)}")["result"]


def band_em_css(sel, bands):
    """Band numbers in ink; color only where a range defines bad, caution or good
    (<em class="bad|caution|good">), in the configured colors (sc)."""
    return (f"{sel(bands, ' h1 strong')} {{ color: {sc.INK}; font-weight: 600; }}\n"
            f"{sel(bands, ' p strong')} {{ color: {sc.INK}; font-weight: 600; }}\n"
            f"{sel(bands, ' em.bad')} {{ color: {sc.BAD}; font-style: normal; }}\n"
            f"{sel(bands, ' em.caution')} {{ color: {sc.CAUTION_TEXT}; font-style: normal; }}\n"
            f"{sel(bands, ' em.good')} {{ color: {sc.GOOD}; font-style: normal; }}\n")


def published_dashboards(api):
    """(id, title) of every published dashboard, for in-text links (dash_link)."""
    q = urllib.parse.quote("(columns:!(id,dashboard_title,published),page_size:100)")
    rows = api.call("GET", f"/api/v1/dashboard/?q={q}")["result"]
    # titles as now named, so links use the new names before every page is rebuilt under them
    return [(d["id"], current_title(d["dashboard_title"])) for d in rows
            if d.get("published") and not preview.is_preview_title(d["dashboard_title"])]


def color_drift(prev_meta, label_colors):
    """(labels whose saved color differs from this build's, labels this build adds)."""
    saved = (prev_meta or {}).get("label_colors", {})
    changed = sorted(k for k, v in label_colors.items() if k in saved and saved[k] != v)
    added = sorted(k for k in label_colors if k not in saved)
    return changed, added


def add_legend_row(pos, code, height=4):
    """Put a markdown row holding the sidebar legend first on the page.
    Markdown is a layout element, not a chart, so it needs no data
    permission; its text takes the theme's colors."""
    rid, mid = "ROW-legend", "MARKDOWN-legend"
    parents = ["ROOT_ID", "GRID_ID"]
    pos[rid] = {"type": "ROW", "id": rid, "children": [mid], "parents": parents,
                "meta": {"background": "BACKGROUND_TRANSPARENT"}}
    pos[mid] = {"type": "MARKDOWN", "id": mid, "children": [], "parents": parents + [rid],
                "meta": {"width": 12, "height": height, "code": code}}
    pos["GRID_ID"]["children"].insert(0, rid)


def sidebar_chart_ids(filters, chart_columns, text_ids=()):
    """Charts whose numbers change with a sidebar filter: in the filter's scope AND their
    dataset has the filter's column (a regular column, or a what-if setting the dataset reads
    in Jinja). Text bands never count: the page says its sentences don't follow the filters."""
    ids = set()
    for f in filters:
        col = ((f.get("targets") or [{}])[0].get("column") or {}).get("name")
        for i in f.get("chartsInScope", []):
            if i not in text_ids and col in chart_columns.get(i, ()):
                ids.add(i)
    return sorted(ids)


def sidebar_border_css(filters, chart_columns=None, text_ids=()):
    """A 3 px ink left edge on every chart a sidebar (native) filter changes (ink, since blue
    inside the page means good). Without chart_columns it falls back to the filters' scope
    alone."""
    if chart_columns is None:
        ids = sorted({i for f in filters for i in f.get("chartsInScope", [])})
    else:
        ids = sidebar_chart_ids(filters, chart_columns, text_ids)
    if not ids:
        return ""
    sel = ", ".join(f".dashboard-chart-id-{i}" for i in ids)
    return (f"/* charts the sidebar filters */\n"
            f"{sel} {{ border-left: 3px solid {sc.INK} !important; }}\n")


def warm_cache(api, dash_id):
    """Run every chart on the dashboard once with force=true, so the data cache (one hour on
    some datasets) holds this build's results instead of the previous build's."""
    charts = api.call("GET", f"/api/v1/dashboard/{dash_id}/charts")["result"]
    bad = []
    for c in charts:
        r = api.s.get(f"{BASE}/api/v1/chart/{c['id']}/data/?format=json&force=true", timeout=300)
        if r.status_code != 200:
            bad.append((c["id"], r.status_code))
    print(f"cache warmed: {len(charts) - len(bad)} of {len(charts)} charts on dashboard "
          f"{dash_id}" + (f"; failed {bad}" if bad else ""))


def rison(s):
    return "'" + str(s).replace("!", "!!").replace("'", "!'") + "'"


def table_columns(api, db_id, table):
    """Column names of marts.<table>, or None if it doesn't exist."""
    q = urllib.parse.urlencode({"name": table, "schema": SCHEMA})
    r = api.s.get(f"{BASE}/api/v1/database/{db_id}/table_metadata/?{q}", timeout=60)
    if r.status_code != 200:
        return None
    return {c["name"] for c in r.json().get("columns", [])}


# ---------------------------------------------------------------- datasets
def upsert_dataset(api, db_id, table_name, sql=None, calculated=None, dttm=(), verbose=None):
    if sql is None and preview.enabled():
        # a physical dataset is named after its table, so a "_preview" copy can't exist, and
        # reusing the live one would let the preview change it: a previewable page reads SQL
        sys.exit(f"dataset {table_name}: a page with a preview needs SQL datasets, not a "
                 "physical table (use sql=\"SELECT ... FROM <schema>.<table>\")")
    table_name = preview.dataset_name(table_name)
    found = [d for d in api.find("dataset", "table_name", table_name) if d.get("schema") == SCHEMA]
    if found:
        ds_id = found[0]["id"]
        action = "kept"
        if sql is not None:
            api.call("PUT", f"/api/v1/dataset/{ds_id}", json={"sql": sql})
            action = "updated"
    else:
        body = {"database": db_id, "schema": SCHEMA, "table_name": table_name}
        if sql is not None:
            body["sql"] = sql
        ds_id = api.call("POST", "/api/v1/dataset/", json=body)["id"]
        action = "created"
    # Refresh every run, so columns added to a mart (or a virtual query) appear.
    api.call("PUT", f"/api/v1/dataset/{ds_id}/refresh")

    detail = api.call("GET", f"/api/v1/dataset/{ds_id}")["result"]
    keep = ("id", "column_name", "expression", "is_dttm", "type", "filterable",
            "groupby", "verbose_name", "description", "is_active")
    cols = []
    for c in detail["columns"]:
        item = {k: c.get(k) for k in keep if k in c}
        if item["column_name"] in dttm:
            item["is_dttm"] = True
        if calculated and item["column_name"] in calculated:
            item["expression"] = calculated[item["column_name"]]
        if verbose and item["column_name"] in verbose:
            item["verbose_name"] = verbose[item["column_name"]]
        cols.append(item)
    existing = {c["column_name"] for c in cols}
    for name, expr in (calculated or {}).items():
        if name not in existing:
            cols.append({"column_name": name, "expression": expr, "type": "TEXT",
                         "filterable": True, "groupby": True, "is_dttm": False,
                         "verbose_name": (verbose or {}).get(name)})
    api.call("PUT", f"/api/v1/dataset/{ds_id}?override_columns=false", json={"columns": cols})
    # every dataset caches for a week: the cache key carries the refresh generation, so a
    # refresh still shows within seconds (superset/refresh_cache.py)
    api.call("PUT", f"/api/v1/dataset/{ds_id}", json={"cache_timeout": DATASET_CACHE_SECONDS})
    print(f"dataset {table_name}: id {ds_id} ({action})")
    return ds_id


# ---------------------------------------------------------------- chart helpers
def sql_metric(label, expr):
    return {"expressionType": "SQL", "sqlExpression": expr, "label": label, "hasCustomLabel": True}


def simple_filter(col, op, val=None):
    f = {"expressionType": "SIMPLE", "subject": col, "operator": op, "clause": "WHERE",
         "isExtra": False}
    if val is not None:
        f["comparator"] = val
    return f


def to_query_filter(f):
    q = {"col": f["subject"], "op": f["operator"]}
    if "comparator" in f:
        q["val"] = f["comparator"]
    return q


def axis_col(col, grain):
    return {"timeGrain": grain, "columnType": "BASE_AXIS", "sqlExpression": col,
            "label": col, "expressionType": "SQL"}


def query(columns, metrics, filters, orderby=None, row_limit=1000, annotation_layers=None,
          post_processing=None, time_range="No filter"):
    return {
        "columns": columns,
        "metrics": metrics,
        "filters": [to_query_filter(f) for f in filters],
        "extras": {"having": "", "where": ""},
        "orderby": orderby or [],
        "row_limit": row_limit,
        "time_range": time_range,
        "annotation_layers": annotation_layers or [],
        "post_processing": post_processing or [],
        "applied_time_extras": {},
        "url_params": {},
        "custom_params": {},
        "custom_form_data": {},
    }


def upsert_chart(api, name, viz, ds_id, params, queries, description, dashboard_id):
    name = preview.chart_name(name)
    params = dict(params, viz_type=viz, datasource=f"{ds_id}__table")
    params.setdefault("color_scheme", SCHEME)
    body = {
        "slice_name": name,
        "viz_type": viz,
        "datasource_id": ds_id,
        "datasource_type": "table",
        "params": json.dumps(params),
        "description": description,
        "dashboards": [dashboard_id],
    }
    qc = None
    if queries is not None:
        qc = {"datasource": {"id": ds_id, "type": "table"}, "force": False, "queries": queries,
              "form_data": params, "result_format": "json", "result_type": "full"}
        body["query_context"] = json.dumps(qc)
        body["query_context_generation"] = True
    found = [c for c in api.find("chart", "slice_name", name) if c["slice_name"] == name]
    if found:
        cid = found[0]["id"]
        # charts are found by name across Superset: never take over one that sits on another
        # dashboard (2026-12-14: a moved header band)
        on = {d["id"] for d in api.call("GET", f"/api/v1/chart/{cid}")["result"]
              .get("dashboards") or []}
        if on and dashboard_id not in on:
            sys.exit(f"chart {cid} '{name}' is already on dashboard {sorted(on)}; give this "
                     f"page's chart a unique name")
        api.call("PUT", f"/api/v1/chart/{cid}", json=body)
        action = "updated"
    else:
        cid = api.call("POST", "/api/v1/chart/", json=body)["id"]
        action = "created"
    print(f"chart {cid} ({action}): {name}")
    return cid, qc


def render(template, row, keep_blocks=False):
    """Enough Handlebars to print a sentence as the page renders it. With keep_blocks, each
    h1, p and table cell ends a line (used to size the text bands)."""
    t = template.replace("{{#each data}}", "").replace("{{/each}}", "")

    def if_block(m):
        key, yes, no = m.group(1), m.group(2), m.group(4) or ""
        return yes if row.get(key) else no
    t = re.sub(r"\{\{#if (\w+)\}\}(.*?)(\{\{else\}\}(.*?))?\{\{/if\}\}", if_block, t, flags=re.S)
    t = re.sub(r"\{\{(\w+)\}\}", lambda m: str(row.get(m.group(1)) or ""), t)
    if keep_blocks:
        t = re.sub(r"</(h1|h3|p|td)>", "\n", t)
        return re.sub(r"<[^>]+>", "", t).strip()
    t = re.sub(r"</(h1|h3|p|td)>\s*<(h1|h3|p|td)>", " | ", t)
    return re.sub(r"<[^>]+>", " ", t).replace("  ", " ").strip()
