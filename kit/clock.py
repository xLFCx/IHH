"""Which hours count toward "stalled". Set in rules/stages.yaml.

clock: wall      every hour counts (the default, and the behaviour before this file)
clock: business  only hours inside business_hours count, so a referral that arrives
                 on Friday evening is not "stalled" by Saturday morning

Business hours are local wall-clock times in one timezone, so they follow daylight
saving: 08:00-17:00 Pacific is 08:00-17:00 in both PDT and PST.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DEFAULT_DAYS = frozenset(range(5))  # Monday to Friday
DEFAULT_ZONE = "America/Los_Angeles"
MAX_DAYS = 3660  # longest span counted day by day; anything older is simply stalled


class ClockError(Exception):
    """A clock setting in stages.yaml that cannot be used."""


@dataclass(frozen=True)
class StageClock:
    kind: str = "wall"  # "wall" | "business"
    days: frozenset = DEFAULT_DAYS
    start: time = time(8, 0)
    end: time = time(17, 0)
    zone: str = DEFAULT_ZONE

    def hours_between(self, since: datetime, now: datetime) -> float:
        if now <= since:
            return 0.0
        if self.kind == "wall":
            return (now - since).total_seconds() / 3600
        tz = ZoneInfo(self.zone)
        first = since.astimezone(tz).date()
        last = now.astimezone(tz).date()
        if (last - first).days > MAX_DAYS:
            first = last - timedelta(days=MAX_DAYS)
        seconds = 0.0
        day: date = first
        while day <= last:
            if day.weekday() in self.days:
                opens = datetime.combine(day, self.start, tz)
                closes = datetime.combine(day, self.end, tz)
                lo, hi = max(opens, since), min(closes, now)
                if hi > lo:
                    seconds += (hi - lo).total_seconds()
            day += timedelta(days=1)
        return seconds / 3600

    def describe(self) -> str:
        if self.kind == "wall":
            return "every hour counts, including nights and weekends"
        names = ", ".join(DAYS[d].capitalize() for d in sorted(self.days))
        return (
            f"business hours only: {names}, {self.start:%H:%M}-{self.end:%H:%M}"
            f" ({self.zone})"
        )


WALL = StageClock()


HELD_MAIL_HOURS = 2.0  # placeholder, like the stage hours; RCP to confirm


class Thresholds(dict):
    """Stage -> hours, plus the clock those hours are measured on and how long held
    mail may wait. A plain dict to every existing caller; tracker reads `.clock`,
    kit.attention reads `.held_mail_hours` (an attribute, never a stage key)."""

    clock: StageClock = WALL
    held_mail_hours: float = HELD_MAIL_HOURS

    def __init__(
        self,
        hours: dict,
        clock: StageClock = WALL,
        held_mail_hours: float = HELD_MAIL_HOURS,
    ):
        super().__init__(hours)
        self.clock = clock
        self.held_mail_hours = held_mail_hours


def _hhmm(value, key: str, fname: str) -> time:
    try:
        hour, minute = str(value).split(":")
        return time(int(hour), int(minute))
    except (ValueError, TypeError):
        raise ClockError(f'{fname}: business_hours.{key} must look like "08:00"')


def parse(data: dict, fname: str) -> StageClock:
    kind = data.get("clock", "wall")
    if kind not in ("wall", "business"):
        raise ClockError(f"{fname}: clock must be wall or business, not {kind!r}")
    hours = data.get("business_hours") or {}
    if not isinstance(hours, dict):
        raise ClockError(f"{fname}: business_hours must be a mapping")
    unknown = set(hours) - {"days", "start", "end", "timezone"}
    if unknown:
        raise ClockError(f"{fname}: business_hours: unknown key {sorted(unknown)[0]!r}")
    if kind == "wall" and not hours:
        return WALL
    raw_days = hours.get("days", [DAYS[d] for d in sorted(DEFAULT_DAYS)])
    if not isinstance(raw_days, list) or not raw_days:
        raise ClockError(f"{fname}: business_hours.days must be a list like [mon, fri]")
    try:
        days = frozenset(DAYS.index(str(d).lower()[:3]) for d in raw_days)
    except ValueError:
        raise ClockError(f"{fname}: business_hours.days uses names {', '.join(DAYS)}")
    start = _hhmm(hours.get("start", "08:00"), "start", fname)
    end = _hhmm(hours.get("end", "17:00"), "end", fname)
    if end <= start:
        raise ClockError(f"{fname}: business_hours.end must be after start")
    zone = str(hours.get("timezone", DEFAULT_ZONE))
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ClockError(f"{fname}: business_hours.timezone {zone!r} is not known")
    return StageClock(kind, days, start, end, zone)


def clock_of(thresholds) -> StageClock:
    return getattr(thresholds, "clock", WALL)


def utc(stamp: str) -> datetime:
    moment = datetime.fromisoformat(stamp)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
