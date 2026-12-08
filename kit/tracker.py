"""Referral stages. These functions never commit; wrap calls in `with conn:`."""

from datetime import datetime, timezone
from statistics import median

from kit.schema import STAGES, TERMINAL, TRANSITIONS


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def create_referral(
    conn, source: str, sender: str = "", subject: str = "", now=None
) -> int:
    stamp = iso(now or utcnow())
    cur = conn.execute(
        "INSERT INTO referral (created_at, source, sender, subject, stage, stage_since)"
        " VALUES (?, ?, ?, ?, 'received', ?)",
        (stamp, source, sender, subject, stamp),
    )
    conn.execute(
        "INSERT INTO stage_event (referral_id, stage, actor, blocker, at)"
        " VALUES (?, 'received', 'intake', '', ?)",
        (cur.lastrowid, stamp),
    )
    return cur.lastrowid


def set_stage(
    conn, referral_id: int, stage: str, actor: str, blocker: str = "", now=None
) -> None:
    row = conn.execute(
        "SELECT stage FROM referral WHERE id = ?", (referral_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"no referral {referral_id}")
    if stage not in TRANSITIONS[row["stage"]]:
        raise ValueError(f"cannot move from {row['stage']} to {stage}")
    stamp = iso(now or utcnow())
    conn.execute(
        "UPDATE referral SET stage = ?, stage_since = ?, blocker = ? WHERE id = ?",
        (stage, stamp, blocker, referral_id),
    )
    conn.execute(
        "INSERT INTO stage_event (referral_id, stage, actor, blocker, at) VALUES (?, ?, ?, ?, ?)",
        (referral_id, stage, actor, blocker, stamp),
    )


def hours_in_stage(stage_since: str, now: datetime, clock=None) -> float:
    """Wall hours by default; with a business clock (kit.clock, set in stages.yaml)
    only business hours count."""
    if clock is not None and clock.kind != "wall":
        return clock.hours_between(datetime.fromisoformat(stage_since), now)
    return max(0.0, (now - datetime.fromisoformat(stage_since)).total_seconds() / 3600)


def is_stalled(stage: str, stage_since: str, thresholds: dict, now: datetime) -> bool:
    clock = getattr(thresholds, "clock", None)  # kit.clock.Thresholds carries one
    return (
        stage in thresholds
        and hours_in_stage(stage_since, now, clock) > thresholds[stage]
    )


def board(conn, thresholds: dict, now: datetime) -> list[dict]:
    rows = conn.execute("SELECT id, stage, stage_since FROM referral").fetchall()
    out = []
    for stage in STAGES:
        mine = [r for r in rows if r["stage"] == stage]
        clock = getattr(thresholds, "clock", None)
        hours = [hours_in_stage(r["stage_since"], now, clock) for r in mine]
        out.append(
            {
                "stage": stage,
                "count": len(mine),
                "median_hours": round(median(hours), 1) if hours else None,
                "stalled": sorted(
                    r["id"]
                    for r in mine
                    if is_stalled(stage, r["stage_since"], thresholds, now)
                ),
                "terminal": stage in TERMINAL,
                "threshold_hours": thresholds.get(stage),
            }
        )
    return out
