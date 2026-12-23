"""Shared pieces of the reference catalogs: storage, cursors and the interest set.

Collectors call the warehouse helpers through this module (common.store_raw, ...), so unit
tests replace them in one place."""

import json
import re
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

import psycopg2
from psycopg2 import sql

from ...framework.cursors import get_cursor, set_cursor
from ...framework.presence import record_listing
from ...framework.raw_store import raw_rows, store_raw
from ...framework.runs import CollectionRun

# record_listing is used by the collectors through this module.
__all__ = ["record_listing"]

SOURCE = "reference"
# Run order: OSV before EPSS, which also scores the CVE aliases of the advisories OSV stored.
DATASETS = ("kev", "osv", "epss", "cwe", "owasp")
# A weekly dataset is due again after this long, so a daily run that starts a little earlier
# than last week's still picks it up.
WEEKLY = timedelta(days=7) - timedelta(hours=12)

CVE_ID = re.compile(r"^CVE-\d{4}-\d{4,}$")
# Ids worth looking up in the catalogs: CVE and GitHub advisory ids, upper-cased.
INTEREST_ID = re.compile(r"^(CVE-\d{4}-\d{4,}|GHSA(-[0-9A-Z]{4}){3})$")


class FormatChanged(ValueError):
    """The file isn't in the shape the parser knows; nothing of it is stored."""

    error_class = "format_changed"


class InterestUnavailable(RuntimeError):
    error_class = "interest_set_unavailable"


def end_reads(conn) -> None:
    """End the transaction the last reads opened, before a download: no transaction stays
    open (holding locks) for as long as a download takes."""
    conn.commit()


def note(run: CollectionRun, error_class: str) -> None:
    parts = [p for p in (run.error_class or "").split(";") if p]
    if error_class not in parts:
        parts.append(error_class)
    run.error_class = ";".join(parts)
    run.status_override = run.status_override or "success"


def save(conn, run: CollectionRun, dataset: str, records: Iterable[dict],
         natural_id: Callable[[dict], str], scope_id: str | None, now: datetime,
         volatile_keys: frozenset[str] = frozenset()) -> dict[str, str]:
    """Store records in raw_reference.<dataset>; returns natural_id -> content hash."""
    rows = list(raw_rows(dataset, records, natural_id, run.run_id, scope_id, now,
                         volatile_keys=volatile_keys))
    new = store_raw(conn, SOURCE, dataset, rows)
    run.records_seen += len(rows)
    run.records_new += new
    return {r["natural_id"]: r["content_hash"] for r in rows}


def read_json_cursor(conn, key: str) -> dict:
    raw = get_cursor(conn, SOURCE, key)
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        value = {}
    return value if isinstance(value, dict) else {}


def write_json_cursor(conn, key: str, value: dict) -> None:
    set_cursor(conn, SOURCE, key, json.dumps(value, sort_keys=True))


_EXTRA_DIGITS = re.compile(r"(\.\d{6})\d+")


def parse_time(value: str) -> datetime:
    """An ISO 8601 time; fractional seconds past microseconds (OSV writes nanoseconds) are
    dropped, whatever the Python version accepts."""
    return datetime.fromisoformat(_EXTRA_DIGITS.sub(r"\1", value.replace("Z", "+00:00"), 1))


def is_due(conn, key: str, now: datetime, every: timedelta = WEEKLY) -> bool:
    """Whether the time stored under `key` is missing, unreadable or `every` old."""
    raw = get_cursor(conn, SOURCE, key)
    try:
        return not raw or now - parse_time(raw) >= every
    except (TypeError, ValueError):
        return True


_XML_ENCODING = re.compile(rb"""^<\?xml[^>]*?\bencoding\s*=\s*["']([A-Za-z0-9._-]+)["']""")
_TEXT_ENCODINGS = frozenset({b"utf-8", b"utf8", b"us-ascii", b"ascii"})


def check_xml(data: bytes) -> None:
    """Refuse XML before parsing unless it is UTF-8 or ASCII (an optional UTF-8 BOM; no other
    BOM, zero bytes or declared encoding), so the byte search that follows sees all markup;
    then refuse any document type or entity declaration (entity expansion, external
    entities)."""
    head = data[3:] if data.startswith(b"\xef\xbb\xbf") else data
    if head[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in head[:4096]:
        raise FormatChanged("XML isn't UTF-8")
    declared = _XML_ENCODING.match(head)
    if declared and declared.group(1).lower() not in _TEXT_ENCODINGS:
        raise FormatChanged("XML declares an encoding other than UTF-8")
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise FormatChanged("XML declares a DOCTYPE or ENTITY")


# --- warehouse helpers (replaced in unit tests) ---

def interest_sql(columns) -> sql.Composed | None:
    """One UNION over the staging columns the enabled sources declare as naming CVE or GHSA
    ids (source.toml vulnerability_ids); None when none does. Names are quoted identifiers."""
    parts = []
    for c in columns:
        column = sql.Identifier(c.column)
        if c.separator is None:
            parts.append(sql.SQL("SELECT DISTINCT upper(btrim({c})) FROM staging.{r} "
                                 "WHERE {c} IS NOT NULL").format(
                c=column, r=sql.Identifier(c.relation)))
        else:
            parts.append(sql.SQL("SELECT DISTINCT upper(btrim(v)) FROM staging.{r}, "
                                 "unnest(string_to_array({c}, {s})) AS v WHERE {c} IS NOT NULL"
                                 ).format(c=column, r=sql.Identifier(c.relation),
                                          s=sql.Literal(c.separator)))
    return sql.SQL(" UNION ").join(parts) if parts else None


def _declared_columns():
    from ... import discovery

    return [c for m in discovery.sources() for c in m.vulnerability_ids]


def interest_ids(conn, columns=None) -> set[str]:
    """CVE and GHSA ids named in the enabled sources' staging (every stored version; each
    source.toml's vulnerability_ids says where). Read-only."""
    statement = interest_sql(_declared_columns() if columns is None else columns)
    if statement is None:
        return set()
    try:
        with conn.cursor() as cur:
            cur.execute(statement)
            values = {row[0] for row in cur.fetchall()}
        # End the read now: an open transaction would hold the staging views (dbt rebuilds
        # them) through every download that follows.
        conn.commit()
    except psycopg2.Error as err:
        conn.rollback()
        raise InterestUnavailable(f"interest set not readable: {type(err).__name__}") from None
    return {v for v in values if isinstance(v, str) and INTEREST_ID.fullmatch(v)}


def latest_payloads(conn, dataset: str, ids: list[str]) -> dict[str, dict]:
    """The latest stored payload of each of `ids` in raw_reference.<dataset>."""
    if not ids:
        return {}
    statement = sql.SQL(
        "SELECT DISTINCT ON (natural_id) natural_id, payload FROM raw_reference.{table}"
        " WHERE natural_id = ANY(%s) ORDER BY natural_id, first_fetched_at DESC"
    ).format(table=sql.Identifier(dataset))
    with conn.cursor() as cur:
        cur.execute(statement, (list(ids),))
        return {row[0]: row[1] for row in cur.fetchall()}


def osv_aliases(conn) -> dict[str, list]:
    """Each stored OSV advisory's aliases, from the version stg_reference__osv keeps: the
    latest modified time, then the latest stored (copies from several ecosystems can differ)."""
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT ON (natural_id) natural_id, payload -> 'aliases'"
                    " FROM raw_reference.osv"
                    " ORDER BY natural_id, (payload ->> 'modified')::timestamptz DESC NULLS LAST,"
                    " first_fetched_at DESC, content_hash")
        return {row[0]: row[1] if isinstance(row[1], list) else [] for row in cur.fetchall()}


def stored_ids(conn, dataset: str) -> set[str]:
    """Every natural id stored in raw_reference.<dataset>."""
    statement = sql.SQL("SELECT DISTINCT natural_id FROM raw_reference.{table}").format(
        table=sql.Identifier(dataset))
    with conn.cursor() as cur:
        cur.execute(statement)
        return {row[0] for row in cur.fetchall()}
