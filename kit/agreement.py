"""G21: the patient agreed to recuperative care and heard the house rules.

The tick sits in the referral page's "Move this referral" form (templates/_agreement.html)
and is saved with that form's Save. It is recorded only after the stage save succeeds
(after_app_request on `set_stage`, so CSRF and the editor check have already passed);
a refused save records nothing. Every change is kept with who and when, so the history
shows it. It is a soft prompt before accepting, never a block: the form warns when it is
missing and accepting still works.

RCP's house rules are not in this kit. The link goes to a page that says RCP supplies
them; nothing here invents them.
"""

from flask import Blueprint, render_template, request

from kit import appctx, auth, tracker

TABLE = """
CREATE TABLE IF NOT EXISTS patient_agreement (
    id INTEGER PRIMARY KEY,
    referral_id INTEGER NOT NULL REFERENCES referral(id),
    agreed INTEGER NOT NULL,
    set_by TEXT NOT NULL,
    set_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS patient_agreement_referral
    ON patient_agreement (referral_id, id);
"""

# Hidden field the fieldset always sends, so an unticked box (which sends nothing)
# can be told apart from a form that never had the box on it.
MARKER = "agreement_field"

bp = Blueprint("agreement", __name__)


def _ensure(conn) -> None:
    conn.executescript(TABLE)


def events(conn, rid: int) -> list[dict]:
    _ensure(conn)
    rows = conn.execute(
        "SELECT agreed, set_by, set_at FROM patient_agreement"
        " WHERE referral_id = ? ORDER BY id",
        (rid,),
    )
    return [dict(r) for r in rows]


def latest(conn, rid: int) -> dict | None:
    found = events(conn, rid)
    return found[-1] if found else None


def record(conn, rid: int, agreed: bool, who: str) -> bool:
    """Add a row if the answer changed (or is a first yes). True if one was added."""
    last = latest(conn, rid)
    if last is None and not agreed:
        return False
    if last is not None and bool(last["agreed"]) == agreed:
        return False
    with conn:
        conn.execute(
            "INSERT INTO patient_agreement (referral_id, agreed, set_by, set_at)"
            " VALUES (?, ?, ?, ?)",
            (rid, int(agreed), who, tracker.iso(tracker.utcnow())),
        )
    return True


@bp.app_context_processor
def helpers():
    """Lazy: only the referral page calls these."""
    return {
        "agreement_for": lambda rid: latest(appctx.conn(), rid),
        "agreement_events": lambda rid: events(appctx.conn(), rid),
    }


@bp.after_app_request
def after_stage_save(response):
    if (
        request.method == "POST"
        and request.endpoint == "set_stage"
        and response.status_code in (302, 303)
        and request.form.get(MARKER) == "1"
    ):
        who = auth.current_user()
        rid = (request.view_args or {}).get("rid")
        if who and rid is not None:
            record(appctx.conn(), rid, request.form.get("patient_agreed") == "1", who)
    return response


@bp.get("/house-rules")
@auth.signin_required
def house_rules():
    return render_template("house_rules.html")
