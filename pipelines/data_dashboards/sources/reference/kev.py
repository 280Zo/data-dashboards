"""CISA Known Exploited Vulnerabilities: one record per CVE, as received, with a complete
listing (an entry CISA removes is marked gone). Read daily; an unchanged file isn't parsed."""

import json
from datetime import datetime
from pathlib import Path

from ...framework.runs import CollectionRun
from . import common
from .common import CVE_ID, FormatChanged

URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
MAX_BYTES = 20 * 1024 * 1024
VALIDATORS = "kev:validators"


def parse(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_bytes())
    except (ValueError, UnicodeDecodeError):
        raise FormatChanged("KEV file isn't JSON") from None
    entries = data.get("vulnerabilities") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise FormatChanged("KEV file has no vulnerabilities list")
    for entry in entries:
        if not isinstance(entry, dict) or not CVE_ID.fullmatch(str(entry.get("cveID") or "")):
            raise FormatChanged("KEV entry without a CVE id")
    return entries


def collect(conn, downloader, run: CollectionRun, workdir: Path, now: datetime) -> None:
    validators = common.read_json_cursor(conn, VALIDATORS)
    common.end_reads(conn)
    got = downloader.fetch(URL, workdir / "kev.json", MAX_BYTES, validators)
    if got.unchanged:
        common.note(run, "unchanged")
        return
    try:
        entries = parse(got.path)
    finally:
        got.path.unlink(missing_ok=True)
    current = common.save(conn, run, "kev", entries, lambda e: e["cveID"], "catalog", now)
    common.record_listing(conn, run_id=run.run_id, source=common.SOURCE, dataset="kev",
                          scope_id="catalog", current=current, complete=True)
    common.write_json_cursor(conn, VALIDATORS, got.validators)
    conn.commit()
