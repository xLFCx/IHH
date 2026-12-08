"""A content-free record of each finished shift note: counts, never words.

No note text, jottings, quotes or client names are stored, only how many sentences were
kept, removed and edited, and how many of each kind of check the draft raised. The
table is created on first use, like need_set.
"""

from kit import shiftnote_qc as qc
from kit import tracker

TABLE = """
CREATE TABLE IF NOT EXISTS shiftnote_usage (
    id INTEGER PRIMARY KEY,
    finished_at TEXT NOT NULL,
    login TEXT,
    mode TEXT NOT NULL,
    kept INTEGER NOT NULL,
    removed INTEGER NOT NULL,
    edited INTEGER NOT NULL,
    confirmed INTEGER NOT NULL,
    flag_invented_number INTEGER NOT NULL,
    flag_missing_quote INTEGER NOT NULL,
    flag_staff_gave_med INTEGER NOT NULL,
    flag_other INTEGER NOT NULL,
    left_out_jottings INTEGER NOT NULL
);
"""

MODES = ("sample", "live", "mistakes")
# qc problem kind -> the counted flag it belongs to
FLAG_OF = {
    "number_not_in_source": "flag_invented_number",
    "quote_not_found": "flag_missing_quote",
    "no_source": "flag_missing_quote",
    "staff_gave_med": "flag_staff_gave_med",
}
FLAGS = (
    "flag_invented_number",
    "flag_missing_quote",
    "flag_staff_gave_med",
    "flag_other",
)


def _ensure(conn) -> None:
    conn.executescript(TABLE)


def counts(rows: list[dict], jottings: str, goals: list[dict]) -> dict:
    """Counts for one finished note. `rows` are the reviewed sentences, each with the
    drafted text in "orig", the LVN's text in "text", "evidence" and "decision".

    Flags are counted on the draft as it was first shown, so they say what the checks
    caught, whatever the LVN then did about it."""
    goal_ids = {g["id"] for g in goals}
    out = dict.fromkeys(FLAGS, 0)
    for r in rows:
        drafted = {
            "text": r["orig"],
            "evidence": r["evidence"],
            "goal_ids": r["goal_ids"],
        }
        for p in qc.check_sentence(drafted, jottings, goal_ids):
            out[FLAG_OF.get(p["kind"], "flag_other")] += 1
    whole = {"sections": [{"name": "all", "sentences": [dict(r) for r in rows]}]}
    out["left_out_jottings"] = len(qc.check_draft(whole, jottings, goals)["left_out"])
    out["kept"] = sum(1 for r in rows if r["decision"] == "keep")
    out["removed"] = sum(1 for r in rows if r["decision"] == "remove")
    out["edited"] = sum(
        1
        for r in rows
        if r["decision"] == "keep" and " ".join(r["orig"].split()) != r["text"]
    )
    out["confirmed"] = sum(
        1 for r in rows if r["decision"] == "keep" and r["confirmed"]
    )
    return out


def record(conn, login: str | None, mode: str, c: dict, now=None) -> None:
    _ensure(conn)
    now = now or tracker.utcnow()
    with conn:
        conn.execute(
            "INSERT INTO shiftnote_usage (finished_at, login, mode, kept, removed,"
            " edited, confirmed, flag_invented_number, flag_missing_quote,"
            " flag_staff_gave_med, flag_other, left_out_jottings)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                tracker.iso(now),
                login,
                mode if mode in MODES else "sample",
                c["kept"],
                c["removed"],
                c["edited"],
                c["confirmed"],
                c["flag_invented_number"],
                c["flag_missing_quote"],
                c["flag_staff_gave_med"],
                c["flag_other"],
                c["left_out_jottings"],
            ),
        )


def totals(conn) -> dict:
    """Totals for /admin/status."""
    _ensure(conn)
    row = conn.execute(
        "SELECT COUNT(*) AS notes, COALESCE(SUM(kept), 0) AS kept,"
        " COALESCE(SUM(removed), 0) AS removed, COALESCE(SUM(edited), 0) AS edited,"
        " COALESCE(SUM(confirmed), 0) AS confirmed,"
        " COALESCE(SUM(flag_invented_number), 0) AS flag_invented_number,"
        " COALESCE(SUM(flag_missing_quote), 0) AS flag_missing_quote,"
        " COALESCE(SUM(flag_staff_gave_med), 0) AS flag_staff_gave_med,"
        " COALESCE(SUM(flag_other), 0) AS flag_other,"
        " COALESCE(SUM(left_out_jottings), 0) AS left_out_jottings,"
        " MAX(finished_at) AS last_at FROM shiftnote_usage"
    ).fetchone()
    by_mode = {
        r["mode"]: r["n"]
        for r in conn.execute(
            "SELECT mode, COUNT(*) AS n FROM shiftnote_usage GROUP BY mode"
        )
    }
    people = conn.execute(
        "SELECT COUNT(DISTINCT login) FROM shiftnote_usage WHERE login IS NOT NULL"
    ).fetchone()[0]
    return dict(row) | {"by_mode": by_mode, "people": people}
