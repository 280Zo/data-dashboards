from datetime import UTC, datetime, timedelta

import dagster as dg
import pytest

from data_dashboards import definitions as d

H = 3600.0
LIMIT = 2 * 4 * H  # twice a 4-hour interval
NOW = 1_000_000.0
LONG_AGO = NOW - 30 * H


@pytest.mark.parametrize("last_success, loaded_at, in_flight", [
    (NOW - 1 * H, LONG_AGO, None),             # recent success
    (NOW - 8 * H, LONG_AGO, None),             # exactly 2x: not yet
    (None, NOW - 1 * H, None),                 # never succeeded, but just loaded
    (NOW - 20 * H, NOW - 1 * H, None),         # restarted after days off: the clock restarts
    (NOW - 20 * H, LONG_AGO, NOW - 1 * H),     # woke from sleep, the refresh is running
])
def test_not_overdue(last_success, loaded_at, in_flight):
    assert d.refresh_overdue(NOW, last_success, loaded_at, in_flight, LIMIT) is None


@pytest.mark.parametrize("last_success, loaded_at, in_flight", [
    (NOW - 8 * H - 1, LONG_AGO, None),
    (None, LONG_AGO, None),
    # A refresh stuck in flight for longer than the limit doesn't hide it.
    (NOW - 20 * H, LONG_AGO, NOW - 9 * H),
])
def test_overdue(last_success, loaded_at, in_flight):
    message = d.refresh_overdue(NOW, last_success, loaded_at, in_flight, LIMIT)
    assert message and "8.0 hours" in message


def test_limit_is_twice_the_shortest_source_interval():
    assert d.REFRESH_OVERDUE_AFTER == 2 * min(d.SOURCE_INTERVALS.values())


def test_sensor_is_registered_and_running_by_default():
    sensor = {s.name: s for s in d.defs.sensors}["refresh_overdue"]
    assert sensor.default_status == dg.DefaultSensorStatus.RUNNING


def test_sensor_tick_fails_when_overdue(monkeypatch):
    monkeypatch.setattr(d, "LOADED_AT", datetime.now(UTC) - timedelta(days=3))
    with dg.instance_for_test() as instance:
        with pytest.raises(d.RefreshOverdue, match="No successful refresh"):
            d.refresh_overdue_check(dg.build_sensor_context(instance=instance))


def test_sensor_skips_after_a_recent_success(monkeypatch):
    monkeypatch.setattr(d, "LOADED_AT", datetime.now(UTC) - timedelta(days=3))
    with dg.instance_for_test() as instance:
        instance.add_run(dg.DagsterRun(job_name=d.REFRESH_JOB, run_id="ok",
                                       status=dg.DagsterRunStatus.SUCCESS))
        tick = d.refresh_overdue_check(dg.build_sensor_context(instance=instance))
        assert isinstance(tick, dg.SkipReason)


def test_sensor_skips_after_a_recent_success_in_a_zone_ahead_of_utc(monkeypatch):
    # Read as local time in a zone ahead of UTC, a naive UTC update time would look 9 hours
    # old, past the 8-hour limit.
    import time

    monkeypatch.setenv("TZ", "JST-9")
    time.tzset()
    try:
        monkeypatch.setattr(d, "LOADED_AT", datetime.now(UTC) - timedelta(days=3))
        with dg.instance_for_test() as instance:
            instance.add_run(dg.DagsterRun(job_name=d.REFRESH_JOB, run_id="ok",
                                           status=dg.DagsterRunStatus.SUCCESS))
            assert instance.get_run_records()[0].end_time is None
            tick = d.refresh_overdue_check(dg.build_sensor_context(instance=instance))
            assert isinstance(tick, dg.SkipReason)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_success_time_reads_a_naive_update_timestamp_as_utc(monkeypatch):
    # SQLite storage returns it tz-aware; a storage returning it naive (UTC) must not be read
    # as local time.
    import time
    from types import SimpleNamespace

    naive = datetime(2026, 12, 8, 0, 0, 0)
    expected = naive.replace(tzinfo=UTC).timestamp()
    monkeypatch.setenv("TZ", "JST-9")
    time.tzset()
    try:
        assert d._success_time(SimpleNamespace(end_time=None, update_timestamp=naive)) == expected
        aware = naive.replace(tzinfo=UTC)
        assert d._success_time(SimpleNamespace(end_time=None, update_timestamp=aware)) == expected
        assert d._success_time(SimpleNamespace(end_time=123.0, update_timestamp=naive)) == 123.0
    finally:
        monkeypatch.undo()
        time.tzset()


def test_sensor_skips_just_after_loading():
    with dg.instance_for_test() as instance:
        tick = d.refresh_overdue_check(dg.build_sensor_context(instance=instance))
        assert isinstance(tick, dg.SkipReason)
