"""MITRE CWE: weaknesses and categories from cwec_latest.xml.zip, read weekly.

One record per entry (`CWE-<id>`): kind (weakness or category), name, abstraction, status,
description, and parent/child ids. A weakness's parents are its ChildOf relations in the
Research Concepts view (1000) and its children the weaknesses naming it so; every relation
with its view is kept under `related`. A category's children are its members. The XML
namespace changes with the schema version, so elements are matched by local name. A
document that isn't UTF-8, or has a DOCTYPE or ENTITY declaration, is refused before
parsing."""

import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from pathlib import Path

from ...framework.runs import CollectionRun
from . import common
from .common import FormatChanged
from .download import TooLarge

URL = "https://cwe.mitre.org/data/xml/cwec_latest.xml.zip"
MAX_BYTES = 50 * 1024 * 1024
MAX_XML_BYTES = 100 * 1024 * 1024
VALIDATORS = "cwe:validators"
CHECKED = "cwe:checked_at"
RESEARCH_VIEW = "1000"
_NUMBER = re.compile(r"^\d{1,7}$")


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _children(elem, name: str):
    return [c for c in elem if _local(c.tag) == name]


def _text(elem) -> str | None:
    if elem is None:
        return None
    return " ".join("".join(elem.itertext()).split()) or None


def _cwe(value) -> str:
    if not isinstance(value, str) or not _NUMBER.fullmatch(value):
        raise FormatChanged("CWE id isn't a number")
    return f"CWE-{value}"


def _sorted(ids) -> list[str]:
    return sorted(set(ids), key=lambda i: int(i[4:]))


def read_xml(path: Path) -> bytes:
    try:
        with zipfile.ZipFile(path) as zf:
            members = [i for i in zf.infolist()
                       if not i.is_dir() and i.filename.lower().endswith(".xml")]
            if len(members) != 1:
                raise FormatChanged("CWE archive should hold exactly one XML file")
            if members[0].file_size > MAX_XML_BYTES:
                raise TooLarge("CWE XML larger than its cap")
            with zf.open(members[0]) as f:
                data = f.read(MAX_XML_BYTES + 1)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, EOFError):
        raise FormatChanged("CWE archive unreadable") from None
    if len(data) > MAX_XML_BYTES:
        raise TooLarge("CWE XML larger than its cap")
    return data


def parse(data: bytes) -> list[dict]:
    common.check_xml(data)
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise FormatChanged("CWE XML unreadable") from None
    if _local(root.tag) != "Weakness_Catalog":
        raise FormatChanged("CWE XML root changed")
    records = []
    for group in _children(root, "Weaknesses"):
        for w in _children(group, "Weakness"):
            related = [{"nature": r.get("Nature"), "cwe_id": _cwe(r.get("CWE_ID")),
                        "view_id": r.get("View_ID")}
                       for rw in _children(w, "Related_Weaknesses")
                       for r in _children(rw, "Related_Weakness")]
            records.append({
                "id": _cwe(w.get("ID")), "kind": "weakness", "name": w.get("Name"),
                "abstraction": w.get("Abstraction"), "status": w.get("Status"),
                "description": _text(next(iter(_children(w, "Description")), None)),
                "parent_ids": _sorted(r["cwe_id"] for r in related
                                      if r["nature"] == "ChildOf"
                                      and r["view_id"] == RESEARCH_VIEW),
                "child_ids": [], "related": related,
            })
    if not records:
        raise FormatChanged("CWE XML has no weaknesses")
    children: dict[str, list[str]] = {}
    for r in records:
        for parent in r["parent_ids"]:
            children.setdefault(parent, []).append(r["id"])
    for r in records:
        r["child_ids"] = _sorted(children.get(r["id"], []))
    for group in _children(root, "Categories"):
        for c in _children(group, "Category"):
            members = [_cwe(m.get("CWE_ID")) for rel in _children(c, "Relationships")
                       for m in _children(rel, "Has_Member")]
            records.append({
                "id": _cwe(c.get("ID")), "kind": "category", "name": c.get("Name"),
                "abstraction": None, "status": c.get("Status"),
                "description": _text(next(iter(_children(c, "Summary")), None)),
                "parent_ids": [], "child_ids": _sorted(members), "related": [],
            })
    return records


def collect(conn, downloader, run: CollectionRun, workdir: Path, now: datetime) -> None:
    if not common.is_due(conn, CHECKED, now):
        common.note(run, "not_due")
        return
    validators = common.read_json_cursor(conn, VALIDATORS)
    common.end_reads(conn)
    got = downloader.fetch(URL, workdir / "cwec_latest.xml.zip", MAX_BYTES, validators)
    if got.unchanged:
        common.note(run, "unchanged")
    else:
        try:
            records = parse(read_xml(got.path))
        finally:
            got.path.unlink(missing_ok=True)
        current = common.save(conn, run, "cwe", records, lambda r: r["id"], "catalog", now)
        common.record_listing(conn, run_id=run.run_id, source=common.SOURCE, dataset="cwe",
                              scope_id="catalog", current=current, complete=True)
        common.write_json_cursor(conn, VALIDATORS, got.validators)
    common.set_cursor(conn, common.SOURCE, CHECKED, now.isoformat())
    conn.commit()
