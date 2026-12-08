"""Queued reads (G11): in live mode, Upload and Retry store the packet and return at
once; the mail poller reads it, outside any web request.

A live read (OCR plus three model requests) can take longer than a web request may
run. The page says "Queued for reading" and refreshes until the poller has done it.
Each referral is claimed by one poller at a time (an atomic UPDATE). A claim left by
a poller that died is taken over after STALE_CLAIM. Nothing is queued in fixtures
mode, which is instant, or where no mail poller runs, since nothing would empty it."""

import logging
from datetime import timedelta

from kit import limits, pipeline, stopping, tracker

log = logging.getLogger(__name__)

PER_PASS = 2
STALE_CLAIM = timedelta(minutes=30)
WAITING_ALERT = timedelta(minutes=10)
LIMIT_SHARE = 0.9

SCHEMA = """
CREATE TABLE IF NOT EXISTS read_queue (
    referral_id INTEGER PRIMARY KEY REFERENCES referral(id),
    queued_at TEXT NOT NULL,
    claimed_at TEXT
);
"""


def _ensure(conn) -> None:
    conn.executescript(SCHEMA)


def use_queue(settings) -> bool:
    return settings.extract_mode == "live" and settings.email_enabled


def enqueue(conn, rid: int, now=None) -> None:
    _ensure(conn)
    with conn:
        conn.execute(
            "INSERT INTO read_queue (referral_id, queued_at) VALUES (?, ?)"
            " ON CONFLICT (referral_id) DO UPDATE SET queued_at = excluded.queued_at,"
            " claimed_at = NULL",
            (rid, tracker.iso(now or tracker.utcnow())),
        )


def read_or_queue(conn, settings, rules, rid: int) -> bool:
    """What Upload and Retry call. True if queued, False if read at once."""
    if use_queue(settings):
        enqueue(conn, rid)
        return True
    pipeline.process(conn, settings, rules, rid)
    return False


def queued_view(conn, rid: int) -> bool:
    """For the referral page (template global read_queued)."""
    return is_queued(conn, rid)


def is_queued(conn, rid: int) -> bool:
    _ensure(conn)
    row = conn.execute(
        "SELECT 1 FROM read_queue WHERE referral_id = ?", (rid,)
    ).fetchone()
    return row is not None


def claim(conn, rid: int, now=None) -> bool:
    """Take the referral for reading. Only one caller can win, even across processes."""
    now = now or tracker.utcnow()
    stale = tracker.iso(now - STALE_CLAIM)
    with conn:
        cur = conn.execute(
            "UPDATE read_queue SET claimed_at = ? WHERE referral_id = ?"
            " AND (claimed_at IS NULL OR claimed_at < ?)",
            (tracker.iso(now), rid, stale),
        )
    return cur.rowcount == 1


def _budget_left(conn, settings, now) -> bool:
    limit = settings.daily_live_limit
    return (
        limit > 0
        and limits.used(conn, "live_request", 86400, now) < LIMIT_SHARE * limit
    )


def run_queued(conn, settings, rules, process_fn=None, now=None) -> list[int]:
    """Read up to PER_PASS queued referrals. Returns the ids read."""
    process_fn = process_fn or pipeline.process
    now = now or tracker.utcnow()
    if settings.extract_mode != "live":
        return []
    _ensure(conn)
    stale = tracker.iso(now - STALE_CLAIM)
    ids = [
        r[0]
        for r in conn.execute(
            "SELECT referral_id FROM read_queue WHERE claimed_at IS NULL OR claimed_at < ?"
            " ORDER BY queued_at, referral_id",
            (stale,),
        ).fetchall()
    ]
    busy = settings.data_dir / "intake.busy"
    done = []
    try:
        for rid in ids:
            if stopping.requested():
                break  # graceful stop (G8): finish the current read, start no more
            if len(done) >= PER_PASS or not _budget_left(conn, settings, now):
                break
            if not claim(conn, rid, now):
                continue  # another poller has it
            busy.write_text(tracker.iso(tracker.utcnow()))
            try:
                process_fn(conn, settings, rules, rid, now=now)
            finally:
                # Read or failed, it is out of the queue: a failure shows its error and
                # Retry button, and emailed packets are retried by kit.retry.
                with conn:
                    conn.execute("DELETE FROM read_queue WHERE referral_id = ?", (rid,))
            log.info("queued read of referral %s done", rid)
            done.append(rid)
    finally:
        busy.unlink(missing_ok=True)
    return done


def waiting(conn, now=None) -> list[int]:
    """Referrals queued for longer than WAITING_ALERT: the poller may be down."""
    now = now or tracker.utcnow()
    _ensure(conn)
    cutoff = tracker.iso(now - WAITING_ALERT)
    return [
        r[0]
        for r in conn.execute(
            "SELECT referral_id FROM read_queue WHERE queued_at < ? ORDER BY queued_at",
            (cutoff,),
        ).fetchall()
    ]
