"""Run a page's build() without Superset (template P7), for a pack's golden test: every request
the build would send is recorded as (method, path, json) and answered by the dry-run Api, as on
an empty Superset that has the warehouse connection. Nothing is sent.

    from toolkit.dryrun import record
    requests = record(page.build)   # [(method, path, json), ...], the same on every run
"""

import contextlib
import io
import json
import re

from toolkit import api, page


class _PageDryRun(api.Api):
    """The dry-run Api, plus the answers a whole page build needs: the warehouse connection
    exists (id 1), the builder is user 1, and a chart-data query returns no rows."""

    def __init__(self):
        super().__init__(dry_run=True)
        # the page's checks read each chart's data through the session itself
        session_request = self.s.request

        def request(method, url, **kw):
            answer = session_request(method, url, **kw)
            if re.search(r"/api/v1/chart/\d+/data/", url):
                return api._DryRunResponse(200, {"result": [{"data": []}]})
            return answer

        self.s.request = request

    def find(self, resource, col, value):
        if resource == "database":
            self.recorded.append(("GET", f"/api/v1/database/ {col}={value}", None))
            return [{"id": 1, col: value}]
        return super().find(resource, col, value)

    def call(self, method, path, **kw):
        if method == "GET" and path.rstrip("/") == "/api/v1/me":
            self.recorded.append((method, path, None))
            return {"result": {"id": 1}}
        if method == "POST" and path == "/api/v1/chart/data":
            self.recorded.append((method, path, kw.get("json")))
            return {"result": [{"data": []}]}
        return super().call(method, path, **kw)


def record(build) -> list[tuple]:
    """The requests build() sends, in order. Raises if it exits with an error."""
    made = []

    def dry_api(*args, **kwargs):
        made.append(_PageDryRun())
        return made[-1]

    saved = page.Api
    page.Api = dry_api
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            rc = build()
    except SystemExit as exc:
        raise RuntimeError(f"the page build stopped: {exc.code}") from None
    finally:
        page.Api = saved
    if rc not in (0, None):
        raise RuntimeError(f"the page build returned {rc}")
    return [r for a in made for r in a.recorded]


def as_text(requests) -> str:
    """The requests as stable JSON lines, for a golden file."""
    return "".join(json.dumps(list(r), sort_keys=True) + "\n" for r in requests)
