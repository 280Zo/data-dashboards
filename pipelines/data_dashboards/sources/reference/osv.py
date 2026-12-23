"""OSV advisories for the packages behind our findings, only those in our data.

Per ecosystem (REFERENCE_OSV_ECOSYSTEMS): the first run, and then a weekly rescan, read the
ecosystem's all.zip member by member and keep each advisory whose id or an alias is in the
interest set, or that is already stored. Between rescans, each daily run reads
modified_id.csv (newest first) down to the time the last run reached, and fetches only the
changed advisories that are in the interest set or already stored. An id that becomes
interesting while its advisory doesn't change is picked up by the next rescan. State per
ecosystem, in ops.source_cursors: `osv:<Ecosystem>:modified` (the newest modified time read)
and `osv:<Ecosystem>:rescanned_at`.

A shortened record is stored (id, aliases, dates, withdrawn, summary, severity, CWE ids,
affected packages), not the full advisory: OSV data comes under each source's own license.
Withdrawn advisories are kept; `withdrawn` says when. Filtered, so no listing: absence never
means "gone". One ecosystem failing doesn't stop the others; the phase fails at the end."""

import json
import logging
import re
import zipfile
from datetime import datetime
from pathlib import Path

from ...framework.runs import CollectionRun
from . import common
from .common import FormatChanged
from .download import DownloadError

log = logging.getLogger(__name__)

BASE = "https://storage.googleapis.com/osv-vulnerabilities"
# The common lock-file ecosystems (measured on one install's findings, 2026-12-03).
DEFAULT_ECOSYSTEMS = ("npm", "Maven", "PyPI", "Go", "NuGet", "RubyGems")
KNOWN_ECOSYSTEMS = frozenset({*DEFAULT_ECOSYSTEMS, "crates.io", "Packagist", "Pub", "Hex"})
MAX_ZIP_BYTES = 1024 * 1024 * 1024
MAX_INDEX_BYTES = 200 * 1024 * 1024
MAX_RECORD_BYTES = 10 * 1024 * 1024
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_CWE = re.compile(r"^CWE-(\d{1,7})$")


class EcosystemsFailed(RuntimeError):
    def __init__(self, failures: dict[str, str]) -> None:
        super().__init__("OSV ecosystems failed: " + ", ".join(
            f"{eco} ({cls})" for eco, cls in sorted(failures.items())))
        self.failures = failures
        self.error_class = ";".join(sorted(set(failures.values())))


def parse_ecosystems(raw: str | None) -> tuple[str, ...]:
    """REFERENCE_OSV_ECOSYSTEMS: comma-separated OSV ecosystem names; empty = the six whose
    lock files are behind our findings."""
    raw = (raw or "").strip()
    if not raw:
        return DEFAULT_ECOSYSTEMS
    names = tuple(v.strip() for v in raw.split(","))
    for name in names:
        if name not in KNOWN_ECOSYSTEMS:
            raise ValueError(f"REFERENCE_OSV_ECOSYSTEMS: {name[:63]!r} isn't a known OSV "
                             f"ecosystem ({', '.join(sorted(KNOWN_ECOSYSTEMS))})")
    return names


def all_url(ecosystem: str) -> str:
    return f"{BASE}/{ecosystem}/all.zip"


def modified_url(ecosystem: str) -> str:
    return f"{BASE}/{ecosystem}/modified_id.csv"


def record_url(ecosystem: str, osv_id: str) -> str:
    return f"{BASE}/{ecosystem}/{osv_id}.json"


def _cwe_key(value: str):
    m = _CWE.fullmatch(value)
    return (0, int(m.group(1)), "") if m else (1, 0, value)


def reduce(record) -> dict | None:
    """The stored shape of an advisory, or None when it isn't one."""
    if not isinstance(record, dict) or not _ID.fullmatch(str(record.get("id") or "")):
        return None
    aliases = record.get("aliases") if isinstance(record.get("aliases"), list) else []
    specific = record.get("database_specific")
    cwes = specific.get("cwe_ids") if isinstance(specific, dict) else None
    packages = set()
    for affected in record.get("affected") or []:
        package = affected.get("package") if isinstance(affected, dict) else None
        if isinstance(package, dict) and isinstance(package.get("name"), str):
            packages.add((str(package.get("ecosystem") or ""), package["name"]))
    return {
        "id": record["id"],
        "aliases": sorted({a for a in aliases if isinstance(a, str)}),
        "modified": record.get("modified"),
        "published": record.get("published"),
        "withdrawn": record.get("withdrawn"),
        "summary": record.get("summary"),
        "severity": record.get("severity") or [],
        "cwe_ids": sorted({c for c in cwes or [] if isinstance(c, str)}, key=_cwe_key),
        "packages": [{"ecosystem": e, "name": n} for e, n in sorted(packages)],
    }


def _wanted(record: dict, interest: set[str], known: set[str]) -> bool:
    if record["id"] in known:
        return True
    return bool({record["id"].upper(), *(a.upper() for a in record["aliases"])} & interest)


def _later(a: str | None, b: str | None) -> str | None:
    """The later of two OSV timestamps (either may be missing or unreadable)."""
    def when(v):
        try:
            return common.parse_time(v)
        except (TypeError, ValueError, AttributeError):
            return None
    if when(a) is None:
        return b if when(b) is not None else a
    if when(b) is None:
        return a
    return a if when(a) >= when(b) else b


class _Counts:
    def __init__(self):
        self.missing = 0
        self.skipped = 0


def _rescan(conn, downloader, run, path: Path, eco: str, now, interest, known, counts) -> None:
    got = downloader.fetch(all_url(eco), path, MAX_ZIP_BYTES)
    keep, newest, readable = [], None, 0
    try:
        with zipfile.ZipFile(got.path) as zf:
            for info in zf.infolist():
                name = info.filename
                if info.is_dir() or "/" in name or not name.endswith(".json"):
                    continue
                if info.file_size > MAX_RECORD_BYTES:
                    counts.skipped += 1
                    continue
                try:
                    record = reduce(json.loads(zf.read(info)))
                except (ValueError, UnicodeDecodeError):
                    record = None
                if record is None:
                    counts.skipped += 1
                    continue
                readable += 1
                newest = _later(newest, record["modified"])
                if _wanted(record, interest, known):
                    keep.append(record)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, EOFError):
        raise FormatChanged("OSV archive unreadable") from None
    finally:
        got.path.unlink(missing_ok=True)
    if not readable:
        raise FormatChanged("OSV archive holds no readable advisory")
    common.save(conn, run, "osv", keep, lambda r: r["id"], eco, now)
    key = f"osv:{eco}:modified"
    since = _later(common.get_cursor(conn, common.SOURCE, key), newest)
    if since:
        common.set_cursor(conn, common.SOURCE, key, since)
    common.set_cursor(conn, common.SOURCE, f"osv:{eco}:rescanned_at", now.isoformat())


def _changed_ids(path: Path, since: str) -> tuple[list[str], str | None]:
    """Ids in modified_id.csv modified at or after `since` (the file is newest first), and
    the newest time listed."""
    cutoff = common.parse_time(since)
    ids, newest = [], None
    with path.open(encoding="utf-8", errors="strict") as f:
        try:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                stamp, _, osv_id = line.partition(",")
                try:
                    when = common.parse_time(stamp)
                except ValueError:
                    raise FormatChanged("OSV modified_id.csv time unreadable") from None
                if not _ID.fullmatch(osv_id):
                    raise FormatChanged("OSV modified_id.csv id unreadable")
                if when < cutoff:
                    break
                newest = newest or stamp
                ids.append(osv_id)
        except UnicodeDecodeError:
            raise FormatChanged("OSV modified_id.csv isn't UTF-8") from None
    return ids, newest


def _daily(conn, downloader, run, workdir: Path, eco: str, now, interest, known, counts,
           since: str) -> None:
    got = downloader.fetch(modified_url(eco), workdir / "osv-modified_id.csv", MAX_INDEX_BYTES)
    try:
        changed, newest = _changed_ids(got.path, since)
    finally:
        got.path.unlink(missing_ok=True)
    keep = []
    for osv_id in dict.fromkeys(changed):
        if osv_id not in known and osv_id.upper() not in interest:
            continue
        dest = workdir / "osv-record.json"
        try:
            got = downloader.fetch(record_url(eco, osv_id), dest, MAX_RECORD_BYTES)
        except DownloadError as err:
            if err.error_class == "http_404":
                counts.missing += 1
                continue
            raise
        try:
            record = reduce(json.loads(got.path.read_bytes()))
        except (ValueError, UnicodeDecodeError):
            record = None
        finally:
            got.path.unlink(missing_ok=True)
        if record is None or record["id"] != osv_id:
            raise FormatChanged("OSV advisory unreadable")
        keep.append(record)
    common.save(conn, run, "osv", keep, lambda r: r["id"], eco, now)
    if newest:
        common.set_cursor(conn, common.SOURCE, f"osv:{eco}:modified", _later(since, newest))


def collect(conn, downloader, run: CollectionRun, workdir: Path, now: datetime,
            interest: set[str], ecosystems: tuple[str, ...]) -> None:
    interest = {i.upper() for i in interest}
    known = common.stored_ids(conn, "osv")
    common.end_reads(conn)
    if not interest and not known:
        common.note(run, "empty_interest_set")
        return
    counts = _Counts()
    failures: dict[str, str] = {}
    for index, eco in enumerate(ecosystems):
        seen, new = run.records_seen, run.records_new
        try:
            since = common.get_cursor(conn, common.SOURCE, f"osv:{eco}:modified")
            rescan = not since or common.is_due(conn, f"osv:{eco}:rescanned_at", now)
            common.end_reads(conn)
            if rescan:
                _rescan(conn, downloader, run, workdir / f"osv-{index}-all.zip", eco, now,
                        interest, known, counts)
            else:
                _daily(conn, downloader, run, workdir, eco, now, interest, known, counts, since)
            conn.commit()
        except Exception as exc:
            conn.rollback()
            run.records_seen, run.records_new = seen, new
            failures[eco] = getattr(exc, "error_class", None) or type(exc).__name__
            log.warning("OSV %s failed: %s", eco, failures[eco])
    if counts.missing:
        common.note(run, f"missing_records:{counts.missing}")
    if counts.skipped:
        common.note(run, f"skipped_records:{counts.skipped}")
    if failures:
        raise EcosystemsFailed(failures)
