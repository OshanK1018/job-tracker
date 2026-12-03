from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from job_tracker.config import Settings
from job_tracker.errors import JobTrackerError


def local_today(settings: Settings, now: datetime | None = None) -> date:
    """Calendar date in the tracker's timezone, not UTC."""
    try:
        zone = ZoneInfo(settings.timezone)
    except ZoneInfoNotFoundError as exc:
        raise JobTrackerError(
            f"Unknown timezone {settings.timezone!r}. "
            "Set TRACKER_TIMEZONE to an IANA name such as America/New_York."
        ) from exc
    moment = now if now is not None else datetime.now(zone)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    return moment.astimezone(zone).date()
