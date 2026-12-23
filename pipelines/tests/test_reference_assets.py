from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone

import dagster as dg
import pytest

from data_dashboards.definitions import defs
from data_dashboards.framework.runs import CollectionRun
from data_dashboards.sources.reference import assets as mod

TABLES = ["cwe", "epss", "kev", "osv", "owasp"]


def _fake_warehouse(monkeypatch):
    recorded: list[CollectionRun] = []

    @contextmanager
    def fake_warehouse():
        yield object()

    @contextmanager
    def fake_run(conn, run_id, source, dataset):
        run = CollectionRun(run_id, source, dataset)
        yield run
        recorded.append(run)

    monkeypatch.setattr(mod, "warehouse", fake_warehouse)
    monkeypatch.setattr(mod, "collection_run", fake_run)
    monkeypatch.setattr(mod, "apply_migrations", lambda conn: [])
    return recorded


def test_reference_asset_records_every_dataset(monkeypatch):
    _fake_warehouse(monkeypatch)
    seen = {}

    def fake_collect(conn, downloader, run_id, now, datasets, ecosystems, workdir):
        seen.update(datasets=datasets, ecosystems=ecosystems, workdir=workdir)
        assert workdir.is_dir()
        return {d: {"status": "success", "seen": 1, "new": 1, "error_class": None}
                for d in datasets}

    monkeypatch.delenv("REFERENCE_DATASETS", raising=False)
    monkeypatch.setenv("REFERENCE_OSV_ECOSYSTEMS", "PyPI")
    monkeypatch.setattr(mod, "collect", fake_collect)
    result = dg.materialize([mod.reference_collect], raise_on_error=True)
    assert result.success
    assert seen["datasets"] == ("kev", "osv", "epss", "cwe", "owasp")
    assert seen["ecosystems"] == ("PyPI",)
    # The temporary directory is gone after the run.
    assert not seen["workdir"].exists()
    mats = result.asset_materializations_for_node("reference_collect")
    assert sorted(m.asset_key.path[-1] for m in mats) == TABLES
    assert all(m.asset_key.path[0] == "raw_reference" for m in mats)


def test_a_failed_dataset_turns_the_reference_run_red(monkeypatch):
    _fake_warehouse(monkeypatch)

    def fake_collect(conn, downloader, run_id, now, datasets, ecosystems, workdir):
        out = {d: {"status": "success", "seen": 0, "new": 0, "error_class": None}
               for d in datasets}
        out["osv"] = {"status": "failure", "seen": 0, "new": 0, "error_class": "too_large"}
        return out

    monkeypatch.setattr(mod, "collect", fake_collect)
    result = dg.materialize([mod.reference_collect], raise_on_error=False)
    assert not result.success
    mats = {m.asset_key.path[-1]: m for m in
            result.asset_materializations_for_node("reference_collect")}
    assert mats["osv"].metadata["error_class"].value == "too_large"
    assert mats["kev"].metadata["status"].value == "success"


@pytest.mark.parametrize("name,value", [("REFERENCE_DATASETS", "kev,nvd"),
                                        ("REFERENCE_OSV_ECOSYSTEMS", "Foo")])
def test_invalid_settings_are_invalid_configuration(monkeypatch, name, value):
    recorded = _fake_warehouse(monkeypatch)
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(mod, "collect", lambda *a, **k: pytest.fail("collected"))
    result = dg.materialize([mod.reference_collect], raise_on_error=False)
    assert not result.success
    assert [(r.dataset, r.status_override, r.error_class) for r in recorded] == [
        ("all", "failure", "invalid_configuration")]
    mats = result.asset_materializations_for_node("reference_collect")
    assert all(m.metadata["error_class"].value == "invalid_configuration" for m in mats)


def test_reference_job_is_separate_from_refresh():
    reference = defs.resolve_job_def("reference")
    refresh = defs.resolve_job_def("refresh")
    assert reference.tags["dd/job"] == "reference"
    graph = defs.resolve_asset_graph()
    keys = {k for k in graph.get_all_asset_keys() if k.path[0] == "raw_reference"}
    assert {k.path[-1] for k in keys} == set(TABLES)
    assert reference.asset_layer.executable_asset_keys == keys
    assert not keys & refresh.asset_layer.executable_asset_keys
    node = graph.get(dg.AssetKey(["raw_reference", "kev"]))
    assert node.pools == {"source_reference"}
    sensors = {s.name for s in defs.sensors}
    assert "reference_when_due" in sensors


def test_reference_staging_models_read_the_reference_assets():
    graph = defs.resolve_asset_graph()
    model = next(k for k in graph.get_all_asset_keys() if k.path[-1] == "stg_reference__kev")
    assert dg.AssetKey(["raw_reference", "kev"]) in graph.get(model).parent_keys


LOCAL = timezone(timedelta(hours=1))


def test_reference_runs_once_a_day_at_or_after_its_hour():
    from data_dashboards.definitions import reference_due

    at = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=LOCAL)  # noqa: E731
    assert reference_due(at(3, 9), None, 3)
    assert not reference_due(at(3, 2, 59), at(2, 3, 5), 3)
    assert reference_due(at(3, 3, 0), at(2, 3, 5), 3)
    assert not reference_due(at(3, 3, 5), at(3, 3, 1), 3)
    # The laptop slept through 03:00: catch up once on waking.
    assert reference_due(at(3, 11), at(2, 3, 1), 3)
    assert not reference_due(at(3, 23), at(3, 11), 3)
    # A run started before the hour (by hand) doesn't count as that day's run.
    assert reference_due(at(3, 4), at(3, 1), 3)
    # Times in another zone compare by instant.
    assert not reference_due(at(3, 4), datetime(2026, 12, 3, 2, 30, tzinfo=UTC), 3)


def test_reference_hour_setting():
    from data_dashboards.definitions import reference_hour

    assert reference_hour({}) == 3
    assert reference_hour({"REFERENCE_HOUR": " "}) == 3
    assert reference_hour({"REFERENCE_HOUR": "23"}) == 23
    for bad in ("24", "-1", "3am", "1.5"):
        with pytest.raises(ValueError, match="REFERENCE_HOUR"):
            reference_hour({"REFERENCE_HOUR": bad})


def test_epss_priority_threshold_setting():
    from data_dashboards.definitions import epss_priority_threshold

    assert epss_priority_threshold({}) == 10
    assert epss_priority_threshold({"EPSS_PRIORITY_THRESHOLD": " "}) == 10
    assert epss_priority_threshold({"EPSS_PRIORITY_THRESHOLD": "0"}) == 0
    assert epss_priority_threshold({"EPSS_PRIORITY_THRESHOLD": "12.5"}) == 12.5
    assert epss_priority_threshold({"EPSS_PRIORITY_THRESHOLD": "100"}) == 100
    for bad in ("-1", "abc", "100.1", "nan", "inf", "1e1", "0.1%"):
        with pytest.raises(ValueError, match="EPSS_PRIORITY_THRESHOLD"):
            epss_priority_threshold({"EPSS_PRIORITY_THRESHOLD": bad})


def test_reference_sensor_waits_for_a_refresh_before_its_first_run():
    from data_dashboards import definitions as d

    with dg.instance_for_test() as instance:
        # No refresh has finished since the code location loaded: migrations and the
        # staging columns the interest set reads may not exist yet.
        first = d.reference_when_due(dg.build_sensor_context(instance=instance))
        assert isinstance(first, dg.SkipReason)
        assert "Waiting for a refresh" in str(first.skip_message)


def _started(instance, job, run_id):
    # STARTED: a QUEUED test run needs a job origin; both are in _IN_FLIGHT.
    instance.add_run(dg.DagsterRun(job_name=job, run_id=run_id,
                                   status=dg.DagsterRunStatus.STARTED))


def test_both_jobs_share_the_warehouse_writer_run_tag():
    from data_dashboards import definitions as d

    for name in (d.REFRESH_JOB, d.REFERENCE_JOB):
        assert defs.resolve_job_def(name).tags["dd/warehouse-writer"] == "1"


def test_reference_sensor_does_not_skip_for_a_refresh_in_flight(monkeypatch):
    # The shared run tag queues it behind the refresh instead; skipping could starve it.
    from data_dashboards import definitions as d

    monkeypatch.setattr(d, "plan_daily", lambda *args: None)
    with dg.instance_for_test() as instance:
        _started(instance, d.REFRESH_JOB, "refresh-running")
        tick = d.reference_when_due(dg.build_sensor_context(instance=instance))
        assert isinstance(tick, dg.RunRequest)


def test_reference_sensor_skips_its_own_duplicate(monkeypatch):
    from data_dashboards import definitions as d

    monkeypatch.setattr(d, "plan_daily", lambda *args: None)
    with dg.instance_for_test() as instance:
        _started(instance, d.REFERENCE_JOB, "reference-running")
        tick = d.reference_when_due(dg.build_sensor_context(instance=instance))
        assert isinstance(tick, dg.SkipReason) and "queued or running" in str(tick.skip_message)


def test_refresh_sensor_does_not_skip_for_a_reference_run_in_flight():
    from data_dashboards import definitions as d

    with dg.instance_for_test() as instance:
        _started(instance, d.REFERENCE_JOB, "reference-running")
        tick = d.refresh_when_stale(dg.build_sensor_context(instance=instance))
        assert isinstance(tick, dg.RunRequest)


def test_refresh_sensor_skips_its_own_duplicate():
    from data_dashboards import definitions as d

    with dg.instance_for_test() as instance:
        _started(instance, d.REFRESH_JOB, "refresh-running")
        tick = d.refresh_when_stale(dg.build_sensor_context(instance=instance))
        assert isinstance(tick, dg.SkipReason) and "already queued or running" in str(
            tick.skip_message)


H = timedelta(hours=1)
DAY = datetime(2026, 12, 3, tzinfo=LOCAL)


def _plan(now, last_success=None, last_run=None, refresh_ends=(), loaded=DAY - 30 * H,
          failures_today=0):
    from data_dashboards.definitions import plan_reference

    def ends():
        if refresh_ends is None:
            raise AssertionError("refresh history read")
        return list(refresh_ends)

    return plan_reference(now, last_success, last_run, failures_today, ends, loaded, 3)


def test_first_reference_run_needs_a_refresh_finished_after_the_code_location_loaded():
    now = DAY + 4 * H
    assert _plan(now, refresh_ends=[DAY - 31 * H]) is not None  # before the load: old code
    assert _plan(now, refresh_ends=[DAY - 29 * H]) is None


def test_after_a_failed_reference_run_a_later_refresh_allows_a_retry_the_same_day():
    failed = ("failure", DAY + 3.2 * H)
    # The failure doesn't count as today's run, but waits for a refresh after it.
    assert _plan(DAY + 8 * H, DAY - 21 * H, failed, [DAY + 3.1 * H], failures_today=1) is not None
    assert _plan(DAY + 8 * H, DAY - 21 * H, failed, [DAY + 3.1 * H, DAY + 7 * H],
                 failures_today=1) is None


def test_no_retry_within_four_hours_of_a_failed_run():
    failed = ("failure", DAY + 3.2 * H)
    refreshed = [DAY + 4 * H]
    early = _plan(DAY + 7.1 * H, DAY - 21 * H, failed, refreshed, failures_today=1)
    assert early is not None and "4 hours" in early
    assert _plan(DAY + 7.3 * H, DAY - 21 * H, failed, refreshed, failures_today=1) is None


def test_two_failed_runs_wait_for_the_next_day():
    failed = ("failure", DAY + 8 * H)
    reason = _plan(DAY + 20 * H, DAY - 21 * H, failed, [DAY + 19 * H], failures_today=2)
    assert reason is not None and "tomorrow" in reason
    # The next day's slot starts a fresh count (the sensor counts failures since the slot).
    assert _plan(DAY + 27.5 * H, DAY - 21 * H, failed, [DAY + 19 * H], failures_today=0) is None


def test_after_a_successful_reference_run_no_refresh_is_needed():
    ok = ("success", DAY - 20.5 * H)
    assert _plan(DAY + 3.5 * H, DAY - 21 * H, ok, None) is None
    # Already loaded today.
    assert _plan(DAY + 5 * H, DAY + 3.1 * H, ("success", DAY + 3.4 * H), None) is not None


def test_refresh_history_is_not_read_when_not_due():
    # refresh_ends=None makes reading it fail the test.
    reason = _plan(DAY + 5 * H, DAY + 3.1 * H, ("failure", DAY + 4 * H), None, failures_today=1)
    assert reason == "Reference catalogs already loaded today."


def test_sensor_reads_nothing_else_when_not_due(monkeypatch):
    from types import SimpleNamespace

    from data_dashboards import definitions as d

    today = datetime.now().astimezone()
    slot = today.replace(hour=d.REFERENCE_HOUR, minute=0, second=0, microsecond=0)
    if slot > today:
        slot -= timedelta(days=1)
    success = SimpleNamespace(start_time=(slot + timedelta(minutes=1)).timestamp(),
                              end_time=None, dagster_run=SimpleNamespace(
                                  run_id="ok", status=dg.DagsterRunStatus.SUCCESS))
    queries = []

    def get_run_records(filters, limit):
        queries.append((filters.job_name, tuple(filters.statuses)))
        if filters.statuses == d._IN_FLIGHT:
            return []
        if filters.job_name == d.REFERENCE_JOB and filters.statuses == [
                dg.DagsterRunStatus.SUCCESS]:
            return [success]
        raise AssertionError(f"read more run history: {filters}")

    with dg.instance_for_test() as instance:
        monkeypatch.setattr(instance, "get_run_records", get_run_records)
        tick = d.reference_when_due(dg.build_sensor_context(instance=instance))
    assert isinstance(tick, dg.SkipReason)
    # Its own in-flight check and the last success; never the refresh job's runs.
    assert [job for job, _ in queries] == [d.REFERENCE_JOB, d.REFERENCE_JOB]


def test_sensor_reads_one_more_recent_run_than_the_failure_cap(monkeypatch):
    # Reading fewer than REFERENCE_FAILURES_PER_DAY runs could never count enough failures to
    # reach the cap; the limit is pinned at the cap plus one.
    from data_dashboards import definitions as d

    limits = {}

    def get_run_records(filters, limit):
        if filters.statuses == [dg.DagsterRunStatus.SUCCESS, dg.DagsterRunStatus.FAILURE,
                                dg.DagsterRunStatus.CANCELED]:
            limits["recent"] = limit
        return []

    monkeypatch.setattr(d, "plan_daily", lambda *args: "skip")
    with dg.instance_for_test() as instance:
        monkeypatch.setattr(instance, "get_run_records", get_run_records)
        d.reference_when_due(dg.build_sensor_context(instance=instance))
    assert limits["recent"] == d.REFERENCE_FAILURES_PER_DAY + 1 == 3


def test_sensor_counts_degraded_refreshes_as_finished(monkeypatch):
    from types import SimpleNamespace

    from data_dashboards import definitions as d

    rec = lambda rid, status, end: SimpleNamespace(  # noqa: E731
        end_time=end, start_time=end - 60, dagster_run=SimpleNamespace(run_id=rid, status=status))
    records = [rec("deg", dg.DagsterRunStatus.FAILURE, 2000.0),
               rec("bad", dg.DagsterRunStatus.FAILURE, 3000.0),
               rec("ok", dg.DagsterRunStatus.SUCCESS, 1000.0)]
    steps = {"deg": {d.SOURCE_HEALTH_STEP}, "bad": {"dbt_models"}}
    ends = d.refresh_ok_ends(records, lambda rid: steps.get(rid, set()))
    assert ends == [datetime.fromtimestamp(2000.0, UTC), datetime.fromtimestamp(1000.0, UTC)]


def test_reference_asset_applies_migrations_first(monkeypatch):
    _fake_warehouse(monkeypatch)
    order = []
    monkeypatch.setattr(mod, "apply_migrations", lambda conn: order.append("migrations") or [])

    def fake_collect(conn, downloader, run_id, now, datasets, ecosystems, workdir):
        order.append("collect")
        return {d: {"status": "success"} for d in datasets}

    monkeypatch.setattr(mod, "collect", fake_collect)
    assert dg.materialize([mod.reference_collect], raise_on_error=True).success
    assert order == ["migrations", "collect"]


def test_reference_failures_do_not_turn_the_refresh_red():
    from data_dashboards.definitions import source_problems

    phases = [("hackerone", "programs", "success", None)]
    assert source_problems(phases, {("reference", "osv")}) == []
    assert source_problems([*phases, ("reference", "kev", "failure", "format_changed")],
                           set()) == []
