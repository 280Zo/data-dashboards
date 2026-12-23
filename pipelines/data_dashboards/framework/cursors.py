"""Incremental cursors per source, stored in the warehouse so rebuilt containers resume."""


def get_cursor(conn, source: str, key: str) -> str | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT value FROM ops.source_cursors WHERE source = %s AND cursor_key = %s",
            (source, key),
        )
        row = cur.fetchone()
    return row[0] if row else None


def set_cursor(conn, source: str, key: str, value: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO ops.source_cursors (source, cursor_key, value)
               VALUES (%s, %s, %s)
               ON CONFLICT (source, cursor_key)
               DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
            (source, key, value),
        )
