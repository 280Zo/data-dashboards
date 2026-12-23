"""Reference-catalog storage against a real scratch warehouse (WAREHOUSE_DB, never the live
one)."""

import os
from datetime import UTC, datetime, timedelta

import pytest

from data_dashboards.framework.db import apply_migrations, warehouse
from data_dashboards.framework.runs import CollectionRun
from data_dashboards.sources.reference import common

pytestmark = pytest.mark.integration

if not os.environ.get("WAREHOUSE_DB", "").endswith("_test"):
    pytest.skip("integration tests need a scratch WAREHOUSE_DB named *_test", allow_module_level=True)

T0 = datetime(2026, 12, 1, 3, tzinfo=UTC)


def _score(cve, epss, day):
    # dbt build later reads these rows from the same scratch database: real values only.
    return {"cve": cve, "epss": epss, "percentile": 0.5, "model_version": "v2025.03.14",
            "score_date": f"2026-12-0{day}T00:00:00+00:00"}


def test_epss_versions_and_latest_payloads():
    with warehouse() as conn:
        apply_migrations(conn)
        run = CollectionRun("ref-run-1", common.SOURCE, "epss")
        for day, score in ((1, 0.1), (2, 0.2)):
            common.save(conn, run, "epss", [_score("CVE-2099-0001", score, day)],
                        lambda s: s["cve"], None, T0 + timedelta(days=day), {"score_date"})
        # Only score_date differs: the same hash as the latest version, so not stored.
        common.save(conn, run, "epss", [_score("CVE-2099-0001", 0.2, 3)],
                    lambda s: s["cve"], None, T0 + timedelta(days=3), {"score_date"})
        latest = common.latest_payloads(conn, "epss", ["CVE-2099-0001", "CVE-2099-9999"])
        ids = common.stored_ids(conn, "epss")
    assert (run.records_seen, run.records_new) == (3, 2)
    assert latest == {"CVE-2099-0001": _score("CVE-2099-0001", 0.2, 2)}
    assert "CVE-2099-0001" in ids


def test_osv_aliases_come_from_the_latest_version():
    def advisory(aliases, modified):
        # Read by dbt build later: a real-looking record.
        return {"id": "GHSA-test-0000-0001", "aliases": aliases, "modified": modified,
                "published": None, "withdrawn": None, "summary": "test", "severity": [],
                "cwe_ids": [], "packages": []}

    with warehouse() as conn:
        apply_migrations(conn)
        run = CollectionRun("ref-run-2", common.SOURCE, "osv")
        common.save(conn, run, "osv", [advisory([], "2026-11-01T00:00:00Z")],
                    lambda r: r["id"], "npm", T0)
        common.save(conn, run, "osv", [advisory(["CVE-2099-0002"], "2026-11-02T00:00:00Z")],
                    lambda r: r["id"], "npm", T0 + timedelta(days=1))
        # Another ecosystem's older copy stored later: staging keeps the later modified time,
        # and so must osv_aliases.
        newer = {**advisory(["CVE-2099-0003"], "2026-11-05T00:00:00Z"),
                 "id": "GHSA-test-0000-0002"}
        older = {**advisory([], "2026-11-01T00:00:00Z"), "id": "GHSA-test-0000-0002"}
        common.save(conn, run, "osv", [newer], lambda r: r["id"], "npm", T0)
        common.save(conn, run, "osv", [older], lambda r: r["id"], "Maven", T0 + timedelta(days=1))
        aliases = common.osv_aliases(conn)
    assert aliases["GHSA-test-0000-0001"] == ["CVE-2099-0002"]
    assert aliases["GHSA-test-0000-0002"] == ["CVE-2099-0003"]


def test_reference_tables_are_owned_by_etl_and_closed_to_reader():
    with warehouse() as conn:
        apply_migrations(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT tablename, tableowner FROM pg_tables "
                        "WHERE schemaname = 'raw_reference' ORDER BY 1")
            tables = cur.fetchall()
            cur.execute("SELECT has_schema_privilege('reader', 'raw_reference', 'USAGE')")
            reader_usage = cur.fetchone()[0]
    assert [t for t, _ in tables] == ["cwe", "epss", "kev", "osv", "owasp"]
    assert {owner for _, owner in tables} == {"etl"}
    assert reader_usage is False
