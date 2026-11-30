"""A fake loop of the watcher for the timelines of the spec of m6-7c (section 4.10).

``at("2026-11-24 02:05")`` gives the time in seconds since 1970 of a local time in
Europe/Helsinki. ``view`` builds what one check sees: a worker and a bot that give signs of life,
the web app that takes connections, and the budget and the dead jobs of the timeline. A
``Loop`` runs the loop of the watcher with no I/O: ``check``, a try of each message until the
first FAILED, ``finish``, and then the state goes through ``dumps`` and ``loads``, as through the
file. Each delivered message goes into ``Loop.sent``, with the time of its delivery.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from unshelve.watch.decide import Delivery, Outcome, check, finish, record, restarted
from unshelve.watch.hide import Secrets
from unshelve.watch.limits import CHECK_EVERY
from unshelve.watch.observations import (
    Budget,
    DatabaseView,
    DeadJobs,
    Liveness,
    Observation,
    Queue,
)
from unshelve.watch.state import Kind, WatchState, dumps, empty, loads

HELSINKI = ZoneInfo("Europe/Helsinki")
AUDIENCE = "telegram:111111111:42"
# A loop body of a check with no slow send.
BODY = 0.4


def at(local: str) -> float:
    """The time of ``local`` in Europe/Helsinki, such as "2026-11-24 02:05" or
    "2026-11-24 02:05:10", in seconds since 1970."""
    return datetime.fromisoformat(local).replace(tzinfo=HELSINKI).timestamp()


def clock(when: float) -> str:
    """The local time of ``when``, such as "Tue 24 Nov 14:27:00 EET", for a message of a test."""
    return datetime.fromtimestamp(when, HELSINKI).strftime("%a %d %b %H:%M:%S %Z")


def budget(spent: str, limit: str = "1.00", *, waiting: int = 0) -> Budget:
    """The budget of the day: ``spent`` of ``limit`` dollars, and the jobs that wait for the next
    day."""
    return Budget(spent_usd=Decimal(spent), budget_usd=Decimal(limit), waiting=waiting)


def view(
    now: float,
    *,
    money: Budget | None = None,
    dead: DeadJobs | None = None,
) -> Observation:
    """What the check at ``now`` sees: the worker and the bot marked 5 s ago, no job is ready,
    the web app takes connections, and the budget and the dead jobs of the timeline."""
    alive = Liveness(mtime=now - 5.0, started=int(now) - 86400)
    return Observation(
        worker=alive,
        bot=alive,
        database=DatabaseView(
            queue=Queue(ready=0, oldest_ready_at=None, newest_attempt_end_at=now - 30.0),
            dead=DeadJobs(totals=()) if dead is None else dead,
            budget=money,
        ),
        web_ok=True,
    )


@dataclass(frozen=True)
class Sent:
    """A delivered message."""

    at: float
    kind: Kind
    key: str | None
    text: str


@dataclass
class Loop:
    """The loop of the watcher with no I/O. The first check after the start is a wake check."""

    state: WatchState = field(default_factory=empty)
    audience: str = AUDIENCE
    secrets: Secrets = field(default_factory=Secrets)
    sent: list[Sent] = field(default_factory=list[Sent])
    # The end of the last loop body.
    done_at: float | None = None

    def __post_init__(self) -> None:
        self.state = restarted(self.state)

    def tick(self, now: float, obs: Observation, *, delivery: Delivery = Delivery.SENT) -> Outcome:
        """One loop body at ``now``: check, a try of each message until the first FAILED, then
        finish after ``BODY`` seconds. A message is delivered at ``now``."""
        outcome = check(
            self.state,
            obs,
            now=now,
            zone=HELSINKI,
            audience=self.audience,
            secrets=self.secrets,
        )
        state = outcome.state
        for message in outcome.send:
            state = record(state, message.id, delivery, now=now, zone=HELSINKI)
            if delivery is Delivery.FAILED:
                break
            self.sent.append(Sent(now, message.kind, message.key, message.text))
        self.done_at = now + BODY
        self.state = loads(dumps(finish(state, now=self.done_at)))
        return outcome

    def run(
        self, start: float, end: float, observe: Callable[[float], Observation]
    ) -> list[Outcome]:
        """A check at each minute from ``start`` to ``end``, both included. ``observe`` gives
        what the check at a time sees."""
        outcomes: list[Outcome] = []
        now = start
        while now <= end:
            outcomes.append(self.tick(now, observe(now)))
            now += CHECK_EVERY
        return outcomes
