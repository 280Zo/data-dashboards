from contextlib import contextmanager

import pytest
from reference_fixtures import NOW, FakeConn, FakeDownloader, Store

from data_dashboards.framework.runs import CollectionRun
from data_dashboards.sources.reference import collect as mod
from data_dashboards.sources.reference.common import FormatChanged, InterestUnavailable


@pytest.fixture
def recorded(monkeypatch):
    runs: dict[str, CollectionRun] = {}

    @contextmanager
    def collection_run(conn, run_id, source, dataset):
        assert source == "reference"
        run = CollectionRun(run_id, source, dataset)
        runs[dataset] = run
        yield run

    monkeypatch.setattr(mod, "collection_run", collection_run)
    return runs


def fake_datasets(monkeypatch, calls, fail=None):
    def make(name):
        def body(conn, downloader, run, workdir, now, *args):
            calls.append((name, args))
            downloader.stats.requests += 1
            if fail and name in fail:
                raise fail[name]
            run.records_seen = 3
        return body

    for name in ("kev", "epss", "cwe", "owasp", "osv"):
        monkeypatch.setattr(getattr(mod, name), "collect", make(name))


def run_collect(datasets, interest=lambda conn: {"CVE-2021-44228"}, tmp_path=None):
    return mod.collect(FakeConn(Store()), FakeDownloader({}), "run1", NOW, datasets,
                       ("PyPI",), tmp_path, interest_loader=interest)


def test_every_dataset_runs_in_order_with_its_inputs(monkeypatch, recorded, tmp_path):
    calls = []
    fake_datasets(monkeypatch, calls)
    loads = []

    def interest(conn):
        loads.append(1)
        return {"CVE-2021-44228"}

    results = run_collect(mod.DATASETS, interest, tmp_path)
    # OSV before EPSS: EPSS also scores the CVE aliases of the OSV advisories just stored.
    assert [c[0] for c in calls] == ["kev", "osv", "epss", "cwe", "owasp"]
    assert dict(calls)["epss"] == ({"CVE-2021-44228"},)
    assert dict(calls)["osv"] == ({"CVE-2021-44228"}, ("PyPI",))
    assert loads == [1]  # read once per run
    assert all(r["status"] == "success" and r["seen"] == 3 for r in results.values())
    assert all(run.stats.requests == 1 for run in recorded.values())


def test_datasets_turned_off_are_recorded_and_not_run(monkeypatch, recorded, tmp_path):
    calls = []
    fake_datasets(monkeypatch, calls)
    results = run_collect(("kev", "cwe"), lambda conn: pytest.fail("not needed"), tmp_path)
    assert [c[0] for c in calls] == ["kev", "cwe"]
    for name in ("epss", "owasp", "osv"):
        assert (recorded[name].status_override, recorded[name].error_class) == (
            "skipped", "turned_off")
        assert results[name]["status"] == "skipped"


def test_one_failed_dataset_does_not_stop_the_others(monkeypatch, recorded, tmp_path):
    calls = []
    fake_datasets(monkeypatch, calls, fail={"kev": FormatChanged("bad")})
    results = run_collect(mod.DATASETS, tmp_path=tmp_path)
    assert [c[0] for c in calls] == ["kev", "osv", "epss", "cwe", "owasp"]
    assert (results["kev"]["status"], results["kev"]["error_class"]) == (
        "failure", "format_changed")
    assert results["cwe"]["status"] == "success"


def test_an_unreadable_interest_set_fails_only_the_datasets_that_need_it(
        monkeypatch, recorded, tmp_path):
    calls = []
    fake_datasets(monkeypatch, calls)

    def interest(conn):
        raise InterestUnavailable("staging missing")

    results = run_collect(mod.DATASETS, interest, tmp_path)
    assert [c[0] for c in calls] == ["kev", "cwe", "owasp"]
    for name in ("epss", "osv"):
        assert (results[name]["status"], results[name]["error_class"]) == (
            "failure", "interest_set_unavailable")


def test_datasets_setting():
    assert mod.parse_datasets(None) == mod.DATASETS
    assert mod.parse_datasets("") == ("kev", "osv", "epss", "cwe", "owasp")
    assert mod.parse_datasets(" none ") == ()
    assert mod.parse_datasets("epss, osv") == ("osv", "epss")
    with pytest.raises(ValueError, match="REFERENCE_DATASETS"):
        mod.parse_datasets("kev,nvd")
