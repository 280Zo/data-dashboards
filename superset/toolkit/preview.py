"""Preview mode for pack pages (template P5).

A preview is a separate, unpublished copy of a page: its dashboard and chart names end
" (preview)", its datasets end "_preview", it is never published, never the target of an
in-text link and never exported (check-none runs before the export). Only a page module with
PREVIEW = True has a preview; with preview mode on, any other page stops before its first
request.

Inside the Superset container, with SUPERSET_BUILDER_PASSWORD set:
  python -m toolkit.preview build <pack>/<page>     # build the preview
  python -m toolkit.preview promote <pack>/<page>   # rebuild the live page, then drop the preview
  python -m toolkit.preview discard <pack>/<page>
  python -m toolkit.preview check-none

Promote rebuilds the live page from the same code: the preview's slug carries a fingerprint of
the toolkit and the pack's page files, and a changed file refuses the promote.
"""

import hashlib
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

from toolkit import packs

SUFFIX = " (preview)"
DATASET_SUFFIX = "_preview"
ENV = "DD_PREVIEW"
PAGE_ENV = "DD_PREVIEW_PAGE"
REFUSED = "preview mode is for pages with PREVIEW = True; this page has no preview"
TOOLKIT = Path(__file__).resolve().parent
TOOLKIT_MODULES = ("api.py", "page.py", "packs.py", "preview.py")

_active = None


def _reset():
    global _active
    _active = None


def _requested():
    return os.environ.get(ENV) == "1"


def activate(title):
    """Called by Page before it signs in. A no-op unless preview mode is on; then only the
    previewable page DD_PREVIEW_PAGE names, with this title, is accepted; anything else exits 2
    before any request."""
    global _active
    if not _requested():
        return
    try:
        module = packs.page_module(os.environ.get(PAGE_ENV, ""))
    except packs.PackError:
        module = None
    if module is None or not getattr(module, "PREVIEW", False) or module.TITLE != title:
        print(REFUSED, file=sys.stderr)
        raise SystemExit(2)
    _active = title


def enabled():
    """True for a preview build. Preview mode with no page activated (a page without preview)
    exits 2, so the helpers never write a live page half-named."""
    if not _requested():
        return False
    if _active is None:
        print(REFUSED, file=sys.stderr)
        raise SystemExit(2)
    return True


def _suffixed(name, suffix):
    return name if (not enabled() or name.endswith(suffix)) else name + suffix


def title(t):
    return _suffixed(t, SUFFIX)


def chart_name(n):
    return _suffixed(n, SUFFIX)


def dataset_name(n):
    return _suffixed(n, DATASET_SUFFIX)


def is_preview_title(t):
    return (t or "").endswith(SUFFIX)


# ---------------------------------------------------------------- fingerprint and slug
def paths_for(spec, pack_list=None):
    return [TOOLKIT / m for m in TOOLKIT_MODULES] + packs.page_files(spec, pack_list)


def fingerprint(paths):
    h = hashlib.sha256()
    for p in paths:
        with open(p, "rb") as f:
            h.update(os.path.basename(p).encode() + b"\0" + f.read() + b"\0")
    return h.hexdigest()


def preview_slug(spec, fp):
    pack, page = packs.parse_page(spec)
    return f"preview-{pack}-{page}".replace("_", "-") + f"-{fp[:16]}"


def slug_fingerprint(slug):
    m = re.fullmatch(r"preview-[a-z0-9-]+-([0-9a-f]{16})", slug or "")
    return m.group(1) if m else None


def active_slug():
    """The slug for the preview being built (its page's fingerprint)."""
    spec = os.environ.get(PAGE_ENV, "")
    return preview_slug(spec, fingerprint(paths_for(spec)))


# ---------------------------------------------------------------- Superset side
def _dashboards(api):
    q = urllib.parse.quote("(columns:!(id,dashboard_title,slug,published),page_size:100)")
    return api.call("GET", f"/api/v1/dashboard/?q={q}")["result"]


def list_previews(api):
    return sorted((d["id"], d["dashboard_title"]) for d in _dashboards(api)
                  if is_preview_title(d["dashboard_title"]))


def delete_preview(api, live):
    """Delete the preview of the page titled `live`: its dashboard, the charts on it whose
    names end " (preview)", and its "_preview" datasets no other chart reads."""
    counts = {"dashboards": 0, "charts": 0, "datasets": 0, "datasets_kept": []}
    for d in _dashboards(api):
        if d["dashboard_title"] != live + SUFFIX:
            continue
        did = d["id"]
        datasets = api.call("GET", f"/api/v1/dashboard/{did}/datasets")["result"]
        for c in api.call("GET", f"/api/v1/dashboard/{did}/charts")["result"]:
            if c["slice_name"].endswith(SUFFIX):
                api.call("DELETE", f"/api/v1/chart/{c['id']}")
                counts["charts"] += 1
        api.call("DELETE", f"/api/v1/dashboard/{did}")
        counts["dashboards"] += 1
        for ds in datasets:
            if not ds["table_name"].endswith(DATASET_SUFFIX):
                continue
            q = urllib.parse.quote(
                f"(columns:!(id),filters:!((col:datasource_id,opr:eq,value:{ds['id']})),"
                "page_size:1)")
            if api.call("GET", f"/api/v1/chart/?q={q}")["result"]:
                counts["datasets_kept"].append(ds["id"])
                continue
            api.call("DELETE", f"/api/v1/dataset/{ds['id']}")
            counts["datasets"] += 1
    print(f"preview of '{live}' removed: {counts}")
    return counts


def check_none(api):
    """Exit 1 while any preview exists (run before the export, so none reaches the bundle)."""
    found = list_previews(api)
    if found:
        print("previews exist; promote or discard them before the export: "
              + ", ".join(f"{i} ({t})" for i, t in found))
        raise SystemExit(1)
    print("no previews")


def run_page(spec, env):
    """Build page <pack>/<page> in a process of its own (python -m toolkit.run)."""
    return subprocess.run([sys.executable, "-m", "toolkit.run", spec], env=env,
                          check=False).returncode


def _previewable(spec):
    module = packs.page_module(spec)
    return module if getattr(module, "PREVIEW", False) else None


def build(spec, run=run_page):
    if _previewable(spec) is None:
        print(REFUSED)
        return 2
    return run(spec, {**os.environ, ENV: "1", PAGE_ENV: spec})


def promote(spec, api, run=run_page):
    """Rebuild the live page from the code the preview was built with, then delete the preview.
    2: no preview for this page; 1: no preview built or the code changed; else the live
    build's exit code."""
    module = _previewable(spec)
    if module is None:
        print(REFUSED)
        return 2
    live = module.TITLE
    found = [d for d in _dashboards(api) if d["dashboard_title"] == live + SUFFIX]
    if not found:
        print(f"no preview of '{live}' to promote")
        return 1
    now = fingerprint(paths_for(spec))[:16]
    if any(slug_fingerprint(d.get("slug")) != now for d in found):
        print("code changed since the preview; rebuild the preview")
        return 1
    env = {k: v for k, v in os.environ.items() if k not in (ENV, PAGE_ENV)}
    rc = run(spec, env)
    if rc:
        print(f"live build failed (exit {rc}); the preview is kept")
        return rc
    delete_preview(api, live)
    return 0


def discard(spec, api):
    module = _previewable(spec)
    if module is None:
        print(REFUSED)
        return 2
    delete_preview(api, module.TITLE)
    return 0


def main(argv):
    if not argv or argv[0] not in ("build", "promote", "discard", "check-none") or (
            argv[0] != "check-none" and len(argv) != 2):
        print("usage: python -m toolkit.preview build|promote|discard <pack>/<page> | check-none")
        return 2
    if argv[0] == "build":
        return build(argv[1])
    os.environ.pop(ENV, None)  # these commands act on live and preview objects by name
    from toolkit.api import Api
    api = Api()
    if argv[0] == "check-none":
        check_none(api)
        return 0
    return promote(argv[1], api) if argv[0] == "promote" else discard(argv[1], api)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
