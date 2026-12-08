"""Counters with a sliding window, kept in SQLite so every worker shares them."""

from datetime import timedelta

from kit import tracker


def _cutoff(window_seconds: int, now) -> str:
    return tracker.iso(now - timedelta(seconds=window_seconds))


def used(conn, key: str, window_seconds: int, now=None) -> int:
    now = now or tracker.utcnow()
    return conn.execute(
        "SELECT COUNT(*) FROM rate_event WHERE key = ? AND at >= ?",
        (key, _cutoff(window_seconds, now)),
    ).fetchone()[0]


def allow(conn, key: str, limit: int, window_seconds: int, now=None) -> bool:
    """True and counted if `key` is under `limit` in the window; else False.

    A refused attempt is not counted, so hammering does not extend the wait."""
    now = now or tracker.utcnow()
    with conn:
        # No window is longer than a day: older rows of any key are dead weight.
        conn.execute("DELETE FROM rate_event WHERE at < ?", (_cutoff(2 * 86400, now),))
        conn.execute(
            "DELETE FROM rate_event WHERE key = ? AND at < ?",
            (key, _cutoff(window_seconds, now)),
        )
        if used(conn, key, window_seconds, now) >= limit:
            return False
        conn.execute(
            "INSERT INTO rate_event (key, at) VALUES (?, ?)", (key, tracker.iso(now))
        )
    return True
