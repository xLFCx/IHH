"""Expected discharge dates (backlog G18): who leaves the hospital soonest.

Only the extracted `expected_discharge_date` field is read. A missing or unreadable
value is "unknown" and sorts last; nothing here ever guesses a date. Dates are
calendar days in Pacific time, because that is where the hospitals and RCP are.
"""

from datetime import date, datetime, timedelta

from kit import timefmt
from kit.schema import TERMINAL

FIELD = "expected_discharge_date"

# Stages where a discharge tomorrow means RCP has not decided yet: open (not in
# TERMINAL) and not yet accepted.
UNDECIDED = tuple(
    s
    for s in ("received", "extracted", "needs_info", "clinical_review")
    if s not in TERMINAL
)


def parse(value) -> date | None:
    """An ISO date (2026-10-20, as extraction writes it), or None. Nothing else."""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def today(now: datetime) -> date:
    return now.astimezone(timefmt.PACIFIC).date()


def dates(conn) -> dict[int, date]:
    """Referral id -> expected discharge date, for referrals where it was extracted."""
    rows = conn.execute(
        "SELECT referral_id, value FROM field WHERE name = ?", (FIELD,)
    ).fetchall()
    out = {}
    for referral_id, value in rows:
        found = parse(value)
        if found is not None:
            out[referral_id] = found
    return out


def sort_key(known: dict[int, date], referral_id: int) -> tuple:
    """Soonest discharge first; unknown dates last; ties by id."""
    found = known.get(referral_id)
    return (0, found, referral_id) if found else (1, date.max, referral_id)


def at_risk(conn, now: datetime) -> list[tuple[int, date]]:
    """Undecided referrals whose patient leaves the hospital today or tomorrow
    (Pacific), or whose date has already passed. Soonest first."""
    known = dates(conn)
    if not known:
        return []
    limit = today(now) + timedelta(days=1)
    marks = ",".join("?" for _ in UNDECIDED)
    rows = conn.execute(
        f"SELECT id FROM referral WHERE stage IN ({marks})", UNDECIDED
    ).fetchall()
    due = [(r[0], known[r[0]]) for r in rows if r[0] in known and known[r[0]] <= limit]
    return sorted(due, key=lambda pair: (pair[1], pair[0]))
