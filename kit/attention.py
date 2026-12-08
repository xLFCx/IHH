"""What needs a person right now, in plain words. Reads only; never changes anything.

Two kinds of item:
- work for staff: held mail waiting for a sender decision, referrals past their stage
  time, failed intake, resource entries that need re-checking with the organization;
- system problems for IT: the mail poller stopped, the database or disk is unhealthy,
  the nightly backup is missing. Staff see one plain line ("IT has the details");
  the details are on /admin/status.

`items()` runs on every signed-in page render, so every check here is a cheap query or
a stat call. The slow-ish ones (database quick_check) live in kit.status only.
"""

import os
import shutil
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from kit import config, discharge, limits, timefmt, tracker
from kit.schema import TERMINAL

POLLER_STALE_MINUTES = 5  # the poller writes intake.ok every minute
# OCR times out at 180s, then up to 3 live requests (root-40); a 2-page sample took 125s.
POLLER_BUSY_MINUTES = 20
NOTIFIER_STALE_MINUTES = 5  # kit.notify --loop 30 writes notify.ok each pass
DISK_FREE_MIN_FRACTION = 0.10
BACKUP_MAX_AGE_HOURS = 30  # nightly at 03:20, plus slack
RESOURCE_RECHECK_DAYS = 90
LIVE_WARN_FRACTION = 0.8  # of the rolling 24h API request limit
INTAKE_WINDOW_HOURS = 24
NO_CONTACT_HOURS = 24  # G22: open referral with no hospital contact logged
CLOCK_SKEW_MINUTES = 2  # a heartbeat further in the future than this is wrong


def backup_dir() -> Path | None:
    """Where the host's nightly backup job writes one folder per day. Unset = not
    checked. Read at check time, from the same places kit.config reads settings."""
    env: dict[str, str] = {}
    if os.environ.get("KIT_NO_ENV_FILES") != "1":
        env.update(config.load_env_file(config.ROOT / "app.env"))
        env.update(config.load_env_file(config.ROOT / "intake.env"))
    env.update(os.environ)
    value = env.get("KIT_BACKUP_DIR", "")
    return Path(value) if value else None


@dataclass(frozen=True)
class Item:
    key: str  # stable id, used by tests and CSS
    level: str  # "problem" | "action" | "info"
    text: str
    endpoint: str  # where to go to deal with it
    admin_only: bool = False
    args: tuple = ()  # (name, value) pairs for url_for
    coordinator_only: bool = False  # admins get their own version of the item
    anchor: str = ""  # #fragment, so a link to the page it sits on still moves


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool | None  # None = could not be checked here (not a pass)
    detail: str


def _age_hours(moment: datetime, now: datetime) -> float:
    return (now - moment).total_seconds() / 3600


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


# ---- system checks (shared with kit.status) ----


def _read_stamp(path: Path) -> datetime | None:
    """A heartbeat file's time, or None if missing or unreadable. A stamp without an
    offset is taken as UTC, which is what tracker.iso writes."""
    try:
        moment = datetime.fromisoformat(path.read_text().strip())
    except (OSError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _beat(name: str, stamp: datetime, now: datetime, limit: float, what: str) -> Check:
    minutes = _age_hours(stamp, now) * 60
    if minutes < -CLOCK_SKEW_MINUTES:
        return Check(name, False, f"heartbeat is {-minutes:.0f} minutes in the future")
    return Check(name, minutes <= limit, what.format(max(minutes, 0)))


def poller_check(settings, now: datetime) -> Check:
    if not settings.email_enabled:
        return Check("mail_poller", None, "email intake is off")
    # intake.busy: written before each message is read, removed when the pass ends.
    # Fresh = busy reading (a long live pass is not a dead poller); stale = stuck on
    # one message, or the process died mid-pass and left it behind. Both are down.
    busy = _read_stamp(settings.data_dir / "intake.busy")
    if busy is not None:
        return _beat(
            "mail_poller",
            busy,
            now,
            POLLER_BUSY_MINUTES,
            "reading one message for {:.0f} minutes",
        )
    stamp = _read_stamp(settings.data_dir / "intake.ok")
    if stamp is None:
        return Check("mail_poller", False, "no heartbeat from the mail poller")
    return _beat(
        "mail_poller",
        stamp,
        now,
        POLLER_STALE_MINUTES,
        "last mail check {:.0f} minutes ago",
    )


def disk_check(settings) -> Check:
    try:
        usage = shutil.disk_usage(settings.data_dir)
    except OSError as exc:
        return Check("disk", False, f"cannot read disk usage: {exc.strerror}")
    free = usage.free / usage.total if usage.total else 0.0
    gb = usage.free / 1024**3
    return Check(
        "disk",
        free >= DISK_FREE_MIN_FRACTION,
        f"{gb:.1f} GB free ({free:.0%})",
    )


def backup_check(now: datetime, folder: Path | None = None) -> Check:
    folder = folder or backup_dir()
    if folder is None:
        return Check("backup", None, "backup check not configured (KIT_BACKUP_DIR)")
    if not folder.is_dir():
        return Check("backup", False, "the backup folder does not exist")
    try:
        days = sorted(p for p in folder.iterdir() if p.is_dir())
    except OSError:
        return Check("backup", False, "backup folder is not readable")
    if not days:
        return Check("backup", False, "no backups yet")
    newest = days[-1]
    try:
        taken = datetime.fromtimestamp(newest.stat().st_mtime, tz=timezone.utc)
    except OSError:  # pruned between the listing and now
        return Check("backup", False, "the newest backup disappeared while checking")
    hours = _age_hours(taken, now)
    return Check(
        "backup",
        hours <= BACKUP_MAX_AGE_HOURS,
        f"newest backup {newest.name}, {hours:.0f} hours old",
    )


def notifier_check(settings, now: datetime, env: dict | None = None) -> Check:
    """The staff notifier (kit.notify, its own process) writes notify.ok each pass.
    It is expected to run once any channel has credentials (notify.enabled); until
    then this is skipped, so a host with no notification setup never pages anyone."""
    from kit import notify  # kit.notify imports this module

    try:
        on = notify.enabled(notify.load_env(env))
    except config.ConfigError as exc:
        return Check("notifier", False, str(exc))
    if not on:
        return Check("notifier", None, "no notification channel is set up")
    stamp = _read_stamp(settings.data_dir / "notify.ok")
    if stamp is None:
        return Check("notifier", False, "no heartbeat from the notifier")
    return _beat(
        "notifier",
        stamp,
        now,
        NOTIFIER_STALE_MINUTES,
        "last notifier pass {:.0f} minutes ago",
    )


def guarded(name: str, check, *args) -> Check:
    """Run one check; an unexpected error is that check failing, never a 500."""
    try:
        return check(*args)
    except Exception as exc:  # the failure is the finding
        return Check(name, False, f"check could not run: {type(exc).__name__}")


def system_checks(settings, now: datetime) -> list[Check]:
    return [
        guarded("mail_poller", poller_check, settings, now),
        guarded("notifier", notifier_check, settings, now),
        guarded("disk", disk_check, settings),
        guarded("backup", backup_check, now),
    ]


# ---- staff work ----


def resources_to_recheck(resources: list, today: date) -> list[dict]:
    """Entries the import marked less than high confidence, or verified long ago."""
    out = []
    for entry in resources:
        reasons = []
        if (entry.get("confidence") or "") != "high":
            reasons.append(f"{entry.get('confidence') or 'unknown'} confidence")
        verified = str(entry.get("verified_date") or "")
        try:
            if today - date.fromisoformat(verified) > timedelta(
                days=RESOURCE_RECHECK_DAYS
            ):
                reasons.append(f"last checked {verified}")
        except ValueError:
            reasons.append("never checked")
        if reasons:
            out.append({"name": entry.get("name", "?"), "why": ", ".join(reasons)})
    return out


def intake_counts(conn, now: datetime) -> dict[str, int]:
    since = tracker.iso(now - timedelta(hours=INTAKE_WINDOW_HOURS))
    rows = conn.execute(
        "SELECT outcome, COUNT(*) AS n FROM intake_message"
        " WHERE received_at >= ? GROUP BY outcome",
        (since,),
    ).fetchall()
    return {r["outcome"]: r["n"] for r in rows}


def stalled_ids(conn, thresholds: dict, now: datetime) -> list[int]:
    rows = conn.execute("SELECT id, stage, stage_since FROM referral").fetchall()
    return sorted(
        r["id"]
        for r in rows
        if tracker.is_stalled(r["stage"], r["stage_since"], thresholds, now)
    )


def stalled_count(conn, thresholds: dict, now: datetime) -> int:
    return len(stalled_ids(conn, thresholds, now))


def held_count(conn) -> int:
    # Same rows as senders.pending(): outcome = '' means still held. A decided row
    # waits for the next poll to act on it, which is not work for a person.
    row = conn.execute(
        "SELECT COUNT(*) FROM held_message WHERE outcome = '' AND decision = ''"
    ).fetchone()
    return row[0]


HELD_OVERDUE_HOURS = 2.0  # fallback; rules/stages.yaml held_mail_hours wins (G6)


def held_waiting(conn, verified_only: bool = False) -> list:
    """Still-held mail (same rows as held_count), oldest first: id, held_at.
    verified_only: the signed messages coordinators can decide on /mail/held."""
    extra = " AND verified = 1" if verified_only else ""
    return conn.execute(
        "SELECT id, held_at FROM held_message WHERE outcome = '' AND decision = ''"
        + extra
        + " ORDER BY held_at, id"
    ).fetchall()


def held_overdue(
    conn, now: datetime, hours: float | None = None, rows: list | None = None
) -> list:
    """G6: still-held mail waiting longer than `hours` (wall-clock, because a sender
    waits nights and weekends too), oldest first: rows with id, held_at."""
    limit = timedelta(hours=HELD_OVERDUE_HOURS if hours is None else hours)
    out = []
    for row in held_waiting(conn) if rows is None else rows:
        try:
            moment = datetime.fromisoformat(row["held_at"])
        except (TypeError, ValueError):
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if now - moment > limit:
            out.append(row)
    return out


def _waited(hours: float) -> str:
    if hours < 1:
        return f"{max(1, round(hours * 60))} min"
    if hours < 48:
        return f"{hours:.0f} h"
    return f"{hours / 24:.0f} days"


def read_failed_count(conn) -> int:
    """Referrals whose packet could not be read; the pipeline clears error on success."""
    return conn.execute("SELECT COUNT(*) FROM referral WHERE error != ''").fetchone()[0]


def live_usage_item(conn, settings, now: datetime) -> Item | None:
    if settings.extract_mode != "live" or settings.daily_live_limit <= 0:
        return None
    used = limits.used(conn, "live_request", 86400, now)
    limit = settings.daily_live_limit
    if used >= limit:
        return Item(
            "live_limit",
            "problem",
            f"All {limit} AI requests for the last 24 hours are used — new packets"
            " wait until older requests age out.",
            "admin.index",
            admin_only=True,
        )
    if used >= limit * LIVE_WARN_FRACTION:
        return Item(
            "live_limit",
            "action",
            f"{used} of {limit} AI requests in the last 24 hours,"
            f" about {(limit - used) // 3} packets left today.",
            "admin.index",
            admin_only=True,
        )
    return None


def _one_or_board(ids: list[int], section: str = "") -> dict:
    """Link straight to the referral (and its section) when there is one, else the
    Board."""
    if len(ids) == 1:
        return {"endpoint": "referral", "args": (("rid", ids[0]),), "anchor": section}
    return {"endpoint": "board"}


def discharge_item(conn, now: datetime) -> Item | None:
    """G18: undecided referrals whose patient leaves the hospital by tomorrow."""
    due = discharge.at_risk(conn, now)
    if not due:
        return None
    first_id, first_day = due[0]
    return Item(
        "discharge_soon",
        "action",
        _plural(len(due), "referral is", "referrals are")
        + " not decided yet and the patient leaves the hospital by tomorrow"
        + f" (soonest: #{first_id}, {first_day:%b} {first_day.day}).",
        "referral",
        args=(("rid", first_id),),
    )


def no_contact_ids(conn, now: datetime) -> list[int]:
    """G22: open referrals with no hospital contact logged in NO_CONTACT_HOURS.
    No contact at all counts from when the referral arrived. Skipped cleanly when
    the contact log (kit.followup) is not part of this build."""
    try:
        from kit import followup
    except ImportError:
        return []
    last = followup.last_contact_by_referral(conn)
    cutoff = now - timedelta(hours=NO_CONTACT_HOURS)
    closed = ",".join("?" for _ in TERMINAL)  # declined, placed, withdrawn
    rows = conn.execute(
        f"SELECT id, created_at FROM referral WHERE stage NOT IN ({closed})", TERMINAL
    ).fetchall()
    out = []
    for r in rows:
        stamp = last.get(r["id"]) or r["created_at"]
        try:
            moment = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if moment < cutoff:
            out.append(r["id"])
    return sorted(out)


def read_waiting_ids(conn, now: datetime) -> list[int]:
    """G11: referrals queued for reading for over 10 minutes (kit.readqueue, if
    present). The mail poller does the reads, so this means it is down or stuck."""
    try:
        from kit import readqueue
    except ImportError:
        return []
    return sorted(readqueue.waiting(conn, now))


def _held_item(conn, rows, now: datetime, limit: float, **flags) -> Item:
    overdue = held_overdue(conn, now, limit, rows)
    try:
        oldest = _age_hours(datetime.fromisoformat(rows[0]["held_at"]), now)
        age = f" (oldest waiting {_waited(oldest)})"
    except (TypeError, ValueError):
        age = ""
    text = (
        _plural(len(rows), "email is", "emails are")
        + " waiting for you to approve or decline the sender"
        + age
        + "."
    )
    if overdue:
        text += f" {len(overdue)} overdue: past {limit:g} hours."
    return Item("held_mail", "problem" if overdue else "action", text, **flags)


def updates_item(settings, now: datetime) -> Item | None:
    """Admin-only: what the app's own update and security check found (kit.updates)."""
    from kit import updates

    found = updates.summary(updates.load(settings.data_dir), now)
    where = {"endpoint": "status.page", "anchor": "updates", "admin_only": True}
    if found["ran"] and found["vulnerable"]:
        names = ", ".join(p["name"] for p in found["vulnerable"][:3])
        return Item(
            "updates",
            "problem",
            _plural(len(found["vulnerable"]), "package has", "packages have")
            + f" a published security advisory ({names}). Update and deploy.",
            **where,
        )
    if not found["ran"]:
        return None  # a fresh install: /admin/status says so; nothing to chase yet
    if not found["ok"]:
        return Item(
            "updates", "action", "The last update and security check failed.", **where
        )
    if found["stale"]:
        return Item(
            "updates",
            "action",
            "The update and security check has not run for over a week.",
            **where,
        )
    if found["updates"]:
        return Item(
            "updates",
            "info",
            _plural(len(found["updates"]), "package has", "packages have")
            + " a newer release.",
            **where,
        )
    return None


def movein_ids(conn) -> list[int]:
    """G23: accepted referrals with unticked move-in items (kit.movein, if present)."""
    try:
        from kit import movein
    except ImportError:
        return []
    return sorted(row["id"] for row in movein.incomplete(conn))


def items(conn, settings, rules, now: datetime | None = None) -> list[Item]:
    now = now or tracker.utcnow()
    from kit import stage_limits  # admin-set limits override stages.yaml (G7)

    rules = stage_limits.apply(conn, rules)
    out: list[Item] = []

    failing = [c for c in system_checks(settings, now) if c.ok is False]
    if failing:
        out.append(
            Item(
                "system",
                "problem",
                "Something in the system needs IT: "
                + ", ".join(c.name.replace("_", " ") for c in failing)
                + ". Work you save is safe; IT has the details.",
                "status.page",
            )
        )

    live = live_usage_item(conn, settings, now)
    if live:
        out.append(live)

    failed = read_failed_count(conn)
    if failed:
        out.append(
            Item(
                "read_failed",
                "action",
                _plural(failed, "packet", "packets")
                + " could not be read. Open the referral and press Retry extraction.",
                "referrals",
            )
        )

    known = discharge.dates(conn)

    def soonest(ids: list[int]) -> list[int]:
        """Soonest expected discharge first, unknown dates last (G18)."""
        return sorted(ids, key=lambda i: discharge.sort_key(known, i))

    due = discharge_item(conn, now)
    if due:
        out.append(due)

    silent = soonest(no_contact_ids(conn, now))
    if silent:
        out.append(
            Item(
                "no_contact",
                "action",
                _plural(len(silent), "open referral has", "open referrals have")
                + f" no hospital contact logged in the last {NO_CONTACT_HOURS} hours.",
                **_one_or_board(silent),
            )
        )

    moving = soonest(movein_ids(conn))
    if moving:
        out.append(
            Item(
                "movein_open",
                "action",
                _plural(len(moving), "accepted referral has", "accepted referrals have")
                + " move-in items not ticked yet.",
                **_one_or_board(moving, "move-in"),
            )
        )

    # Held mail: admins see every held message and decide on /admin/mail; coordinators
    # see only the signed (verified) ones, which they decide on /mail/held (G6).
    limit = getattr(rules.stages, "held_mail_hours", HELD_OVERDUE_HOURS)
    for rows, flags in (
        (held_waiting(conn), {"endpoint": "admin.mail", "admin_only": True}),
        (
            held_waiting(conn, verified_only=True),
            {"endpoint": "held_mail.held", "coordinator_only": True},
        ),
    ):
        if rows:
            out.append(_held_item(conn, rows, now, limit, **flags))

    waiting_to_read = read_waiting_ids(conn, now)
    if waiting_to_read:
        out.append(
            Item(
                "read_waiting",
                "problem",
                _plural(len(waiting_to_read), "referral is", "referrals are")
                + " waiting to be read: the mail checker may be down.",
                **_one_or_board(waiting_to_read),
            )
        )

    stalled_list = stalled_ids(conn, rules.stages, now)
    stalled = len(stalled_list)
    if stalled:
        # One: open it. Several: the Board's stalled list. That list sits on the Board
        # itself, so a bare /board link would only reload the page.
        if stalled == 1:
            where = {"endpoint": "referral", "args": (("rid", stalled_list[0]),)}
        else:
            where = {"endpoint": "board", "anchor": "stalled"}
        out.append(
            Item(
                "stalled",
                "action",
                _plural(stalled, "referral has", "referrals have")
                + " been in the same stage longer than expected.",
                **where,
            )
        )

    counts = intake_counts(conn, now)
    if counts.get("rejected"):
        out.append(
            Item(
                "intake_rejected",
                "action",
                _plural(counts["rejected"], "message", "messages")
                + " could not be turned into a referral in the last day.",
                "intake",
            )
        )
    if counts.get("accepted"):
        out.append(
            Item(
                "intake_new",
                "info",
                _plural(counts["accepted"], "referral", "referrals")
                + " received in the last day.",
                "referrals",
            )
        )

    upd = updates_item(settings, now)
    if upd:
        out.append(upd)

    recheck = resources_to_recheck(
        rules.resources, now.astimezone(timefmt.PACIFIC).date()
    )
    if recheck:
        out.append(
            Item(
                "resources",
                "info",
                _plural(len(recheck), "resource entry needs", "resource entries need")
                + " re-checking with the organization before you give "
                + ("it" if len(recheck) == 1 else "them")
                + " to a client.",
                "status.page",
                admin_only=True,
            )
        )
    return out


ADMIN_ENDPOINTS = ("admin.", "status.")


def for_role(all_items: list[Item], role: str | None) -> list[Item]:
    if role == "admin":
        return [i for i in all_items if not i.coordinator_only]
    # Others keep the line (e.g. "IT has the details") but lose links they cannot open.
    return [
        replace(i, endpoint="") if i.endpoint.startswith(ADMIN_ENDPOINTS) else i
        for i in all_items
        if not i.admin_only
    ]


def badge_count(visible: list[Item]) -> int:
    """The number on the nav: things someone has to DO, not news."""
    return sum(1 for i in visible if i.level in ("problem", "action"))
