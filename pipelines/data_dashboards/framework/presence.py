"""Track which records a scope contains on each pull, as a compact append-only change log."""

from dataclasses import dataclass
from datetime import datetime

from psycopg2.extras import execute_values

# An unchanged scope still gets a new scope_listings row this often (completeness evidence).
LISTING_ROW_EVERY = "24 hours"


@dataclass(frozen=True)
class PresenceEvent:
    natural_id: str
    event: str
    content_hash: str | None


def diff_presence(
    previous: dict[str, str], current: dict[str, str], complete: bool
) -> list[PresenceEvent]:
    """previous/current map natural_id -> content_hash.

    A record missing from an incomplete listing is unknown, not gone, so disappearance is only
    emitted when the listing was complete.
    """
    events: list[PresenceEvent] = []
    for nid, h in sorted(current.items()):
        if nid not in previous:
            events.append(PresenceEvent(nid, "appeared", h))
        elif previous[nid] != h:
            events.append(PresenceEvent(nid, "changed", h))
    if complete:
        for nid in sorted(previous.keys() - current.keys()):
            events.append(PresenceEvent(nid, "disappeared", None))
    return events


def load_present(cur, source: str, dataset: str, scope_id: str) -> dict[str, str]:
    cur.execute(
        """SELECT natural_id, content_hash FROM (
               SELECT DISTINCT ON (natural_id) natural_id, event, content_hash
               FROM observations.presence_events
               WHERE source = %s AND dataset = %s AND scope_id = %s
               ORDER BY natural_id, id DESC) latest
           WHERE event <> 'disappeared'""",
        (source, dataset, scope_id),
    )
    return {nid: h for nid, h in cur.fetchall()}


def known_scopes(conn, source: str, dataset: str) -> set[str]:
    """Scopes that still have at least one record marked present."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT DISTINCT scope_id FROM (
                   SELECT DISTINCT ON (scope_id, natural_id) scope_id, event
                   FROM observations.presence_events
                   WHERE source = %s AND dataset = %s
                   ORDER BY scope_id, natural_id, id DESC) latest
               WHERE event <> 'disappeared'""",
            (source, dataset),
        )
        return {row[0] for row in cur.fetchall()}


def record_listing(
    conn,
    *,
    run_id: str,
    source: str,
    dataset: str,
    scope_id: str,
    current: dict[str, str],
    complete: bool,
    scope_scanned_at: datetime | None = None,
    scope_removed: bool | None = None,
) -> list[PresenceEvent]:
    """Record one listing of a scope and its presence events.

    A listing that changed nothing (no events; same completeness, count, removal flag and scan
    time as the scope's latest row; that row younger than LISTING_ROW_EVERY and from another
    run) doesn't add a row: it confirms the latest one (confirmed_at, confirmed_run_id), so
    "last listed" stays exact without a row per scope per hour. A run with events always gets
    its own row, so a disappearance has its complete listing in the same run."""
    with conn.cursor() as cur:
        previous = load_present(cur, source, dataset, scope_id)
        events = diff_presence(previous, current, complete)
        same = None
        if not events:
            cur.execute(
                """SELECT id FROM observations.scope_listings
                   WHERE source = %s AND dataset = %s AND scope_id = %s
                     AND id = (SELECT max(id) FROM observations.scope_listings
                               WHERE source = %s AND dataset = %s AND scope_id = %s)
                     AND run_id <> %s AND complete = %s AND record_count = %s
                     AND scope_removed IS NOT DISTINCT FROM %s
                     AND scope_scanned_at IS NOT DISTINCT FROM %s
                     AND listed_at > now() - %s::interval""",
                (source, dataset, scope_id, source, dataset, scope_id, run_id, complete,
                 len(current), scope_removed, scope_scanned_at, LISTING_ROW_EVERY),
            )
            same = cur.fetchone()
        if same:
            cur.execute(
                """UPDATE observations.scope_listings
                   SET confirmed_at = now(), confirmed_run_id = %s,
                       confirmations = confirmations + 1
                   WHERE id = %s""",
                (run_id, same[0]),
            )
        else:
            cur.execute(
                """INSERT INTO observations.scope_listings
                       (run_id, source, dataset, scope_id, complete, record_count,
                        scope_scanned_at, scope_removed)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (run_id, source, dataset, scope_id, complete, len(current),
                 scope_scanned_at, scope_removed),
            )
        if events:
            execute_values(
                cur,
                """INSERT INTO observations.presence_events
                       (run_id, source, dataset, scope_id, natural_id, event, content_hash)
                   VALUES %s""",
                [(run_id, source, dataset, scope_id, e.natural_id, e.event, e.content_hash)
                 for e in events],
            )
    return events
