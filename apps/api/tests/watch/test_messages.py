"""The three forms of a message, and the results of a rule that fill them (docs/learn/55)."""

import dataclasses
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st

from unshelve.watch.limits import MESSAGE_CHARS
from unshelve.watch.messages import (
    FINE_AGAIN,
    NEEDS_A_LOOK,
    PREFIXES,
    REMINDER,
    fine_again,
    needs_a_look,
    reminder,
)
from unshelve.watch.results import Clear, Finding, Result, Unknown

HELSINKI = ZoneInfo("Europe/Helsinki")

# The texts of T1, a revoked key (docs/learn/55). The times are in Europe/Helsinki.
PROBLEM = "the Claude API refuses the key (401 authentication_error)"
DETAIL = "1 enrich_item job waits. Its next try is at 02:05."
FIX = (
    "put a working ANTHROPIC_API_KEY into .env, run docker compose up -d --wait, "
    "then run docker compose exec worker unshelve llm check"
)
CLAUSE = "the Claude API answers again"
PROOF = "a call at 09:12 worked"
AFTER = "1 item was saved without a card. Open it in the web app, and press Process again."
OPENED_AT = 1795478700.0  # Tue 24 Nov 02:05:00
FINE_AT = 1795504440.0  # Tue 24 Nov 09:14:00
REMIND_AT = 1795565100.0  # Wed 25 Nov 02:05:00, 24 h after the delivery of the message

# The two messages of T1, character for character.
N = (
    "Unshelve needs a look: the Claude API refuses the key (401 authentication_error).\n"
    "1 enrich_item job waits. Its next try is at 02:05.\n"
    "Fix: put a working ANTHROPIC_API_KEY into .env, run docker compose up -d --wait, "
    "then run docker compose exec worker unshelve llm check."
)
F = (
    "Unshelve is fine again: the Claude API answers again (a call at 09:12 worked). "
    "The alert was open for 7 h 9 min.\n"
    "1 item was saved without a card. Open it in the web app, and press Process again."
)


def test_a_reminder_has_at_most_3500_utf_16_code_units() -> None:
    # Telegram takes 4096 characters. Only the reminder is cut: it lists each open alert, and
    # each other form holds one alert or one notice.
    assert MESSAGE_CHARS == 3500


def _utf16(text: str) -> int:
    """The length of ``text`` in UTF-16 code units: an emoji counts 2."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def test_each_form_starts_with_its_prefix() -> None:
    # A person sees the kind of a message in its first words.
    assert (NEEDS_A_LOOK, FINE_AGAIN, REMINDER) == (
        "Unshelve needs a look: ",
        "Unshelve is fine again: ",
        "Unshelve reminder: ",
    )
    assert PREFIXES == (NEEDS_A_LOOK, FINE_AGAIN, REMINDER)
    assert needs_a_look("p", [], "f").startswith(NEEDS_A_LOOK)
    assert fine_again("c", "", open_for=0, after=[]).startswith(FINE_AGAIN)
    assert reminder([(0, "p", "f")], now=0, zone=HELSINKI).startswith(REMINDER)


# --- needs a look ------------------------------------------------------------------------


def test_needs_a_look_of_t1() -> None:
    assert needs_a_look(PROBLEM, [DETAIL], FIX) == N


def test_needs_a_look_with_no_details_has_two_lines() -> None:
    assert needs_a_look(
        "the web app takes no connection on port 3000", [], "run docker compose ps"
    ) == (
        "Unshelve needs a look: the web app takes no connection on port 3000.\n"
        "Fix: run docker compose ps."
    )


def test_needs_a_look_puts_each_detail_on_a_line_in_order() -> None:
    details = ("3 jobs wait for the next day.", "Nothing is lost.")

    assert needs_a_look("the daily budget is used", details, "raise the budget") == (
        "Unshelve needs a look: the daily budget is used.\n"
        "3 jobs wait for the next day.\n"
        "Nothing is lost.\n"
        "Fix: raise the budget."
    )


# --- fine again --------------------------------------------------------------------------


def test_fine_again_of_t1() -> None:
    # The alert opened at 02:05:00 and closed at 09:14:00.
    assert fine_again(CLAUSE, PROOF, open_for=FINE_AT - OPENED_AT, after=[AFTER]) == F


def test_fine_again_with_no_proof_has_no_brackets() -> None:
    assert fine_again("the web app takes connections again", "", open_for=120, after=[]) == (
        "Unshelve is fine again: the web app takes connections again. The alert was open for 2 min."
    )


def test_fine_again_puts_each_after_line_on_a_line_in_order() -> None:
    after = ("1 item was saved without a card.", "The jobs that waited try again within 60 min.")

    assert fine_again("Voyage makes vectors again", "", open_for=60, after=after) == (
        "Unshelve is fine again: Voyage makes vectors again. The alert was open for 1 min.\n"
        "1 item was saved without a card.\n"
        "The jobs that waited try again within 60 min."
    )


@pytest.mark.parametrize(
    ("open_for", "expected"),
    [
        (0, "0 s"),
        (2.5, "3 s"),
        (1e9, "11574 d 1 h"),
        # A clock that went back gives no negative time.
        (-0.5, "0 s"),
        (-3480, "0 s"),
    ],
)
def test_fine_again_says_how_long_the_alert_was_open(open_for: float, expected: str) -> None:
    text = fine_again("c", "p", open_for=open_for, after=[])

    assert text == f"Unshelve is fine again: c (p). The alert was open for {expected}."


# --- the reminder ------------------------------------------------------------------------


def test_the_reminder_of_t1() -> None:
    # Nobody fixed the key, so the reminder goes out 24 h after the delivery of the message.
    assert reminder([(OPENED_AT, PROBLEM, FIX)], now=REMIND_AT, zone=HELSINKI) == (
        "Unshelve reminder: 1 alert still open.\n"
        f"- Open since Tue 24 Nov 02:05 (1 d): {PROBLEM}. Fix: {FIX}."
    )


def test_the_reminder_lists_the_alerts_in_the_order_of_their_opening() -> None:
    now = 1795504440.0  # Tue 24 Nov 09:14:00
    lines = [
        (1795500120.0, "the web app takes no connection on port 3000", "run docker compose ps"),
        (1795478700.0, "the worker gave no sign of life for 5 min", "run docker compose restart"),
    ]

    assert reminder(lines, now=now, zone=HELSINKI) == (
        "Unshelve reminder: 2 alerts still open.\n"
        "- Open since 02:05 (7 h 9 min): the worker gave no sign of life for 5 min. "
        "Fix: run docker compose restart.\n"
        "- Open since 08:02 (1 h 12 min): the web app takes no connection on port 3000. "
        "Fix: run docker compose ps."
    )


def test_a_reminder_of_no_alert_says_0_alerts() -> None:
    assert reminder([], now=FINE_AT, zone=HELSINKI) == "Unshelve reminder: 0 alerts still open."


def test_an_alert_that_opened_after_now_is_open_for_0_s() -> None:
    # A clock that went back gives no negative time.
    text = reminder([(1795504500.0, "p", "f")], now=1795504440.0, zone=HELSINKI)

    assert text == "Unshelve reminder: 1 alert still open.\n- Open since 09:15 (0 s): p. Fix: f."


def _padded(at: float, size: int) -> tuple[float, str, str]:
    """An alert whose line in the reminder at FINE_AT has ``size`` characters."""
    short = reminder([(at, "", "f")], now=FINE_AT, zone=HELSINKI).split("\n")[1]
    return (at, "x" * (size - len(short)), "f")


def _two_alerts(total: int) -> list[tuple[float, str, str]]:
    """Two alerts whose reminder at FINE_AT has ``total`` characters when it is not cut."""
    first = (OPENED_AT, "the first alert", "f")
    head = "Unshelve reminder: 2 alerts still open.\n"
    size = total - len(head) - len(reminder([first], now=FINE_AT, zone=HELSINKI).split("\n")[1])
    return [first, _padded(OPENED_AT + 60, size - 1)]


@pytest.mark.parametrize("total", [MESSAGE_CHARS - 1, MESSAGE_CHARS])
def test_a_reminder_of_up_to_message_chars_is_whole(total: int) -> None:
    text = reminder(_two_alerts(total), now=FINE_AT, zone=HELSINKI)

    assert len(text) == total
    assert text.count("\n- Open since ") == 2


def test_a_reminder_of_one_character_more_loses_its_last_alert() -> None:
    # The last alert is dropped, and one line says how many were dropped.
    text = reminder(_two_alerts(MESSAGE_CHARS + 1), now=FINE_AT, zone=HELSINKI)

    assert text == (
        "Unshelve reminder: 2 alerts still open.\n"
        "- Open since 02:05 (7 h 9 min): the first alert. Fix: f.\n"
        "1 more alert is open."
    )


@pytest.mark.parametrize(
    ("count", "more"), [(7, "2 more alerts are open."), (10, "5 more alerts are open.")]
)
def test_a_long_reminder_keeps_the_first_alerts_that_fit(count: int, more: str) -> None:
    # Alerts of 600 characters each. Five fit, with the line about the others.
    lines = [_padded(OPENED_AT + 60 * n, 600) for n in range(count)]

    text = reminder(lines, now=FINE_AT, zone=HELSINKI)

    whole = reminder(lines[:5], now=FINE_AT, zone=HELSINKI).split("\n")[1:]
    assert text.split("\n") == [f"Unshelve reminder: {count} alerts still open.", *whole, more]
    assert len(text) <= MESSAGE_CHARS
    # One more alert of 600 characters, on a line of its own, does not fit.
    assert len(text) + 1 + 600 > MESSAGE_CHARS


def test_a_reminder_counts_an_emoji_as_two_utf_16_code_units() -> None:
    # An emoji is outside the first 65,536 characters, so UTF-16 needs two code units for it.
    # Counted in characters, this reminder keeps 13 alerts: 3402 characters, but 6002 UTF-16
    # code units. Each line of an alert has 456 code units.
    lines = [(OPENED_AT + 60 * n, "backup failed: " + "\U0001f600" * 200, "f") for n in range(17)]

    text = reminder(lines, now=FINE_AT, zone=HELSINKI)

    head, *kept, more = text.split("\n")
    assert head == "Unshelve reminder: 17 alerts still open."
    assert [_utf16(line) for line in kept] == [456] * 7
    assert more == "10 more alerts are open."
    assert _utf16(text) <= MESSAGE_CHARS < _utf16(text) + 1 + 456


def test_a_reminder_with_an_alert_longer_than_a_message_keeps_only_the_count() -> None:
    lines = [_padded(OPENED_AT, MESSAGE_CHARS)]

    assert reminder(lines, now=FINE_AT, zone=HELSINKI) == (
        "Unshelve reminder: 1 alert still open.\n1 more alert is open."
    )


# The texts of one alert: a few characters of any kind, then up to 880 "x". A reminder with one
# such alert is never cut. About half of the reminders with up to 20 alerts are cut.
_TEXTS = st.tuples(
    st.text(st.characters(exclude_characters="\n"), max_size=20), st.integers(0, 880)
).map(lambda parts: parts[0] + "x" * parts[1])


@given(
    st.lists(
        st.tuples(st.floats(min_value=0, max_value=1e9), _TEXTS, _TEXTS), min_size=1, max_size=20
    )
)
def test_a_reminder_is_never_longer_than_a_message(lines: list[tuple[float, str, str]]) -> None:
    now = 1e9
    head, *shown = reminder(lines, now=now, zone=HELSINKI).split("\n")
    # The line of each alert, in the order of its opening, from a reminder of the alert alone.
    whole = [
        reminder([line], now=now, zone=HELSINKI).split("\n")[1]
        for line in sorted(lines, key=lambda line: line[0])
    ]

    assert _utf16("\n".join([head, *shown])) <= MESSAGE_CHARS
    if _utf16("\n".join([head, *whole])) <= MESSAGE_CHARS:
        assert shown == whole
    else:
        *kept, more = shown
        dropped = len(whole) - len(kept)
        assert kept == whole[: len(kept)]
        assert more == _more(dropped)
        # The reminder keeps as many alerts as fit: one more does not fit.
        bigger = [head, *whole[: len(kept) + 1], *([_more(dropped - 1)] if dropped > 1 else [])]
        assert _utf16("\n".join(bigger)) > MESSAGE_CHARS


def _more(dropped: int) -> str:
    return "1 more alert is open." if dropped == 1 else f"{dropped} more alerts are open."


# --- The results of a rule ---------------------------------------------------------------


def test_a_finding_and_a_clear_fill_the_two_forms_of_t1() -> None:
    finding = Finding("model.refused", PROBLEM, FIX, details=(DETAIL,), after=(AFTER,))
    clear = Clear("model.refused", CLAUSE, PROOF)

    assert needs_a_look(finding.problem, finding.details, finding.fix) == N
    assert (
        fine_again(clear.clause, clear.proof, open_for=FINE_AT - OPENED_AT, after=finding.after)
        == F
    )


def test_each_field_of_a_result_and_its_default() -> None:
    order = {
        kind.__name__: {field.name: field.default for field in dataclasses.fields(kind)}
        for kind in (Finding, Clear, Unknown)
    }

    assert order == {
        "Finding": {
            "key": dataclasses.MISSING,
            "problem": dataclasses.MISSING,
            "fix": dataclasses.MISSING,
            "details": (),
            "after": (),
            "facts": (),
        },
        "Clear": {"key": dataclasses.MISSING, "clause": dataclasses.MISSING, "proof": ""},
        "Unknown": {"key": dataclasses.MISSING, "why": dataclasses.MISSING},
    }
    assert [field.name for field in dataclasses.fields(Finding)] == [
        "key",
        "problem",
        "fix",
        "details",
        "after",
        "facts",
    ]


def test_two_results_with_the_same_fields_are_equal() -> None:
    # A result is a value: a test of a rule compares it with == Finding(...).
    finding = Finding("model.refused", PROBLEM, FIX, details=(DETAIL,))
    same = Finding("model.refused", PROBLEM, FIX, details=(DETAIL,))

    assert finding == same
    assert hash(finding) == hash(same)
    assert finding != Finding("model.refused", PROBLEM, FIX)
    assert Clear("model.refused", CLAUSE, PROOF) == Clear("model.refused", CLAUSE, PROOF)
    assert Clear("model.refused", CLAUSE) != Clear("model.refused", CLAUSE, PROOF)
    assert Unknown("web.down", "the database is down") == Unknown(
        "web.down", "the database is down"
    )


def test_a_result_is_a_finding_a_clear_or_an_unknown() -> None:
    assert Result.__value__ == Finding | Clear | Unknown


def test_a_finding_keeps_the_totals_of_a_notice() -> None:
    finding = Finding(
        "dead.new", "3 jobs failed for good", "open the page /stats", facts=(("publish_feed", 5),)
    )

    assert finding.facts == (("publish_feed", 5),)
