"""The dashboard warm-up after each refresh (D53): every published dashboard's charts are
requested once, signed in as the read-only warm-up bot, with each page's default filters, so
Superset's shared chart-data cache holds them before the first visitor comes. It never fails the
refresh. No anonymous pass (template P5.R)."""

import io
import json
import logging
import os
import zipfile
from pathlib import Path

import dagster as dg
import pytest
import yaml

from data_dashboards import dashboard_warmup as w

ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])


def _qc(ds=99, filters=None):
    return {"datasource": {"id": ds, "type": "table"}, "force": False,
            "queries": [{"columns": ["a"], "metrics": ["count"], "filters": list(filters or []),
                         "time_range": "No filter", "row_limit": 10}],
            "form_data": {"viz_type": "table", "slice_id": 7, "datasource": f"{ds}__table"},
            "result_format": "json", "result_type": "full"}


def _bundle(tmp_path, dashboards):
    """dashboards: {uuid: (title, {chart name: query_context})}, as Superset exports them."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for d_uuid, (title, charts) in dashboards.items():
            position = {}
            for i, (name, qc) in enumerate(charts.items()):
                c_uuid = f"{d_uuid}-c{i}"
                z.writestr(f"export/charts/{name}_{i}.yaml", yaml.safe_dump(
                    {"slice_name": name, "uuid": c_uuid, "query_context": json.dumps(qc)}))
                position[f"CHART-{i}"] = {"type": "CHART", "meta": {"uuid": c_uuid}}
            position["ROOT_ID"] = {"type": "ROOT"}
            z.writestr(f"export/dashboards/{title}.yaml", yaml.safe_dump(
                {"dashboard_title": title, "uuid": d_uuid, "position": position}))
    folder = tmp_path / "assets"
    folder.mkdir()
    (folder / "dashboards.zip").write_bytes(buf.getvalue())
    return folder


def test_the_bundle_gives_each_dashboard_s_charts_by_uuid(tmp_path):
    folder = _bundle(tmp_path, {"u1": ("Risk", {"Open": _qc(), "Closed": _qc(5)}),
                                "u2": ("Health", {"Runs": _qc()})})
    bundle = w.load_bundle(folder)
    assert set(bundle) == {"u1", "u2"}
    assert set(bundle["u1"]) == {"u1-c0", "u1-c1"}
    assert bundle["u1"]["u1-c1"]["name"] == "Closed"
    assert bundle["u1"]["u1-c1"]["query_context"]["datasource"]["id"] == 5


def test_no_bundle_is_an_empty_one(tmp_path):
    assert w.load_bundle(tmp_path / "missing") == {}


def _native(fid, scope, values=None, time_range=None, col="severity"):
    extra = {}
    if values is not None:
        extra["filters"] = [{"col": col, "op": "IN", "val": values}]
    if time_range is not None:
        extra["time_range"] = time_range
    return {"id": fid, "filterType": "filter_select", "chartsInScope": scope,
            "defaultDataMask": {"extraFormData": extra, "filterState": {"value": values}}}


def test_the_payload_is_what_the_page_sends_with_its_default_filters():
    metadata = json.dumps({"native_filter_configuration": [
        _native("f1", [11, 12], ["critical", "high"]),
        _native("f2", [12], None),                       # no default: nothing applied
        _native("f3", [13], ["x"]),                      # another chart only
        _native("f4", [11], time_range="Last quarter"),
    ]})
    body = w.chart_payload(_qc(ds=99, filters=[{"col": "kind", "op": "==", "val": "sast"}]),
                           chart_id=11, dashboard_id=1, datasource="42__table",
                           json_metadata=metadata)
    assert body["datasource"] == {"id": 42, "type": "table"}
    assert body["form_data"]["slice_id"] == 11 and body["form_data"]["dashboardId"] == 1
    assert body["form_data"]["datasource"] == "42__table"
    q = body["queries"][0]
    assert q["filters"] == [{"col": "kind", "op": "==", "val": "sast"},
                            {"col": "severity", "op": "IN", "val": ["critical", "high"]}]
    assert q["time_range"] == "Last quarter"
    assert body["result_format"] == "json" and body["result_type"] == "full"
    assert body["force"] is False


def test_a_chart_outside_every_filter_s_scope_keeps_its_saved_query():
    metadata = json.dumps({"native_filter_configuration": [_native("f1", [12], ["high"])]})
    saved = _qc()
    body = w.chart_payload(saved, chart_id=11, dashboard_id=4, datasource="99__table",
                           json_metadata=metadata)
    assert body["queries"] == saved["queries"]


class FakeHttp:
    """Superset as the bot sees it: GET answers by path, POST records chart-data requests."""

    def __init__(self, gets, post_status=200, post_error=None, cache=True):
        self.gets, self.post_status, self.post_error = gets, post_status, post_error
        self.posts = []
        # A real shared cache answers is_cached on a repeat; cache=False never does.
        self.cache, self.seen = cache, set()

    def get(self, path):
        return self.gets.get(path, (404, None))

    def post(self, path, body):
        self.posts.append((path, body))
        if self.post_error:
            raise self.post_error
        status = self.post_status
        status = status(body) if callable(status) else status
        key = json.dumps(body, sort_keys=True)
        cached = self.cache and key in self.seen
        if status == 200:
            self.seen.add(key)
        return status, {"result": [{"is_cached": cached} for _ in body.get("queries") or []]}


def _superset(dashboards, uuids=False):
    """dashboards: {id: (uuid, {chart name: chart id}, json_metadata)}; uuids: the charts API
    returns each chart's uuid (bundle uuid <dashboard uuid>-c<position>)."""
    gets = {"/api/v1/dashboard/?q=(page_size:100)":
            (200, {"result": [{"id": d} for d in dashboards]})}
    for d, (uuid, charts, metadata) in dashboards.items():
        gets[f"/api/v1/dashboard/{d}"] = (200, {"result": {
            "id": d, "uuid": uuid, "published": True, "json_metadata": metadata}})
        gets[f"/api/v1/dashboard/{d}/charts"] = (200, {"result": [
            {"id": cid, "slice_name": name, "form_data": {"datasource": f"{cid + 100}__table"},
             **({"uuid": f"{uuid}-c{i}"} if uuids else {})}
            for i, (name, cid) in enumerate(charts.items())]})
    return gets


def _clock(step=0.0):
    t = {"now": 0.0}

    def clock():
        t["now"] += step
        return t["now"]
    return clock


def test_every_published_chart_is_requested_once(tmp_path):
    bundle = w.load_bundle(_bundle(tmp_path, {
        "u1": ("Risk", {"Open": _qc(), "Closed": _qc()}), "u4": ("Health", {"Runs": _qc()})}))
    http = FakeHttp(_superset({1: ("u1", {"Open": 11, "Closed": 12}, "{}"),
                               4: ("u4", {"Runs": 41}, "{}")}))
    summary = w.warm_up(http, bundle, deadline_seconds=600, clock=_clock(), parallel=2)
    assert summary.status == "success"
    assert (summary.dashboards, summary.charts, summary.warmed, summary.failed) == (2, 3, 3, 0)
    sent = sorted((b["form_data"]["dashboardId"], b["form_data"]["slice_id"]) for _, b in http.posts)
    # Each chart once, then the sample (all three here) once more to see the cache answer.
    assert sent == [(1, 11), (1, 11), (1, 12), (1, 12), (4, 41), (4, 41)]
    assert (summary.sampled, summary.cache_hits) == (3, 3)
    assert {p for p, _ in http.posts} == {"/api/v1/chart/data"}


def test_success_means_cache_hits_not_just_200s(tmp_path):
    bundle = w.load_bundle(_bundle(tmp_path, {"u1": ("Risk", {f"c{i}": _qc(ds=i) for i in range(8)})}))
    gets = _superset({1: ("u1", {f"c{i}": 10 + i for i in range(8)}, "{}")})
    summary = w.warm_up(FakeHttp(gets), bundle, deadline_seconds=600, clock=_clock(), parallel=2)
    assert (summary.status, summary.sampled, summary.cache_hits) == ("success", 5, 5)
    # Every request answered 200, but the repeats weren't served from the cache.
    summary = w.warm_up(FakeHttp(gets, cache=False), bundle, deadline_seconds=600,
                        clock=_clock(), parallel=2)
    assert (summary.status, summary.warmed, summary.sampled, summary.cache_hits) == (
        "uncached", 8, 5, 0)
    assert "cache hits 0 of 5" in summary.detail


def test_charts_are_matched_by_uuid_when_the_api_gives_it(tmp_path):
    bundle = w.load_bundle(_bundle(tmp_path, {"u1": ("Risk", {"Open": _qc(ds=1),
                                                              "Closed": _qc(ds=2)})}))
    # Renamed in Superset after the export: the uuid still finds its saved query.
    http = FakeHttp(_superset({1: ("u1", {"Open (renamed)": 11, "Closed": 12}, "{}")},
                              uuids=True))
    summary = w.warm_up(http, bundle, deadline_seconds=600, clock=_clock(), parallel=1)
    assert (summary.warmed, summary.skipped) == (2, 0)
    first = {b["form_data"]["slice_id"]: b["form_data"]["viz_type"] for _, b in http.posts}
    assert set(first) == {11, 12}


def test_without_a_uuid_a_name_shared_by_two_charts_is_skipped(tmp_path):
    folder = _bundle(tmp_path, {"u1": ("Risk", {"Open": _qc()})})
    bundle = w.load_bundle(folder)
    bundle["u1"]["other-uuid"] = {"name": "Open", "query_context": _qc(ds=3)}
    http = FakeHttp(_superset({1: ("u1", {"Open": 11}, "{}")}))
    summary = w.warm_up(http, bundle, deadline_seconds=600, clock=_clock(), parallel=1)
    assert (summary.warmed, summary.skipped) == (0, 1) and http.posts == []


def test_failures_and_errors_are_counted_never_raised(tmp_path):
    bundle = w.load_bundle(_bundle(tmp_path, {"u1": ("Risk", {"Open": _qc(), "Closed": _qc()})}))
    gets = _superset({1: ("u1", {"Open": 11, "Closed": 12}, "{}")})
    http = FakeHttp(gets, post_status=lambda b: 403 if b["form_data"]["slice_id"] == 12 else 200)
    summary = w.warm_up(http, bundle, deadline_seconds=600, clock=_clock(), parallel=1)
    assert (summary.status, summary.warmed, summary.failed) == ("partial", 1, 1)
    assert summary.codes == {"200": 1, "403": 1}
    broken = FakeHttp(gets, post_error=TimeoutError("read timed out"))
    summary = w.warm_up(broken, bundle, deadline_seconds=600, clock=_clock(), parallel=1)
    assert (summary.status, summary.warmed, summary.failed) == ("failed", 0, 2)
    assert summary.codes == {"TimeoutError": 2}


def test_the_deadline_stops_new_requests(tmp_path):
    bundle = w.load_bundle(_bundle(tmp_path, {"u1": ("Risk", {f"c{i}": _qc() for i in range(5)})}))
    http = FakeHttp(_superset({1: ("u1", {f"c{i}": 10 + i for i in range(5)}, "{}")}))
    # Each clock read moves 100 s on; a 250 s deadline leaves room for only a few requests.
    summary = w.warm_up(http, bundle, deadline_seconds=250, clock=_clock(100.0), parallel=1)
    assert summary.status == "partial" and summary.skipped > 0
    # Past the deadline no sample is re-requested either.
    assert len(http.posts) == summary.warmed + summary.failed < 5 and summary.sampled == 0


def test_a_bot_that_opens_no_dashboard_is_a_failed_warm_up(tmp_path):
    bundle = w.load_bundle(_bundle(tmp_path, {"u1": ("Risk", {"Open": _qc()})}))
    for listing in ((200, {"result": []}), (401, None), (403, None)):
        http = FakeHttp({"/api/v1/dashboard/?q=(page_size:100)": listing})
        summary = w.warm_up(http, bundle, deadline_seconds=600, clock=_clock(), parallel=1)
        assert summary.status == "failed" and http.posts == []
        assert "opens no dashboard" in summary.detail


def test_no_bundle_warms_nothing():
    http = FakeHttp(_superset({1: ("u1", {"Open": 11}, "{}")}))
    summary = w.warm_up(http, {}, deadline_seconds=600, clock=_clock(), parallel=1)
    assert summary.status == "no_bundle" and http.posts == []


def test_a_chart_not_in_the_bundle_is_skipped(tmp_path):
    bundle = w.load_bundle(_bundle(tmp_path, {"u1": ("Risk", {"Open": _qc()})}))
    http = FakeHttp(_superset({1: ("u1", {"Open": 11, "Made in the UI": 12}, "{}"),
                               9: ("not-in-bundle", {"X": 91}, "{}")}))
    summary = w.warm_up(http, bundle, deadline_seconds=600, clock=_clock(), parallel=1)
    assert (summary.warmed, summary.skipped) == (1, 2)
    assert summary.status == "partial"


def test_the_log_carries_counts_and_codes_only(tmp_path, caplog):
    secretish = "SELECT very_private_column"
    bundle = w.load_bundle(_bundle(tmp_path, {"u1": ("Risk", {"Open": _qc(filters=[
        {"col": "x", "op": "==", "val": secretish}])})}))
    http = FakeHttp(_superset({1: ("u1", {"Open": 11}, "{}")}), post_status=500)
    with caplog.at_level(logging.DEBUG):
        summary = w.warm_up(http, bundle, deadline_seconds=600, clock=_clock(), parallel=1)
    text = " ".join(r.getMessage() for r in caplog.records) + summary.detail
    assert secretish not in text and "queries" not in text


def test_there_is_no_anonymous_client():
    assert not hasattr(w, "AnonymousHttp")
    assert w.SUPERSET_URL == "http://superset:8088"
    # Workers read a new generation within refresh_cache.CHECK_EVERY_SECONDS (15 s).
    assert w.SETTLE_SECONDS > 15 and w.DEADLINE_SECONDS <= 900 and w.PARALLEL <= 4


# Warmed as the warm-up bot (P-B3). No RLS, no per-user caching and no user Jinja on this
# instance, so a chart's cache key is the same for every reader.


def _signed_in_setup(tmp_path):
    bundle = w.load_bundle(_bundle(tmp_path, {
        "u1": ("Backlog", {"Open": _qc(ds=1), "Closed": _qc(ds=2)}),
        "u4": ("Health", {"Runs": _qc(ds=4)}),
        "u10": ("Executive", {"Trend": _qc(ds=10)}),
        "u11": ("Executive (preview)", {"Trend draft": _qc(ds=11)})}))
    signed = _superset({1: ("u1", {"Open": 11, "Closed": 12}, "{}"), 4: ("u4", {"Runs": 41}, "{}"),
                        10: ("u10", {"Trend": 101}, "{}"), 11: ("u11", {"Trend draft": 111}, "{}")})
    signed["/api/v1/dashboard/11"][1]["result"]["dashboard_title"] = "Executive (preview)"
    return bundle, FakeHttp(signed)


def test_every_published_dashboard_is_warmed_as_the_bot_but_no_preview(tmp_path):
    bundle, bot = _signed_in_setup(tmp_path)
    summary = w.warm_up(bot, bundle, deadline_seconds=600, clock=_clock(), parallel=1)
    assert sorted({b["form_data"]["slice_id"] for _, b in bot.posts}) == [11, 12, 41, 101]
    assert (summary.dashboards, summary.charts, summary.warmed) == (3, 4, 4)
    assert summary.signed_in_charts == 4 and summary.status == "success"
    assert "signed-in: 4 charts" in summary.detail


def test_without_a_bot_account_nothing_is_warmed_and_the_status_says_why(tmp_path):
    bundle, _ = _signed_in_setup(tmp_path)
    summary = w.warm_up(None, bundle, deadline_seconds=600, clock=_clock(), parallel=1,
                        signed_in_note="no warm-up account")
    assert (summary.status, summary.charts, summary.warmed) == ("failed", 0, 0)
    assert "signed-in: not warmed (no warm-up account)" in summary.detail


class FakeResponse:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def test_the_analyst_signs_in_with_the_password_in_the_body_only(monkeypatch, caplog):
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse(200, {"access_token": "tok-123"})

    monkeypatch.setattr(w.requests, "post", post)
    with caplog.at_level(logging.DEBUG):
        client, note = w.SignedInHttp.login("http://superset:8088", "legacy_analyst", "pw-secret",
                                            timeout=5)
    assert note is None and client is not None
    url, kwargs = calls[0]
    assert url == "http://superset:8088/api/v1/security/login"
    assert kwargs["json"] == {"username": "legacy_analyst", "password": "pw-secret",
                              "provider": "db", "refresh": False}
    assert kwargs["allow_redirects"] is False and kwargs["timeout"] == 5
    assert "pw-secret" not in url
    assert client.session.headers["Authorization"] == "Bearer tok-123"
    text = " ".join(r.getMessage() for r in caplog.records) + repr(client) + str(vars(client))
    assert "pw-secret" not in text and "tok-123" not in repr(client)


@pytest.mark.parametrize("response,expected", [
    (FakeResponse(401, {"message": "Not authorized"}), "sign-in refused (401)"),
    (FakeResponse(200, {}), "sign-in refused (no token)"),
])
def test_a_refused_sign_in_is_a_note_never_raised(monkeypatch, response, expected):
    monkeypatch.setattr(w.requests, "post", lambda url, **kwargs: response)
    client, note = w.SignedInHttp.login("http://superset:8088", "legacy_analyst", "pw", timeout=5)
    assert client is None and note == expected


def test_a_sign_in_error_is_a_note_never_raised(monkeypatch):
    def boom(url, **kwargs):
        raise ConnectionError("pw in a message? no")
    monkeypatch.setattr(w.requests, "post", boom)
    client, note = w.SignedInHttp.login("http://superset:8088", "legacy_analyst", "pw", timeout=5)
    assert client is None and note == "sign-in failed (ConnectionError)"


def test_the_run_signs_in_as_the_warmup_bot_with_its_own_secret(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    monkeypatch.setattr(w, "BUNDLE_DIR", tmp_path)
    monkeypatch.setattr(w, "read_secret", lambda name: seen.setdefault("secret", name) and "pw")
    monkeypatch.setattr(w.SignedInHttp, "login", classmethod(
        lambda cls, base, user, password, timeout=0: seen.update(user=user) or (None, "stub")))
    monkeypatch.setattr(w, "warm_up", lambda http, bundle, **kw: seen.update(kw, http=http)
                        or w.Summary("x"))
    w.run()
    assert seen["secret"] == "superset_warmup_password" and seen["user"] == "warmup_bot"
    assert seen["http"] is None and seen["signed_in_note"] == "stub"


@pytest.mark.parametrize("error", [w.SecretError("secret 'x' is not mounted"),
                                   PermissionError("permission denied"), IsADirectoryError("dir")])
def test_an_unreadable_bot_secret_is_a_note_never_raised(monkeypatch, tmp_path, error):
    seen = {}
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    monkeypatch.setattr(w, "BUNDLE_DIR", tmp_path)

    def read(name):
        raise error
    monkeypatch.setattr(w, "read_secret", read)
    monkeypatch.setattr(w, "warm_up", lambda http, bundle, **kw: seen.update(kw, http=http)
                        or w.Summary("x"))
    w.run()
    assert seen["http"] is None and seen["signed_in_note"] == "no warm-up account"


def test_the_deadline_also_stops_the_cache_repeats(tmp_path):
    bundle = w.load_bundle(_bundle(tmp_path, {"u1": ("Risk", {f"c{i}": _qc(ds=i) for i in range(5)})}))
    http = FakeHttp(_superset({1: ("u1", {f"c{i}": 10 + i for i in range(5)}, "{}")}))
    # Clock reads: the start, one per request (5), one before the repeats, then one per repeat:
    # the 10th read is past the deadline, so two repeats run and the rest don't.
    reads = {"n": 0}

    def clock():
        reads["n"] += 1
        return 0.0 if reads["n"] <= 9 else 1000.0
    summary = w.warm_up(http, bundle, deadline_seconds=600, clock=clock, parallel=1)
    assert summary.warmed == 5 and 0 < summary.sampled < 5


def test_signed_in_work_stops_a_minute_before_the_token_expires(tmp_path):
    bundle, bot = _signed_in_setup(tmp_path)
    bot.usable_until = 0.0              # the token has less than 60 s left from the start
    summary = w.warm_up(bot, bundle, deadline_seconds=600, clock=_clock(), parallel=1)
    assert bot.posts == [] and summary.warmed == 0 and summary.skipped >= 4


def test_the_token_lifetime_comes_from_its_exp_claim(monkeypatch):
    import base64
    payload = base64.urlsafe_b64encode(json.dumps({"exp": 1_000_900}).encode()).decode().rstrip("=")
    token = f"h.{payload}.s"
    monkeypatch.setattr(w.time, "time", lambda: 1_000_000.0)
    monkeypatch.setattr(w.time, "monotonic", lambda: 50.0)
    client = w.SignedInHttp("http://superset:8088", token, timeout=5)
    assert client.usable_until == 50.0 + 900 - 60
    unknown = w.SignedInHttp("http://superset:8088", "not-a-jwt", timeout=5)
    assert unknown.usable_until == 50.0 + 15 * 60 - 60  # Superset's default lifetime


def test_only_integer_dashboard_ids_reach_a_url(tmp_path):
    bundle = w.load_bundle(_bundle(tmp_path, {"u1": ("Risk", {"Open": _qc()})}))
    gets = _superset({1: ("u1", {"Open": 11}, "{}")})
    gets["/api/v1/dashboard/?q=(page_size:100)"] = (200, {"result": [
        {"id": 1}, {"id": "1/../../security"}, {"id": True}, {"id": 2.0}, {}]})
    http = FakeHttp(gets)
    asked = []
    original = http.get
    http.get = lambda path: asked.append(path) or original(path)
    w.warm_up(http, bundle, deadline_seconds=600, clock=_clock(), parallel=1)
    assert all(p in ("/api/v1/dashboard/?q=(page_size:100)", "/api/v1/dashboard/1",
                     "/api/v1/dashboard/1/charts") for p in asked)


def test_user_jinja_in_a_bundle_dataset_skips_the_signed_in_pass(monkeypatch, tmp_path):
    folder = _bundle(tmp_path, {"u1": ("Risk", {"Open": _qc()})})
    with zipfile.ZipFile(folder / "dashboards.zip", "a") as z:
        z.writestr("export/datasets/warehouse/mine.yaml", yaml.safe_dump(
            {"table_name": "mine", "sql": "select * from t where owner = '{{ current_username() }}'"}))
    assert w.bundle_uses_user_jinja(folder) is True
    (tmp_path / "clean").mkdir()
    assert w.bundle_uses_user_jinja(_bundle(tmp_path / "clean", {"u1": ("Risk", {"Open": _qc()})})) is False
    seen = {}
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    monkeypatch.setattr(w, "BUNDLE_DIR", folder)
    monkeypatch.setattr(w, "read_secret", lambda name: "pw")
    monkeypatch.setattr(w.SignedInHttp, "login", classmethod(
        lambda cls, base, user, password, timeout=0: seen.update(login=True) or (object(), None)))
    monkeypatch.setattr(w, "warm_up", lambda http, bundle, **kw: seen.update(kw, http=http)
                        or w.Summary("x"))
    w.run()
    assert "login" not in seen and seen["http"] is None
    assert "per-user" in seen["signed_in_note"]


# The Dagster step


def test_the_warm_up_runs_after_the_generation_write_in_every_refresh():
    from data_dashboards import definitions as mod

    graph = mod.defs.resolve_asset_graph()
    key = dg.AssetKey(["platform", "dashboard_warmup"])
    assert dg.AssetKey(["platform", "dashboard_data_generation"]) in graph.get(key).parent_keys
    job = mod.defs.resolve_job_def(mod.REFRESH_JOB)
    assert key in job.asset_layer.selected_asset_keys
    assert key in set(mod.NON_SOURCE_KEYS)


class Recorder:
    def __init__(self, fail=False):
        self.rows, self.fail = [], fail

    def __call__(self, row):
        if self.fail:
            raise RuntimeError("warehouse down")
        self.rows.append(row)


def _materialize(monkeypatch, warm, recorder):
    from data_dashboards import definitions as mod

    monkeypatch.setattr(mod.dashboard_warmup_mod, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(mod.dashboard_warmup_mod, "run", warm)
    monkeypatch.setattr(mod, "record_warmup", recorder)
    with dg.instance_for_test() as instance:
        result = dg.materialize([mod.dashboard_warmup], instance=instance, raise_on_error=False)
        logs = [e.message or "" for e in instance.all_logs(result.run_id)]
    return result, logs


def test_the_step_records_a_status_row(monkeypatch):
    summary = w.Summary(status="success", dashboards=4, charts=94, warmed=94, failed=0,
                        skipped=0, codes={"200": 94}, seconds=12.5, sampled=5, cache_hits=5)
    rec = Recorder()
    result, _ = _materialize(monkeypatch, lambda: summary, rec)
    assert result.success
    (row,) = rec.rows
    assert row["status"] == "success" and row["warmed"] == 94 and row["run_id"] == result.run_id
    assert (row["sampled"], row["cache_hits"]) == (5, 5)


def test_the_step_never_fails_the_refresh(monkeypatch):
    def broken():
        raise RuntimeError("connection refused to http://superset:8088 token=abc")

    rec = Recorder()
    result, logs = _materialize(monkeypatch, broken, rec)
    assert result.success
    assert rec.rows[0]["status"] == "error" and rec.rows[0]["detail"] == "RuntimeError"
    assert not any("token=abc" in m for m in logs)
    # Even when the status row can't be written.
    result, _ = _materialize(monkeypatch, broken, Recorder(fail=True))
    assert result.success


def test_the_status_table_migration():
    sql = (Path(w.__file__).resolve().parent / "migrations"
           / "0000_core_baseline.sql").read_text()
    assert "CREATE TABLE ops.dashboard_warmup_runs" in sql
    for column in ("run_id", "status", "dashboards", "charts", "warmed", "failed", "skipped",
                   "sampled", "cache_hits", "seconds", "detail", "recorded_at"):
        assert column in sql
    assert "'uncached'" in sql


def test_the_readme_documents_the_shared_cache_and_the_warm_up():
    readme = (ROOT / "README.md").read_text()
    for text in ("superset_data_cache", "0700", "ops.dashboard_warmup_runs", "is_cached",
                 "12 minutes"):
        assert text in readme, text


def test_the_code_location_reads_the_dashboards_bundle_read_only():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    mount = "${INSTANCE_DIR:-./instance-example}/superset/assets:/opt/app/superset_assets:ro"
    holders = [n for n, s in compose["services"].items() if mount in (s.get("volumes") or [])]
    assert holders == ["pipelines"]
    assert w.BUNDLE_DIR == Path("/opt/app/superset_assets")


if __name__ == "__main__":
    pytest.main([__file__])
