"""The rules of the watcher: what one check means for each part (docs/learn/55, parts 6 and 7).

A rule reads what one check saw, and it gives one result for one key: a finding, a clear or an
unknown. The notices (``NOTICES``) are two:

- ``budget.used``: the daily budget of the model is used, and a job waits for the next day.
- ``dead.new``: more jobs failed for good since the last notice.

A notice uses the form "needs a look", but it opens no alert, and it never gets "fine again".
``decide`` sends ``budget.used`` at most once for each local date, and ``dead.new`` at most once
in ``DEAD_EVERY``.

The alerts (``ALERTS``) are ten. Each one opens after two findings in a row, and it closes after
two clears in a row. A rule gives a clear only on positive evidence: a fact that shows that the
part works again, such as a new mark or a successful call. The end of a symptom is not such a
fact: a job that stops waiting can have given up. ``FINE`` holds the clause of "fine again" of
each alert. Only a part that is not in use gets a clear with a clause of its own: an alert about
it cannot be fixed.

An age counts in two ways. The real age is ``now - t``. The age with grace counts from the last
wake check, ``memory.awake_since``, when the wake is later than ``t``. A finding about an age
uses the age with grace, and a clear uses the real age. Between the two, the result is unknown.
So the grace after a wake can make a finding later, but it can never make a clear. An age is
never less than 0, also when the clock went back. An age limit uses ``>``, as the Docker check.
A clear about an age also needs a time from the last wake check or later. After the clock went
back, a time from before the step can have a small real age. The wake check of the step moves
``awake_since``, so such a time gives no clear. ``bot.chats`` and ``backup.failed`` do not need
this: a fact closes their alerts, and only a new start of the bot or a new verdict changes it.

At each check, ``remember`` runs first. It keeps a fact that a rule needs from one check to the
next in ``Memory``. Then ``evaluate`` gives one result for each key of ``NOTICES`` and of
``ALERTS``. A strange observation gives an unknown, not an error: a time outside the bound of
the state, a count that is not a whole number, or a kind of the dead jobs that is not a text or
that comes twice. ``evaluate`` logs nothing: an unknown carries its reason.
"""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Final

from unshelve.watch.format import dollars, duration, local_time
from unshelve.watch.limits import BACKUP_VERDICT_AGE, LAST_TIME, NO_PROGRESS_AFTER, SILENT_AFTER
from unshelve.watch.observations import (
    BackupVerdict,
    Budget,
    DeadJobs,
    Liveness,
    Observation,
    Queue,
)
from unshelve.watch.results import Clear, Finding, Result, Unknown
from unshelve.watch.state import Memory

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

BUDGET_USED: Final = "budget.used"
DEAD_NEW: Final = "dead.new"
# The keys of the notices, in the order of their results.
NOTICES: Final[tuple[str, ...]] = (BUDGET_USED, DEAD_NEW)

DATABASE_DOWN: Final = "database.down"
WORKER_SILENT: Final = "worker.silent"
BOT_SILENT: Final = "bot.silent"
BOT_CHATS: Final = "bot.chats"
WEB_DOWN: Final = "web.down"
MODEL_REFUSED: Final = "model.refused"
VOYAGE_REFUSED: Final = "voyage.refused"
QUEUE_STUCK: Final = "queue.stuck"
BACKUP_FAILED: Final = "backup.failed"
BACKUP_SILENT: Final = "backup.silent"
# The keys of the alerts, in the order of their results.
ALERTS: Final[tuple[str, ...]] = (
    DATABASE_DOWN,
    WORKER_SILENT,
    BOT_SILENT,
    BOT_CHATS,
    WEB_DOWN,
    MODEL_REFUSED,
    VOYAGE_REFUSED,
    QUEUE_STUCK,
    BACKUP_FAILED,
    BACKUP_SILENT,
)
# The clause of "fine again" of each alert. The proof comes from the clear of the check.
FINE: Final[Mapping[str, str]] = {
    DATABASE_DOWN: "the watcher reads the database again",
    WORKER_SILENT: "the worker gives signs of life again",
    BOT_SILENT: "the bot reaches Telegram again",
    BOT_CHATS: "the bot can read each capture chat",
    WEB_DOWN: "the web app takes connections again",
    MODEL_REFUSED: "the Claude API answers again",
    VOYAGE_REFUSED: "Voyage makes vectors again",
    QUEUE_STUCK: "the worker makes progress again",
    BACKUP_FAILED: "the last backup worked",
    BACKUP_SILENT: "the backup service gives a verdict again",
}

_NO_DATABASE: Final = "the watcher cannot read the database"
_BUDGET_FIX: Final = (
    "to run more today, raise UNSHELVE_LLM_DAILY_BUDGET_USD in .env, "
    "then run docker compose up -d --wait"
)
_DEAD_FIX: Final = "run docker compose logs --since 2h worker, or open the page /stats"
_DATABASE_FIX: Final = "run docker compose ps db, then run docker compose up -d --wait"
# The details of each finding of the bot: Telegram keeps the updates for 24 h.
_BOT_DETAILS: Final = ("New posts wait at Telegram for up to 24 h.",)
# The fix of a process that marks no more: it hangs, or it lost its way to Telegram.
_HANGS_FIX: Final[Mapping[str, str]] = {
    WORKER_SILENT: (
        "run docker compose restart worker; if it stops again, "
        "run docker compose logs --tail 100 worker"
    ),
    BOT_SILENT: (
        "run docker compose restart bot; if that does not help, "
        "check the network and UNSHELVE_TELEGRAM_BOT_TOKEN in .env"
    ),
}
_CHATS_FIX: Final = (
    "if the bot is an administrator of each chat in UNSHELVE_CAPTURE_CHAT_IDS already, "
    "run docker compose restart bot; else make it an administrator first"
)
# The first step of each fix of a part that cannot start shows each service: a failed
# migration stops the start of the worker, the bot, the api and the web app, and the watcher
# cannot see migrate.
_WEB_FIX: Final = (
    "run docker compose ps; if web did not start, run docker compose up -d --wait, "
    "then run docker compose logs migrate; else run docker compose logs --tail 100 web"
)
_QUEUE_FIX: Final = (
    "run docker compose logs --tail 100 worker; "
    "if it shows no job.finished line, run docker compose up -d --build --wait"
)
_BACKUP_FAILED_FIX: Final = (
    "run make backup-status to see why; when the cause is fixed, run make backup"
)
_BACKUP_SILENT_FIX: Final = "run docker compose ps backup, then run docker compose up -d --wait"

# A count of the database is a bigint, so it is less than this.
_COUNT_END: Final = 2**63


def remember(memory: Memory, obs: Observation, *, now: float) -> Memory:
    """The memory after the check at ``now`` saw ``obs``.

    - The dead jobs. At the first view of the database, the totals become the baseline: a job
      that was dead before gives no notice. Only the delivery of a notice moves the baseline up
      (``decide.record``). At each later view, the baseline goes down to the totals
      (``within_totals``). The totals only grow, so this happens only after a restore of an
      older copy of the database. Without it, new dead jobs give no notice until the totals
      pass the old baseline. A strange view of the dead jobs changes nothing.
    """
    database = obs.database
    if database is None:
        return memory
    base = memory.dead_base
    lowered = _totals(database.dead) if base is None else within_totals(base, obs)
    if lowered == base:
        return memory
    return memory.model_copy(update={"dead_base": lowered})


def within_totals(counts: Mapping[str, int], obs: Observation) -> dict[str, int]:
    """``counts`` with each count at most the total of the dead jobs of its kind in ``obs``. A
    kind that the totals do not hold goes away. With no view of the database, or with a strange
    view of the dead jobs in it, ``counts`` stays as it is. ``remember`` uses it for the
    baseline, and ``decide.check`` for the facts of a waiting ``dead.new``: after a restore of an
    older copy of the database, a delivery moves the baseline only up to the totals of the
    restore."""
    totals = None if obs.database is None else _totals(obs.database.dead)
    if totals is None:
        return dict(counts)
    return {kind: min(count, totals[kind]) for kind, count in counts.items() if kind in totals}


def evaluate(
    obs: Observation, memory: Memory, *, now: float, zone: "ZoneInfo"
) -> dict[str, Result]:
    """One result for each key of ``NOTICES`` and of ``ALERTS``, in this order. If the check
    could not read the database, each rule that reads it gives an unknown. ``zone`` is the zone
    of the daily budget (UNSHELVE_TIMEZONE) and of each local time of a text.

    ``queue.stuck`` gives a finding only when ``worker.silent`` gives a clear in the same check:
    a silent worker is one cause, so it gets one alert.
    """
    awake = memory.awake_since
    worker = _silent(WORKER_SILENT, obs.worker, now=now, zone=zone, awake=awake)
    database = obs.database
    results: dict[str, Result] = {}
    if database is None:
        for key in (*NOTICES, QUEUE_STUCK):
            results[key] = Unknown(key=key, why=_NO_DATABASE)
    else:
        results[BUDGET_USED] = _budget(database.budget, zone)
        results[DEAD_NEW] = _dead(database.dead, memory.dead_base)
        results[QUEUE_STUCK] = _stuck(database.queue, worker, now=now, zone=zone, awake=awake)
    results[DATABASE_DOWN] = _database(obs)
    results[WORKER_SILENT] = worker
    results[BOT_SILENT] = _silent(BOT_SILENT, obs.bot, now=now, zone=zone, awake=awake)
    results[BOT_CHATS] = _chats(obs.bot, now=now)
    results[WEB_DOWN] = _web(obs.web_ok)
    results[BACKUP_FAILED] = _backup_failed(obs.backup, now=now)
    results[BACKUP_SILENT] = _backup_silent(obs.backup, now=now, awake=awake)
    return {key: results[key] for key in (*NOTICES, *ALERTS) if key in results}


# --- The notices ---------------------------------------------------------------------------


def _budget(budget: Budget | None, zone: "ZoneInfo") -> Result:
    """A finding when the budget of today is used and a job waits for the next day. The budget
    is used from the limit itself (>=), as the ledger counts it. A count of the waiting jobs that
    is not a whole number from 0 gives an unknown."""
    if budget is None:
        return Clear(
            key=BUDGET_USED, clause="the model has no daily budget (UNSHELVE_PROVIDERS is not live)"
        )
    spent, limit = budget.spent_usd, budget.budget_usd
    if not (spent.is_finite() and limit.is_finite()):
        return Unknown(key=BUDGET_USED, why=f"the budget is not a number: {spent} of {limit}")
    if not _whole(budget.waiting, first=0):
        return Unknown(key=BUDGET_USED, why="the count of the waiting jobs is strange")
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
    above it, and the facts hold each total, so that the delivery can move the baseline. A
    strange view gives an unknown."""
    totals = _totals(dead)
    if totals is None:
        return Unknown(key=DEAD_NEW, why="a kind or a count of the dead jobs is strange")
    if base is None:
        return Unknown(key=DEAD_NEW, why="the baseline of the dead jobs is not set")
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
    error = _clause(dead.newest_error or "")
    return Finding(
        key=DEAD_NEW,
        problem=problem,
        fix=_DEAD_FIX,
        details=(f"The last error: {error}.",) if error else (),
        facts=tuple(sorted(totals.items())),
    )


def _totals(dead: DeadJobs) -> dict[str, int] | None:
    """The totals of the dead jobs by kind. None when a kind is not a text, when a count is not
    a whole number from 0, or when a kind comes twice: a strange view gives no baseline and no
    facts. A kind can be any text, because the second run of ``hide_secrets`` in
    ``decide.check`` hides a secret in it. A member of ``JobKind`` becomes its plain text."""
    totals: dict[str, int] = {}
    for kind, count in dead.totals:
        key = str(kind)
        if not (_text(kind) and _whole(count, first=0)) or key in totals:
            return None
        totals[key] = count
    return totals


# --- The processes, the database and the web app -------------------------------------------


def _database(obs: Observation) -> Result:
    """A finding when the check could not read the database. A clear when each query of the
    check worked."""
    if obs.database_error is not None:
        error = _clause(obs.database_error)
        problem = f"{_NO_DATABASE}: {error}" if error else _NO_DATABASE
        return Finding(key=DATABASE_DOWN, problem=problem, fix=_DATABASE_FIX)
    if obs.database is not None:
        return Clear(key=DATABASE_DOWN, clause=FINE[DATABASE_DOWN])
    return Unknown(key=DATABASE_DOWN, why="the check did not read the database")


def _silent(
    key: str, liveness: Liveness | None, *, now: float, zone: "ZoneInfo", awake: float
) -> Result:
    """The rule of ``worker.silent`` and of ``bot.silent``.

    - A finding when the process gave no sign of life for more than ``SILENT_AFTER`` with grace:
      (a) it has no liveness file; (b) its last process stopped cleanly; (c) its marks stopped.
    - A clear for a mark of a process that runs: the real age of the mark is at most
      ``SILENT_AFTER``, the mark is from the last wake check or later, and the file has no
      ``stopped``.
    - An unknown when the file cannot be read, in the grace after a wake, and after a clean stop
      that is not older than ``SILENT_AFTER``: Docker can still start the process. A clean stop
      is never a clear.
    """
    part = key.split(".")[0]
    if liveness is None:
        return Unknown(key=key, why=f"the liveness file of the {part} cannot be read")
    mtime, stopped = liveness.mtime, liveness.stopped
    if not (_in_bound(mtime) and _in_bound(stopped)):
        return Unknown(key=key, why=f"the liveness file of the {part} holds a time out of bound")
    details = _BOT_DETAILS if key == BOT_SILENT else ()
    # A part that cannot start: the first step shows its state and that of migrate.
    start_fix = (
        f"run docker compose ps {part}; if it restarts again and again, "
        f"run docker compose logs --tail 50 {part}; if it did not start, "
        "run docker compose up -d --wait, then run docker compose logs migrate"
    )
    if mtime is None:
        if _eff(now, None, awake) > SILENT_AFTER:
            return Finding(
                key=key, problem=f"the {part} has no liveness file", fix=start_fix, details=details
            )
        return Unknown(key=key, why=f"the {part} has no liveness file yet, in the grace of a wake")
    raw, eff = _raw(now, mtime), _eff(now, mtime, awake)
    if stopped is not None:
        if eff > SILENT_AFTER:
            at = local_time(stopped, now=now, zone=zone)
            return Finding(
                key=key,
                problem=f"the {part} stopped at {at} and gave no sign of life since",
                fix=start_fix,
                details=details,
            )
        return Unknown(key=key, why=f"the {part} stopped cleanly, and it can start again")
    if _recent(now, mtime, awake, SILENT_AFTER):
        return Clear(
            key=key, clause=FINE[key], proof=f"a mark at {local_time(mtime, now=now, zone=zone)}"
        )
    if eff > SILENT_AFTER:
        problem = (
            f"the bot has not reached Telegram for {duration(raw)}"
            if key == BOT_SILENT
            else f"the {part} gave no sign of life for {duration(raw)}"
        )
        return Finding(key=key, problem=problem, fix=_HANGS_FIX[key], details=details)
    return Unknown(
        key=key, why=f"the last mark of the {part} is {duration(raw)} old, in the grace of a wake"
    )


def _chats(bot: Liveness | None, *, now: float) -> Result:
    """The rule of ``bot.chats``: how many capture chats the bot could read at its start. The
    bot writes the fact at its start, so only a fresh file of a bot that runs counts. A bot
    without a token runs idle, reads no chat and writes no fact: a clear of its own."""
    if bot is None:
        return Unknown(key=BOT_CHATS, why="the liveness file of the bot cannot be read")
    mtime = bot.mtime
    if (
        mtime is None
        or bot.stopped is not None
        or not _in_bound(mtime)
        or _raw(now, mtime) > SILENT_AFTER
    ):
        return Unknown(key=BOT_CHATS, why="the bot runs with no fresh mark")
    chats = bot.chats_ready
    if chats is None:
        return Clear(
            key=BOT_CHATS,
            clause="the bot reads no capture chat now",
            proof="it runs without a token",
        )
    if not (len(chats) == 2 and _whole(chats[0], first=0) and _whole(chats[1], first=chats[0])):
        return Unknown(key=BOT_CHATS, why=f"the fact chats_ready is not N of M chats: {chats!r}")
    ready, chats_in_all = chats
    if ready < chats_in_all:
        return Finding(
            key=BOT_CHATS,
            problem=f"at its start, the bot could read {ready} of {chats_in_all} capture chats",
            fix=_CHATS_FIX,
        )
    return Clear(key=BOT_CHATS, clause=FINE[BOT_CHATS], proof=f"{ready} of {chats_in_all}")


def _web(web_ok: bool | None) -> Result:
    """The rule of ``web.down``: a TCP connect to the web app. It has no age, so no grace."""
    if web_ok is None:
        return Unknown(key=WEB_DOWN, why="the check did not try the web app")
    if web_ok:
        return Clear(key=WEB_DOWN, clause=FINE[WEB_DOWN])
    return Finding(
        key=WEB_DOWN, problem="the web app takes no connection on port 3000", fix=_WEB_FIX
    )


def _stuck(queue: Queue, worker: Result, *, now: float, zone: "ZoneInfo", awake: float) -> Result:
    """The rule of ``queue.stuck``: jobs are ready, and no attempt of a job ends.

    - A finding when a job is ready, the oldest ready job and the newest end of an attempt are
      older than ``NO_PROGRESS_AFTER`` with grace, and the worker gives signs of life.
    - A clear when an attempt ended in ``NO_PROGRESS_AFTER``, when no job is ready, or when no
      ready job is older than ``NO_PROGRESS_AFTER``. The end of the attempt and the oldest ready
      job must be from the last wake check or later.
    - An unknown otherwise, also for a silent or unknown worker: one cause, one alert.
    """
    ready, oldest, end = queue.ready, queue.oldest_ready_at, queue.newest_attempt_end_at
    if not (_whole(ready, first=0) and _in_bound(oldest) and _in_bound(end)):
        return Unknown(key=QUEUE_STUCK, why="the view of the queue holds a strange value")
    if end is not None and _recent(now, end, awake, NO_PROGRESS_AFTER):
        return Clear(
            key=QUEUE_STUCK,
            clause=FINE[QUEUE_STUCK],
            proof=f"a job ended at {local_time(end, now=now, zone=zone)}",
        )
    if ready == 0:
        return Clear(key=QUEUE_STUCK, clause=FINE[QUEUE_STUCK], proof="no job is ready")
    if oldest is None:
        return Unknown(key=QUEUE_STUCK, why="jobs are ready, but the oldest one has no time")
    if _recent(now, oldest, awake, NO_PROGRESS_AFTER):
        return Clear(
            key=QUEUE_STUCK,
            clause=FINE[QUEUE_STUCK],
            proof=f"no job is ready for more than {duration(NO_PROGRESS_AFTER)}",
        )
    if not isinstance(worker, Clear):
        return Unknown(key=QUEUE_STUCK, why="the worker gives no sign of life: worker.silent")
    # The second clause follows from the first: here, an end in the grace is from before a wake
    # in the last NO_PROGRESS_AFTER, so the oldest ready job is in the grace too. The clause
    # stays, so the condition names each time of the finding.
    if _eff(now, oldest, awake) <= NO_PROGRESS_AFTER or (
        end is not None and _eff(now, end, awake) <= NO_PROGRESS_AFTER
    ):
        return Unknown(key=QUEUE_STUCK, why="the queue waits, in the grace of a wake")
    jobs = "1 job is ready" if ready == 1 else f"{ready} jobs are ready"
    ended = "ended yet" if end is None else f"ended for {duration(_raw(now, end))}"
    return Finding(
        key=QUEUE_STUCK,
        problem=f"{jobs}, the oldest for {duration(_raw(now, oldest))}, "
        f"and no attempt of a job {ended}",
        fix=_QUEUE_FIX,
    )


# --- The backup ----------------------------------------------------------------------------


def _backup_failed(backup: BackupVerdict | None, *, now: float) -> Result:
    """The rule of ``backup.failed``: the newest verdict of the backup service, while it is
    fresh. An old verdict says nothing about the last backup: ``backup.silent`` covers it."""
    if backup is None:
        return Unknown(key=BACKUP_FAILED, why="no verdict of the backup service is known")
    if not _in_bound(backup.at):
        return Unknown(key=BACKUP_FAILED, why="the time of the backup verdict is out of bound")
    if _raw(now, backup.at) > BACKUP_VERDICT_AGE:
        return Unknown(key=BACKUP_FAILED, why="the verdict of the backup service is old")
    if backup.ok:
        return Clear(key=BACKUP_FAILED, clause=FINE[BACKUP_FAILED])
    text = _clause(backup.text)
    problem = f"the last backup failed: {text}" if text else "the last backup failed"
    return Finding(key=BACKUP_FAILED, problem=problem, fix=_BACKUP_FAILED_FIX)


def _backup_silent(backup: BackupVerdict | None, *, now: float, awake: float) -> Result:
    """The rule of ``backup.silent``: the backup service gave no verdict for more than
    ``BACKUP_VERDICT_AGE``. A clear needs a verdict from the last wake check or later."""
    if backup is None:
        return Unknown(key=BACKUP_SILENT, why="no verdict of the backup service is known")
    if not _in_bound(backup.at):
        return Unknown(key=BACKUP_SILENT, why="the time of the backup verdict is out of bound")
    raw = _raw(now, backup.at)
    if _recent(now, backup.at, awake, BACKUP_VERDICT_AGE):
        return Clear(key=BACKUP_SILENT, clause=FINE[BACKUP_SILENT])
    if _eff(now, backup.at, awake) > BACKUP_VERDICT_AGE:
        return Finding(
            key=BACKUP_SILENT,
            problem=f"the backup service gave no verdict for {duration(raw)}",
            fix=_BACKUP_SILENT_FIX,
        )
    return Unknown(key=BACKUP_SILENT, why="the verdict is old, in the grace of a wake")


# --- Helpers -------------------------------------------------------------------------------


def _raw(now: float, at: float) -> float:
    """The real age of ``at``. It is never less than 0, also when the clock went back."""
    return max(0.0, now - at)


def _recent(now: float, at: float, awake: float, limit: float) -> bool:
    """True when ``at`` is positive evidence by its age: its real age is at most ``limit``, and
    it is from the last wake check or later. A step back of the clock that is longer than the
    age of ``at`` is a limit: ``at`` is then after the wake check of the step."""
    return at >= awake and _raw(now, at) <= limit


def _eff(now: float, at: float | None, awake: float) -> float:
    """The age of ``at`` with grace: it counts from the last wake check when the wake is later.
    A missing ``at`` counts from the wake."""
    return max(0.0, now - (awake if at is None else max(at, awake)))


def _in_bound(at: float | None) -> bool:
    """None, or a time in the bound of the state: at least 0 and less than ``LAST_TIME``. So
    ``local_time`` can write it in each zone. NaN is out of the bound."""
    return at is None or 0.0 <= at < LAST_TIME


def _whole(count: object, *, first: int) -> bool:
    """A whole number from ``first`` that a bigint of the database can hold. A bool is no
    count."""
    return type(count) is int and first <= count < _COUNT_END


def _text(value: object) -> bool:
    """True when ``value`` is a text, also a member of a ``StrEnum``. The declared type of a kind
    is a text, but a strange view can hold another type."""
    return isinstance(value, str)


def _clause(text: str) -> str:
    """``text`` as the end of one clause: one line, each run of white space one space, and no
    final period, because the message adds one."""
    return " ".join(text.split()).rstrip(". ")
