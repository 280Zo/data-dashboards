"""A new install's first start (template P7.3): build the enabled packs' pages once the first
refresh has made their data, so a demo install opens with its pages. bootstrap.sh starts it in
the background, before the server.

It does nothing on an install that has its own pages: a dashboards bundle in /app/assets, or any
dashboard in Superset already. Otherwise it waits for Superset to answer and for the first
refresh to finish (marts.dashboard_data_generation has its row), then builds every enabled
pack's pages as admin with the dashboard toolkit (python -m toolkit.run <pack>/<page>), and runs
the analyst and viewer syncs so each new page lists their roles. New pages are drafts: the
owner publishes them (signed in as admin, the owner sees drafts). Never prints a secret.
"""

import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ASSETS = Path("/app/assets")
SECRETS = Path("/run/secrets")
BASE = "http://127.0.0.1:8088"
POLL_SECONDS = 30
# How long to wait for the first refresh (a demo install's takes minutes).
WAIT_SECONDS = 4 * 3600


def _secret(name: str) -> str:
    return (SECRETS / name).read_text().strip()


def has_bundle(folder: Path = ASSETS) -> bool:
    return any(folder.glob("*.zip"))


def superset_ready() -> bool:
    try:
        with urllib.request.urlopen(f"{BASE}/health", timeout=10) as r:
            return r.status == 200
    except OSError:
        return False


def _admin_env() -> dict:
    return {**os.environ, "SUPERSET_BUILDER_USER": "admin",
            "SUPERSET_BUILDER_PASSWORD": _secret("superset_admin_password")}


def has_dashboards() -> bool:
    """Whether Superset holds any dashboard (asked as admin, in a child process so the
    toolkit reads the admin login from its environment)."""
    code = ("from toolkit.api import Api; import sys; "
            "sys.exit(0 if Api().call('GET', '/api/v1/dashboard/?q=(page_size:1)')"
            ".get('count') else 3)")
    done = subprocess.run([sys.executable, "-c", code], env=_admin_env(), capture_output=True,
                          text=True, timeout=120)
    if done.returncode not in (0, 3):
        raise RuntimeError(f"couldn't list dashboards (exit {done.returncode})")
    return done.returncode == 0


def data_ready() -> bool:
    """The first refresh finished: marts.dashboard_data_generation has its row."""
    import psycopg2

    try:
        conn = psycopg2.connect(host="postgres", dbname=os.environ.get("WAREHOUSE_DB") or
                                "warehouse", user="reader", password=_secret("reader_db_password"),
                                connect_timeout=10, application_name="dd-first-start")
    except psycopg2.Error:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM marts.dashboard_data_generation")
            return cur.fetchone()[0] > 0
    except psycopg2.Error:
        return False  # not migrated yet
    finally:
        conn.close()


def page_specs(pack_list=None) -> list[str]:
    """<pack>/<page> for every page of every enabled pack (superset-packs.json)."""
    from toolkit import packs

    specs = []
    for pack in packs.enabled_packs() if pack_list is None else pack_list:
        pages = packs.pack_pages(pack)
        specs += [f"{pack['name']}/{page}" for page in getattr(pages, "PAGES", {})]
    return specs


def build(spec: str) -> int:
    return subprocess.run([sys.executable, "-m", "toolkit.run", spec], env=_admin_env(),
                          timeout=3600).returncode


def sync_roles() -> None:
    for script in ("analyst_access.py", "viewer_access.py"):
        subprocess.run([sys.executable, f"/app/platform/{script}", "sync"], timeout=600)


def wait_for(check, what, sleep=time.sleep, clock=time.monotonic, limit=WAIT_SECONDS) -> bool:
    start = clock()
    while not check():
        if clock() - start > limit:
            print(f"first start: gave up waiting for {what}", file=sys.stderr)
            return False
        sleep(POLL_SECONDS)
    return True


def main(steps=None) -> int:
    s = {"has_bundle": has_bundle, "superset_ready": superset_ready,
         "has_dashboards": has_dashboards, "data_ready": data_ready, "page_specs": page_specs,
         "build": build, "sync_roles": sync_roles, "wait_for": wait_for, **(steps or {})}
    if s["has_bundle"]():
        print("first start: the install has its own dashboards bundle; nothing to build")
        return 0
    if not s["wait_for"](s["superset_ready"], "Superset to answer"):
        return 1
    if s["has_dashboards"]():
        print("first start: Superset already has dashboards; nothing to build")
        return 0
    specs = s["page_specs"]()
    if not specs:
        print("first start: no enabled pack has pages")
        return 0
    print(f"first start: waiting for the first refresh, then building {', '.join(specs)}")
    if not s["wait_for"](s["data_ready"], "the first refresh"):
        return 1
    failed = [spec for spec in specs if s["build"](spec) != 0]
    s["sync_roles"]()
    if failed:
        print(f"first start: these pages failed to build: {', '.join(failed)}", file=sys.stderr)
        return 1
    print(f"first start: built {len(specs)} pages (drafts until published)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
