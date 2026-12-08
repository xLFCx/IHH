"""Staff notifications: tell people when referral work arrives or needs them.

How it works (an outbox, so nothing else in the kit has to call this module):
1. `pump()` reads what already happened: new stage_event rows (a referral arrived,
   was read and graded, needs information, needs clinical approval, was decided), new
   held mail, new processing errors, and growth in the stalled / rejected-intake counts
   from kit.attention. Each becomes one notify_outbox row with a unique key, so reading
   the same history twice adds nothing.
2. For every channel that is configured and subscribed to that event, the delivery is
   CLAIMED (INSERT OR IGNORE on event key + channel) before anything is sent. Two
   processes, or a restart mid-pass, can therefore never send the same thing twice.
   A send that certainly failed is retried a few times; one that might have gone
   through is never repeated.

Messages carry no patient information: only the referral number, what happened, and
a link to the page, which needs a sign-in. SMS and push services are not places for
health details.

On/off is decided by admins on /admin/notify and stored in the database: a channel
sends only when the MASTER switch is on, ITS switch is on, and its credentials are in
the environment file. Every switch starts off. The sender reads the switches on every
pass, so a change takes effect within one loop, with no restart. A channel only gets
events from after it was switched on (nothing is replayed).

Run it with `python -m kit.notify --loop 30` (or `--once`). Each pass writes the
heartbeat data/notify.ok (same format as intake.ok). With no channel's credentials in
the environment there is nothing to do, and it exits 0 at once.
"""

import argparse
import hashlib
import json
import logging
import os
import secrets
import sqlite3
from datetime import datetime, timedelta

from kit import attention, config, db, limits, stopping, timefmt, tracker
from kit import notify_channels as channels
from kit import rules as rules_mod

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_AFTER = timedelta(minutes=2)
UNKNOWN_AFTER = timedelta(minutes=10)
DEFAULT_MAX_AGE_MINUTES = 60

# The one event vocabulary. level "action" = a person has to do something.
EVENTS: dict[str, tuple[str, str]] = {
    "intake_received": ("info", "New referral received"),
    "packet_processed": ("info", "Packet read and graded"),
    "needs_info": ("action", "Missing information: follow-up needed"),
    "approval_needed": ("action", "Ready for clinical review and approval"),
    "decision_recorded": ("info", "Decision recorded"),
    "processing_failed": ("action", "Could not read the packet"),
    "mail_held": ("action", "Email held: sender needs approval"),
    "mail_held_overdue": ("action", "Email still waiting for sender approval"),
    "stalled": ("action", "Referral waiting too long"),
    "intake_rejected": ("action", "Intake email could not be used"),
    "test": ("info", "Test notification"),
    # System alerts from the watchdog (kit.watchdog). Never part of a channel's
    # "all"/"action" choice: a channel gets them only with its System alerts toggle.
    "system_problem": ("action", "System problem: IT needed"),
    "system_recovered": ("info", "System recovered"),
}
SYSTEM_EVENTS = frozenset({"system_problem", "system_recovered"})
STAGE_EVENTS = {
    "received": "intake_received",
    "extracted": "packet_processed",
    "needs_info": "needs_info",
    "clinical_review": "approval_needed",
    "accepted": "decision_recorded",
    "declined": "decision_recorded",
    "placed": "decision_recorded",
    "withdrawn": "decision_recorded",  # G17
}
# Which events a channel gets until an admin picks: all | action | none.
DEFAULT_ROUTES = {
    "ntfy": "all",
    "ntfy_it": "none",  # an IT topic: system alerts via its own toggle
    "email": "all",
    "webhook": "all",
    "sms": "action",
}
CHOICES = ("all", "action", "none")
MASTER = "master"
TESTS_PER_HOUR = 5  # per channel, all admins together

SCHEMA = """
CREATE TABLE IF NOT EXISTS notify_outbox (
    event_key TEXT PRIMARY KEY,
    event TEXT NOT NULL,
    referral_id INTEGER,
    level TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notify_delivery (
    event_key TEXT NOT NULL REFERENCES notify_outbox(event_key),
    channel TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (event_key, channel)
);
CREATE TABLE IF NOT EXISTS notify_state (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notify_switch (
    name TEXT PRIMARY KEY,
    is_on INTEGER NOT NULL,
    events TEXT NOT NULL,
    changed_by TEXT NOT NULL,
    changed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notify_system_route (
    name TEXT PRIMARY KEY,
    is_on INTEGER NOT NULL,
    changed_by TEXT NOT NULL,
    changed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notify_switch_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    old TEXT NOT NULL,
    new TEXT NOT NULL,
    changed_by TEXT NOT NULL,
    changed_at TEXT NOT NULL
);
"""


# ---- settings ----


def load_env(env: dict | None = None) -> dict:
    """NOTIFY_* settings, read the same way kit.config reads everything else."""
    if env is None:
        env = {}
        if os.environ.get("KIT_NO_ENV_FILES") != "1":
            env.update(config.load_env_file(config.ROOT / "app.env"))
            env.update(config.load_env_file(config.ROOT / "intake.env"))
        env.update(os.environ)
    return {k: v for k, v in env.items() if k.startswith("NOTIFY_") or k == "KIT_TITLE"}


def routes(choice: str) -> set[str]:
    """Staff events for a channel's choice. System events are never in here; they
    follow the channel's separate System alerts toggle."""
    staff = {e: v for e, v in EVENTS.items() if e not in SYSTEM_EVENTS}
    if choice == "all":
        return set(staff)
    if choice == "action":
        return {e for e, (level, _) in staff.items() if level == "action"}
    return set()


def configured_channels(env: dict) -> list[channels.Channel]:
    return [c for c in channels.build(env) if c.configured]


def enabled(env: dict) -> bool:
    """Is the sender expected to be running (kit.attention's heartbeat check)? Yes once
    any channel has credentials: then it loops whatever the switches say."""
    return bool(configured_channels(env))


# ---- switches (admin-controlled, stored in the database) ----


class SwitchError(Exception):
    """A switch change that was refused. The message is shown to the admin."""


def switches(conn) -> dict[str, dict]:
    ensure_schema(conn)
    names = (MASTER,) + tuple(c.name for c in channels.build({}))
    out = {
        name: {"on": False, "events": DEFAULT_ROUTES.get(name, ""), "since": ""}
        for name in names
    }
    for r in conn.execute("SELECT * FROM notify_switch"):
        if r["name"] in out:
            out[r["name"]] = {
                "on": bool(r["is_on"]),
                "events": r["events"],
                "since": r["changed_at"] if r["is_on"] else "",
            }
    return out


def set_switch(conn, name: str, actor: str, on=None, events=None, now=None) -> bool:
    """Change one switch and log who, when, old -> new. Returns False if unchanged."""
    current = switches(conn)
    if name not in current:
        raise SwitchError(f"There is no switch called {name!r}.")
    if events is not None and (name == MASTER or events not in CHOICES):
        raise SwitchError("Pick all, action or none.")
    old = current[name]
    new_on = old["on"] if on is None else bool(on)
    new_events = old["events"] if events is None else events
    if (new_on, new_events) == (old["on"], old["events"]):
        return False
    stamp = tracker.iso(now or tracker.utcnow())

    def word(is_on, ev):
        return ("on" if is_on else "off") + (f", {ev}" if name != MASTER else "")

    with conn:
        conn.execute(
            "INSERT INTO notify_switch (name, is_on, events, changed_by, changed_at)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET"
            " is_on = excluded.is_on, events = excluded.events,"
            " changed_by = excluded.changed_by, changed_at = CASE"
            " WHEN notify_switch.is_on = excluded.is_on THEN notify_switch.changed_at"
            " ELSE excluded.changed_at END",
            (name, int(new_on), new_events, actor, stamp),
        )
        conn.execute(
            "INSERT INTO notify_switch_log (name, old, new, changed_by, changed_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                name,
                word(old["on"], old["events"]),
                word(new_on, new_events),
                actor,
                stamp,
            ),
        )
    return True


def system_routes(conn) -> dict[str, bool]:
    """Channel name -> System alerts toggle (default off). Its own table, so a
    database made before this existed needs no column change."""
    ensure_schema(conn)
    out = {c.name: False for c in channels.build({})}
    for r in conn.execute("SELECT name, is_on FROM notify_system_route"):
        if r["name"] in out:
            out[r["name"]] = bool(r["is_on"])
    return out


def system_since(conn) -> dict[str, str]:
    """Channel name -> when its System alerts toggle was last turned on. Like the
    staff switches, a channel gets only system alerts queued after that."""
    ensure_schema(conn)
    return {
        r["name"]: r["changed_at"]
        for r in conn.execute(
            "SELECT name, changed_at FROM notify_system_route WHERE is_on = 1"
        )
    }


def set_system_route(conn, name: str, on: bool, actor: str, now=None) -> bool:
    """Turn one channel's System alerts on or off, logged like the switches."""
    current = system_routes(conn)
    if name not in current:
        raise SwitchError(f"There is no channel called {name!r}.")
    if current[name] == bool(on):
        return False
    stamp = tracker.iso(now or tracker.utcnow())
    word = {True: "system on", False: "system off"}
    with conn:
        conn.execute(
            "INSERT INTO notify_system_route (name, is_on, changed_by, changed_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET"
            " is_on = excluded.is_on, changed_by = excluded.changed_by,"
            " changed_at = excluded.changed_at",
            (name, int(bool(on)), actor, stamp),
        )
        conn.execute(
            "INSERT INTO notify_switch_log (name, old, new, changed_by, changed_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (name, word[current[name]], word[bool(on)], actor, stamp),
        )
    return True


def switch_log(conn, limit: int = 30) -> list[dict]:
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT * FROM notify_switch_log ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def channel_states(conn, env: dict) -> list[dict]:
    """What the admin page shows: On, Off, or Not configured (names only)."""
    state = switches(conn)
    out = []
    for channel in channels.build(env):
        sw = state[channel.name]
        if not channel.configured:
            shown = "not_configured"
        elif sw["on"] and state[MASTER]["on"]:
            shown = "on"
        else:
            shown = "off"
        out.append({"channel": channel, "switch": sw, "state": shown})
    return out


def live_channels(conn, env: dict) -> list[tuple[channels.Channel, str, set[str]]]:
    """(channel, on since, events) for every channel that may send right now."""
    state = switches(conn)
    if not state[MASTER]["on"]:
        return []  # the master switch stops system alerts too
    system = system_routes(conn)
    out = []
    for channel in configured_channels(env):
        sw = state[channel.name]
        if sw["on"]:
            since = max(sw["since"], state[MASTER]["since"])
            wanted = routes(sw["events"]) | (
                set(SYSTEM_EVENTS) if system.get(channel.name) else set()
            )
            out.append((channel, since, wanted))
    return out


# ---- the outbox ----


def ensure_schema(conn) -> None:
    conn.executescript(SCHEMA)


def _state(conn, name: str) -> str | None:
    row = conn.execute(
        "SELECT value FROM notify_state WHERE name = ?", (name,)
    ).fetchone()
    return row["value"] if row else None


def _set_state(conn, name: str, value: str) -> None:
    conn.execute(
        "INSERT INTO notify_state (name, value) VALUES (?, ?)"
        " ON CONFLICT(name) DO UPDATE SET value = excluded.value",
        (name, value),
    )


def _add(conn, key, event, referral_id, text, path, at) -> bool:
    level, title = EVENTS[event]
    if referral_id is not None:
        title = f"Referral #{referral_id}: {title}"
    cur = conn.execute(
        "INSERT OR IGNORE INTO notify_outbox"
        " (event_key, event, referral_id, level, title, text, path, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (key, event, referral_id, level, title, text, path, at),
    )
    return cur.rowcount == 1


def emit(
    conn, event: str, referral_id=None, text="", path="", key="", now=None
) -> bool:
    """Queue one notification from code. Never raises: a notification problem must
    never break the work that triggered it. Returns True if it was queued."""
    try:
        if event not in EVENTS:
            log.warning("notify: unknown event %r", event)
            return False
        at = tracker.iso(now or tracker.utcnow())
        key = key or f"emit:{event}:{referral_id}:{at}"
        with conn:
            ensure_schema(conn)
            return _add(
                conn, key, event, referral_id, text or EVENTS[event][1], path, at
            )
    except Exception as exc:  # noqa: BLE001 - see docstring
        log.warning("notify: emit %s failed (%s)", event, type(exc).__name__)
        return False


def _stage_text(stage: str, source: str, actor: str) -> str:
    if stage == "received":
        how = {"email": "by email", "upload": "by upload"}.get(source, "")
        return f"A new referral packet arrived {how}. It is being read now.".replace(
            "  ", " "
        )
    if stage == "extracted":
        return (
            "The packet was read and graded against the admission criteria."
            " The recommendation and matched resources are ready to review."
        )
    if stage == "needs_info":
        return "Required items are missing or unclear. Staff follow-up is needed."
    if stage == "clinical_review":
        return "The referral is ready for clinical review. A person must approve or decline."
    return f"Marked {stage.replace('_', ' ')}" + (
        " by staff." if actor != "system" else "."
    )


def _seeded(conn, name: str, current: str) -> bool:
    """First run: remember where history ends instead of announcing all of it."""
    if _state(conn, name) is None:
        _set_state(conn, name, current)
        return True
    return False


def scan(conn, rules, now: datetime) -> int:
    """Turn new activity into outbox rows. Returns how many were added."""
    from kit import stage_limits  # G7

    # The limits an admin set on /admin/status, else the rules file. Before the
    # transaction below: apply() runs executescript, which would commit it early.
    rules = stage_limits.apply(conn, rules)
    added = 0
    stamp = tracker.iso(now)
    with conn:
        top = conn.execute("SELECT COALESCE(MAX(id), 0) FROM stage_event").fetchone()[0]
        if not _seeded(conn, "stage_event", str(top)):
            last = int(_state(conn, "stage_event") or 0)
            rows = conn.execute(
                "SELECT e.id, e.referral_id, e.stage, e.actor, e.at, r.source"
                " FROM stage_event e JOIN referral r ON r.id = e.referral_id"
                " WHERE e.id > ? ORDER BY e.id",
                (last,),
            ).fetchall()
            for r in rows:
                event = STAGE_EVENTS.get(r["stage"])
                if event:
                    added += _add(
                        conn,
                        f"stage:{r['id']}",
                        event,
                        r["referral_id"],
                        _stage_text(r["stage"], r["source"], r["actor"]),
                        f"/referrals/{r['referral_id']}",
                        r["at"],
                    )
                last = r["id"]
            _set_state(conn, "stage_event", str(last))

        top = conn.execute("SELECT COALESCE(MAX(id), 0) FROM held_message").fetchone()[
            0
        ]
        if not _seeded(conn, "held_message", str(top)):
            last = int(_state(conn, "held_message") or 0)
            rows = conn.execute(
                "SELECT id, held_at, outcome, decision FROM held_message"
                " WHERE id > ? ORDER BY id",
                (last,),
            ).fetchall()
            for r in rows:
                if not r["outcome"] and not r["decision"]:
                    added += _add(
                        conn,
                        f"held:{r['id']}",
                        "mail_held",
                        None,
                        "An email with an attachment is waiting: its sender is not"
                        " approved yet. An admin must approve or decline it.",
                        "/admin/mail",
                        r["held_at"],
                    )
                last = r["id"]
            _set_state(conn, "held_message", str(last))

        # Held mail nobody has decided on in time (kit.attention defines "in time").
        # Once per message (the key); messages already overdue at first run are
        # remembered, not announced.
        hours = getattr(rules.stages, "held_mail_hours", attention.HELD_OVERDUE_HOURS)
        overdue = sorted(
            str(r["id"]) for r in attention.held_overdue(conn, now, hours=hours)
        )
        if not _seeded(conn, "held_overdue", json.dumps(overdue)):
            seen = set(json.loads(_state(conn, "held_overdue") or "[]"))
            for held_id in overdue:
                if held_id not in seen:
                    added += _add(
                        conn,
                        f"held:{held_id}:overdue",
                        "mail_held_overdue",
                        None,
                        f"An email has waited over {hours:g} hours for sender"
                        " approval. An admin must approve or decline it.",
                        "/admin/mail",
                        stamp,
                    )
            _set_state(conn, "held_overdue", json.dumps(sorted(seen | set(overdue))))

        errors = {
            f"error:{r['id']}:{hashlib.sha256(r['error'].encode()).hexdigest()[:12]}": r[
                "id"
            ]
            for r in conn.execute("SELECT id, error FROM referral WHERE error != ''")
        }
        if not _seeded(conn, "errors", json.dumps(sorted(errors))):
            seen = set(json.loads(_state(conn, "errors") or "[]"))
            for key, rid in errors.items():
                if key not in seen:
                    added += _add(
                        conn,
                        key,
                        "processing_failed",
                        rid,
                        "The packet could not be read. Open it to see why and retry.",
                        f"/referrals/{rid}",
                        stamp,
                    )
            _set_state(conn, "errors", json.dumps(sorted(errors)))

        # The same counts the in-app "needs attention" strip uses (kit.attention).
        counts = {
            "stalled": attention.stalled_count(conn, rules.stages, now),
            "intake_rejected": attention.intake_counts(conn, now).get("rejected", 0),
        }
        if not _seeded(conn, "counts", json.dumps(counts)):
            before = json.loads(_state(conn, "counts") or "{}")
            for name, count in counts.items():
                if count > before.get(name, 0):
                    text = (
                        f"{count} referral(s) have been in the same stage longer than expected."
                        if name == "stalled"
                        else f"{count} intake email(s) in the last day could not become a referral."
                    )
                    path = "/board" if name == "stalled" else "/intake"
                    added += _add(
                        conn,
                        f"count:{name}:{count}:{stamp}",
                        name,
                        None,
                        text,
                        path,
                        stamp,
                    )
            _set_state(conn, "counts", json.dumps(counts))
    return added


# ---- delivery ----


def _message(row, env: dict) -> channels.Message:
    base = (env.get("NOTIFY_BASE_URL") or "").rstrip("/")
    link = f"{base}{row['path']}" if base and row["path"] else ""
    product = env.get("KIT_TITLE") or "Recuperative Care Intake"
    when = timefmt.pacific(row["created_at"])
    return channels.Message(
        row["event"],
        row["level"],
        f"{product}: {row['title']}",
        f"{row['text']} ({when})",
        link,
    )


def _claim(conn, key: str, channel: str, now: datetime) -> bool:
    stamp = tracker.iso(now)
    with conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO notify_delivery"
            " (event_key, channel, status, attempts, note, updated_at)"
            " VALUES (?, ?, 'sending', 1, '', ?)",
            (key, channel, stamp),
        )
        if cur.rowcount == 1:
            return True
        # A send that certainly failed may be tried again, by exactly one process.
        cur = conn.execute(
            "UPDATE notify_delivery SET status = 'sending', attempts = attempts + 1,"
            " updated_at = ? WHERE event_key = ? AND channel = ? AND status = 'failed'"
            " AND attempts < ? AND updated_at <= ?",
            (stamp, key, channel, MAX_ATTEMPTS, tracker.iso(now - RETRY_AFTER)),
        )
        return cur.rowcount == 1


def _finish(conn, key: str, channel: str, status: str, note: str, now) -> None:
    with conn:
        conn.execute(
            "UPDATE notify_delivery SET status = ?, note = ?, updated_at = ?"
            " WHERE event_key = ? AND channel = ?",
            (status, note[:200], tracker.iso(now), key, channel),
        )


def deliver_one(conn, row, channel: channels.Channel, env: dict, now) -> str:
    key = row["event_key"]
    if not _claim(conn, key, channel.name, now):
        return "skipped"
    try:
        note = channel.send(_message(row, env))
    except channels.Undelivered as exc:
        _finish(conn, key, channel.name, "failed", str(exc), now)
        return "failed"
    except Exception as exc:  # noqa: BLE001 - it may have gone out; never repeat it
        _finish(
            conn,
            key,
            channel.name,
            "unknown",
            f"{type(exc).__name__}: not retried",
            now,
        )
        return "unknown"
    _finish(conn, key, channel.name, "sent", note, now)
    return "sent"


def deliver(conn, env: dict, now: datetime) -> dict[str, int]:
    tally: dict[str, int] = {}
    max_age = timedelta(
        minutes=int(env.get("NOTIFY_MAX_AGE_MINUTES") or DEFAULT_MAX_AGE_MINUTES)
    )
    with conn:
        # A sender that died mid-send leaves "sending"; it may have gone out.
        conn.execute(
            "UPDATE notify_delivery SET status = 'unknown',"
            " note = 'interrupted, not retried'"
            " WHERE status = 'sending' AND updated_at <= ?",
            (tracker.iso(now - UNKNOWN_AFTER),),
        )
    oldest = tracker.iso(now - max_age)
    system_on = system_since(conn)
    for channel, since, wanted in live_channels(conn, env):
        rows = conn.execute(
            "SELECT * FROM notify_outbox WHERE created_at >= ? AND event != 'test'"
            " ORDER BY created_at, event_key",
            (max(oldest, since),),
        ).fetchall()
        for row in rows:
            if row["event"] in SYSTEM_EVENTS and row["created_at"] < system_on.get(
                channel.name, ""
            ):
                continue  # queued before this channel's System alerts were on
            if row["event"] in wanted:
                result = deliver_one(conn, row, channel, env, now)
                tally[result] = tally.get(result, 0) + 1
    return tally


def pump(conn, env: dict, rules, now: datetime | None = None) -> dict[str, int]:
    """One pass: read new activity, then send what the switches allow."""
    now = now or tracker.utcnow()
    ensure_schema(conn)
    added = scan(conn, rules, now)
    tally = deliver(conn, env, now)
    tally["queued"] = added
    return tally


def send_test(conn, env: dict, channel_name: str, actor: str, now=None) -> str:
    """Admin "send a test" button. Works while switches are off, so a channel can be
    checked before it is switched on. Rate-limited and logged like any send."""
    now = now or tracker.utcnow()
    channel = next((c for c in channels.build(env) if c.name == channel_name), None)
    if channel is None or not channel.configured:
        return "not configured"
    if not limits.allow(conn, f"notify_test:{channel_name}", TESTS_PER_HOUR, 3600, now):
        return "rate limited"
    ensure_schema(conn)
    # Unique even for two clicks in the same second.
    key = f"test:{channel_name}:{tracker.iso(now)}:{secrets.token_hex(4)}"
    with conn:
        _add(
            conn,
            key,
            "test",
            None,
            f"Test sent by {actor}. If you can read this, {channel.label} works.",
            "/admin/notify/",
            tracker.iso(now),
        )
    row = conn.execute(
        "SELECT * FROM notify_outbox WHERE event_key = ?", (key,)
    ).fetchone()
    return deliver_one(conn, row, channel, env, now)


def recent(conn, limit: int = 50) -> list[dict]:
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT o.created_at, o.event, o.title, o.event_key, d.channel, d.status,"
        " d.attempts, d.note, d.updated_at FROM notify_outbox o"
        " LEFT JOIN notify_delivery d ON d.event_key = o.event_key"
        " ORDER BY o.created_at DESC, o.event_key DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Send staff notifications.")
    parser.add_argument("--loop", type=int, default=0, metavar="SECONDS")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        settings = config.load_settings()
        env = load_env()
    except config.ConfigError as exc:
        print(f"Cannot start: {exc}")
        return 2
    if not configured_channels(env):
        # A clean exit, not a failure: the unit is installed before any credentials
        # are, and deploys restart it.
        print("No notification channel has credentials (see app.env.example): idle")
        if args.loop:
            # Restart=always (root-27 10-31): an idle exit 0 would restart every 30 s (a crashloop page). Stay active
            # and idle instead; a SIGTERM still ends it with exit 0 (kit.stopping), so a drain or restart works.
            stopping.install()
            stopping.wait(None)
        return 0
    try:
        rules = rules_mod.load_rules(settings.rules_dir)
    except rules_mod.RuleError as exc:
        print(f"Rule file problem: {exc}")
        return 2
    conn = db.connect(settings.db_path)
    if args.loop:
        # same graceful stop as the mail poller (kit.stopping): a SIGTERM lets the current pass finish, then exits 0,
        # so a restart never cuts a send in half (root-27 10-31: the dep updater's drain pickup relies on it)
        stopping.install()  # one-shot runs keep the default SIGTERM behaviour
    while True:
        try:
            tally = pump(conn, env, rules)
            print(
                "notify: "
                + (", ".join(f"{k}={v}" for k, v in sorted(tally.items())) or "idle")
            )
            # /admin/status reads this: no fresh heartbeat means the sender stopped.
            (settings.data_dir / "notify.ok").write_text(tracker.iso(tracker.utcnow()))
        except (sqlite3.Error, config.ConfigError) as exc:
            # A busy database must not end a looping sender.
            print(f"Notify problem: {type(exc).__name__}: {exc}")
            if not args.loop:
                return 1
        if not args.loop:
            return 0
        if stopping.requested() or stopping.wait(args.loop):
            print("stopping: the current pass was finished; exiting")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
