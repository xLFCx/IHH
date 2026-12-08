"""The pitch decks: PDF overviews of the platform and their narrated videos, for admins only.

The full deck and the 3-minute pitch both live in kit/assets/, which nothing else
serves, so these sign-in-checked routes are the only way to them. Their content is
synthetic and aggregate: the sample packets, rule IDs and pilot totals, never a real
referral."""

from flask import Blueprint, send_file

from kit import auth, config

bp = Blueprint("deck", __name__)

ASSETS = config.ROOT / "kit" / "assets"
DECK_FILE = ASSETS / "pitch-deck.pdf"
VIDEO_FILE = ASSETS / "walkthrough.mp4"
SHORT_DECK_FILE = ASSETS / "pitch-3min.pdf"
SHORT_VIDEO_FILE = ASSETS / "pitch-3min.mp4"


def _serve(path, mimetype, name):
    # conditional=True answers Range requests, so the browser's video player can seek.
    reply = send_file(
        path,
        mimetype=mimetype,
        as_attachment=False,
        download_name=name,
        conditional=True,
        max_age=0,
    )
    reply.headers["Cache-Control"] = "private, no-store"
    return reply


@bp.get("/admin/deck")
@auth.admin_required
def pdf():
    return _serve(DECK_FILE, "application/pdf", "referral-intake-deck.pdf")


@bp.get("/admin/deck/video")
@auth.admin_required
def video():
    return _serve(VIDEO_FILE, "video/mp4", "referral-intake-walkthrough.mp4")


@bp.get("/admin/deck/short")
@auth.admin_required
def short_pdf():
    return _serve(
        SHORT_DECK_FILE, "application/pdf", "referral-intake-3min.pdf"
    )


@bp.get("/admin/deck/short/video")
@auth.admin_required
def short_video():
    return _serve(SHORT_VIDEO_FILE, "video/mp4", "referral-intake-3min.mp4")
