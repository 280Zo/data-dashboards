from datetime import timedelta

import pytest
from reference_fixtures import NOW, FakeConn, FakeDownloader, install_store, new_run, zipped

from data_dashboards.sources.reference import cwe
from data_dashboards.sources.reference.common import FormatChanged

XML = """<?xml version="1.0" encoding="UTF-8"?>
<Weakness_Catalog xmlns="http://cwe.mitre.org/{ns}" xmlns:xhtml="http://www.w3.org/1999/xhtml"
    Name="CWE" Version="5.0" Date="2026-10-27">
  <Weaknesses>
    <Weakness ID="74" Name="Injection" Abstraction="Class" Structure="Simple" Status="Incomplete">
      <Description>The product builds a command
        from input.</Description>
      <Related_Weaknesses>
        <Related_Weakness Nature="ChildOf" CWE_ID="707" View_ID="1000" Ordinal="Primary"/>
      </Related_Weaknesses>
    </Weakness>
    <Weakness ID="80" Name="Basic XSS" Abstraction="Variant" Structure="Simple" Status="Incomplete">
      <Description>Script tags.</Description>
      <Related_Weaknesses>
        <Related_Weakness Nature="ChildOf" CWE_ID="79" View_ID="1000" Ordinal="Primary"/>
      </Related_Weaknesses>
    </Weakness>
    <Weakness ID="79" Name="Cross-site Scripting" Abstraction="Base" Structure="Simple" Status="Stable">
      <Description>Input is placed in a <xhtml:b>web page</xhtml:b>.</Description>
      <Related_Weaknesses>
        <Related_Weakness Nature="ChildOf" CWE_ID="74" View_ID="1000" Ordinal="Primary"/>
        <Related_Weakness Nature="ChildOf" CWE_ID="1019" View_ID="1003" Ordinal="Primary"/>
        <Related_Weakness Nature="CanPrecede" CWE_ID="494" View_ID="1000"/>
      </Related_Weaknesses>
    </Weakness>
  </Weaknesses>
  <Categories>
    <Category ID="1347" Name="OWASP Top Ten 2021 Category A03:2021 - Injection" Status="Incomplete">
      <Summary>Weaknesses in this category are related to injection.</Summary>
      <Relationships>
        <Has_Member CWE_ID="79" View_ID="1344"/>
        <Has_Member CWE_ID="74" View_ID="1344"/>
      </Relationships>
    </Category>
  </Categories>
</Weakness_Catalog>
"""


@pytest.fixture
def store(monkeypatch):
    return install_store(monkeypatch)


def run_cwe(store, tmp_path, body):
    dl = FakeDownloader({cwe.URL: body}, store)
    run = new_run("cwe")
    cwe.collect(FakeConn(store), dl, run, tmp_path, NOW)
    return run, dl


def by_id(store):
    return {r["natural_id"]: r["payload"] for r in store.rows["cwe"]}


@pytest.mark.parametrize("ns", ["cwe-7", "cwe-8"])
def test_weaknesses_with_parent_and_child_ids_from_namespaced_xml(store, tmp_path, ns):
    run, _ = run_cwe(store, tmp_path, zipped({"cwec_v5.0.xml": XML.format(ns=ns).encode()}))
    records = by_id(store)
    assert set(records) == {"CWE-74", "CWE-79", "CWE-80", "CWE-1347"}
    xss = records["CWE-79"]
    assert xss == {
        "id": "CWE-79", "kind": "weakness", "name": "Cross-site Scripting",
        "abstraction": "Base", "status": "Stable",
        "description": "Input is placed in a web page.",
        "parent_ids": ["CWE-74"], "child_ids": ["CWE-80"],
        "related": [{"nature": "ChildOf", "cwe_id": "CWE-74", "view_id": "1000"},
                    {"nature": "ChildOf", "cwe_id": "CWE-1019", "view_id": "1003"},
                    {"nature": "CanPrecede", "cwe_id": "CWE-494", "view_id": "1000"}],
    }
    assert records["CWE-74"]["parent_ids"] == ["CWE-707"]
    assert records["CWE-74"]["child_ids"] == ["CWE-79"]
    assert records["CWE-74"]["description"] == "The product builds a command from input."
    category = records["CWE-1347"]
    assert (category["kind"], category["child_ids"], category["parent_ids"]) == (
        "category", ["CWE-74", "CWE-79"], [])
    assert category["description"] == "Weaknesses in this category are related to injection."
    [listing] = store.listings
    assert listing["complete"] is True and len(listing["current"]) == 4
    assert store.cursors["cwe:checked_at"] == NOW.isoformat()
    assert run.records_seen == 4


@pytest.mark.parametrize("prolog", [
    '<!DOCTYPE Weakness_Catalog [<!ENTITY x "y">]>',
    '<!DOCTYPE Weakness_Catalog SYSTEM "http://example.test/x.dtd">',
    '<!ENTITY lol "lol">',
])
def test_doctype_and_entities_are_rejected_before_parsing(store, tmp_path, prolog):
    body = XML.format(ns="cwe-7").replace("<Weakness_Catalog", prolog + "\n<Weakness_Catalog", 1)
    with pytest.raises(FormatChanged):
        run_cwe(store, tmp_path, zipped({"cwec_v5.0.xml": body.encode()}))
    assert store.rows == {}


def _utf16_with_entities():
    xml = XML.format(ns="cwe-7").replace('encoding="UTF-8"', 'encoding="UTF-16"')
    xml = xml.replace("<Weakness_Catalog", '<!DOCTYPE Weakness_Catalog [<!ENTITY x "y">]>\n'
                      "<Weakness_Catalog", 1)
    # The DOCTYPE bytes are interleaved with zero bytes, so a byte search can't see them.
    return xml.encode("utf-16")


@pytest.mark.parametrize("body", [
    _utf16_with_entities(),
    XML.format(ns="cwe-7").replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16-be"),
    XML.format(ns="cwe-7").replace('encoding="UTF-8"', "encoding='ISO-8859-1'").encode("latin-1"),
    b"\xfe\xff" + "<x/>".encode("utf-16-be"),
])
def test_xml_that_is_not_utf8_is_rejected_before_parsing(store, tmp_path, body):
    with pytest.raises(FormatChanged):
        run_cwe(store, tmp_path, zipped({"cwec_v5.0.xml": body}))
    assert store.rows == {}


@pytest.mark.parametrize("prefix,declared", [(b"", "UTF-8"), (b"\xef\xbb\xbf", "utf-8"),
                                             (b"", "US-ASCII")])
def test_utf8_and_ascii_xml_is_accepted(store, tmp_path, prefix, declared):
    body = prefix + XML.format(ns="cwe-7").replace('encoding="UTF-8"',
                                                   f'encoding="{declared}"').encode()
    run_cwe(store, tmp_path, zipped({"cwec_v5.0.xml": body}))
    assert len(store.rows["cwe"]) == 4


def test_xml_cap_is_100_mb():
    assert cwe.MAX_XML_BYTES == 100 * 1024 * 1024


@pytest.mark.parametrize("members", [
    {"readme.txt": b"no xml"},
    {"cwec_v5.0.xml": b"<not-closed"},
    {"cwec_v5.0.xml": b'<Weakness_Catalog xmlns="http://cwe.mitre.org/cwe-7"/>'},
    {"a.xml": b"<x/>", "b.xml": b"<y/>"},
])
def test_unexpected_archives_are_format_changed(store, tmp_path, members):
    with pytest.raises(FormatChanged):
        run_cwe(store, tmp_path, zipped(members))


def test_not_a_zip_is_format_changed(store, tmp_path):
    with pytest.raises(FormatChanged):
        run_cwe(store, tmp_path, b"plain bytes")


def test_an_oversized_member_is_refused(store, tmp_path, monkeypatch):
    from data_dashboards.sources.reference.download import TooLarge

    monkeypatch.setattr(cwe, "MAX_XML_BYTES", 100)
    with pytest.raises(TooLarge):
        run_cwe(store, tmp_path, zipped({"cwec_v5.0.xml": XML.format(ns="cwe-7").encode()}))


def test_read_weekly(store, tmp_path):
    store.cursors["cwe:checked_at"] = (NOW - timedelta(days=2)).isoformat()
    run, dl = run_cwe(store, tmp_path, b"unused")
    assert dl.calls == []
    assert (run.status_override, run.error_class) == ("success", "not_due")


def test_unchanged_file_is_not_parsed_but_counts_as_checked(store, tmp_path):
    store.cursors["cwe:checked_at"] = (NOW - timedelta(days=8)).isoformat()
    run, _ = run_cwe(store, tmp_path, "unchanged")
    assert store.rows == {}
    assert run.error_class == "unchanged"
    assert store.cursors["cwe:checked_at"] == NOW.isoformat()
