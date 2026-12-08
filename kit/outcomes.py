"""What happened after a referral was declined, placed or withdrawn (G9, G17).

A decline must give a reason: rule IDs the grading said decided it, and/or "other"
text. A placement may record a program or bed and a move-in date. A withdrawal must
give a coded reason ("other" needs text) and who withdrew it; the stage it left is
stored too. Every save is kept. The admin summary shows counts only: no names and
no free text.
"""

import json
from collections import Counter
from datetime import date

from kit import appctx, pipeline, tracker

TABLE = """
CREATE TABLE IF NOT EXISTS outcome (
    id INTEGER PRIMARY KEY,
    referral_id INTEGER NOT NULL REFERENCES referral(id),
    stage TEXT NOT NULL,
    reason_rules_json TEXT NOT NULL DEFAULT '[]',
    reason_other TEXT NOT NULL DEFAULT '',
    program TEXT NOT NULL DEFAULT '',
    move_in TEXT NOT NULL DEFAULT '',
    set_by TEXT NOT NULL,
    at TEXT NOT NULL,
    reason_code TEXT NOT NULL DEFAULT '',
    withdrawn_by TEXT NOT NULL DEFAULT '',
    from_stage TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS outcome_referral ON outcome (referral_id, id);
"""

OUTCOME_STAGES = ("declined", "placed", "withdrawn")
MAX_TEXT = 300
WITHDRAW_REASONS = (
    ("discharged_elsewhere", "Discharged elsewhere"),
    ("patient_declined", "Patient declined"),
    ("could_not_reach", "Could not reach"),
    ("authorization", "Authorization"),
    ("transport", "Transport"),
    ("bed", "No bed"),
    ("other", "Other"),
)
WITHDRAWN_BY = (("patient", "Patient"), ("hospital", "Hospital"), ("rcp", "RCP"))
# Columns added after the table first shipped (G17); fog's table predates them.
_ADDED = ("reason_code", "withdrawn_by", "from_stage")


def _ensure(conn) -> None:
    conn.executescript(TABLE)
    have = {row[1] for row in conn.execute("PRAGMA table_info(outcome)")}
    for column in _ADDED:
        if column not in have:
            conn.executescript(
                f"ALTER TABLE outcome ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
            )


def deciding_rules(conn, rules, referral_id: int) -> list[str]:
    """The rule IDs the grading says decide a decline, in the grading's order."""
    view = pipeline.load_view(conn, rules, referral_id)
    decision = view["decision"] if view else None
    return [g.rule.id for g in decision.deciding] if decision else []


def record(conn, rules, referral_id: int, stage: str, form, editor: str) -> None:
    """Check and store the outcome for a move to `stage`. Raises ValueError with a
    message for the person; does nothing for stages without an outcome. Run it in
    the same transaction as the stage change so a refused move stores nothing."""
    if stage not in OUTCOME_STAGES:
        return
    found = conn.execute(
        "SELECT stage FROM referral WHERE id = ?", (referral_id,)
    ).fetchone()
    if found is None:
        raise LookupError(referral_id)  # the route's 404, same as a stage move
    _ensure(conn)
    reason_rules: list[str] = []
    other = program = move_in = reason_code = withdrawn_by = from_stage = ""
    if stage == "withdrawn":
        reason_code = form.get("withdraw_reason", "")
        if reason_code not in dict(WITHDRAW_REASONS):
            raise ValueError("A withdrawal needs a reason: pick one from the list.")
        other = form.get("withdraw_other", "").strip()[:MAX_TEXT]
        if reason_code == "other" and not other:
            raise ValueError("Write the reason when you pick Other.")
        withdrawn_by = form.get("withdrawn_by", "")
        if withdrawn_by not in dict(WITHDRAWN_BY):
            raise ValueError("Say who withdrew it: the patient, the hospital or RCP.")
        from_stage = found["stage"]
    elif stage == "declined":
        allowed = deciding_rules(conn, rules, referral_id)
        reason_rules = [r for r in dict.fromkeys(form.getlist("reason_rule")) if r]
        unknown = [r for r in reason_rules if r not in allowed]
        if unknown:
            raise ValueError(
                f"{', '.join(unknown)} did not decide this referral. Tick only the "
                "listed rules, or write the reason under Other."
            )
        other = form.get("reason_other", "").strip()[:MAX_TEXT]
        if not reason_rules and not other:
            raise ValueError(
                "A decline needs a reason: tick a rule, or write the reason under Other."
            )
    else:
        program = form.get("program", "").strip()[:MAX_TEXT]
        move_in = form.get("move_in", "").strip()
        if move_in:
            try:
                date.fromisoformat(move_in)
            except ValueError:
                raise ValueError(
                    "The move-in date must be a date, for example 2026-10-20."
                ) from None
    conn.execute(
        "INSERT INTO outcome (referral_id, stage, reason_rules_json, reason_other,"
        " program, move_in, set_by, at, reason_code, withdrawn_by, from_stage)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            referral_id,
            stage,
            json.dumps(reason_rules),
            other,
            program,
            move_in,
            editor,
            tracker.iso(tracker.utcnow()),
            reason_code,
            withdrawn_by,
            from_stage,
        ),
    )


def latest(conn, referral_id: int) -> dict | None:
    _ensure(conn)
    row = conn.execute(
        "SELECT * FROM outcome WHERE referral_id = ? ORDER BY id DESC LIMIT 1",
        (referral_id,),
    ).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["reason_rules"] = json.loads(out.pop("reason_rules_json"))
    return out


def summary(conn) -> dict:
    """Counts only, for referrals that are declined, placed or withdrawn now."""
    _ensure(conn)
    rows = conn.execute(
        "SELECT r.id, r.stage, o.reason_rules_json, o.reason_other, o.program,"
        " o.move_in, o.reason_code, o.withdrawn_by, o.from_stage"
        " FROM referral r LEFT JOIN outcome o ON o.id = ("
        "  SELECT MAX(id) FROM outcome WHERE referral_id = r.id AND stage = r.stage)"
        " WHERE r.stage IN ('declined', 'placed', 'withdrawn')"
    ).fetchall()
    by_rule: Counter = Counter()
    by_reason: Counter = Counter()
    by_stage: Counter = Counter()
    by_who: Counter = Counter()
    out = {
        "declined": 0,
        "declined_other_only": 0,
        "declined_unrecorded": 0,
        "placed": 0,
        "placed_with_program": 0,
        "placed_with_move_in": 0,
        "withdrawn": 0,
        "withdrawn_unrecorded": 0,
    }
    for row in rows:
        if row["stage"] == "withdrawn":
            out["withdrawn"] += 1
            if row["reason_code"] is None:
                out["withdrawn_unrecorded"] += 1
                continue
            by_reason[row["reason_code"]] += 1
            by_stage[row["from_stage"]] += 1
            by_who[row["withdrawn_by"]] += 1
        elif row["stage"] == "declined":
            out["declined"] += 1
            if row["reason_rules_json"] is None:
                out["declined_unrecorded"] += 1
                continue
            rules_ = json.loads(row["reason_rules_json"])
            by_rule.update(rules_)
            if not rules_:
                out["declined_other_only"] += 1
        else:
            out["placed"] += 1
            out["placed_with_program"] += bool(row["program"])
            out["placed_with_move_in"] += bool(row["move_in"])

    def ranked(counter):
        return sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))

    out["by_rule"] = ranked(by_rule)
    out["withdrawn_by_reason"] = ranked(by_reason)
    out["withdrawn_by_stage"] = ranked(by_stage)
    out["withdrawn_by_who"] = ranked(by_who)
    out["reason_labels"] = dict(WITHDRAW_REASONS)
    out["who_labels"] = dict(WITHDRAWN_BY)
    return out


def summary_for_page() -> dict:
    """Template global for the admin status page."""
    return summary(appctx.conn())


def history_note(stage: str, form, typed: str) -> str:
    """The note kept with the stage change. A withdrawal leads with its reason and
    who withdrew it ("Transport, by Patient · No ride on Friday"); other moves keep
    the typed note as it is. Capped like the typed note."""
    if stage != "withdrawn":
        return typed
    reason = dict(WITHDRAW_REASONS).get(form.get("withdraw_reason", ""), "")
    if form.get("withdraw_reason") == "other":
        reason = f"Other: {form.get('withdraw_other', '').strip()}"
    who = dict(WITHDRAWN_BY).get(form.get("withdrawn_by", ""), "")
    lead = f"{reason}, by {who}"
    return (f"{lead} · {typed}" if typed else lead)[:MAX_TEXT]
