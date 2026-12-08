"""Admin page for staff notifications: on/off switches, a test button, the logs.

Switches live in the database and are changed here. Credentials live in the
environment file and are never shown or edited here: the page names a variable and
says whether it is set, nothing more.
"""

from flask import Blueprint, redirect, render_template, request, url_for

from kit import appctx, auth, notify

bp = Blueprint("notify_admin", __name__, url_prefix="/admin/notify")

RESULTS = {
    "sent": "Test sent.",
    "failed": "The test did not go out (see the log below).",
    "unknown": "The test may or may not have gone out (see the log below).",
    "rate limited": "Too many tests on this channel in the last hour. Try later.",
    "not configured": "That channel has no credentials yet.",
    "skipped": "That test was already sent.",
}


def _env() -> dict:
    return notify.load_env()


@bp.get("/")
@auth.admin_required
def page():
    conn = appctx.conn()
    env = _env()
    state = notify.switches(conn)
    return render_template(
        "admin/notify.html",
        master=state[notify.MASTER],
        rows=notify.channel_states(conn, env),
        choices=notify.CHOICES,
        system=notify.system_routes(conn),
        events=notify.EVENTS,
        base_url_set=bool(env.get("NOTIFY_BASE_URL")),
        changes=notify.switch_log(conn),
        log=notify.recent(conn),
        result=RESULTS.get(request.args.get("result", ""), ""),
    )


@bp.post("/switch")
@auth.admin_required
def switch():
    form = request.form
    action = form.get("action", "")
    try:
        notify.set_switch(
            appctx.conn(),
            form.get("name", ""),
            auth.current_user() or "admin",
            on={"on": True, "off": False}.get(action),
            events=form.get("events") or None,
        )
    except notify.SwitchError as exc:
        page = render_template(
            "message.html",
            heading="That change was not saved",
            message=str(exc),
            back=url_for("notify_admin.page"),
        )
        return page, 400
    return redirect(url_for("notify_admin.page"))


@bp.post("/system")
@auth.admin_required
def system():
    """A channel's System alerts toggle: watchdog alerts for IT, on top of whatever
    staff events the channel sends."""
    form = request.form
    try:
        notify.set_system_route(
            appctx.conn(),
            form.get("name", ""),
            form.get("action") == "on",
            auth.current_user() or "admin",
        )
    except notify.SwitchError as exc:
        page = render_template(
            "message.html",
            heading="That change was not saved",
            message=str(exc),
            back=url_for("notify_admin.page"),
        )
        return page, 400
    return redirect(url_for("notify_admin.page"))


@bp.post("/test/<name>")
@auth.admin_required
def test(name: str):
    result = notify.send_test(
        appctx.conn(), _env(), name, auth.current_user() or "admin"
    )
    return redirect(url_for("notify_admin.page", result=result) + "#log")


# The staff guide's plain-words line for each alert: when it is sent, where its link
# goes. Every event in notify.EVENTS must have one (a test checks), so the guide
# cannot fall behind the notifier.
GUIDE_EVENTS = {
    "needs_info": ("Required items are missing or unclear", "The referral"),
    "approval_needed": ("A person must approve or decline", "The referral"),
    "processing_failed": (
        "The system could not read the PDF",
        "The referral, with Retry",
    ),
    "mail_held": ("Mail arrived from a sender not yet approved", "Mail approvals"),
    "mail_held_overdue": (
        "That held email is still undecided after the time limit",
        "Mail approvals",
    ),
    "stalled": ("More referrals sit past their stage time limit", "The board"),
    "intake_rejected": ("An email could not become a referral", "The intake log"),
    "intake_received": ("A packet arrived by email or upload", "The referral"),
    "packet_processed": (
        "The recommendation and matched resources are ready",
        "The referral",
    ),
    "decision_recorded": (
        "A referral was accepted, declined, placed or withdrawn",
        "The referral",
    ),
    # IT alerts (kit.watchdog): only on channels with "System alerts for IT" on.
    "system_problem": (
        "A system check failed twice in a row (the alert names the check)",
        "System status (admins only)",
    ),
    "system_recovered": (
        "That check is healthy again",
        "System status (admins only)",
    ),
}
GUIDE_OPTIONS = {
    "ntfy": "ntfy app (iPhone, Android, desktop)",
    "ntfy_it": "A separate ntfy topic for IT alerts",
    "email": "Any mailbox",
    "sms": "Twilio, Vonage, AWS SNS",
    "webhook": "Microsoft Teams, Slack, or any JSON webhook",
}


@bp.get("/guide")
@auth.signin_required
def guide():
    """Plain-words guide for RCP staff. Any signed-in person may read it: it shows
    no settings, secrets or addresses, only how notifications behave."""
    from kit import stage_limits

    conn = appctx.conn()
    events = [
        {
            "name": name,
            "level": notify.EVENTS[name][0],
            "title": notify.EVENTS[name][1],
            "when": when,
            "opens": opens,
        }
        for name, (when, opens) in GUIDE_EVENTS.items()
    ]
    for e in events:
        e["it"] = e["name"] in notify.SYSTEM_EVENTS
    # People-needed staff alerts first, then staff updates, then IT alerts.
    events.sort(key=lambda e: (e["it"], e["level"] != "action"))
    rows = notify.channel_states(conn, _env())
    for row in rows:
        row["options"] = GUIDE_OPTIONS.get(row["channel"].name, "")
    rules = stage_limits.apply(conn, appctx.rules())
    return render_template(
        "admin/notify_guide.html",
        events=events,
        rows=rows,
        held_hours=f"{getattr(rules.stages, 'held_mail_hours', 2):g}",
        tests_per_hour=notify.TESTS_PER_HOUR,
    )
