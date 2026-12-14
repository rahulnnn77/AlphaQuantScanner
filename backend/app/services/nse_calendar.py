"""
NSE cash-market trading calendar, shared by the live signal scanner and the nightly data refresh.

Add each year's official list (NSE circular "Trading holidays for the calendar year", usually published in
mid-December) to NSE_HOLIDAYS. Weekdays the data refresh has confirmed as closed (NSE published no
bhavcopy for them but did for a later day) are recorded in the bundle's meta.json as "known_holidays"
and passed in as `extra`, so a holiday missing from this list costs at most one paused alert day.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Iterable, List, Optional, Set

IST = timezone(timedelta(hours=5, minutes=30))

# Weekday trading holidays (NSE circular NSE/FAOP/71777 for 2026)
NSE_HOLIDAYS: Set[str] = {
    "2026-01-26", "2026-03-03", "2026-03-26", "2026-03-31", "2026-04-03", "2026-04-14", "2026-05-01",
    "2026-05-28", "2026-06-26", "2026-09-14", "2026-10-02", "2026-10-20", "2026-11-10", "2026-11-24",
    "2026-12-25",
}
HOLIDAY_YEARS = {int(d[:4]) for d in NSE_HOLIDAYS}

MARKET_OPEN_MIN = 9 * 60 + 15
# NSE usually publishes the day's equity bhavcopy between 17:30 and 19:00 IST
BHAVCOPY_READY_MIN = 18 * 60 + 30


def is_session(d: date, extra: Optional[Iterable[str]] = None) -> bool:
    iso = d.isoformat()
    return d.weekday() < 5 and iso not in NSE_HOLIDAYS and not (extra and iso in extra)


def sessions_between(after: date, upto: date, extra: Optional[Iterable[str]] = None) -> List[date]:
    """Trading sessions strictly after `after` and up to and including `upto`."""
    extra = set(extra or ())
    out, d = [], after + timedelta(days=1)
    while d <= upto:
        if is_session(d, extra):
            out.append(d)
        d += timedelta(days=1)
    return out


def live_session_date(now_ist: datetime, extra: Optional[Iterable[str]] = None) -> date:
    """The session live quotes belong to: today once the market has opened, else the last session."""
    d = now_ist.date()
    if not is_session(d, extra) or (now_ist.hour * 60 + now_ist.minute) < MARKET_OPEN_MIN:
        d -= timedelta(days=1)
        while not is_session(d, extra):
            d -= timedelta(days=1)
    return d


def last_published_session(now_ist: datetime, extra: Optional[Iterable[str]] = None) -> date:
    """The latest session whose end-of-day bhavcopy should already be out."""
    d = now_ist.date()
    if not is_session(d, extra) or (now_ist.hour * 60 + now_ist.minute) < BHAVCOPY_READY_MIN:
        d -= timedelta(days=1)
        while not is_session(d, extra):
            d -= timedelta(days=1)
    return d


def year_has_holiday_list(year: int) -> bool:
    return year in HOLIDAY_YEARS
