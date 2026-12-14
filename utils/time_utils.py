import re
import pytz
from datetime import datetime, timedelta, timezone

COMMON_TIMEZONES = {
    'PST': 'America/Los_Angeles',
    'PDT': 'America/Los_Angeles',
    'MST': 'America/Denver',
    'MDT': 'America/Denver',
    'CST': 'America/Chicago',
    'CDT': 'America/Chicago',
    'EST': 'America/New_York',
    'EDT': 'America/New_York',
    'CET': 'Europe/Berlin',
    'CEST': 'Europe/Berlin',
    'BST': 'Europe/London',
    'GMT': 'UTC',
    'UTC': 'UTC',
    'IST': 'Asia/Kolkata',
    'JST': 'Asia/Tokyo',
    'AEST': 'Australia/Sydney',
    'AEDT': 'Australia/Sydney'
}

_RELATIVE_SINCE_RE = re.compile(r"^(\d+)\s*([dhw])$", re.IGNORECASE)


def parse_since_utc(since: str | None, now: datetime | None = None) -> datetime | None:
    """Parses a relative lookback (e.g. '30d', '2w', '24h') or YYYY-MM-DD into a UTC-aware datetime."""
    if not since or not since.strip():
        return None

    raw = since.strip()
    ref = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)

    rel_match = _RELATIVE_SINCE_RE.match(raw)
    if rel_match:
        amount = int(rel_match.group(1))
        unit = rel_match.group(2).lower()
        if amount <= 0:
            raise ValueError(f"Lookback duration must be positive: `{raw}`.")
        if unit == "h":
            return ref - timedelta(hours=amount)
        if unit == "d":
            return ref - timedelta(days=amount)
        if unit == "w":
            return ref - timedelta(weeks=amount)

    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

    try:
        iso_dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return iso_dt.replace(tzinfo=timezone.utc) if iso_dt.tzinfo is None else iso_dt.astimezone(timezone.utc)
    except ValueError:
        pass

    raise ValueError(f"Invalid `since` value `{raw}`. Use e.g. `30d`, `2w`, or `YYYY-MM-DD`.")


def parse_event_datetime(date_str: str, time_str: str, tz_str: str) -> datetime:
    """Parses human-friendly date, time, and timezone strings into a timezone-aware datetime object."""
    tz_name = COMMON_TIMEZONES.get(tz_str.upper().strip(), tz_str.strip())
    try:
        tz = pytz.timezone(tz_name)
    except pytz.UnknownTimeZoneError:
        raise ValueError(
            f"Unknown timezone: `{tz_str}`. Use abbreviations like EST, CEST, or IANA names like Europe/Berlin.")

    try:
        dt_date = datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"Invalid date format: `{date_str}`. Please use YYYY-MM-DD.")

    time_str = time_str.strip().upper()
    dt_time = None
    for fmt in ("%H:%M", "%I:%M %p", "%I:%M%p", "%I %p", "%H:%M:%S"):
        try:
            dt_time = datetime.strptime(time_str, fmt).time()
            break
        except ValueError:
            continue

    if not dt_time:
        raise ValueError(
            f"Invalid time format: `{time_str}`. Please use HH:MM (e.g., 14:00) or 12-hour (e.g., 2:00 PM).")

    naive_dt = datetime.combine(dt_date, dt_time)
    return tz.localize(naive_dt)
