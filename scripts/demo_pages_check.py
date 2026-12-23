"""demo-smoke.sh's page check, run inside the demo's own Superset (stdin to python): every enabled
pack's page exists and opens, and each of its charts answers; a demo page's charts must return
rows. Signs in as admin (who sees drafts). Prints one line per page that isn't ready, then
'<ready> of <pages> pages ok'. Never prints a secret."""

import os

os.environ["SUPERSET_BUILDER_USER"] = "admin"
with open("/run/secrets/superset_admin_password") as f:
    os.environ["SUPERSET_BUILDER_PASSWORD"] = f.read().strip()

from toolkit import packs  # noqa: E402
from toolkit.api import BASE, Api, find_dashboard  # noqa: E402

specs = [f"{p['name']}/{page}" for p in packs.enabled_packs()
         for page in getattr(packs.pack_pages(p), "PAGES", {})]
api = Api()
web = api.web_session()
ready = 0
for spec in specs:
    title = packs.page_module(spec).TITLE
    found = find_dashboard(api, title)
    if not found:
        print(f"{spec}: not built yet")
        continue
    dash = found[0]["id"]
    if web.get(f"{BASE}/superset/dashboard/{dash}/", timeout=60).status_code != 200:
        print(f"{spec}: the page doesn't open")
        continue
    bad = []
    for chart in api.call("GET", f"/api/v1/dashboard/{dash}/charts")["result"]:
        r = api.s.get(f"{BASE}/api/v1/chart/{chart['id']}/data/?format=json", timeout=180)
        rows = ((r.json().get("result") or [{}])[0].get("data") or []) if r.ok else []
        if r.status_code != 200 or (spec.startswith("demo/") and not rows):
            bad.append(f"{chart['id']} (HTTP {r.status_code}, {len(rows)} rows)")
    if bad:
        print(f"{spec}: charts not ready: {', '.join(bad)}")
        continue
    ready += 1
print(f"{ready} of {len(specs)} pages ok")
