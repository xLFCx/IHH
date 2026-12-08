"""Administration pages. Editors only. This file is the admin lane's to grow."""

from functools import wraps

from flask import Blueprint, redirect, render_template, request, url_for

from kit import appctx, auth, limits, senders, tracker

bp = Blueprint("admin", __name__, url_prefix="/admin")


@bp.get("/")
@auth.admin_required
def index():
    conn, settings, rules = appctx.conn(), appctx.settings(), appctx.rules()
    return render_template(
        "admin/index.html",
        board=tracker.board(conn, rules.stages, tracker.utcnow()),
        criteria=rules.criteria,
        resource_count=len(rules.resources),
        live_used=limits.used(conn, "live_request", 86400),
        live_limit=settings.daily_live_limit,
        version=appctx.kit()["version"],
    )


@bp.get("/mail")
@auth.admin_required
def mail():
    conn = appctx.conn()
    return render_template(
        "admin/mail.html",
        held=senders.pending(conn),
        domains=senders.domains(conn),
        addresses=senders.addresses(conn),
        public_provider=senders.is_public_provider,
    )


@bp.post("/mail/<int:held_id>")
@auth.admin_required
def mail_decide(held_id: int):
    try:
        senders.decide(
            appctx.conn(), held_id, request.form.get("action", ""), auth.current_user()
        )
    except senders.DecisionError as exc:
        page = render_template(
            "message.html",
            heading="That decision was not recorded",
            message=str(exc),
            back=url_for("admin.mail"),
        )
        return page, 400
    return redirect(url_for("admin.mail"))


@bp.post("/mail/domains/remove")
@auth.admin_required
def mail_remove_domain():
    """Forget a decision about an exact address (it has an @) or a whole domain."""
    value = request.form.get("domain", "")
    if "@" in value:
        senders.remove_address(appctx.conn(), value)
    else:
        senders.remove_domain(appctx.conn(), value)
    return redirect(url_for("admin.mail"))


# G6: a backup approver. Coordinators decide held mail one EXACT ADDRESS at a time;
# approving a whole domain, and accepting unverified mail, stay with admins above.
held_bp = Blueprint("held_mail", __name__, url_prefix="/mail")
COORDINATOR_ACTIONS = ("approve_address", "decline_address")


def _coordinator_or_admin(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if auth.current_user() is None:
            return auth._refuse(
                "Sign in to do that",
                "This site is read-only until you sign in as an editor.",
            )
        if auth.current_role() not in ("coordinator", "admin"):
            return auth._refuse(
                "Coordinators and admins only",
                "Deciding held mail is for coordinators and admins.",
            )
        return view(*args, **kwargs)

    return wrapper


@held_bp.get("/held")
@_coordinator_or_admin
def held():
    rows = [h for h in senders.pending(appctx.conn()) if h["verified"]]
    return render_template("admin/held.html", held=rows)


@held_bp.post("/held/<int:held_id>")
@_coordinator_or_admin
def held_decide(held_id: int):
    action = request.form.get("action", "")
    if action not in COORDINATOR_ACTIONS:
        return auth._refuse(
            "Admins only",
            "Coordinators can approve or decline one exact address. Ask an admin"
            " to decide a whole domain or an unverified message.",
        )
    try:
        senders.decide(appctx.conn(), held_id, action, auth.current_user())
    except senders.DecisionError as exc:
        page = render_template(
            "message.html",
            heading="That decision was not recorded",
            message=str(exc),
            back=url_for("held_mail.held"),
        )
        return page, 400
    return redirect(url_for("held_mail.held"))
