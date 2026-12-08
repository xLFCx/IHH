"""IT alerts from inside the app: the watchdog.

Runs the same health checks as /healthz/deep (database, mail checker, notifier,
disk, backup) plus, if KIT_HEALTH_URL is set, whether the website answers. When a
check stays failed on two runs in a row it queues a "system_problem" notification,
repeats it every REALERT_HOURS while it lasts, and queues "system_recovered" when it
clears. It then delivers the outbox itself, so an alert still goes out when the
notifier service is the thing that stopped. Channels get these only where an admin
turned on "System alerts" on /admin/notify (and the master switch is on).

What it cannot do is report its own death, or the whole machine's. For that, set
KIT_HEARTBEAT_URL to a dead-man's-switch service: each run pings it (with "/fail"
appended while something is failing), and the service alerts when the pings stop.

Messages carry check names only, never detail text (paths, host names, numbers).

    venv/bin/python -m tools.watchdog --env-file /etc/app/app.env   # every 5 minutes
"""

import urllib.error
import urllib.request
from datetime import datetime, timedelta

from kit import attention, notify, timefmt, tracker

FAIL_RUNS = 2  # consecutive failed runs before alerting (rides out a restart)
REALERT_HOURS = 6
TIMEOUT_SECONDS = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS watchdog_state (
    name TEXT PRIMARY KEY,
    fail_runs INTEGER NOT NULL,
    first_failed TEXT NOT NULL,
    alerted_at TEXT NOT NULL DEFAULT ''
);
"""


def _get(url: str, opener=None) -> int:
    request = urllib.request.Request(url, headers={"User-Agent": "kit-watchdog"})
    with (opener or urllib.request.urlopen)(request, timeout=TIMEOUT_SECONDS) as reply:
        return reply.status


def web_check(url: str, opener=None) -> attention.Check:
    if not url:
        return attention.Check("web", None, "KIT_HEALTH_URL is not set")
    try:
        code = _get(url, opener)
    except (urllib.error.URLError, OSError) as exc:
        return attention.Check("web", False, f"no answer ({type(exc).__name__})")
    return attention.Check("web", code == 200, f"HTTP {code}")


def database_check(conn) -> attention.Check:
    try:
        result = conn.execute("PRAGMA quick_check").fetchone()[0]
    except Exception as exc:  # any database failure is the finding
        return attention.Check("database", False, f"cannot check: {type(exc).__name__}")
    return attention.Check("database", result == "ok", f"quick check: {result}")


def checks(conn, settings, now: datetime, health_url: str = "", opener=None):
    return [
        database_check(conn),
        *attention.system_checks(settings, now),
        web_check(health_url, opener),
    ]


def _when(stamp: str) -> datetime | None:
    try:
        return datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None


def step(conn, results, now: datetime) -> list[tuple[str, str]]:
    """Update the state and queue alerts. Returns (event, check name) queued."""
    conn.executescript(SCHEMA)
    state = {r["name"]: r for r in conn.execute("SELECT * FROM watchdog_state")}
    stamp = tracker.iso(now)
    queued = []
    for check in results:
        if check.ok is None:
            continue  # not checked here: neither a failure nor a recovery
        row = state.get(check.name)
        if check.ok:
            if row is not None:
                if row["alerted_at"]:
                    key = f"system-ok:{check.name}:{row['first_failed']}"
                    text = f"Recovered: {check.name.replace('_', ' ')}."
                    if notify.emit(
                        conn,
                        "system_recovered",
                        text=text,
                        path="/admin/status",
                        key=key,
                        now=now,
                    ):
                        queued.append(("system_recovered", check.name))
                with conn:
                    conn.execute(
                        "DELETE FROM watchdog_state WHERE name = ?", (check.name,)
                    )
            continue
        runs = (row["fail_runs"] if row else 0) + 1
        first = row["first_failed"] if row else stamp
        alerted = row["alerted_at"] if row else ""
        due = runs >= FAIL_RUNS and (
            not alerted
            or now - (_when(alerted) or now) >= timedelta(hours=REALERT_HOURS)
        )
        if due:
            since = timefmt.pacific(first)
            key = f"system:{check.name}:{first}:{stamp}"
            text = (
                f"Failing: {check.name.replace('_', ' ')} (since {since})."
                " Details on /admin/status."
            )
            if notify.emit(
                conn,
                "system_problem",
                text=text,
                path="/admin/status",
                key=key,
                now=now,
            ):
                queued.append(("system_problem", check.name))
            alerted = stamp
        with conn:
            conn.execute(
                "INSERT INTO watchdog_state (name, fail_runs, first_failed, alerted_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET"
                " fail_runs = excluded.fail_runs, alerted_at = excluded.alerted_at",
                (check.name, runs, first, alerted),
            )
    return queued


def heartbeat(url: str, degraded: bool, opener=None) -> bool:
    """Ping a dead-man's-switch service. Never raises; returns whether it answered."""
    if not url:
        return False
    target = url.rstrip("/") + ("/fail" if degraded else "")
    try:
        return 200 <= _get(target, opener) < 400
    except (urllib.error.URLError, OSError, ValueError):
        return False


def run(conn, settings, env: dict, now=None, opener=None) -> dict:
    """One watchdog pass: check, queue alerts, deliver, ping the heartbeat."""
    now = now or tracker.utcnow()
    results = checks(conn, settings, now, env.get("KIT_HEALTH_URL", ""), opener)
    queued = step(conn, results, now)
    notify_env = notify.load_env(env)
    delivered = {}
    if notify.enabled(notify_env):
        notify.ensure_schema(conn)
        delivered = notify.deliver(conn, notify_env, now)
    failing = [c.name for c in results if c.ok is False]
    pinged = heartbeat(env.get("KIT_HEARTBEAT_URL", ""), bool(failing), opener)
    return {
        "failing": failing,
        "queued": queued,
        "delivered": delivered,
        "heartbeat": pinged,
    }
