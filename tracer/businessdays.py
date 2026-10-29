"""Business-day arithmetic for SEC deadlines (REQ-10, REQ-11, REQ-14).

Business days exclude weekends and U.S. federal holidays (5 U.S.C. 6103), using
observed dates: a Saturday holiday is observed Friday, a Sunday holiday Monday.
Rules are coded here so the runtime has no holiday dependency; tests compare
them with the independent `holidays` library (AC-11).
"""
from datetime import date, timedelta
from functools import lru_cache


def nth_weekday(year, month, weekday, n):
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def last_weekday(year, month, weekday):
    last = date(year, month + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def observed(day):
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


@lru_cache(maxsize=None)
def federal_holidays(year):
    """Observed holiday dates falling in `year`, including next year's New Year's Day on Dec 31."""
    MON, THU = 0, 3
    days = {
        observed(date(year, 1, 1)), nth_weekday(year, 1, MON, 3), nth_weekday(year, 2, MON, 3),
        last_weekday(year, 5, MON), observed(date(year, 6, 19)), observed(date(year, 7, 4)),
        nth_weekday(year, 9, MON, 1), nth_weekday(year, 10, MON, 2), observed(date(year, 11, 11)),
        nth_weekday(year, 11, THU, 4), observed(date(year, 12, 25)), observed(date(year + 1, 1, 1)),
    }
    return frozenset(d for d in days if d.year == year)


def is_business_day(day):
    return day.weekday() < 5 and day not in federal_holidays(day.year)


def add_business_days(start, count):
    """The date `count` business days after `start`; the start day itself is not counted."""
    day = start
    while count:
        day += timedelta(days=1)
        count -= is_business_day(day)
    return day


def business_days_left(today, due):
    """Business days after `today` through `due` (contract Section 3.2.3)."""
    left, day = 0, today
    while day < due:
        day += timedelta(days=1)
        left += is_business_day(day)
    return left
