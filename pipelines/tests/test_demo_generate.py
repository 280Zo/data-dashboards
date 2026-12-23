"""The demo source's made-up data (template P7.1): repeatable from its seed, append-only day to
day, and only made-up names."""

from datetime import date, datetime, timedelta, timezone

import pytest

from data_dashboards.framework.raw_store import raw_rows
from data_dashboards.sources.demo import generate as g

DAY = date(2026, 12, 16)


def _by_id(data):
    return {d: {r[g.NATURAL_ID[d]]: r for r in rows} for d, rows in data.items()}


def test_same_seed_same_data():
    assert g.generate(42, 3, DAY) == g.generate(42, 3, DAY)
    assert g.generate(42, 3, DAY)["tickets"] != g.generate(7, 3, DAY)["tickets"]


def test_next_day_appends_only():
    today, tomorrow = _by_id(g.generate(42, 3, DAY)), _by_id(g.generate(42, 3, DAY + timedelta(1)))
    start = g.window_start(3, DAY + timedelta(1))
    kept = {t for t, r in today["tickets"].items() if r["opened_at"][:10] >= start.isoformat()}
    assert kept and len(kept) < len(today["tickets"])  # the window moved by one day
    cutoff = datetime.combine(DAY, datetime.min.time(), tzinfo=timezone.utc)
    for dataset in g.DATASETS:
        for nid, record in today[dataset].items():
            if dataset == "teams" or record.get("ticket_id", nid) in kept:
                assert tomorrow[dataset][nid] == record, (dataset, nid)  # unchanged
        new = tomorrow[dataset].keys() - today[dataset].keys()
        if dataset == "teams":
            assert not new
            continue
        assert new, dataset  # the new day added records
        for nid in new:
            r = tomorrow[dataset][nid]
            moment = r.get("opened_at") or r.get("at") or r.get("answered_at")
            assert datetime.fromisoformat(moment) >= cutoff, (dataset, nid)


def test_nothing_from_today_or_later():
    cutoff = datetime.combine(DAY, datetime.min.time(), tzinfo=timezone.utc)
    data = g.generate(42, 2, DAY)
    for r in data["tickets"]:
        assert datetime.fromisoformat(r["opened_at"]) < cutoff
    for r in data["ticket_events"]:
        assert datetime.fromisoformat(r["at"]) < cutoff
    for r in data["csat"]:
        assert datetime.fromisoformat(r["answered_at"]) < cutoff and 1 <= r["score"] <= 5


def test_no_real_names():
    data = g.generate(42, 6, DAY)
    agents = {a for names in g.AGENTS.values() for a in names}
    assert {r["agent"] for r in data["ticket_events"]} - {None} <= agents
    assert {r["customer"] for r in data["tickets"]} <= set(g.CUSTOMERS)
    allowed = {"ticket_id", "opened_at", "team_id", "priority", "channel", "category", "customer"}
    assert all(set(r) == allowed for r in data["tickets"])


def test_ids_are_unique_and_events_belong_to_tickets():
    data = g.generate(42, 6, DAY)
    for dataset, key in g.NATURAL_ID.items():
        ids = [r[key] for r in data[dataset]]
        assert len(ids) == len(set(ids)), dataset
    tickets = {r["ticket_id"] for r in data["tickets"]}
    assert {r["ticket_id"] for r in data["ticket_events"]} <= tickets
    assert {r["ticket_id"] for r in data["csat"]} <= tickets


def test_enough_data_for_the_pages():
    data = g.generate(42, 18, DAY)
    assert len(data["tickets"]) > 5000
    kinds = {r["kind"] for r in data["ticket_events"]}
    assert kinds == {"opened", "assigned", "first_response", "resolved", "reopened"}
    resolved = {r["ticket_id"] for r in data["ticket_events"] if r["kind"] == "resolved"}
    assert 0.8 < len(resolved) / len(data["tickets"]) < 1  # some still open: a backlog
    assert len(data["csat"]) > 1000


def test_rerun_stores_nothing_new():
    # Two runs on the same day hash every record the same, so store_raw keeps none again.
    a, b = g.generate(42, 2, DAY), g.generate(42, 2, DAY)
    for dataset, key in g.NATURAL_ID.items():
        first = [r["content_hash"] for r in raw_rows(dataset, a[dataset], lambda r: r[key], "r1")]
        again = [r["content_hash"] for r in raw_rows(dataset, b[dataset], lambda r: r[key], "r2")]
        assert first == again, dataset


@pytest.mark.parametrize("seed, months", [(-1, 3), (1.5, 3), (True, 3), (42, 0), (42, 37),
                                          (42, "3")])
def test_bad_settings_refused(seed, months):
    with pytest.raises(ValueError, match="DEMO_"):
        g.generate(seed, months, DAY)
