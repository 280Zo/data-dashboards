import json
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
import requests

from data_dashboards.framework.http import ApiError, RequestStats
from data_dashboards.framework.runs import CollectionRun
from data_dashboards.sources.hackerone import collect as mod

NOW = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)
NO_PERMISSION = "This API user does not have permission to access this resource"
IP_BLOCKED = "Your IP address is not on the allowlist"


class FakeClient:
    def __init__(self, fail=None, forbidden=(), handles=("acme",), missing_reports=(),
                 failing_reports=(), forbidden_detail=NO_PERMISSION, detail_errors=None,
                 dataset_errors=None, created_at="2026-11-01T00:00:00.000Z"):
        self.fail = fail or {}
        self.forbidden = set(forbidden)
        self.forbidden_detail = forbidden_detail
        self.handles = handles
        self.missing_reports = set(missing_reports)
        self.failing_reports = set(failing_reports)
        # program id -> exception for /programs/{id}
        self.detail_errors = detail_errors or {}
        # (path, program id) -> exception for program_records / billing_transactions
        self.dataset_errors = dataset_errors or {}
        self.created_at = created_at
        self.calls: list = []
        self._stats = RequestStats()

    def stats(self):
        return RequestStats(**vars(self._stats))

    def _maybe_fail(self, name):
        if name in self.fail:
            raise self.fail[name]

    def program_summaries(self):
        self._stats.requests += 1
        self._maybe_fail("programs")
        for i, h in enumerate(self.handles):
            yield {"id": str(i + 1), "type": "program", "attributes": {"handle": h}}

    def program(self, program_id):
        if program_id in self.detail_errors:
            raise self.detail_errors[program_id]
        handle = self.handles[int(program_id) - 1]
        return {"id": program_id, "type": "program",
                "attributes": {"handle": handle, "created_at": self.created_at, "detail": True}}

    def program_records(self, program_id, path, kind):
        self.calls.append(("program_records", path, program_id))
        err = self.dataset_errors.get((path, program_id))
        if err:
            raise err
        if kind == "object":
            return iter([{"id": program_id, "type": path}])
        return iter([{"id": f"{path}-{program_id}", "type": path}])

    def billing_transactions(self, program_id, year, month):
        self.calls.append(("billing_transactions", program_id, year, month))
        err = self.dataset_errors.get(("billing/transactions", program_id))
        if err:
            raise err
        return iter([{"id": int(f"{year}{month:02d}{program_id}")}])

    def bounty_suggestions(self, report_id):
        self.calls.append(("bounty_suggestions", report_id))
        err = self.dataset_errors.get(("bounty_suggestions", report_id))
        if err:
            raise err
        return iter([{"id": f"b{report_id}", "type": "bounty"}])

    def structured_scopes(self, program_id):
        yield {"id": f"s{program_id}", "type": "structured-scope"}
        self._maybe_fail("structured_scopes")

    def weaknesses(self, program_id):
        if "weaknesses" in self.forbidden:
            raise ApiError(403, "https://api.hackerone.com/v1/programs/1/weaknesses",
                           detail=self.forbidden_detail)
        yield {"id": f"w{program_id}", "type": "weakness"}

    def activities(self, handle, updated_after):
        self.calls.append(("activities", handle, updated_after))
        if ("activities", handle) in self.forbidden:
            raise ApiError(403, "https://api.hackerone.com/v1/incremental/activities",
                           detail=self.forbidden_detail)
        self._maybe_fail("activities")
        yield {"id": f"a1-{handle}", "type": "activity-comment",
               "attributes": {"report_id": 7, "updated_at": "2026-11-04T11:00:00.000Z"}}
        yield {"id": f"a2-{handle}", "type": "activity-bug-filed",
               "attributes": {"report_id": None, "updated_at": "2026-11-04T11:30:00.000Z"}}

    def report_listing(self, handle, since):
        self.calls.append(("changed_report_ids", handle, since))
        if ("reports_listing", handle) in self.forbidden:
            raise ApiError(403, "https://api.hackerone.com/v1/reports",
                           detail=self.forbidden_detail)
        return iter([{"id": "8", "type": "report", "attributes": {"listed": True}}])

    def report(self, report_id):
        self.calls.append(("report", report_id))
        self._maybe_fail("report")
        if report_id in self.missing_reports:
            raise ApiError(404, f"https://api.hackerone.com/v1/reports/{report_id}")
        if report_id in self.failing_reports:
            raise ApiError(500, f"https://api.hackerone.com/v1/reports/{report_id}")
        return {"id": report_id, "type": "report"}


class Store:
    def __init__(self):
        self.rows: dict[str, list] = {}
        self.listings: list = []
        self.cursors: dict = {}
        self.cursor_writes: list = []
        self.runs: dict[str, CollectionRun] = {}
        self.failed: list[str] = []
        self.known: dict[str, set] = {}
        self.events: list = []
        self.availability: list = []
        self.unavailable: dict[str, set] = {}
        self.store_calls: list = []


class FakeConn:
    def __init__(self, store):
        self.store = store

    def commit(self):
        self.store.events.append("commit")

    def rollback(self):
        self.store.events.append("rollback")


@pytest.fixture
def store(monkeypatch):
    s = Store()

    def store_raw(conn, source, dataset, rows):
        rows = list(rows)
        s.rows.setdefault(dataset, []).extend(rows)
        s.store_calls.append((dataset, len(rows)))
        return len(rows)

    def record_listing(conn, **kw):
        s.listings.append(kw)
        return []

    @contextmanager
    def collection_run(conn, run_id, source, dataset):
        run = CollectionRun(run_id, source, dataset)
        s.runs[dataset] = run
        try:
            yield run
        except Exception:
            s.failed.append(dataset)
            raise

    def set_cursor(conn, source, key, value):
        s.cursor_writes.append((key, value))
        s.events.append(("cursor", key))

    monkeypatch.setattr(mod, "store_raw", store_raw)
    monkeypatch.setattr(mod, "record_listing", record_listing)
    monkeypatch.setattr(mod, "collection_run", collection_run)
    monkeypatch.setattr(mod, "get_cursor", lambda conn, source, key: s.cursors.get(key))
    monkeypatch.setattr(mod, "set_cursor", set_cursor)
    monkeypatch.setattr(mod, "known_scopes", lambda conn, source, dataset: s.known.get(dataset, set()))
    monkeypatch.setattr(mod, "record_availability",
                        lambda conn, run_id, dataset, scope_id, markers:
                        s.availability.extend((dataset, scope_id, *m) for m in markers))
    monkeypatch.setattr(mod, "unavailable_records",
                        lambda conn, dataset, scope_id: s.unavailable.get(scope_id, set()))
    return s


def run(store, client):
    return mod.collect(FakeConn(store), client, "run1", NOW)


ELEVEN = {"billing_balance", "billing_transactions", "members", "audit_log", "allowed_reporters",
          "allowed_reporters_history", "hacker_invitations", "swag", "campaigns", "integrations",
          "common_responses"}


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_disabled_datasets_default_is_the_eleven(raw):
    assert mod.disabled_datasets(raw) == ELEVEN == mod.DEFAULT_DISABLED


@pytest.mark.parametrize("raw", ["none", " NONE "])
def test_disabled_datasets_none(raw):
    assert mod.disabled_datasets(raw) == frozenset()


def test_disabled_datasets_list():
    assert mod.disabled_datasets("swag, audit_log") == {"swag", "audit_log"}


@pytest.mark.parametrize("raw, named", [("nope", "nope"), ("reports", "reports"),
                                        ("swag,,audit_log", "''"), ("x" * 100, "x" * 63)])
def test_disabled_datasets_rejects(raw, named):
    with pytest.raises(ValueError, match="HACKERONE_DISABLED_DATASETS") as err:
        mod.disabled_datasets(raw)
    assert named in str(err.value) and "x" * 64 not in str(err.value)


def test_turned_off_datasets_make_no_requests_and_are_recorded(store):
    client = FakeClient()
    result = mod.collect(FakeConn(store), client, "run1", NOW, disabled=mod.DEFAULT_DISABLED)
    paths = {c[1] for c in client.calls if c[0] == "program_records"}
    off_paths = {d.path for d in mod.PROGRAM_DATASETS if d.name in ELEVEN}
    assert len(off_paths) == 10 and not paths & off_paths
    assert "triage_reviews" in paths and "bounty_table" in paths
    assert not [c for c in client.calls if c[0] == "billing_transactions"]
    for name in ELEVEN:
        assert (result[name]["status"], result[name]["error_class"]) == ("skipped", "turned_off")
    assert not [x for x in store.listings if x["dataset"] in ELEVEN]
    assert result["triage_reviews"]["status"] == "success"


def test_turned_off_datasets_never_mark_anything_gone(store):
    store.known = {"members": {"acme", "old-program"}}
    mod.collect(FakeConn(store), FakeClient(), "run1", NOW, disabled=frozenset({"members"}))
    assert not [x for x in store.listings if x["dataset"] == "members"]


def test_no_programs_still_shows_turned_off(store):
    store.known = {"programs": {"me"}}
    result = mod.collect(FakeConn(store), FakeClient(handles=()), "run1", NOW,
                         disabled=mod.DEFAULT_DISABLED)
    assert (result["swag"]["status"], result["swag"]["error_class"]) == ("skipped", "turned_off")
    assert (result["triage_reviews"]["status"], result["triage_reviews"]["error_class"]) == (
        "skipped", "no_programs")


def test_profile_picture_links_do_not_change_the_hash():
    from data_dashboards.framework.raw_store import content_hash

    def reporter(link):
        return {"id": "u1", "attributes": {"username": "x", "reputation": 7,
                                           "profile_picture": {"62x62": link}}}

    a, b = reporter("https://hackerone.com/a"), reporter("https://hackerone.com/b")
    assert content_hash("reporters", "u1", a, mod.VOLATILE_KEYS) == \
        content_hash("reporters", "u1", b, mod.VOLATILE_KEYS)

    def report(link):
        # Embedded users in reports and activities carry the same links.
        return {"id": "7", "relationships": {"reporter": {"data": reporter(link)}}}

    assert content_hash("reports", "7", report("https://hackerone.com/a"), mod.VOLATILE_KEYS) == \
        content_hash("reports", "7", report("https://hackerone.com/b"), mod.VOLATILE_KEYS)


def test_program_records_are_stored_without_their_member_list(store):
    client = FakeClient()
    client.program = lambda pid: {
        "id": pid, "type": "program",
        "attributes": {"handle": "acme", "created_at": "2026-11-01T00:00:00.000Z"},
        "relationships": {"members": {"data": [{"id": "m1", "type": "member"}]},
                          "structured_scopes": {"data": [{"id": "s1"}]}}}
    run(store, client)
    [row] = store.rows["programs"]
    assert "members" not in row["payload"]["relationships"]
    assert row["payload"]["relationships"]["structured_scopes"] == {"data": [{"id": "s1"}]}


PERSONAL = {"name": "Jane Doe", "bio": "about me", "location": "Earth",
            "website": "https://jane.example", "profile_picture": {"62x62": "https://x/p.png"}}


def _user(uid, **extra):
    return {"id": uid, "type": "user",
            "attributes": {"username": f"user{uid}", **PERSONAL, "user_type": "hacker",
                           "hackerone_triager": False, "disabled": False, "signal": 1.5,
                           "reputation": 7, "impact": 2.0,
                           "created_at": "2020-01-01T00:00:00.000Z", **extra}}


def _activity(aid, kind="activity-comment", **attributes):
    return {"id": aid, "type": kind,
            "attributes": {"report_id": 7, "updated_at": "2026-11-04T11:00:00.000Z",
                           **attributes},
            "relationships": {"actor": {"data": _user(f"act{aid}")},
                              "assigned_user": {"data": _user(f"asg{aid}")},
                              "removed_user": {"data": _user(f"rem{aid}")}}}


def _report():
    return {"id": "8", "type": "report",
            "attributes": {"title": "XSS"},
            "relationships": {
                "reporter": {"data": _user("r1")},
                "assignee": {"data": _user("as1")},
                "program": {"data": {"id": "1", "type": "program"}},
                "weakness": {"data": {"id": "w1", "type": "weakness",
                                      "attributes": {"name": "Cross-site Scripting"}}},
                "inboxes": {"data": [{"id": "i1", "type": "inbox",
                                      "attributes": {"name": "Main inbox"}}]},
                "summaries": {"data": [{"id": "sm1", "type": "report-summary",
                                        "relationships": {"user": {"data": _user("su1")}}}]},
                "activities": {"data": [
                    _activity("e1"),
                    _activity("e2", "activity-external-user-invited",
                              email="invitee@example.com"),
                    {"id": "e3", "type": "activity-group-assigned-to-bug",
                     "relationships": {"group": {"data": {
                         "id": "g1", "type": "group", "attributes": {"name": "Triage team"}}}}}]}}}


def _user_attrs(payload, *path):
    node = payload
    for step in path:
        node = node[step]
    return node["attributes"]


ROLE_FLAGS = {"user_type": "hacker", "hackerone_triager": False, "disabled": False,
              "signal": 1.5, "reputation": 7, "impact": 2.0,
              "created_at": "2020-01-01T00:00:00.000Z"}


def test_people_details_rule_on_a_report():
    report = _report()
    before = json.dumps(report, sort_keys=True)
    out = mod._without_people_details(report, "reports")
    assert json.dumps(report, sort_keys=True) == before  # input not mutated
    rel = out["relationships"]
    reporter = rel["reporter"]["data"]
    assert reporter["id"] == "r1" and reporter["type"] == "user"
    assert reporter["attributes"] == {"username": "userr1", **ROLE_FLAGS}
    assert rel["assignee"]["data"]["attributes"] == ROLE_FLAGS
    assert rel["assignee"]["data"]["id"] == "as1"
    summary_user = rel["summaries"]["data"][0]["relationships"]["user"]["data"]
    assert summary_user["attributes"] == ROLE_FLAGS and summary_user["id"] == "su1"
    e1, e2, e3 = rel["activities"]["data"]
    for act in (e1, e2):
        for role in ("actor", "assigned_user", "removed_user"):
            user = act["relationships"][role]["data"]
            assert user["attributes"] == ROLE_FLAGS and user["type"] == "user"
    assert "email" not in e2["attributes"] and e2["attributes"]["report_id"] == 7
    assert e3["relationships"]["group"]["data"]["attributes"] == {"name": "Triage team"}
    assert rel["weakness"]["data"]["attributes"] == {"name": "Cross-site Scripting"}
    assert rel["inboxes"]["data"][0]["attributes"] == {"name": "Main inbox"}
    assert out["attributes"] == {"title": "XSS"}


def test_people_details_rule_on_an_activity():
    activity = _activity("a9", "activity-report-collaborator-invited", email="c@example.com")
    out = mod._without_people_details(activity, "activities")
    assert "email" not in out["attributes"]
    assert "email" in activity["attributes"]  # input not mutated
    assert out["attributes"]["report_id"] == 7
    for role in ("actor", "assigned_user", "removed_user"):
        assert out["relationships"][role]["data"]["attributes"] == ROLE_FLAGS


def test_people_details_leaves_objects_without_a_user_type_alone():
    record = {"id": "8", "type": "report",
              "relationships": {"other": {"data": {"id": "x", "attributes": {
                  "name": "kept", "username": "kept", "bio": "kept"}}}}}
    assert mod._without_people_details(record, "reports") == record


def test_people_details_other_datasets_unchanged():
    user = _user("u1")
    assert mod._without_people_details(user, "thanks") == user


def test_reports_and_activities_are_stored_without_people_details(store):
    client = FakeClient()
    client.report = lambda rid: {**_report(), "id": rid}
    client.activities = lambda handle, since: iter(
        [_activity("a1", "activity-external-user-invited", email="i@example.com")])
    run(store, client)
    [activity] = store.rows["activities"]
    assert "email" not in activity["payload"]["attributes"]
    assert activity["payload"]["relationships"]["actor"]["data"]["attributes"] == ROLE_FLAGS
    reports = store.rows["reports"]
    assert reports
    for row in reports:
        rel = row["payload"]["relationships"]
        assert rel["reporter"]["data"]["attributes"] == {"username": "userr1", **ROLE_FLAGS}
        assert rel["assignee"]["data"]["attributes"] == ROLE_FLAGS
        assert "email" not in rel["activities"]["data"][1]["attributes"]


def test_people_detail_datasets_are_explicit():
    assert mod.PEOPLE_DETAIL_DATASETS == {"reports", "report_listings", "activities",
                                          "bounty_suggestions", "triage_reviews", "reporters"}
    assert mod.REPORTER_USERNAME_DATASETS == {"reports", "report_listings"}
    assert mod.OWN_USERNAME_DATASETS == {"reporters"}


def test_people_details_reporter_record_keeps_its_own_username_only():
    record = _user("u1", email="u1@example.com")
    record["relationships"] = {"other": {"data": _user("n1")}}
    before = json.dumps(record, sort_keys=True)
    out = mod._without_people_details(record, "reporters")
    assert json.dumps(record, sort_keys=True) == before
    assert out["id"] == "u1" and out["type"] == "user"
    assert out["attributes"] == {"username": "useru1", **ROLE_FLAGS}
    assert out["relationships"]["other"]["data"]["attributes"] == ROLE_FLAGS


def test_people_details_drops_user_email():
    out = mod._without_people_details(_user("u1", email="u1@example.com"), "activities")
    assert out["attributes"] == ROLE_FLAGS
    report = _report()
    report["relationships"]["reporter"]["data"]["attributes"]["email"] = "r@example.com"
    out = mod._without_people_details(report, "reports")
    assert out["relationships"]["reporter"]["data"]["attributes"] == {
        "username": "userr1", **ROLE_FLAGS}


@pytest.mark.parametrize("relationships", [None, {"reporter": {"data": None}},
                                           {"reporter": None}, {"reporter": {"data": "x"}}])
def test_people_details_report_without_a_reporter(relationships):
    report = {"id": "8", "type": "report", "attributes": {"title": "XSS"},
              "relationships": relationships}
    assert mod._without_people_details(report, "reports") == report


def test_people_details_top_level_user_record_in_activities():
    out = mod._without_people_details(_user("u1"), "activities")
    assert out == {"id": "u1", "type": "user", "attributes": ROLE_FLAGS}


def test_report_listings_are_stored_without_people_details(store):
    client = FakeClient()
    client.report_listing = lambda handle, since: iter([_report()])
    run(store, client)
    [row] = store.rows["report_listings"]
    rel = row["payload"]["relationships"]
    assert rel["reporter"]["data"]["attributes"] == {"username": "userr1", **ROLE_FLAGS}
    assert rel["assignee"]["data"]["attributes"] == ROLE_FLAGS
    assert "email" not in rel["activities"]["data"][1]["attributes"]


def test_bounty_suggestions_are_stored_without_people_details(store):
    client = FakeClient()
    client.bounty_suggestions = lambda rid: iter([
        {"id": f"b{rid}", "type": "bounty-suggestion",
         "relationships": {"user": {"data": _user("bs1")}}}])
    run(store, client)
    rows = store.rows["bounty_suggestions"]
    assert rows
    for row in rows:
        assert row["payload"]["relationships"]["user"]["data"]["attributes"] == ROLE_FLAGS


def test_triage_reviews_are_stored_without_people_details(store):
    client = FakeClient()
    original = client.program_records

    def program_records(pid, path, kind):
        if path == "triage_reviews":
            return iter([{"id": "t1", "type": "triage-review",
                          "relationships": {"reporter": {"data": _user("tr1")},
                                            "user": {"data": _user("tu1")}}}])
        return original(pid, path, kind)

    client.program_records = program_records
    run(store, client)
    [row] = store.rows["triage_reviews"]
    rel = row["payload"]["relationships"]
    assert rel["reporter"]["data"]["attributes"] == ROLE_FLAGS
    assert rel["user"]["data"]["attributes"] == ROLE_FLAGS


def test_reporters_are_stored_with_username_and_without_people_details(store):
    client = FakeClient()
    original = client.program_records

    def program_records(pid, path, kind):
        if path == "reporters":
            return iter([_user("u1", email="u1@example.com")])
        return original(pid, path, kind)

    client.program_records = program_records
    run(store, client)
    [row] = store.rows["reporters"]
    assert row["payload"] == {"id": "u1", "type": "user",
                              "attributes": {"username": "useru1", **ROLE_FLAGS}}


def test_collect_has_no_attachments_phase(store):
    import inspect

    assert "attachments" not in inspect.signature(mod.collect).parameters
    assert "attachments" not in run(store, FakeClient())
    assert not hasattr(mod, "ATTACHMENTS_PHASE")


def test_happy_path_runs_every_phase(store):
    result = run(store, FakeClient())
    assert set(result) == set(mod.TABLES)
    assert {v["status"] for v in result.values()} == {"success"}
    assert all("error_class" in v for v in result.values())
    assert ("activities:acme", "2026-11-04T11:30:00.000Z") in store.cursor_writes
    assert ("reports:acme", "2026-11-04T12:00:00Z") in store.cursor_writes


def test_cursor_not_advanced_when_phase_fails(store):
    client = FakeClient(fail={"report": ApiError(500, "x")})
    with pytest.raises(mod.CollectionFailed):
        run(store, client)
    assert "reports" in store.failed
    assert not any(k.startswith("reports:") for k, _ in store.cursor_writes)
    assert any(k.startswith("activities:") for k, _ in store.cursor_writes)


def test_listing_not_recorded_when_pagination_fails(store):
    client = FakeClient(fail={"structured_scopes": ApiError(502, "x")})
    with pytest.raises(mod.CollectionFailed):
        run(store, client)
    assert not [lst for lst in store.listings if lst["dataset"] == "structured_scopes"]
    assert "structured_scopes" not in store.rows


def test_403_on_weaknesses_marks_skipped_and_continues(store):
    result = run(store, FakeClient(forbidden={"weaknesses"}))
    assert result["weaknesses"]["status"] == "skipped"
    assert store.runs["weaknesses"].error_class == "not_entitled"
    assert result["reports"]["status"] == "success"


@pytest.mark.parametrize("detail", [IP_BLOCKED, None])
def test_other_403_on_weaknesses_fails_the_phase(store, detail):
    with pytest.raises(mod.CollectionFailed) as err:
        run(store, FakeClient(forbidden={"weaknesses"}, forbidden_detail=detail))
    assert err.value.failed == ["weaknesses"]
    assert store.runs["weaknesses"].status_override is None


def test_other_403_on_reports_listing_fails_the_phase(store):
    client = FakeClient(forbidden={("reports_listing", "acme")}, forbidden_detail=IP_BLOCKED)
    with pytest.raises(mod.CollectionFailed) as err:
        run(store, client)
    assert err.value.failed == ["reports"]


def test_permission_403_on_report_detail_is_skipped(store):
    client = FakeClient(fail={"report": ApiError(403, "x", detail=NO_PERMISSION)})
    result = run(store, client)
    assert result["reports"]["status"] == "success"


def test_other_403_on_report_detail_fails_the_phase(store):
    client = FakeClient(fail={"report": ApiError(403, "x", detail=IP_BLOCKED)})
    with pytest.raises(mod.CollectionFailed) as err:
        run(store, client)
    assert err.value.failed == ["reports"]


def test_reports_fetched_for_union_of_activity_and_filter_ids(store):
    client = FakeClient()
    run(store, client)
    assert {c[1] for c in client.calls if c[0] == "report"} == {"7", "8"}


def test_overlap_window_subtracts_10_minutes(store):
    store.cursors.update({"activities:acme": "2026-11-04T10:00:00Z",
                          "reports:acme": "2026-11-04T10:00:00.000Z"})
    client = FakeClient()
    run(store, client)
    assert ("activities", "acme", "2026-11-04T09:50:00Z") in client.calls
    assert ("changed_report_ids", "acme", "2026-11-04T09:50:00Z") in client.calls


def test_programs_failure_stops_everything(store):
    with pytest.raises(mod.CollectionFailed):
        run(store, FakeClient(fail={"programs": ApiError(500, "x")}))
    assert set(store.runs) == {"programs"}


def test_stats_delta_recorded_per_phase(store):
    run(store, FakeClient())
    assert store.runs["programs"].stats.requests == 1
    assert store.runs["reports"].stats.requests == 0


def test_raw_rows_scoped_by_handle(store):
    run(store, FakeClient())
    assert {r["scope_id"] for r in store.rows["reports"]} == {"acme"}
    assert {r["scope_id"] for r in store.rows["programs"]} == {"me"}


def test_missing_report_is_skipped_not_fatal(store):
    result = run(store, FakeClient(missing_reports={"7"}))
    assert result["reports"]["status"] == "success"
    assert [r["natural_id"] for r in store.rows["reports"]] == ["8"]
    assert ("reports:acme", "2026-11-04T12:00:00Z") in store.cursor_writes


def test_reports_listing_403_skips_that_program(store):
    result = run(store, FakeClient(handles=("acme", "beta"), forbidden={("reports_listing", "beta")}))
    assert result["reports"]["status"] == "success"
    assert ("reports:acme", "2026-11-04T12:00:00Z") in store.cursor_writes
    assert not any(k == "reports:beta" for k, _ in store.cursor_writes)


def test_reports_committed_per_program(store):
    client = FakeClient(handles=("acme", "beta"))
    original = client.report

    def report(report_id):
        # fail only while working on the second program
        if any(c == ("changed_report_ids", "beta", None) for c in client.calls):
            raise ApiError(500, "x")
        return original(report_id)

    client.report = report
    with pytest.raises(mod.CollectionFailed):
        run(store, client)
    i_cursor = store.events.index(("cursor", "reports:acme"))
    assert "commit" in store.events[i_cursor:]
    assert not any(k == "reports:beta" for k, _ in store.cursor_writes)


def test_expiring_attachment_urls_do_not_change_the_hash(store):
    from data_dashboards.framework.raw_store import content_hash

    client = FakeClient()
    client.report = lambda rid: {"id": rid, "type": "report", "relationships": {"attachments": {
        "data": [{"id": "a", "attributes": {"expiring_url": f"https://x.example/{rid}?sig=1"}}]}}}
    run(store, client)
    row = store.rows["reports"][0]
    stripped = {"id": row["natural_id"], "type": "report",
                "relationships": {"attachments": {"data": [{"id": "a", "attributes": {}}]}}}
    assert row["content_hash"] == content_hash("reports", row["natural_id"], stripped)
    assert "expiring_url" in row["payload"]["relationships"]["attachments"]["data"][0]["attributes"]


def test_activities_403_skips_that_program(store):
    client = FakeClient(handles=("acme", "beta"), forbidden={("activities", "beta")})
    result = run(store, client)
    assert result["activities"]["status"] == "success"
    assert ("activities:acme", "2026-11-04T11:30:00.000Z") in store.cursor_writes
    assert not any(k == "activities:beta" for k, _ in store.cursor_writes)
    assert {r["scope_id"] for r in store.rows["activities"]} == {"acme"}


def test_activities_403_on_every_program_is_not_entitled(store):
    result = run(store, FakeClient(forbidden={("activities", "acme")}))
    assert result["activities"]["status"] == "skipped"
    assert store.runs["activities"].error_class == "not_entitled"


def test_other_403_on_activities_fails_the_phase(store):
    client = FakeClient(forbidden={("activities", "acme")}, forbidden_detail=IP_BLOCKED)
    with pytest.raises(mod.CollectionFailed) as err:
        run(store, client)
    assert err.value.failed == ["activities"]


def test_dropped_program_gets_empty_complete_listing(store):
    store.known = {"structured_scopes": {"acme", "old"}, "weaknesses": {"old"}}
    run(store, FakeClient())
    empties = [(lst["dataset"], lst["scope_id"]) for lst in store.listings
               if lst["current"] == {} and lst["complete"]]
    assert sorted(empties) == [("structured_scopes", "old"), ("weaknesses", "old")]


# --- full review fixes 2026-11-04 ---

def scopes(store, dataset):
    return [r["scope_id"] for r in store.rows.get(dataset, [])]


def test_activities_error_in_one_program_keeps_the_others(store):
    client = FakeClient(handles=("acme", "beta"))
    original = client.activities

    def activities(handle, updated_after):
        if handle == "beta":
            raise ApiError(500, "x")
        return original(handle, updated_after)

    client.activities = activities
    with pytest.raises(mod.CollectionFailed) as err:
        run(store, client)
    assert err.value.failed == ["activities"]
    assert err.value.results["activities"]["error_class"] == "failed_programs:1"
    assert set(scopes(store, "activities")) == {"acme"}
    i = store.events.index(("cursor", "activities:acme"))
    assert "commit" in store.events[i:]
    assert not any(k == "activities:beta" for k, _ in store.cursor_writes)
    assert err.value.results["activities"]["new"] == 2


def test_reports_error_in_one_program_keeps_the_others(store):
    client = FakeClient(handles=("acme", "beta"))
    original = client.report_listing

    def listing(handle, since):
        if handle == "acme":
            raise RuntimeError("boom")
        return original(handle, since)

    client.report_listing = listing
    with pytest.raises(mod.CollectionFailed) as err:
        run(store, client)
    assert "reports" in err.value.failed
    assert err.value.results["reports"]["error_class"] == "failed_programs:1"
    assert set(scopes(store, "reports")) == {"beta"}
    assert ("reports:beta", "2026-11-04T12:00:00Z") in store.cursor_writes
    # later phases still ran for the program that worked
    assert set(scopes(store, "bounty_suggestions")) == {"7", "8"}


@pytest.mark.parametrize("error", [ApiError(404, "x"), ApiError(403, "x", detail=NO_PERMISSION)])
def test_program_detail_refused_keeps_the_summary(store, error):
    result = run(store, FakeClient(handles=("acme", "beta"), detail_errors={"2": error}))
    assert result["programs"]["status"] == "success"
    beta = next(r["payload"] for r in store.rows["programs"] if r["natural_id"] == "2")
    assert "detail" not in beta["attributes"]
    assert "beta" in scopes(store, "structured_scopes")
    [lst] = [x for x in store.listings if x["dataset"] == "programs"]
    assert lst["complete"] and set(lst["current"]) == {"1", "2"}


def test_program_detail_error_skips_that_program(store):
    store.known = {"structured_scopes": {"acme", "beta"}}
    client = FakeClient(handles=("acme", "beta"), detail_errors={"2": ApiError(500, "x")})
    with pytest.raises(mod.CollectionFailed) as err:
        run(store, client)
    assert err.value.failed == ["programs"]
    assert err.value.results["programs"]["error_class"] == "failed_programs:1"
    assert [r["natural_id"] for r in store.rows["programs"]] == ["1"]
    [lst] = [x for x in store.listings if x["dataset"] == "programs"]
    assert lst["complete"] is False
    assert set(scopes(store, "structured_scopes")) == {"acme"}
    # beta wasn't read, so its scopes aren't declared gone
    assert not [x for x in store.listings if x["scope_id"] == "beta"]
    assert err.value.results["structured_scopes"]["status"] == "success"


def test_skipped_programs_are_counted_in_the_run_record(store):
    client = FakeClient(handles=("acme", "beta"))
    original = client.weaknesses

    def weaknesses(program_id):
        if program_id == "2":
            raise ApiError(403, "x", detail=NO_PERMISSION)
        return original(program_id)

    client.weaknesses = weaknesses
    result = run(store, client)
    assert (result["weaknesses"]["status"], result["weaknesses"]["error_class"]) == (
        "success", "denied_programs:1")


def test_report_listings_are_stored(store):
    run(store, FakeClient())
    [row] = store.rows["report_listings"]
    assert (row["natural_id"], row["scope_id"]) == ("8", "acme")
    assert row["payload"]["attributes"] == {"listed": True}


def test_unavailable_report_is_marked(store):
    store.unavailable = {"acme": {"8"}}
    run(store, FakeClient(missing_reports={"7"}))
    assert ("reports", "acme", "7", "unavailable", 404) in [a[:5] for a in store.availability]
    # a report that was unavailable and is back gets an 'available' marker
    assert ("reports", "acme", "8", "available", 200) in [a[:5] for a in store.availability]


def test_program_datasets_are_listed_per_program(store):
    client = FakeClient(handles=("acme", "beta"))
    run(store, client)
    for spec in mod.PROGRAM_DATASETS:
        assert set(scopes(store, spec.name)) == {"acme", "beta"}, spec.name
        listed = [x for x in store.listings if x["dataset"] == spec.name]
        assert [(x["scope_id"], x["complete"]) for x in listed] == [("acme", True), ("beta", True)]
    paths = {c[1] for c in client.calls if c[0] == "program_records"}
    assert {"swag", "thanks", "reporters", "allowed_reporters", "allowed_reporters_history",
            "audit_log", "cve_requests", "campaigns", "bounty_table", "scope_exclusions",
            "triage_reviews", "common_responses", "hacker_invitations", "members",
            "integrations", "billing/balance"} <= paths


def test_program_dataset_403_marks_only_that_dataset(store):
    client = FakeClient(dataset_errors={("audit_log", "1"): ApiError(403, "x", detail=NO_PERMISSION)})
    result = run(store, client)
    assert (result["audit_log"]["status"], result["audit_log"]["error_class"]) == (
        "skipped", "not_entitled")
    assert result["swag"]["status"] == "success"


ROLE_403S = [ApiError(403, "x", detail="You are not authorized to view the audit log"),
             ApiError(403, "x", detail="Missing PERMISSION: program management"),
             ApiError(403, "x", title="Forbidden", detail=None)]


@pytest.mark.parametrize("error", ROLE_403S)
def test_role_gated_dataset_403_with_permission_wording_is_not_entitled(store, error):
    client = FakeClient(dataset_errors={("audit_log", "1"): error,
                                        ("billing/transactions", "1"): error})
    result = run(store, client)
    for dataset in ("audit_log", "billing_transactions"):
        assert (result[dataset]["status"], result[dataset]["error_class"]) == (
            "skipped", "not_entitled"), dataset


@pytest.mark.parametrize("error", ROLE_403S[:1])
def test_permission_wording_is_not_widened_for_other_datasets(store, error):
    client = FakeClient(handles=("acme",))
    client.weaknesses = lambda program_id: (_ for _ in ()).throw(error)
    with pytest.raises(mod.CollectionFailed) as err:
        run(store, client)
    assert err.value.failed == ["weaknesses"]


def test_role_gated_dataset_other_403_still_fails(store):
    client = FakeClient(dataset_errors={("audit_log", "1"): ApiError(403, "x", detail=IP_BLOCKED)})
    with pytest.raises(mod.CollectionFailed) as err:
        run(store, client)
    assert err.value.failed == ["audit_log"]


def test_bounty_table_404_is_an_empty_complete_listing(store):
    run(store, FakeClient(dataset_errors={("bounty_table", "1"): ApiError(404, "x")}))
    [lst] = [x for x in store.listings if x["dataset"] == "bounty_table"]
    assert (lst["current"], lst["complete"]) == ({}, True)


def test_billing_transactions_backfill_by_month_then_follow_the_cursor(store):
    first = FakeClient(created_at="2026-09-15T00:00:00.000Z")
    run(store, first)
    assert [(c[2], c[3]) for c in first.calls if c[0] == "billing_transactions"] == [
        (2026, 9), (2026, 10), (2026, 11)]
    assert ("billing_transactions:acme", "2026-11") in store.cursor_writes
    assert {r["scope_id"] for r in store.rows["billing_transactions"]} == {
        "acme:2026-09", "acme:2026-10", "acme:2026-11"}
    store.cursors["billing_transactions:acme"] = "2026-10"
    client = FakeClient()
    run(store, client)
    months = [(c[2], c[3]) for c in client.calls if c[0] == "billing_transactions"]
    assert months == [(2026, 10), (2026, 11)]


def billing_months(client):
    return [(c[2], c[3]) for c in client.calls if c[0] == "billing_transactions"]


def test_billing_transactions_run_after_reports_and_bounty_suggestions(store):
    run(store, FakeClient())
    order = list(store.runs)
    assert order.index("billing_transactions") > order.index("reports")
    assert order.index("billing_transactions") > order.index("bounty_suggestions")


def test_billing_transactions_months_per_run_are_capped_and_resume(store, monkeypatch):
    monkeypatch.delenv("HACKERONE_TRANSACTION_MONTHS_PER_RUN", raising=False)
    client = FakeClient(created_at="2020-01-10T00:00:00.000Z")
    run(store, client)
    months = billing_months(client)
    assert months == [(2020, m) for m in range(1, 13)]
    assert store.cursor_writes[-1] == ("billing_transactions:acme", "2020-12")
    store.cursors["billing_transactions:acme"] = "2020-12"
    monkeypatch.setenv("HACKERONE_TRANSACTION_MONTHS_PER_RUN", "3")
    client = FakeClient(created_at="2020-01-10T00:00:00.000Z")
    run(store, client)
    assert billing_months(client) == [(2020, 12), (2021, 1), (2021, 2)]


@pytest.mark.parametrize("value", ["0", "-2", "many", "1000"])
def test_invalid_months_per_run_fails_the_phase(store, monkeypatch, value):
    monkeypatch.setenv("HACKERONE_TRANSACTION_MONTHS_PER_RUN", value)
    client = FakeClient()
    with pytest.raises(mod.CollectionFailed) as err:
        run(store, client)
    assert err.value.failed == ["billing_transactions"]
    assert err.value.results["billing_transactions"]["error_class"] == "invalid_configuration"
    assert billing_months(client) == []


def test_billing_transactions_404_is_not_entitled(store):
    client = FakeClient(dataset_errors={("billing/transactions", "1"): ApiError(404, "x")})
    result = run(store, client)
    assert (result["billing_transactions"]["status"],
            result["billing_transactions"]["error_class"]) == ("skipped", "not_entitled")


def test_migrations_create_a_raw_table_per_hackerone_table():
    import re
    from pathlib import Path

    migrations = Path(mod.__file__).resolve().parent / "migrations"
    tables: set[str] = set()
    for name in ("0000_hackerone_baseline.sql",):
        sql = (migrations / name).read_text()
        tables |= set(re.findall(r"'([a-z_]+)'", sql.split("LOOP")[0].split("ARRAY[")[1]))
    assert tables == set(mod.TABLES)


def test_dbt_sources_list_every_hackerone_table():
    import re
    from pathlib import Path

    sources = (Path(mod.__file__).resolve().parent / "dbt" / "models" / "sources.yml")
    if not sources.exists():
        pytest.skip("dbt project not mounted")
    raw = sources.read_text().split("- name: raw_hackerone")[1].split("- name: raw_scanner")[0]
    assert set(re.findall(r"- name: ([a-z_]+)", raw)) == set(mod.TABLES)


def test_natural_ids_for_records_without_a_usable_id():
    thanks = next(s for s in mod.PROGRAM_DATASETS if s.name == "thanks")
    integrations = next(s for s in mod.PROGRAM_DATASETS if s.name == "integrations")
    assert thanks.natural_id({"type": "thanks-item", "attributes": {"user_id": "55"}}) == "55"
    assert integrations.natural_id({"id": "Z2l", "name": "Slack", "group_type": "x"}) == "Z2l:Slack"
    assert mod.record_id({"type": "x"}).startswith("sha256:")


def test_single_object_datasets_are_keyed_by_program_id(store):
    client = FakeClient(handles=("acme", "beta"))
    objects = {"bounty_table": lambda pid: {"id": f"table-{pid}", "type": "bounty-table"},
               "billing/balance": lambda pid: {"type": "balance", "attributes": {"balance": 1}}}
    original = client.program_records

    def program_records(program_id, path, kind):
        if path in objects:
            return iter([objects[path](program_id)])
        return original(program_id, path, kind)

    client.program_records = program_records
    run(store, client)
    for dataset in ("bounty_table", "billing_balance"):
        assert sorted((r["natural_id"], r["scope_id"]) for r in store.rows[dataset]) == [
            ("1", "acme"), ("2", "beta")], dataset


def test_bounty_suggestions_for_each_fetched_report(store):
    run(store, FakeClient(missing_reports={"7"}))
    assert [(r["natural_id"], r["scope_id"]) for r in store.rows["bounty_suggestions"]] == [
        ("b8", "8")]
    [lst] = [x for x in store.listings if x["dataset"] == "bounty_suggestions"]
    assert (lst["scope_id"], lst["complete"]) == ("8", True)


# --- final re-check fixes 2026-11-04 ---

def test_empty_program_list_after_a_non_empty_one_is_skipped_and_removes_nothing(store):
    store.known = {"programs": {"me"}, "structured_scopes": {"acme"}, "weaknesses": {"acme"}}
    result = run(store, FakeClient(handles=()))
    assert (result["programs"]["status"], result["programs"]["error_class"]) == (
        "skipped", "no_programs")
    assert store.listings == []
    # nothing else can be read without programs; every phase says why
    assert {(v["status"], v["error_class"]) for k, v in result.items()} == {
        ("skipped", "no_programs")}
    assert set(result) == set(mod.TABLES)


def test_first_empty_program_list_is_a_plain_success(store):
    result = run(store, FakeClient(handles=()))
    assert result["programs"]["status"] == "success"
    [lst] = [x for x in store.listings if x["dataset"] == "programs"]
    assert (lst["current"], lst["complete"]) == ({}, True)


# --- final re-check fixes 2026-11-04: per-report isolation ---

def listing_of(ids, last_activity="2026-11-04T11:40:00.000Z"):
    def report_listing(handle, since):
        for rid in ids:
            yield {"id": rid, "type": "report", "attributes": {"last_activity_at": last_activity}}
    return report_listing


def fetched(client):
    return [c[1] for c in client.calls if c[0] == "report"]


def test_report_error_skips_only_that_report(store):
    client = FakeClient(failing_reports={"7"})
    result = run(store, client)
    assert (result["reports"]["status"], result["reports"]["error_class"]) == (
        "success", "skipped_reports:1")
    assert [r["natural_id"] for r in store.rows["reports"]] == ["8"]
    assert ("reports:acme", "2026-11-04T12:00:00Z") in store.cursor_writes
    # the skipped report is tried again next run
    assert ("reports:acme:retry", '["7"]') in store.cursor_writes


@pytest.mark.parametrize("error", [requests.Timeout("slow"), requests.ConnectionError("reset"),
                                   ApiError(400, "x"), ApiError(503, "x"), ValueError("bad json")])
def test_report_timeouts_and_other_errors_are_skipped(store, error):
    client = FakeClient()
    client.report_listing = listing_of([str(i) for i in range(10, 22)])
    original = client.report

    def report(rid):
        if rid in ("12", "15"):
            raise error
        return original(rid)

    client.report = report
    result = run(store, client)
    assert (result["reports"]["status"], result["reports"]["error_class"]) == (
        "success", "skipped_reports:2")


def test_most_reports_failing_fails_the_program(store):
    client = FakeClient()
    ids = [str(i) for i in range(10, 20)]
    client.report_listing = listing_of(ids)
    client.failing_reports = set(ids[:6])
    with pytest.raises(mod.CollectionFailed) as err:
        run(store, client)
    assert err.value.results["reports"]["error_class"] == "failed_programs:1"
    assert not any(k == "reports:acme" for k, _ in store.cursor_writes)


def test_reports_are_committed_in_batches_with_a_resume_position(store, monkeypatch):
    monkeypatch.setattr(mod, "REPORT_BATCH", 2)
    client = FakeClient()
    client.activities = lambda handle, updated_after: iter([])
    client.report_listing = listing_of(["1", "2", "3", "4", "5"])
    original = client.report

    def report(rid):
        if rid == "5":
            raise RuntimeError("process killed")
        return original(rid)

    client.report = report
    with pytest.raises(mod.CollectionFailed):
        run(store, client)
    assert [n for d, n in store.store_calls if d == "reports"] == [2, 2]
    resumes = [json.loads(v) for k, v in store.cursor_writes if k == "reports:acme:resume"]
    assert [r["after"] for r in resumes] == ["2", "4"]
    assert {r["through"] for r in resumes} == {"2026-11-04T12:00:00Z"}
    i = store.events.index(("cursor", "reports:acme:resume"))
    assert "commit" in store.events[i:]
    assert not any(k == "reports:acme" for k, _ in store.cursor_writes)


def test_reports_resume_after_the_saved_position(store):
    store.cursors["reports:acme"] = "2026-11-04T09:00:00Z"
    store.cursors["reports:acme:resume"] = json.dumps(
        {"through": "2026-11-04T11:00:00Z", "after": "8", "retry": ["2"]})
    store.cursors["reports:acme:retry"] = '["4"]'
    client = FakeClient()
    listing = {"3": "2026-11-04T10:00:00.000Z",   # done before the interruption, unchanged
               "5": "2026-11-04T11:30:00.000Z",   # done, but changed since: again
               "9": "2026-11-04T10:00:00.000Z"}   # after the saved position

    def report_listing(handle, since):
        assert since == "2026-11-04T08:50:00Z"   # the main cursor didn't move
        for rid, at in listing.items():
            yield {"id": rid, "type": "report", "attributes": {"last_activity_at": at}}

    client.report_listing = report_listing
    run(store, client)
    # 7 comes from this run's activities; 2 and 4 are retries
    assert sorted(fetched(client), key=int) == ["2", "4", "5", "7", "9"]
    assert ("reports:acme", "2026-11-04T12:00:00Z") in store.cursor_writes
    assert ("reports:acme:resume", "") in store.cursor_writes
    assert ("reports:acme:retry", "") in store.cursor_writes


def test_report_listing_is_stored_in_chunks(store, monkeypatch):
    monkeypatch.setattr(mod, "REPORT_BATCH", 2)
    client = FakeClient()
    client.report_listing = listing_of(["1", "2", "3"])
    run(store, client)
    assert [n for d, n in store.store_calls if d == "report_listings"] == [2, 1]

