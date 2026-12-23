import json
from datetime import timedelta

import pytest
from reference_fixtures import NOW, FakeConn, FakeDownloader, install_store, new_run, zipped

from data_dashboards.sources.reference import osv
from data_dashboards.sources.reference.download import DownloadError, TooLarge

LOG4J = {
    "id": "GHSA-jfh8-c2jp-5v3q", "aliases": ["CVE-2021-44228"],
    "modified": "2026-11-01T00:00:00Z", "published": "2021-12-10T00:00:00Z",
    "summary": "Remote code injection in Log4j",
    "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:C/C:H/I:H/A:H"}],
    "affected": [{"package": {"ecosystem": "Maven", "name": "org.apache.logging.log4j:log4j-core"},
                  "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "2.0"}]}]},
                 {"package": {"ecosystem": "Maven", "name": "org.apache.logging.log4j:log4j-core"}}],
    "database_specific": {"cwe_ids": ["CWE-917", "CWE-502", "CWE-20"], "severity": "CRITICAL"},
    "details": "long text that isn't kept",
}
OTHER = {"id": "GHSA-dddd-eeee-ffff", "aliases": ["CVE-2026-0001"],
         "modified": "2026-11-20T00:00:00Z", "affected": []}
WITHDRAWN = {"id": "PYSEC-2023-9", "aliases": ["CVE-2023-4966"], "modified": "2026-01-05T00:00:00Z",
             "withdrawn": "2026-01-05T00:00:00Z", "summary": "withdrawn advisory",
             "affected": [{"package": {"ecosystem": "PyPI", "name": "citrix"}}]}
INTEREST = {"CVE-2021-44228", "CVE-2023-4966"}


def archive(*records, extra=None):
    members = {f"{r['id']}.json": json.dumps(r).encode() for r in records}
    return zipped({**members, **(extra or {})})


@pytest.fixture
def store(monkeypatch):
    return install_store(monkeypatch)


def run_osv(store, tmp_path, files, interest=INTEREST, ecosystems=("PyPI",)):
    dl = FakeDownloader(files, store)
    run = new_run("osv")
    osv.collect(FakeConn(store), dl, run, tmp_path, NOW, interest, ecosystems)
    return run, dl


def stored(store):
    return {r["natural_id"]: r["payload"] for r in store.rows.get("osv", [])}


def test_first_load_reads_the_zip_and_keeps_only_interest_ids_and_aliases(store, tmp_path):
    files = {osv.all_url("PyPI"): archive(LOG4J, OTHER, WITHDRAWN,
                                          extra={"README.txt": b"x", "dir/evil.json": b"{}"})}
    run, dl = run_osv(store, tmp_path, files)
    assert dl.urls() == [osv.all_url("PyPI")]
    records = stored(store)
    assert set(records) == {"GHSA-jfh8-c2jp-5v3q", "PYSEC-2023-9"}
    assert records["GHSA-jfh8-c2jp-5v3q"] == {
        "id": "GHSA-jfh8-c2jp-5v3q", "aliases": ["CVE-2021-44228"],
        "modified": "2026-11-01T00:00:00Z", "published": "2021-12-10T00:00:00Z",
        "withdrawn": None, "summary": "Remote code injection in Log4j",
        "severity": LOG4J["severity"], "cwe_ids": ["CWE-20", "CWE-502", "CWE-917"],
        "packages": [{"ecosystem": "Maven", "name": "org.apache.logging.log4j:log4j-core"}],
    }
    # Withdrawn advisories are kept, with the date that flags them.
    assert records["PYSEC-2023-9"]["withdrawn"] == "2026-01-05T00:00:00Z"
    assert all(r["scope_id"] == "PyPI" for r in store.rows["osv"])
    # The newest modified time in the zip, matched or not, is where daily reads resume.
    assert store.cursors["osv:PyPI:modified"] == "2026-11-20T00:00:00Z"
    assert store.cursors["osv:PyPI:rescanned_at"] == NOW.isoformat()
    # Filtered, so absence never means "gone": no listing.
    assert store.listings == []
    assert run.records_seen == 2


CSV = """2026-12-02T10:00:00Z,GHSA-jfh8-c2jp-5v3q
2026-12-02T09:00:00Z,GHSA-zzzz-zzzz-zzzz
2026-12-01T00:00:00.123456Z,GHSA-gggg-hhhh-jjjj
2026-11-20T00:00:00Z,GHSA-kkkk-mmmm-nnnn
2026-11-19T00:00:00Z,GHSA-pppp-qqqq-rrrr
2026-11-18T00:00:00Z,GHSA-jfh8-c2jp-5v3q
"""


def _daily_state(store):
    store.cursors["osv:PyPI:modified"] = "2026-11-20T00:00:00Z"
    store.cursors["osv:PyPI:rescanned_at"] = (NOW - timedelta(days=1)).isoformat()
    store.stored["osv"] = {"GHSA-jfh8-c2jp-5v3q"}


def test_daily_reads_modified_ids_until_the_first_already_seen_time(store, tmp_path):
    _daily_state(store)
    direct = {"id": "GHSA-gggg-hhhh-jjjj", "modified": "2026-12-01T00:00:00.123456Z"}
    files = {osv.modified_url("PyPI"): CSV.encode(),
             osv.record_url("PyPI", "GHSA-jfh8-c2jp-5v3q"): json.dumps(LOG4J).encode(),
             osv.record_url("PyPI", "GHSA-gggg-hhhh-jjjj"): json.dumps(direct).encode()}
    interest = {"CVE-2021-44228", "GHSA-GGGG-HHHH-JJJJ", "GHSA-PPPP-QQQQ-RRRR"}
    run, dl = run_osv(store, tmp_path, files, interest=interest)
    # Known ids and interest ids changed since the cursor are fetched; older lines aren't read.
    assert dl.urls() == [osv.modified_url("PyPI"),
                         osv.record_url("PyPI", "GHSA-jfh8-c2jp-5v3q"),
                         osv.record_url("PyPI", "GHSA-gggg-hhhh-jjjj")]
    assert set(stored(store)) == {"GHSA-jfh8-c2jp-5v3q", "GHSA-gggg-hhhh-jjjj"}
    assert store.cursors["osv:PyPI:modified"] == "2026-12-02T10:00:00Z"
    assert store.cursors["osv:PyPI:rescanned_at"] == (NOW - timedelta(days=1)).isoformat()


def test_daily_reads_nanosecond_timestamps(store, tmp_path):
    # OSV writes nine fractional digits (seen in modified_id.csv, 2026-12-03).
    _daily_state(store)
    csv = (b"2026-12-03T08:30:05.679176959Z,GHSA-jfh8-c2jp-5v3q\n"
           b"2026-11-19T23:59:59.999999999Z,GHSA-pppp-qqqq-rrrr\n")
    files = {osv.modified_url("PyPI"): csv,
             osv.record_url("PyPI", "GHSA-jfh8-c2jp-5v3q"): json.dumps(LOG4J).encode()}
    run_osv(store, tmp_path, files)
    assert set(stored(store)) == {"GHSA-jfh8-c2jp-5v3q"}
    assert store.cursors["osv:PyPI:modified"] == "2026-12-03T08:30:05.679176959Z"


@pytest.mark.parametrize("value,expected", [
    ("2026-12-03T08:30:05.679176959Z", "2026-12-03T08:30:05.679176+00:00"),
    ("2026-12-03T08:30:05.1Z", "2026-12-03T08:30:05.100000+00:00"),
    ("2026-12-03T08:30:05.123456789+02:00", "2026-12-03T08:30:05.123456+02:00"),
    ("2026-12-03T08:30:05Z", "2026-12-03T08:30:05+00:00"),
])
def test_parse_time_truncates_to_microseconds(value, expected):
    from data_dashboards.sources.reference.common import parse_time

    assert parse_time(value).isoformat() == expected


def test_daily_with_nothing_new_fetches_no_records(store, tmp_path):
    _daily_state(store)
    files = {osv.modified_url("PyPI"): b"2026-11-19T00:00:00Z,GHSA-jfh8-c2jp-5v3q\n"}
    run, dl = run_osv(store, tmp_path, files)
    assert dl.urls() == [osv.modified_url("PyPI")]
    assert store.cursors["osv:PyPI:modified"] == "2026-11-20T00:00:00Z"


def test_a_record_gone_since_listed_is_counted_not_failed(store, tmp_path):
    _daily_state(store)
    files = {osv.modified_url("PyPI"): b"2026-12-02T10:00:00Z,GHSA-jfh8-c2jp-5v3q\n",
             osv.record_url("PyPI", "GHSA-jfh8-c2jp-5v3q"): DownloadError("http_404")}
    run, _ = run_osv(store, tmp_path, files)
    assert run.error_class == "missing_records:1"
    assert store.cursors["osv:PyPI:modified"] == "2026-12-02T10:00:00Z"


@pytest.mark.parametrize("line", ["2026-12-02T10:00:00Z,../../etc/passwd",
                                  "yesterday,GHSA-jfh8-c2jp-5v3q",
                                  "2026-12-02T10:00:00Z"])
def test_unexpected_modified_lines_are_format_changed(store, tmp_path, line):
    _daily_state(store)
    with pytest.raises(osv.EcosystemsFailed) as err:
        run_osv(store, tmp_path, {osv.modified_url("PyPI"): (line + "\n").encode()})
    assert err.value.error_class == "format_changed"


def test_weekly_rescan_picks_up_an_id_new_to_our_data_whose_advisory_did_not_change(
        store, tmp_path):
    store.cursors["osv:PyPI:modified"] = "2026-12-01T00:00:00Z"
    store.cursors["osv:PyPI:rescanned_at"] = (NOW - timedelta(days=8)).isoformat()
    old = {"id": "PYSEC-2019-1", "aliases": ["CVE-2019-0001"], "modified": "2019-05-01T00:00:00Z"}
    files = {osv.all_url("PyPI"): archive(old, OTHER)}
    run, dl = run_osv(store, tmp_path, files, interest={"CVE-2019-0001"})
    assert dl.urls() == [osv.all_url("PyPI")]
    assert set(stored(store)) == {"PYSEC-2019-1"}
    assert store.cursors["osv:PyPI:rescanned_at"] == NOW.isoformat()
    # Never moved back by an older zip.
    assert store.cursors["osv:PyPI:modified"] == "2026-12-01T00:00:00Z"


def test_rescan_keeps_ids_already_stored_current(store, tmp_path):
    store.stored["osv"] = {"GHSA-dddd-eeee-ffff"}
    run_osv(store, tmp_path, {osv.all_url("PyPI"): archive(OTHER)}, interest={"CVE-1999-0001"})
    assert set(stored(store)) == {"GHSA-dddd-eeee-ffff"}


def test_unreadable_or_oversized_members_are_skipped_and_counted(store, tmp_path, monkeypatch):
    monkeypatch.setattr(osv, "MAX_RECORD_BYTES", 2000)
    big = {**OTHER, "id": "GHSA-bbbb-bbbb-bbbb", "details": "x" * 5000}
    files = {osv.all_url("PyPI"): archive(LOG4J, big, extra={"BAD-1.json": b"{not json"})}
    run, _ = run_osv(store, tmp_path, files)
    assert set(stored(store)) == {"GHSA-jfh8-c2jp-5v3q"}
    assert run.error_class == "skipped_records:2"


def test_an_archive_with_no_readable_record_is_format_changed(store, tmp_path):
    with pytest.raises(osv.EcosystemsFailed) as err:
        run_osv(store, tmp_path, {osv.all_url("PyPI"): zipped({"BAD.json": b"nope"})})
    assert err.value.error_class == "format_changed"


def test_a_too_large_ecosystem_fails_alone(store, tmp_path):
    files = {osv.all_url("npm"): TooLarge("streamed size over the cap"),
             osv.all_url("PyPI"): archive(WITHDRAWN)}
    with pytest.raises(osv.EcosystemsFailed) as err:
        run_osv(store, tmp_path, files, ecosystems=("npm", "PyPI"))
    assert err.value.error_class == "too_large"
    assert set(stored(store)) == {"PYSEC-2023-9"}
    assert "osv:npm:rescanned_at" not in store.cursors
    assert "osv:PyPI:rescanned_at" in store.cursors


def test_an_empty_interest_set_with_nothing_stored_downloads_nothing(store, tmp_path):
    run, dl = run_osv(store, tmp_path, {}, interest=set())
    assert dl.calls == [] and store.rows == {}
    assert (run.status_override, run.error_class) == ("success", "empty_interest_set")


def test_osv_aliases_pick_the_version_staging_picks():
    # stg_reference__osv keeps the latest modified time, then the latest stored: the aliases
    # EPSS uses must come from that same version.
    from pathlib import Path

    from data_dashboards.sources.reference.common import osv_aliases

    class Cursor:
        sql = None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, statement, params=None):
            Cursor.sql = statement

        def fetchall(self):
            return [("GHSA-jfh8-c2jp-5v3q", ["CVE-2021-44228"])]

    class Conn:
        def cursor(self):
            return Cursor()

    assert osv_aliases(Conn()) == {"GHSA-jfh8-c2jp-5v3q": ["CVE-2021-44228"]}
    order = " ".join(Cursor.sql.split("ORDER BY", 1)[1].split())
    assert order == ("natural_id, (payload ->> 'modified')::timestamptz DESC NULLS LAST, "
                     "first_fetched_at DESC, content_hash")
    model = (Path(__file__).resolve().parent.parent / "data_dashboards" / "sources" / "reference"
             / "dbt" / "models" / "stg_reference__osv.sql").read_text()
    assert "order by osv_id, modified_at desc nulls last, observed_at desc, content_hash" in model


def test_ecosystems_setting():
    assert osv.parse_ecosystems(None) == ("npm", "Maven", "PyPI", "Go", "NuGet", "RubyGems")
    assert osv.parse_ecosystems(" ") == osv.DEFAULT_ECOSYSTEMS
    assert osv.parse_ecosystems("PyPI, npm") == ("PyPI", "npm")


@pytest.mark.parametrize("raw", ["npm,Foo", "pypi", "../npm", "npm,,PyPI"])
def test_unknown_ecosystems_are_rejected(raw):
    with pytest.raises(ValueError, match="REFERENCE_OSV_ECOSYSTEMS"):
        osv.parse_ecosystems(raw)
