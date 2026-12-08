"""Stall limits an admin sets in the app (backlog G7). They override rules/stages.yaml.

The rules file is never written from the web: the values live in their own table, and
every change is logged with who and when. A limit nobody has set falls back to the
file's placeholder. `apply(conn, rules)` returns the rules with the effective limits,
for any code that measures stall time or held-mail age.
"""

from dataclasses import replace

from kit import clock, tracker

MAX_HOURS = 720  # 30 days
HELD = "held_mail_hours"  # the held-mail limit is stored beside the stage limits

SCHEMA = """
CREATE TABLE IF NOT EXISTS stage_limit (
    name TEXT PRIMARY KEY,
    hours REAL NOT NULL,
    set_by TEXT NOT NULL,
    set_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stage_limit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    old_hours REAL,
    new_hours REAL NOT NULL,
    set_by TEXT NOT NULL,
    set_at TEXT NOT NULL
);
"""


class LimitError(Exception):
    """A limit that cannot be saved. The message is shown to the admin."""


def _ensure(conn) -> None:
    conn.executescript(SCHEMA)


def stored(conn) -> dict:
    _ensure(conn)
    return {
        r["name"]: r
        for r in conn.execute("SELECT name, hours, set_by, set_at FROM stage_limit")
    }


def effective(conn, base) -> clock.Thresholds:
    """The file's limits with any admin-set values on top, same clock."""
    saved = stored(conn)
    hours = {
        stage: saved[stage]["hours"] if stage in saved else h
        for stage, h in base.items()
    }
    held = (
        saved[HELD]["hours"]
        if HELD in saved
        else getattr(base, HELD, clock.HELD_MAIL_HOURS)
    )
    return clock.Thresholds(hours, clock.clock_of(base), held)


def apply(conn, rules):
    """Rules with the effective stage limits. Never raises: on any database trouble
    the file's limits are used, so a page never fails over a limit."""
    try:
        return replace(rules, stages=effective(conn, rules.stages))
    except Exception:
        return rules


def rows(conn, base) -> list[dict]:
    """One row per limit for /admin/status: value and who set it, or the default."""
    saved = stored(conn)
    names = [*base.keys(), HELD]
    defaults = {**dict(base), HELD: getattr(base, HELD, clock.HELD_MAIL_HOURS)}
    out = []
    for name in names:
        row = saved.get(name)
        out.append(
            {
                "name": name,
                "hours": row["hours"] if row else defaults[name],
                "default": defaults[name],
                "set_by": row["set_by"] if row else "",
                "set_at": row["set_at"] if row else "",
            }
        )
    return out


def all_set(conn, base) -> bool:
    saved = stored(conn)
    return all(name in saved for name in [*base.keys(), HELD])


def parse(form, base) -> dict[str, float]:
    """The submitted limits that are filled in, validated. Blank means unchanged."""
    allowed = [*base.keys(), HELD]
    out = {}
    for name in allowed:
        raw = (form.get(name) or "").strip()
        if not raw:
            continue
        try:
            value = float(raw)
        except ValueError:
            raise LimitError(f"{name.replace('_', ' ')}: enter a number of hours")
        if not 0 < value <= MAX_HOURS:
            raise LimitError(
                f"{name.replace('_', ' ')}: must be more than 0 and at most {MAX_HOURS} hours"
            )
        out[name] = value
    return out


def save(conn, values: dict[str, float], actor: str, now=None) -> list[str]:
    """Store changed limits and log each change. Returns the names that changed."""
    saved = stored(conn)
    stamp = tracker.iso(now or tracker.utcnow())
    changed = []
    with conn:
        for name, value in values.items():
            old = saved[name]["hours"] if name in saved else None
            if old == value:
                continue
            conn.execute(
                "INSERT INTO stage_limit (name, hours, set_by, set_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(name) DO UPDATE SET hours = excluded.hours,"
                " set_by = excluded.set_by, set_at = excluded.set_at",
                (name, value, actor, stamp),
            )
            conn.execute(
                "INSERT INTO stage_limit_log (name, old_hours, new_hours, set_by, set_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (name, old, value, actor, stamp),
            )
            changed.append(name)
    return changed


def reset(conn, actor: str, now=None) -> None:
    """Back to the file's placeholders; the log keeps the history."""
    stamp = tracker.iso(now or tracker.utcnow())
    saved = stored(conn)
    with conn:
        for name, row in saved.items():
            conn.execute(
                "INSERT INTO stage_limit_log (name, old_hours, new_hours, set_by, set_at)"
                " VALUES (?, ?, -1, ?, ?)",
                (name, row["hours"], actor, stamp),
            )
        conn.execute("DELETE FROM stage_limit")


def history(conn, limit: int = 20) -> list:
    _ensure(conn)
    return conn.execute(
        "SELECT * FROM stage_limit_log ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
