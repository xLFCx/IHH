"""Clinical sign-off when a referral is accepted (gap G4).

Accepting a referral is a clinical decision, and the kit's roles do not say who is a
clinician. So the move to `accepted` needs two things from the person making it: the
name of the clinician who reviewed the referral, and a tick confirming the review
happened (including any rules marked for a person's judgment). Both are stored next to
the stage event and shown in the referral's history. The server refuses the move
without them; the form is only a convenience.

The sign-off lives in its own table, created on first use, so existing databases need
no migration.
"""

REQUIRED_FOR = ("accepted",)
MAX_NAME = 80

_TABLE = (
    "CREATE TABLE IF NOT EXISTS stage_review ("
    " event_id INTEGER PRIMARY KEY REFERENCES stage_event(id),"
    " reviewer TEXT NOT NULL,"
    " confirmed INTEGER NOT NULL,"
    " signed_in_as TEXT NOT NULL)"
)


class SignoffMissing(ValueError):
    pass


def required(stage: str) -> bool:
    return stage in REQUIRED_FOR


def from_form(form) -> str:
    """The reviewer's name, or SignoffMissing saying what is missing."""
    reviewer = " ".join(form.get("reviewer", "").split())[:MAX_NAME]
    ticked = form.get("clinically_reviewed", "") == "1"
    if not reviewer and not ticked:
        raise SignoffMissing(
            "Accepting a referral needs the clinical reviewer's name and the "
            "'clinically reviewed' tick."
        )
    if not reviewer:
        raise SignoffMissing("Enter the name of the clinician who reviewed it.")
    if not ticked:
        raise SignoffMissing("Tick the box to confirm the clinical review happened.")
    return reviewer


def record(conn, event_id: int, reviewer: str, signed_in_as: str) -> None:
    """Call inside the same transaction as the stage change."""
    conn.execute(_TABLE)
    conn.execute(
        "INSERT INTO stage_review (event_id, reviewer, confirmed, signed_in_as)"
        " VALUES (?, ?, 1, ?)",
        (event_id, reviewer, signed_in_as or ""),
    )


def for_referral(conn, referral_id: int) -> dict[int, dict]:
    """Sign-offs on this referral's stage events, keyed by event id."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'stage_review'"
    ).fetchone()
    if not exists:
        return {}
    rows = conn.execute(
        "SELECT r.event_id, r.reviewer, r.signed_in_as FROM stage_review r"
        " JOIN stage_event e ON e.id = r.event_id WHERE e.referral_id = ?",
        (referral_id,),
    ).fetchall()
    return {row[0]: {"reviewer": row[1], "signed_in_as": row[2]} for row in rows}
