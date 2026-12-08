"""Retry emailed packets whose read failed, from the mail poller (never in a web
request, which has a time limit a slow read can pass).

A read fails for passing reasons too: the day's request limit, an API overload, a
dropped connection. Without this the referral waits in "received" for someone to
press Retry. Bounds, so a packet that always fails cannot burn the day's budget:
at most PER_PASS per poll, BACKOFF between tries of one referral, MAX_TRIES in
all (then its error stays for a person), nothing while the daily limit is
LIMIT_SHARE used, and never in fixtures mode (a fixture miss will not change)."""

import logging
from datetime import datetime, timedelta

from kit import extract, limits, pipeline, stopping, tracker

log = logging.getLogger(__name__)

PER_PASS = 2
BACKOFF = timedelta(minutes=30)
MAX_TRIES = 3
LIMIT_SHARE = 0.9

SCHEMA = """
CREATE TABLE IF NOT EXISTS auto_retry (
    referral_id INTEGER PRIMARY KEY REFERENCES referral(id),
    tries INTEGER NOT NULL,
    last_at TEXT NOT NULL
);
"""


def _budget_left(conn, settings, now) -> bool:
    limit = settings.daily_live_limit
    used = limits.used(conn, "live_request", 86400, now)
    return limit > 0 and used < LIMIT_SHARE * limit


def retry_failed(conn, settings, rules, process_fn=None, now=None) -> list[dict]:
    """Re-read up to PER_PASS failed emailed referrals. Returns what was tried."""
    process_fn = process_fn or pipeline.process
    now = now or tracker.utcnow()
    if settings.extract_mode != "live" or not _budget_left(conn, settings, now):
        return []
    conn.executescript(SCHEMA)
    rows = conn.execute(
        "SELECT r.id, COALESCE(a.tries, 0) AS tries, a.last_at FROM referral r"
        " LEFT JOIN auto_retry a ON a.referral_id = r.id"
        " WHERE r.source = 'email' AND r.stage = 'received' AND r.error != ''"
        # A size refusal never succeeds on the same file: leave it for a person.
        " AND substr(r.error, 1, ?) != ?"
        " ORDER BY r.id",
        (len(extract.TOO_LARGE), extract.TOO_LARGE),
    ).fetchall()
    due = [
        r
        for r in rows
        if r["tries"] < MAX_TRIES
        and (
            r["last_at"] is None
            or now - datetime.fromisoformat(r["last_at"]) >= BACKOFF
        )
    ][:PER_PASS]
    busy = settings.data_dir / "intake.busy"
    tried = []
    try:
        for r in due:
            if stopping.requested():
                break  # graceful stop (G8): finish the current read, start no more
            attempt = r["tries"] + 1
            # Counted before the read, so a crash mid-read still uses up a try.
            with conn:
                conn.execute(
                    "INSERT INTO auto_retry (referral_id, tries, last_at) VALUES (?, ?, ?)"
                    " ON CONFLICT (referral_id) DO UPDATE SET tries = excluded.tries,"
                    " last_at = excluded.last_at",
                    (r["id"], attempt, tracker.iso(now)),
                )
            busy.write_text(tracker.iso(tracker.utcnow()))
            process_fn(conn, settings, rules, r["id"], now=now)
            error = conn.execute(
                "SELECT error FROM referral WHERE id = ?", (r["id"],)
            ).fetchone()[0]
            ok = not error
            log.info(
                "retry referral %s try %s/%s: %s",
                r["id"],
                attempt,
                MAX_TRIES,
                "read" if ok else "still failing",
            )
            tried.append({"id": r["id"], "try": attempt, "ok": ok})
            if not _budget_left(conn, settings, now):
                break
    finally:
        busy.unlink(missing_ok=True)
    return tried
