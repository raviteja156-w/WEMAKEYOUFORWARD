"""Dates as people in Australia read them (Sydney time). The database stores UTC."""
from datetime import date, datetime, time, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    ZONE = ZoneInfo("Australia/Sydney")
except Exception:                         # a server without a time zone database: standard time, never an hour early
    ZONE = timezone(timedelta(hours=10))


def parse(value):
    """Database text or datetime -> aware datetime, or None."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        out = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return out if out.tzinfo else out.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def label(value):
    """'24 Jan 2027', or '' when there is no date."""
    when = parse(value)
    if not when:
        return ""
    when = when.astimezone(ZONE)
    return f"{when.day} {when:%b %Y}"


def day(value):
    """'2027-01-24' for a date field, or ''."""
    when = parse(value)
    return when.astimezone(ZONE).date().isoformat() if when else ""


def end_of_day(iso_date):
    """'2027-01-24' -> the last second of that day in Sydney, as UTC text for the database."""
    when = datetime.combine(date.fromisoformat(iso_date), time(23, 59, 59), ZONE)
    return when.astimezone(timezone.utc).isoformat()


def month_start():
    now = datetime.now(ZONE)
    return datetime(now.year, now.month, 1, tzinfo=ZONE).astimezone(timezone.utc).isoformat()
