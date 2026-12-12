from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import re
from typing import Optional


_MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_WEEKDAYS = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_SLASH_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b")
_MONTH_DAY_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"\s+(\d{1,2})(?:st|nd|rd|th)?(?:\s*,?\s*(\d{4}))?\b",
    re.IGNORECASE,
)
_WEEKDAY_RE = re.compile(
    r"\b(monday|mon|tuesday|tues?|wednesday|wed|thursday|thurs?|friday|fri|saturday|sat|sunday|sun)\b",
    re.IGNORECASE,
)
_TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?\b", re.IGNORECASE)


def _extract_time(text: str) -> time:
    m = _TIME_RE.search(text)
    if not m:
        return time(0, 0, tzinfo=timezone.utc)
    hour = int(m.group(1))
    minute = int(m.group(2))
    ampm = (m.group(3) or "").lower()
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return time(hour, minute, tzinfo=timezone.utc)
    return time(0, 0, tzinfo=timezone.utc)


def parse_relative_timestamp(
    raw: Optional[str],
    *,
    reference_dt: Optional[datetime] = None,
) -> Optional[datetime]:
    """Parse LinkedIn relative/display date labels into a UTC datetime anchored to `reference_dt`."""
    if not raw:
        return None
    cleaned = " ".join(raw.split()).strip()
    if not cleaned:
        return None

    ref = reference_dt or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    ref_date = ref.date()
    parsed_time = _extract_time(cleaned)

    iso_m = _ISO_DATE_RE.search(cleaned)
    if iso_m:
        try:
            d = date(int(iso_m.group(1)), int(iso_m.group(2)), int(iso_m.group(3)))
            return datetime.combine(d, parsed_time)
        except ValueError:
            pass

    slash_m = _SLASH_DATE_RE.search(cleaned)
    if slash_m:
        try:
            month = int(slash_m.group(1))
            day = int(slash_m.group(2))
            yr = int(slash_m.group(3))
            if yr < 100:
                yr += 2000
            return datetime.combine(date(yr, month, day), parsed_time)
        except ValueError:
            pass

    md_m = _MONTH_DAY_RE.search(cleaned)
    if md_m:
        month = _MONTHS[md_m.group(1).lower()]
        day = int(md_m.group(2))
        explicit_year = md_m.group(3)
        if explicit_year:
            try:
                return datetime.combine(date(int(explicit_year), month, day), parsed_time)
            except ValueError:
                return None
        year = ref_date.year
        try:
            candidate = date(year, month, day)
        except ValueError:
            # Handle Feb 29 when rolling year if needed
            return None
        if candidate > ref_date:
            try:
                candidate = date(year - 1, month, day)
            except ValueError:
                return None
        return datetime.combine(candidate, parsed_time)

    lowered = cleaned.lower()
    if "yesterday" in lowered:
        return datetime.combine(ref_date - timedelta(days=1), parsed_time)
    if "today" in lowered:
        return datetime.combine(ref_date, parsed_time)

    wd_m = _WEEKDAY_RE.search(cleaned)
    if wd_m:
        target_wd = _WEEKDAYS[wd_m.group(1).lower()]
        delta = (ref_date.weekday() - target_wd) % 7
        return datetime.combine(ref_date - timedelta(days=delta), parsed_time)

    # Time-only stamp (e.g., "9:40 AM") means same day as capture reference
    if _TIME_RE.fullmatch(cleaned):
        return datetime.combine(ref_date, parsed_time)

    return None
