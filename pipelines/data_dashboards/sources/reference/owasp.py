"""OWASP Top 10 2025: each category's mapped CWEs, read weekly from OWASP's own Markdown
pages (owner, 2026-12-03: the final 2025 list; CWE's view 1450 holds only the release
candidate).

The latest commit touching 2025/docs/en (GitHub's commits API) pins what is read: the
directory listing and every page come from that commit, and its SHA is recorded with each
category. A commit already read is not read again. The pages must be exactly A01..A10, each
with a "Mapped CWEs" section holding at least one CWE id; anything else is format_changed and
nothing is stored. The commit SHA and page link are left out of the hash, so a commit that
doesn't change a category's list adds no version (the stored SHA is the one its list was
last read from).

The OWASP mapping groups CWEs for reporting; CWE marks the OWASP views "prohibited" for
mapping vulnerabilities, so it's never used to assign a CWE."""

import json
import re
from datetime import datetime
from pathlib import Path

from ...framework.runs import CollectionRun
from . import common
from .common import FormatChanged

REPO = "OWASP/Top10"
DOCS = "2025/docs/en"
EDITION = "2025"
COMMITS_URL = f"https://api.github.com/repos/{REPO}/commits?path={DOCS}&per_page=1"
API_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
MAX_API_BYTES = 5 * 1024 * 1024
MAX_PAGE_BYTES = 1024 * 1024
CHECKED = "owasp:checked_at"
COMMIT = "owasp:commit"
VOLATILE_KEYS = frozenset({"commit_sha", "source_url"})

_SHA = re.compile(r"^[0-9a-f]{40}$")
_PAGE = re.compile(r"^A(\d{2})_2025-([A-Za-z0-9_]+)\.md$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_CWE = re.compile(r"\bCWE-(\d{1,7})\b")


def contents_url(sha: str) -> str:
    return f"https://api.github.com/repos/{REPO}/contents/{DOCS}?ref={sha}"


def raw_url(sha: str, name: str) -> str:
    return f"https://raw.githubusercontent.com/{REPO}/{sha}/{DOCS}/{name}"


def page_url(sha: str, name: str) -> str:
    return f"https://github.com/{REPO}/blob/{sha}/{DOCS}/{name}"


def mapped_cwes(text: str) -> list[str]:
    """CWE ids under the page's "Mapped CWEs" heading, up to the next heading of the same or a
    higher level."""
    lines = text.splitlines()
    for start, line in enumerate(lines):
        m = _HEADING.match(line.strip())
        if m and "mapped cwes" in m.group(2).lower():
            level = len(m.group(1))
            break
    else:
        raise FormatChanged("OWASP page has no Mapped CWEs section")
    ids: set[int] = set()
    for line in lines[start + 1:]:
        m = _HEADING.match(line.strip())
        if m and len(m.group(1)) <= level:
            break
        ids |= {int(n) for n in _CWE.findall(line)}
    if not ids:
        raise FormatChanged("OWASP Mapped CWEs section lists no CWE")
    return [f"CWE-{n}" for n in sorted(ids)]


def page_names(listing) -> dict[int, tuple[str, str]]:
    """rank -> (file name, title) of the category pages; A00 pages (introductions) aren't
    categories."""
    if not isinstance(listing, list):
        raise FormatChanged("OWASP directory listing changed")
    pages: dict[int, tuple[str, str]] = {}
    for item in listing:
        if not isinstance(item, dict):
            raise FormatChanged("OWASP directory listing changed")
        m = _PAGE.fullmatch(str(item.get("name") or ""))
        if item.get("type") != "file" or not m or int(m.group(1)) == 0:
            continue
        rank = int(m.group(1))
        if rank in pages:
            raise FormatChanged("two OWASP pages for one category")
        pages[rank] = (item["name"], m.group(2).replace("_", " "))
    if set(pages) != set(range(1, 11)):
        raise FormatChanged(f"expected OWASP categories A01..A10, found {len(pages)}")
    return pages


def _read_json(downloader, url: str, dest: Path):
    got = downloader.fetch(url, dest, MAX_API_BYTES, headers=API_HEADERS)
    try:
        return json.loads(got.path.read_bytes())
    except (ValueError, UnicodeDecodeError):
        raise FormatChanged("GitHub answer isn't JSON") from None
    finally:
        got.path.unlink(missing_ok=True)


def latest_commit(downloader, workdir: Path) -> str:
    commits = _read_json(downloader, COMMITS_URL, workdir / "owasp-commits.json")
    sha = commits[0].get("sha") if isinstance(commits, list) and commits and isinstance(
        commits[0], dict) else None
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise FormatChanged("GitHub commits answer changed")
    return sha


def collect(conn, downloader, run: CollectionRun, workdir: Path, now: datetime) -> None:
    if not common.is_due(conn, CHECKED, now):
        common.note(run, "not_due")
        return
    common.end_reads(conn)
    sha = latest_commit(downloader, workdir)
    if sha == common.get_cursor(conn, common.SOURCE, COMMIT):
        common.note(run, "unchanged")
        common.set_cursor(conn, common.SOURCE, CHECKED, now.isoformat())
        conn.commit()
        return
    common.end_reads(conn)
    pages = page_names(_read_json(downloader, contents_url(sha), workdir / "owasp-list.json"))
    records = []
    for rank in sorted(pages):
        name, title = pages[rank]
        dest = workdir / f"owasp-{rank:02d}.md"
        got = downloader.fetch(raw_url(sha, name), dest, MAX_PAGE_BYTES)
        try:
            text = got.path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise FormatChanged("OWASP page isn't UTF-8") from None
        finally:
            got.path.unlink(missing_ok=True)
        records.append({"category_id": f"A{rank:02d}:{EDITION}", "edition": EDITION,
                        "rank": rank, "title": title, "cwe_ids": mapped_cwes(text),
                        "source_url": page_url(sha, name), "commit_sha": sha})
    current = common.save(conn, run, "owasp", records,
                          lambda r: f"{EDITION}:{r['category_id'][:3]}", EDITION, now,
                          VOLATILE_KEYS)
    common.record_listing(conn, run_id=run.run_id, source=common.SOURCE, dataset="owasp",
                          scope_id=EDITION, current=current, complete=True)
    common.set_cursor(conn, common.SOURCE, COMMIT, sha)
    common.set_cursor(conn, common.SOURCE, CHECKED, now.isoformat())
    conn.commit()
