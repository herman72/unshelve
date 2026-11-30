"""The rules of the watcher: what one check means for each part (docs/learn/55, part 6).

A rule reads what one check saw, and it gives one result for one key: a finding, a clear or an
unknown. This module has the two notices:

- ``budget.used``: the daily budget of the model is used, and a job waits for the next day.
- ``dead.new``: more jobs failed for good since the last notice.

A notice uses the form "needs a look", but it opens no alert, and it never gets "fine again".
``decide`` sends ``budget.used`` at most once for each local date, and ``dead.new`` at most once
in ``DEAD_EVERY``.

At each check, ``remember`` runs first. It keeps a fact that a rule needs from one check to the
next in ``Memory``. Then ``evaluate`` gives one result for each key of ``NOTICES``. A strange
observation gives an unknown, not an error. ``evaluate`` logs nothing: an unknown carries its
reason.
"""

from typing import TYPE_CHECKING, Final

from unshelve.watch.format import dollars
from unshelve.watch.observations import Budget, DeadJobs, Observation
from unshelve.watch.results import Clear, Finding, Result, Unknown
from unshelve.watch.state import Memory

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

BUDGET_USED: Final = "budget.used"
DEAD_NEW: Final = "dead.new"
# The keys of the notices, in the order of their results.
NOTICES: Final[tuple[str, ...]] = (BUDGET_USED, DEAD_NEW)

_NO_DATABASE: Final = "the watcher cannot read the database"
_BUDGET_FIX: Final = (
    "to run more today, raise UNSHELVE_LLM_DAILY_BUDGET_USD in .env, "
    "then run docker compose up -d --wait"
)
_DEAD_FIX: Final = "run docker compose logs --since 2h worker, or open the page /stats"


def remember(memory: Memory, obs: Observation, *, now: float) -> Memory:
    """The memory after the check at ``now`` saw ``obs``.

    At the first view of the database, the totals of the dead jobs become the baseline: a job
    that was dead before gives no notice. A later view does not change the baseline. Only the
    delivery of a notice moves it (``decide.record``).
    """
    if memory.dead_base is not None or obs.database is None:
        return memory
    base = {str(kind): int(count) for kind, count in obs.database.dead.totals}
    return memory.model_copy(update={"dead_base": base})


def evaluate(
    obs: Observation, memory: Memory, *, now: float, zone: "ZoneInfo"
) -> dict[str, Result]:
    """One result for each key of ``NOTICES``. If the check could not read the database, each
    result is unknown. ``zone`` is the zone of the daily budget (UNSHELVE_TIMEZONE)."""
    database = obs.database
    if database is None:
        return {key: Unknown(key=key, why=_NO_DATABASE) for key in NOTICES}
    return {
        BUDGET_USED: _budget(database.budget, zone),
        DEAD_NEW: _dead(database.dead, memory.dead_base),
    }


def _budget(budget: Budget | None, zone: "ZoneInfo") -> Result:
    """A finding when the budget of today is used and a job waits for the next day. The budget
    is used from the limit itself (>=), as the ledger counts it."""
    if budget is None:
        return Clear(
            key=BUDGET_USED, clause="the model has no daily budget (UNSHELVE_PROVIDERS is not live)"
        )
    spent, limit = budget.spent_usd, budget.budget_usd
    if not (spent.is_finite() and limit.is_finite()):
        return Unknown(key=BUDGET_USED, why=f"the budget is not a number: {spent} of {limit}")
    if spent < limit:
        return Clear(key=BUDGET_USED, clause="the daily budget is not used")
    jobs = budget.waiting
    if jobs < 1:
        return Clear(key=BUDGET_USED, clause="no job waits for the next day")
    one = jobs == 1
    details = (
        f"{jobs} job waits for the next day." if one else f"{jobs} jobs wait for the next day.",
        f"Nothing is lost: the {'job goes' if one else 'jobs go'} on after 00:00 ({zone.key}).",
        "A higher budget helps only new jobs.",
    )
    return Finding(
        key=BUDGET_USED,
        problem=f"the daily budget of {dollars(limit)} is used ({dollars(spent)} today)",
        fix=_BUDGET_FIX,
        details=details,
    )


def _dead(dead: DeadJobs, base: dict[str, int] | None) -> Result:
    """A finding when a total of the dead jobs is above the baseline. The text counts the jobs
    above it, and the facts hold each total, so that the delivery can move the baseline."""
    if base is None:
        return Unknown(key=DEAD_NEW, why="the baseline of the dead jobs is not set")
    totals = dict(dead.totals)
    new = {
        kind: count - base.get(kind, 0)
        for kind, count in sorted(totals.items())
        if count > base.get(kind, 0)
    }
    if not new:
        return Clear(key=DEAD_NEW, clause="no job failed for good since the last notice")
    jobs = sum(new.values())
    listed = ", ".join(f"{kind}: {count}" for kind, count in new.items())
    problem = (
        f"{jobs} job failed for good ({listed})"
        if jobs == 1
        else f"{jobs} jobs failed for good ({listed})"
    )
    error = dead.newest_error
    return Finding(
        key=DEAD_NEW,
        problem=problem,
        fix=_DEAD_FIX,
        details=(f"The last error: {error}.",) if error else (),
        facts=tuple((str(kind), int(count)) for kind, count in sorted(totals.items())),
    )
