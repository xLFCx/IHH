"""G2: more than one document on a referral.

When the hospital sends the missing pages, they join the referral that asked for
them. Every document stays as its own row, oldest first. For reading and for the
page view the kit uses one combined PDF of all of them in that order, so a page
number means the same thing in a quote, in a link and in the viewer."""

import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path

from flask import Blueprint, abort, redirect, render_template, request, url_for
from pypdf import PdfWriter

from kit import appctx, auth, limits, ocr, pdftext, security, tracker
from kit.schema import ExtractionError

bp = Blueprint("documents", __name__)
log = logging.getLogger(__name__)
ADDS_PER_HOUR = 20


@dataclass(frozen=True)
class Added:
    referral_id: int
    created: bool


def for_referral(conn, referral_id: int) -> list:
    return conn.execute(
        "SELECT * FROM document WHERE referral_id = ? ORDER BY id", (referral_id,)
    ).fetchall()


def _combined(settings, referral_id: int) -> Path:
    return settings.pdf_dir / f"combined-{referral_id}.pdf"


def _write_combined(settings, referral_id: int, paths: list[str]) -> Path:
    target = _combined(settings, referral_id)
    writer = PdfWriter()
    for path in paths:
        writer.append(str(path))
    partial = target.with_suffix(".tmp")
    with partial.open("wb") as fh:
        writer.write(fh)
    partial.replace(target)
    return target


def add(
    conn, settings, referral_id: int, data: bytes, filename: str, actor: str
) -> Added:
    """Store `data` as another document of the referral. A PDF the kit already holds
    is not stored again: the result names the referral that has it."""
    pages = pdftext.inspect(data, settings.max_pdf_bytes, settings.max_pdf_pages)
    sha = hashlib.sha256(data).hexdigest()
    existing = conn.execute(
        "SELECT referral_id FROM document WHERE sha256 = ?", (sha,)
    ).fetchone()
    if existing:
        return Added(existing["referral_id"], False)
    docs = for_referral(conn, referral_id)
    total = sum(d["pages"] for d in docs) + pages
    if total > settings.max_pdf_pages:
        raise pdftext.PdfRejected(
            f"this referral would have {total} pages; the limit is {settings.max_pdf_pages}"
        )
    settings.pdf_dir.mkdir(parents=True, exist_ok=True)
    path = settings.pdf_dir / f"{sha}.pdf"
    path.write_bytes(data)
    from kit.pipeline import _safe_name  # pipeline imports this module

    name = _safe_name(filename)
    stamp = tracker.iso(tracker.utcnow())
    with conn:
        conn.execute(
            "INSERT INTO document (referral_id, sha256, filename, path, pages)"
            " VALUES (?, ?, ?, ?, ?)",
            (referral_id, sha, name, str(path), pages),
        )
        conn.execute(
            "UPDATE referral SET page_count = ? WHERE id = ?", (total, referral_id)
        )
        stage = conn.execute(
            "SELECT stage FROM referral WHERE id = ?", (referral_id,)
        ).fetchone()["stage"]
        # A history line in the same stage: who added which file, and when.
        conn.execute(
            "INSERT INTO stage_event (referral_id, stage, actor, blocker, at)"
            " VALUES (?, ?, ?, ?, ?)",
            (referral_id, stage, actor, f"Added {name} ({pages} pages)", stamp),
        )
    _write_combined(settings, referral_id, [d["path"] for d in docs] + [str(path)])
    log.info("referral %s: added document %s (%s pages)", referral_id, name, pages)
    return Added(referral_id, True)


def view_path(conn, settings, referral_id: int) -> Path | None:
    """The PDF the page view and the PDF link show: the one document, or the
    combined copy once there are more."""
    docs = for_referral(conn, referral_id)
    if not docs:
        return None
    if len(docs) == 1:
        return Path(docs[0]["path"])
    combined = _combined(settings, referral_id)
    if not combined.exists():
        _write_combined(settings, referral_id, [d["path"] for d in docs])
    return combined


def reading_copy(conn, settings, referral_id: int) -> tuple[Path, str]:
    """What to send for reading, and the key a saved result is filed under."""
    docs = for_referral(conn, referral_id)
    if not docs:
        raise LookupError(f"no document for referral {referral_id}")
    if len(docs) == 1:
        return Path(ocr.prepare(conn, docs[0])), docs[0]["sha256"]
    if settings.extract_mode != "live":
        raise ExtractionError(
            f"This referral now has {len(docs)} documents. Reading them together"
            " needs live mode; fixtures mode only knows the single sample packets."
            " The grades below are from before the new document was added."
        )
    paths = [ocr.prepare(conn, doc) for doc in docs]
    combined = _write_combined(settings, referral_id, paths)
    return combined, hashlib.sha256(combined.read_bytes()).hexdigest()


@bp.post("/referrals/<int:rid>/documents")
@auth.editor_required
def add_documents(rid: int):
    conn, settings, rules = appctx.conn(), appctx.settings(), appctx.rules()
    if not for_referral(conn, rid):
        abort(404)
    back = url_for("referral", rid=rid)

    def refuse(text: str, status: int):
        page = render_template(
            "message.html", heading="Document not added", message=text, back=back
        )
        return page, status

    file = request.files.get("packet")
    if file is None or not file.filename:
        return refuse("Choose a PDF file first.", 400)
    if not limits.allow(conn, f"add-doc:{security.client_ip()}", ADDS_PER_HOUR, 3600):
        return refuse("Too many documents added for now. Try again later.", 429)
    try:
        added = add(
            conn,
            settings,
            rid,
            file.read(),
            file.filename,
            auth.current_user() or "editor",
        )
    except pdftext.PdfRejected as exc:
        return refuse(f"That file was not accepted: {exc}.", 400)
    if not added.created:
        if added.referral_id == rid:
            return refuse("This PDF is already on this referral.", 400)
        return refuse(
            f"This PDF is already referral #{added.referral_id}, so it was not added here.",
            400,
        )
    # Read all documents together now. In live mode this is up to three requests and
    # can take minutes; in fixtures mode it records why it could not re-read.
    from kit import pipeline

    pipeline.process(conn, settings, rules, rid)
    return redirect(back)
