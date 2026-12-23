import pytest
from reference_fixtures import NOW, FakeConn, FakeDownloader, gz, install_store, new_run, payloads

from data_dashboards.sources.reference import epss
from data_dashboards.sources.reference.common import FormatChanged

FILE = """#model_version:v2025.03.14,score_date:2026-12-03T00:00:00+0000
cve,epss,percentile
CVE-2021-44228,0.94358,0.99950
CVE-2023-4966,0.94100,0.99900
CVE-1999-0001,0.01000,0.50000
"""


@pytest.fixture
def store(monkeypatch):
    return install_store(monkeypatch)


def run_epss(store, tmp_path, interest, body=FILE):
    dl = FakeDownloader({epss.URL: gz(body) if isinstance(body, str) else body}, store)
    run = new_run("epss")
    epss.collect(FakeConn(store), dl, run, tmp_path, NOW, interest)
    return run, dl


def test_model_version_and_score_date_from_the_comment_line(store, tmp_path):
    run_epss(store, tmp_path, {"CVE-2021-44228"})
    assert payloads(store, "epss") == [{
        "cve": "CVE-2021-44228", "epss": 0.94358, "percentile": 0.9995,
        "model_version": "v2025.03.14", "score_date": "2026-12-03T00:00:00+00:00"}]


def test_only_the_interest_set_is_kept(store, tmp_path):
    run, _ = run_epss(store, tmp_path, {"CVE-2021-44228", "CVE-2023-4966", "GHSA-aaaa-bbbb-cccc",
                                        "CVE-2030-0001"})
    assert sorted(r["natural_id"] for r in store.rows["epss"]) == ["CVE-2021-44228",
                                                                    "CVE-2023-4966"]
    assert run.records_seen == 2
    # Filtered, so absence never means "gone": no listing.
    assert store.listings == []


def _previous(cve, score, pct, model="v2025.03.14"):
    return {"cve": cve, "epss": score, "percentile": pct, "model_version": model,
            "score_date": "2026-12-02T00:00:00+00:00"}


def test_a_move_below_the_threshold_makes_no_version(store, tmp_path):
    store.latest["epss"] = {
        "CVE-2021-44228": _previous("CVE-2021-44228", 0.94300, 0.99949),  # 0.00058 / 0.00001
        "CVE-2023-4966": _previous("CVE-2023-4966", 0.94000, 0.99900),    # 0.001: new version
    }
    run, _ = run_epss(store, tmp_path, {"CVE-2021-44228", "CVE-2023-4966"})
    assert [r["natural_id"] for r in store.rows["epss"]] == ["CVE-2023-4966"]
    assert run.records_seen == 1


def test_a_percentile_move_alone_makes_a_version(store, tmp_path):
    store.latest["epss"] = {"CVE-2021-44228": _previous("CVE-2021-44228", 0.94358, 0.99800)}
    run_epss(store, tmp_path, {"CVE-2021-44228"})
    assert [r["natural_id"] for r in store.rows["epss"]] == ["CVE-2021-44228"]


def test_a_model_change_makes_a_version_even_with_the_same_scores(store, tmp_path):
    store.latest["epss"] = {"CVE-2021-44228": _previous("CVE-2021-44228", 0.94358, 0.9995,
                                                        model="v2023.03.01")}
    run_epss(store, tmp_path, {"CVE-2021-44228"})
    assert payloads(store, "epss")[0]["model_version"] == "v2025.03.14"


def test_score_date_is_left_out_of_the_hash(store, tmp_path):
    run_epss(store, tmp_path, {"CVE-2021-44228"})
    from data_dashboards.framework.raw_store import content_hash

    row = store.rows["epss"][0]
    other_day = {**row["payload"], "score_date": "2026-12-04T00:00:00+00:00"}
    assert row["content_hash"] == content_hash("epss", "CVE-2021-44228", other_day,
                                               frozenset({"score_date"}))


def test_an_empty_interest_set_stores_nothing_and_succeeds(store, tmp_path):
    run, dl = run_epss(store, tmp_path, {"GHSA-aaaa-bbbb-cccc"})
    assert dl.calls == [] and store.rows == {}
    assert (run.status_override, run.error_class) == ("success", "empty_interest_set")


@pytest.mark.parametrize("body", [
    "cve,epss,percentile\nCVE-2021-44228,0.9,0.9\n",
    "#score_date:2026-12-03T00:00:00+0000\ncve,epss,percentile\n",
    "#model_version:v1,score_date:2026-12-03T00:00:00+0000\ncve,score\n",
    "#model_version:v1,score_date:2026-12-03T00:00:00+0000\ncve,epss,percentile\nCVE-1,x,y\n",
    b"\x1f\x8b broken gzip",
])
def test_unexpected_shapes_are_format_changed(store, tmp_path, body):
    with pytest.raises(FormatChanged):
        run_epss(store, tmp_path, {"CVE-2021-44228"}, body)
    assert store.rows == {}


def test_a_line_longer_than_the_limit_is_format_changed(store, tmp_path):
    body = FILE.replace("CVE-1999-0001,0.01000,0.50000",
                        "CVE-1999-0001,0.01000,0." + "5" * 100_000)
    with pytest.raises(FormatChanged):
        run_epss(store, tmp_path, {"CVE-2021-44228"}, body)
    assert store.rows == {}


def test_a_newline_free_stream_is_never_read_whole():
    import io

    class Endless(io.RawIOBase):
        def __init__(self):
            self.served = 0

        def readable(self):
            return True

        def readinto(self, buf):
            if self.served > 4 * 1024 * 1024:
                raise AssertionError("read far past the line limit")
            buf[:] = b"x" * len(buf)
            self.served += len(buf)
            return len(buf)

    stream = Endless()
    with pytest.raises(FormatChanged):
        list(epss.read_lines(io.BufferedReader(stream)))
    assert stream.served < 4 * epss.MAX_LINE_CHARS


def test_cve_aliases_of_stored_osv_advisories_for_our_ids_are_scored(store, tmp_path):
    # Scanner names some findings by GHSA id only; EPSS knows CVEs. The OSV advisory (stored
    # earlier in the run) links the two.
    store.osv_aliases = {"GHSA-jfh8-c2jp-5v3q": ["CVE-2021-44228"],
                         "PYSEC-2023-9": ["GHSA-aaaa-bbbb-cccc", "CVE-1999-0001"],
                         "GHSA-zzzz-zzzz-zzzz": ["CVE-2023-4966"]}
    run_epss(store, tmp_path, {"GHSA-JFH8-C2JP-5V3Q", "GHSA-AAAA-BBBB-CCCC"})
    assert sorted(r["natural_id"] for r in store.rows["epss"]) == ["CVE-1999-0001",
                                                                    "CVE-2021-44228"]


class _Cursor:
    def __init__(self, rows, error=None):
        self.rows, self.error, self.sql = rows, error, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params=None):
        self.sql = statement
        if self.error:
            raise self.error

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, cursor):
        self._cursor, self.rolled_back, self.committed = cursor, False, False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def test_interest_set_reads_staging_and_keeps_cve_and_ghsa_ids():
    from data_dashboards.discovery import VulnerabilityIds
    from data_dashboards.sources.reference.common import interest_ids

    cursor = _Cursor([("CVE-2021-44228",), ("GHSA-JFH8-C2JP-5V3Q",), ("PYSEC-2021-1",),
                      (None,), ("CVE-2023-4966",)])
    conn = _Conn(cursor)
    columns = [VulnerabilityIds("stg_alpha__findings", "external_id"),
               VulnerabilityIds("stg_hackerone__reports", "cve_ids", ",")]
    assert interest_ids(conn, columns) == {"CVE-2021-44228", "GHSA-JFH8-C2JP-5V3Q",
                                           "CVE-2023-4966"}
    # The read ends at once: an open transaction would hold the staging views (which dbt
    # rebuilds) through every download that follows.
    assert conn.committed
    text = repr(cursor.sql)
    assert "Identifier('stg_alpha__findings')" in text and "Identifier('external_id')" in text
    assert "Identifier('stg_hackerone__reports')" in text and "Literal(',')" in text
    assert "string_to_array" in text and " UNION " in text


def test_no_declared_columns_reads_nothing():
    from data_dashboards.sources.reference.common import interest_ids

    conn = _Conn(_Cursor([], error=AssertionError("queried")))
    assert interest_ids(conn, []) == set() and not conn.committed


def test_the_platform_declares_hackerone_cve_ids():
    from data_dashboards import discovery

    (h1,) = [m for m in discovery.load_sources([discovery.PLATFORM_ROOT], None)
             if m.name == "hackerone"]
    assert h1.vulnerability_ids == (
        discovery.VulnerabilityIds("stg_hackerone__reports", "cve_ids", ","),)


def test_an_unreadable_interest_set_is_its_own_error():
    import psycopg2

    from data_dashboards.sources.reference.common import InterestUnavailable, interest_ids

    conn = _Conn(_Cursor([], error=psycopg2.errors.UndefinedColumn("no column")))
    with pytest.raises(InterestUnavailable) as err:
        interest_ids(conn)
    assert err.value.error_class == "interest_set_unavailable" and conn.rolled_back


def test_a_plain_csv_is_read_too(store, tmp_path):
    # A server may decode the gzip itself (Content-Encoding); the body is then plain text.
    run_epss(store, tmp_path, {"CVE-2021-44228"}, FILE.encode())
    assert [r["natural_id"] for r in store.rows["epss"]] == ["CVE-2021-44228"]
