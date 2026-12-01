"""The state machine of an alert: two findings open it, two clears close it, an unknown changes
nothing, and a wake check resets the rows and sends nothing (docs/learn/55, part 5).

The times are in Europe/Helsinki. Most examples follow T6 of the spec: the worker hangs after its
last mark at 09:00:00 on Tue 24 Nov 2026, and a restart at 09:20 makes it mark again.
"""

import math
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from unshelve.watch.decide import (
    Delivery,
    Outcome,
    Outgoing,
    PingVerdict,
    advance,
    check,
    finish,
    is_wake,
    ping_verdict,
    prepare,
    record,
    restarted,
)
from unshelve.watch.hide import Secrets
from unshelve.watch.limits import (
    CHECK_EVERY,
    CLOSE_AFTER,
    DEAD_EVERY,
    OPEN_AFTER,
    REMIND_EVERY,
    TELL_WITHIN,
    WAKE_AFTER,
)
from unshelve.watch.messages import FINE_AGAIN, NEEDS_A_LOOK, REMINDER
from unshelve.watch.observations import (
    BackupVerdict,
    Budget,
    DatabaseView,
    DeadJobs,
    Liveness,
    Observation,
    Queue,
    Refusals,
)
from unshelve.watch.results import Clear, Finding, Result, Unknown
from unshelve.watch.rules import evaluate, remember
from unshelve.watch.state import (
    Alert,
    Kind,
    Memory,
    Message,
    Notice,
    Phase,
    WatchState,
    dumps,
    load,
    loads,
    save,
)

HELSINKI = ZoneInfo("Europe/Helsinki")
AUDIENCE = "telegram:111111111:42"

# Tue 24 Nov 2026 in Europe/Helsinki (UTC+2).
T0904 = 1795503840.0
T0905 = 1795503900.0
T0906 = 1795503960.0
T0921 = 1795504860.0
T0922 = 1795504920.0

KEY = "worker.silent"
FIX = (
    "run docker compose restart worker; if it stops again, "
    "run docker compose logs --tail 100 worker"
)
CLAUSE = "the worker gives signs of life again"

# T1: the Claude API refuses the key from Tue 02:05 to 09:14.
T0204 = 1795478640.0
T0205 = 1795478700.0
T0913 = 1795504380.0
T0914 = 1795504440.0
MODEL = "model.refused"
MODEL_FOUND = Finding(
    key=MODEL,
    problem="the Claude API refuses the key (401 authentication_error)",
    fix="put a working ANTHROPIC_API_KEY into .env, run docker compose up -d --wait, "
    "then run docker compose exec worker unshelve llm check",
    details=("1 enrich_item job waits. Its next try is at 02:05.",),
    after=("The jobs that waited try again within 60 min.",),
)
MODEL_CLEAR = Clear(
    key=MODEL, clause="the Claude API answers again", proof="a call at 09:12 worked"
)
# The alert of T1 after the finding at 02:04. It holds older texts: the alert takes each text of
# the second finding.
MODEL_PENDING = Alert(phase=Phase.PENDING, seen=1, problem=MODEL_FOUND.problem, fix=MODEL_FOUND.fix)
# The "needs a look" of T1 at 02:05, character for character.
N_T1 = (
    "Unshelve needs a look: the Claude API refuses the key (401 authentication_error).\n"
    "1 enrich_item job waits. Its next try is at 02:05.\n"
    "Fix: put a working ANTHROPIC_API_KEY into .env, run docker compose up -d --wait, "
    "then run docker compose exec worker unshelve llm check."
)


def _found(minutes: int) -> Finding:
    """The finding of the worker after ``minutes`` with no sign of life."""
    return Finding(key=KEY, problem=f"the worker gave no sign of life for {minutes} min", fix=FIX)


def _clear(proof: str) -> Clear:
    return Clear(key=KEY, clause=CLAUSE, proof=proof)


UNKNOWN = Unknown(key=KEY, why="the liveness file of the worker cannot be read")

# The "needs a look" of 09:05 and of 09:06, and the "fine again" of 09:22, character for
# character.
N_0905 = (
    "Unshelve needs a look: the worker gave no sign of life for 5 min.\n"
    "Fix: run docker compose restart worker; if it stops again, "
    "run docker compose logs --tail 100 worker."
)
N_0906 = N_0905.replace("for 5 min", "for 6 min")
F_0922 = (
    "Unshelve is fine again: the worker gives signs of life again (a mark at 09:21). "
    "The alert was open for 17 min."
)

# The alert in each phase.
PENDING = Alert(phase=Phase.PENDING, seen=1, problem=_found(4).problem, fix=FIX)
OPEN = Alert(phase=Phase.OPEN, opened_at=T0905, problem=_found(5).problem, fix=FIX)
DELIVERED = OPEN.model_copy(update={"delivered_at": T0905, "told": True})
CLOSING = DELIVERED.model_copy(update={"phase": Phase.CLOSING, "clear": 1})
CLOSED = DELIVERED.model_copy(update={"phase": Phase.CLOSED})

# The messages that wait.
NEEDS = Message(id=1, kind=Kind.NEEDS_A_LOOK, key=KEY, text=N_0905, created_at=T0905)
FINE = Message(id=2, kind=Kind.FINE_AGAIN, key=KEY, text=F_0922, created_at=T0922)
# A message of another alert. A step of the worker never changes it.
OTHER = Message(
    id=3,
    kind=Kind.NEEDS_A_LOOK,
    key="web.down",
    text="Unshelve needs a look: the web app takes no connection on port 3000.\n"
    "Fix: run docker compose ps.",
    created_at=T0904,
)


def _state(
    alerts: dict[str, Alert], outbox: tuple[Message, ...] = (), next_id: int = 4, at: float = T0904
) -> WatchState:
    """A state after a normal check at ``at`` with a loop body of 0.4 s."""
    return WatchState(
        audience=AUDIENCE,
        last_check_at=at,
        last_done_at=at + 0.4,
        last_normal_at=at,
        woke_at=1795449600.0,  # Mon 23 Nov 18:00
        memory=Memory(awake_since=1795449600.0),
        alerts=alerts,
        outbox=outbox,
        next_id=next_id,
    )


def _checked(
    state: WatchState,
    now: float,
    alerts: dict[str, Alert],
    outbox: tuple[Message, ...],
    next_id: int,
) -> WatchState:
    """``state`` after a normal check at ``now``, with these alerts, outbox and next id."""
    return state.model_copy(
        update={
            "alerts": alerts,
            "outbox": outbox,
            "next_id": next_id,
            "last_check_at": now,
            "last_normal_at": now,
        }
    )


def _advance(state: WatchState, results: dict[str, Result], now: float) -> Outcome:
    return advance(state, results, now=now, zone=HELSINKI, wake=False)


def _sent(outcome: Outcome) -> list[tuple[int, Kind, str | None]]:
    return [(message.id, message.kind, message.key) for message in outcome.send]


def test_two_findings_open_an_alert_and_two_clears_close_it() -> None:
    assert OPEN_AFTER == 2
    assert CLOSE_AFTER == 2


@pytest.mark.parametrize(
    ("open_after", "close_after", "timeline"),
    [
        pytest.param(
            3,
            2,
            [
                (Phase.PENDING, 1, 0, ()),
                (Phase.PENDING, 2, 0, ()),
                (Phase.OPEN, 0, 0, (Kind.NEEDS_A_LOOK,)),
                (Phase.CLOSING, 0, 1, ()),
                (Phase.CLOSED, 0, 0, (Kind.FINE_AGAIN,)),
                (Phase.CLOSED, 1, 0, (Kind.FINE_AGAIN,)),
                (Phase.CLOSED, 2, 0, (Kind.FINE_AGAIN,)),
                (Phase.OPEN, 0, 0, ()),
            ],
            id="open after 3",
        ),
        pytest.param(
            2,
            3,
            [
                (Phase.PENDING, 1, 0, ()),
                (Phase.OPEN, 0, 0, (Kind.NEEDS_A_LOOK,)),
                (Phase.CLOSING, 0, 1, ()),
                (Phase.CLOSING, 0, 2, ()),
                (Phase.CLOSED, 0, 0, (Kind.FINE_AGAIN,)),
                (Phase.CLOSED, 1, 0, (Kind.FINE_AGAIN,)),
                (Phase.OPEN, 0, 0, ()),
            ],
            id="close after 3",
        ),
    ],
)
def test_the_findings_count_to_open_after_and_the_clears_to_close_after(
    monkeypatch: pytest.MonkeyPatch,
    open_after: int,
    close_after: int,
    timeline: list[tuple[Phase, int, int, tuple[Kind, ...]]],
) -> None:
    # Each row has its own limit. With one limit at 3, the other row still counts to 2. The
    # "needs a look" goes out, and each send of "fine again" fails, so the alert opens again.
    monkeypatch.setattr("unshelve.watch.decide.OPEN_AFTER", open_after)
    monkeypatch.setattr("unshelve.watch.decide.CLOSE_AFTER", close_after)
    results: list[Result] = [
        *[_found(5)] * open_after,
        *[_clear("a mark at 09:21")] * close_after,
        *[_found(6)] * open_after,
    ]
    state = _state({}, at=T0904 - 60)
    steps: list[tuple[Phase, int, int, tuple[Kind, ...]]] = []

    for index, result in enumerate(results):
        now = T0904 + 60 * index
        outcome = _advance(state, {KEY: result}, now)
        state = outcome.state
        for message in outcome.send:
            delivery = Delivery.SENT if message.kind is Kind.NEEDS_A_LOOK else Delivery.FAILED
            state = record(state, message.id, delivery, now=now + 0.2, zone=HELSINKI)
        alert = outcome.state.alerts[KEY]
        steps.append((alert.phase, alert.seen, alert.clear, tuple(m.kind for m in outcome.send)))

    assert steps == timeline


# --- D1: each cell of the table of the alert transitions ---------------------------------


def test_a_first_finding_makes_a_pending_alert_with_seen_1_and_its_texts() -> None:
    state = _state({}, (OTHER,))

    outcome = _advance(state, {KEY: _found(4)}, T0904 + 60)

    assert outcome.state == _checked(state, T0904 + 60, {KEY: PENDING}, (OTHER,), 4)
    assert outcome.state.alerts[KEY].phase is Phase.PENDING
    assert outcome.changes == ("worker.silent: none -> pending",)
    assert _sent(outcome) == [(3, Kind.NEEDS_A_LOOK, "web.down")]


def test_a_first_finding_keeps_each_text_of_the_finding() -> None:
    outcome = _advance(_state({}), {MODEL: MODEL_FOUND}, T0204)

    assert outcome.state.alerts[MODEL] == Alert(
        phase=Phase.PENDING,
        seen=1,
        problem=MODEL_FOUND.problem,
        fix=MODEL_FOUND.fix,
        details=MODEL_FOUND.details,
        after=MODEL_FOUND.after,
    )


def test_the_second_finding_opens_the_alert_with_the_newest_texts_and_enqueues_needs_a_look() -> (
    None
):
    state = _state({KEY: PENDING}, (OTHER,))

    outcome = _advance(state, {KEY: _found(5)}, T0905)

    opened = Alert(phase=Phase.OPEN, opened_at=T0905, problem=_found(5).problem, fix=FIX)
    needs = Message(id=4, kind=Kind.NEEDS_A_LOOK, key=KEY, text=N_0905, created_at=T0905)
    assert outcome.state == _checked(state, T0905, {KEY: opened}, (OTHER, needs), 5)
    assert outcome.changes == ("worker.silent: pending -> open",)
    assert outcome.send == (
        Outgoing(id=3, kind=Kind.NEEDS_A_LOOK, key="web.down", text=OTHER.text),
        Outgoing(id=4, kind=Kind.NEEDS_A_LOOK, key=KEY, text=N_0905),
    )


def test_the_second_finding_opens_the_alert_with_its_details_and_after_lines() -> None:
    # T1: the details go into the "needs a look", and the after lines wait for "fine again".
    state = _state({MODEL: MODEL_PENDING}, (OTHER,), at=T0204)

    outcome = _advance(state, {MODEL: MODEL_FOUND}, T0205)

    opened = Alert(
        phase=Phase.OPEN,
        opened_at=T0205,
        problem=MODEL_FOUND.problem,
        fix=MODEL_FOUND.fix,
        details=MODEL_FOUND.details,
        after=MODEL_FOUND.after,
    )
    needs = Message(id=4, kind=Kind.NEEDS_A_LOOK, key=MODEL, text=N_T1, created_at=T0205)
    assert outcome.state == _checked(state, T0205, {MODEL: opened}, (OTHER, needs), 5)
    assert outcome.changes == ("model.refused: pending -> open",)
    assert [message.text for message in outcome.send] == [OTHER.text, N_T1]


def test_the_id_of_a_new_message_is_the_next_id() -> None:
    # An id is never used again: also after the watcher forgot an audience.
    outcome = _advance(_state({KEY: PENDING}, next_id=17), {KEY: _found(5)}, T0905)

    assert [message.id for message in outcome.state.outbox] == [17]
    assert outcome.state.next_id == 18


def test_a_clear_deletes_a_pending_alert() -> None:
    state = _state({KEY: PENDING}, (OTHER,))

    outcome = _advance(state, {KEY: _clear("a mark at 09:04")}, T0905)

    assert outcome.state == _checked(state, T0905, {}, (OTHER,), 4)
    assert outcome.changes == ("worker.silent: pending -> none",)


def test_a_clear_with_no_alert_changes_nothing() -> None:
    state = _state({}, (OTHER,))

    outcome = _advance(state, {KEY: _clear("a mark at 09:04")}, T0905)

    assert outcome.state == _checked(state, T0905, {}, (OTHER,), 4)
    assert outcome.changes == ()


def test_a_finding_on_an_open_alert_takes_the_newest_texts_and_renders_needs_a_look_again() -> None:
    # The "needs a look" of 09:05 failed once, so it still waits. At 09:06 it gets the newest
    # texts, and it keeps its id, its time and its tries.
    waiting = NEEDS.model_copy(update={"tries": 1})
    state = _state({KEY: OPEN}, (waiting, OTHER), at=T0905)

    outcome = _advance(state, {KEY: _found(6)}, T0906)

    rendered = waiting.model_copy(update={"text": N_0906})
    newest = OPEN.model_copy(update={"problem": _found(6).problem})
    assert outcome.state == _checked(state, T0906, {KEY: newest}, (rendered, OTHER), 4)
    assert outcome.changes == ()
    assert [message.text for message in outcome.send] == [N_0906, OTHER.text]


def test_a_finding_on_a_delivered_open_alert_changes_only_its_texts() -> None:
    state = _state({KEY: DELIVERED}, (OTHER,), at=T0905)

    outcome = _advance(state, {KEY: _found(6)}, T0906)

    newest = DELIVERED.model_copy(update={"problem": _found(6).problem})
    assert outcome.state == _checked(state, T0906, {KEY: newest}, (OTHER,), 4)


def test_a_finding_on_an_open_alert_renders_no_fine_again_of_its_key() -> None:
    # A state file can hold an open alert and a "fine again" of its key. The finding renders
    # only a "needs a look": the "fine again" keeps its text and its prefix.
    state = _state({KEY: OPEN}, (FINE, OTHER), at=T0905)

    outcome = _advance(state, {KEY: _found(6)}, T0906)

    newest = OPEN.model_copy(update={"problem": _found(6).problem})
    assert outcome.state == _checked(state, T0906, {KEY: newest}, (FINE, OTHER), 4)


def test_a_clear_moves_an_open_alert_to_closing_with_clear_1() -> None:
    state = _state({KEY: DELIVERED}, (OTHER,), at=T0921 - 60)

    outcome = _advance(state, {KEY: _clear("a mark at 09:20")}, T0921)

    assert outcome.state == _checked(state, T0921, {KEY: CLOSING}, (OTHER,), 4)
    assert outcome.changes == ("worker.silent: open -> closing",)


def test_a_clear_on_an_open_alert_sets_clear_1_also_over_an_old_clear() -> None:
    # A state file can hold an open alert with clear 1. The clear sets clear 1, so one clear
    # never closes an alert.
    state = _state({KEY: DELIVERED.model_copy(update={"clear": 1})}, (OTHER,), at=T0921 - 60)

    outcome = _advance(state, {KEY: _clear("a mark at 09:20")}, T0921)

    assert outcome.state == _checked(state, T0921, {KEY: CLOSING}, (OTHER,), 4)


def test_a_finding_moves_a_closing_alert_back_to_open_with_clear_0_and_the_newest_texts() -> None:
    state = _state({KEY: CLOSING}, (OTHER,), at=T0921)

    outcome = _advance(state, {KEY: _found(1)}, T0922)

    reopened = DELIVERED.model_copy(update={"problem": _found(1).problem})
    assert outcome.state == _checked(state, T0922, {KEY: reopened}, (OTHER,), 4)
    assert outcome.state.alerts[KEY].clear == 0
    assert outcome.changes == ("worker.silent: closing -> open",)


def test_a_finding_on_a_closing_alert_renders_its_waiting_needs_a_look_again() -> None:
    state = _state(
        {KEY: CLOSING.model_copy(update={"delivered_at": None, "told": False})}, (NEEDS,)
    )

    outcome = _advance(state, {KEY: _found(6)}, T0922)

    reopened = OPEN.model_copy(update={"problem": _found(6).problem})
    assert outcome.state.alerts == {KEY: reopened}
    assert outcome.state.outbox == (NEEDS.model_copy(update={"text": N_0906}),)


def test_the_second_clear_closes_a_delivered_alert_with_fine_again_of_this_clear() -> None:
    # The clause and the proof come from the second clear. The alert was open from 09:05 to 09:22.
    state = _state({KEY: CLOSING}, (OTHER,), at=T0921)

    outcome = _advance(state, {KEY: _clear("a mark at 09:21")}, T0922)

    closed = CLOSING.model_copy(update={"phase": Phase.CLOSED, "seen": 0, "clear": 0})
    fine = Message(id=4, kind=Kind.FINE_AGAIN, key=KEY, text=F_0922, created_at=T0922)
    assert outcome.state == _checked(state, T0922, {KEY: closed}, (OTHER, fine), 5)
    assert outcome.changes == ("worker.silent: closing -> closed",)
    assert _sent(outcome) == [(3, Kind.NEEDS_A_LOOK, "web.down"), (4, Kind.FINE_AGAIN, KEY)]


def test_the_second_clear_sets_seen_0_also_over_an_old_seen() -> None:
    # A state file can hold a closing alert with seen 1. The closed alert starts with seen 0, so
    # one finding never opens it again.
    state = _state({KEY: CLOSING.model_copy(update={"seen": 1})}, (OTHER,), at=T0921)

    outcome = _advance(state, {KEY: _clear("a mark at 09:21")}, T0922)

    fine = Message(id=4, kind=Kind.FINE_AGAIN, key=KEY, text=F_0922, created_at=T0922)
    assert outcome.state == _checked(state, T0922, {KEY: CLOSED}, (OTHER, fine), 5)


def test_fine_again_of_t1_holds_the_after_lines_of_the_alert() -> None:
    # T1: the Claude API refused the key from 02:05 to 09:14. The job gave up at 03:45, so the
    # finding at 03:46 had the same line in its details and in its after lines.
    after = "1 item was saved without a card. Open it in the web app, and press Process again."
    alert = Alert(
        phase=Phase.CLOSING,
        clear=1,
        opened_at=T0205,
        delivered_at=T0205,
        told=True,
        problem=MODEL_FOUND.problem,
        fix=MODEL_FOUND.fix,
        details=(after,),
        after=(after,),
    )

    outcome = _advance(_state({MODEL: alert}), {MODEL: MODEL_CLEAR}, T0914)

    assert [message.text for message in outcome.send] == [
        "Unshelve is fine again: the Claude API answers again (a call at 09:12 worked). "
        "The alert was open for 7 h 9 min.\n"
        "1 item was saved without a card. Open it in the web app, and press Process again."
    ]


def test_fine_again_holds_the_after_lines_of_the_finding_that_opened_the_alert() -> None:
    # T1 with no finding after 02:05: the after lines go from the opening into "fine again".
    # The details stay in the "needs a look" only.
    state = _state({MODEL: MODEL_PENDING}, at=T0204)

    opened = _advance(state, {MODEL: MODEL_FOUND}, T0205)
    state = record(opened.state, 4, Delivery.SENT, now=T0205 + 0.2, zone=HELSINKI)
    state = _advance(state, {MODEL: MODEL_CLEAR}, T0913).state
    closed = _advance(state, {MODEL: MODEL_CLEAR}, T0914)

    assert closed.state.alerts == {
        MODEL: Alert(
            phase=Phase.CLOSED,
            opened_at=T0205,
            delivered_at=T0205 + 0.2,
            told=True,
            problem=MODEL_FOUND.problem,
            fix=MODEL_FOUND.fix,
            details=MODEL_FOUND.details,
            after=MODEL_FOUND.after,
        )
    }
    assert [message.text for message in closed.send] == [
        "Unshelve is fine again: the Claude API answers again (a call at 09:12 worked). "
        "The alert was open for 7 h 9 min.\n"
        "The jobs that waited try again within 60 min."
    ]


def test_fine_again_counts_the_time_from_the_opening_not_from_the_delivery() -> None:
    # The first send of the "needs a look" fails at 09:05, and the second works at 09:06. The
    # alert was open from 09:05 to 09:22: 17 min, not 16 min.
    state = _state({KEY: PENDING})

    opened = _advance(state, {KEY: _found(5)}, T0905)
    state = record(opened.state, 4, Delivery.FAILED, now=T0905 + 0.2, zone=HELSINKI)
    state = _advance(state, {KEY: _found(6)}, T0906).state
    state = record(state, 4, Delivery.SENT, now=T0906 + 0.2, zone=HELSINKI)
    state = _advance(state, {KEY: _clear("a mark at 09:20")}, T0921).state
    closed = _advance(state, {KEY: _clear("a mark at 09:21")}, T0922)

    assert (state.alerts[KEY].opened_at, state.alerts[KEY].delivered_at) == (T0905, T0906 + 0.2)
    assert [message.text for message in closed.send] == [F_0922]


def test_the_second_clear_drops_a_needs_a_look_that_was_not_delivered_and_deletes_the_alert() -> (
    None
):
    # Nobody got the "needs a look", so nobody gets a "fine again".
    closing = CLOSING.model_copy(update={"delivered_at": None, "told": False})
    state = _state({KEY: closing}, (NEEDS, OTHER), at=T0921)

    outcome = _advance(state, {KEY: _clear("a mark at 09:21")}, T0922)

    assert outcome.state == _checked(state, T0922, {}, (OTHER,), 4)
    assert outcome.changes == ("worker.silent: closing -> none",)
    assert _sent(outcome) == [(3, Kind.NEEDS_A_LOOK, "web.down")]


def test_a_first_finding_on_a_closed_alert_counts_seen_1_and_keeps_fine_again() -> None:
    state = _state({KEY: CLOSED}, (FINE, OTHER), at=T0922)

    outcome = _advance(state, {KEY: _found(1)}, T0922 + 60)

    counted = CLOSED.model_copy(update={"seen": 1})
    assert outcome.state == _checked(state, T0922 + 60, {KEY: counted}, (FINE, OTHER), 4)
    assert outcome.changes == ()


def test_a_second_finding_reopens_a_closed_alert_and_drops_fine_again() -> None:
    # The person got the "needs a look" and not yet the "fine again": the alert is open again,
    # with no new "needs a look".
    state = _state({KEY: CLOSED.model_copy(update={"seen": 1})}, (FINE, OTHER), at=T0922 + 60)

    outcome = _advance(state, {KEY: _found(2)}, T0922 + 120)

    reopened = DELIVERED.model_copy(update={"problem": _found(2).problem})
    assert outcome.state == _checked(state, T0922 + 120, {KEY: reopened}, (OTHER,), 4)
    assert outcome.state.alerts[KEY].opened_at == T0905
    assert outcome.state.alerts[KEY].delivered_at == T0905
    assert outcome.state.alerts[KEY].told is True
    assert outcome.changes == ("worker.silent: closed -> open",)


def test_a_clear_on_a_closed_alert_sets_seen_0_and_keeps_fine_again() -> None:
    state = _state({KEY: CLOSED.model_copy(update={"seen": 1})}, (FINE, OTHER), at=T0922 + 60)

    outcome = _advance(state, {KEY: _clear("a mark at 09:23")}, T0922 + 120)

    assert outcome.state == _checked(state, T0922 + 120, {KEY: CLOSED}, (FINE, OTHER), 4)


@pytest.mark.parametrize(
    ("alert", "outbox"),
    [
        pytest.param(PENDING, (OTHER,), id="pending"),
        pytest.param(OPEN, (NEEDS, OTHER), id="open"),
        pytest.param(CLOSING, (OTHER,), id="closing"),
        pytest.param(CLOSED.model_copy(update={"seen": 1}), (FINE, OTHER), id="closed"),
    ],
)
@pytest.mark.parametrize("result", [UNKNOWN, None], ids=["unknown", "no result"])
def test_an_unknown_changes_no_alert_and_no_message(
    alert: Alert, outbox: tuple[Message, ...], result: Unknown | None
) -> None:
    # A key with no result counts as unknown.
    state = _state({KEY: alert}, outbox)
    results: dict[str, Result] = {} if result is None else {KEY: result}

    outcome = _advance(state, results, T0922 + 180)

    assert outcome.state.alerts == {KEY: alert}
    assert outcome.state.outbox == outbox
    assert outcome.state == _checked(state, T0922 + 180, {KEY: alert}, outbox, 4)
    assert outcome.changes == ()


@pytest.mark.parametrize("result", [UNKNOWN, None], ids=["unknown", "no result"])
def test_an_unknown_with_no_alert_changes_nothing(result: Unknown | None) -> None:
    state = _state({}, (OTHER,))

    outcome = _advance(state, {} if result is None else {KEY: result}, T0905)

    assert outcome.state == _checked(state, T0905, {}, (OTHER,), 4)


# --- One check -----------------------------------------------------------------------------


def test_a_normal_check_sets_the_time_of_the_check_and_of_the_normal_check() -> None:
    state = _state({})

    outcome = _advance(state, {}, T0905)

    assert outcome.state.last_check_at == T0905
    assert outcome.state.last_normal_at == T0905
    assert outcome.state.last_done_at == T0904 + 0.4
    assert outcome.state.woke_at == state.woke_at
    assert outcome.state.memory == state.memory


def test_each_time_of_a_new_state_is_a_float_also_for_a_whole_number() -> None:
    # The models are strict, and the file writes 1795503900 for a whole number. A float keeps
    # the type of each time through the file.
    state = _state({KEY: PENDING}, at=1795503840)

    outcome = _advance(state, {KEY: _found(5)}, 1795503900)
    delivered = record(outcome.state, 4, Delivery.SENT, now=1795503901, zone=HELSINKI)

    assert type(outcome.state.last_check_at) is float
    assert type(outcome.state.last_normal_at) is float
    assert type(outcome.state.alerts[KEY].opened_at) is float
    assert type(outcome.state.outbox[0].created_at) is float
    assert type(delivered.alerts[KEY].delivered_at) is float


def test_each_alert_moves_alone_and_the_new_messages_get_ids_in_the_order_of_the_keys() -> None:
    bot = Alert(phase=Phase.PENDING, seen=1, problem="the bot has no liveness file", fix="f")
    web = Alert(phase=Phase.PENDING, seen=1, problem="the web app takes no connection", fix="f")
    found = Finding(key="", problem="the web app takes no connection on port 3000", fix="f")
    state = _state({"web.down": web, "bot.silent": bot, KEY: CLOSING}, (OTHER,))

    outcome = _advance(
        state,
        {
            "web.down": found,
            "bot.silent": Finding(key="", problem="the bot has no liveness file", fix="f"),
            KEY: UNKNOWN,
        },
        T0922,
    )

    assert {key: alert.phase for key, alert in outcome.state.alerts.items()} == {
        "bot.silent": Phase.OPEN,
        "web.down": Phase.OPEN,
        KEY: Phase.CLOSING,
    }
    assert _sent(outcome) == [
        (3, Kind.NEEDS_A_LOOK, "web.down"),
        (4, Kind.NEEDS_A_LOOK, "bot.silent"),
        (5, Kind.NEEDS_A_LOOK, "web.down"),
    ]
    assert outcome.changes == ("bot.silent: pending -> open", "web.down: pending -> open")


def test_send_is_the_outbox_in_the_order_of_the_ids() -> None:
    later = NEEDS.model_copy(update={"id": 9})
    state = _state({KEY: OPEN}, (later, OTHER))

    outcome = _advance(state, {}, T0905)

    assert [message.id for message in outcome.send] == [3, 9]
    assert outcome.state.outbox == (later, OTHER)


def test_an_alert_with_no_opening_time_closes_with_0_s() -> None:
    # A state file can hold such an alert. The check must not raise.
    alert = CLOSING.model_copy(update={"opened_at": None})

    outcome = _advance(_state({KEY: alert}), {KEY: _clear("a mark at 09:21")}, T0922)

    assert [message.text for message in outcome.send] == [
        "Unshelve is fine again: the worker gives signs of life again (a mark at 09:21). "
        "The alert was open for 0 s."
    ]


# --- D3, D4: a cancel, and a reopen before "fine again" -----------------------------------


def test_a_needs_a_look_that_failed_then_two_clears_give_no_fine_again() -> None:
    state = _state({}, at=T0904 - 60)

    state = _advance(state, {KEY: _found(4)}, T0904).state
    opened = _advance(state, {KEY: _found(5)}, T0905)
    state = record(opened.state, 4, Delivery.FAILED, now=T0905 + 0.2, zone=HELSINKI)
    closing = _advance(state, {KEY: _clear("a mark at 09:20")}, T0921)
    state = record(closing.state, 4, Delivery.FAILED, now=T0921 + 0.2, zone=HELSINKI)
    closed = _advance(state, {KEY: _clear("a mark at 09:21")}, T0922)

    assert _sent(opened) == [(4, Kind.NEEDS_A_LOOK, KEY)]
    assert _sent(closing) == [(4, Kind.NEEDS_A_LOOK, KEY)]
    assert closing.state.outbox[0].tries == 1
    assert closed.send == ()
    assert closed.state.alerts == {}
    assert closed.state.outbox == ()
    assert closed.state.next_id == 5


def test_two_findings_before_fine_again_was_delivered_reopen_the_alert_and_keep_told() -> None:
    state = _state({KEY: CLOSING}, at=T0921)

    closed = _advance(state, {KEY: _clear("a mark at 09:21")}, T0922)
    state = record(closed.state, 4, Delivery.FAILED, now=T0922 + 0.2, zone=HELSINKI)
    state = _advance(state, {KEY: _found(1)}, T0922 + 60).state
    reopened = _advance(state, {KEY: _found(2)}, T0922 + 120)

    assert _sent(closed) == [(4, Kind.FINE_AGAIN, KEY)]
    assert reopened.state.alerts == {
        KEY: DELIVERED.model_copy(update={"problem": _found(2).problem})
    }
    assert reopened.state.alerts[KEY].told is True
    assert reopened.state.outbox == ()
    assert reopened.send == ()


# --- D14: record -------------------------------------------------------------------------


def test_record_of_an_id_that_is_not_in_the_outbox_changes_nothing() -> None:
    # A check can drop a message: a cancel, a reopen, or an audience that changed.
    state = _state({KEY: OPEN}, (NEEDS,))

    for delivery in Delivery:
        assert record(state, 2, delivery, now=T0905, zone=HELSINKI) == state


def test_sent_needs_a_look_is_delivered_and_told() -> None:
    state = _state({KEY: OPEN}, (NEEDS, OTHER), at=T0905)

    after = record(state, 1, Delivery.SENT, now=T0905 + 0.3, zone=HELSINKI)

    told = OPEN.model_copy(update={"delivered_at": T0905 + 0.3, "told": True})
    assert after == state.model_copy(update={"alerts": {KEY: told}, "outbox": (OTHER,)})


def test_logged_needs_a_look_is_delivered_but_not_told() -> None:
    # In log mode, the message goes to the log, and no person gets it.
    state = _state({KEY: OPEN}, (NEEDS, OTHER), at=T0905)

    after = record(state, 1, Delivery.LOGGED, now=T0905 + 0.3, zone=HELSINKI)

    logged = OPEN.model_copy(update={"delivered_at": T0905 + 0.3})
    assert after == state.model_copy(update={"alerts": {KEY: logged}, "outbox": (OTHER,)})
    assert after.alerts[KEY].told is False


def test_a_logged_needs_a_look_gets_fine_again_at_the_close() -> None:
    # Log mode: the "needs a look" was delivered to the log, so "fine again" follows it there.
    state = _state({KEY: PENDING})

    opened = _advance(state, {KEY: _found(5)}, T0905)
    state = record(opened.state, 4, Delivery.LOGGED, now=T0905 + 0.2, zone=HELSINKI)
    state = _advance(state, {KEY: _clear("a mark at 09:20")}, T0921).state
    closed = _advance(state, {KEY: _clear("a mark at 09:21")}, T0922)

    logged = Alert(
        phase=Phase.CLOSED,
        opened_at=T0905,
        delivered_at=T0905 + 0.2,
        problem=_found(5).problem,
        fix=FIX,
    )
    fine = Message(id=5, kind=Kind.FINE_AGAIN, key=KEY, text=F_0922, created_at=T0922)
    assert closed.state.alerts == {KEY: logged}
    assert closed.state.outbox == (fine,)
    assert _sent(closed) == [(5, Kind.FINE_AGAIN, KEY)]


@pytest.mark.parametrize("message", [NEEDS, FINE], ids=["needs a look", "fine again"])
def test_a_failed_send_adds_1_to_tries_and_the_message_waits(message: Message) -> None:
    alert = OPEN if message.kind is Kind.NEEDS_A_LOOK else CLOSED
    state = _state({KEY: alert}, (message.model_copy(update={"tries": 2}), OTHER))

    after = record(state, message.id, Delivery.FAILED, now=T0922 + 0.3, zone=HELSINKI)

    tried = message.model_copy(update={"tries": 3})
    assert after == state.model_copy(update={"outbox": (tried, OTHER)})


@pytest.mark.parametrize("delivery", [Delivery.SENT, Delivery.LOGGED])
def test_delivered_fine_again_deletes_the_closed_alert(delivery: Delivery) -> None:
    # The next finding starts a new alert.
    state = _state({KEY: CLOSED, "web.down": OPEN}, (FINE, OTHER), at=T0922)

    after = record(state, 2, delivery, now=T0922 + 0.3, zone=HELSINKI)

    assert after == state.model_copy(update={"alerts": {"web.down": OPEN}, "outbox": (OTHER,)})


def test_delivered_fine_again_keeps_an_alert_that_is_not_closed() -> None:
    state = _state({KEY: OPEN}, (FINE,))

    after = record(state, 2, Delivery.SENT, now=T0922 + 0.3, zone=HELSINKI)

    assert after == state.model_copy(update={"outbox": ()})


@pytest.mark.parametrize("at", [0.0, T0905])
def test_a_second_delivery_keeps_the_first_time_and_told(at: float) -> None:
    alert = OPEN.model_copy(update={"delivered_at": at, "told": True})
    state = _state({KEY: alert}, (NEEDS,))

    after = record(state, 1, Delivery.LOGGED, now=T0906, zone=HELSINKI)

    assert after.alerts == {KEY: alert}


def test_delivered_needs_a_look_with_no_alert_only_leaves_the_outbox() -> None:
    state = _state({}, (NEEDS, OTHER))

    after = record(state, 1, Delivery.SENT, now=T0905, zone=HELSINKI)

    assert after == state.model_copy(update={"outbox": (OTHER,)})


# --- D9: the audience (T15) ---------------------------------------------------------------

OLD_BOT = "telegram:111111111:42"
NEW_BOT = "telegram:222222222:42"
# The same bot in the chat of another owner.
NEW_OWNER = "telegram:111111111:43"
NEW_AUDIENCES = [
    pytest.param(NEW_BOT, id="a new bot"),
    pytest.param(NEW_OWNER, id="a new owner"),
    pytest.param("log", id="log mode"),
]


def _told_state(audience: str | None) -> WatchState:
    """T15: the worker alert is open and told. The last normal check was at 09:05, 60 s before
    the next check, so the next check is not a wake check."""
    return WatchState(
        audience=audience,
        last_check_at=T0905,
        last_done_at=T0905 + 0.4,
        last_normal_at=T0905,
        woke_at=1795449600.0,
        memory=Memory(
            awake_since=1795449600.0,
            dead_base={"publish_feed": 2},
            failed_at={"model.refused": 1795478590.0},
        ),
        alerts={KEY: DELIVERED, "web.down": OPEN},
        notices={"budget.used": Notice(seen=1, last_at=1795478700.0, last_day="2026-11-24")},
        reminder_at=1795478700.0,
        outbox=(OTHER,),
        next_id=7,
    )


@pytest.mark.parametrize("audience", NEW_AUDIENCES)
def test_a_new_audience_forgets_the_alerts_the_notices_the_outbox_and_the_reminder(
    audience: str,
) -> None:
    state = _told_state(OLD_BOT)

    prepared, wake = prepare(state, now=T0906 + 0.4, audience=audience)

    assert wake is False
    assert prepared == state.model_copy(
        update={
            "audience": audience,
            "alerts": {},
            "notices": {},
            "outbox": (),
            "reminder_at": None,
        }
    )
    assert prepared.memory == state.memory
    assert prepared.next_id == 7
    assert (
        prepared.last_check_at,
        prepared.last_done_at,
        prepared.last_normal_at,
        prepared.woke_at,
    ) == (T0905, T0905 + 0.4, T0905, 1795449600.0)


@pytest.mark.parametrize("audience", [OLD_BOT, None], ids=["the same audience", "no audience"])
def test_the_same_audience_or_a_state_with_no_audience_forgets_nothing(
    audience: str | None,
) -> None:
    state = _told_state(audience)

    prepared, wake = prepare(state, now=T0906 + 0.4, audience=OLD_BOT)

    assert wake is False
    assert prepared == state.model_copy(update={"audience": OLD_BOT})


@pytest.mark.parametrize("audience", NEW_AUDIENCES)
@pytest.mark.parametrize(
    ("alert", "outbox"),
    [
        pytest.param(PENDING, (), id="pending"),
        pytest.param(OPEN, (NEEDS,), id="open"),
        pytest.param(CLOSING, (), id="closing"),
        pytest.param(CLOSED, (FINE,), id="closed"),
    ],
)
def test_a_new_audience_forgets_an_alert_in_each_phase_and_gets_no_fine_again(
    alert: Alert, outbox: tuple[Message, ...], audience: str
) -> None:
    state = _state({KEY: alert}, outbox, at=T0905).model_copy(update={"audience": OLD_BOT})

    prepared, _ = prepare(state, now=T0906 + 0.4, audience=audience)
    first = _advance(prepared, {KEY: _clear("a mark at 09:06")}, T0906 + 0.4)
    second = _advance(first.state, {KEY: _clear("a mark at 09:07")}, T0906 + 60.4)

    assert prepared.alerts == {}
    assert prepared.outbox == ()
    assert first.send == second.send == ()
    assert second.state.alerts == {}


def test_after_a_new_audience_a_silent_worker_gets_a_new_needs_a_look_at_the_second_check() -> None:
    # T15: the new bot gets its own "needs a look". Its id was never used before.
    prepared, _ = prepare(_told_state(OLD_BOT), now=T0906 + 0.4, audience=NEW_BOT)

    first = _advance(prepared, {KEY: _found(6)}, T0906 + 0.4)
    second = _advance(first.state, {KEY: _found(7)}, T0906 + 60.4)

    assert first.send == ()
    assert _sent(second) == [(7, Kind.NEEDS_A_LOOK, KEY)]
    assert second.state.audience == NEW_BOT


# --- The wake check (D2, D12, D13) --------------------------------------------------------

# Mon 23 Nov 2026 and Tue 24 Nov 2026 in Europe/Helsinki (UTC+2).
T2230 = 1795465800.0
T2258 = 1795467480.0
T0700 = 1795496420.0  # 07:00:20, the first check after the sleep
T0701 = 1795496480.0  # 07:01:20
T0702 = 1795496540.0  # 07:02:20
T0703 = 1795496600.0  # 07:03:20
BOT = "bot.silent"
BOT_PROBLEM = "the bot has not reached Telegram for 4 min"
BOT_DETAILS = ("New posts wait at Telegram for up to 24 h.",)
BOT_FIX = (
    "run docker compose restart bot; if that does not help, check the network and "
    "UNSHELVE_TELEGRAM_BOT_TOKEN in .env"
)
BOT_FOUND = Finding(key=BOT, problem=BOT_PROBLEM, fix=BOT_FIX, details=BOT_DETAILS)
BOT_CLEAR = Clear(key=BOT, clause="the bot reaches Telegram again", proof="a mark at 07:01")


def _clock(at: float) -> str:
    return datetime.fromtimestamp(at, HELSINKI).strftime("%H:%M:%S")


def _check(
    state: WatchState,
    now: float,
    results: dict[str, Result],
    *,
    body: float = 0.4,
    delivery: Delivery = Delivery.SENT,
    audience: str = AUDIENCE,
) -> tuple[WatchState, bool, Outcome]:
    """One check of the loop: prepare, advance, a try of each message until the first FAILED,
    then finish after a loop body of ``body`` seconds."""
    state, wake = prepare(state, now=now, audience=audience)
    outcome = advance(state, results, now=now, zone=HELSINKI, wake=wake)
    state = outcome.state
    for message in outcome.send:
        state = record(state, message.id, delivery, now=now + body / 2, zone=HELSINKI)
        if delivery is Delivery.FAILED:
            break
    return finish(state, now=now + body), wake, outcome


def _night(alert: Alert, outbox: tuple[Message, ...] = ()) -> WatchState:
    """The state after the last normal check at 22:58:00, before the computer sleeps."""
    return _state({BOT: alert}, outbox, at=T2258)


def test_a_wake_check_starts_after_a_gap_of_more_than_180_s() -> None:
    assert WAKE_AFTER == 180.0
    assert CHECK_EVERY == 60.0


@pytest.mark.parametrize(
    ("last_check_at", "last_done_at", "now", "wake"),
    [
        pytest.param(None, None, T0905, True, id="the first check"),
        pytest.param(
            T0904,
            None,
            T0905,
            True,
            id="no end of a loop body (a state saved after a check, before finish)",
        ),
        pytest.param(T0904, T0904 + 0.4, T0904 + 0.4 + 60, False, id="a gap of 60 s"),
        pytest.param(T0904, T0904 + 0.4, T0904 + 0.4 + 180, False, id="a gap of 180 s"),
        pytest.param(T0904, T0904 + 0.4, T0904 + 0.4 + 181, True, id="a gap of 181 s"),
        pytest.param(T0904, T0904 + 130, T0904 + 190, False, id="a body of 130 s, then 60 s"),
        pytest.param(T0904, T0904 + 180, T0904 + 240, False, id="a body of 180 s, then 60 s"),
        pytest.param(T0904, T0904 + 181, T0904 + 241, True, id="a body of 181 s, then 60 s"),
        pytest.param(T0904, T0904 + 0.4, T0904 + 0.4, False, id="now at the end of the body"),
        pytest.param(T0904, T0904, T0904, False, id="now at the last check"),
        pytest.param(T0904, T0904 + 0.4, T0904 - 0.6, True, id="the clock went back 1 s"),
        pytest.param(T0904, T0904 + 0.4, T0904 - 60.6, True, id="the clock went back 61 s"),
        # The clock went back 30 s after a body of 130 s: now is after the last check, but
        # before the end of the body.
        pytest.param(T0904, T0904 + 130, T0904 + 100, True, id="the clock went back after a body"),
        # The clock went back 10 s during the body: now is after the end of the body, but
        # before the last check.
        pytest.param(T0904, T0904 - 10, T0904 - 2, True, id="the clock went back in the body"),
        # The clock went back 140 s after the check at 09:04:00, and the next loop body passed
        # its bound: it ended at 09:03:40.4 with no check. now is after both times, but a loop
        # body cannot end before its own check.
        pytest.param(
            T0904,
            T0904 - 19.6,
            T0904 + 40.4,
            True,
            id="the clock went back 140 s before a body with no check",
        ),
        # The loop calls finish also after a loop body that passed its bound before the check.
        pytest.param(
            None,
            T0904 + 0.4,
            T0904 + 60.4,
            True,
            id="a body ended before its check: no check since the start",
        ),
        pytest.param(T2258, T2258 + 0.4, T0700, True, id="a sleep of 8 h"),
    ],
)
def test_a_wake_check_is_found_by_the_gap_from_the_end_of_the_last_loop_body(
    last_check_at: float | None, last_done_at: float | None, now: float, wake: bool
) -> None:
    state = WatchState(last_check_at=last_check_at, last_done_at=last_done_at)

    assert is_wake(state, now) is wake


def test_a_restarted_watcher_makes_a_wake_check_and_keeps_the_rest_of_the_state() -> None:
    state = _state({KEY: OPEN}, (NEEDS,))

    loaded = restarted(state)
    # The first loop body after the start passes its bound before the check: the loop calls
    # only finish (spec 1.11).
    late = finish(loaded, now=T0904 + 60.4)

    assert loaded == state.model_copy(update={"last_done_at": None, "last_check_at": None})
    assert late == loaded.model_copy(update={"last_done_at": T0904 + 60.4})
    assert is_wake(state, T0904 + 60.4) is False
    assert is_wake(loaded, T0904 + 60.4) is True
    assert is_wake(late, T0904 + 120.4) is True


def test_finish_sets_the_end_of_the_loop_body_as_a_float() -> None:
    state = _state({KEY: OPEN})

    done = finish(state, now=1795503905)

    assert done == state.model_copy(update={"last_done_at": 1795503905.0})
    assert type(done.last_done_at) is float


def test_each_time_of_a_wake_check_is_a_float_also_for_a_whole_number() -> None:
    state = _state({KEY: CLOSING}, at=1795503840)

    prepared, wake = prepare(state, now=1795504400, audience=AUDIENCE)
    outcome = advance(prepared, {}, now=1795504400, zone=HELSINKI, wake=wake)

    assert wake is True
    assert type(prepared.memory.awake_since) is float
    assert type(prepared.woke_at) is float
    assert type(outcome.state.last_check_at) is float


def test_a_slow_body_with_a_wait_of_60_s_is_no_wake_and_the_alert_opens() -> None:
    # T21: each send waits 60 s for Telegram, and the ping 10 s: each body takes 130 s. The next
    # check comes 60 s after the end of the body.
    state = _state({}, at=T0904).model_copy(update={"last_done_at": T0904 + 130})
    found = _found(5)

    state, first, _ = _check(state, T0904 + 190, {KEY: found}, body=130)
    state, second, outcome = _check(state, T0904 + 380, {KEY: found}, body=130)

    assert (first, second) == (False, False)
    assert _sent(outcome) == [(4, Kind.NEEDS_A_LOOK, KEY)]
    assert state.alerts[KEY].phase is Phase.OPEN


def test_a_wake_check_starts_the_grace_and_sets_woke_at() -> None:
    state = _state({KEY: OPEN})

    prepared, wake = prepare(state, now=T0904 + 400, audience=AUDIENCE)

    assert wake is True
    assert prepared == state.model_copy(
        update={"memory": Memory(awake_since=T0904 + 400), "woke_at": T0904 + 400}
    )


def test_a_wake_check_keeps_each_other_field_of_the_memory() -> None:
    # The memory holds the baseline of the dead jobs and the newest failure of each provider. A
    # wake check moves only the start of the grace.
    state = _told_state(OLD_BOT)

    prepared, wake = prepare(state, now=T0905 + 400, audience=OLD_BOT)

    assert wake is True
    assert prepared == state.model_copy(
        update={
            "memory": Memory(
                awake_since=T0905 + 400,
                dead_base={"publish_feed": 2},
                failed_at={"model.refused": 1795478590.0},
            ),
            "woke_at": T0905 + 400,
        }
    )


def test_a_normal_check_keeps_the_grace_and_woke_at() -> None:
    state = _state({KEY: OPEN})

    prepared, wake = prepare(state, now=T0904 + 60.4, audience=AUDIENCE)

    assert wake is False
    assert prepared == state


def test_only_the_first_wake_check_after_a_normal_check_moves_woke_at() -> None:
    # A watcher that crashes in each second check makes only wake checks: woke_at stays at the
    # first of them. The grace starts again at each wake check.
    state, _, _ = _check(WatchState(), T0904, {})
    first = state.woke_at
    state, _, _ = _check(restarted(state), T0904 + 70, {})
    state, _, _ = _check(restarted(state), T0904 + 140, {})

    assert first == T0904
    assert state.woke_at == T0904
    assert state.memory.awake_since == T0904 + 140
    assert state.last_normal_at is None


def test_a_wake_check_after_a_normal_check_at_the_same_time_moves_woke_at() -> None:
    # A normal check at the time of the last wake check came after it.
    state = WatchState(last_check_at=T0904, last_done_at=T0904, last_normal_at=T0904, woke_at=T0904)

    prepared, wake = prepare(state, now=T0904 + 181, audience=AUDIENCE)

    assert wake is True
    assert prepared.woke_at == T0904 + 181


def test_a_wake_check_after_a_wake_check_and_a_restart_keeps_woke_at() -> None:
    # No loop body ended since the start: last_done_at is None, as restarted leaves it.
    state = WatchState(last_normal_at=T0904 - 60, woke_at=T0904)

    prepared, wake = prepare(state, now=T0904 + 70, audience=AUDIENCE)

    assert wake is True
    assert prepared.woke_at == T0904
    assert prepared.memory.awake_since == T0904 + 70


@pytest.mark.parametrize(
    ("body", "gap", "moves"),
    [
        pytest.param(0.4, 181.0, True, id="a sleep: a gap of 181 s after the body"),
        pytest.param(0.4, 7200.0, True, id="a sleep: a gap of 2 h after the body"),
        pytest.param(181.0, 181.0, True, id="a body of 181 s, then a gap of 181 s"),
        pytest.param(181.0, 180.0, False, id="a body of 181 s, then a gap of 180 s"),
        pytest.param(181.0, 60.0, False, id="a body of 181 s, then a gap of 60 s"),
    ],
)
def test_a_wake_check_after_a_gap_of_more_than_180_s_in_this_process_moves_woke_at(
    body: float, gap: float, moves: bool
) -> None:
    # A wake check at 09:04:00, and no normal check after it. Its loop body takes ``body``
    # seconds, and the next check comes ``gap`` seconds after the end of the body. After a body
    # of 181 s, the next check is a wake check, but only a gap of more than 180 s is a sleep.
    state = WatchState(
        last_check_at=T0904, last_done_at=T0904 + body, last_normal_at=T0904 - 60, woke_at=T0904
    )
    now = T0904 + body + gap

    prepared, wake = prepare(state, now=now, audience=AUDIENCE)

    assert wake is True
    assert prepared.woke_at == (now if moves else T0904)
    assert prepared.memory.awake_since == now


def test_a_wake_check_after_the_clock_went_back_starts_the_grace_at_now() -> None:
    # A wake check at 09:10:40 started the grace, and the last normal check ran at 09:20:00.
    # Then the clock goes back 1 h, so the next check runs at 08:21:00.4. The grace starts at
    # this check, not at the later 09:10:40: else it ends at 09:13:40, about 53 min from now.
    state = _state({KEY: OPEN}, at=T0904 + 960).model_copy(
        update={"woke_at": T0904 + 400, "memory": Memory(awake_since=T0904 + 400)}
    )
    now = T0904 + 960.4 + CHECK_EVERY - 3600

    prepared, wake = prepare(state, now=now, audience=AUDIENCE)

    assert _clock(now) == "08:21:00"
    assert wake is True
    assert prepared.memory.awake_since == now
    assert prepared.woke_at == now


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(PENDING, None, id="pending"),
        pytest.param(OPEN, OPEN, id="open"),
        pytest.param(CLOSING, DELIVERED, id="closing"),
        pytest.param(CLOSED.model_copy(update={"seen": 1}), CLOSED, id="closed"),
    ],
)
def test_a_wake_check_resets_each_phase_and_ignores_each_result(
    before: Alert, after: Alert | None
) -> None:
    notices = {"budget.used": Notice(seen=1), "dead.new": Notice(seen=1, last_at=T0904)}
    state = _state({KEY: before}, (NEEDS, FINE, OTHER)).model_copy(update={"notices": notices})

    for result in (_found(9), _clear("a mark at 09:08"), UNKNOWN):
        outcome = advance(state, {KEY: result}, now=T0904 + 400, zone=HELSINKI, wake=True)

        assert outcome.send == ()
        assert outcome.state == state.model_copy(
            update={
                "alerts": {} if after is None else {KEY: after},
                "notices": {
                    "budget.used": Notice(seen=0),
                    "dead.new": Notice(seen=0, last_at=T0904),
                },
                "last_check_at": T0904 + 400,
            }
        )
        assert outcome.state.last_normal_at == T0904


def test_a_wake_check_logs_each_change_of_phase() -> None:
    # The log lines come in the order of the keys, not in the order of the dict.
    state = _state({"c.open": OPEN, "b.closing": CLOSING, "a.pending": PENDING})

    outcome = advance(state, {}, now=T0904 + 400, zone=HELSINKI, wake=True)

    assert outcome.changes == ("a.pending: pending -> none", "b.closing: closing -> open")


def test_a_wake_check_moves_a_closing_alert_back_to_open() -> None:
    # D12: the alert is closing with clear 1 after the check at 22:58:00. The computer sleeps,
    # and the first check at 07:00:20 is a wake check. Each check gives a clear.
    closing = Alert(
        phase=Phase.CLOSING,
        clear=1,
        opened_at=T2230,
        delivered_at=T2230,
        told=True,
        problem=BOT_PROBLEM,
        fix=BOT_FIX,
        details=BOT_DETAILS,
    )
    state = _night(closing)
    timeline: list[tuple[str, bool, Phase | None, int, list[Kind]]] = []

    for now in (T0700, T0701, T0702):
        state, wake, outcome = _check(state, now, {BOT: BOT_CLEAR})
        alert = outcome.state.alerts.get(BOT)
        phase, clear = (None, 0) if alert is None else (alert.phase, alert.clear)
        timeline.append(
            (_clock(now), wake, phase, clear, [message.kind for message in outcome.send])
        )

    assert timeline == [
        ("07:00:20", True, Phase.OPEN, 0, []),
        ("07:01:20", False, Phase.CLOSING, 1, []),
        ("07:02:20", False, Phase.CLOSED, 0, [Kind.FINE_AGAIN]),
    ]
    assert outcome.send[0].text == (
        "Unshelve is fine again: the bot reaches Telegram again (a mark at 07:01). "
        "The alert was open for 8 h 32 min."
    )
    assert state.alerts == {}


def test_a_wake_check_deletes_a_pending_alert_and_its_finding_does_not_count() -> None:
    # D12: the alert is pending with seen 1. The wake check has a finding, and it deletes the
    # alert. The next finding is the first again.
    state = _night(Alert(phase=Phase.PENDING, seen=1, problem=BOT_PROBLEM, fix=BOT_FIX))

    state, wake, woke = _check(state, T0700, {BOT: BOT_FOUND})
    after_wake = state.alerts
    state, _, outcome = _check(state, T0701, {BOT: BOT_FOUND})

    assert wake is True
    assert woke.send == ()
    assert after_wake == {}
    assert state.alerts[BOT].phase is Phase.PENDING
    assert state.alerts[BOT].seen == 1
    assert outcome.send == ()


def test_a_wake_check_sends_no_fine_again_that_waits_and_the_next_normal_check_sends_it() -> None:
    # D12: the alert is closed with seen 1, and its "fine again" waits: it failed at 22:58.
    fine = Message(
        id=2,
        kind=Kind.FINE_AGAIN,
        key=BOT,
        text="Unshelve is fine again: x",
        tries=1,
        created_at=T2258,
    )
    closed = Alert(
        phase=Phase.CLOSED,
        seen=1,
        opened_at=T2230,
        delivered_at=T2230,
        told=True,
        problem=BOT_PROBLEM,
        fix=BOT_FIX,
    )
    state = _night(closed, (fine,))

    state, wake, woke = _check(state, T0700, {BOT: BOT_FOUND})
    after_wake = state
    state, _, normal = _check(state, T0701, {BOT: BOT_FOUND})

    assert wake is True
    assert woke.send == ()
    assert after_wake.alerts[BOT].seen == 0
    assert after_wake.outbox == (fine,)
    # The finding at 07:01:20 is the first after the wake: the alert stays closed.
    assert [message.id for message in normal.send] == [2]
    assert state.alerts == {}
    assert state.outbox == ()


def test_a_finding_at_the_wake_check_does_not_count_and_needs_a_look_comes_at_the_third_check() -> (
    None
):
    # D13: findings at 07:00:20 (a wake check), 07:01:20 and 07:02:20.
    state = _state({}, at=T2258)
    timeline: list[tuple[str, bool, Phase | None, list[Kind]]] = []

    for now in (T0700, T0701, T0702):
        state, wake, outcome = _check(state, now, {BOT: BOT_FOUND})
        alert = outcome.state.alerts.get(BOT)
        timeline.append(
            (
                _clock(now),
                wake,
                None if alert is None else alert.phase,
                [message.kind for message in outcome.send],
            )
        )

    assert timeline == [
        ("07:00:20", True, None, []),
        ("07:01:20", False, Phase.PENDING, []),
        ("07:02:20", False, Phase.OPEN, [Kind.NEEDS_A_LOOK]),
    ]


def test_a_finding_at_the_wake_check_and_a_clear_next_enqueue_nothing() -> None:
    # D13: a finding at the wake check, then a clear.
    state = _state({}, at=T2258)

    state, wake, woke = _check(state, T0700, {BOT: BOT_FOUND})
    state, _, normal = _check(state, T0701, {BOT: BOT_CLEAR})

    assert wake is True
    assert woke.send == normal.send == ()
    assert state.alerts == {}
    assert state.outbox == ()
    assert state.next_id == 4


def test_an_open_alert_stays_open_after_a_restart_and_sends_nothing_at_the_wake_check() -> None:
    # T1: the watch container starts again. Its "needs a look" waits: it failed before the stop.
    state = restarted(_state({KEY: OPEN}, (NEEDS,), at=T0905))

    state, wake, woke = _check(state, T0906, {KEY: _clear("a mark at 09:06")})
    state, _, normal = _check(state, T0906 + 60, {KEY: _clear("a mark at 09:07")})

    assert wake is True
    assert woke.send == ()
    assert woke.state.alerts[KEY].phase is Phase.OPEN
    # The first normal check after the wake sends the "needs a look" that waits.
    assert [message.id for message in normal.send] == [1]
    assert state.alerts[KEY].phase is Phase.CLOSING


def test_a_wake_check_comes_after_a_restart_also_when_the_first_body_passes_its_bound(
    tmp_path: Path,
) -> None:
    # N1 of the review of c3. The alert of the bot is closing with clear 1 after the check at
    # 22:58:00, and the watcher stops. It starts again at 22:58:30. Its first loop body passes
    # the bound of 60 s before the check, so the loop calls only finish, at 22:59:30, and saves
    # the state (spec 1.11). The next check at 23:00:30 is the first check that runs after the
    # start: a wake check. A clear from before the stop and one after it must not close the
    # alert.
    closing = Alert(
        phase=Phase.CLOSING,
        clear=1,
        opened_at=T2230,
        delivered_at=T2230,
        told=True,
        problem=BOT_PROBLEM,
        fix=BOT_FIX,
        details=BOT_DETAILS,
    )
    path = tmp_path / "state.json"
    assert save(path, _night(closing))
    state = restarted(load(path))
    state = loads(dumps(finish(state, now=T2258 + 90)))
    timeline: list[tuple[str, bool, Phase | None, int, list[Kind]]] = []
    woke: list[WatchState] = []

    for now, proof in ((T2258 + 150, "23:00"), (T2258 + 210.4, "23:01"), (T2258 + 270.8, "23:02")):
        clear = Clear(key=BOT, clause="the bot reaches Telegram again", proof=f"a mark at {proof}")
        state, wake, outcome = _check(state, now, {BOT: clear})
        alert = outcome.state.alerts.get(BOT)
        phase, clears = (None, 0) if alert is None else (alert.phase, alert.clear)
        timeline.append(
            (_clock(now), wake, phase, clears, [message.kind for message in outcome.send])
        )
        woke.append(outcome.state)

    assert timeline == [
        ("23:00:30", True, Phase.OPEN, 0, []),
        ("23:01:30", False, Phase.CLOSING, 1, []),
        ("23:02:30", False, Phase.CLOSED, 0, [Kind.FINE_AGAIN]),
    ]
    # The grace starts at the wake check. It is the first wake check after the normal check at
    # 22:58:00, so woke_at moves too.
    assert woke[0].memory.awake_since == T2258 + 150
    assert woke[0].woke_at == T2258 + 150
    assert woke[0].last_normal_at == T2258
    assert outcome.send[0].text == (
        "Unshelve is fine again: the bot reaches Telegram again (a mark at 23:02). "
        "The alert was open for 32 min 31 s."
    )
    assert state.alerts == {}


def test_a_wake_check_comes_after_a_first_start_also_when_the_first_body_passes_its_bound(
    tmp_path: Path,
) -> None:
    # The first start, with no state file: the first loop body starts at 09:02:00 and passes
    # its bound, so the loop calls only finish, at 09:03:00. The check at 09:04:00 is the first
    # check that runs: a wake check. Its finding does not count, and the "needs a look" comes
    # at the third check.
    state = restarted(load(tmp_path / "state.json"))
    state = loads(dumps(finish(state, now=T0904 - 60)))
    timeline: list[tuple[str, bool, Phase | None, list[Kind]]] = []

    for minutes, now in ((4, T0904), (5, T0905), (6, T0906)):
        state, wake, outcome = _check(state, now, {KEY: _found(minutes)}, body=0.0)
        alert = outcome.state.alerts.get(KEY)
        timeline.append(
            (
                _clock(now),
                wake,
                None if alert is None else alert.phase,
                [message.kind for message in outcome.send],
            )
        )

    assert timeline == [
        ("09:04:00", True, None, []),
        ("09:05:00", False, Phase.PENDING, []),
        ("09:06:00", False, Phase.OPEN, [Kind.NEEDS_A_LOOK]),
    ]
    assert outcome.send[0].text == N_0906
    assert (state.memory.awake_since, state.woke_at) == (T0904, T0904)


def test_a_start_with_a_new_bot_sends_a_new_needs_a_look_at_the_second_normal_check() -> None:
    # T15: the watcher starts with the bot 222222222, and the worker is still silent. The first
    # check after the start is a wake check, so the new "needs a look" comes at the third check.
    state = restarted(_told_state(OLD_BOT))
    timeline: list[tuple[bool, Phase | None, list[tuple[int, Kind, str | None]]]] = []

    for minutes, now in ((6, T0906 + 0.4), (7, T0906 + 60.4), (8, T0906 + 120.4)):
        state, wake, outcome = _check(state, now, {KEY: _found(minutes)}, audience=NEW_BOT)
        alert = outcome.state.alerts.get(KEY)
        timeline.append((wake, None if alert is None else alert.phase, _sent(outcome)))

    assert timeline == [
        (True, None, []),
        (False, Phase.PENDING, []),
        (False, Phase.OPEN, [(7, Kind.NEEDS_A_LOOK, KEY)]),
    ]
    assert state.audience == NEW_BOT


# --- D11: the baseline of the dead jobs ---------------------------------------------------

DEAD = "dead.new"
# The dead jobs that the first check of the watcher sees (T5).
OLD_DEAD = (("enrich_item", 1), ("publish_feed", 2))


def _seen(now: float, totals: tuple[tuple[str, int], ...]) -> Observation:
    """What a check at ``now`` sees: the worker and the bot marked 5 s ago, and these totals of
    the dead jobs."""
    alive = Liveness(mtime=now - 5.0)
    return Observation(
        worker=alive,
        bot=alive,
        database=DatabaseView(
            queue=Queue(ready=0, oldest_ready_at=None, newest_attempt_end_at=None),
            dead=DeadJobs(totals=totals),
        ),
    )


def _steps(
    state: WatchState, obs: Observation, now: float, *, wake: bool = False
) -> tuple[WatchState, Outcome]:
    """The steps of one check with the rules: remember, evaluate and advance."""
    memory = remember(state.memory, obs, now=now)
    state = state.model_copy(update={"memory": memory})
    results = evaluate(obs, memory, now=now, zone=HELSINKI)
    outcome = advance(state, results, now=now, zone=HELSINKI, wake=wake)
    return outcome.state, outcome


def test_the_first_view_of_the_database_sets_the_baseline_and_sends_nothing() -> None:
    state = _state({})

    after, outcome = _steps(state, _seen(T0905, OLD_DEAD), T0905)

    assert outcome.send == ()
    assert after == _checked(state, T0905, {}, (), 4).model_copy(
        update={"memory": state.memory.model_copy(update={"dead_base": dict(OLD_DEAD)})}
    )


def test_the_first_view_at_the_wake_check_of_a_start_sets_the_baseline() -> None:
    prepared, wake = prepare(restarted(WatchState()), now=T0904, audience=AUDIENCE)

    after, outcome = _steps(prepared, _seen(T0904, OLD_DEAD), T0904, wake=wake)

    assert wake is True
    assert outcome.send == ()
    assert after.memory.dead_base == {"enrich_item": 1, "publish_feed": 2}


def test_old_dead_jobs_never_give_a_message() -> None:
    state = _state({})
    sent: list[Outgoing] = []

    for minute in range(10):
        state, outcome = _steps(state, _seen(T0905 + 60 * minute, OLD_DEAD), T0905 + 60 * minute)
        sent += outcome.send

    assert sent == []
    assert state.outbox == ()
    assert state.memory.dead_base == {"enrich_item": 1, "publish_feed": 2}
    assert DEAD not in state.notices


# --- The notices: each cell of the table of 4.4 --------------------------------------------

BUDGET = "budget.used"
# Tue 24 Nov 2026 in Europe/Helsinki (UTC+2): T3.
T1426 = 1795523160.0
T1427 = 1795523220.0
WED0000 = 1795557600.0  # Wed 25 Nov 00:00
BUDGET_FIX = (
    "to run more today, raise UNSHELVE_LLM_DAILY_BUDGET_USD in .env, "
    "then run docker compose up -d --wait"
)
BUDGET_FOUND = Finding(
    key=BUDGET,
    problem="the daily budget of $1.00 is used ($1.0021 today)",
    fix=BUDGET_FIX,
    details=(
        "1 job waits for the next day.",
        "Nothing is lost: the job goes on after 00:00 (Europe/Helsinki).",
        "A higher budget helps only new jobs.",
    ),
)
BUDGET_CLEAR = Clear(key=BUDGET, clause="the daily budget is not used")
# The notice of T3 at 14:27, character for character.
N_BUDGET = (
    "Unshelve needs a look: the daily budget of $1.00 is used ($1.0021 today).\n"
    "1 job waits for the next day.\n"
    "Nothing is lost: the job goes on after 00:00 (Europe/Helsinki).\n"
    "A higher budget helps only new jobs.\n"
    "Fix: to run more today, raise UNSHELVE_LLM_DAILY_BUDGET_USD in .env, "
    "then run docker compose up -d --wait."
)
WAITS_BUDGET = Message(
    id=1, kind=Kind.NEEDS_A_LOOK, key=BUDGET, text=N_BUDGET, created_at=T1426, tries=2
)

# T5: the notice of the dead jobs at 10:02 and at 11:02.
T1002 = 1795507320.0
DEAD_FIX = "run docker compose logs --since 2h worker, or open the page /stats"
DEAD_CLEAR = Clear(key=DEAD, clause="no job failed for good since the last notice")


def _dead(new: int, total: int) -> Finding:
    """The finding of ``new`` publish_feed jobs above the baseline, with a total of ``total``."""
    return Finding(
        key=DEAD,
        problem=f"{new} jobs failed for good (publish_feed: {new})",
        fix=DEAD_FIX,
        facts=(("enrich_item", 1), ("publish_feed", total)),
    )


def _n_dead(new: int) -> str:
    return (
        f"Unshelve needs a look: {new} jobs failed for good (publish_feed: {new}).\n"
        "Fix: run docker compose logs --since 2h worker, or open the page /stats."
    )


WAITS_DEAD = Message(
    id=1,
    kind=Kind.NEEDS_A_LOOK,
    key=DEAD,
    text=_n_dead(3),
    created_at=T1002,
    tries=1,
    facts={"enrich_item": 1, "publish_feed": 5},
)


def _notices(
    notices: dict[str, Notice],
    outbox: tuple[Message, ...] = (),
    *,
    at: float = T1426,
    base: dict[str, int] | None = None,
) -> WatchState:
    """A state after a normal check at ``at``, with these notices and this outbox."""
    state = _state({}, outbox, at=at)
    memory = state.memory.model_copy(update={"dead_base": base})
    return state.model_copy(update={"notices": notices, "memory": memory})


def _notice_after(
    state: WatchState,
    now: float,
    notices: dict[str, Notice],
    outbox: tuple[Message, ...],
    next_id: int = 4,
) -> WatchState:
    """``state`` after a normal check at ``now``, with these notices, outbox and next id."""
    return _checked(state, now, {}, outbox, next_id).model_copy(update={"notices": notices})


def test_a_notice_about_dead_jobs_comes_at_most_once_an_hour_and_a_reminder_once_a_day() -> None:
    assert DEAD_EVERY == 3600.0
    assert REMIND_EVERY == 86400.0


def test_a_first_finding_of_a_notice_counts_seen_1_and_enqueues_nothing() -> None:
    state = _notices({})

    outcome = _advance(state, {BUDGET: BUDGET_FOUND}, T1427)

    assert outcome.state == _notice_after(state, T1427, {BUDGET: Notice(seen=1)}, ())
    assert outcome.send == ()
    assert outcome.changes == ()


def test_the_second_finding_of_the_budget_enqueues_needs_a_look_with_no_facts() -> None:
    state = _notices({BUDGET: Notice(seen=1)})

    outcome = _advance(state, {BUDGET: BUDGET_FOUND}, T1427)

    message = Message(id=4, kind=Kind.NEEDS_A_LOOK, key=BUDGET, text=N_BUDGET, created_at=T1427)
    assert outcome.state == _notice_after(
        state, T1427, {BUDGET: Notice(seen=2)}, (message,), next_id=5
    )
    assert _sent(outcome) == [(4, Kind.NEEDS_A_LOOK, BUDGET)]
    assert outcome.send[0].text == N_BUDGET
    assert outcome.changes == ()


def test_the_second_finding_of_dead_jobs_enqueues_needs_a_look_with_the_totals() -> None:
    state = _notices({DEAD: Notice(seen=1)}, at=T1002 - 60)

    outcome = _advance(state, {DEAD: _dead(3, 5)}, T1002)

    message = Message(
        id=4,
        kind=Kind.NEEDS_A_LOOK,
        key=DEAD,
        text=_n_dead(3),
        created_at=T1002,
        facts={"enrich_item": 1, "publish_feed": 5},
    )
    assert outcome.state == _notice_after(
        state, T1002, {DEAD: Notice(seen=2)}, (message,), next_id=5
    )
    assert type(outcome.state.outbox[0].facts) is dict


def test_a_notice_takes_each_text_of_its_finding() -> None:
    found = Finding(
        key=DEAD,
        problem="1 job failed for good (publish_feed: 1)",
        fix=DEAD_FIX,
        details=("The last error: cannot run git: [Errno 2] No such file or directory: 'git'.",),
        after=("An after line is never in a notice.",),
        facts=(("publish_feed", 3),),
    )

    outcome = _advance(_notices({DEAD: Notice(seen=1)}), {DEAD: found}, T1427)

    assert [message.text for message in outcome.send] == [
        "Unshelve needs a look: 1 job failed for good (publish_feed: 1).\n"
        "The last error: cannot run git: [Errno 2] No such file or directory: 'git'.\n"
        "Fix: run docker compose logs --since 2h worker, or open the page /stats."
    ]


def test_a_finding_renders_a_waiting_budget_notice_again_and_keeps_its_id_time_and_tries() -> None:
    found = Finding(
        key=BUDGET,
        problem="the daily budget of $1.00 is used ($1.0107 today)",
        fix=BUDGET_FIX,
        details=BUDGET_FOUND.details,
    )
    state = _notices({BUDGET: Notice(seen=2)}, (WAITS_BUDGET, OTHER))

    outcome = _advance(state, {BUDGET: found}, T1427)

    waits = WAITS_BUDGET.model_copy(
        update={"text": N_BUDGET.replace("$1.0021 today", "$1.0107 today")}
    )
    assert outcome.state == _notice_after(state, T1427, {BUDGET: Notice(seen=3)}, (waits, OTHER))


def test_d7_a_finding_renders_a_waiting_dead_notice_again_with_the_new_text_and_facts() -> None:
    # D7: the notice over the baseline {"publish_feed": 2} waits with the totals 5. The totals
    # grow to 7: the notice that waits says 5 jobs, and its facts are 7.
    waiting = WAITS_DEAD.model_copy(update={"facts": {"publish_feed": 5}})
    state = _notices({DEAD: Notice(seen=2)}, (waiting,), at=T1002, base={"publish_feed": 2})

    after, outcome = _steps(state, _seen(T1002 + 60, (("publish_feed", 7),)), T1002 + 60)

    assert after.outbox == (
        waiting.model_copy(update={"text": _n_dead(5), "facts": {"publish_feed": 7}}),
    )
    assert [message.id for message in outcome.send] == [1]
    assert after.notices == {DEAD: Notice(seen=3)}
    assert after.memory.dead_base == {"publish_feed": 2}


def test_d7_the_delivery_of_the_merged_notice_moves_the_baseline_to_its_facts() -> None:
    waiting = WAITS_DEAD.model_copy(update={"facts": {"publish_feed": 5}})
    state = _notices({DEAD: Notice(seen=2)}, (waiting,), at=T1002, base={"publish_feed": 2})
    after, _ = _steps(state, _seen(T1002 + 60, (("publish_feed", 7),)), T1002 + 60)

    delivered = record(after, 1, Delivery.SENT, now=T1002 + 61, zone=HELSINKI)

    assert delivered.memory.dead_base == {"publish_feed": 7}
    assert delivered.outbox == ()


@pytest.mark.parametrize(
    ("notice", "now"),
    [
        pytest.param(
            Notice(seen=2, last_at=T1426 - 600, last_day="2026-11-24"), T1427, id="the same date"
        ),
        pytest.param(
            Notice(seen=5, last_at=WED0000 - 3600, last_day="2026-11-24"),
            WED0000 - 1,
            id="23:59:59",
        ),
        pytest.param(
            Notice(seen=5, last_at=WED0000 - 3600, last_day="2026-11-24"),
            math.nextafter(WED0000, 0.0),
            id="the last float before 00:00",
        ),
    ],
)
def test_the_budget_gate_is_closed_on_the_local_date_of_the_last_delivery(
    notice: Notice, now: float
) -> None:
    state = _notices({BUDGET: notice}, at=now - 60)

    outcome = _advance(state, {BUDGET: BUDGET_FOUND}, now)

    assert outcome.state == _notice_after(
        state, now, {BUDGET: notice.model_copy(update={"seen": notice.seen + 1})}, ()
    )


@pytest.mark.parametrize(
    ("notice", "now"),
    [
        pytest.param(Notice(seen=1), T1427, id="no delivery yet"),
        pytest.param(
            Notice(seen=5, last_at=WED0000 - 3600, last_day="2026-11-24"), WED0000, id="00:00"
        ),
        pytest.param(
            Notice(seen=1, last_at=T1427 - 86400, last_day="2026-11-23"),
            T1427,
            id="the day before",
        ),
    ],
)
def test_the_budget_gate_opens_on_a_new_local_date(notice: Notice, now: float) -> None:
    state = _notices({BUDGET: notice}, at=now - 60)

    outcome = _advance(state, {BUDGET: BUDGET_FOUND}, now)

    assert [message.key for message in outcome.state.outbox] == [BUDGET]
    assert outcome.state.notices == {BUDGET: notice.model_copy(update={"seen": notice.seen + 1})}


# The end of summer time: Sun 25 Oct 2026 has 25 h in Europe/Helsinki.
SAT2359 = 1792875540.0  # Sat 24 Oct 23:59 (UTC+3)
SUN0000 = 1792875600.0
SUN0001 = 1792875660.0
SUN0030 = 1792877400.0  # Sun 25 Oct 00:30 (UTC+3)
SUN2329 = 1792963740.0
SUN2330 = 1792963800.0  # Sun 25 Oct 23:30 (UTC+2)
MON0000 = 1792965600.0  # Mon 26 Oct 00:00 (UTC+2)


def _deliver(state: WatchState, now: float, results: dict[str, Result]) -> tuple[WatchState, bool]:
    """A normal check at ``now``, and the delivery of each message at ``now``. True if a notice
    of the budget was delivered."""
    outcome = _advance(state, results, now)
    state = outcome.state
    for message in outcome.send:
        state = record(state, message.id, Delivery.SENT, now=now, zone=HELSINKI)
    return state, any(message.key == BUDGET for message in outcome.send)


def test_d6_the_dst_day_gives_one_budget_notice_also_86400_s_later() -> None:
    state = _notices({BUDGET: Notice(seen=1)}, at=SUN0030 - 60)

    state, first = _deliver(state, SUN0030, {BUDGET: BUDGET_FOUND})
    state, _ = _deliver(state, SUN0030 + 60, {BUDGET: BUDGET_CLEAR})
    state, before = _deliver(state, SUN2329, {BUDGET: BUDGET_FOUND})
    state, second = _deliver(state, SUN2330, {BUDGET: BUDGET_FOUND})
    state, monday = _deliver(state, MON0000, {BUDGET: BUDGET_FOUND})

    assert SUN2330 - SUN0030 == 86400.0
    assert (first, before, second, monday) == (True, False, False, True)
    assert state.notices[BUDGET] == Notice(seen=3, last_at=MON0000, last_day="2026-10-26")


def test_d6_a_budget_notice_at_2359_and_one_at_0001_are_both_delivered() -> None:
    unknown = Unknown(key=BUDGET, why="the watcher cannot read the database")
    state = _notices({BUDGET: Notice(seen=1)}, at=SAT2359 - 60)

    state, first = _deliver(state, SAT2359, {BUDGET: BUDGET_FOUND})
    day = state.notices[BUDGET].last_day
    state, midnight = _deliver(state, SUN0000, {BUDGET: unknown})
    state, second = _deliver(state, SUN0001, {BUDGET: BUDGET_FOUND})

    assert (first, midnight, second) == (True, False, True)
    assert (day, state.notices[BUDGET].last_day) == ("2026-10-24", "2026-10-25")


@pytest.mark.parametrize(
    ("since", "enqueued"),
    [
        pytest.param(1800.0, False, id="1800 s"),
        pytest.param(3599.0, False, id="3599 s"),
        pytest.param(3600.0, True, id="3600 s"),
        pytest.param(3601.0, True, id="3601 s"),
    ],
)
def test_the_dead_gate_opens_3600_s_after_the_last_delivery(since: float, enqueued: bool) -> None:
    notice = Notice(seen=1, last_at=T1002, last_day="2026-11-24")
    state = _notices({DEAD: notice}, at=T1002 + since - 60)

    outcome = _advance(state, {DEAD: _dead(2, 7)}, T1002 + since)

    assert [message.key for message in outcome.state.outbox] == ([DEAD] if enqueued else [])
    assert outcome.state.notices == {DEAD: notice.model_copy(update={"seen": 2})}


def test_the_dead_gate_stays_closed_while_its_last_delivery_is_in_the_future() -> None:
    # The clock went back 1 h. The jobs stay above the baseline, so no count is lost.
    notice = Notice(seen=4, last_at=T1002, last_day="2026-11-24")
    state = _notices({DEAD: notice}, at=T1002 - 3600)

    outcome = _advance(state, {DEAD: _dead(2, 7)}, T1002 - 3540)

    assert outcome.state.outbox == ()


def test_the_dead_gate_stays_closed_2_h_after_the_clock_went_back() -> None:
    # The notice went out at 10:02, and then the clock went back 2 h. At 08:11 by the new clock,
    # the last delivery is 6660 s in the future. The gate opens 3600 s after the delivery, at
    # 11:02 by the new clock, not 3600 s after 10:02 in each direction.
    notice = Notice(seen=1, last_at=T1002, last_day="2026-11-24")
    state = _notices({DEAD: notice}, at=T1002 - 6720)

    outcome = _advance(state, {DEAD: _dead(2, 7)}, T1002 - 6660)

    assert outcome.state == _notice_after(
        state, T1002 - 6660, {DEAD: notice.model_copy(update={"seen": 2})}, ()
    )


def test_after_the_clock_went_back_over_midnight_the_earlier_date_has_its_own_budget_notice() -> (
    None
):
    # The gate compares the local dates: a delivery on Wed does not close Tue. So a clock that
    # goes back over midnight can give a second notice on one date (the spec of m6-7c, I5 holds
    # for each run of the clock with no step back).
    notice = Notice(seen=3, last_at=WED0000 + 300, last_day="2026-11-25")
    state = _notices({BUDGET: notice}, at=WED0000 - 660)

    outcome = _advance(state, {BUDGET: BUDGET_FOUND}, WED0000 - 600)

    assert [message.key for message in outcome.state.outbox] == [BUDGET]


def test_a_clear_on_a_notice_with_no_record_keeps_no_record() -> None:
    state = _notices({}, (OTHER,))

    outcome = _advance(state, {BUDGET: BUDGET_CLEAR, DEAD: DEAD_CLEAR}, T1427)

    assert outcome.state == _notice_after(state, T1427, {}, (OTHER,))


def test_a_clear_drops_a_waiting_budget_notice_and_sets_seen_0() -> None:
    notice = Notice(seen=4, last_at=T1426 - 86400, last_day="2026-11-23")
    state = _notices({BUDGET: notice}, (WAITS_BUDGET, OTHER))

    outcome = _advance(state, {BUDGET: BUDGET_CLEAR}, T1427)

    assert outcome.state == _notice_after(
        state, T1427, {BUDGET: notice.model_copy(update={"seen": 0})}, (OTHER,)
    )
    assert outcome.changes == ()


def test_a_clear_keeps_a_waiting_dead_notice_and_sets_seen_0() -> None:
    # The jobs stay dead, so the notice still goes out.
    state = _notices({DEAD: Notice(seen=4)}, (WAITS_DEAD, OTHER), at=T1002)

    outcome = _advance(state, {DEAD: DEAD_CLEAR}, T1002 + 60)

    assert outcome.state == _notice_after(
        state, T1002 + 60, {DEAD: Notice(seen=0)}, (WAITS_DEAD, OTHER)
    )
    assert [message.id for message in outcome.send] == [1, 3]


@pytest.mark.parametrize(
    ("notices", "outbox"),
    [
        pytest.param({BUDGET: Notice(seen=1)}, (OTHER,), id="budget, seen 1"),
        pytest.param(
            {BUDGET: Notice(seen=3, last_at=T1426 - 86400, last_day="2026-11-23")},
            (WAITS_BUDGET, OTHER),
            id="budget, waits",
        ),
        pytest.param(
            {DEAD: Notice(seen=2, last_at=T1002, last_day="2026-11-24")},
            (OTHER,),
            id="dead, gate closed",
        ),
        pytest.param({DEAD: Notice(seen=3)}, (WAITS_DEAD,), id="dead, waits"),
    ],
)
@pytest.mark.parametrize("unknown", [True, False], ids=["unknown", "no result"])
def test_an_unknown_changes_no_notice_and_no_message(
    notices: dict[str, Notice], outbox: tuple[Message, ...], unknown: bool
) -> None:
    state = _notices(notices, outbox, base={"publish_feed": 2})
    results: dict[str, Result] = (
        {key: Unknown(key=key, why="the watcher cannot read the database") for key in notices}
        if unknown
        else {}
    )

    outcome = _advance(state, results, T1427)

    assert outcome.state == _notice_after(state, T1427, notices, outbox)


def test_a_notice_waits_once_also_when_its_gate_opens_again() -> None:
    # The notice of 10:02 failed, so it still waits at 11:02: the open gate adds no second one.
    notice = Notice(seen=60, last_at=T1002 - 3600, last_day="2026-11-24")
    state = _notices({DEAD: notice}, (WAITS_DEAD,), at=T1002 + 3540)

    outcome = _advance(state, {DEAD: _dead(5, 7)}, T1002 + 3600)

    assert [message.id for message in outcome.state.outbox] == [1]
    assert outcome.state.next_id == 4


def test_a_finding_renders_a_waiting_notice_again_also_while_its_gate_is_closed() -> None:
    # The notice of 10:02 was delivered. The next one went into the outbox at 11:03, and its send
    # failed. Then the clock went back about 1 h: at 10:20:40 the gate is closed again, but the
    # notice that waits still gets the newest text and facts.
    notice = Notice(seen=1, last_at=T1002, last_day="2026-11-24")
    waiting = Message(
        id=3,
        kind=Kind.NEEDS_A_LOOK,
        key=DEAD,
        text=_n_dead(2),
        created_at=T1002 + 3660,
        tries=2,
        facts={"enrich_item": 1, "publish_feed": 4},
    )
    state = _notices({DEAD: notice}, (waiting,), at=T1002 + 1060, base={"publish_feed": 2})

    outcome = _advance(state, {DEAD: _dead(5, 7)}, T1002 + 1120)

    rendered = waiting.model_copy(
        update={"text": _n_dead(5), "facts": {"enrich_item": 1, "publish_feed": 7}}
    )
    assert outcome.state == _notice_after(
        state, T1002 + 1120, {DEAD: notice.model_copy(update={"seen": 2})}, (rendered,)
    )
    assert outcome.send == (Outgoing(id=3, kind=Kind.NEEDS_A_LOOK, key=DEAD, text=_n_dead(5)),)


# Wed 25 Nov 2026 in Europe/Helsinki: the first checks after a sleep.
WED0700 = 1795582800.0
WED0701 = 1795582860.0
# The notice of the budget of Wed, character for character.
N_BUDGET_WED = (
    "Unshelve needs a look: the daily budget of $1.00 is used ($1.0042 today).\n"
    "3 jobs wait for the next day.\n"
    "Nothing is lost: the jobs go on after 00:00 (Europe/Helsinki).\n"
    "A higher budget helps only new jobs.\n"
    "Fix: to run more today, raise UNSHELVE_LLM_DAILY_BUDGET_USD in .env, "
    "then run docker compose up -d --wait."
)


def test_the_first_finding_after_a_wake_check_renders_a_waiting_budget_notice_again() -> None:
    # The notice of Tue ($1.0021) failed two times, and then the computer slept. The wake check
    # at Wed 07:00 set seen 0. The normal check at 07:01 sends the notice that waits, so the
    # notice gets the text of its finding: $1.0042 and 3 jobs, the numbers of Wed.
    found = Finding(
        key=BUDGET,
        problem="the daily budget of $1.00 is used ($1.0042 today)",
        fix=BUDGET_FIX,
        details=(
            "3 jobs wait for the next day.",
            "Nothing is lost: the jobs go on after 00:00 (Europe/Helsinki).",
            "A higher budget helps only new jobs.",
        ),
    )
    state = _notices({BUDGET: Notice(seen=0)}, (WAITS_BUDGET, OTHER), at=WED0700)

    outcome = _advance(state, {BUDGET: found}, WED0701)

    waits = WAITS_BUDGET.model_copy(update={"text": N_BUDGET_WED})
    assert outcome.state == _notice_after(state, WED0701, {BUDGET: Notice(seen=1)}, (waits, OTHER))
    assert outcome.send == (
        Outgoing(id=1, kind=Kind.NEEDS_A_LOOK, key=BUDGET, text=N_BUDGET_WED),
        Outgoing(id=3, kind=Kind.NEEDS_A_LOOK, key="web.down", text=OTHER.text),
    )


def test_the_first_finding_after_a_restart_renders_a_waiting_dead_notice_again() -> None:
    # The notice of 3 jobs (the totals 5) waits, and the watcher starts again. After the wake
    # check, the first finding counts 4 jobs: the notice that waits gets its text and the
    # totals 6 as its facts, so its delivery moves the baseline past each of the 4 jobs.
    notice = Notice(seen=0, last_at=T1002 - 7200, last_day="2026-11-24")
    state = _notices({DEAD: notice}, (WAITS_DEAD,), at=T1002 + 120, base={"publish_feed": 2})

    outcome = _advance(state, {DEAD: _dead(4, 6)}, T1002 + 180)

    rendered = WAITS_DEAD.model_copy(
        update={"text": _n_dead(4), "facts": {"enrich_item": 1, "publish_feed": 6}}
    )
    assert outcome.state == _notice_after(
        state, T1002 + 180, {DEAD: notice.model_copy(update={"seen": 1})}, (rendered,)
    )
    assert outcome.send == (Outgoing(id=1, kind=Kind.NEEDS_A_LOOK, key=DEAD, text=_n_dead(4)),)


def test_a_notice_never_gets_fine_again_and_opens_no_alert() -> None:
    state = _notices({BUDGET: Notice(seen=1), DEAD: Notice(seen=1)})

    first = _advance(state, {BUDGET: BUDGET_FOUND, DEAD: _dead(3, 5)}, T1427)
    second = _advance(first.state, {BUDGET: BUDGET_CLEAR, DEAD: DEAD_CLEAR}, T1427 + 60)
    third = _advance(second.state, {BUDGET: BUDGET_CLEAR, DEAD: DEAD_CLEAR}, T1427 + 120)

    assert third.state.alerts == {}
    assert [message.kind for message in third.state.outbox] == [Kind.NEEDS_A_LOOK]
    assert first.changes == second.changes == third.changes == ()


def test_a_wake_check_resets_seen_of_each_notice_and_sends_no_waiting_notice() -> None:
    state = _notices({BUDGET: Notice(seen=4), DEAD: Notice(seen=1)}, (WAITS_DEAD,), at=T2258)

    night, wake, outcome = _check(state, T0700, {BUDGET: BUDGET_FOUND, DEAD: _dead(3, 5)})
    day, _, later = _check(night, T0701, {BUDGET: BUDGET_FOUND, DEAD: _dead(3, 5)})

    assert wake is True
    assert outcome.send == ()
    assert outcome.state.notices == {BUDGET: Notice(seen=0), DEAD: Notice(seen=0)}
    assert _sent(later) == [(1, Kind.NEEDS_A_LOOK, DEAD)]
    assert day.notices[BUDGET] == Notice(seen=1)


def test_a_finding_at_the_wake_check_does_not_count_for_a_notice() -> None:
    state = _notices({}, at=T2258)
    sent: list[list[tuple[int, Kind, str | None]]] = []

    for now in (T0700, T0701, T0702):
        state, _, outcome = _check(state, now, {BUDGET: BUDGET_FOUND})
        sent.append(_sent(outcome))

    assert sent == [[], [], [(4, Kind.NEEDS_A_LOOK, BUDGET)]]


def test_a_restart_keeps_the_gate_of_a_notice() -> None:
    notice = Notice(seen=2, last_at=T1426 - 600, last_day="2026-11-24")
    state = restarted(_notices({BUDGET: notice}))

    state, _, first = _check(state, T1427, {BUDGET: BUDGET_FOUND})
    state, _, second = _check(state, T1427 + 60, {BUDGET: BUDGET_FOUND})
    state, _, third = _check(state, T1427 + 120, {BUDGET: BUDGET_FOUND})

    assert first.send == second.send == third.send == ()
    assert state.notices[BUDGET].last_day == "2026-11-24"


# --- record of a notice -------------------------------------------------------------------


@pytest.mark.parametrize("delivery", [Delivery.SENT, Delivery.LOGGED])
def test_a_delivered_budget_notice_sets_the_time_and_the_local_date(delivery: Delivery) -> None:
    notice = Notice(seen=2, last_at=T1426 - 86400, last_day="2026-11-23")
    state = _notices({BUDGET: notice}, (WAITS_BUDGET, OTHER), base={"publish_feed": 2})

    delivered = record(state, 1, delivery, now=T1427, zone=HELSINKI)

    assert delivered == state.model_copy(
        update={
            "outbox": (OTHER,),
            "notices": {BUDGET: Notice(seen=2, last_at=T1427, last_day="2026-11-24")},
        }
    )
    assert type(delivered.notices[BUDGET].last_at) is float


@pytest.mark.parametrize("delivery", [Delivery.SENT, Delivery.LOGGED])
def test_a_delivered_dead_notice_moves_the_baseline_to_its_facts(delivery: Delivery) -> None:
    state = _notices({DEAD: Notice(seen=2)}, (WAITS_DEAD,), at=T1002, base={"publish_feed": 2})

    delivered = record(state, 1, delivery, now=T1002, zone=HELSINKI)

    assert delivered == state.model_copy(
        update={
            "outbox": (),
            "notices": {DEAD: Notice(seen=2, last_at=T1002, last_day="2026-11-24")},
            "memory": state.memory.model_copy(
                update={"dead_base": {"enrich_item": 1, "publish_feed": 5}}
            ),
        }
    )
    assert type(delivered.memory.dead_base) is dict


def test_a_delivered_dead_notice_sets_the_baseline_to_its_facts_alone() -> None:
    # The baseline holds fetch_item 4, and the facts of the message do not hold fetch_item. The
    # baseline becomes the facts, not the old baseline with the facts over it.
    state = _notices(
        {DEAD: Notice(seen=2)},
        (WAITS_DEAD,),
        at=T1002,
        base={"fetch_item": 4, "publish_feed": 2},
    )

    delivered = record(state, 1, Delivery.SENT, now=T1002, zone=HELSINKI)

    assert delivered.memory.dead_base == {"enrich_item": 1, "publish_feed": 5}


def test_a_failed_notice_adds_1_to_tries_and_moves_no_gate_and_no_baseline() -> None:
    state = _notices({DEAD: Notice(seen=2)}, (WAITS_DEAD,), at=T1002, base={"publish_feed": 2})

    failed = record(state, 1, Delivery.FAILED, now=T1002, zone=HELSINKI)

    assert failed == state.model_copy(
        update={"outbox": (WAITS_DEAD.model_copy(update={"tries": 2}),)}
    )


def test_a_second_record_of_a_delivered_notice_changes_nothing() -> None:
    state = _notices({DEAD: Notice(seen=2)}, (WAITS_DEAD,), at=T1002, base={"publish_feed": 2})
    delivered = record(state, 1, Delivery.SENT, now=T1002, zone=HELSINKI)

    again = record(delivered, 1, Delivery.SENT, now=T1002 + 3600, zone=HELSINKI)

    assert again == delivered


def test_a_delivered_notice_with_no_record_gets_one() -> None:
    # A state file can hold such a message.
    state = _notices({}, (WAITS_BUDGET,))

    delivered = record(state, 1, Delivery.SENT, now=T1427, zone=HELSINKI)

    assert delivered.notices == {BUDGET: Notice(seen=0, last_at=T1427, last_day="2026-11-24")}


def test_each_time_that_record_sets_is_a_float_also_for_a_whole_number() -> None:
    # The file writes 1795523220 for a whole number, and 1795523220.0 for a float.
    reminder = Message(id=4, kind=Kind.REMINDER, key=None, text=R_WED0205, created_at=WED0205)
    state = _notices({}, (WAITS_BUDGET, WAITS_DEAD.model_copy(update={"id": 2}), reminder))
    whole = 1795523220

    for message_id in (1, 2, 4):
        state = record(state, message_id, Delivery.SENT, now=whole, zone=HELSINKI)

    assert [type(notice.last_at) for notice in state.notices.values()] == [float, float]
    assert type(state.reminder_at) is float
    assert '"last_at":1795523220.0' in dumps(state)
    assert '"reminder_at":1795523220.0' in dumps(state)


@pytest.mark.parametrize(
    ("now", "day"),
    [
        pytest.param(WED0000 - 1, "2026-11-24", id="23:59:59"),
        pytest.param(math.nextafter(WED0000, 0.0), "2026-11-24", id="the last float before 00:00"),
        pytest.param(WED0000, "2026-11-25", id="00:00"),
        pytest.param(SUN0030, "2026-10-25", id="00:30 in summer time"),
        pytest.param(SUN2330, "2026-10-25", id="23:30 of the day with 25 h"),
    ],
)
def test_the_local_date_of_a_delivery_is_the_date_of_its_whole_second(now: float, day: str) -> None:
    delivered = record(_notices({}, (WAITS_BUDGET,)), 1, Delivery.SENT, now=now, zone=HELSINKI)

    assert delivered.notices[BUDGET].last_day == day


def test_the_local_date_comes_from_the_zone() -> None:
    # 23:30 in Helsinki is 21:30 in UTC, and 00:30 in Helsinki is 22:30 of the day before.
    delivered = record(
        _notices({}, (WAITS_BUDGET,)), 1, Delivery.SENT, now=SUN0030, zone=ZoneInfo("UTC")
    )

    assert delivered.notices[BUDGET].last_day == "2026-10-24"


# --- D5: the reminder ---------------------------------------------------------------------

# The alert of the model opened at Tue 02:05, and its "needs a look" was delivered at 02:05.
WED0205 = 1795565100.0  # Wed 25 Nov 02:05
WED0505 = 1795575900.0
THU0205 = 1795651500.0  # Thu 26 Nov 02:05
THU0505 = 1795662300.0
MODEL_OPEN = Alert(
    phase=Phase.OPEN,
    opened_at=T0205,
    delivered_at=T0205,
    told=True,
    problem=MODEL_FOUND.problem,
    fix=MODEL_FOUND.fix,
)
R_WED0205 = (
    "Unshelve reminder: 1 alert still open.\n"
    "- Open since Tue 24 Nov 02:05 (1 d): the Claude API refuses the key "
    "(401 authentication_error). Fix: put a working ANTHROPIC_API_KEY into .env, run docker "
    "compose up -d --wait, then run docker compose exec worker unshelve llm check."
)


def _reminders(state: WatchState, now: float) -> list[Message]:
    return [m for m in _advance(state, {}, now).state.outbox if m.kind == Kind.REMINDER]


@pytest.mark.parametrize(
    ("since", "due"),
    [
        pytest.param(86399.0, False, id="86399 s"),
        pytest.param(86400.0, True, id="86400 s"),
        pytest.param(86401.0, True, id="86401 s"),
    ],
)
def test_the_reminder_is_due_86400_s_after_the_first_delivery(since: float, due: bool) -> None:
    state = _state({MODEL: MODEL_OPEN}, at=T0205 + since - 60)

    reminders = _reminders(state, T0205 + since)

    assert len(reminders) == (1 if due else 0)


def test_the_reminder_lists_the_open_alert_with_its_newest_texts() -> None:
    state = _state({MODEL: MODEL_OPEN}, (OTHER,), at=WED0205 - 60)

    outcome = _advance(state, {}, WED0205)

    reminder = Message(id=4, kind=Kind.REMINDER, key=None, text=R_WED0205, created_at=WED0205)
    assert outcome.state == _checked(state, WED0205, {MODEL: MODEL_OPEN}, (OTHER, reminder), 5)
    assert _sent(outcome) == [(3, Kind.NEEDS_A_LOOK, "web.down"), (4, Kind.REMINDER, None)]


def test_the_base_of_the_reminder_is_the_delivery_not_the_opening() -> None:
    # The "needs a look" failed for 3 h: the first reminder is due 24 h after its delivery.
    alert = MODEL_OPEN.model_copy(update={"delivered_at": T0205 + 10800})
    state = _state({MODEL: alert}, at=WED0205 - 60)

    assert _reminders(state, WED0205) == []
    assert len(_reminders(state, WED0505)) == 1


def test_d5_a_reminder_that_failed_for_3_h_sets_the_base_at_its_delivery() -> None:
    state = _state({MODEL: MODEL_OPEN}, at=WED0205 - 60)
    outcome = _advance(state, {}, WED0205)
    state = record(outcome.state, 4, Delivery.FAILED, now=WED0205, zone=HELSINKI)
    for hour in (1, 2):
        outcome = _advance(state, {}, WED0205 + 3600 * hour)
        state = record(outcome.state, 4, Delivery.FAILED, now=WED0205 + 3600 * hour, zone=HELSINKI)
    outcome = _advance(state, {}, WED0505)
    delivered = record(outcome.state, 4, Delivery.SENT, now=WED0505, zone=HELSINKI)

    assert [message.text for message in outcome.send] == [R_WED0205.replace("(1 d)", "(1 d 3 h)")]
    assert outcome.state.outbox[0].tries == 3
    assert outcome.state.outbox[0].created_at == WED0205
    assert delivered.reminder_at == WED0505
    assert delivered.outbox == ()
    assert _reminders(delivered, THU0205) == []
    assert _reminders(delivered, THU0505 - 1) == []
    assert [message.text for message in _reminders(delivered, THU0505)] == [
        R_WED0205.replace("(1 d)", "(2 d 3 h)")
    ]


@pytest.mark.parametrize("delivery", [Delivery.SENT, Delivery.LOGGED])
def test_a_delivered_reminder_sets_reminder_at(delivery: Delivery) -> None:
    reminder = Message(id=4, kind=Kind.REMINDER, key=None, text=R_WED0205, created_at=WED0205)
    state = _state({MODEL: MODEL_OPEN}, (reminder, OTHER), next_id=5, at=WED0205)

    delivered = record(state, 4, delivery, now=WED0205 + 30, zone=HELSINKI)

    assert delivered == state.model_copy(update={"outbox": (OTHER,), "reminder_at": WED0205 + 30})


def test_the_base_is_the_later_of_the_last_reminder_and_the_first_delivery() -> None:
    # The last reminder went out before this alert opened: the base is the delivery of its
    # "needs a look".
    old = _state({MODEL: MODEL_OPEN}, at=WED0205 - 60).model_copy(
        update={"reminder_at": T0205 - 86400 * 3}
    )
    # A later reminder is the base.
    late = old.model_copy(update={"reminder_at": T0205 + 3600})

    assert len(_reminders(old, WED0205)) == 1
    assert _reminders(late, WED0205) == []
    assert len(_reminders(late, WED0205 + 3600)) == 1


def test_a_reminder_of_an_old_episode_does_not_make_a_new_alert_due_at_once() -> None:
    # The last reminder went out 3 days before the "needs a look" of this alert was delivered at
    # 02:05. The base is the delivery, so the check 60 s later puts no reminder into the outbox.
    state = _state({MODEL: MODEL_OPEN}, at=T0205).model_copy(
        update={"reminder_at": T0205 - 86400 * 3}
    )

    assert _reminders(state, T0205 + 60) == []
    assert _reminders(state, WED0205 - 1) == []
    assert [message.text for message in _reminders(state, WED0205)] == [R_WED0205]


def test_the_base_is_the_first_delivery_among_the_open_alerts() -> None:
    later = OPEN.model_copy(update={"delivered_at": WED0205 - 60, "told": True})
    state = _state({MODEL: MODEL_OPEN, KEY: later}, at=WED0205 - 60)

    reminders = _reminders(state, WED0205)

    assert len(reminders) == 1
    assert reminders[0].text.startswith("Unshelve reminder: 2 alerts still open.\n")


def test_the_reminder_lists_the_open_and_closing_alerts_in_the_order_of_their_opening() -> None:
    alerts = {
        "web.down": Alert(
            phase=Phase.CLOSING,
            clear=1,
            opened_at=T0905,
            delivered_at=T0905,
            problem="the web app takes no connection on port 3000",
            fix="run docker compose ps",
        ),
        MODEL: MODEL_OPEN,
        KEY: CLOSED,
        BOT: Alert(phase=Phase.PENDING, seen=1, problem=BOT_PROBLEM, fix=BOT_FIX),
    }
    state = _state(alerts, at=WED0205 - 60)

    reminders = _reminders(state, WED0205)

    assert [message.text for message in reminders] == [
        "Unshelve reminder: 2 alerts still open.\n"
        "- Open since Tue 24 Nov 02:05 (1 d): the Claude API refuses the key "
        "(401 authentication_error). Fix: put a working ANTHROPIC_API_KEY into .env, run docker "
        "compose up -d --wait, then run docker compose exec worker unshelve llm check.\n"
        "- Open since Tue 24 Nov 09:05 (17 h): the web app takes no connection on port 3000. "
        "Fix: run docker compose ps."
    ]


def test_the_reminder_lists_an_open_alert_whose_needs_a_look_was_not_delivered() -> None:
    # The "needs a look" of the web app (OTHER) failed, and it still waits. The reminder lists
    # each open alert, also this one: the delivery of the model alert made the reminder due.
    web = Alert(
        phase=Phase.OPEN,
        opened_at=T0904,
        problem="the web app takes no connection on port 3000",
        fix="run docker compose ps",
    )
    state = _state({MODEL: MODEL_OPEN, "web.down": web}, (OTHER,), at=WED0205 - 60)

    outcome = _advance(state, {}, WED0205)

    reminder = Message(
        id=4,
        kind=Kind.REMINDER,
        key=None,
        text="Unshelve reminder: 2 alerts still open.\n"
        "- Open since Tue 24 Nov 02:05 (1 d): the Claude API refuses the key "
        "(401 authentication_error). Fix: put a working ANTHROPIC_API_KEY into .env, run docker "
        "compose up -d --wait, then run docker compose exec worker unshelve llm check.\n"
        "- Open since Tue 24 Nov 09:04 (17 h 1 min): the web app takes no connection on port "
        "3000. Fix: run docker compose ps.",
        created_at=WED0205,
    )
    assert outcome.state == _checked(
        state, WED0205, {MODEL: MODEL_OPEN, "web.down": web}, (OTHER, reminder), 5
    )


def test_no_reminder_while_no_open_alert_was_delivered() -> None:
    alert = MODEL_OPEN.model_copy(update={"delivered_at": None, "told": False})

    assert _reminders(_state({MODEL: alert}, at=THU0205), THU0205 + 60) == []
    assert _reminders(_state({KEY: CLOSED}, at=THU0205), THU0205 + 60) == []


def test_a_waiting_reminder_gets_the_newest_text_and_keeps_its_id_time_and_tries() -> None:
    old = Message(
        id=1,
        kind=Kind.REMINDER,
        key=None,
        text="Unshelve reminder: old",
        created_at=WED0205,
        tries=2,
    )
    state = _state({MODEL: MODEL_OPEN}, (old,), at=WED0505 - 60)

    outcome = _advance(state, {}, WED0505)

    assert outcome.state.outbox == (
        old.model_copy(update={"text": R_WED0205.replace("(1 d)", "(1 d 3 h)")}),
    )
    assert outcome.state.next_id == 4


def test_a_waiting_reminder_is_dropped_when_the_last_alert_closes() -> None:
    old = Message(id=1, kind=Kind.REMINDER, key=None, text=R_WED0205, created_at=WED0205)
    closing = MODEL_OPEN.model_copy(update={"phase": Phase.CLOSING, "clear": 1})
    state = _state({MODEL: closing}, (old,), at=WED0205)

    outcome = _advance(state, {MODEL: MODEL_CLEAR}, WED0205 + 60)

    assert [message.kind for message in outcome.state.outbox] == [Kind.FINE_AGAIN]
    assert outcome.state.reminder_at is None


def test_an_alert_with_no_opening_time_is_listed_as_open_since_now() -> None:
    # A state file can hold such an alert. The check must not raise.
    alert = MODEL_OPEN.model_copy(update={"opened_at": None})

    reminders = _reminders(_state({MODEL: alert}, at=WED0205 - 60), WED0205)

    assert reminders[0].text.splitlines()[1].startswith("- Open since 02:05 (0 s): ")


def test_a_wake_check_enqueues_no_reminder_and_the_next_normal_check_does() -> None:
    state = _state({MODEL: MODEL_OPEN}, at=WED0205 - 3600)

    state, wake, outcome = _check(state, WED0205, {})
    state, _, later = _check(state, WED0205 + 60, {})

    assert wake is True
    assert outcome.state.outbox == ()
    assert _sent(later) == [(4, Kind.REMINDER, None)]
    assert state.reminder_at == WED0205 + 60.2


# --- D8: ping_verdict (T14) ---------------------------------------------------------------

T0935 = 1795505700.0  # Tue 24 Nov 09:35


def _verdict(alerts: dict[str, Alert], now: float, **times: float | None) -> PingVerdict:
    """The verdict of a state with these alerts after a normal check at ``now`` - 30 s, unless
    ``times`` gives other times."""
    state = _state(alerts, at=now - 30).model_copy(update=times)
    return ping_verdict(state, now=now)


def test_an_untold_alert_and_a_blind_watcher_fail_the_ping_after_1800_s() -> None:
    assert TELL_WITHIN == 1800.0


def test_d8_a_logged_needs_a_look_is_untold_after_1801_s_and_the_loop_sees_it_at_0936() -> None:
    # T14: log mode. The worker alert opens at 09:05:00, and its "needs a look" goes to the log.
    state = _state({KEY: PENDING}, at=T0904)
    verdicts: list[tuple[str, PingVerdict]] = []
    state, _, outcome = _check(state, T0905, {KEY: _found(5)}, delivery=Delivery.LOGGED)
    for minute in range(1, 33):
        now = T0905 + 60 * minute
        state, _, _ = _check(state, now, {KEY: _found(5 + minute)}, delivery=Delivery.LOGGED)
        verdicts.append((_clock(now), ping_verdict(state, now=now)))

    assert _sent(outcome) == [(4, Kind.NEEDS_A_LOOK, KEY)]
    assert state.alerts[KEY].delivered_at == T0905 + 0.2
    assert state.alerts[KEY].told is False
    assert ping_verdict(state, now=T0935) == PingVerdict(ok=True, untold=(), blind=False)
    assert ping_verdict(state, now=T0935 + 1) == PingVerdict(ok=False, untold=(KEY,), blind=False)
    assert [at for at, verdict in verdicts if not verdict.ok][:1] == ["09:36:00"]


@pytest.mark.parametrize(
    ("since", "untold"),
    [
        pytest.param(1800.0, (), id="1800 s"),
        pytest.param(1801.0, (KEY,), id="1801 s"),
    ],
)
@pytest.mark.parametrize(
    "alert",
    [
        pytest.param(OPEN, id="open, not delivered"),
        pytest.param(OPEN.model_copy(update={"delivered_at": T0905}), id="open, logged"),
        pytest.param(CLOSING.model_copy(update={"told": False}), id="closing, logged"),
    ],
)
def test_an_open_or_closing_alert_that_nobody_got_is_untold_after_1800_s(
    alert: Alert, since: float, untold: tuple[str, ...]
) -> None:
    verdict = _verdict({KEY: alert}, T0905 + since)

    assert verdict == PingVerdict(ok=untold == (), untold=untold, blind=False)


@pytest.mark.parametrize(
    "alert",
    [
        pytest.param(DELIVERED, id="open, told"),
        pytest.param(CLOSING, id="closing, told"),
        pytest.param(CLOSED.model_copy(update={"told": False}), id="closed"),
        pytest.param(PENDING, id="pending"),
    ],
)
def test_a_told_closed_or_pending_alert_is_never_untold(alert: Alert) -> None:
    assert _verdict({KEY: alert}, T0905 + 86400).untold == ()


def test_an_open_alert_with_no_opening_time_is_untold() -> None:
    alert = OPEN.model_copy(update={"opened_at": None})

    assert _verdict({KEY: alert}, T0905).untold == (KEY,)


def test_the_untold_keys_are_sorted() -> None:
    verdict = _verdict({KEY: OPEN, BOT: OPEN, MODEL: OPEN}, T0905 + 3600)

    assert verdict.untold == (BOT, MODEL, KEY)


def test_a_notice_is_never_untold() -> None:
    # A notice opens no alert. Its message waits for hours here, and the ping is still ok.
    state = _notices({BUDGET: Notice(seen=90)}, (WAITS_BUDGET,), at=T1427 + 86400)

    assert ping_verdict(state, now=T1427 + 86400 + 30) == PingVerdict(
        ok=True, untold=(), blind=False
    )


@pytest.mark.parametrize(
    ("times", "blind"),
    [
        pytest.param({"last_normal_at": T0905, "woke_at": T0904}, False, id="normal, 1800 s"),
        pytest.param({"last_normal_at": T0905 - 1, "woke_at": T0904}, True, id="normal, 1801 s"),
        pytest.param({"last_normal_at": T0904, "woke_at": T0905}, False, id="woke, 1800 s"),
        pytest.param({"last_normal_at": T0904, "woke_at": T0905 - 1}, True, id="woke, 1801 s"),
        pytest.param({"last_normal_at": None, "woke_at": T0905}, False, id="no normal check"),
        pytest.param({"last_normal_at": T0905, "woke_at": None}, False, id="no wake check"),
        pytest.param({"last_normal_at": None, "woke_at": None}, True, id="no time"),
    ],
)
def test_the_watcher_is_blind_1801_s_after_the_later_of_the_normal_and_the_wake_check(
    times: dict[str, float | None], blind: bool
) -> None:
    state = WatchState(last_normal_at=times["last_normal_at"], woke_at=times["woke_at"])

    assert ping_verdict(state, now=T0905 + 1800) == PingVerdict(
        ok=not blind, untold=(), blind=blind
    )


def test_a_blind_watcher_with_an_untold_alert_fails_for_both() -> None:
    state = WatchState(last_normal_at=T0905, alerts={KEY: OPEN})

    assert ping_verdict(state, now=T0905 + 1801) == PingVerdict(ok=False, untold=(KEY,), blind=True)


# --- D15: blind (T21) ---------------------------------------------------------------------


def _crash_loop(
    state: WatchState, start: float, steps: int, results: dict[str, Result]
) -> list[tuple[float, WatchState]]:
    """A watcher that crashes in each second check: each process loads the file, makes a wake
    check, and crashes. Docker starts it again 70 s after the end of the last loop body."""
    states: list[tuple[float, WatchState]] = []
    now = start
    for _ in range(steps):
        state, wake, _ = _check(restarted(state), now, results)
        assert wake is True
        states.append((now, state))
        now += 70.4
    return states


def test_d15_a_crash_loop_is_blind_1801_s_after_its_first_wake_check() -> None:
    state, _, _ = _check(_state({}, at=T0904), T0905, {KEY: _found(5)})
    first = T0905 + 60.4

    states = _crash_loop(state, first, 30, {KEY: _found(6)})
    last = states[-1][1]

    assert all(state.woke_at == first for _, state in states)
    assert all(state.last_normal_at == T0905 for _, state in states)
    # Each wake check deletes the pending alert: no alert can open.
    assert all(state.alerts == {} for _, state in states)
    assert ping_verdict(last, now=first + 1800).blind is False
    assert ping_verdict(last, now=first + 1801).blind is True
    # The ping after each wake check: the first blind one is 26 steps of 70.4 s after the first.
    blind = [ping_verdict(state, now=now).blind for now, state in states]
    assert blind.index(True) == 26


def test_d15_after_a_sleep_of_8_h_the_wake_check_is_not_blind() -> None:
    state = _night(OPEN)

    state, wake, _ = _check(state, T0700, {BOT: BOT_FOUND})

    assert wake is True
    assert state.woke_at == T0700
    assert ping_verdict(state, now=T0700 + 0.4) == PingVerdict(ok=True, untold=(), blind=False)
    assert ping_verdict(state, now=T0700 + 1800).blind is False


TUE2159 = 1795550343.0  # Tue 24 Nov 21:59:03
WED0900 = 1795590000.0  # Wed 25 Nov 09:00


def test_d15_a_second_sleep_before_a_normal_check_is_not_blind() -> None:
    # The last normal check runs at Tue 21:59:03, and the computer sleeps. The lid opens at Wed
    # 07:00 for about 1 min: one wake check runs, and the computer sleeps again before the next
    # check. The lid opens again at 09:00. That wake check comes 2 h after the end of the last
    # loop body of this process, so it moves woke_at.
    state = _state({}, at=TUE2159)

    state, first, _ = _check(state, WED0700, {})
    state, second, _ = _check(state, WED0900, {})

    assert (first, second) == (True, True)
    assert state.last_normal_at == TUE2159
    assert state.woke_at == WED0900
    assert ping_verdict(state, now=WED0900 + 0.4) == PingVerdict(ok=True, untold=(), blind=False)
    assert ping_verdict(state, now=WED0900 + 1800).blind is False
    assert ping_verdict(state, now=WED0900 + 1801).blind is True


def test_d15_a_crash_loop_with_starts_300_s_apart_is_blind_after_1800_s() -> None:
    # Docker starts the watcher again 300 s after the end of each loop body. restarted forgets
    # the end of the last loop body, so no wake check of the crash loop counts as a sleep of
    # this process, and woke_at stays at the first wake check.
    state, _, _ = _check(_state({}, at=T0904), T0905, {})
    first = T0905 + 300.4
    states: list[tuple[float, WatchState]] = []
    for step in range(8):
        now = first + 300.4 * step
        state, wake, _ = _check(restarted(state), now, {})
        assert wake is True
        states.append((now, state))

    assert {state.woke_at for _, state in states} == {first}
    # The ping at each wake check: the first blind one is 6 steps of 300.4 s after the first.
    assert [ping_verdict(state, now=now).blind for now, state in states] == [False] * 6 + [True] * 2


def test_d15_slow_loop_bodies_of_130_s_are_never_blind() -> None:
    state = _state({}, at=T0904)
    verdicts: list[bool] = []
    now = T0904 + 0.4 + CHECK_EVERY
    for _ in range(30):
        state, wake, _ = _check(state, now, {KEY: _found(5)}, body=130.0)
        assert wake is False
        verdicts += [ping_verdict(state, now=now + offset).blind for offset in (0.0, 130.0, 190.0)]
        now += 130.0 + CHECK_EVERY

    assert verdicts == [False] * 90
    assert state.alerts[KEY].phase is Phase.OPEN


def test_d15_f4_a_crash_loop_after_the_clock_went_back_1_h_is_blind_after_1801_s() -> None:
    # A normal check at 09:05:00. The clock goes back 1 h, and the watcher crashes in each
    # second check from 08:06:00.4 on.
    state, _, _ = _check(_state({}, at=T0904), T0905, {})
    first = T0905 + 60.4 - 3600

    states = _crash_loop(state, first, 30, {})

    assert [state.woke_at for _, state in states] == [first] * 30
    assert [state.last_normal_at for _, state in states] == [None] * 30
    assert ping_verdict(states[-1][1], now=first + 1800).blind is False
    assert ping_verdict(states[-1][1], now=first + 1801).blind is True


def test_d15_f4_a_crash_loop_that_runs_when_the_clock_goes_back_moves_woke_at() -> None:
    # The crash loop starts at 09:06:00.4, and its woke_at stays there. At 09:29:28.8 the
    # clock goes back 1 h: the first wake check after the step moves woke_at to its own time.
    state, _, _ = _check(_state({}, at=T0904), T0905, {})
    before = _crash_loop(state, T0905 + 60.4, 21, {})
    step = before[-1][0] + 70.4 - 3600

    after = _crash_loop(before[-1][1], step, 30, {})

    assert {state.woke_at for _, state in before} == {T0905 + 60.4}
    assert [state.woke_at for _, state in after] == [step] * 30
    assert [state.last_normal_at for _, state in after] == [None] * 30
    assert ping_verdict(after[-1][1], now=step + 1800).blind is False
    assert ping_verdict(after[-1][1], now=step + 1801).blind is True


def test_f4_a_wake_check_after_a_step_back_into_the_last_body_keeps_the_normal_check() -> None:
    # The normal check at 09:05:00 has a loop body of 130 s. The clock goes back 100 s after
    # it, so the next check at 09:06:30 is before the end of the body, but not before the
    # normal check: woke_at moves, and the normal check stays.
    state, _, _ = _check(_state({}, at=T0904), T0905, {}, body=130.0)

    prepared, wake = prepare(state, now=T0905 + 90, audience=AUDIENCE)

    assert wake is True
    assert prepared.last_normal_at == T0905
    assert prepared.woke_at == T0905 + 90


def test_f4_a_wake_check_at_the_time_of_the_last_normal_check_keeps_it() -> None:
    # A restart, and the first check comes at 09:05:00, the time of the last normal check. The
    # clock is not behind the normal check, so the wake check keeps it and moves woke_at.
    state = restarted(_state({}, at=T0905))

    prepared, wake = prepare(state, now=T0905, audience=AUDIENCE)

    assert wake is True
    assert prepared.last_normal_at == T0905
    assert prepared.woke_at == T0905


def test_f4_a_wake_check_behind_the_last_normal_check_forgets_it_and_keeps_the_rest() -> None:
    state = _state({KEY: DELIVERED}, (NEEDS,), at=T0905)

    prepared, wake = prepare(state, now=T0905 - 3600, audience=AUDIENCE)

    assert wake is True
    assert prepared == state.model_copy(
        update={
            "last_normal_at": None,
            "woke_at": T0905 - 3600,
            "memory": state.memory.model_copy(update={"awake_since": T0905 - 3600}),
        }
    )


# --- check ----------------------------------------------------------------------------------

# Made up for the tests, with the shape of the real secrets: a value of 40 characters, a key of
# Anthropic, and a bot token.
VALUE = "Q7" * 20
SECRETS = Secrets((VALUE,))
ANTHROPIC_KEY = "sk-ant-api03-" + "Ab0_" * 10
BOT_TOKEN = "7123456789:" + "A" * 35


def _observed(
    now: float,
    totals: tuple[tuple[str, int], ...],
    *,
    error: str | None = None,
    money: Budget | None = None,
    model: Refusals | None = None,
    voyage: Refusals | None = None,
) -> Observation:
    alive = Liveness(mtime=now - 5.0)
    return Observation(
        worker=alive,
        bot=alive,
        database=DatabaseView(
            queue=Queue(ready=0, oldest_ready_at=None, newest_attempt_end_at=None),
            dead=DeadJobs(totals=totals, newest_kind="publish_feed", newest_error=error),
            model=model,
            voyage=voyage,
            budget=money,
        ),
    )


def _checks(
    state: WatchState,
    seen: list[tuple[float, Observation]],
    *,
    secrets: Secrets = SECRETS,
    audience: str = AUDIENCE,
) -> tuple[WatchState, list[Outcome]]:
    """The loop with check: each message is delivered at the time of its check."""
    outcomes: list[Outcome] = []
    for now, obs in seen:
        outcome = check(state, obs, now=now, zone=HELSINKI, audience=audience, secrets=secrets)
        state = outcome.state
        for message in outcome.send:
            state = record(state, message.id, Delivery.SENT, now=now, zone=HELSINKI)
        state = finish(state, now=now + 0.4)
        outcomes.append(outcome)
    return state, outcomes


def _texts(outcomes: list[Outcome]) -> list[str]:
    texts: list[str] = []
    for outcome in outcomes:
        texts += [message.text for message in outcome.send]
        texts += [message.text for message in outcome.state.outbox]
        texts += [*outcome.unknown, *outcome.changes]
    return texts


def test_d10_check_hides_each_secret_of_the_observation() -> None:
    # A value in the error of the database, a key of Anthropic in the error of the model, and a
    # bot token in the newest error of the dead jobs.
    model = Refusals(
        newest_failure_at=T1002 - 600,
        newest_success_at=None,
        error=f"model: 401 authentication_error: a person must fix it: {ANTHROPIC_KEY}",
    )
    down = Observation(worker=None, bot=None, database_error=f"OperationalError: {VALUE}")
    error = f"publish: the bot {BOT_TOKEN} and the key {ANTHROPIC_KEY} and {VALUE}"
    seen = [
        (T1002 - 120, _observed(T1002 - 120, (("publish_feed", 2),), model=model)),
        (T1002 - 60, down),
        (T1002, _observed(T1002, (("publish_feed", 3),), error=error, model=model)),
        (T1002 + 60, _observed(T1002 + 60, (("publish_feed", 3),), error=error, model=model)),
    ]

    state, outcomes = _checks(restarted(_state({})), seen)
    texts = _texts(outcomes)

    assert [message.text for message in outcomes[-1].send] == [
        "Unshelve needs a look: 1 job failed for good (publish_feed: 1).\n"
        "The last error: publish: the bot <bot token> and the key <anthropic key> and <secret>.\n"
        "Fix: run docker compose logs --since 2h worker, or open the page /stats.",
        "Unshelve needs a look: the Claude API refuses the key (401 authentication_error).\n"
        "Fix: put a working ANTHROPIC_API_KEY into .env, run docker compose up -d --wait, "
        "then run docker compose exec worker unshelve llm check.",
    ]
    assert [
        text for text in texts if VALUE in text or ANTHROPIC_KEY in text or BOT_TOKEN in text
    ] == []
    assert state.notices[DEAD].last_at == T1002 + 60


def test_check_hides_a_secret_that_no_error_text_holds() -> None:
    # scrub hides the error texts only. A rule can build a text from another field: here a
    # secret is the kind of a dead job. The second run of hide_secrets hides it.
    seen = [
        (T1002 - 60, _observed(T1002 - 60, ())),
        (T1002, _observed(T1002, ((VALUE, 1),))),
        (T1002 + 60, _observed(T1002 + 60, ((VALUE, 1),))),
    ]

    _, outcomes = _checks(restarted(_state({})), seen)

    assert [message.text for message in outcomes[-1].send] == [
        "Unshelve needs a look: 1 job failed for good (<secret>: 1).\n"
        "Fix: run docker compose logs --since 2h worker, or open the page /stats."
    ]


def test_check_cuts_the_error_of_a_notice_to_200_characters() -> None:
    error = "fatal: " + "x" * 300
    seen = [
        (T1002 - 60, _observed(T1002 - 60, ())),
        (T1002, _observed(T1002, (("publish_feed", 1),), error=error)),
        (T1002 + 60, _observed(T1002 + 60, (("publish_feed", 1),), error=error)),
    ]

    _, outcomes = _checks(restarted(_state({})), seen)

    assert outcomes[-1].send[0].text.splitlines()[1] == (
        "The last error: fatal: " + "x" * 192 + "…."
    )


def test_check_keeps_a_text_with_no_secret_as_it_is() -> None:
    error = "cannot run git: [Errno 2] No such file or directory: 'git'"
    seen = [
        (T1002 - 60, _observed(T1002 - 60, (("publish_feed", 2),))),
        (T1002, _observed(T1002, (("publish_feed", 5),), error=error)),
        (T1002 + 60, _observed(T1002 + 60, (("publish_feed", 5),), error=error)),
    ]

    _, outcomes = _checks(restarted(_state({})), seen, secrets=Secrets())

    assert [message.text for message in outcomes[-1].send] == [
        "Unshelve needs a look: 3 jobs failed for good (publish_feed: 3).\n"
        "The last error: cannot run git: [Errno 2] No such file or directory: 'git'.\n"
        "Fix: run docker compose logs --since 2h worker, or open the page /stats."
    ]


def test_d11_check_sets_the_baseline_at_the_wake_check_of_a_start_and_sends_nothing() -> None:
    seen = [(T1002 + 60 * minute, _observed(T1002 + 60 * minute, OLD_DEAD)) for minute in range(5)]

    state, outcomes = _checks(restarted(WatchState()), seen)

    assert [outcome.send for outcome in outcomes] == [()] * 5
    assert state.memory.dead_base == {"enrich_item": 1, "publish_feed": 2}
    assert state.notices == {}
    assert outcomes[0].state.last_normal_at is None
    assert outcomes[1].state.last_normal_at == T1002 + 60


def test_check_starts_the_grace_at_each_wake_check_and_keeps_the_baseline() -> None:
    # The start at 10:02, and a sleep of 8 h after it: each first check is a wake check.
    first = check(
        restarted(WatchState()),
        _observed(T1002, (("publish_feed", 2),)),
        now=T1002,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )
    later = T1002 + 8 * 3600
    again = check(
        finish(first.state, now=T1002 + 0.4),
        _observed(later, (("publish_feed", 3),)),
        now=later,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert first.state.memory == Memory(awake_since=T1002, dead_base={"publish_feed": 2})
    assert again.state.memory == Memory(awake_since=later, dead_base={"publish_feed": 2})
    assert first.send == again.send == ()


def test_check_logs_each_change_of_phase_of_a_wake_check() -> None:
    # A restart while the alert of the worker was closing: the wake check moves it back to open.
    state = restarted(_state({KEY: CLOSING, BOT: PENDING}, at=T0921))

    outcome = check(
        state,
        _observed(T0922, ()),
        now=T0922,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert outcome.changes == ("bot.silent: pending -> none", "worker.silent: closing -> open")
    assert outcome.state.alerts == {KEY: DELIVERED}


def test_check_hides_a_secret_in_a_waiting_notice_that_it_renders_again() -> None:
    # The secret is the kind of a dead job. The first try of the notice fails at 10:03, and the
    # next check renders the notice that waits again from the new totals.
    seen = [
        (T1002 - 60, _observed(T1002 - 60, ()), Delivery.SENT),
        (T1002, _observed(T1002, ((VALUE, 1),)), Delivery.SENT),
        (T1002 + 60, _observed(T1002 + 60, ((VALUE, 1),)), Delivery.FAILED),
        (T1002 + 120, _observed(T1002 + 120, ((VALUE, 2),)), Delivery.SENT),
    ]
    state = restarted(_state({}))
    tried: list[tuple[str, Delivery]] = []

    for now, obs, delivery in seen:
        outcome = check(state, obs, now=now, zone=HELSINKI, audience=AUDIENCE, secrets=SECRETS)
        state = outcome.state
        for message in outcome.send:
            state = record(state, message.id, delivery, now=now, zone=HELSINKI)
            tried.append((message.text, delivery))
            if delivery is Delivery.FAILED:
                break
        state = finish(state, now=now + 0.4)

    fix = "\nFix: run docker compose logs --since 2h worker, or open the page /stats."
    assert tried == [
        ("Unshelve needs a look: 1 job failed for good (<secret>: 1)." + fix, Delivery.FAILED),
        ("Unshelve needs a look: 2 jobs failed for good (<secret>: 2)." + fix, Delivery.SENT),
    ]
    assert state.memory.dead_base == {VALUE: 2}


# The model alert of T1 and an alert of the web app whose problem names the address of the web
# app with a user part 66 times. The hidden form of each address is 7 characters longer.
WEB_ERRORS = ("the web app gives errors at http://a@web:3000 " * 66).strip()


def test_check_cuts_a_reminder_after_it_hides_each_secret() -> None:
    web = MODEL_OPEN.model_copy(
        update={"opened_at": T0205 + 60, "problem": WEB_ERRORS, "fix": "run docker compose ps"}
    )
    state = _state({MODEL: MODEL_OPEN, "web.down": web}, at=WED0205 - 60)

    outcome = check(
        state,
        _observed(WED0205, ()),
        now=WED0205,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    # Without the hide, the text of both alerts fits: 3,382 UTF-16 code units. With the hide, it
    # has 3,844. So the reminder keeps only the first alert.
    assert [message.text for message in outcome.send] == [
        R_WED0205.replace("1 alert still open", "2 alerts still open") + "\n1 more alert is open."
    ]


def test_check_hides_a_secret_in_an_alert_that_a_cut_reminder_keeps() -> None:
    # The problem of the first alert holds a secret, and the second alert makes the reminder
    # too long. The cut keeps the first alert, and its text is hidden too.
    first = MODEL_OPEN.model_copy(update={"problem": f"the key {VALUE} is refused"})
    web = MODEL_OPEN.model_copy(
        update={"opened_at": T0205 + 60, "problem": WEB_ERRORS, "fix": "run docker compose ps"}
    )
    state = _state({MODEL: first, "web.down": web}, at=WED0205 - 60)

    outcome = check(
        state,
        _observed(WED0205, ()),
        now=WED0205,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert [message.text for message in outcome.send] == [
        R_WED0205.replace("1 alert still open", "2 alerts still open").replace(
            "the Claude API refuses the key (401 authentication_error)",
            "the key <secret> is refused",
        )
        + "\n1 more alert is open."
    ]


def test_check_hides_a_secret_in_each_waiting_message_of_an_alert() -> None:
    # A "needs a look" of the web app and a "fine again" of the worker wait, and each holds the
    # secret. The rules of this check give no finding, but check hides each text of the
    # outbox.
    look = OTHER.model_copy(
        update={
            "text": f"Unshelve needs a look: the web app refuses {VALUE}.\n"
            "Fix: run docker compose ps."
        }
    )
    fine = FINE.model_copy(update={"text": F_0922.replace("a mark at 09:21", f"a mark of {VALUE}")})
    state = _state({KEY: CLOSED}, (fine, look), at=T0922)

    outcome = check(
        state,
        _observed(T0922 + 60, ()),
        now=T0922 + 60,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert outcome.send == (
        Outgoing(
            id=2,
            kind=Kind.FINE_AGAIN,
            key=KEY,
            text=F_0922.replace("a mark at 09:21", "a mark of <secret>"),
        ),
        Outgoing(
            id=3,
            kind=Kind.NEEDS_A_LOOK,
            key="web.down",
            text="Unshelve needs a look: the web app refuses <secret>.\n"
            "Fix: run docker compose ps.",
        ),
    )


# A made-up password that ends with "Unshelve", the first word of each prefix.
UNSHELVE_TAIL = "books4-Unshelve"
PREFIX = {Kind.NEEDS_A_LOOK: NEEDS_A_LOOK, Kind.FINE_AGAIN: FINE_AGAIN, Kind.REMINDER: REMINDER}


def test_check_keeps_the_prefix_of_each_text_when_a_secret_ends_with_unshelve() -> None:
    # The rule of the cut start hides the last 8 or more characters of a secret at the start of
    # a text. At Wed 02:05, a budget notice, a notice of 3 dead jobs and the reminder of the
    # model alert go out, and a "fine again" of the worker waits. check hides the part after the
    # prefix, so each text is the same as with no secret.
    state = _state({MODEL: MODEL_OPEN, KEY: CLOSED}, (FINE,), at=WED0205 - 60).model_copy(
        update={
            "notices": {BUDGET: Notice(seen=1), DEAD: Notice(seen=1)},
            "memory": Memory(awake_since=T0205, dead_base={"publish_feed": 2}),
        }
    )
    money = Budget(spent_usd=Decimal("1.0021"), budget_usd=Decimal("1.00"), waiting=1)

    outcome = check(
        state,
        _observed(WED0205, (("publish_feed", 5),), money=money),
        now=WED0205,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=Secrets((UNSHELVE_TAIL,)),
    )

    assert [(message.id, message.kind, message.key) for message in outcome.send] == [
        (2, Kind.FINE_AGAIN, KEY),
        (4, Kind.NEEDS_A_LOOK, BUDGET),
        (5, Kind.NEEDS_A_LOOK, DEAD),
        (6, Kind.REMINDER, None),
    ]
    assert [message.text for message in outcome.send] == [F_0922, N_BUDGET, _n_dead(3), R_WED0205]
    assert all(message.text.startswith(PREFIX[message.kind]) for message in outcome.send)
    assert not any(UNSHELVE_TAIL in message.text for message in outcome.send)


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        pytest.param(
            f"Unshelve needs a look: \nthe web app refuses {VALUE}.",
            "Unshelve needs a look: \nthe web app refuses <secret>.",
            id="a line break after the prefix",
        ),
        pytest.param(
            f'Unshelve is fine again: the bot sent "Unshelve needs a look: {VALUE}".',
            'Unshelve is fine again: the bot sent "Unshelve needs a look: <secret>".',
            id="another prefix after the prefix",
        ),
        pytest.param(
            f'The web app says "Unshelve reminder: {VALUE}".',
            'The web app says "Unshelve reminder: <secret>".',
            id="a prefix that is not at the start",
        ),
    ],
)
def test_check_changes_only_the_secrets_of_a_waiting_text(text: str, hidden: str) -> None:
    # The file of the state can hold a waiting text that the messages of this version do not
    # make, for example a text of an earlier version. check hides the part after the prefix at
    # the start of the text, or the whole text when no prefix is at its start. Each other
    # character stays.
    state = _state({}, (OTHER.model_copy(update={"text": text}),), at=T0922)

    outcome = check(
        state,
        _observed(T0922 + 60, ()),
        now=T0922 + 60,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert outcome.send == (Outgoing(id=3, kind=Kind.NEEDS_A_LOOK, key="web.down", text=hidden),)


def test_check_keeps_the_text_of_a_waiting_reminder_at_a_wake_check() -> None:
    # A wake check changes no message that waits: it only hides each text. The next normal check
    # renders the reminder again, before it sends it.
    old = Message(id=4, kind=Kind.REMINDER, key=None, text=R_WED0205, created_at=WED0205, tries=1)
    state = restarted(_state({MODEL: MODEL_OPEN}, (old,), next_id=5, at=WED0205))

    wake = check(
        state,
        _observed(WED0505, ()),
        now=WED0505,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )
    normal = check(
        finish(wake.state, now=WED0505 + 0.4),
        _observed(WED0505 + 60, ()),
        now=WED0505 + 60,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert wake.send == ()
    assert wake.state.outbox == (old,)
    assert normal.send == (
        Outgoing(id=4, kind=Kind.REMINDER, key=None, text=R_WED0205.replace("(1 d)", "(1 d 3 h)")),
    )


def test_check_sets_the_times_of_a_normal_check_as_floats() -> None:
    state, _ = _checks(restarted(WatchState()), [(1795507320, _observed(1795507320, ()))])

    outcome = check(
        state,
        _observed(1795507380, ()),
        now=1795507380,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert type(outcome.state.last_check_at) is float
    assert type(outcome.state.last_normal_at) is float
    assert outcome.state.last_normal_at == 1795507380.0


def test_check_sends_no_waiting_notice_at_a_wake_check() -> None:
    state = _notices({DEAD: Notice(seen=2)}, (WAITS_DEAD,), at=T1002, base={"publish_feed": 2})

    outcome = check(
        restarted(state),
        _observed(T1002 + 60, (("enrich_item", 1), ("publish_feed", 5))),
        now=T1002 + 60,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert outcome.send == ()
    assert outcome.state.outbox == (WAITS_DEAD,)


def test_check_evaluates_with_the_baseline_that_remember_sets_at_the_same_check() -> None:
    # No baseline yet, and a notice with one finding. The first view of the database sets the
    # baseline, and the same check reads it: the old dead jobs give a clear, not an unknown.
    state = _notices({DEAD: Notice(seen=1)}, at=T1002)

    outcome = check(
        state,
        _observed(T1002 + 60, (("publish_feed", 2),)),
        now=T1002 + 60,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert outcome.unknown == ()
    assert outcome.state.memory.dead_base == {"publish_feed": 2}
    assert outcome.state.notices == {DEAD: Notice(seen=0)}


def test_the_unknowns_of_a_check_name_each_key_with_a_record() -> None:
    state = _notices({DEAD: Notice(seen=1)}, base={"publish_feed": 2})
    down = Observation(worker=None, bot=None, database_error="OperationalError: refused")

    outcome = check(state, down, now=T1427, zone=HELSINKI, audience=AUDIENCE, secrets=SECRETS)

    assert outcome.unknown == ("dead.new: the watcher cannot read the database",)
    assert outcome.state.notices == {DEAD: Notice(seen=1)}


def test_the_unknowns_of_a_check_are_sorted_and_empty_with_no_record() -> None:
    down = Observation(worker=None, bot=None, database_error="OperationalError: refused")
    both = _notices({DEAD: Notice(seen=1), BUDGET: Notice(seen=3)}, base={})

    with_records = check(both, down, now=T1427, zone=HELSINKI, audience=AUDIENCE, secrets=SECRETS)
    without = check(
        _notices({}), down, now=T1427, zone=HELSINKI, audience=AUDIENCE, secrets=SECRETS
    )

    assert with_records.unknown == (
        "budget.used: the watcher cannot read the database",
        "dead.new: the watcher cannot read the database",
    )
    assert without.unknown == ()


def test_the_unknowns_of_a_check_name_no_record_of_an_old_audience() -> None:
    # The new bot forgets the notices of the old one, so no key has a record after the check.
    down = Observation(worker=None, bot=None, database_error="OperationalError: refused")
    both = _notices({DEAD: Notice(seen=1), BUDGET: Notice(seen=3)}, base={})

    outcome = check(both, down, now=T1427, zone=HELSINKI, audience=NEW_BOT, secrets=SECRETS)

    assert outcome.unknown == ()
    assert outcome.state.notices == {}


def test_the_unknown_of_a_budget_that_is_not_a_number_names_the_reason() -> None:
    state = _notices({BUDGET: Notice(seen=1)}, base={})
    money = Budget(spent_usd=Decimal("NaN"), budget_usd=Decimal("1.00"), waiting=1)

    outcome = check(
        state,
        _observed(T1427, (), money=money),
        now=T1427,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert outcome.unknown == ("budget.used: the budget is not a number: NaN of 1.00",)


def test_after_a_new_audience_check_keeps_the_baseline_and_the_new_chat_gets_the_new_jobs() -> None:
    # The old chat got the notice of the totals 5. The new chat gets a notice of the 2 jobs
    # after it, at once: the gate of the old chat is forgotten.
    notice = Notice(seen=0, last_at=T1002, last_day="2026-11-24")
    state = _notices({DEAD: notice}, at=T1002 + 60, base={"publish_feed": 5})
    seen = [
        (T1002 + 120, _observed(T1002 + 120, (("publish_feed", 7),))),
        (T1002 + 180, _observed(T1002 + 180, (("publish_feed", 7),))),
    ]

    after, outcomes = _checks(state, seen, audience=NEW_BOT)

    assert [_sent(outcome) for outcome in outcomes] == [[], [(4, Kind.NEEDS_A_LOOK, DEAD)]]
    assert outcomes[1].send[0].text == _n_dead(2)
    assert after.memory.dead_base == {"publish_feed": 7}


def test_f7_after_a_restore_of_an_older_copy_one_new_dead_job_gives_a_notice() -> None:
    # The baseline is 7 publish_feed jobs. A restore of an older copy of the database has 3, and
    # then one more job fails for good.
    notice = Notice(seen=0, last_at=T1002 - 7200, last_day="2026-11-24")
    state = _notices({DEAD: notice}, at=T1002 - 60, base={"publish_feed": 7})
    seen = [
        (T1002, _observed(T1002, (("publish_feed", 3),))),
        (T1002 + 60, _observed(T1002 + 60, (("publish_feed", 4),))),
        (T1002 + 120, _observed(T1002 + 120, (("publish_feed", 4),))),
    ]

    after, outcomes = _checks(state, seen)

    assert outcomes[0].state.memory.dead_base == {"publish_feed": 3}
    assert [_sent(outcome) for outcome in outcomes] == [[], [], [(4, Kind.NEEDS_A_LOOK, DEAD)]]
    assert outcomes[2].send[0].text == (
        "Unshelve needs a look: 1 job failed for good (publish_feed: 1).\n"
        "Fix: run docker compose logs --since 2h worker, or open the page /stats."
    )
    assert after.memory.dead_base == {"publish_feed": 4}


def test_f7_a_notice_from_before_a_restore_moves_the_baseline_only_to_the_totals() -> None:
    # The baseline is 2 publish_feed jobs, and 3 more fail for good. The notice waits, because
    # its sends fail. A restore of an older copy of the database has 1 dead job, and the check
    # of the restore delivers the notice. Then one more job fails for good: the baseline is 1,
    # not the 5 of the facts of the notice, so this job gives a notice when the gate opens.
    state = _notices({}, at=T1002 - 60, base={"publish_feed": 2})
    seen = [
        (T1002, 5, Delivery.FAILED),
        (T1002 + 60, 5, Delivery.FAILED),
        (T1002 + 120, 1, Delivery.SENT),
        *((T1002 + 120 + 60 * minute, 2, Delivery.SENT) for minute in range(1, 62)),
    ]
    sent: list[tuple[float, str]] = []
    bases: list[dict[str, int] | None] = []

    for now, total, delivery in seen:
        outcome = check(
            state,
            _observed(now, (("publish_feed", total),)),
            now=now,
            zone=HELSINKI,
            audience=AUDIENCE,
            secrets=SECRETS,
        )
        state = outcome.state
        for message in outcome.send:
            state = record(state, message.id, delivery, now=now, zone=HELSINKI)
            if delivery is Delivery.SENT:
                sent.append((now, message.text))
        bases.append(state.memory.dead_base)
        state = finish(state, now=now + 0.4)

    assert bases[2] == {"publish_feed": 1}
    assert sent == [
        (T1002 + 120, _n_dead(3)),
        (
            T1002 + 120 + DEAD_EVERY,
            "Unshelve needs a look: 1 job failed for good (publish_feed: 1).\n"
            "Fix: run docker compose logs --since 2h worker, or open the page /stats.",
        ),
    ]
    assert state.memory.dead_base == {"publish_feed": 2}


@pytest.mark.parametrize(
    "totals",
    [
        pytest.param((("publish_feed", math.nan),), id="NaN"),
        pytest.param((("publish_feed", math.inf),), id="infinity"),
        pytest.param((("publish_feed", 2.5),), id="2.5"),
        pytest.param((("publish_feed", -1),), id="-1"),
        pytest.param((("publish_feed", True),), id="bool"),
        pytest.param((("publish_feed", "3"),), id="a text"),
        pytest.param((("publish_feed", 2**63),), id="above a bigint"),
        pytest.param((("publish_feed", 3), ("publish_feed", 1)), id="a kind twice"),
        pytest.param(((None, 3),), id="no text as the kind"),
        pytest.param(((5, 3),), id="a number as the kind"),
    ],
)
def test_check_gives_an_unknown_for_a_strange_kind_or_count_of_the_dead_jobs(
    totals: tuple[tuple[str, object], ...],
) -> None:
    notice = Notice(seen=1, last_at=T1002 - 7200, last_day="2026-11-24")
    state = _notices({DEAD: notice}, at=T1002 - 60, base={"publish_feed": 2})

    outcome = check(
        state,
        _observed(T1002, cast("tuple[tuple[str, int], ...]", totals)),
        now=T1002,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert outcome.unknown == ("dead.new: a kind or a count of the dead jobs is strange",)
    assert outcome.state.memory.dead_base == {"publish_feed": 2}
    assert outcome.state.notices == {DEAD: notice}
    assert outcome.send == ()


def test_n11_the_reminder_of_a_check_shows_the_texts_of_the_finding_of_the_same_check() -> None:
    # The worker alert is open and told since Tue 09:05, so the reminder is due at Wed 09:05.
    # The check at Wed 09:05 finds the worker silent since Tue 09:00: the alert gets the texts of
    # this finding, and the reminder lists them.
    now = T0905 + REMIND_EVERY
    state = _state({KEY: DELIVERED}, at=now - 60)
    obs = Observation(worker=Liveness(mtime=T0905 - 300), bot=Liveness(mtime=now - 5))

    outcome = check(state, obs, now=now, zone=HELSINKI, audience=AUDIENCE, secrets=SECRETS)

    assert outcome.send == (
        Outgoing(
            id=4,
            kind=Kind.REMINDER,
            key=None,
            text="Unshelve reminder: 1 alert still open.\n"
            "- Open since Tue 24 Nov 09:05 (1 d): the worker gave no sign of life for 1 d. "
            f"Fix: {FIX}.",
        ),
    )
    assert outcome.state.alerts[KEY].problem == "the worker gave no sign of life for 1 d"


def test_n34_the_unknowns_of_a_check_name_an_alert_with_a_record() -> None:
    state = _state({KEY: DELIVERED}, at=T0905)
    obs = Observation(worker=None, bot=Liveness(mtime=T0906 - 5))

    outcome = check(state, obs, now=T0906, zone=HELSINKI, audience=AUDIENCE, secrets=SECRETS)

    assert outcome.unknown == ("worker.silent: the liveness file of the worker cannot be read",)
    assert outcome.state.alerts == {KEY: DELIVERED}


def _broken(now: float, error: str, verdict: str) -> Observation:
    """The check at ``now`` cannot read the database, and the backup failed 30 s ago."""
    alive = Liveness(mtime=now - 5.0)
    return Observation(
        worker=alive,
        bot=alive,
        database_error=error,
        backup=BackupVerdict(ok=False, text=verdict, at=now - 30.0),
    )


def test_check_hides_a_secret_in_the_error_of_the_database_and_in_the_backup_verdict() -> None:
    error = f"OperationalError: password {VALUE} refused"
    verdict = f"rclone: token {VALUE} expired\n"
    seen = [(now, _broken(now, error, verdict)) for now in (T1002, T1002 + 60)]

    _, outcomes = _checks(_state({}, at=T1002 - 60), seen)

    assert [(message.key, message.text) for message in outcomes[1].send] == [
        (
            "backup.failed",
            "Unshelve needs a look: the last backup failed: rclone: token <secret> expired.\n"
            "Fix: run make backup-status to see why; when the cause is fixed, run make backup.",
        ),
        (
            "database.down",
            "Unshelve needs a look: the watcher cannot read the database: "
            "OperationalError: password <secret> refused.\n"
            "Fix: run docker compose ps db, then run docker compose up -d --wait.",
        ),
    ]


def test_check_cuts_the_error_of_the_database_to_200_characters() -> None:
    error = "OperationalError: " + "x" * 400
    seen = [(now, _broken(now, error, "ok")) for now in (T1002, T1002 + 60)]

    _, outcomes = _checks(_state({}, at=T1002 - 60), seen)

    texts = {message.key: message.text for message in outcomes[1].send}
    assert texts["database.down"] == (
        "Unshelve needs a look: the watcher cannot read the database: "
        f"OperationalError: {'x' * 181}\u2026.\n"
        "Fix: run docker compose ps db, then run docker compose up -d --wait."
    )


ERROR_401 = "model: 401 authentication_error: a person must fix it"
N_401 = (
    "Unshelve needs a look: the Claude API refuses the key (401 authentication_error).\n"
    "Fix: put a working ANTHROPIC_API_KEY into .env, run docker compose up -d --wait, "
    "then run docker compose exec worker unshelve llm check."
)


def test_check_hides_a_secret_in_the_errors_of_the_providers_and_still_reads_the_status() -> None:
    # A key of Anthropic in the error of the model, and a value in the error of Voyage. scrub
    # hides them, and the mark and the status stay.
    model = Refusals(
        newest_failure_at=T1002 - 600,
        newest_success_at=T1002 - 3600,
        error=f"{ERROR_401}: {ANTHROPIC_KEY}",
    )
    voyage = Refusals(
        newest_failure_at=T1002 - 600,
        newest_success_at=None,
        error=f"embed: voyage 403: a person must fix it: {VALUE}",
    )
    seen = [(now, _observed(now, (), model=model, voyage=voyage)) for now in (T1002, T1002 + 60)]

    _, outcomes = _checks(_state({}, at=T1002 - 60), seen)

    assert [(message.key, message.text) for message in outcomes[1].send] == [
        (MODEL, N_401),
        (
            "voyage.refused",
            "Unshelve needs a look: Voyage refuses the key (voyage 403).\n"
            "Fix: put a working VOYAGE_API_KEY into .env, run docker compose up -d --wait, "
            "then run docker compose exec worker unshelve embeddings backfill.",
        ),
    ]
    assert [text for text in _texts(outcomes) if VALUE in text or ANTHROPIC_KEY in text] == []


def test_check_hides_a_secret_in_the_kind_of_a_waiting_job() -> None:
    # A secret of small letters and digits has the form of a kind. scrub hides the error texts
    # only, and the second run of hide_secrets hides the kind in the details.
    secret = "q7" * 20
    model = Refusals(
        newest_failure_at=T1002 - 110,
        newest_success_at=None,
        error=ERROR_401,
        waiting=((secret, 1),),
        next_try_at=T1002 + 120,
        last_try_at=T1002 + 120,
    )
    seen = [(now, _observed(now, (), model=model)) for now in (T1002, T1002 + 60)]

    _, outcomes = _checks(_state({}, at=T1002 - 60), seen, secrets=Secrets((secret,)))

    assert [message.text for message in outcomes[1].send] == [
        N_401.replace(".\nFix:", ".\n1 <secret> job waits. Its next try is at 10:04.\nFix:")
    ]


def _failed(state: WatchState, at: float) -> WatchState:
    """``state`` with a marked failure of the model at ``at`` that a check saw."""
    memory = state.memory.model_copy(update={"failed_at": {MODEL: at}})
    return state.model_copy(update={"memory": memory})


def test_check_keeps_the_newest_failure_that_a_check_saw_when_an_older_one_is_in_view() -> None:
    # A check saw the failure of 10:02. Now only a failure of 09:52 is in view, and the newest
    # success is at 09:57: it is older than the failure of 10:02.
    model = Refusals(newest_failure_at=T1002 - 600, newest_success_at=T1002 - 300, error=ERROR_401)
    now = T1002 + 60

    outcome = check(
        _failed(_state({}, at=T1002), T1002),
        _observed(now, (), model=model),
        now=now,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert outcome.state.memory.failed_at == {MODEL: T1002}
    assert outcome.state.alerts == {
        MODEL: Alert(
            phase=Phase.PENDING,
            seen=1,
            problem="the Claude API refuses the key (401 authentication_error)",
            fix=MODEL_FOUND.fix,
        )
    }


def test_check_keeps_a_marked_failure_when_the_mark_is_after_the_cut() -> None:
    # The mark of the error comes after the cut at 200 characters. remember reads the error before
    # the cut, so the failure of 10:01 counts. The success of 09:57 is older: it gives no clear.
    error = "x" * 250 + " " + ERROR_401
    model = Refusals(newest_failure_at=T1002 - 60, newest_success_at=T1002 - 300, error=error)

    outcome = check(
        _failed(_state({}, at=T1002 - 60), T1002 - 600),
        _observed(T1002, (), model=model),
        now=T1002,
        zone=HELSINKI,
        audience=AUDIENCE,
        secrets=SECRETS,
    )

    assert outcome.state.memory.failed_at == {MODEL: T1002 - 60}
    later = Refusals(newest_failure_at=None, newest_success_at=T1002 - 300)
    assert evaluate(
        _observed(T1002 + 60, (), model=later), outcome.state.memory, now=T1002 + 60, zone=HELSINKI
    )[MODEL] == Unknown(
        key=MODEL, why="the marked failure left the view, and no success came after it"
    )


@pytest.mark.parametrize("audience", [AUDIENCE, NEW_BOT])
@pytest.mark.parametrize("restart", [False, True], ids=["no restart", "a restart"])
def test_a_restart_and_a_new_audience_keep_the_failures_that_a_check_saw(
    audience: str, restart: bool
) -> None:
    # The failure of 10:02 left the view, and no success came after it. Only the memory of the
    # failure keeps the alert from a clear by the success of 09:57.
    state = _failed(_state({}, at=T1002), T1002)
    model = Refusals(newest_failure_at=None, newest_success_at=T1002 - 300)
    now = T1002 + 60

    outcome = check(
        restarted(state) if restart else state,
        _observed(now, (), model=model),
        now=now,
        zone=HELSINKI,
        audience=audience,
        secrets=SECRETS,
    )

    assert outcome.state.memory.failed_at == {MODEL: T1002}
    assert evaluate(_observed(now, (), model=model), outcome.state.memory, now=now, zone=HELSINKI)[
        MODEL
    ] == Unknown(key=MODEL, why="the marked failure left the view, and no success came after it")
