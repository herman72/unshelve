"""The state machine of an alert: two findings open it, two clears close it, and an unknown changes
nothing (docs/learn/55, part 5).

The times are in Europe/Helsinki. Most examples follow T6 of the spec: the worker hangs after its
last mark at 09:00:00 on Tue 24 Nov 2026, and a restart at 09:20 makes it mark again.
"""

from zoneinfo import ZoneInfo

import pytest

from unshelve.watch.decide import Delivery, Outcome, Outgoing, advance, prepare, record
from unshelve.watch.limits import CLOSE_AFTER, OPEN_AFTER
from unshelve.watch.results import Clear, Finding, Result, Unknown
from unshelve.watch.state import Alert, Kind, Memory, Message, Notice, Phase, WatchState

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
