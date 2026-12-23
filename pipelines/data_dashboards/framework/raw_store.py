"""Append-only raw storage: every distinct payload is kept once, exactly as received."""

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from typing import Any

from psycopg2 import sql
from psycopg2.extras import Json

_IDENT = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def _without_keys(value: Any, keys: frozenset[str]) -> Any:
    if isinstance(value, dict):
        return {k: _without_keys(v, keys) for k, v in value.items() if k not in keys}
    if isinstance(value, list):
        return [_without_keys(v, keys) for v in value]
    return value


def content_hash(
    dataset: str, natural_id: str, payload: Any, volatile_keys: frozenset[str] = frozenset()
) -> str:
    """Hash of the payload, ignoring `volatile_keys` at any depth (e.g. signed URLs that change
    on every fetch). The stored payload itself is never altered."""
    if volatile_keys:
        payload = _without_keys(payload, volatile_keys)
    canonical = json.dumps(
        {"dataset": dataset, "id": natural_id, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def raw_rows(
    dataset: str,
    records: Iterable[Any],
    natural_id: Callable[[Any], str],
    run_id: str,
    scope_id: str | None = None,
    fetched_at: datetime | None = None,
    volatile_keys: frozenset[str] = frozenset(),
) -> Iterator[dict]:
    ts = fetched_at or datetime.now(UTC)
    for record in records:
        nid = str(natural_id(record))
        yield {
            "content_hash": content_hash(dataset, nid, record, volatile_keys),
            "natural_id": nid,
            "scope_id": scope_id,
            "payload": record,
            "first_fetched_at": ts,
            "run_id": run_id,
        }


def _check_ident(value: str) -> str:
    if not _IDENT.fullmatch(value or ""):
        raise ValueError(f"invalid identifier: {value!r}")
    return value


def store_raw(conn, source: str, dataset: str, rows: Iterable[dict],
              volatile_keys: frozenset[str] = frozenset()) -> int:
    """Insert rows into raw_<source>.<dataset> when they differ from the latest stored version
    of the same natural_id in every scope (scope_id, null-safe). A record that changes back
    (A -> B -> A) is stored again; a record listed in several scopes, with the same or with
    different content in each, is not stored again while none of them changes.

    With `volatile_keys` (the keys the rows' hashes leave out), a row is also not stored when a
    scope's latest stored payload equals it once those top-level keys are removed from both, so
    versions stored before the keys were chosen (hashed with them) count as the same. Such a
    record's hash never matches its old copy, so it's payload-compared on every pull until its
    next real change. Without keys the statement is unchanged.

    Returns how many rows were new. Never updates or deletes.
    """
    schema = "raw_" + _check_ident(source)
    table = _check_ident(dataset)
    values = [
        (r["content_hash"], r["natural_id"], r["scope_id"], Json(r["payload"]),
         r["first_fetched_at"], r["run_id"])
        for r in rows
    ]
    if not values:
        return 0
    columns = [list(col) for col in zip(*values, strict=True)]
    if volatile_keys:
        return _store_ignoring(conn, schema, table, columns, sorted(volatile_keys))
    statement = sql.SQL(
        "WITH incoming (content_hash, natural_id, scope_id, payload, first_fetched_at, run_id) AS ("
        " SELECT * FROM unnest(%s::text[], %s::text[], %s::text[], %s::jsonb[], "
        "%s::timestamptz[], %s::text[])), "
        "latest AS (SELECT DISTINCT ON (natural_id, scope_id) natural_id, content_hash"
        " FROM {schema}.{table}"
        " WHERE natural_id IN (SELECT natural_id FROM incoming)"
        " ORDER BY natural_id, scope_id, first_fetched_at DESC, content_hash) "
        "INSERT INTO {schema}.{table} "
        "(content_hash, natural_id, scope_id, payload, first_fetched_at, run_id) "
        "SELECT DISTINCT ON (i.content_hash) i.content_hash, i.natural_id, i.scope_id, i.payload, "
        "i.first_fetched_at, i.run_id "
        "FROM incoming i "
        "WHERE NOT EXISTS (SELECT 1 FROM latest l WHERE l.natural_id = i.natural_id"
        " AND l.content_hash = i.content_hash) "
        "ORDER BY i.content_hash "
        "ON CONFLICT (content_hash, first_fetched_at) DO NOTHING RETURNING 1"
    ).format(schema=sql.Identifier(schema), table=sql.Identifier(table))
    with conn.cursor() as cur:
        cur.execute(statement, columns)
        return len(cur.fetchall())


def _store_ignoring(conn, schema: str, table: str, columns: list[list], keys: list[str]) -> int:
    """store_raw with volatile keys: the latest-version check also compares payloads without
    the keys. Stored payloads are read by primary key, only for rows whose hash didn't match."""
    statement = sql.SQL(
        "WITH incoming (content_hash, natural_id, scope_id, payload, first_fetched_at, run_id) AS ("
        " SELECT * FROM unnest(%s::text[], %s::text[], %s::text[], %s::jsonb[], "
        "%s::timestamptz[], %s::text[])), "
        "latest AS (SELECT DISTINCT ON (natural_id, scope_id) natural_id, content_hash,"
        " first_fetched_at FROM {schema}.{table}"
        " WHERE natural_id IN (SELECT natural_id FROM incoming)"
        " ORDER BY natural_id, scope_id, first_fetched_at DESC, content_hash), "
        "unmatched AS (SELECT i.* FROM incoming i WHERE NOT EXISTS (SELECT 1 FROM latest l"
        " WHERE l.natural_id = i.natural_id AND l.content_hash = i.content_hash)) "
        "INSERT INTO {schema}.{table} "
        "(content_hash, natural_id, scope_id, payload, first_fetched_at, run_id) "
        "SELECT DISTINCT ON (u.content_hash) u.content_hash, u.natural_id, u.scope_id, u.payload, "
        "u.first_fetched_at, u.run_id "
        "FROM unmatched u "
        "WHERE NOT EXISTS (SELECT 1 FROM latest l JOIN {schema}.{table} s"
        " ON s.content_hash = l.content_hash AND s.first_fetched_at = l.first_fetched_at"
        " WHERE l.natural_id = u.natural_id AND (s.payload - %s::text[]) = (u.payload - %s::text[])) "
        "ORDER BY u.content_hash "
        "ON CONFLICT (content_hash, first_fetched_at) DO NOTHING RETURNING 1"
    ).format(schema=sql.Identifier(schema), table=sql.Identifier(table))
    with conn.cursor() as cur:
        cur.execute(statement, [*columns, keys, keys])
        return len(cur.fetchall())
