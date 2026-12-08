"""Move-in checklist between accepted and placed (G23).

Accepting a referral is not the end: before the patient arrives, authorization,
transport, medications and an arrival time all have to be sorted. Each item is
ticked by a person, with who and when. A hint shows what the packet itself says
about authorization and insurance, read from its extracted fields and nothing
more. Open items on an accepted referral are an attention item; moving to
placed with items open is allowed, and the page says so."""

from flask import Blueprint, redirect, render_template, request, url_for

from kit import appctx, auth, tracker

bp = Blueprint("movein", __name__)

ITEMS = (
    ("authorization", "Authorization confirmed"),
    ("transport", "Transport arranged"),
    ("medications", "Medications and supply plan"),
    ("arrival", "Arrival date and time"),
)
LABELS = dict(ITEMS)
STAGES = ("accepted", "placed")
NOTE_MAX = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS movein_item (
    referral_id INTEGER NOT NULL REFERENCES referral(id),
    item TEXT NOT NULL,
    done_by TEXT NOT NULL,
    done_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (referral_id, item)
);
"""


class ChecklistError(ValueError):
    pass


def _ensure(conn) -> None:
    conn.executescript(SCHEMA)


def _hint(conn, rid: int) -> str:
    fields = dict(
        conn.execute(
            "SELECT name, value FROM field WHERE referral_id = ?"
            " AND name IN ('authorization', 'insurance_plan') AND value IS NOT NULL",
            (rid,),
        ).fetchall()
    )
    parts = []
    if fields.get("authorization"):
        parts.append(f"authorization {fields['authorization']}")
    if fields.get("insurance_plan"):
        parts.append(f"insurance plan {fields['insurance_plan']}")
    return "Packet says: " + "; ".join(parts) if parts else ""


def view(conn, rid: int) -> dict:
    _ensure(conn)
    row = conn.execute("SELECT stage FROM referral WHERE id = ?", (rid,)).fetchone()
    stage = row["stage"] if row else ""
    done = {
        r["item"]: r
        for r in conn.execute(
            "SELECT * FROM movein_item WHERE referral_id = ?", (rid,)
        ).fetchall()
    }
    items = [
        {
            "key": key,
            "label": label,
            "done": key in done,
            "done_by": done[key]["done_by"] if key in done else "",
            "done_at": done[key]["done_at"] if key in done else "",
            "note": done[key]["note"] if key in done else "",
        }
        for key, label in ITEMS
    ]
    return {
        "applies": stage in STAGES,
        "stage": stage,
        "items": items,
        "open": sum(1 for i in items if not i["done"]),
        "hint": _hint(conn, rid),
    }


def set_item(conn, rid: int, key: str, done: bool, actor: str, note="", now=None):
    if key not in LABELS:
        raise ChecklistError(f"{key!r} is not a move-in checklist item")
    _ensure(conn)
    row = conn.execute("SELECT stage FROM referral WHERE id = ?", (rid,)).fetchone()
    if row is None or row["stage"] not in STAGES:
        raise ChecklistError("the move-in checklist starts once a referral is accepted")
    with conn:
        if done:
            conn.execute(
                "INSERT INTO movein_item (referral_id, item, done_by, done_at, note)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (referral_id, item) DO UPDATE SET"
                " done_by = excluded.done_by, done_at = excluded.done_at,"
                " note = excluded.note",
                (
                    rid,
                    key,
                    actor,
                    tracker.iso(now or tracker.utcnow()),
                    note[:NOTE_MAX],
                ),
            )
        else:
            conn.execute(
                "DELETE FROM movein_item WHERE referral_id = ? AND item = ?", (rid, key)
            )


def incomplete(conn) -> list[dict]:
    """Accepted referrals with open items, for the attention list. Read only."""
    _ensure(conn)
    out = []
    for (rid,) in conn.execute(
        "SELECT id FROM referral WHERE stage = 'accepted' ORDER BY id"
    ).fetchall():
        open_items = [i["label"] for i in view(conn, rid)["items"] if not i["done"]]
        if open_items:
            out.append({"id": rid, "open_items": open_items})
    return out


@bp.app_template_global("movein_view")
def movein_view(rid: int) -> dict:
    return view(appctx.conn(), rid)


@bp.post("/referrals/<int:rid>/movein")
@auth.editor_required
def tick(rid: int):
    try:
        set_item(
            appctx.conn(),
            rid,
            request.form.get("item", ""),
            request.form.get("done") == "1",
            auth.current_user(),
            note=request.form.get("note", "").strip(),
        )
    except ChecklistError as exc:
        page = render_template(
            "message.html",
            heading="That was not recorded",
            message=str(exc),
            back=url_for("referral", rid=rid),
        )
        return page, 400
    return redirect(url_for("referral", rid=rid) + "#move-in")
