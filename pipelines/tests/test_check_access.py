"""The access gate (superset/check_access.py, template P5.R): its verdicts, its named XML probe,
and that go-live runs it in place of the old public-view check."""

import importlib.util
import json
import os
from pathlib import Path

ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])


def _module():
    spec = importlib.util.spec_from_file_location("check_access",
                                                  ROOT / "superset" / "check_access.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_refusals_and_the_login_redirect():
    m = _module()
    assert all(m.refused(c) for c in (401, 403, 404, 405))
    assert not any(m.refused(c) for c in (200, 302, 400, 500))
    assert m.to_login(302, "/login/?next=http://localhost:8088/superset/dashboard/4/")
    assert not m.to_login(200, "/login/") and not m.to_login(302, "/superset/welcome/")


def test_the_xml_probe_names_its_failure_and_never_passes_when_it_cannot_tell():
    m = _module()
    assert m.XML_PROBE == "XML functions still callable"
    assert m.xml_probe(200, 200) == (
        False, "query_to_xml ran for the viewer (postgres/init/03 not applied)")
    assert m.xml_probe(200, 400) == (True, "query_to_xml refused (400)")
    passed, detail = m.xml_probe(400, 400)
    assert not passed and detail.startswith("inconclusive")


def test_the_probe_is_new_each_run_so_the_cache_never_answers_it():
    m = _module()
    a, b = m.probe_sql(1), m.probe_sql(2)
    assert a != b and a[0] != b[0] and a[1] != b[1]  # control and probe both differ
    assert "query_to_xml('select 2 as n'" in b[1] and "'probe 2'" in b[0]
    assert "query_to_xml" not in a[0]
    for bad in (-1, "1; drop", 1.5, True):
        try:
            m.probe_sql(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")
    src = (ROOT / "superset" / "check_access.py").read_text()
    assert "probe_sql(secrets.randbelow(" in src


def test_the_summary_line_go_live_reads():
    m = _module()
    assert m.summary([("a", True, ""), ("b", True, "")]) == "2 of 2 checks as expected"
    assert m.summary([("a", True, ""), (m.XML_PROBE, False, "x")]) == (
        "1 of 2 checks as expected; failed: XML functions still callable")


def test_a_chart_request_is_the_saved_query_inside_its_dashboard():
    m = _module()
    qc = json.dumps({"queries": [{"metrics": ["count"]}], "form_data": {"viz_type": "table"}})
    body = m.chart_body(qc, 11, 4, 99, "table")
    assert body["form_data"] == {"viz_type": "table", "slice_id": 11, "dashboardId": 4,
                                 "datasource": "99__table"}
    assert body["queries"] == [{"metrics": ["count"]}]


def test_the_gate_reads_the_password_from_its_secret_and_never_prints_it():
    text = (ROOT / "superset" / "check_access.py").read_text()
    assert "viewer.read_secret(viewer.VIEWER_SECRET_FILE)" in text
    assert "del password" in text
    assert "print(password" not in text and "{password}" not in text


def test_go_live_runs_the_gate_and_not_the_old_public_view_check():
    golive = (ROOT / "scripts" / "go-live.sh").read_text()
    assert "docker compose exec -T superset python /app/platform/check_access.py" in golive
    for gone in ("PUBLIC_VIEW_CHECK", "--expect-public", "check_public_view", "public view"):
        assert gone not in golive, gone
    assert "COPY check_access.py /app/platform/check_access.py" in (
        ROOT / "superset" / "Dockerfile").read_text()
