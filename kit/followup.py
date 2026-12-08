"""G19 + G22: ask the hospital for what is missing, and keep a log of every contact.

The request is text for a coordinator to copy into their own email or fax. The kit
sends nothing. It names only the referral number: no patient details."""

from datetime import datetime

from flask import Blueprint, abort, redirect, render_template, request, url_for

from kit import appctx, auth, tracker
from kit.timefmt import PACIFIC

TABLE = """
CREATE TABLE IF NOT EXISTS contact_log (
    id INTEGER PRIMARY KEY,
    referral_id INTEGER NOT NULL REFERENCES referral(id),
    at TEXT NOT NULL,
    by TEXT NOT NULL,
    method TEXT NOT NULL CHECK (method IN ('phone', 'email', 'fax', 'other')),
    contact TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS contact_log_referral ON contact_log (referral_id, at);
"""
METHODS = ("phone", "email", "fax", "other")
MAX_CONTACT = 80
MAX_NOTE = 300

# How each kind of missing item is asked for, in the order the request lists them.
_GROUPS = (
    ("document", "Please send"),
    ("unknown", "Please confirm (the packet does not say)"),
    ("arrangement", "Please confirm these are arranged before discharge"),
)

bp = Blueprint("followup", __name__)


def _ensure(conn) -> None:
    conn.executescript(TABLE)


def contacts(conn, referral_id: int) -> list:
    _ensure(conn)
    return conn.execute(
        "SELECT * FROM contact_log WHERE referral_id = ? ORDER BY at DESC, id DESC",
        (referral_id,),
    ).fetchall()


def last_contact_by_referral(conn) -> dict[int, str]:
    """{referral_id: the latest contact time (tracker.iso, UTC)} for every referral
    with at least one logged contact. For the admin attention list."""
    _ensure(conn)
    return {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT referral_id, MAX(at) FROM contact_log GROUP BY referral_id"
        )
    }


def add_contact(conn, referral_id, by, method, contact, note, now=None) -> int:
    """Record one contact. A bad method or an over-long entry raises ValueError."""
    method = (method or "").strip().lower()
    contact = (contact or "").strip()
    note = (note or "").strip()
    if method not in METHODS:
        raise ValueError(f"How must be one of: {', '.join(METHODS)}.")
    if len(contact) > MAX_CONTACT:
        raise ValueError(f"The contact name is longer than {MAX_CONTACT} characters.")
    if len(note) > MAX_NOTE:
        raise ValueError(f"The note is longer than {MAX_NOTE} characters.")
    _ensure(conn)
    with conn:
        cur = conn.execute(
            "INSERT INTO contact_log (referral_id, at, by, method, contact, note)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                referral_id,
                tracker.iso(now or tracker.utcnow()),
                by,
                method,
                contact,
                note,
            ),
        )
    return cur.lastrowid


def request_text(referral_id: int, missing: list, today=None) -> str:
    """The copy-ready request: referral number, today's Pacific date, and each
    missing item with its rule ID in RCP's own wording."""
    day = (today or datetime.now(PACIFIC)).strftime("%B %-d, %Y")
    lines = [
        f"Referral #{referral_id}: items we need to finish our review ({day})",
        "",
        "Thank you for this referral. To make a decision we need the following:",
    ]
    for kind, heading in _GROUPS:
        items = [m for m in missing if m.kind == kind]
        if items:
            lines += ["", f"{heading}:"]
            lines += [f"- {m.reason} ({m.key})" for m in items]
    lines += [
        "",
        "If an item does not apply to this patient, please say so.",
        f"Please reply with referral #{referral_id} so we can match your answer.",
        "This message leaves out patient details on purpose.",
    ]
    return "\n".join(lines)


@bp.app_context_processor
def followup_helpers():
    def followup(view, referral_id):
        conn = appctx.conn()
        log = contacts(conn, referral_id)
        decision = view.get("decision") if view else None
        wanted = bool(
            decision and decision.recommendation == "needs_info" and view["missing"]
        )
        return {
            "request": request_text(referral_id, view["missing"]) if wanted else "",
            "contacts": log,
            "last": log[0] if log else None,
            "methods": METHODS,
            "max_contact": MAX_CONTACT,
            "max_note": MAX_NOTE,
        }

    return {"followup": followup}


@bp.post("/referrals/<int:rid>/contacts")
@auth.editor_required
def log_contact(rid: int):
    conn = appctx.conn()
    if conn.execute("SELECT 1 FROM referral WHERE id = ?", (rid,)).fetchone() is None:
        abort(404)
    back = url_for("referral", rid=rid)
    try:
        add_contact(
            conn,
            rid,
            auth.current_user() or "editor",
            request.form.get("method"),
            request.form.get("contact"),
            request.form.get("note"),
        )
    except ValueError as exc:
        page = render_template(
            "message.html", heading="Contact not saved", message=str(exc), back=back
        )
        return page, 400
    return redirect(back + "#contact-log")
