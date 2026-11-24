"""Durations, local times and dollars in the texts of the watcher (docs/learn/55).

A message and the page /stats write a duration in the same way: ``duration`` is a copy of the
function of the page (apps/web/src/lib/stats.ts). Each function gets the time as an argument.
"""

import math
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

# The short names in English. strftime gives the names in the language of the locale.
_DAYS: Final = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS: Final = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def duration(seconds: float) -> str:
    """'42 s', '1 min 35 s', '2 h 5 min' or '3 d 4 h': the two largest units, as the page
    /stats writes them. The seconds are rounded as Math.round of JavaScript does it: a half goes
    up, so 2.5 gives '3 s' and -2.5 gives '-2 s'. The round of Python gives 2 for 2.5.

    A value that is not a finite number raises ValueError or OverflowError. The page writes
    'NaN d', 'Infinity d' or '-Infinity s' for it, and a message must not.
    """
    # Not math.floor(seconds + 0.5): the sum is a float, and 0.49999999999999994 + 0.5 is 1.0.
    # seconds - whole is exact, except from -0.5 to 0, where it is more than 0.5 anyway.
    whole = math.floor(seconds)
    s = whole + 1 if seconds - whole >= 0.5 else whole
    if s < 60:
        return f"{s} s"
    m, h, d = s // 60, s // 3600, s // 86400
    if s < 3600:
        return f"{m} min {s % 60} s" if s % 60 else f"{m} min"
    if s < 86400:
        return f"{h} h {m % 60} min" if m % 60 else f"{h} h"
    return f"{d} d {h % 24} h" if h % 24 else f"{d} d"


def local_time(at: float, *, now: float, zone: "ZoneInfo") -> str:
    """'09:12' if ``at`` is on the local date of ``now`` in ``zone``, else 'Tue 24 Nov 02:05'.

    Both times are seconds since 1970. The local date comes from ``zone``, so a day can have 23
    or 25 hours. A time outside the years 1 to 9999 in ``zone`` raises ValueError or
    OverflowError, as datetime does.
    """
    # The whole second: datetime rounds to the nearest microsecond, and a time just before the
    # local midnight would get the next date.
    moment = datetime.fromtimestamp(math.floor(at), zone)
    if moment.date() == datetime.fromtimestamp(math.floor(now), zone).date():
        return f"{moment:%H:%M}"
    day, month = _DAYS[moment.weekday()], _MONTHS[moment.month - 1]
    return f"{day} {moment.day} {month} {moment:%H:%M}"


def dollars(amount: Decimal) -> str:
    """'$1.00', with more decimals only when they are not zero: '$1.0021'.

    The page /stats rounds to cents, so it shows $0.999999 as '$1.00'. A message about the
    budget must not: the budget is used only from $1.00. Like the page, the text has a comma for
    each thousand and a sign before the "$": '-$1,234.50'. A value that is not a number, such as
    NaN, raises ValueError.
    """
    if not amount.is_finite():
        msg = f"not an amount of money: {amount}"
        raise ValueError(msg)
    # copy_abs and the format "f" keep each digit: abs() would round to 28 digits.
    whole, _, part = f"{amount.copy_abs():,f}".partition(".")
    sign = "-" if amount < 0 else ""
    return f"{sign}${whole}.{part.rstrip('0').ljust(2, '0')}"
