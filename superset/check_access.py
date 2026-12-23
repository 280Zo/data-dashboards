"""The access gate (template P5.R; go-live.sh runs it after every deploy): who can reach what in
Superset, checked over HTTP as a browser would, and in Superset's metadata.

- Logged out: the dashboard list, every published dashboard, the chart, dataset and chart-data
  APIs answer 401, and a dashboard page sends to the login page. The Public role holds nothing
  and no dashboard lists it (viewer_access.py check-public).
- As viewer: every published platform dashboard opens and every chart on it returns data; SQL
  Lab, CSV and XLSX, exports, samples and drill to detail, edits, Explore and the dataset and
  database lists are refused.
- Every published platform dashboard lists the Viewer, warm-up and analyst roles.
- The XML-function probe: a chart-data request whose own SQL calls query_to_xml must fail.
  It reports "XML functions still callable" until postgres/init/03-revoke-xml-functions.sh is
  applied; a harmless SQL metric is sent first, so a probe that can't tell is a failure too.

Runs inside the Superset container (the viewer's password is read from its secret file and never
printed):
  docker compose exec -T superset python /app/platform/check_access.py
Prints one line per check, then "<ok> of <total> checks as expected" and, when any failed,
"; failed: <names>". Exit 1 on any failure.
"""

import copy
import importlib.util
import json
import re
import sys
from pathlib import Path

BASE = "http://localhost:8088"
TIMEOUT = 120
XML_PROBE = "XML functions still callable"


def roles_on_dashboards() -> tuple[str, str, str]:
    """The roles every platform dashboard lists: the viewer's, the warm-up bot's, the analyst's
    (their names are settings, template P6)."""
    analyst, viewer = _sibling("analyst_access"), _sibling("viewer_access")
    return (viewer.VIEWER_ROLE, analyst.WARMUP_ROLE, analyst.ANALYST_ROLE)


def _sibling(name: str):
    # beside this file, or the image's /app/platform when piped in on stdin
    here = Path(__file__).parent if Path(__file__).is_file() else Path("/app/platform")
    spec = importlib.util.spec_from_file_location(f"dd_{name}", here / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def refused(code: int) -> bool:
    """Superset's ways of saying no to a signed-in or anonymous request."""
    return code in (401, 403, 404, 405)


def to_login(code: int, location: str) -> bool:
    return code in (301, 302, 303) and "/login" in (location or "")


def summary(results: list[tuple[str, bool, str]]) -> str:
    ok = sum(1 for _, passed, _ in results if passed)
    failed = [name for name, passed, _ in results if not passed]
    line = f"{ok} of {len(results)} checks as expected"
    return line + (f"; failed: {', '.join(failed)}" if failed else "")


def xml_probe(control: int, probe: int) -> tuple[bool, str]:
    """(passed, detail): own SQL works (control 200) and the XML call fails."""
    if control != 200:
        return False, f"inconclusive: a harmless SQL metric got {control}"
    if probe == 200:
        return False, "query_to_xml ran for the viewer (postgres/init/03 not applied)"
    return True, f"query_to_xml refused ({probe})"


def probe_sql(token: int) -> tuple[str, str]:
    """(control, probe) metric SQL, each holding this run's random token: Superset caches chart
    data by its query, so a repeated probe would be answered from the cache, never Postgres."""
    if not isinstance(token, int) or isinstance(token, bool) or token < 0:
        raise ValueError("the probe token is a non-negative integer")
    control = f"MAX(length(CAST('probe {token}' AS text)))"
    probe = (f"MAX(length(CAST(query_to_xml('select {token} as n', true, false, '') "
             "AS text)))")
    return control, probe


def chart_body(query_context: str, chart_id: int, dashboard_id: int, ds_id: int,
               ds_type: str) -> dict:
    body = json.loads(query_context)
    body["form_data"] = {**(body.get("form_data") or {}), "slice_id": chart_id,
                         "dashboardId": dashboard_id, "datasource": f"{ds_id}__{ds_type}"}
    return body


def _state():
    """(published platform dashboards [(id, role names, [(chart id, ds id, ds type, qc)])],
    public-role problems) from Superset's metadata."""
    from superset.app import create_app

    analyst, viewer = _sibling("analyst_access"), _sibling("viewer_access")
    app = create_app()
    with app.app_context():
        from superset import db, is_feature_enabled, security_manager as sm
        from superset.models.dashboard import Dashboard

        platform = analyst.platform_users()
        dashes = [(d.id, {r.name for r in d.roles},
                   [(c.id, c.datasource_id, c.datasource_type, c.query_context) for c in d.slices])
                  for d in db.session.query(Dashboard).order_by(Dashboard.id)
                  if d.published and d.owners and {o.username for o in d.owners} <= platform]
        public = sm.find_role("Public")
        perms = {(p.permission.name, p.view_menu.name) for p in public.permissions} if public else set()
        listing = [d.id for d in db.session.query(Dashboard).all()
                   if any(r.name == "Public" for r in d.roles)]
        issuers = [r.name for r in sm.get_all_roles() if r.name != "Admin" and any(
            (p.permission.name, p.view_menu.name) == viewer.GUEST_TOKEN_PERMISSION
            for p in r.permissions)]
        problems = viewer.public_role_problems(
            perms, listing, app.config.get("PUBLIC_ROLE_LIKE"), app.config.get("AUTH_ROLE_PUBLIC"),
            embedded=is_feature_enabled("EMBEDDED_SUPERSET"), guest_token_roles=issuers,
            guest_role_name=app.config.get("GUEST_ROLE_NAME"))
    return dashes, problems, viewer


def main() -> int:
    import requests

    dashes, problems, viewer = _state()
    results: list[tuple[str, bool, str]] = []

    def check(name, passed, detail=""):
        results.append((name, bool(passed), detail))
        print(f"{'ok  ' if passed else 'FAIL'} {name}" + (f": {detail}" if detail else ""))

    check("platform dashboards published", bool(dashes), f"{len(dashes)}")
    check("no anonymous access in metadata", not problems, "; ".join(problems))
    for dash_id, roles, _ in dashes:
        missing = sorted(set(roles_on_dashboards()) - roles)
        check(f"dashboard {dash_id} lists the viewer, warm-up and analyst roles", not missing,
              f"missing {missing}" if missing else "")

    # Logged out
    anon = requests.Session()
    first = dashes[0][0] if dashes else 1
    for method, path in [("GET", "/api/v1/dashboard/"), ("GET", "/api/v1/chart/"),
                         ("GET", "/api/v1/dataset/"), ("POST", "/api/v1/chart/data"),
                         *[("GET", f"/api/v1/dashboard/{d}") for d, _, _ in dashes]]:
        r = anon.request(method, BASE + path, json={} if method == "POST" else None,
                         allow_redirects=False, timeout=TIMEOUT)
        check(f"logged out: {method} {path} refused", refused(r.status_code), str(r.status_code))
    r = anon.get(f"{BASE}/superset/dashboard/{first}/", allow_redirects=False, timeout=TIMEOUT)
    check("logged out: a dashboard page sends to the login page",
          to_login(r.status_code, r.headers.get("Location", "")), str(r.status_code))

    # As viewer
    password = viewer.read_secret(viewer.VIEWER_SECRET_FILE)
    if password is None:
        check("viewer account set up", False, "no readable superset_viewer_password secret")
        print(summary(results))
        return 1
    s = requests.Session()
    page = s.get(f"{BASE}/login/", timeout=TIMEOUT).text
    found = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page) or re.search(
        r'id="csrf_token"[^>]*value="([^"]+)"', page)
    token = found.group(1) if found else ""
    s.post(f"{BASE}/login/", data={"username": viewer.VIEWER_USER, "password": password,
                                    "csrf_token": token}, allow_redirects=False, timeout=TIMEOUT)
    del password
    me = s.get(f"{BASE}/api/v1/me/", timeout=TIMEOUT)
    signed_in = me.status_code == 200 and me.json().get("result", {}).get("username") == "viewer"
    check("viewer signs in", signed_in, str(me.status_code))
    if not signed_in:
        print(summary(results))
        return 1
    headers = {"X-CSRFToken": token, "Referer": BASE}

    sample = None
    for dash_id, _, charts in dashes:
        code = s.get(f"{BASE}/api/v1/dashboard/{dash_id}", timeout=TIMEOUT).status_code
        served, total = 0, 0
        for chart_id, ds_id, ds_type, qc in charts:
            if not qc:
                continue
            total += 1
            body = chart_body(qc, chart_id, dash_id, ds_id, ds_type)
            r = s.post(f"{BASE}/api/v1/chart/data", json=body, headers=headers, timeout=TIMEOUT,
                       params={"form_data": json.dumps({"slice_id": chart_id}),
                               "dashboard_id": dash_id})
            if r.status_code == 200:
                served += 1
                sample = sample or (dash_id, chart_id, ds_id, body)
        check(f"viewer: dashboard {dash_id} and its chart data load",
              code == 200 and total > 0 and served == total, f"page {code}, data {served}/{total}")

    if sample is None:
        check("viewer: a chart to probe with", False, "no chart served")
        print(summary(results))
        return 1
    dash_id, chart_id, ds_id, body = sample
    qs = {"form_data": json.dumps({"slice_id": chart_id}), "dashboard_id": dash_id}

    def data(change):
        b = copy.deepcopy(body)
        change(b)
        return s.post(f"{BASE}/api/v1/chart/data", json=b, headers=headers, params=qs,
                      timeout=TIMEOUT).status_code

    def own_metric(sql):
        def change(b):
            q = b["queries"][0]
            q["metrics"] = [{"expressionType": "SQL", "sqlExpression": sql, "label": "probe"}]
            q["columns"], q["orderby"], q["post_processing"] = [], [], []
            b["form_data"].pop("x_axis", None)
        return change

    refusals = {
        "CSV": data(lambda b: b.__setitem__("result_format", "csv")),
        "XLSX": data(lambda b: b.__setitem__("result_format", "xlsx")),
        "SQL Lab run": s.post(f"{BASE}/api/v1/sqllab/execute/", headers=headers, timeout=TIMEOUT,
                              json={"database_id": 1, "sql": "select 1", "runAsync": False}).status_code,
        "dataset list": s.get(f"{BASE}/api/v1/dataset/", timeout=TIMEOUT).status_code,
        "database list": s.get(f"{BASE}/api/v1/database/", timeout=TIMEOUT).status_code,
        "dashboard export": s.get(f"{BASE}/api/v1/dashboard/export/?q=!({dash_id})",
                                  timeout=TIMEOUT).status_code,
        "chart export": s.get(f"{BASE}/api/v1/chart/export/?q=!({chart_id})",
                              timeout=TIMEOUT).status_code,
        "samples": s.post(f"{BASE}/datasource/samples?datasource_id={ds_id}&datasource_type=table",
                          json={}, headers=headers, timeout=TIMEOUT).status_code,
        "drill to detail": s.post(
            f"{BASE}/datasource/samples?datasource_id={ds_id}&datasource_type=table"
            f"&dashboard_id={dash_id}&page=1&per_page=50", json={}, headers=headers,
            timeout=TIMEOUT).status_code,
        "dashboard edit": s.put(f"{BASE}/api/v1/dashboard/{dash_id}", json={"css": ""},
                                headers=headers, timeout=TIMEOUT).status_code,
        "chart edit": s.put(f"{BASE}/api/v1/chart/{chart_id}", json={"description": ""},
                            headers=headers, timeout=TIMEOUT).status_code,
        "Explore data": s.post(f"{BASE}/superset/explore_json/", headers=headers, timeout=TIMEOUT,
                               data={"form_data": json.dumps(body["form_data"])}).status_code,
    }
    for name, code in refusals.items():
        check(f"viewer: {name} refused", refused(code), str(code))
    for name, path in (("SQL Lab page", "/sqllab/"), ("Explore page", f"/explore/?slice_id={chart_id}")):
        r = s.get(BASE + path, allow_redirects=False, timeout=TIMEOUT)
        check(f"viewer: {name} refused", refused(r.status_code) or r.status_code in (301, 302, 303),
              str(r.status_code))

    import secrets

    control_sql, probe_sql_text = probe_sql(secrets.randbelow(10**12))
    control = data(own_metric(control_sql))
    probe = data(own_metric(probe_sql_text))
    passed, detail = xml_probe(control, probe)
    check(XML_PROBE if not passed else "viewer: XML functions refused", passed, detail)

    print(summary(results))
    return 0 if all(passed for _, passed, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
