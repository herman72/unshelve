"""Durations, local times and dollars in the texts of the watcher (docs/learn/55).

``duration`` is a copy of the function of the page /stats (apps/web/src/lib/stats.ts), so a
message and the page write a time in the same way. ``dollars`` shows each decimal that is not
zero, so a message about the budget never shows $0.999999 as $1.00."""

import locale
import math
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st

from unshelve.watch.format import dollars, duration, local_time

HELSINKI = ZoneInfo("Europe/Helsinki")
# Locales whose names of the days and the months are not English. A computer has some of them,
# or none of them.
OTHER_LOCALES = ("fi_FI.UTF-8", "fi_FI.utf8", "de_DE.UTF-8", "de_DE.utf8", "fr_FR.UTF-8")


def _utc(text: str) -> float:
    """The epoch of a time in UTC: _utc("2026-11-24 00:05:00")."""
    return datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


# --- duration ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        # The examples of issue #154.
        (42, "42 s"),
        (95, "1 min 35 s"),
        (7500, "2 h 5 min"),
        (273600, "3 d 4 h"),
        (3600, "1 h"),
        (86400, "1 d"),
        (18000, "5 h"),
        # T1: the alert was open from 02:05:00 to 09:14:00.
        (25740, "7 h 9 min"),
    ],
)
def test_a_duration_has_the_two_largest_units(seconds: float, expected: str) -> None:
    assert duration(seconds) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        # Each value and its text come from a run of the function of the page in Node.
        (2.5, "3 s"),
        (0, "0 s"),
        (0.49, "0 s"),
        # The largest float below 0.5. In a float, 0.49999999999999994 + 0.5 is 1.0, so
        # math.floor(s + 0.5) gives 1. Math.round gives 0.
        (0.49999999999999994, "0 s"),
        (0.5, "1 s"),
        (1.5, "2 s"),
        (59, "59 s"),
        (59.49, "59 s"),
        (59.5, "1 min"),
        (60, "1 min"),
        (61, "1 min 1 s"),
        (3599, "59 min 59 s"),
        (3599.49, "59 min 59 s"),
        (3599.5, "1 h"),
        (3601, "1 h"),
        (3660, "1 h 1 min"),
        (86399, "23 h 59 min"),
        (86399.5, "1 d"),
        (90000, "1 d 1 h"),
    ],
)
def test_a_duration_rounds_and_changes_its_unit_as_the_page_does(
    seconds: float, expected: str
) -> None:
    # Math.round of JavaScript rounds a half up: 2.5 gives 3. The round of Python gives 2.
    assert duration(seconds) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        # Math.round(-0.5) is -0, and JavaScript writes it as "0". Math.round(-2.5) is -2.
        (-0.5, "0 s"),
        (-2.5, "-2 s"),
        (-5, "-5 s"),
        (-100, "-100 s"),
    ],
)
def test_a_negative_duration_is_written_as_the_page_writes_it(
    seconds: float, expected: str
) -> None:
    assert duration(seconds) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (1e9, "11574 d 1 h"),
        (1e12, "11574074 d 1 h"),
        (1e15, "11574074074 d 1 h"),
    ],
)
def test_a_very_long_duration_counts_days(seconds: float, expected: str) -> None:
    assert duration(seconds) == expected


@pytest.mark.parametrize("seconds", [math.nan, math.inf, -math.inf])
def test_a_duration_that_is_not_a_finite_number_raises(seconds: float) -> None:
    # The page writes "NaN d", "Infinity d" and "-Infinity s". A message must not.
    with pytest.raises((ValueError, OverflowError)):
        duration(seconds)


_UNITS = {"s": 1, "min": 60, "h": 3600, "d": 86400}
_SHAPE = re.compile(r"(-?\d+) (s|min|h|d)(?: (\d+) (s|min|h))?")


@given(st.integers(min_value=-(10**6), max_value=10**12))
def test_a_half_rounds_up_as_math_round(whole: int) -> None:
    assert duration(whole + 0.5) == duration(whole + 1)
    assert duration(whole + 0.49) == duration(whole)


@given(st.floats(min_value=0, max_value=1e12))
def test_the_two_units_hold_the_rounded_seconds_to_the_smaller_unit(seconds: float) -> None:
    # Math.round, for a value that is not negative: Decimal holds the exact value of the float.
    rounded = int(Decimal(seconds).to_integral_value(rounding=ROUND_HALF_UP))
    match = _SHAPE.fullmatch(duration(seconds))

    assert match is not None, duration(seconds)
    big, big_unit, small, small_unit = match.groups()
    total = int(big) * _UNITS[big_unit] + int(small or 0) * _UNITS[small_unit or "s"]
    # The second unit is the next smaller unit, and it is never 0: "1 h", not "1 h 0 min".
    if small is not None:
        assert list(_UNITS).index(small_unit) == list(_UNITS).index(big_unit) - 1
        assert 0 < int(small) * _UNITS[small_unit] < _UNITS[big_unit]
    # The text drops the units below the second unit, so it is at most one such unit less.
    drop = {"s": 1, "min": 1, "h": 60, "d": 3600}[big_unit]
    assert total <= rounded < total + drop


# --- local_time --------------------------------------------------------------------------


def test_a_time_on_the_local_day_of_now_is_the_time_only() -> None:
    # The success at Tue 09:12:20, and the check at 09:14:00 (T1).
    assert local_time(1795504340, now=1795504440, zone=HELSINKI) == "09:12"


def test_a_time_on_another_day_gets_the_day_and_the_date() -> None:
    # The reminder of T1 on Wed 25 Nov at 02:05 names the time of the message of Tue.
    assert local_time(1795478700, now=1795565100, zone=HELSINKI) == "Tue 24 Nov 02:05"


def test_a_time_on_a_later_day_gets_the_day_and_the_date() -> None:
    # Wed 25 Nov 00:00, seen from Tue 24 Nov 09:14.
    assert local_time(1795557600, now=1795504440, zone=HELSINKI) == "Wed 25 Nov 00:00"


def test_the_local_date_changes_at_local_midnight() -> None:
    # Helsinki is UTC+2 in winter. 21:59:59 UTC is 23:59:59 on 28 Mar, and 22:00:00 UTC
    # is 00:00 on 29 Mar. now is 23:00 local time on 28 Mar.
    now = _utc("2026-03-28 21:00:00")

    assert local_time(_utc("2026-03-28 21:59:59"), now=now, zone=HELSINKI) == "23:59"
    assert local_time(_utc("2026-03-28 22:00:00"), now=now, zone=HELSINKI) == "Sun 29 Mar 00:00"


def test_a_time_just_before_the_local_midnight_is_on_its_day() -> None:
    # The largest float below Wed 25 Nov 00:00 is less than one microsecond before it.
    # datetime rounds a time to the nearest microsecond, and that would put it on Wed.
    midnight = 1795557600.0
    just_before = math.nextafter(midnight, 0)

    assert local_time(just_before, now=midnight - 3600, zone=HELSINKI) == "23:59"
    assert local_time(midnight - 60, now=just_before, zone=HELSINKI) == "23:59"


def test_a_time_before_1970_keeps_its_second() -> None:
    # math.floor gives the second that holds the time. int() cuts toward 0, so -0.5 would be
    # 00:00 on Thu 1 Jan 1970, not 23:59:59 on Wed 31 Dec 1969.
    utc = ZoneInfo("UTC")

    assert local_time(-0.5, now=-0.5, zone=utc) == "23:59"
    assert local_time(-0.4, now=0.0, zone=utc) == "Wed 31 Dec 23:59"


@pytest.mark.parametrize(
    "at",
    [
        pytest.param(1795504440000.0, id="a time in milliseconds: the year 58867"),
        pytest.param(-1e12, id="before the year 1"),
        pytest.param(253402300799.0, id="31 Dec 9999 23:59:59 UTC: the year 10000 in Helsinki"),
        pytest.param(1e300, id="too large for the clock of the computer"),
    ],
)
def test_a_time_outside_the_years_1_to_9999_of_the_zone_raises(at: float) -> None:
    with pytest.raises((ValueError, OverflowError)):
        local_time(at, now=1795504440, zone=HELSINKI)


def test_the_day_is_the_local_day_not_the_day_in_utc() -> None:
    # Both times are on 23 Nov in UTC. In Helsinki, 21:50 UTC is Mon 23:50, and 22:10 UTC is
    # Tue 00:10.
    at, now = _utc("2026-11-23 21:50:00"), _utc("2026-11-23 22:10:00")

    assert local_time(at, now=now, zone=HELSINKI) == "Mon 23 Nov 23:50"
    assert local_time(at, now=now, zone=ZoneInfo("UTC")) == "21:50"


def test_the_time_is_in_the_zone_of_the_argument() -> None:
    # India is UTC+5:30 and has no summer time.
    at = _utc("2026-11-24 00:05:00")

    assert local_time(at, now=at, zone=ZoneInfo("Asia/Kolkata")) == "05:35"
    assert local_time(at, now=at, zone=HELSINKI) == "02:05"


def test_summer_time_starts_on_the_last_sunday_of_march() -> None:
    # At 01:00 UTC, the clocks in Helsinki go from 03:00 to 04:00. No time from 03:00 to 03:59
    # exists on that day.
    now = _utc("2026-03-29 10:00:00")

    assert local_time(_utc("2026-03-29 00:59:59"), now=now, zone=HELSINKI) == "02:59"
    assert local_time(_utc("2026-03-29 01:00:00"), now=now, zone=HELSINKI) == "04:00"


def test_summer_time_ends_on_the_last_sunday_of_october() -> None:
    # At 01:00 UTC, the clocks in Helsinki go from 04:00 back to 03:00. So each time from 03:00
    # to 03:59 comes twice on that day, one hour apart.
    now = _utc("2026-10-25 10:00:00")

    assert local_time(_utc("2026-10-25 00:59:59"), now=now, zone=HELSINKI) == "03:59"
    assert local_time(_utc("2026-10-25 01:00:00"), now=now, zone=HELSINKI) == "03:00"
    assert local_time(_utc("2026-10-25 00:30:00"), now=now, zone=HELSINKI) == "03:30"
    assert local_time(_utc("2026-10-25 01:30:00"), now=now, zone=HELSINKI) == "03:30"


def test_the_day_of_the_change_to_winter_time_is_one_local_day() -> None:
    # The day has 25 hours. Sun 25 Oct 00:30 (UTC+3) and 23:30 (UTC+2) are 86400 s apart, and
    # they are on one local date. Sat 24 Oct 23:59 (UTC+3) is on the day before.
    now = 1792963800

    assert local_time(1792877400, now=now, zone=HELSINKI) == "00:30"
    assert local_time(1792875540, now=now, zone=HELSINKI) == "Sat 24 Oct 23:59"


def test_the_last_hour_of_the_day_of_25_hours_is_on_that_day() -> None:
    # Sun 25 Oct 23:15 (UTC+2) is 24 h 15 min after the local midnight. A day of 86400 s from
    # the midnight would put it on the next day.
    now = _utc("2026-10-25 21:30:00")  # Sun 25 Oct 23:30

    assert local_time(_utc("2026-10-25 21:15:00"), now=now, zone=HELSINKI) == "23:15"


def test_the_day_of_23_hours_ends_at_its_local_midnight() -> None:
    # Sun 29 Mar has 23 hours: Mon 30 Mar 00:30 (UTC+3) is 23 h 30 min after the midnight of
    # Sun. A day of 86400 s from the midnight would put it on Sun.
    now = _utc("2026-03-29 20:30:00")  # Sun 29 Mar 23:30

    assert local_time(_utc("2026-03-29 21:30:00"), now=now, zone=HELSINKI) == "Mon 30 Mar 00:30"


# The times whose text depends on where the local day starts and ends in Helsinki:
# (at, now, the text).
DAY_EDGES = [
    # The local midnight in winter (UTC+2).
    (_utc("2026-03-28 21:59:59"), _utc("2026-03-28 21:00:00"), "23:59"),
    (_utc("2026-03-28 22:00:00"), _utc("2026-03-28 21:00:00"), "Sun 29 Mar 00:00"),
    # Wed 25 Nov 00:00, seen from Tue 24 Nov 09:14.
    (1795557600, 1795504440, "Wed 25 Nov 00:00"),
    # The day of 25 hours, and the day of 23 hours.
    (_utc("2026-10-25 21:15:00"), _utc("2026-10-25 21:30:00"), "23:15"),
    (_utc("2026-03-29 21:30:00"), _utc("2026-03-29 20:30:00"), "Mon 30 Mar 00:30"),
]
# Zones of a computer that are not the zone of the tests: UTC, as on the runner of CI, UTC+14,
# and UTC-10 with a summer time of UTC-9.
MACHINE_ZONES = ("UTC", "Pacific/Kiritimati", "America/Adak")


@pytest.fixture(params=MACHINE_ZONES)
def machine_zone(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The zone of the computer during the test. time.tzset reads the variable TZ again."""
    zone: str = request.param
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        yield zone
    finally:
        monkeypatch.undo()
        time.tzset()


def test_local_time_does_not_read_the_zone_of_the_computer(machine_zone: str) -> None:
    # A naive datetime, such as datetime.combine(day, time()).timestamp(), reads the zone of the
    # computer. The day of the text would then start at the midnight of that zone.
    tuesday_0914 = 1795504440  # 09:14 in Helsinki, 07:14 in UTC

    assert time.localtime(tuesday_0914).tm_hour != 9, machine_zone
    assert [local_time(at, now=now, zone=HELSINKI) for at, now, _ in DAY_EDGES] == [
        text for _, _, text in DAY_EDGES
    ]


def test_a_date_of_one_digit_has_no_zero() -> None:
    assert local_time(_utc("2026-11-05 07:00:00"), now=0, zone=HELSINKI) == "Thu 5 Nov 09:00"


def test_the_same_date_of_another_year_is_another_day() -> None:
    at = _utc("2025-11-24 00:05:00")

    assert local_time(at, now=1795478700, zone=HELSINKI) == "Mon 24 Nov 02:05"


ENGLISH_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
ENGLISH_MONTHS = [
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
]


def _names() -> tuple[list[str], list[str]]:
    """The name of each day (Mon 23 Nov to Sun 29 Nov) and of each month in local_time."""
    days = [local_time(_utc(f"2026-11-{23 + n} 10:00:00"), now=0, zone=HELSINKI) for n in range(7)]
    months = [
        local_time(_utc(f"2026-{m:02}-15 10:00:00"), now=0, zone=HELSINKI) for m in range(1, 13)
    ]
    return [day.split()[0] for day in days], [month.split()[2] for month in months]


def test_each_day_and_each_month_has_its_short_english_name() -> None:
    assert _names() == (ENGLISH_DAYS, ENGLISH_MONTHS)


@pytest.fixture
def other_locale() -> Iterator[str]:
    """The first locale of OTHER_LOCALES that the computer has, for the names of a time."""
    old = locale.setlocale(locale.LC_TIME)
    for name in OTHER_LOCALES:
        try:
            locale.setlocale(locale.LC_TIME, name)
        except locale.Error:
            continue
        try:
            yield name
        finally:
            locale.setlocale(locale.LC_TIME, old)
        return
    pytest.skip(f"the computer has none of the locales {OTHER_LOCALES}")


def test_the_names_are_english_also_in_another_locale(other_locale: str) -> None:
    # strftime gives the names of the locale: "%a %b" gives "ti marraskuuta" in fi_FI.UTF-8.
    tuesday = datetime(2026, 11, 24, tzinfo=UTC)

    assert f"{tuesday:%a %b}" != "Tue Nov", other_locale
    assert local_time(1795478700, now=1795565100, zone=HELSINKI) == "Tue 24 Nov 02:05"
    assert _names() == (ENGLISH_DAYS, ENGLISH_MONTHS)


# --- dollars -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        ("1.00", "$1.00"),
        ("1.002100", "$1.0021"),
        # The text of the budget in the rule table: "the daily budget of $1.00 is used".
        ("1", "$1.00"),
        ("1.1", "$1.10"),
        ("0", "$0.00"),
        ("0E-8", "$0.00"),
        ("-0", "$0.00"),
        ("0.01", "$0.01"),
        ("0.00027", "$0.00027"),
        ("1E+3", "$1,000.00"),
        ("1E-12", "$0.000000000001"),
    ],
)
def test_dollars_have_two_decimals_and_more_only_when_they_are_not_zero(
    amount: str, expected: str
) -> None:
    assert dollars(Decimal(amount)) == expected


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        # The text of the page /stats is in each comment. It comes from a run of its function
        # dollars in Node. The page rounds to cents, and below one cent it keeps two digits.
        ("0.999999", "$0.999999"),  # the page: $1.00, so a budget of $1.00 looks used
        ("0.995", "$0.995"),  # the page: $1.00
        ("0.994999", "$0.994999"),  # the page: $0.99
        ("1.005", "$1.005"),  # the page: $1.01
        ("0.009999", "$0.009999"),  # the page: $0.01
        ("0.005", "$0.005"),  # the page: $0.005
        ("0.000271", "$0.000271"),  # the page: $0.00027
    ],
)
def test_dollars_are_never_rounded_unlike_on_the_page(amount: str, expected: str) -> None:
    assert dollars(Decimal(amount)) == expected


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        # The same text as on the page, in each case.
        ("1234.5", "$1,234.50"),
        ("1000000", "$1,000,000.00"),
        ("-1.5", "-$1.50"),
    ],
)
def test_dollars_have_a_comma_for_each_thousand_and_a_sign_as_on_the_page(
    amount: str, expected: str
) -> None:
    assert dollars(Decimal(amount)) == expected


def test_dollars_keep_each_digit_of_a_long_amount() -> None:
    # 31 digits: more than the 28 digits of the default context of decimal.
    amount = Decimal("1234567890123456789012345678.901")

    assert dollars(amount) == "$1,234,567,890,123,456,789,012,345,678.901"


@pytest.mark.parametrize("amount", ["NaN", "sNaN", "Infinity", "-Infinity"])
def test_dollars_refuse_a_value_that_is_not_a_number(amount: str) -> None:
    with pytest.raises(ValueError, match="not an amount of money"):
        dollars(Decimal(amount))


@given(st.decimals(min_value=Decimal("-1e15"), max_value=Decimal("1e15"), allow_nan=False))
def test_dollars_hold_the_exact_amount(amount: Decimal) -> None:
    text = dollars(amount)
    sign, digits = ("-", text[2:]) if text.startswith("-$") else ("", text[1:])
    whole, part = digits.split(".")

    assert Decimal(whole.replace(",", "") + "." + part) == amount.copy_abs()
    assert (sign == "-") == (amount < 0)
    assert len(part) >= 2
    assert len(part) == 2 or not part.endswith("0")
    assert re.fullmatch(r"\d{1,3}(,\d{3})*", whole), text
