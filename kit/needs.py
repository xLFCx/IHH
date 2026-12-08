"""Need tags set by staff on a referral. Nothing is inferred from the packet text.

Until an editor saves a set, the tags from the packet reading are used. A save
replaces them; every save is kept, so who changed the tags and when stays visible.
"""

import json
import logging

from flask import Blueprint, abort, redirect, render_template, request, url_for

from kit import appctx, auth, tracker
from kit.schema import NEED_TAGS

TABLE = """
CREATE TABLE IF NOT EXISTS need_set (
    id INTEGER PRIMARY KEY,
    referral_id INTEGER NOT NULL REFERENCES referral(id),
    tags_json TEXT NOT NULL,
    set_by TEXT NOT NULL,
    set_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS need_set_referral ON need_set (referral_id, id);
"""

bp = Blueprint("needs", __name__)
log = logging.getLogger(__name__)


@bp.app_context_processor
def need_tag_list():
    return {"need_tag_list": NEED_TAGS}


def _ensure(conn) -> None:
    conn.executescript(TABLE)


def _ordered(tags) -> list[str]:
    chosen = set(tags)
    return [tag for tag in NEED_TAGS if tag in chosen]


def save(conn, referral_id: int, tags: list[str], editor: str) -> list[str]:
    unknown = sorted(set(tags) - set(NEED_TAGS))
    if unknown:
        raise ValueError(f"unknown need tag: {', '.join(unknown)}")
    _ensure(conn)
    found = conn.execute(
        "SELECT 1 FROM referral WHERE id = ?", (referral_id,)
    ).fetchone()
    if found is None:
        raise LookupError(referral_id)
    ordered = _ordered(tags)
    with conn:
        conn.execute(
            "INSERT INTO need_set (referral_id, tags_json, set_by, set_at)"
            " VALUES (?, ?, ?, ?)",
            (
                referral_id,
                json.dumps(ordered),
                editor,
                tracker.iso(tracker.utcnow()),
            ),
        )
    return ordered


def latest(conn, referral_id: int) -> dict | None:
    _ensure(conn)
    row = conn.execute(
        "SELECT tags_json, set_by, set_at FROM need_set WHERE referral_id = ?"
        " ORDER BY id DESC LIMIT 1",
        (referral_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "tags": json.loads(row["tags_json"]),
        "set_by": row["set_by"],
        "set_at": row["set_at"],
    }


def effective(conn, referral_id: int, extracted: list[str]) -> list[str]:
    saved = latest(conn, referral_id)
    return saved["tags"] if saved is not None else list(extracted)


@bp.post("/referrals/<int:rid>/needs")
@auth.editor_required
def set_needs(rid: int):
    tags = request.form.getlist("tag")
    try:
        saved = save(appctx.conn(), rid, tags, auth.current_user())
    except LookupError:
        abort(404)
    except ValueError as exc:
        page = render_template(
            "message.html",
            heading="Those needs were not saved",
            message=str(exc),
            back=url_for("referral", rid=rid),
        )
        return page, 400
    log.info("referral %s: needs set by %s: %s", rid, auth.current_user(), saved)
    return redirect(url_for("referral", rid=rid))
