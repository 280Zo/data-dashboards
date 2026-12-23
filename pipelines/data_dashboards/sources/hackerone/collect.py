"""Collect HackerOne data into raw history, one phase (ops.collection_runs row) per dataset.

Programs are isolated from each other: a program's records, listing and cursor commit
together; an error in one program is logged and counted, the other programs carry on, and the
phase is recorded as failed at the end (error_class failed_programs:<n>). A program the token
may not read is skipped and counted (denied_programs:<n>); if no program can be read, the
phase is skipped/not_entitled. Only a failed /me/programs listing stops the run.

Attachment files aren't downloaded (owner, 2026-11-24): reports and activities keep their
attachment metadata as received, and an opt-in export will fetch the files.

Endpoints follow https://api.hackerone.com/customer-resources/ (see
docs/superpowers/specs/2026-11-04-hackerone-api-reference.md).
"""

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import islice
from typing import Literal

import requests
from psycopg2.extras import execute_values

from ...framework.cursors import get_cursor, set_cursor
from ...framework.http import ApiError, RequestStats
from ...framework.presence import known_scopes, record_listing
from ...framework.raw_store import raw_rows, store_raw
from ...framework.runs import CollectionRun, collection_run

log = logging.getLogger(__name__)

SOURCE = "hackerone"
OVERLAP = timedelta(minutes=10)
# Attachment links are signed, expire after 60 minutes and change on every fetch. Profile
# picture links change on most fetches too (measured 2026-12-03: 89 of 95 new reporter
# versions differed only there). Left out of the content hash; stored as received.
VOLATILE_KEYS = frozenset({"expiring_url", "profile_picture"})


def _without_members(program: dict) -> dict:
    """A program record without its embedded member list: member data (names, usernames,
    bios) isn't collected (owner, 2026-11-05; the members dataset is off), and the program
    detail endpoint embeds it."""
    rel = program.get("relationships") if isinstance(program, dict) else None
    if not isinstance(rel, dict) or "members" not in rel:
        return program
    return {**program, "relationships": {k: v for k, v in rel.items() if k != "members"}}


PEOPLE_DETAIL_DATASETS = frozenset({"reports", "report_listings", "activities",
                                    "bounty_suggestions", "triage_reviews", "reporters"})
# Where the record is a report: its own reporter keeps a username (owner, 2026-12-03).
REPORTER_USERNAME_DATASETS = frozenset({"reports", "report_listings"})
# Where the record is itself a reporter: it keeps its username (owner, 2026-12-03).
OWN_USERNAME_DATASETS = frozenset({"reporters"})
USER_DETAILS = frozenset({"name", "bio", "location", "website", "profile_picture", "email"})


def _without_people_details(record, dataset: str):
    """A record without people's names, bios, locations, websites, picture links and emails
    (owner, 2026-12-03). Users keep their id, type and role flags; only a report's own
    reporter, or a reporters record itself, keeps a username. Datasets outside
    PEOPLE_DETAIL_DATASETS are returned as they are."""
    if dataset not in PEOPLE_DETAIL_DATASETS:
        return record

    def clean(node, keep_username=False):
        if isinstance(node, list):
            # Only top-level records keep a username; a user inside a list never does.
            return [clean(item) for item in node]
        if not isinstance(node, dict):
            return node
        kind = node.get("type")
        if kind == "user":
            drop = USER_DETAILS if keep_username else USER_DETAILS | {"username"}
        elif isinstance(kind, str) and kind.startswith("activity-"):
            drop = frozenset({"email"})
        else:
            drop = frozenset()
        out = {k: clean(v) for k, v in node.items() if k not in drop}
        if drop and isinstance(out.get("attributes"), dict):
            out["attributes"] = {k: v for k, v in out["attributes"].items() if k not in drop}
        return out

    cleaned = clean(record, keep_username=dataset in OWN_USERNAME_DATASETS)
    if dataset in REPORTER_USERNAME_DATASETS and isinstance(record, dict):
        reporter = ((record.get("relationships") or {}).get("reporter") or {})
        if isinstance(reporter, dict) and isinstance(reporter.get("data"), dict):
            cleaned["relationships"]["reporter"] = {
                **cleaned["relationships"]["reporter"],
                "data": clean(reporter["data"], keep_username=True)}
    return cleaned


def record_id(record) -> str:
    """The record's `id`, or a content hash for records without one."""
    if isinstance(record, dict) and record.get("id") not in (None, ""):
        return str(record["id"])
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def _attribute_id(key: str) -> Callable[[dict], str]:
    def natural_id(record: dict) -> str:
        value = ((record or {}).get("attributes") or {}).get(key)
        return str(value) if value not in (None, "") else record_id(record)
    return natural_id


def _integration_id(record: dict) -> str:
    # The reference's sample shows two integrations sharing one id; the name tells them apart.
    if isinstance(record, dict) and record.get("id") not in (None, ""):
        return f"{record['id']}:{record.get('name') or ''}"
    return record_id(record)


@dataclass(frozen=True)
class ProgramDataset:
    """A dataset read in full from /programs/{id}/{path} for every program, each run."""

    name: str
    path: str
    kind: Literal["paged", "list", "object"]
    natural_id: Callable[[dict], str] = record_id
    # What a 404 means: the program has none (empty listing), or the endpoint isn't
    # available for it (skipped and counted).
    on_404: Literal["empty", "unavailable"] = "unavailable"
    # Single objects (one per program) are keyed by the program id, whatever their own id.
    by_program: bool = False
    # Needs an extra role (the reference names Program Management, Report Management or
    # Program Member): a 403 with permission wording is not_entitled (see _role_denied).
    needs_role: bool = False


PROGRAM_DATASETS: tuple[ProgramDataset, ...] = (
    ProgramDataset("swag", "swag", "paged", needs_role=True),
    ProgramDataset("thanks", "thanks", "paged", _attribute_id("user_id")),
    ProgramDataset("reporters", "reporters", "paged"),
    ProgramDataset("allowed_reporters", "allowed_reporters", "paged", needs_role=True),
    ProgramDataset("allowed_reporters_history", "allowed_reporters_history", "paged",
                   needs_role=True),
    ProgramDataset("audit_log", "audit_log", "paged", needs_role=True),
    ProgramDataset("cve_requests", "cve_requests", "list"),
    ProgramDataset("campaigns", "campaigns", "paged", needs_role=True),
    # One object per program; natural id = program id. 404 = no bounty table.
    ProgramDataset("bounty_table", "bounty_table", "object", on_404="empty", by_program=True,
                   needs_role=True),
    ProgramDataset("scope_exclusions", "scope_exclusions", "list"),
    ProgramDataset("triage_reviews", "triage_reviews", "paged"),
    ProgramDataset("common_responses", "common_responses", "paged"),
    ProgramDataset("hacker_invitations", "hacker_invitations", "paged", needs_role=True),
    ProgramDataset("members", "members", "paged"),
    ProgramDataset("integrations", "integrations", "list", _integration_id, needs_role=True),
    ProgramDataset("billing_balance", "billing/balance", "object", by_program=True,
                   needs_role=True),
)

# Datasets HACKERONE_DISABLED_DATASETS can turn off, and the ones off by default (owner,
# 2026-11-05: financial, access and program-administration data no findings story uses).
SWITCHABLE = frozenset({d.name for d in PROGRAM_DATASETS} | {"billing_transactions"})
DEFAULT_DISABLED = frozenset({
    "billing_balance", "billing_transactions", "members", "audit_log", "allowed_reporters",
    "allowed_reporters_history", "hacker_invitations", "swag", "campaigns", "integrations",
    "common_responses"})
TURNED_OFF = "turned_off"


def disabled_datasets(raw: str | None) -> frozenset[str]:
    """HACKERONE_DISABLED_DATASETS: empty means DEFAULT_DISABLED, "none" turns nothing off,
    otherwise comma-separated dataset names."""
    raw = (raw or "").strip()
    if not raw:
        return DEFAULT_DISABLED
    if raw.lower() == "none":
        return frozenset()
    names = [v.strip() for v in raw.split(",")]
    for name in names:
        if name not in SWITCHABLE:
            raise ValueError(f"HACKERONE_DISABLED_DATASETS: {name[:63]!r} isn't a dataset that "
                             "can be turned off")
    return frozenset(names)


# Payment transactions run last: their 5/min budget makes a backfill slow, and reports
# matter more.
PHASES = ("programs", "structured_scopes", "weaknesses", *(d.name for d in PROGRAM_DATASETS),
          "activities", "reports", "bounty_suggestions", "billing_transactions")
# Every raw table. report_listings is written by the reports phase.
TABLES = (*PHASES[:PHASES.index("reports") + 1], "report_listings",
          *PHASES[PHASES.index("reports") + 1:])

# Payment-transaction months read per program per run (the rest of a backfill resumes from
# the cursor next run): HACKERONE_TRANSACTION_MONTHS_PER_RUN, 1..MAX_MONTHS_PER_RUN.
DEFAULT_MONTHS_PER_RUN = 12
MAX_MONTHS_PER_RUN = 120


class InvalidConfiguration(ValueError):
    error_class = "invalid_configuration"


def months_per_run() -> int:
    raw = os.environ.get("HACKERONE_TRANSACTION_MONTHS_PER_RUN", "").strip()
    if not raw:
        return DEFAULT_MONTHS_PER_RUN
    try:
        value = int(raw)
    except ValueError:
        raise InvalidConfiguration("HACKERONE_TRANSACTION_MONTHS_PER_RUN must be a whole number"
                                   ) from None
    if not 1 <= value <= MAX_MONTHS_PER_RUN:
        raise InvalidConfiguration(
            f"HACKERONE_TRANSACTION_MONTHS_PER_RUN must be 1..{MAX_MONTHS_PER_RUN}")
    return value


class CollectionFailed(RuntimeError):
    def __init__(self, failed: list[str], results: dict | None = None) -> None:
        super().__init__(f"HackerOne phases failed: {', '.join(failed)}")
        self.failed = failed
        self.results = results or {}


class UnitsFailed(RuntimeError):
    """Some programs (or reports) of a phase failed; the others were kept."""

    def __init__(self, unit: str, count: int) -> None:
        super().__init__(f"{count} {unit} failed")
        self.error_class = f"failed_{unit}:{count}"


class TooManyFailedReports(RuntimeError):
    """Every report of a program failed, or more than half of 10 or more."""


# Reports committed (with a resume position) every this many.
REPORT_BATCH = 200


def _report_key(rid: str) -> tuple[int, str]:
    # Report ids are numbers; order them as numbers without trusting that they are.
    return len(rid), rid


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _load_ids(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        value = None
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    log.warning("HackerOne: ignoring an unreadable report retry list")
    return []


def _load_report_resume(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        value = json.loads(raw)
        if (isinstance(value.get("through"), str) and isinstance(value.get("after"), str)
                and all(isinstance(v, str) for v in value.get("retry") or [])):
            _parse_time(value["through"])
            return value
    except (ValueError, AttributeError, TypeError):
        pass
    log.warning("HackerOne: ignoring an unreadable reports resume position")
    return None


def _not_entitled(err: ApiError) -> bool:
    """A 403 because the token lacks permission. Other 403s (plan, IP allowlist) are failures."""
    return err.status == 403 and "does not have permission" in (err.detail or "").lower()


_ROLE_WORDING = re.compile(r"permission|not authori[sz]ed|forbidden", re.IGNORECASE)


def _role_denied(err: ApiError) -> bool:
    """For datasets that need an extra role (Program Management, Report Management, Program
    Member): a 403 whose errors[].title or detail mentions permission, not authorized or
    forbidden also means the token lacks that role. Wording-based; see the ledger."""
    if _not_entitled(err):
        return True
    text = " ".join(t for t in (getattr(err, "title", None), err.detail) if t)
    return err.status == 403 and bool(_ROLE_WORDING.search(text))


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _since(conn, key: str) -> str | None:
    value = get_cursor(conn, SOURCE, key)
    if not value:
        return None
    return _iso(datetime.fromisoformat(value.replace("Z", "+00:00")) - OVERLAP)


def _month(value) -> tuple[int, int] | None:
    """(year, month) from 'YYYY-MM' or an ISO timestamp."""
    if not isinstance(value, str) or len(value) < 7:
        return None
    try:
        return int(value[0:4]), int(value[5:7])
    except ValueError:
        return None


def _months(start: tuple[int, int], end: tuple[int, int]) -> Iterator[tuple[int, int]]:
    year, month = min(start, end)
    while (year, month) <= end:
        yield year, month
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def _delta(before: RequestStats, after: RequestStats) -> RequestStats:
    return RequestStats(
        requests=after.requests - before.requests,
        retries=after.retries - before.retries,
        http_429=after.http_429 - before.http_429,
        http_errors=after.http_errors - before.http_errors,
    )


def _note(run: CollectionRun, error_class: str) -> None:
    parts = [p for p in (run.error_class or "").split(";") if p]
    if error_class not in parts:
        parts.append(error_class)
    run.error_class = ";".join(parts)
    run.status_override = run.status_override or "success"


def _save(conn, run_id: str, dataset: str, records: list, scope_id: str, now: datetime,
          natural_id: Callable[[dict], str] = record_id) -> tuple[dict[str, str], int, int]:
    """Store records; (natural_id -> content hash, rows seen, rows new)."""
    rows = list(raw_rows(dataset, records, natural_id, run_id, scope_id, now,
                         volatile_keys=VOLATILE_KEYS))
    new = store_raw(conn, SOURCE, dataset, rows)
    return {r["natural_id"]: r["content_hash"] for r in rows}, len(rows), new


# --- warehouse helpers (patched in unit tests) ---

def record_availability(conn, run_id: str, dataset: str, scope_id: str,
                        markers: list[tuple]) -> None:
    """markers: (natural_id, 'available' | 'unavailable', http status, detail)."""
    if not markers:
        return
    with conn.cursor() as cur:
        execute_values(
            cur,
            """INSERT INTO observations.record_availability
                   (run_id, source, dataset, scope_id, natural_id, status, http_status, detail)
               VALUES %s""",
            [(run_id, SOURCE, dataset, scope_id, *m) for m in markers],
        )


def unavailable_records(conn, dataset: str, scope_id: str) -> set[str]:
    """Records whose latest availability marker in this scope is 'unavailable'."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT natural_id FROM (
                   SELECT DISTINCT ON (natural_id) natural_id, status
                   FROM observations.record_availability
                   WHERE source = %s AND dataset = %s AND scope_id = %s
                   ORDER BY natural_id, id DESC) latest
               WHERE status = 'unavailable'""",
            (SOURCE, dataset, scope_id),
        )
        return {r[0] for r in cur.fetchall()}


# --- collection ---

def collect(conn, client, run_id: str, now: datetime,
            disabled: frozenset[str] = frozenset()) -> dict[str, dict]:
    """disabled: datasets turned off (no request, no listing, recorded skipped / turned_off)."""
    results: dict[str, dict] = {}
    failed: list[str] = []

    def turned_off(run):
        run.status_override, run.error_class = "skipped", TURNED_OFF

    def phase(dataset: str, body: Callable[[CollectionRun], None]) -> bool:
        if dataset in disabled:
            body = turned_off
        before = client.stats()
        run = CollectionRun(run_id, SOURCE, dataset)
        try:
            with collection_run(conn, run_id, SOURCE, dataset) as run:
                try:
                    body(run)
                finally:
                    run.stats = _delta(before, client.stats())
        except Exception as exc:
            log.exception("HackerOne phase %s failed", dataset)
            failed.append(dataset)
            results[dataset] = {"status": "failure", "seen": run.records_seen,
                                "new": run.records_new,
                                "error_class": getattr(exc, "error_class", None)
                                or type(exc).__name__}
            return False
        results[dataset] = {"status": run.status_override or "success",
                            "seen": run.records_seen, "new": run.records_new,
                            "error_class": run.error_class}
        return True

    def keep(run: CollectionRun, seen: int, new: int) -> None:
        conn.commit()
        run.records_seen += seen
        run.records_new += new

    def finish(run: CollectionRun, unit: str, total: int, denied: int = 0,
               unavailable: int = 0, errors: int = 0) -> None:
        if total and denied + unavailable == total:
            run.status_override = "skipped"
            if denied:
                _note(run, "not_entitled")
            if unavailable:
                _note(run, "not_available")
        else:
            if denied:
                _note(run, f"denied_{unit}:{denied}")
            if unavailable:
                _note(run, f"unavailable_{unit}:{unavailable}")
        if errors:
            raise UnitsFailed(unit, errors)

    programs: list[dict] = []
    # Programs listed by /me/programs whose detail failed: not read this run, never "gone".
    unread: set[str] = set()
    roster = {"complete": False}

    def handle_of(program: dict) -> str | None:
        return ((program or {}).get("attributes") or {}).get("handle")

    def do_programs(run):
        summaries = list(client.program_summaries())
        if not summaries and "me" in known_scopes(conn, SOURCE, "programs"):
            # Programs were listed before and now none are: far more likely lost access than
            # every program deleted. Keep everything as it was and say so.
            log.warning("HackerOne /me/programs returned no programs (it did before); "
                        "skipping HackerOne this run")
            roster["no_programs"] = True
            run.status_override = "skipped"
            _note(run, "no_programs")
            return
        records, summary_only, errors = [], 0, 0
        for summary in summaries:
            pid = str(summary["id"])
            try:
                records.append(client.program(pid))
            except ApiError as err:
                if err.status == 404 or _not_entitled(err):
                    # Keep what /me/programs said about it; its other data is still read.
                    log.warning("HackerOne program %s detail returned %s; keeping its summary",
                                pid, err.status)
                    records.append(summary)
                    summary_only += 1
                    continue
                log.warning("HackerOne program %s detail failed (%s); skipping it this run",
                            pid, err)
                errors += 1
                unread.add(handle_of(summary) or pid)
            except Exception as exc:
                log.warning("HackerOne program %s detail failed (%s); skipping it this run",
                            pid, type(exc).__name__)
                errors += 1
                unread.add(handle_of(summary) or pid)
        records = [_without_members(r) for r in records]
        current, seen, new = _save(conn, run_id, "programs", records, "me", now)
        record_listing(conn, run_id=run_id, source=SOURCE, dataset="programs", scope_id="me",
                       current=current, complete=not errors)
        keep(run, seen, new)
        programs.extend(records)
        roster["complete"] = True
        if summary_only:
            _note(run, f"summary_only_programs:{summary_only}")
        if errors:
            raise UnitsFailed("programs", errors)

    if not phase("programs", do_programs) and not roster["complete"]:
        raise CollectionFailed(failed, results)
    if roster.get("no_programs"):
        def no_programs(run):
            run.status_override = "skipped"
            _note(run, "no_programs")

        for name in PHASES[1:]:
            phase(name, no_programs)
        results["report_listings"] = dict(results["reports"])
        return results

    handles = [(str(p["id"]), handle_of(p)) for p in programs if handle_of(p)]
    created = {handle_of(p): (p.get("attributes") or {}).get("created_at") for p in programs}

    def remove_gone(dataset: str) -> None:
        # A program no longer returned by /me/programs: its scope is gone, so everything in it is.
        if not roster["complete"]:
            return
        present = {handle for _, handle in handles} | unread
        for scope_id in sorted(known_scopes(conn, SOURCE, dataset) - present):
            record_listing(conn, run_id=run_id, source=SOURCE, dataset=dataset,
                           scope_id=scope_id, current={}, complete=True, scope_removed=True)
        conn.commit()

    def per_program(dataset: str, fetch: Callable[[str], object],
                    natural_id: Callable[[dict], str] = record_id,
                    on_404: str = "error", by_program: bool = False,
                    needs_role: bool = False) -> Callable[[CollectionRun], None]:
        denied_check = _role_denied if needs_role else _not_entitled

        def body(run):
            denied = unavailable = errors = 0
            for program_id, handle in handles:
                try:
                    try:
                        records = list(fetch(program_id))
                    except ApiError as err:
                        if err.status == 404 and on_404 == "empty":
                            records = []
                        else:
                            raise
                    records = [_without_people_details(r, dataset) for r in records]
                    key = (lambda _r, pid=program_id: pid) if by_program else natural_id
                    current, seen, new = _save(conn, run_id, dataset, records, handle, now, key)
                    record_listing(conn, run_id=run_id, source=SOURCE, dataset=dataset,
                                   scope_id=handle, current=current, complete=True)
                    keep(run, seen, new)
                except ApiError as err:
                    conn.rollback()
                    if denied_check(err):
                        log.warning("HackerOne %s for %s: no permission; skipped", dataset, handle)
                        denied += 1
                    elif err.status == 404 and on_404 == "unavailable":
                        log.warning("HackerOne %s for %s: not available (404); skipped",
                                    dataset, handle)
                        unavailable += 1
                    else:
                        log.warning("HackerOne %s for %s failed: %s", dataset, handle, err)
                        errors += 1
                except Exception as exc:
                    conn.rollback()
                    log.warning("HackerOne %s for %s failed: %s", dataset, handle,
                                type(exc).__name__)
                    errors += 1
            remove_gone(dataset)
            finish(run, "programs", len(handles), denied, unavailable, errors)
        return body

    phase("structured_scopes", per_program("structured_scopes", client.structured_scopes))
    phase("weaknesses", per_program("weaknesses", client.weaknesses))
    for spec in PROGRAM_DATASETS:
        phase(spec.name, per_program(
            spec.name, lambda pid, spec=spec: client.program_records(pid, spec.path, spec.kind),
            spec.natural_id, spec.on_404, spec.by_program, spec.needs_role))

    activity_report_ids: dict[str, set[str]] = {handle: set() for _, handle in handles}

    def do_activities(run):
        denied = errors = 0
        for _, handle in handles:
            key = f"activities:{handle}"
            try:
                records = [_without_people_details(r, "activities")
                           for r in client.activities(handle, _since(conn, key))]
                _, seen, new = _save(conn, run_id, "activities", records, handle, now)
                stamps = [a["attributes"]["updated_at"] for a in records
                          if (a.get("attributes") or {}).get("updated_at")]
                if stamps:
                    set_cursor(conn, SOURCE, key, max(stamps))
                keep(run, seen, new)
            except ApiError as err:
                conn.rollback()
                if _not_entitled(err):
                    log.warning("HackerOne activities for %s: no permission; skipped", handle)
                    denied += 1
                else:
                    log.warning("HackerOne activities for %s failed: %s", handle, err)
                    errors += 1
                continue
            except Exception as exc:
                conn.rollback()
                log.warning("HackerOne activities for %s failed: %s", handle, type(exc).__name__)
                errors += 1
                continue
            for a in records:
                report_id = (a.get("attributes") or {}).get("report_id")
                if report_id is not None:
                    activity_report_ids[handle].add(str(report_id))
        finish(run, "programs", len(handles), denied, errors=errors)

    phase("activities", do_activities)

    fetched_reports: list[tuple[str, str]] = []
    listing_counts = {"seen": 0, "new": 0}

    def report_pass(run, handle: str) -> int:
        """Read one program's changed reports; returns how many were skipped.

        The /reports listing is stored in chunks as it arrives (only ids and last_activity_at
        are kept). Reports are fetched in key order and committed every REPORT_BATCH with a
        resume position ('reports:<handle>:resume'), so a long backfill keeps its progress. A
        report answering with any other error than 404/permission-403 (5xx after retries, 400,
        a timeout) is skipped, counted, and retried next run ('reports:<handle>:retry'); the
        program fails when every report failed, or more than half of 10 or more.
        """
        key, resume_key, retry_key = (f"reports:{handle}", f"reports:{handle}:resume",
                                      f"reports:{handle}:retry")
        saved_resume = get_cursor(conn, SOURCE, resume_key)
        resume = _load_report_resume(saved_resume)
        saved_retry = get_cursor(conn, SOURCE, retry_key)
        retry = set(_load_ids(saved_retry)) | set((resume or {}).get("retry") or [])
        through = (resume or {}).get("through") or _iso(now)
        # /reports listing rows stored since the last commit; they count once committed.
        pending = {"listed_seen": 0, "listed_new": 0}

        listed: dict[str, object] = {}
        chunk: list = []

        def flush_listing() -> None:
            _, seen, new = _save(conn, run_id, "report_listings", chunk, handle, now)
            pending["listed_seen"] += seen
            pending["listed_new"] += new
            chunk.clear()

        for record in client.report_listing(handle, _since(conn, key)):
            listed[record_id(record)] = ((record or {}).get("attributes") or {}).get(
                "last_activity_at")
            chunk.append(_without_people_details(record, "report_listings"))
            if len(chunk) >= REPORT_BATCH:
                flush_listing()
        if chunk:
            flush_listing()

        def due(rid: str) -> bool:
            if resume is None or rid in activity_report_ids[handle] or rid in retry:
                return True
            if _report_key(rid) > _report_key(resume["after"]):
                return True
            # Done before the interruption; again only if it changed since.
            changed = listed.get(rid)
            try:
                return _parse_time(changed) > _parse_time(through) - OVERLAP
            except (AttributeError, TypeError, ValueError):
                return True

        wanted = sorted((rid for rid in activity_report_ids[handle] | set(listed) | retry
                         if due(rid)), key=_report_key)
        listed.clear()
        was_unavailable = unavailable_records(conn, "reports", handle)
        records: list = []
        got: list[str] = []
        markers: list[tuple] = []
        failed: list[str] = []
        written: list[str] = []
        ok = 0

        def commit_batch(after: str | None) -> None:
            _, seen, new = _save(conn, run_id, "reports", records, handle, now)
            record_availability(conn, run_id, "reports", handle, markers)
            if after is not None:
                set_cursor(conn, SOURCE, resume_key, json.dumps(
                    {"through": through, "after": after, "retry": sorted(failed, key=_report_key)}))
                written.append(after)
            keep(run, seen, new)
            listing_counts["seen"] += pending["listed_seen"]
            listing_counts["new"] += pending["listed_new"]
            pending.update(listed_seen=0, listed_new=0)
            fetched_reports.extend((handle, rid) for rid in got)
            records.clear()
            got.clear()
            markers.clear()

        for rid in wanted:
            try:
                report = client.report(rid)
            except ApiError as err:
                # Deleted, transferred or hidden: mark it, don't close it, carry on.
                if err.status == 404 or _not_entitled(err):
                    log.warning("HackerOne report %s returned %s; marked unavailable",
                                rid, err.status)
                    markers.append((rid, "unavailable", err.status, err.detail))
                    continue
                log.warning("HackerOne report %s failed (%s); skipped this run", rid, err)
                failed.append(rid)
                continue
            except (requests.RequestException, ValueError) as exc:
                log.warning("HackerOne report %s failed (%s); skipped this run", rid,
                            type(exc).__name__)
                failed.append(rid)
                continue
            ok += 1
            records.append(_without_people_details(report, "reports"))
            got.append(rid)
            if rid in was_unavailable:
                markers.append((rid, "available", 200, None))
            if len(records) >= REPORT_BATCH:
                commit_batch(after=rid)

        total = ok + len(failed)
        if failed and (ok == 0 or (total >= 10 and len(failed) * 2 > total)):
            raise TooManyFailedReports(f"{handle}: {len(failed)} of {total} reports failed")
        # The pass is complete: the cursor, the retry list and the cleared resume position
        # commit together with the last batch.
        set_cursor(conn, SOURCE, key, _iso(now))
        if failed or saved_retry:
            set_cursor(conn, SOURCE, retry_key,
                       json.dumps(sorted(failed, key=_report_key)) if failed else "")
        if saved_resume or written:
            set_cursor(conn, SOURCE, resume_key, "")
        commit_batch(after=None)
        return len(failed)

    def do_reports(run):
        denied = errors = skipped = 0
        for _, handle in handles:
            try:
                skipped += report_pass(run, handle)
            except ApiError as err:
                conn.rollback()
                if _not_entitled(err):
                    log.warning("HackerOne reports for %s: no permission; skipped", handle)
                    denied += 1
                else:
                    log.warning("HackerOne reports for %s failed: %s", handle, err)
                    errors += 1
            except Exception as exc:
                conn.rollback()
                log.warning("HackerOne reports for %s failed: %s", handle, type(exc).__name__)
                errors += 1
        if skipped:
            _note(run, f"skipped_reports:{skipped}")
        finish(run, "programs", len(handles), denied, errors=errors)

    phase("reports", do_reports)
    results["report_listings"] = {**results["reports"], **listing_counts}

    def do_bounty_suggestions(run):
        denied = unavailable = errors = 0
        for _, report_id in fetched_reports:
            try:
                records = [_without_people_details(r, "bounty_suggestions")
                           for r in client.bounty_suggestions(report_id)]
                current, seen, new = _save(conn, run_id, "bounty_suggestions", records,
                                           report_id, now)
                record_listing(conn, run_id=run_id, source=SOURCE, dataset="bounty_suggestions",
                               scope_id=report_id, current=current, complete=True)
                keep(run, seen, new)
            except ApiError as err:
                conn.rollback()
                if _not_entitled(err):
                    denied += 1
                elif err.status == 404:
                    unavailable += 1
                else:
                    log.warning("HackerOne bounty suggestions for %s failed: %s", report_id, err)
                    errors += 1
            except Exception as exc:
                conn.rollback()
                log.warning("HackerOne bounty suggestions for %s failed: %s", report_id,
                            type(exc).__name__)
                errors += 1
        finish(run, "reports", len(fetched_reports), denied, unavailable, errors)

    phase("bounty_suggestions", do_bounty_suggestions)

    def do_billing_transactions(run):
        # Listed per month (the API's only period); each finished month moves the cursor, and
        # the cursor's month is read again next run since it may still grow. At most
        # months_per_run() months per program per run; a backfill continues next run.
        limit = months_per_run()
        this_month = (now.year, now.month)
        denied = errors = 0
        for program_id, handle in handles:
            key = f"billing_transactions:{handle}"
            start = (_month(get_cursor(conn, SOURCE, key)) or _month(created.get(handle))
                     or this_month)
            try:
                for year, month in islice(_months(start, this_month), limit):
                    records = list(client.billing_transactions(program_id, year, month))
                    scope_id = f"{handle}:{year:04d}-{month:02d}"
                    current, seen, new = _save(conn, run_id, "billing_transactions", records,
                                               scope_id, now)
                    record_listing(conn, run_id=run_id, source=SOURCE,
                                   dataset="billing_transactions", scope_id=scope_id,
                                   current=current, complete=True)
                    set_cursor(conn, SOURCE, key, f"{year:04d}-{month:02d}")
                    keep(run, seen, new)
            except ApiError as err:
                conn.rollback()
                # The reference says missing permission shows as 403 or 404 here.
                if _role_denied(err) or err.status == 404:
                    log.warning("HackerOne billing transactions for %s: no access (%s); skipped",
                                handle, err.status)
                    denied += 1
                else:
                    log.warning("HackerOne billing transactions for %s failed: %s", handle, err)
                    errors += 1
            except Exception as exc:
                conn.rollback()
                log.warning("HackerOne billing transactions for %s failed: %s", handle,
                            type(exc).__name__)
                errors += 1
        finish(run, "programs", len(handles), denied, errors=errors)

    phase("billing_transactions", do_billing_transactions)

    if failed:
        raise CollectionFailed(failed, results)
    return results
