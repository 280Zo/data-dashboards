"""EPSS scores, only for CVEs in our data, only when they change.

The daily file (`#model_version:...,score_date:...` then `cve,epss,percentile`) is read in
full; only CVEs in the interest set, or CVE aliases of stored OSV advisories named there
(a GHSA id's CVE), are kept, and a CVE gets a new version only when its score
or percentile moved by at least THRESHOLD since its last stored version, or the model version
changed (owner, 2026-12-03). score_date is left out of the hash. Filtered, so no listing:
absence never means "gone"."""

import csv
import gzip
import io
import zlib
from datetime import datetime
from pathlib import Path

from ...framework.runs import CollectionRun
from . import common
from .common import CVE_ID, FormatChanged

URL = "https://epss.empiricalsecurity.com/epss_scores-current.csv.gz"
MAX_BYTES = 50 * 1024 * 1024
# Decompressed text read at most (today's file is about 15 times its compressed size).
MAX_TEXT_BYTES = 1024 * 1024 * 1024
MAX_LINE_CHARS = 64 * 1024
VALIDATORS = "epss:validators"
THRESHOLD = 0.001
VOLATILE_KEYS = frozenset({"score_date"})


def _header(line: str) -> tuple[str, str]:
    if not line.startswith("#"):
        raise FormatChanged("EPSS file has no #model_version line")
    fields = {}
    for part in line[1:].strip().split(","):
        key, _, value = part.partition(":")
        fields[key.strip()] = value.strip()
    model, stamp = fields.get("model_version"), fields.get("score_date")
    if not model or not stamp:
        raise FormatChanged("EPSS #line lacks model_version or score_date")
    try:
        score_date = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S%z").isoformat()
    except ValueError:
        raise FormatChanged("EPSS score_date unreadable") from None
    return model, score_date


def read_lines(stream):
    """Lines of a binary stream, at most MAX_LINE_CHARS each: a longer line (EPSS lines are
    under 50 characters) is format_changed, so a stream without newlines can't build one huge
    line in memory. A last line without a newline is fine."""
    read = 0
    try:
        with io.TextIOWrapper(stream, encoding="utf-8", newline="") as text:
            while line := text.readline(MAX_LINE_CHARS):
                if len(line) >= MAX_LINE_CHARS and not line.endswith("\n"):
                    raise FormatChanged("EPSS line longer than expected")
                read += len(line)
                if read > MAX_TEXT_BYTES:
                    raise FormatChanged("EPSS file larger than expected once decompressed")
                yield line
    except (OSError, EOFError, zlib.error, UnicodeDecodeError):
        raise FormatChanged("EPSS file unreadable") from None


def _lines(path: Path):
    with path.open("rb") as raw:
        compressed = raw.read(2) == b"\x1f\x8b"
    yield from read_lines(gzip.open(path, "rb") if compressed else path.open("rb"))


def parse(path: Path, wanted: set[str]) -> list[dict]:
    lines = _lines(path)
    model, score_date = _header(next(lines, ""))
    reader = csv.reader(lines)
    if [c.strip() for c in next(reader, [])] != ["cve", "epss", "percentile"]:
        raise FormatChanged("EPSS columns changed")
    out = []
    for row in reader:
        if not row:
            continue
        try:
            cve, score, pct = row[0].strip(), float(row[1]), float(row[2])
        except (IndexError, ValueError):
            raise FormatChanged("EPSS row unreadable") from None
        if len(row) != 3 or not CVE_ID.fullmatch(cve):
            raise FormatChanged("EPSS row unreadable")
        if cve in wanted:
            out.append({"cve": cve, "epss": score, "percentile": pct, "model_version": model,
                        "score_date": score_date})
    return out


def changed(previous: dict | None, current: dict) -> bool:
    if not isinstance(previous, dict) or previous.get("model_version") != current["model_version"]:
        return True
    try:
        return (abs(float(previous["epss"]) - current["epss"]) >= THRESHOLD - 1e-12
                or abs(float(previous["percentile"]) - current["percentile"]) >= THRESHOLD - 1e-12)
    except (KeyError, TypeError, ValueError):
        return True


def osv_cves(conn, interest: set[str]) -> set[str]:
    """CVE aliases of stored OSV advisories whose id or an alias is in the interest set: how
    a finding named only by a GHSA id gets an EPSS score (OSV runs earlier in the same run)."""
    wanted = {i.upper() for i in interest}
    out: set[str] = set()
    for osv_id, aliases in common.osv_aliases(conn).items():
        names = {osv_id.upper(), *(a.upper() for a in aliases if isinstance(a, str))}
        if names & wanted:
            out |= {n for n in names if CVE_ID.fullmatch(n)}
    return out


def collect(conn, downloader, run: CollectionRun, workdir: Path, now: datetime,
            interest: set[str]) -> None:
    wanted = {i for i in interest if CVE_ID.fullmatch(i)} | osv_cves(conn, interest)
    if not wanted:
        common.note(run, "empty_interest_set")
        return
    validators = common.read_json_cursor(conn, VALIDATORS)
    common.end_reads(conn)
    got = downloader.fetch(URL, workdir / "epss.csv.gz", MAX_BYTES, validators)
    if got.unchanged:
        common.note(run, "unchanged")
        return
    try:
        scores = parse(got.path, wanted)
    finally:
        got.path.unlink(missing_ok=True)
    previous = common.latest_payloads(conn, "epss", sorted(s["cve"] for s in scores))
    keep = [s for s in scores if changed(previous.get(s["cve"]), s)]
    common.save(conn, run, "epss", keep, lambda s: s["cve"], None, now, VOLATILE_KEYS)
    common.write_json_cursor(conn, VALIDATORS, got.validators)
    conn.commit()
