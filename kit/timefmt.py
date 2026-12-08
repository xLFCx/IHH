"""Show stored times in Pacific time. Times are stored in UTC (tracker.iso); only
the display changes. PDT or PST is chosen by the date."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")


def pacific(value) -> str:
    """Blank stays blank; anything that is not a time is shown as it is."""
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value))
        except ValueError:
            return str(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(PACIFIC)
    hour = local.hour % 12 or 12
    return (
        f"{local:%b} {local.day}, {local.year} "
        f"{hour}:{local:%M} {local:%p} {local.tzname()}"
    )
