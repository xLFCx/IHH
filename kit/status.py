"""System status for IT, and the "needs attention" list for staff.

/admin/status   admins only: every check with its detail, dependencies installed vs
                pinned, resource entries to re-check.
/healthz/deep   public, for monitors: ok/degraded and check NAMES only. No paths,
                versions, counts or error text: anyone on the internet can read it.
                The plain /healthz in kit.web is unchanged.
"""

import re
import time
from datetime import datetime, timedelta, timezone
from importlib import metadata

from flask import Blueprint, current_app, redirect, render_template, request, url_for

from kit import appctx, attention, auth, config, limits, stage_limits, timefmt, tracker
from kit import updates

bp = Blueprint("status", __name__)

_PIN = re.compile(r"^([A-Za-z0-9_.\-]+)==([^\s;#]+)")


def dependencies(requirements=None) -> list[dict]:
    """Each pinned package with what is actually installed in this environment."""
    path = requirements or config.ROOT / "requirements.txt"
    out = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        found = _PIN.match(line.strip())
        if not found:
            continue
        name, pinned = found.groups()
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            installed = None
        out.append(
            {
                "name": name,
                "pinned": pinned,
                "installed": installed,
                "ok": installed == pinned,
            }
        )
    return out


def database_check(conn=None) -> attention.Check:
    """Opening the database is part of the check: a file that cannot be opened is
    the failure this exists to report."""
    try:
        conn = conn or appctx.conn()
        result = conn.execute("PRAGMA quick_check").fetchone()[0]
    except Exception as exc:  # any database failure is the finding
        return attention.Check("database", False, f"cannot check: {exc}")
    return attention.Check("database", result == "ok", f"quick check: {result}")


def all_checks(conn, settings, now) -> list[attention.Check]:
    return [database_check(conn), *attention.system_checks(settings, now)]


def intake_activity(conn, now, days: int = 7) -> list[dict]:
    """Per Pacific day, newest first: referrals made and messages refused (intake log,
    email and upload), and mail held for a sender decision (held_message). Stamps are
    stored in UTC, so evening mail must be moved back onto the Pacific day it arrived."""
    today = now.astimezone(timefmt.PACIFIC).date()
    by_day: dict[str, dict] = {}
    for offset in range(days):
        day = (today - timedelta(days=offset)).isoformat()
        by_day[day] = {"day": day, "accepted": 0, "rejected": 0, "held": 0}
    since = tracker.iso(now - timedelta(days=days + 1))  # generous; trimmed below
    rows = conn.execute(
        "SELECT received_at AS at, outcome FROM intake_message WHERE received_at >= ?"
        " AND outcome IN ('accepted', 'rejected')"
        " UNION ALL"
        " SELECT held_at, 'held' FROM held_message WHERE held_at >= ?",
        (since, since),
    ).fetchall()
    for r in rows:
        try:
            moment = datetime.fromisoformat(r["at"])
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        day = moment.astimezone(timefmt.PACIFIC).date().isoformat()
        if day in by_day:
            by_day[day][r["outcome"]] += 1
    return list(by_day.values())


def pacific_day_start(now) -> datetime:
    """Midnight today in Pacific time, as an aware datetime (DST-correct)."""
    local = now.astimezone(timefmt.PACIFIC)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def _when(stamp: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def senders_today(conn, now) -> list[dict]:
    """Per sender, messages first seen today (Pacific): counts only, no subjects.

    A held message that is later released or refused also gets an intake_message
    row at that moment, so messages are joined on message_id and counted once, on the
    day they first arrived."""
    start = pacific_day_start(now)
    since = tracker.iso(start - timedelta(days=1))  # coarse SQL bound; exact below
    seen: dict[str, dict] = {}

    def note(message_id, source, sender, at, **flags):
        moment = _when(at)
        if moment is None:
            return
        entry = seen.setdefault(
            message_id,
            {"source": source, "sender": sender, "first": moment},
        )
        entry["first"] = min(entry["first"], moment)
        entry.update(flags)

    for r in conn.execute(
        "SELECT message_id, sender, held_at, outcome FROM held_message"
        " WHERE held_at >= ?",
        (since,),
    ):
        note(r[0], "email", r[1], r[2], was_held=True, waiting=r[3] == "")
    for r in conn.execute(
        "SELECT message_id, source, sender, received_at, outcome FROM intake_message"
        " WHERE received_at >= ?",
        (since,),
    ):
        note(r[0], r[1], r[2], r[3], outcome=r[4])

    rows: dict[str, dict] = {}
    for entry in seen.values():
        if entry["first"] < start:
            continue
        who = (entry["sender"] or "").strip().lower() or "(unknown)"
        label = who if entry["source"] == "email" else f"upload by {who}"
        row = rows.setdefault(
            label,
            {
                "sender": label,
                "received": 0,
                "accepted": 0,
                "released": 0,
                "held": 0,
                "rejected": 0,
                "last": entry["first"],
            },
        )
        row["received"] += 1
        row["last"] = max(row["last"], entry["first"])
        outcome = entry.get("outcome")
        if outcome == "accepted":
            row["accepted"] += 1
            if entry.get("was_held"):
                row["released"] += 1
        elif outcome == "rejected":
            row["rejected"] += 1
        elif entry.get("waiting"):
            row["held"] += 1
    return sorted(rows.values(), key=lambda r: r["last"], reverse=True)


def recent_decisions(conn, limit: int = 20) -> list[dict]:
    """Who decided what, newest first: sender decisions and stage changes made by a
    person (the pipeline's own moves are actor 'system', new referrals 'intake')."""
    rows = conn.execute(
        "SELECT decided_at AS at, decided_by AS actor, decision AS what,"
        " sender AS subject FROM held_message WHERE decision != ''"
        " UNION ALL"
        " SELECT at, actor, 'stage: ' || stage AS what,"
        " 'referral ' || referral_id AS subject FROM stage_event"
        " WHERE actor NOT IN ('', 'system', 'intake')"
        " ORDER BY at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


# /healthz/deep is public and runs a database quick_check, so repeated hits reuse the
# last answer for a few seconds. Monitors poll every few minutes; this never hides a
# failure for longer than the cache time.
DEEP_CACHE_SECONDS = 15


@bp.get("/healthz/deep")
def deep():
    cache = appctx.kit().setdefault("deep_cache", {})
    if time.monotonic() - cache.get("at", float("-inf")) > DEEP_CACHE_SECONDS:
        checks = all_checks(None, appctx.settings(), tracker.utcnow())
        failing = [c.name for c in checks if c.ok is False]
        cache["body"] = {
            "status": "degraded" if failing else "ok",
            "checks": {
                c.name: {True: "ok", False: "fail", None: "skipped"}[c.ok]
                for c in checks
            },
        }
        cache["code"] = 503 if failing else 200
        cache["at"] = time.monotonic()
    return cache["body"], cache["code"], {"Cache-Control": "no-store"}


REQUESTS_PER_PACKET = 3  # extract + criteria grading + summary (backlog G12)


def live_usage(conn, settings, now) -> dict | None:
    """AI requests used in the rolling 24 hours and about how many packets that leaves.
    None outside live mode."""
    if settings.extract_mode != "live":
        return None
    used = limits.used(conn, "live_request", 86400, now)
    left = max(0, settings.daily_live_limit - used)
    return {
        "used": used,
        "limit": settings.daily_live_limit,
        "packets_left": left // REQUESTS_PER_PACKET,
    }


def _status_page(error: str = "", status: int = 200):
    conn, settings, rules = appctx.conn(), appctx.settings(), appctx.rules()
    now = tracker.utcnow()
    deps = dependencies()
    page = render_template(
        "admin/status.html",
        checks=all_checks(conn, settings, now),
        deps=deps,
        deps_off=[d for d in deps if not d["ok"]],
        recheck=attention.resources_to_recheck(
            rules.resources, now.astimezone(timefmt.PACIFIC).date()
        ),
        version=appctx.kit()["version"],
        checked_at=tracker.iso(now),
        activity=intake_activity(conn, now),
        decisions=recent_decisions(conn),
        senders_today=senders_today(conn, now),
        today=pacific_day_start(now),
        thresholds=stage_limits.apply(conn, rules).stages,
        limit_rows=stage_limits.rows(conn, rules.stages),
        limits_all_set=stage_limits.all_set(conn, rules.stages),
        limit_history=stage_limits.history(conn, 10),
        limit_error=error,
        max_limit_hours=stage_limits.MAX_HOURS,
        usage=live_usage(conn, settings, now),
        upd=updates.summary(updates.load(settings.data_dir), now),
        stages_file="rules/stages.yaml",
    )
    return page, status


@bp.get("/admin/status")
@auth.admin_required
def page():
    return _status_page()


@bp.post("/admin/status/limits")
@auth.admin_required
def set_limits():
    """G7: an admin sets stall limits in the app. Stored in the database and logged;
    the rules file is never written from the web."""
    conn, rules = appctx.conn(), appctx.rules()
    try:
        values = stage_limits.parse(request.form, rules.stages)
    except stage_limits.LimitError as exc:
        return _status_page(str(exc), 400)
    stage_limits.save(conn, values, auth.current_user() or "admin")
    return redirect(url_for("status.page") + "#limits")


@bp.post("/admin/status/updates")
@auth.admin_required
def check_updates():
    """Run the update and security check now. Outbound to PyPI and OSV.dev only,
    package names and versions only; installs nothing."""
    updates.run(appctx.settings().data_dir)
    return redirect(url_for("status.page") + "#updates")


@bp.post("/admin/status/limits/reset")
@auth.admin_required
def reset_limits():
    stage_limits.reset(appctx.conn(), auth.current_user() or "admin")
    return redirect(url_for("status.page") + "#limits")


@bp.app_context_processor
def inject():
    """The attention list and nav count, for signed-in coordinators and admins only.
    Anonymous visitors and other roles get nothing, so no count leaks."""
    role = auth.current_role()
    if auth.current_user() is None or role not in ("coordinator", "admin"):
        return {"attention": [], "attention_count": 0}
    try:
        visible = attention.for_role(
            attention.items(appctx.conn(), appctx.settings(), appctx.rules()), role
        )
    except Exception:
        # A broken check must never take a page down with it, but IT must see it.
        current_app.logger.exception("kit.status: attention list failed")
        return {"attention": [], "attention_count": 0}
    return {"attention": visible, "attention_count": attention.badge_count(visible)}
