"""The state machine of the watcher: when an alert opens and closes, which message waits for a
send, and when a notice and a reminder go out (docs/learn/55, parts 5 and 6).

The loop of the watcher calls ``check`` at each check. ``check`` runs these steps:

1. ``prepare`` forgets the alerts of an old audience, and finds a wake check.
2. ``rules.remember`` keeps the facts that a rule needs from one check to the next. The facts of
   a waiting ``dead.new`` go down to the totals in view (``rules.within_totals``).
3. ``rules.evaluate`` gives one result for each key, from the observation with no secret.
4. ``advance`` moves each alert and each notice one step with its result, and it plans the
   reminder. It puts each new message into the outbox, and ``Outcome.send`` holds the outbox in
   the order of the ids.
5. ``hide_secrets`` runs again on each text of the outbox, after its prefix. The reminder is cut
   after this run.

Then the loop tries to send each message of ``Outcome.send``, and ``record`` writes down each
try. The loop stops at the first FAILED: the other messages wait for the next check. ``finish``
writes down the end of the loop body, and ``ping_verdict`` says if the ping from outside may say
that the watcher works.

An alert opens after ``OPEN_AFTER`` findings in a row, and it closes after ``CLOSE_AFTER`` clears
in a row. An unknown between them does not break the row, and it changes nothing. A person gets
one "needs a look" when an alert opens. The person gets one "fine again" when it closes, and only
if the "needs a look" was delivered. If it was not delivered, the alert closes with no message.

A notice (``rules.NOTICES``) uses the form "needs a look", but it opens no alert, and it never
gets "fine again". It fires after ``OPEN_AFTER`` findings in a row, and only when its gate is
open. The gates count deliveries: ``budget.used`` once for each local date, and ``dead.new`` once
in ``DEAD_EVERY``. The reminder lists the open alerts ``REMIND_EVERY`` after the delivery of the
last reminder, or of the first "needs a look" that the open alerts got.

A wake check is the first check that runs after a start, a check after a sleep of the computer,
and a check after the clock went back. A wake check ignores the results and sends nothing. It
resets the rows of findings and clears, so the next normal checks must find the facts again.

Each function gets the time as an argument, in seconds since 1970 on the clock of
``time.time()``. No function reads a clock. Each time in a new state is a float.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from unshelve.watch.hide import Secrets, hide_secrets, scrub
from unshelve.watch.limits import (
    CLOSE_AFTER,
    DEAD_EVERY,
    OPEN_AFTER,
    REMIND_EVERY,
    TELL_WITHIN,
    WAKE_AFTER,
)
from unshelve.watch.messages import PREFIXES, fine_again, needs_a_look, reminder
from unshelve.watch.observations import Observation
from unshelve.watch.results import Clear, Finding, Result, Unknown
from unshelve.watch.rules import BUDGET_USED, DEAD_NEW, NOTICES, evaluate, remember, within_totals
from unshelve.watch.state import Alert, Kind, Message, Notice, Phase, WatchState

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo


class Delivery(StrEnum):
    SENT = "sent"  # Telegram took the message: a person got it
    LOGGED = "logged"  # log mode: the message went to the log, not to a person
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Outgoing:
    """A message that the loop tries to send."""

    id: int
    kind: Kind
    key: str | None
    text: str


@dataclass(frozen=True, slots=True)
class Outcome:
    state: WatchState
    # The outbox in the order of the ids. It is empty after a wake check.
    send: tuple[Outgoing, ...]
    # One log line for each alert that changed its phase, such as "worker.silent: pending -> open".
    changes: tuple[str, ...]
    # "key: why" of each unknown result of a key that has an alert or a notice, for the log.
    unknown: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PingVerdict:
    """What the ping from outside may say after a check. ``ok`` is False when an alert is untold
    for longer than ``TELL_WITHIN``, or when the watcher is blind."""

    ok: bool
    # The keys of the open alerts that no person got for longer than TELL_WITHIN, sorted.
    untold: tuple[str, ...]
    # No normal check for longer than TELL_WITHIN: the watcher cannot open an alert.
    blind: bool


def check(
    state: WatchState,
    obs: Observation,
    *,
    now: float,
    zone: "ZoneInfo",
    audience: str,
    secrets: Secrets,
) -> Outcome:
    """One check at ``now`` with the observation ``obs``: prepare, remember, evaluate on the
    observation with no secret, advance, and then ``hide_secrets`` on each text of the outbox.

    The second run of ``hide_secrets`` is a guard: a text that a rule builds from several fields
    can hold a secret that no field holds alone. It runs on the part after the prefix of the
    text (``messages.PREFIXES``), and the prefix stays. On the whole text, the rule of the cut
    start would hide the prefix when a secret ends with "Unshelve", such as "books4-Unshelve".
    A text with no prefix is hidden whole. A hidden text can be longer, so at a normal check the
    reminder is rendered again with the same hide, and its cut measures the hidden text.
    ``Outcome.unknown`` holds "key: why" of each unknown result of a key that has an alert or a
    notice.

    After ``remember``, the facts of a waiting ``dead.new`` go down to the totals in view, as
    the baseline does. Without this step, after a restore of an older copy of the database, the
    delivery of a notice from before the restore moves the baseline above the totals again, and
    new dead jobs give no notice.
    """

    def hide(text: str) -> str:
        for prefix in PREFIXES:
            if text.startswith(prefix):
                return prefix + hide_secrets(text[len(prefix) :], secrets, limit=None)
        return hide_secrets(text, secrets, limit=None)

    at = float(now)
    prepared, wake = prepare(state, now=now, audience=audience)
    memory = remember(prepared.memory, obs, now=now)
    waiting = tuple(
        message.model_copy(update={"facts": within_totals(message.facts, obs)})
        if message.key == DEAD_NEW
        else message
        for message in prepared.outbox
    )
    prepared = prepared.model_copy(update={"memory": memory, "outbox": waiting})
    results = evaluate(scrub(obs, secrets), memory, now=now, zone=zone)
    outcome = advance(prepared, results, now=now, zone=zone, wake=wake)
    lines = _lines(outcome.state.alerts, at)
    outbox = tuple(
        message.model_copy(
            update={
                "text": reminder(lines, now=at, zone=zone, hide=hide)
                if message.kind == Kind.REMINDER and not wake
                else hide(message.text)
            }
        )
        for message in outcome.state.outbox
    )
    new = outcome.state.model_copy(update={"outbox": outbox})
    unknown = tuple(
        f"{key}: {result.why}"
        for key, result in sorted(results.items())
        if isinstance(result, Unknown) and (key in new.alerts or key in new.notices)
    )
    return Outcome(
        state=new, send=() if wake else _send(new), changes=outcome.changes, unknown=unknown
    )


def ping_verdict(state: WatchState, *, now: float) -> PingVerdict:
    """What the ping may say at ``now``.

    - ``untold``: each alert that is open or closing, that no person got (``told`` is False),
      and that opened more than ``TELL_WITHIN`` before ``now``. A "needs a look" in the log
      tells nobody. A closed alert and a notice never count.
    - ``blind``: more than ``TELL_WITHIN`` from the last normal check or from ``woke_at``, the
      later of the two. A watcher that makes only wake checks cannot open an alert, for example
      a watcher that crashes in each second check. A sleep in the wait before a loop body with a
      check is not blind: if that check is a wake check, it moves ``woke_at``. This is also true
      for a second sleep before a normal check, for example a wake check at 07:00, a sleep, and
      a wake check at 09:00. The state holds no sign of a sleep inside a loop body. It also
      holds no sign of a sleep before a loop body that passes its bound before the check. A
      restart after a wake check also hides a sleep, because ``restarted`` sets
      ``last_done_at`` to None. After such a sleep, the ping can be blind until the next normal
      check.

    A time that is None counts as no time. So an open alert with no time of its opening is
    untold, and a state with neither time is blind.
    """
    untold = tuple(
        sorted(
            key
            for key, alert in state.alerts.items()
            if alert.phase in (Phase.OPEN, Phase.CLOSING)
            and not alert.told
            and (alert.opened_at is None or now - alert.opened_at > TELL_WITHIN)
        )
    )
    times = [at for at in (state.last_normal_at, state.woke_at) if at is not None]
    blind = not times or now - max(times) > TELL_WITHIN
    return PingVerdict(ok=not untold and not blind, untold=untold, blind=blind)


def is_wake(state: WatchState, now: float) -> bool:
    """True when the check at ``now`` is a wake check:

    - ``last_done_at`` or ``last_check_at`` is None: no check ran since the start. ``restarted``
      sets both to None, and a loop body that passed its bound before the check sets only
      ``last_done_at``;
    - the gap from the end of the last loop body is longer than ``WAKE_AFTER``;
    - the time from the last check to the end of the last loop body is longer than
      ``WAKE_AFTER``. Usually the computer slept during the body. Loop bodies with no check can
      also make this time longer than 180 s, for example a full loop body and then a body with
      no check. Such a wake check is false, and an alert comes about 3 min later (the spec of
      m6-7c, section 10);
    - the clock went back: ``now`` is before the last check or before the end of the last loop
      body, or the end of the last loop body is before the last check. A loop body ends after
      its own check, so this order shows a clock that went back before a loop body with no
      check.

    The gap counts from the end of the last loop body, not from the last check. So a slow loop
    body, such as a send that waits 60 s for Telegram, does not make a wake check.
    """
    done, checked = state.last_done_at, state.last_check_at
    if done is None or checked is None:
        return True
    return (
        now - done > WAKE_AFTER
        or done - checked > WAKE_AFTER
        or now < done
        or now < checked
        or done < checked
    )


def restarted(state: WatchState) -> WatchState:
    """The state after a load: ``last_done_at`` and ``last_check_at`` are None, so the first check
    that runs is a wake check.

    Both times are None, not only ``last_done_at``. The loop calls ``finish`` also after a loop
    body that passed its bound before the check, and ``finish`` sets ``last_done_at`` again. Then
    only ``last_check_at`` still shows that no check ran since the start.
    """
    return state.model_copy(update={"last_done_at": None, "last_check_at": None})


def finish(state: WatchState, *, now: float) -> WatchState:
    """The loop calls it after the sends: the loop body ended at ``now``."""
    return state.model_copy(update={"last_done_at": float(now)})


def prepare(state: WatchState, *, now: float, audience: str) -> tuple[WatchState, bool]:
    """Forget the alerts of an old audience, and start a wake. Returns the state and the wake flag.

    The audience is "telegram:<bot id>:<owner id>" or "log". If the state has another audience,
    ``prepare`` forgets the alerts, the notices, the outbox and ``reminder_at``: the new chat
    must not get a "fine again" for an alert that it did not see. It keeps the memory, the next
    id and the four times. A state with no audience forgets nothing.

    At a wake check, ``memory.awake_since`` becomes ``now``: the rules count the age of a sign of
    life from it. ``woke_at`` becomes ``now`` in three cases:

    - the first wake check after a normal check;
    - a wake check before ``woke_at``: the clock went back;
    - a wake check more than ``WAKE_AFTER`` after the end of the last loop body of this process:
      the computer slept again before a normal check. ``restarted`` sets ``last_done_at`` to
      None, so a wake check right after a start does not take this case, and a watcher that
      crashes in each second check keeps ``woke_at``. A slow loop body does not take it either:
      the next check comes ``CHECK_EVERY`` after the end of the body.

    A wake check before the last normal check forgets that check: ``last_normal_at`` becomes
    None. So after the clock went back, a watcher that makes only wake checks is blind
    ``TELL_WITHIN`` after its first wake check.
    """
    if state.audience is not None and state.audience != audience:
        state = state.model_copy(
            update={"alerts": {}, "notices": {}, "outbox": (), "reminder_at": None}
        )
    state = state.model_copy(update={"audience": audience})
    wake = is_wake(state, now)
    if wake:
        at = float(now)
        normal, woke, done = state.last_normal_at, state.woke_at, state.last_done_at
        first = (
            woke is None
            or (normal is not None and normal >= woke)
            or at < woke
            or (done is not None and at - done > WAKE_AFTER)
        )
        memory = state.memory.model_copy(update={"awake_since": at})
        update: dict[str, object] = {"memory": memory, "woke_at": at if first else woke}
        if normal is not None and at < normal:
            update["last_normal_at"] = None
        state = state.model_copy(update=update)
    return state, wake


def advance(
    state: WatchState, results: Mapping[str, Result], *, now: float, zone: "ZoneInfo", wake: bool
) -> Outcome:
    """Move each alert and each notice one step with its result, plan the reminder, and set
    ``last_check_at``. At a normal check, also set ``last_normal_at``. A key of ``rules.NOTICES``
    is a notice, and each other key is an alert. A key with no result counts as unknown.
    ``zone`` gives the local date of the budget and the local times of the reminder.

    At a wake check, ``advance`` ignores the results. A pending alert is deleted, a closing alert
    is open again with clear 0, a closed alert gets seen 0, and each notice gets seen 0. Nothing
    goes into the outbox, and ``send`` is empty: no message goes out, also no message that waits.
    """
    at = float(now)
    if wake:
        return _wake(state, at)
    alerts = dict(state.alerts)
    notices = dict(state.notices)
    outbox = list(state.outbox)
    next_id = state.next_id
    changes: list[str] = []
    for key in sorted(set(results) | set(alerts)):
        result = results.get(key)
        if key in NOTICES:
            notice, outbox, next_id = _notice(
                key, notices.get(key), result, at, zone, outbox, next_id
            )
            if notice is not None:
                notices[key] = notice
            continue
        before = alerts.get(key)
        if isinstance(result, Finding):
            after, outbox, next_id = _found(key, before, result, at, outbox, next_id)
        elif isinstance(result, Clear):
            after, outbox, next_id = _cleared(key, before, result, at, outbox, next_id)
        else:  # an unknown, or no result
            continue
        if after is None:
            alerts.pop(key, None)
        else:
            alerts[key] = after
        changes += _change(key, before, after)
    outbox, next_id = _remind(alerts, state.reminder_at, at, zone, outbox, next_id)
    new = state.model_copy(
        update={
            "alerts": alerts,
            "notices": notices,
            "outbox": tuple(outbox),
            "next_id": next_id,
            "last_check_at": at,
            "last_normal_at": at,
        }
    )
    return Outcome(state=new, send=_send(new), changes=tuple(changes))


def record(
    state: WatchState, message_id: int, delivery: Delivery, *, now: float, zone: "ZoneInfo"
) -> WatchState:
    """Write down the delivery of one message that the loop tried at ``now``.

    - An id that is not in the outbox changes nothing: a check can drop a message.
    - FAILED adds 1 to ``tries``. The message waits for the next check.
    - SENT or LOGGED removes the message. After a "needs a look" of an alert, ``delivered_at`` is
      ``now``, if it is not set. After SENT, ``told`` is True too: a person got the message. After
      a "fine again", the closed alert is deleted, so the next finding starts a new alert.
    - After a notice, its ``last_at`` is ``now`` and its ``last_day`` is the local date of ``now``
      in ``zone``. After ``dead.new``, the baseline of the dead jobs is the totals that the notice
      covered. After a reminder, ``reminder_at`` is ``now``.
    """
    message = _find(state.outbox, message_id)
    if message is None:
        return state
    if delivery == Delivery.FAILED:
        outbox = tuple(
            item.model_copy(update={"tries": item.tries + 1}) if item.id == message_id else item
            for item in state.outbox
        )
        return state.model_copy(update={"outbox": outbox})
    outbox = tuple(item for item in state.outbox if item.id != message_id)
    at = float(now)
    key = message.key
    if message.kind == Kind.REMINDER:
        return state.model_copy(update={"outbox": outbox, "reminder_at": at})
    if key in NOTICES:
        notice = state.notices.get(key, Notice())
        notices = dict(state.notices)
        notices[key] = notice.model_copy(update={"last_at": at, "last_day": _day(at, zone)})
        update: dict[str, object] = {"outbox": outbox, "notices": notices}
        if key == DEAD_NEW:
            base = dict(message.facts)
            update["memory"] = state.memory.model_copy(update={"dead_base": base})
        return state.model_copy(update=update)
    alerts = dict(state.alerts)
    alert = None if key is None else alerts.get(key)
    if key is not None and alert is not None:
        if message.kind == Kind.NEEDS_A_LOOK:
            delivered_at = at if alert.delivered_at is None else alert.delivered_at
            told = alert.told or delivery == Delivery.SENT
            alerts[key] = alert.model_copy(update={"delivered_at": delivered_at, "told": told})
        elif message.kind == Kind.FINE_AGAIN and alert.phase == Phase.CLOSED:
            del alerts[key]
    return state.model_copy(update={"outbox": outbox, "alerts": alerts})


def _found(
    key: str, alert: Alert | None, found: Finding, now: float, outbox: list[Message], next_id: int
) -> tuple[Alert | None, list[Message], int]:
    """The alert and the outbox after a finding (H)."""
    if alert is None or alert.phase == Phase.PENDING:
        seen = (0 if alert is None else alert.seen) + 1
        if seen < OPEN_AFTER:
            pending = Alert(
                phase=Phase.PENDING,
                seen=seen,
                problem=found.problem,
                fix=found.fix,
                details=found.details,
                after=found.after,
            )
            return pending, outbox, next_id
        opened = Alert(
            phase=Phase.OPEN,
            opened_at=now,
            problem=found.problem,
            fix=found.fix,
            details=found.details,
            after=found.after,
        )
        message = Message(
            id=next_id, kind=Kind.NEEDS_A_LOOK, key=key, text=_look(opened), created_at=now
        )
        return opened, [*outbox, message], next_id + 1
    if alert.phase == Phase.CLOSED and alert.seen + 1 < OPEN_AFTER:
        return alert.model_copy(update={"seen": alert.seen + 1}), outbox, next_id
    # OPEN, CLOSING, or CLOSED at the second finding: the alert is open with the new texts.
    # opened_at, delivered_at and told stay: the "needs a look" of this alert went out before.
    opened = alert.model_copy(
        update={
            "phase": Phase.OPEN,
            "seen": 0,
            "clear": 0,
            "problem": found.problem,
            "fix": found.fix,
            "details": found.details,
            "after": found.after,
        }
    )
    if alert.phase == Phase.CLOSED:
        return opened, _without(outbox, key, Kind.FINE_AGAIN), next_id
    return opened, _rendered(outbox, key, _look(opened)), next_id


def _cleared(
    key: str, alert: Alert | None, clear: Clear, now: float, outbox: list[Message], next_id: int
) -> tuple[Alert | None, list[Message], int]:
    """The alert and the outbox after a clear (C)."""
    if alert is None or alert.phase == Phase.PENDING:
        return None, outbox, next_id
    if alert.phase == Phase.CLOSED:
        return alert.model_copy(update={"seen": 0}), outbox, next_id
    clears = alert.clear + 1 if alert.phase == Phase.CLOSING else 1
    if clears < CLOSE_AFTER:
        return alert.model_copy(update={"phase": Phase.CLOSING, "clear": clears}), outbox, next_id
    if alert.delivered_at is None:
        # Nobody got the "needs a look", so nobody gets a "fine again".
        return None, _without(outbox, key, Kind.NEEDS_A_LOOK), next_id
    open_for = 0.0 if alert.opened_at is None else now - alert.opened_at
    text = fine_again(clear.clause, clear.proof, open_for=open_for, after=alert.after)
    closed = alert.model_copy(update={"phase": Phase.CLOSED, "seen": 0, "clear": 0})
    message = Message(id=next_id, kind=Kind.FINE_AGAIN, key=key, text=text, created_at=now)
    return closed, [*outbox, message], next_id + 1


def _notice(
    key: str,
    notice: Notice | None,
    result: Result | None,
    now: float,
    zone: "ZoneInfo",
    outbox: list[Message],
    next_id: int,
) -> tuple[Notice | None, list[Message], int]:
    """The notice and the outbox after a result.

    - A finding adds 1 to ``seen``. If a message of the key waits, it gets the newest text and
      facts, with its id, its time and its tries. This is also true at the first finding after
      a wake check: the normal check sends the message that waits, so the message must say
      what this check found. Else, from ``OPEN_AFTER`` findings in a row, and if the gate is
      open, a new message waits. So a notice never waits two times.
    - A clear sets ``seen`` to 0. A ``budget.used`` that waits is dropped: the budget is free
      again. A ``dead.new`` that waits stays: the jobs stay dead.
    - An unknown, or no result, changes nothing.
    """
    if isinstance(result, Finding):
        before = Notice() if notice is None else notice
        after = before.model_copy(update={"seen": before.seen + 1})
        text = needs_a_look(result.problem, result.details, result.fix)
        facts = dict(result.facts)
        if any(message.key == key for message in outbox):
            return after, _rendered(outbox, key, text, facts), next_id
        if after.seen < OPEN_AFTER or not _open(key, before, now, zone):
            return after, outbox, next_id
        message = Message(
            id=next_id, kind=Kind.NEEDS_A_LOOK, key=key, text=text, created_at=now, facts=facts
        )
        return after, [*outbox, message], next_id + 1
    if isinstance(result, Clear) and notice is not None:
        after = notice.model_copy(update={"seen": 0})
        if key == BUDGET_USED:
            return after, _without(outbox, key, Kind.NEEDS_A_LOOK), next_id
        return after, outbox, next_id
    return notice, outbox, next_id


def _open(key: str, notice: Notice, now: float, zone: "ZoneInfo") -> bool:
    """The gate of a notice. ``dead.new`` is open ``DEAD_EVERY`` after its last delivery.
    ``budget.used`` is open when the local date of ``now`` is not the date of its last delivery:
    a local date, not 24 h, because the day at the end of summer time has 25 h."""
    if key == DEAD_NEW:
        return notice.last_at is None or now - notice.last_at >= DEAD_EVERY
    return notice.last_day != _day(now, zone)


def _remind(
    alerts: Mapping[str, Alert],
    reminder_at: float | None,
    now: float,
    zone: "ZoneInfo",
    outbox: list[Message],
    next_id: int,
) -> tuple[list[Message], int]:
    """The outbox with the reminder of this check.

    The reminder lists each open or closing alert, in the order of its opening, with its newest
    texts. A reminder that waits gets the newest text at each normal check. When no alert is open
    or closing, ``_remind`` drops it. A new reminder waits when none waits, and ``REMIND_EVERY``
    has gone from the base: the later of ``reminder_at`` and the first delivery of a "needs a
    look" of the open alerts. So two delivered reminders are at least 24 h apart, also when one
    waited for hours.
    """
    lines = _lines(alerts, now)
    if any(message.kind == Kind.REMINDER for message in outbox):
        if not lines:
            return [message for message in outbox if message.kind != Kind.REMINDER], next_id
        text = reminder(lines, now=now, zone=zone)
        return [
            message.model_copy(update={"text": text}) if message.kind == Kind.REMINDER else message
            for message in outbox
        ], next_id
    delivered = [alert.delivered_at for alert in _listed(alerts) if alert.delivered_at is not None]
    if not delivered:
        return outbox, next_id
    base = min(delivered) if reminder_at is None else max(reminder_at, min(delivered))
    if now - base < REMIND_EVERY:
        return outbox, next_id
    text = reminder(lines, now=now, zone=zone)
    message = Message(id=next_id, kind=Kind.REMINDER, key=None, text=text, created_at=now)
    return [*outbox, message], next_id + 1


def _listed(alerts: Mapping[str, Alert]) -> list[Alert]:
    """The open and closing alerts: the alerts of the reminder."""
    return [
        alerts[key] for key in sorted(alerts) if alerts[key].phase in (Phase.OPEN, Phase.CLOSING)
    ]


def _lines(alerts: Mapping[str, Alert], now: float) -> list[tuple[float, str, str]]:
    """(opened_at, problem, fix) of each alert of the reminder. An alert with no time of its
    opening is open since ``now``."""
    return [
        (now if alert.opened_at is None else alert.opened_at, alert.problem, alert.fix)
        for alert in _listed(alerts)
    ]


def _wake(state: WatchState, now: float) -> Outcome:
    """The outcome of a wake check: it resets the rows, and it sends nothing."""
    alerts: dict[str, Alert] = {}
    changes: list[str] = []
    for key in sorted(state.alerts):
        before = state.alerts[key]
        after: Alert | None = before
        if before.phase == Phase.PENDING:
            after = None
        elif before.phase == Phase.CLOSING:
            after = before.model_copy(update={"phase": Phase.OPEN, "clear": 0})
        elif before.phase == Phase.CLOSED:
            after = before.model_copy(update={"seen": 0})
        if after is not None:
            alerts[key] = after
        changes += _change(key, before, after)
    notices = {key: notice.model_copy(update={"seen": 0}) for key, notice in state.notices.items()}
    new = state.model_copy(update={"alerts": alerts, "notices": notices, "last_check_at": now})
    return Outcome(state=new, send=(), changes=tuple(changes))


def _day(at: float, zone: "ZoneInfo") -> str:
    """The local date of ``at`` in ``zone``, such as "2026-11-24". The whole second: datetime
    rounds to the nearest microsecond, and a time just before the local midnight would get the
    next date."""
    return datetime.fromtimestamp(math.floor(at), zone).date().isoformat()


def _look(alert: Alert) -> str:
    return needs_a_look(alert.problem, alert.details, alert.fix)


def _send(state: WatchState) -> tuple[Outgoing, ...]:
    return tuple(
        Outgoing(id=message.id, kind=message.kind, key=message.key, text=message.text)
        for message in sorted(state.outbox, key=lambda message: message.id)
    )


def _find(outbox: tuple[Message, ...], message_id: int) -> Message | None:
    found = [message for message in outbox if message.id == message_id]
    return found[0] if found else None


def _without(outbox: list[Message], key: str, kind: Kind) -> list[Message]:
    """The outbox without the message of ``key`` and ``kind``."""
    return [message for message in outbox if not (message.key == key and message.kind == kind)]


def _rendered(
    outbox: list[Message], key: str, text: str, facts: dict[str, int] | None = None
) -> list[Message]:
    """The outbox with the newest text in the "needs a look" of ``key`` that waits, if one waits,
    and with the newest facts of a notice. The message keeps its id, its time and its tries."""
    update: dict[str, object] = {"text": text} if facts is None else {"text": text, "facts": facts}
    return [
        message.model_copy(update=update)
        if message.key == key and message.kind == Kind.NEEDS_A_LOOK
        else message
        for message in outbox
    ]


def _change(key: str, before: Alert | None, after: Alert | None) -> list[str]:
    """The log line of a change of phase, or no line."""
    old = "none" if before is None else before.phase
    new = "none" if after is None else after.phase
    return [] if old == new else [f"{key}: {old} -> {new}"]
