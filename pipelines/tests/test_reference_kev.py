import json
import re
from pathlib import Path

import pytest
from reference_fixtures import NOW, FakeConn, FakeDownloader, install_store, new_run

from data_dashboards.sources.reference import kev
from data_dashboards.sources.reference.common import FormatChanged
from data_dashboards.sources.reference.download import TooLarge

MIGRATIONS = (Path(__file__).resolve().parent.parent / "data_dashboards" / "sources" / "reference"
              / "migrations")
SOURCES = (Path(__file__).resolve().parent.parent / "data_dashboards" / "sources" / "reference"
           / "dbt" / "models" / "sources.yml")

KEV = {
    "title": "CISA Catalog of Known Exploited Vulnerabilities",
    "catalogVersion": "2026.12.02",
    "dateReleased": "2026-12-02T15:00:00.000Z",
    "count": 2,
    "vulnerabilities": [
        {"cveID": "CVE-2021-44228", "vendorProject": "Apache", "product": "Log4j2",
         "vulnerabilityName": "Apache Log4j2 RCE", "dateAdded": "2021-12-10",
         "dueDate": "2021-12-24", "knownRansomwareCampaignUse": "Known",
         "cwes": ["CWE-20", "CWE-917"]},
        {"cveID": "CVE-2023-4966", "vendorProject": "Citrix", "product": "NetScaler",
         "vulnerabilityName": "Citrix Bleed", "dateAdded": "2023-10-18",
         "dueDate": "2023-11-08", "knownRansomwareCampaignUse": "Known", "cwes": ["CWE-119"]},
    ],
}


@pytest.fixture
def store(monkeypatch):
    return install_store(monkeypatch)


def run_kev(store, files, tmp_path):
    dl = FakeDownloader(files, store)
    run = new_run("kev")
    kev.collect(FakeConn(store), dl, run, tmp_path, NOW)
    return run, dl


def test_one_record_per_cve_with_a_complete_listing(store, tmp_path):
    run, _ = run_kev(store, {kev.URL: json.dumps(KEV).encode()}, tmp_path)
    rows = store.rows["kev"]
    assert [r["natural_id"] for r in rows] == ["CVE-2021-44228", "CVE-2023-4966"]
    assert rows[0]["payload"] == KEV["vulnerabilities"][0]
    assert (run.records_seen, run.records_new) == (2, 2)
    [listing] = store.listings
    assert listing["dataset"] == "kev" and listing["complete"] is True
    assert set(listing["current"]) == {"CVE-2021-44228", "CVE-2023-4966"}
    assert json.loads(store.cursors["kev:validators"]) == {"etag": f'"{len(json.dumps(KEV))}"'}
    assert store.events[-1] == "commit"


def test_unchanged_file_skips_parsing(store, tmp_path):
    store.cursors["kev:validators"] = json.dumps({"etag": '"x"'})
    run, dl = run_kev(store, {kev.URL: "unchanged"}, tmp_path)
    assert dl.calls == [(kev.URL, {"etag": '"x"'})]
    assert store.rows == {} and store.listings == []
    assert (run.status_override, run.error_class) == ("success", "unchanged")


@pytest.mark.parametrize("body", [
    b"not json",
    json.dumps({"vulnerabilities": "nope"}).encode(),
    json.dumps({"vulnerabilities": []}).encode(),
    json.dumps({"vulnerabilities": [{"cveID": "not-a-cve"}]}).encode(),
    json.dumps([1, 2]).encode(),
])
def test_malformed_file_is_format_changed(store, tmp_path, body):
    with pytest.raises(FormatChanged) as err:
        run_kev(store, {kev.URL: body}, tmp_path)
    assert err.value.error_class == "format_changed"
    assert store.rows == {} and store.listings == [] and "kev:validators" not in store.cursors


def test_too_large_stores_nothing(store, tmp_path):
    with pytest.raises(TooLarge):
        run_kev(store, {kev.URL: TooLarge("streamed size over the cap")}, tmp_path)
    assert store.rows == {} and store.listings == []


def test_migration_creates_raw_reference_tables_owned_by_etl():
    sql = (MIGRATIONS / "0000_reference_baseline.sql").read_text()
    assert "CREATE SCHEMA raw_reference;" in sql
    tables = set(re.findall(r"'([a-z_]+)'", sql.split("LOOP")[0].split("ARRAY[")[1]))
    assert tables == {"kev", "epss", "cwe", "owasp", "osv"}
    assert "PRIMARY KEY (content_hash, first_fetched_at)" in sql
    # Created by the etl role that runs migrations; dashboards' reader gets nothing.
    assert "GRANT" not in sql.upper()


def test_dbt_sources_list_every_reference_table():
    text = SOURCES.read_text()
    block = text.split("- name: raw_reference")[1].split("\n\n")[0]
    assert set(re.findall(r"- name: ([a-z_]+)", block)) == {"kev", "epss", "cwe", "owasp", "osv"}
