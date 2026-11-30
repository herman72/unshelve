"""Each invariant of an alert, a notice and the reminder holds on generated traces
(docs/learn/55, parts 5 and 6).

A trace is a list of steps. Each step is one turn of the loop of the watcher: prepare, advance,
a try of each message until the first FAILED, finish, and then the state goes through the file.
In a rare step, the loop body passes its bound before the check: the loop then calls only finish
(the spec of m6-7c, section 1.11). The trace goes on with the state from the file. One test
checks each invariant of this part on the same trace. A reference model in this file, not the
code of decide.py, says which check is a wake check and which message may go out. A second model
reads the events of the trace, not the times of the state, and says which check must be a wake
check.

The invariants (the spec of m6-7c, section 4.9):

- I1: for each audience and each key, the delivered messages alternate N, F, N, F, and the first
  one is N. N is "needs a look", and F is "fine again".
- I2: an N goes into the outbox only at a normal check with a finding. The check before it, among
  the checks that are not unknown, also has a finding, and no wake check is between the two.
- I3: a wake check sends nothing, and it puts no message into the outbox.
- I4: two delivered reminders are at least 86400 s apart, and at most one reminder waits.
- I5: at most one notice of the budget is delivered for each local date, and a notice never
  gets an F.
- I6: two delivered notices of the dead jobs are at least 3600 s apart.
- I7: an unknown at a normal check changes no alert, no notice and no message of its key.
- I8: at most one message waits for each key, and at most one reminder waits.
- I9: an F needs an N that was delivered in the same episode of the alert.
- I10: the same trace gives the same outputs, and no clock is read.
- I12: ``loads(dumps(state)) == state`` for each state, and each value has the exact type of its
  field, such as a float for a time.
- I13: after a change of the audience, no F goes to the new audience for an N that went to the
  old one, and no message of the old audience goes to the new one.
- I15: ``told`` is True only when ``delivered_at`` is set.
- I16: each text starts with the prefix of its kind, and there are three kinds.
- I17: a loop body of up to 130 s with a wait of 60 s makes no wake check, and an alert with a
  finding at two checks in a row is open.

I4, I5 and I6 count the deliveries for each audience, and for each run of the clock with no
step back: a clock that goes back can open a gate again. A gate counts from the time of a
delivery, so the first check after such a step sees a delivery in its future.
"""

import math
import tempfile
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import pairwise
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from hypothesis import Phase as HypothesisPhase
from hypothesis import find, given, settings
from hypothesis import strategies as st

from unshelve.watch.decide import Delivery, Outcome, advance, finish, prepare, record, restarted
from unshelve.watch.limits import LAST_TIME
from unshelve.watch.messages import FINE_AGAIN, NEEDS_A_LOOK, REMINDER
from unshelve.watch.results import Clear, Finding, Result, Unknown
from unshelve.watch.state import (
    Alert,
    Kind,
    Memory,
    Message,
    Notice,
    Phase,
    WatchState,
    dumps,
    empty,
    load,
    loads,
    save,
)

HELSINKI = ZoneInfo("Europe/Helsinki")
ALERTS = ("bot.silent", "model.refused", "worker.silent")
BUDGET = "budget.used"
DEAD = "dead.new"
NOTICES = (BUDGET, DEAD)
KEYS = (*ALERTS, *NOTICES)
# The longest time from one delivered reminder to the next, and from one delivered notice of
# the dead jobs to the next (I4, I6).
REMIND_GAP = 86400.0
DEAD_GAP = 3600.0
# A new bot, a new owner of the same bot, and log mode are each a new audience.
AUDIENCES = ("telegram:1:2", "telegram:1:5", "telegram:3:2", "log")
# A normal time (Tue 24 Nov 2026 02:00), 23:58 (Mon 23 Nov 2026), and the end of summer time
# (Sun 25 Oct 2026 00:00), each in Europe/Helsinki.
STARTS = (1795478400.0, 1795471080.0, 1792875600.0)
PREFIX = {Kind.NEEDS_A_LOOK: NEEDS_A_LOOK, Kind.FINE_AGAIN: FINE_AGAIN, Kind.REMINDER: REMINDER}
# The reference model of a wake check: no check since the start or the last restart, a gap of
# more than 180 s from the end of the last loop body, more than 180 s from the last check to the
# end of the last loop body, and a clock that went back. This model uses the times of the state,
# as decide.py does. So a second model reads the events of the trace: no check since the start or
# the last restart, a sleep or a clock that went back since the end of the last loop body, and a
# last check whose loop body took more than 180 s. Each such event needs a wake check.
#
# The second model goes one way only: a wake check with no such event can happen (the spec of
# m6-7c, section 10). After a loop body with no check, it counts only a start, a restart and the
# gap to this check: a clock that went back before such a body can hide the other events (F2 of
# the review of c3).
WAKE_GAP = 180.0
# The bound of one loop body (section 1.11): a body that passes it before the check calls only
# finish.
BOUND = 60.0


def _rarely[T](
    common: st.SearchStrategy[T], rare: st.SearchStrategy[T], one_in: int
) -> st.SearchStrategy[T]:
    """``rare`` in 1 of ``one_in`` draws, else ``common``. A shrink goes to ``common``."""
    return st.integers(1, one_in).flatmap(lambda n: rare if n == one_in else common)


def _result(key: str) -> st.SearchStrategy[Result | None]:
    """A finding, a clear, an unknown or no result. The code is the same for each key."""
    findings = st.builds(
        Finding,
        key=st.just(key),
        problem=st.sampled_from(
            [
                "the worker gave no sign of life for 5 min",
                "the worker gave no sign of life for 6 min",
            ]
        ),
        fix=st.just("run docker compose restart worker"),
        details=st.sampled_from([(), ("New posts wait at Telegram for up to 24 h.",)]),
        after=st.sampled_from([(), ("1 item was saved without a card.",)]),
        # The totals of the dead jobs, for a notice of the dead jobs.
        facts=st.sampled_from(
            [(), (("publish_feed", 3),), (("enrich_item", 1), ("publish_feed", 5))]
        ),
    )
    clears = st.builds(
        Clear,
        key=st.just(key),
        clause=st.sampled_from(["the worker gives signs of life again", "the bot works again"]),
        proof=st.sampled_from(["", "a mark at 09:20"]),
    )
    unknowns = st.builds(Unknown, key=st.just(key), why=st.just("the field is None"))
    return st.one_of(findings, clears, findings, clears, unknowns, st.none())


@dataclass(frozen=True)
class Step:
    dt: float  # from the end of the last loop body to the start of this loop body
    # From the check to the end of its loop body. If the body passes its bound, the body takes
    # the bound and then this time: the computer can sleep during the body.
    body: float
    results: dict[str, Result]
    # One for each message that the loop tries: an alert, a notice or the reminder.
    deliveries: tuple[Delivery, ...]
    audience: str | None  # a new audience, or None for the same one
    restart: bool  # the watcher starts again and loads its file before the check
    # The loop body passes its bound before the check: the loop calls only finish (section 1.11).
    # No check runs, so no prepare, no advance and no send.
    timeout: bool


def _steps(restart: bool, timeout_one_in: int) -> st.SearchStrategy[Step]:
    return st.builds(
        Step,
        dt=_rarely(
            st.just(60.0),
            st.one_of(
                st.sampled_from([180.0, 181.0]),
                st.sampled_from([3600.0, 86340.0, 86400.0]),
                st.floats(181.0, 200000.0),
                st.floats(-3600.0, -61.0),
            ),
            one_in=10,
        ),
        body=_rarely(st.just(0.0), st.sampled_from([2.0, 70.0, 130.0, 181.0]), one_in=8),
        results=st.fixed_dictionaries({key: _result(key) for key in KEYS}).map(
            lambda results: {key: result for key, result in results.items() if result is not None}
        ),
        # A send fails in half of the tries, so a cancel and a reopen before "fine again" occur.
        deliveries=st.lists(
            st.sampled_from([Delivery.SENT, Delivery.LOGGED, Delivery.FAILED, Delivery.FAILED]),
            min_size=len(KEYS) + 1,
            max_size=len(KEYS) + 1,
        ).map(tuple),
        audience=_rarely(st.none(), st.sampled_from(AUDIENCES), one_in=25),
        restart=st.just(restart),
        timeout=_rarely(st.just(False), st.just(True), one_in=timeout_one_in),
    )


# A restart comes in 1 of 25 steps. A body that passes its bound comes in 1 of 20 steps, and in 1
# of 4 at the first step and right after a restart: there it can take the place of the first
# check that runs, and that check must still be a wake check.
STEPS = _rarely(
    _steps(restart=False, timeout_one_in=20), _steps(restart=True, timeout_one_in=4), one_in=25
)
FIRST = _rarely(
    _steps(restart=False, timeout_one_in=4), _steps(restart=True, timeout_one_in=4), one_in=25
)
# A trace has 1 to 40 steps, each length as often as the others.
TRACES = st.integers(1, 40).flatmap(
    lambda n: st.tuples(FIRST, st.lists(STEPS, min_size=n - 1, max_size=n - 1)).map(
        lambda first: [first[0], *first[1]]
    )
)


@dataclass
class _Key:
    """The reference model of one key for one audience."""

    # The result of the last normal check that was not unknown, since the last wake check and
    # the last delivered F: "H" for a finding, "C" for a clear, or None.
    last: str | None = None
    # The kinds of the delivered messages, in order (I1).
    delivered: list[Kind] = field(default_factory=list[Kind])
    # An N was delivered, and no F after it (I9).
    told: bool = False


@contextmanager
def _no_clock() -> Generator[None]:
    """Each clock of the module time raises (I10)."""

    def read(*_: object) -> float:
        msg = "the core read a clock"
        raise AssertionError(msg)

    with mock.patch.multiple(time, time=read, monotonic=read, time_ns=read, monotonic_ns=read):
        yield


def _times(state: WatchState) -> list[float | None]:
    times = [
        state.last_check_at,
        state.last_done_at,
        state.last_normal_at,
        state.woke_at,
        state.reminder_at,
        state.memory.awake_since,
        *state.memory.failed_at.values(),
    ]
    for alert in state.alerts.values():
        times += [alert.opened_at, alert.delivered_at]
    times += [notice.last_at for notice in state.notices.values()]
    times += [message.created_at for message in state.outbox]
    return times


def _exact(state: WatchState) -> WatchState:
    """I12: the state goes through the file unchanged, and each value has the exact type of its
    field. model_copy checks no value, and a phase that is a text is equal to its member."""
    assert loads(dumps(state)) == state
    assert type(state.alerts) is dict
    assert type(state.notices) is dict
    assert type(state.outbox) is tuple
    assert type(state.next_id) is int
    assert type(state.memory) is Memory
    for alert in state.alerts.values():
        assert type(alert) is Alert
        assert type(alert.phase) is Phase
        assert type(alert.seen) is int
        assert type(alert.clear) is int
        assert type(alert.told) is bool
        assert type(alert.details) is tuple
        assert type(alert.after) is tuple
    for message in state.outbox:
        assert type(message) is Message
        assert type(message.kind) is Kind
        assert type(message.id) is int
        assert type(message.tries) is int
    for at in _times(state):
        assert at is None or (type(at) is float and 0.0 <= at < LAST_TIME)
    return state


def _bounded(state: WatchState) -> None:
    """I4, I8, I15, and the ids: each id waits once and is less than the next id."""
    keys = [message.key for message in state.outbox if message.kind is not Kind.REMINDER]
    assert len(keys) == len(set(keys)), "I8: at most one message waits for each key"
    reminders = [message for message in state.outbox if message.kind is Kind.REMINDER]
    assert len(reminders) <= 1, "I4, I8: at most one reminder waits"
    ids = [message.id for message in state.outbox]
    assert len(ids) == len(set(ids))
    assert all(message_id < state.next_id for message_id in ids)
    for alert in state.alerts.values():
        assert not alert.told or alert.delivered_at is not None, "I15"


def _good(state: WatchState) -> WatchState:
    _bounded(state)
    return _exact(state)


def _day(at: float) -> date:
    """The local date of a delivery in Europe/Helsinki."""
    return datetime.fromtimestamp(math.floor(at), HELSINKI).date()


def _kind(result: Result | None) -> str | None:
    if isinstance(result, Finding):
        return "H"
    if isinstance(result, Clear):
        return "C"
    return None


def _run(
    start: float, steps: Sequence[Step], folder: Path
) -> list[tuple[bool, Outcome] | WatchState]:
    """Run the trace, check each invariant at each step, and return the outputs."""
    outputs: list[tuple[bool, Outcome] | WatchState] = []
    state = empty()
    audience = AUDIENCES[0]  # the audience of the watcher in this step
    checked_for = audience  # the audience of the last check: prepare compares with it
    epoch = 0  # the count of the changes of the audience that a check saw
    run = 0  # the count of the steps back of the clock
    # The deliveries of I4, I5 and I6, for each audience and each run of the clock.
    reminded: dict[tuple[int, int], float] = {}
    budget_days: dict[tuple[int, int], set[date]] = {}
    dead_at: dict[tuple[int, int], float] = {}
    model: dict[tuple[int, str], _Key] = {}
    enqueued: dict[int, int] = {}  # the epoch of each message, by its id
    done_at: float | None = None  # the end of the last loop body, also of a body with no check
    checked_at: float | None = None  # the last check since the start or the last restart
    # The events of the second model (see WAKE_GAP).
    fresh = True  # no check since the start or the last restart
    slow = False  # the last loop body had a check, and it took more than 180 s
    for step in steps:
        if step.restart:
            assert save(folder / "state.json", state)
            state = _good(restarted(load(folder / "state.json")))
            checked_at = None
            fresh = True
        if step.audience is not None:
            audience = step.audience
        now = start if done_at is None else done_at + step.dt
        run += done_at is not None and step.dt < 0
        if step.timeout:
            # The body passes its bound before the check. The loop calls only finish, at the end
            # of the body, and saves the state. No prepare runs, so the state does not see a new
            # audience of this step: a check sees it later, or never.
            done_at = now + BOUND + step.body
            state = _good(finish(state, now=done_at))
            state = _good(loads(dumps(state)))
            outputs.append(state)
            slow = False
            continue
        wake = (
            checked_at is None
            or done_at is None
            or now - done_at > WAKE_GAP
            or done_at - checked_at > WAKE_GAP
            or now < checked_at
            or now < done_at
            or done_at < checked_at
        )
        if audience != checked_for:
            checked_for = audience
            epoch += 1
        # The second model: no check since the start or the last restart, a slow last check, or
        # a sleep or a clock that went back since the end of the last loop body.
        must = fresh or slow or not 0.0 <= step.dt <= WAKE_GAP

        prepared, flag = prepare(state, now=now, audience=audience)
        assert flag is wake, "the wake check of the reference model (I2, I3, I17)"
        assert flag or not must, "a wake check after each event that needs one (I2, I3)"
        _good(prepared)
        outcome = advance(prepared, step.results, now=now, zone=HELSINKI, wake=flag)
        state = _good(outcome.state)
        new = [message for message in state.outbox if message.id >= prepared.next_id]

        if wake:
            assert outcome.send == (), "I3: a wake check sends nothing"
            assert state.outbox == prepared.outbox, "I3: a wake check puts nothing in the outbox"
            assert state.next_id == prepared.next_id
        else:
            assert [message.id for message in outcome.send] == sorted(
                message.id for message in state.outbox
            )
        assert all(message.text.startswith(PREFIX[message.kind]) for message in outcome.send), "I16"
        for key in KEYS:
            row = model.setdefault((epoch, key), _Key())
            kind = _kind(step.results.get(key))
            if not wake and kind is None:
                assert state.alerts.get(key) == prepared.alerts.get(key), "I7"
                assert state.notices.get(key) == prepared.notices.get(key), "I7"
                assert [m for m in state.outbox if m.key == key] == [
                    m for m in prepared.outbox if m.key == key
                ], "I7"
            for message in new:
                if message.key == key and message.kind == Kind.NEEDS_A_LOOK:
                    assert not wake, "I2: an N only at a normal check"
                    assert (kind, row.last) == ("H", "H"), "I2: an N after two findings in a row"
                if message.key == key and message.kind == Kind.FINE_AGAIN:
                    assert key not in NOTICES, "I5: a notice never gets an F"
                    assert row.told, "I9, I13: an F needs a delivered N of this audience"
            if not wake and kind == "H" and row.last == "H" and key in ALERTS:
                assert state.alerts[key].phase is Phase.OPEN, "I17: two findings open an alert"
            if wake:
                row.last = None
            elif kind is not None:
                row.last = kind
        for message in new:
            enqueued[message.id] = epoch

        assert len(outcome.send) <= len(step.deliveries), "I8"
        for message, delivery in zip(outcome.send, step.deliveries, strict=False):
            before = state
            state = _good(record(state, message.id, delivery, now=now + step.body, zone=HELSINKI))
            if delivery is Delivery.FAILED:
                tried = next(m.tries for m in before.outbox if m.id == message.id) + 1
                assert [m.tries for m in state.outbox if m.id == message.id] == [tried], (
                    "a failed message waits for the next check"
                )
                break
            assert message.id not in {m.id for m in state.outbox}
            assert enqueued[message.id] == epoch, "I13: a message goes to its own audience"
            sent_at = now + step.body
            if message.kind is Kind.REMINDER:
                last = reminded.get((epoch, run))
                assert last is None or sent_at - last >= REMIND_GAP, "I4: 24 h between reminders"
                reminded[epoch, run] = sent_at
                continue
            if message.key == BUDGET:
                days = budget_days.setdefault((epoch, run), set())
                assert _day(sent_at) not in days, "I5: one notice of the budget for each date"
                days.add(_day(sent_at))
                continue
            if message.key == DEAD:
                last = dead_at.get((epoch, run))
                assert last is None or sent_at - last >= DEAD_GAP, "I6: 1 h between notices"
                dead_at[epoch, run] = sent_at
                continue
            assert message.key is not None
            row = model[epoch, message.key]
            if message.kind == Kind.NEEDS_A_LOOK:
                assert row.delivered[-1:] in ([], [Kind.FINE_AGAIN]), "I1"
                row.told = True
            else:
                assert row.delivered[-1:] == [Kind.NEEDS_A_LOOK], "I1"
                assert row.told, "I9"
                row.told = False
                row.last = None  # the alert is deleted: the next finding starts a new alert
            row.delivered.append(message.kind)

        state = _good(finish(state, now=now + step.body))
        state = _good(loads(dumps(state)))
        checked_at, done_at = now, now + step.body
        fresh, slow = False, step.body > WAKE_GAP
        outputs.append((flag, outcome))
    return outputs


@given(st.sampled_from(STARTS), TRACES)
def test_each_invariant_of_an_alert_holds_on_a_trace(start: float, steps: list[Step]) -> None:
    assert list(Kind) == [Kind.NEEDS_A_LOOK, Kind.FINE_AGAIN, Kind.REMINDER], "I16"
    with (
        tempfile.TemporaryDirectory() as first,
        tempfile.TemporaryDirectory() as second,
        _no_clock(),
    ):
        outputs = _run(start, steps, Path(first))
        again = _run(start, steps, Path(second))

    assert outputs == again, "I10: the same trace gives the same outputs"


def test_the_traces_have_a_body_that_passes_the_bound_first_and_after_a_restart() -> None:
    # Such a body can take the place of the first check after a start or a restart (N1 of the
    # review of c3). find raises NoSuchExample if no trace has one there with a check after it.
    # The other settings come from the profile. find needs one example, so it skips the shrink:
    # with the shrink, each call takes about 40 s.
    one = settings(phases=[HypothesisPhase.generate])
    first = find(
        TRACES,
        lambda steps: len(steps) > 1 and steps[0].timeout and not steps[1].timeout,
        settings=one,
    )
    after = find(
        TRACES,
        lambda steps: any(a.restart and a.timeout and not b.timeout for a, b in pairwise(steps)),
        settings=one,
    )

    assert first[0].timeout
    assert any(step.restart and step.timeout for step in after)


# --- Each time of a new state stays in the bound --------------------------------------------

_TIMES = st.floats(min_value=0.0, max_value=LAST_TIME, exclude_max=True)
_EDGES = st.sampled_from([0.0, math.nextafter(LAST_TIME, 0.0)])
_NOWS = _EDGES | _TIMES
_SOME_TIMES = st.none() | _EDGES | _TIMES
_TEXTS = st.text(max_size=20)
_KEYS = st.sampled_from(ALERTS)
_COUNTS = st.dictionaries(st.sampled_from(["enrich_item", "publish_feed"]), st.integers(0, 9))
_STATES = st.builds(
    WatchState,
    audience=st.none() | st.sampled_from(AUDIENCES),
    last_check_at=_SOME_TIMES,
    last_done_at=_SOME_TIMES,
    last_normal_at=_SOME_TIMES,
    woke_at=_SOME_TIMES,
    memory=st.builds(
        Memory,
        awake_since=_NOWS,
        dead_base=st.none() | _COUNTS,
        failed_at=st.dictionaries(_KEYS, _NOWS, max_size=2),
    ),
    alerts=st.dictionaries(
        _KEYS,
        st.builds(
            Alert,
            phase=st.sampled_from(Phase),
            seen=st.integers(-3, 3),
            clear=st.integers(-3, 3),
            opened_at=_SOME_TIMES,
            delivered_at=_SOME_TIMES,
            told=st.booleans(),
            problem=_TEXTS,
            fix=_TEXTS,
            details=st.lists(_TEXTS, max_size=2).map(tuple),
            after=st.lists(_TEXTS, max_size=2).map(tuple),
        ),
    ),
    notices=st.dictionaries(
        st.sampled_from(NOTICES) | _TEXTS,
        st.builds(
            Notice,
            seen=st.integers(),
            last_at=_SOME_TIMES,
            last_day=st.none() | st.dates().map(date.isoformat),
        ),
    ),
    reminder_at=_SOME_TIMES,
    outbox=st.lists(
        st.builds(
            Message,
            id=st.integers(0, 5),
            kind=st.sampled_from(Kind),
            key=st.none() | st.sampled_from(KEYS),
            text=_TEXTS,
            created_at=_NOWS,
            tries=st.integers(0, 3),
            facts=_COUNTS,
        ),
        max_size=4,
    ).map(tuple),
    next_id=st.integers(0, 6),
)


@given(
    state=_STATES,
    results=st.fixed_dictionaries({key: _result(key) for key in KEYS}),
    audience=st.sampled_from(AUDIENCES),
    now=_NOWS,
    sent_at=_NOWS,
    done_at=_NOWS,
    deliveries=st.lists(st.sampled_from(Delivery), min_size=8, max_size=8),
)
def test_each_time_of_a_new_state_stays_in_the_bound(
    state: WatchState,
    results: dict[str, Result | None],
    audience: str,
    now: float,
    sent_at: float,
    done_at: float,
    deliveries: list[Delivery],
) -> None:
    # A state file can hold any state that the models take. With each time in [0, LAST_TIME) as
    # input, each time of each new state stays in the bound, so save can write it.
    given_results = {key: result for key, result in results.items() if result is not None}

    prepared, _ = prepare(state, now=now, audience=audience)
    _exact(prepared)
    _exact(restarted(state))
    for wake in (False, True):
        outcome = advance(prepared, given_results, now=now, zone=HELSINKI, wake=wake)
        new = _exact(outcome.state)
        for message, delivery in zip(outcome.send, deliveries, strict=False):
            new = _exact(record(new, message.id, delivery, now=sent_at, zone=HELSINKI))
        for message in prepared.outbox:
            _exact(record(prepared, message.id, Delivery.SENT, now=sent_at, zone=HELSINKI))
        _exact(finish(new, now=done_at))
    # A loop body that passes its bound before the check calls only finish.
    _exact(finish(state, now=done_at))
    _exact(finish(restarted(state), now=done_at))
