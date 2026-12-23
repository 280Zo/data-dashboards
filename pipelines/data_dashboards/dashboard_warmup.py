"""Warm Superset's shared chart-data cache after each refresh (D53).

After the refresh writes a new dashboard data generation, Superset's cache is empty for it, so
the first visitor of each page would wait for every chart's query. This requests every chart of
every published dashboard once, with the page's default filters, so their results are cached
before anyone comes.

It signs in as the read-only warm-up bot (SUPERSET_WARMUP_USER, default warmup_bot; password
from the superset_warmup_password secret, held in memory only; analyst_access.py gives it read
access to platform dashboards and nothing else). This instance has no row-level security and no
per-user caching, and Jinja macros such as filter_values, url_param, get_filters or
get_time_filter vary per request, not per user, so a chart's cache key is the same for every
reader. If a bundle dataset uses a per-user macro (current_user*, current_username), nothing is
warmed. Without the secret, or when Superset refuses the sign-in, nothing is warmed either; the
status is failed and its detail says why. Work stops a minute before the bot's token expires.

The queries come from the exported dashboards Superset imports at startup (the instance's
superset/assets bundle, mounted read-only); chart and dashboard ids, datasets and filter
defaults come from Superset's API. Logs and the status row hold counts, status codes and error
classes only: never the password or the token.
"""

import base64
import json
import logging
import os
import re
import time
import zipfile
from collections import Counter
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

import requests
import yaml

from .framework.secrets import SecretError, read_secret

log = logging.getLogger(__name__)
WARMUP_USER = os.environ.get("SUPERSET_WARMUP_USER", "warmup_bot")
WARMUP_SECRET = "superset_warmup_password"
LOGIN_PATH = "/api/v1/security/login"
# Superset's default access-token lifetime (JWT_ACCESS_TOKEN_EXPIRES), when a token has no exp.
TOKEN_SECONDS = 15 * 60
TOKEN_MARGIN = 60
_USER_JINJA = re.compile(r"\b(current_user\w*|current_username)\s*\(")

SUPERSET_URL = os.environ.get("SUPERSET_URL", "http://superset:8088")
BUNDLE_DIR = Path("/opt/app/superset_assets")
# Superset workers read a new generation within refresh_cache.CHECK_EVERY_SECONDS (15 s); a
# result cached before that would land in the old generation's folder.
SETTLE_SECONDS = 20
# The whole warm-up stops starting requests after this; each request may take REQUEST_TIMEOUT.
DEADLINE_SECONDS = 600
REQUEST_TIMEOUT = 120
# Parallel chart requests: a dashboard's charts load in parallel in a browser too, but fewer
# here so a visitor arriving meanwhile still gets a worker.
PARALLEL = 4
# After warming, this many warmed charts (spread over the list) are requested again: a cached
# answer (is_cached on every query) shows visitors will be served from the cache.
SAMPLE = 5
LIST_PATH = "/api/v1/dashboard/?q=(page_size:100)"
DATA_PATH = "/api/v1/chart/data"


@dataclass
class Summary:
    status: str
    dashboards: int = 0
    charts: int = 0
    warmed: int = 0
    failed: int = 0
    skipped: int = 0
    codes: dict = field(default_factory=dict)
    seconds: float = 0.0
    sampled: int = 0
    cache_hits: int = 0
    signed_in_charts: int = 0
    signed_in_note: str | None = None

    @property
    def detail(self) -> str:
        codes = ", ".join(f"{k}: {v}" for k, v in sorted(self.codes.items()))
        signed = (f"signed-in: {self.signed_in_charts} charts" if self.signed_in_note is None
                  else f"signed-in: not warmed ({self.signed_in_note})")
        return (f"{self.status}; responses {codes or 'none'}; "
                f"cache hits {self.cache_hits} of {self.sampled}; {signed}")


def load_bundle(folder: Path) -> dict[str, dict[str, dict]]:
    """{dashboard uuid: {chart uuid: {"name", "query_context"}}} from every export zip in
    `folder`. A missing folder or zip gives {}."""
    out: dict[str, dict[str, dict]] = {}
    for path in sorted(Path(folder).glob("*.zip")) if Path(folder).is_dir() else []:
        with zipfile.ZipFile(path) as z:
            charts, dashboards = {}, []
            for name in z.namelist():
                if not name.endswith(".yaml"):
                    continue
                if "/charts/" in name:
                    c = yaml.safe_load(z.read(name)) or {}
                    if c.get("uuid") and c.get("query_context"):
                        charts[c["uuid"]] = (c.get("slice_name"), json.loads(c["query_context"]))
                elif "/dashboards/" in name:
                    dashboards.append(yaml.safe_load(z.read(name)) or {})
            for d in dashboards:
                found = out.setdefault(d.get("uuid"), {})
                for node in (d.get("position") or {}).values():
                    if isinstance(node, dict) and node.get("type") == "CHART":
                        c_uuid = (node.get("meta") or {}).get("uuid")
                        if c_uuid in charts:
                            chart_name, qc = charts[c_uuid]
                            found[c_uuid] = {"name": chart_name, "query_context": qc}
    return out


def bundle_uses_user_jinja(folder: Path) -> bool:
    """Whether a dataset in the export uses a per-user Jinja macro (current_user*,
    current_username): then a chart's cache key could differ per reader."""
    for path in sorted(Path(folder).glob("*.zip")) if Path(folder).is_dir() else []:
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                if "/datasets/" in name and name.endswith(".yaml"):
                    sql = (yaml.safe_load(z.read(name)) or {}).get("sql") or ""
                    if _USER_JINJA.search(str(sql)):
                        return True
    return False


def _saved_query(saved: dict[str, dict], chart: dict) -> dict | None:
    """A live chart's saved query: by uuid when the API gives one, else by name when exactly
    one chart of the dashboard's export has it."""
    if chart.get("uuid") in saved:
        return saved[chart["uuid"]]["query_context"]
    named = [s for s in saved.values() if s["name"] == chart.get("slice_name")]
    return named[0]["query_context"] if len(named) == 1 else None


def _defaults_for(json_metadata: str | None, chart_id: int) -> tuple[list, str | None]:
    """The filters and time range the page's native filter defaults add to one chart, in the
    filters' configured order (as the page merges them)."""
    try:
        config = json.loads(json_metadata or "{}").get("native_filter_configuration") or []
    except ValueError:
        return [], None
    filters, time_range = [], None
    for f in config:
        scope = f.get("chartsInScope")
        if scope is not None and chart_id not in scope:
            continue
        extra = (f.get("defaultDataMask") or {}).get("extraFormData") or {}
        filters += [x for x in extra.get("filters") or [] if isinstance(x, dict)]
        if extra.get("time_range"):
            time_range = extra["time_range"]
    return filters, time_range


def chart_payload(query_context: dict, chart_id: int, dashboard_id: int, datasource: str,
                  json_metadata: str | None) -> dict:
    """The chart-data request the page sends for one chart: its saved query on the live
    dataset, inside the dashboard (Superset checks the bot's access through it), with the
    page's default filters."""
    body = json.loads(json.dumps(query_context))
    ds_id = int(str(datasource).split("__", 1)[0])
    body["datasource"] = {"id": ds_id, "type": "table"}
    body["form_data"] = {**(body.get("form_data") or {}), "slice_id": chart_id,
                         "dashboardId": dashboard_id, "datasource": datasource}
    body["result_format"], body["result_type"], body["force"] = "json", "full", False
    filters, time_range = _defaults_for(json_metadata, chart_id)
    for q in body.get("queries") or []:
        if filters:
            q["filters"] = list(q.get("filters") or []) + filters
        if time_range:
            q["time_range"] = time_range
    return body


class _Http:
    """Superset over HTTP; SignedInHttp adds the bot's token."""

    def __init__(self, base: str = SUPERSET_URL, timeout: float = REQUEST_TIMEOUT):
        self.base, self.timeout = base.rstrip("/"), timeout
        self.session = requests.Session()

    def get(self, path: str):
        r = self.session.get(self.base + path, timeout=self.timeout, allow_redirects=False)
        try:
            return r.status_code, r.json() if r.status_code == 200 else None
        except ValueError:
            return r.status_code, None

    def post(self, path: str, body: dict):
        # One connection per request: never retried.
        r = requests.post(self.base + path, json=body, timeout=self.timeout,
                          allow_redirects=False, headers={"Connection": "close"})
        try:
            return r.status_code, r.json() if r.status_code == 200 else None
        except ValueError:
            return r.status_code, None


def _token_seconds(token: str) -> float:
    """Seconds the token is valid for, from its exp claim (no signature check: this only paces
    our own requests); Superset's default when it can't be read."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return float(claims["exp"]) - time.time()
    except Exception:  # noqa: BLE001 (not a JWT we can read)
        return TOKEN_SECONDS


class SignedInHttp(_Http):
    """Superset over HTTP as the warm-up bot: a JWT from one sign-in, kept in this object's
    session headers only (never logged, never in repr). usable_until: the monotonic time signed-in
    work stops, a minute before the token expires."""

    def __init__(self, base: str, token: str, timeout: float = REQUEST_TIMEOUT):
        super().__init__(base, timeout)
        self.session.headers["Authorization"] = f"Bearer {token}"
        self.usable_until = time.monotonic() + _token_seconds(token) - TOKEN_MARGIN

    def __repr__(self) -> str:
        return f"SignedInHttp({self.base!r}, signed in)"

    @classmethod
    def login(cls, base: str, username: str, password: str,
              timeout: float = REQUEST_TIMEOUT) -> tuple["SignedInHttp | None", str | None]:
        """(client, None), or (None, why) with no secret in the reason."""
        try:
            r = requests.post(base.rstrip("/") + LOGIN_PATH, timeout=timeout, allow_redirects=False,
                              headers={"Connection": "close"},
                              json={"username": username, "password": password, "provider": "db",
                                    "refresh": False})
        except Exception as exc:  # noqa: BLE001 (a note, never raised)
            return None, f"sign-in failed ({type(exc).__name__})"
        if r.status_code != 200:
            return None, f"sign-in refused ({r.status_code})"
        try:
            token = (r.json() or {}).get("access_token")
        except ValueError:
            token = None
        if not token:
            return None, "sign-in refused (no token)"
        return cls(base, token, timeout), None

    def post(self, path: str, body: dict):
        r = requests.post(self.base + path, json=body, timeout=self.timeout, allow_redirects=False,
                          headers={"Connection": "close",
                                   "Authorization": self.session.headers["Authorization"]})
        try:
            return r.status_code, r.json() if r.status_code == 200 else None
        except ValueError:
            return r.status_code, None


def _plan(http, bundle, skip_ids: frozenset = frozenset(), skip_previews: bool = False
          ) -> tuple[list[dict] | None, int, int, set]:
    """(chart requests, dashboards, charts not in the bundle, dashboard ids listed); None when
    the client sees no dashboard."""
    status, listing = http.get(LIST_PATH)
    # Only whole-number ids go into a URL (never a string, a bool or a float from the answer).
    ids = [d["id"] for d in (listing or {}).get("result") or []
           if isinstance(d, dict) and type(d.get("id")) is int] if status == 200 else []
    if not ids:
        return None, 0, 0, set()
    requests_, skipped, dashboards = [], 0, 0
    for d in ids:
        if d in skip_ids:
            continue
        s1, dash = http.get(f"/api/v1/dashboard/{d}")
        s2, charts = http.get(f"/api/v1/dashboard/{d}/charts")
        if s1 != 200 or s2 != 200 or not dash or not charts:
            continue
        meta = dash["result"]
        if not meta.get("published", True):
            continue
        # A page builder's unpublished copy, "<title> (preview)": never warmed.
        if skip_previews and (meta.get("dashboard_title") or "").rstrip().lower().endswith(" (preview)"):
            continue
        dashboards += 1
        saved = bundle.get(meta.get("uuid"), {})
        for c in charts["result"]:
            qc = _saved_query(saved, c)
            datasource = (c.get("form_data") or {}).get("datasource")
            if qc is None or not datasource:
                skipped += 1
                continue
            requests_.append(chart_payload(qc, c["id"], d, datasource, meta.get("json_metadata")))
    return requests_, dashboards, skipped, set(ids)


def warm_up(http, bundle: dict, deadline_seconds: float = DEADLINE_SECONDS,
            clock: Callable[[], float] = time.monotonic, parallel: int = PARALLEL,
            signed_in_note: str | None = "no warm-up account") -> Summary:
    """http: the warm-up bot's client, or None when there is none (signed_in_note says why)."""
    started = clock()
    if not bundle:
        return Summary(status="no_bundle")
    if http is None:
        return Summary(status="failed", signed_in_note=signed_in_note)
    mine, dashboards, skipped, _ = _plan(http, bundle, skip_previews=True)
    if not mine:
        return Summary(status="failed", dashboards=dashboards, skipped=skipped,
                       seconds=round(clock() - started, 1),
                       signed_in_note="the warm-up bot opens no dashboard chart")
    planned = [(http, body) for body in mine]
    signed_charts, note = len(planned), None
    codes: Counter = Counter()

    warmed_bodies: list[tuple] = []

    def send(job):
        client, body = job
        try:
            status, _ = client.post(DATA_PATH, body)
        except Exception as exc:  # noqa: BLE001 (counted by class, never raised)
            return type(exc).__name__
        if status == 200:
            warmed_bodies.append(job)
        return str(status)

    def expiring(client) -> bool:
        until = getattr(client, "usable_until", None)
        return until is not None and clock() >= until

    pending, sent, expired = list(planned), 0, 0
    with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
        running = set()
        while pending or running:
            while pending and len(running) < parallel and clock() - started < deadline_seconds:
                job = pending.pop(0)
                if expiring(job[0]):
                    expired += 1      # the bot's token has under a minute left
                    continue
                running.add(pool.submit(send, job))
                sent += 1
            if not running:
                break
            done, running = wait(running, return_when=FIRST_COMPLETED)
            for f in done:
                codes[f.result()] += 1
    charts = len(planned) + skipped           # every chart on the open dashboards
    warmed = codes.get("200", 0)
    failed = sent - warmed
    skipped += len(pending) + expired         # not in the bundle, past the deadline, or expiring
    sampled, hits = 0, 0
    if warmed_bodies and clock() - started < deadline_seconds:
        step = max(1, len(warmed_bodies) // SAMPLE)
        for client, body in warmed_bodies[::step][:SAMPLE]:
            if clock() - started >= deadline_seconds:
                break
            if expiring(client):
                continue
            sampled += 1
            hits += _cache_hit(client, body)
    if warmed == 0:
        status = "failed"
    elif warmed < charts or sampled == 0:
        status = "partial"
    elif hits == sampled:
        status = "success"
    elif hits == 0:
        status = "uncached"
    else:
        status = "partial"
    summary = Summary(status=status, dashboards=dashboards, charts=charts, warmed=warmed,
                      failed=failed, skipped=skipped, codes=dict(codes),
                      seconds=round(clock() - started, 1), sampled=sampled, cache_hits=hits,
                      signed_in_charts=signed_charts, signed_in_note=note)
    log.info("Dashboard warm-up: %s dashboards, %s charts, %s warmed, %s failed, %s skipped (%s)",
             summary.dashboards, summary.charts, warmed, failed, skipped, summary.detail)
    return summary


def _cache_hit(http, body: dict) -> bool:
    """Whether a repeat of a warmed request is answered from the cache (every query)."""
    try:
        status, answer = http.post(DATA_PATH, body)
    except Exception:  # noqa: BLE001 (a miss)
        return False
    results = (answer or {}).get("result") or [] if status == 200 else []
    return bool(results) and all(r.get("is_cached") is True for r in results)


def _warmup_client() -> tuple["SignedInHttp | None", str | None]:
    """The warm-up bot signed in, or (None, why). An unreadable secret is a note, never an
    error: the warm-up then reports failed with the reason."""
    try:
        password = read_secret(WARMUP_SECRET)
    except (SecretError, OSError):
        password = ""
    if not password:
        return None, "no warm-up account"
    client, note = SignedInHttp.login(SUPERSET_URL, WARMUP_USER, password)
    del password
    return client, note


def run() -> Summary:
    """The warm-up as the refresh runs it: after the settle wait, against Superset."""
    time.sleep(SETTLE_SECONDS)
    if bundle_uses_user_jinja(BUNDLE_DIR):
        signed_in, note = None, "a bundle dataset uses per-user Jinja, so cache keys could differ"
    else:
        signed_in, note = _warmup_client()
    return warm_up(signed_in, load_bundle(BUNDLE_DIR), signed_in_note=note)
