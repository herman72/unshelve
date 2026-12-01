"""The timelines of the spec of m6-7c, section 4.10, through ``check`` and a fake loop
(docs/learn/55, parts 6 and 7).

- The notices: the budget (T3) and the dead jobs (T5).
- The alerts of issue #154: a revoked key (T1), no progress (T4), the worker hangs (T6), the
  migration fails (T9), the Mac sleeps (T11), Telegram cannot be reached (T12), the token is
  revoked (T13), the first start (T17), the database is down (T18), a batch gives up (T19), and
  a retry without the mark (T20).

The checks come at :00 of each minute, and each loop body takes 0.4 s, unless a test says
otherwise. A message is delivered at the time of its check. Each test checks the exact texts and
the exact times of the messages.
"""

import math
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal

from tests.watch.timeline import HELSINKI, Loop, Sent, at, budget, clock, view
from unshelve.watch.decide import Delivery, Outcome, PingVerdict, ping_verdict, restarted
from unshelve.watch.limits import CHECK_EVERY, DEAD_EVERY
from unshelve.watch.observations import (
    Budget,
    DeadJobs,
    Liveness,
    Observation,
    Queue,
    Refusals,
)
from unshelve.watch.results import Clear
from unshelve.watch.rules import evaluate
from unshelve.watch.state import Kind, Notice, Phase

BUDGET = "budget.used"
DEAD = "dead.new"
BUDGET_FIX = (
    "Fix: to run more today, raise UNSHELVE_LLM_DAILY_BUDGET_USD in .env, "
    "then run docker compose up -d --wait."
)
DEAD_FIX = "Fix: run docker compose logs --since 2h worker, or open the page /stats."


def _budget_text(limit: str, spent: str, waiting: int) -> str:
    one = waiting == 1
    return "\n".join(
        [
            f"Unshelve needs a look: the daily budget of {limit} is used ({spent} today).",
            f"{waiting} job waits for the next day."
            if one
            else f"{waiting} jobs wait for the next day.",
            "Nothing is lost: the job goes on after 00:00 (Europe/Helsinki)."
            if one
            else "Nothing is lost: the jobs go on after 00:00 (Europe/Helsinki).",
            "A higher budget helps only new jobs.",
            BUDGET_FIX,
        ]
    )


def _times(loop: Loop) -> list[str]:
    return [clock(message.at) for message in loop.sent]


# --- T3: the budget is used ---------------------------------------------------------------

# Tue 24 Nov 2026 and Wed 25 Nov 2026 in Europe/Helsinki (UTC+2).
T3_SPENT = at("2026-11-24 14:20:30")  # a call ends, and $1.0021 is spent
T3_WAITS = at("2026-11-24 14:25:10")  # a job meets the budget check and waits for Wed 00:00
T3_MIDNIGHT = at("2026-11-25 00:00")  # the day of the ledger starts again
T3_AGAIN = at("2026-11-25 14:58:40")  # the budget of Wed is used, and 2 jobs wait

T3_TUE = _budget_text("$1.00", "$1.0021", 1)
T3_WED = _budget_text("$1.00", "$1.0004", 2)


def _t3(now: float) -> Observation:
    if now < T3_SPENT:
        money = budget("0.9500")
    elif now < T3_WAITS:
        money = budget("1.0021")
    elif now < T3_MIDNIGHT:
        money = budget("1.0021", waiting=1)
    elif now < T3_AGAIN:
        money = budget("0.3100")
    else:
        money = budget("1.0004", waiting=2)
    return view(now, money=money)


def test_t3_the_budget_gives_one_notice_on_tue_and_one_on_wed() -> None:
    loop = Loop()

    outcomes = loop.run(at("2026-11-24 14:00"), at("2026-11-25 15:30"), _t3)

    assert loop.sent == [
        Sent(at("2026-11-24 14:27"), Kind.NEEDS_A_LOOK, BUDGET, T3_TUE),
        Sent(at("2026-11-25 15:00"), Kind.NEEDS_A_LOOK, BUDGET, T3_WED),
    ], _times(loop)
    assert loop.state.notices[BUDGET].last_day == "2026-11-25"
    assert loop.state.notices[BUDGET].last_at == at("2026-11-25 15:00")
    # The first check after the start is a wake check, and each other check is normal.
    assert [outcome.state.last_normal_at is None for outcome in outcomes[:1]] == [True]


def test_t3_the_notice_of_tue_is_delivered_at_1427_and_sets_the_local_date() -> None:
    loop = Loop()

    loop.run(at("2026-11-24 14:00"), at("2026-11-24 14:27"), _t3)

    assert loop.state.notices == {
        BUDGET: Notice(seen=2, last_at=at("2026-11-24 14:27"), last_day="2026-11-24")
    }
    assert loop.state.outbox == ()


def test_t3_the_budget_is_used_without_a_waiting_job_and_no_notice_comes() -> None:
    # From 14:20:30 the budget is used, but no job waits until 14:25:10: a clear.
    loop = Loop()

    loop.run(at("2026-11-24 14:00"), at("2026-11-24 14:25"), _t3)

    assert loop.sent == []
    # A clear keeps no record of a notice that has none.
    assert loop.state.notices == {}


def test_t3_from_1428_to_2359_the_budget_stays_used_and_nothing_goes_out() -> None:
    loop = Loop()

    outcomes = loop.run(at("2026-11-24 14:00"), at("2026-11-24 23:59"), _t3)

    assert [clock(sent.at) for sent in loop.sent] == ["Tue 24 Nov 14:27:00 EET"]
    assert all(outcome.send == () for outcome in outcomes[28:])
    assert (
        loop.state.notices[BUDGET].seen
        == 2 + (at("2026-11-24 23:59") - at("2026-11-24 14:27")) / 60
    )


def test_t3_at_wed_0000_the_budget_is_free_and_the_notice_has_seen_0() -> None:
    loop = Loop()

    loop.run(at("2026-11-24 14:00"), at("2026-11-24 23:59"), _t3)
    outcome = loop.tick(T3_MIDNIGHT, _t3(T3_MIDNIGHT))

    assert outcome.send == ()
    assert outcome.state.notices == {
        BUDGET: Notice(seen=0, last_at=at("2026-11-24 14:27"), last_day="2026-11-24")
    }


# The end of summer time: Sun 25 Oct 2026 has 25 h. 00:30 is in EEST (UTC+3), and 23:30 is in
# EET (UTC+2).
DST_USED = at("2026-10-25 00:28:40")  # the jobs of the night use the budget of Sun
DST_RAISED = at("2026-10-25 00:40")  # a higher budget of $2.00 is in force
DST_AGAIN = at("2026-10-25 23:28:30")  # the higher budget is used too


def _dst(now: float) -> Observation:
    if now < DST_USED:
        money = budget("0.5000")
    elif now < DST_RAISED:
        money = budget("1.0003", waiting=4)
    elif now < DST_AGAIN:
        money = budget("1.0003", "2.00", waiting=4)
    else:
        money = budget("2.0011", "2.00", waiting=1)
    return view(now, money=money)


def test_t3_the_dst_day_has_one_notice_also_when_the_next_finding_is_86400_s_later() -> None:
    loop = Loop()

    loop.run(at("2026-10-25 00:20"), at("2026-10-25 23:59"), _dst)

    assert at("2026-10-25 23:30") - at("2026-10-25 00:30") == 86400.0
    assert loop.sent == [
        Sent(at("2026-10-25 00:30"), Kind.NEEDS_A_LOOK, BUDGET, _budget_text("$1.00", "$1.0003", 4))
    ], _times(loop)
    assert loop.state.notices[BUDGET] == Notice(
        seen=31, last_at=at("2026-10-25 00:30"), last_day="2026-10-25"
    )


def test_t3_the_dst_day_gives_the_next_notice_on_the_next_local_date() -> None:
    loop = Loop()

    loop.run(at("2026-10-25 00:20"), at("2026-10-26 00:00"), _dst)

    assert _times(loop) == ["Sun 25 Oct 00:30:00 EEST", "Mon 26 Oct 00:00:00 EET"]
    assert loop.sent[1].text == _budget_text("$2.00", "$2.0011", 1)


def _backlog(now: float) -> Observation:
    """The backlog case: the jobs that wait run at 00:00 and use the budget of the new day."""
    if now < at("2026-10-24 23:57:30"):
        money = budget("0.9100", waiting=0)
    elif now < at("2026-10-25 00:00"):
        money = budget("1.0012", waiting=3)
    elif now < at("2026-10-25 00:13:40"):
        money = budget("0.4000", waiting=0)
    else:
        money = budget("1.0042", waiting=3)
    return view(now, money=money)


def test_t3_a_notice_at_2359_and_one_after_0000_are_both_delivered() -> None:
    loop = Loop()

    loop.run(at("2026-10-24 23:50"), at("2026-10-25 00:20"), _backlog)

    assert loop.sent == [
        Sent(
            at("2026-10-24 23:59"), Kind.NEEDS_A_LOOK, BUDGET, _budget_text("$1.00", "$1.0012", 3)
        ),
        Sent(
            at("2026-10-25 00:15"), Kind.NEEDS_A_LOOK, BUDGET, _budget_text("$1.00", "$1.0042", 3)
        ),
    ], _times(loop)


def _late(now: float) -> Observation:
    """Tue: $1.0021 of the budget is used, and 1 job waits. Wed: $1.0042 is used, and 3 jobs
    wait."""
    if now < T3_MIDNIGHT:
        return view(now, money=budget("1.0021", waiting=1))
    return view(now, money=budget("1.0042", waiting=3))


def test_t3_a_notice_that_waits_over_a_sleep_past_midnight_goes_out_with_the_numbers_of_wed() -> (
    None
):
    # Telegram fails at 22:52 and 22:53, so the notice of Tue waits. The computer sleeps until
    # Wed 07:00, and the wake check sets seen 0. The finding at 07:01 gives the notice that waits
    # the numbers of Wed, and the check sends it. Its delivery sets the date of Wed.
    loop = Loop()

    loop.run(at("2026-11-24 22:50"), at("2026-11-24 22:51"), _late)
    for failed in (at("2026-11-24 22:52"), at("2026-11-24 22:53")):
        loop.tick(failed, _late(failed), delivery=Delivery.FAILED)
    loop.run(at("2026-11-25 07:00"), at("2026-11-25 07:05"), _late)

    assert loop.sent == [
        Sent(at("2026-11-25 07:01"), Kind.NEEDS_A_LOOK, BUDGET, _budget_text("$1.00", "$1.0042", 3))
    ], _times(loop)
    assert loop.state.notices[BUDGET] == Notice(
        seen=5, last_at=at("2026-11-25 07:01"), last_day="2026-11-25"
    )


# --- T5: dead jobs ------------------------------------------------------------------------

# Tue 24 Nov 2026 in Europe/Helsinki (UTC+2). Five publish_feed jobs fail for good.
T5_DEATHS = [
    at("2026-11-24 10:00:05"),
    at("2026-11-24 10:00:40"),
    at("2026-11-24 10:01:10"),
    at("2026-11-24 10:30:20"),
    at("2026-11-24 10:30:50"),
]
T5_ERROR = "cannot run git: [Errno 2] No such file or directory: 'git'"
T5_FIRST = (
    "Unshelve needs a look: 3 jobs failed for good (publish_feed: 3).\n"
    "The last error: cannot run git: [Errno 2] No such file or directory: 'git'.\n" + DEAD_FIX
)
T5_SECOND = T5_FIRST.replace(
    "3 jobs failed for good (publish_feed: 3)", "2 jobs failed for good (publish_feed: 2)"
)


def _t5(now: float) -> Observation:
    died = sum(1 for death in T5_DEATHS if death <= now)
    dead = DeadJobs(
        totals=(("enrich_item", 1), ("publish_feed", 2 + died)),
        newest_kind="publish_feed",
        newest_error=T5_ERROR if died else None,
    )
    return view(now, money=Budget(Decimal("0.10"), Decimal("1.00"), waiting=0), dead=dead)


def test_t5_dead_jobs_give_a_notice_at_1002_and_the_next_one_hour_later() -> None:
    loop = Loop()

    loop.run(at("2026-11-24 09:58"), at("2026-11-24 11:10"), _t5)

    assert loop.sent == [
        Sent(at("2026-11-24 10:02"), Kind.NEEDS_A_LOOK, DEAD, T5_FIRST),
        Sent(at("2026-11-24 11:02"), Kind.NEEDS_A_LOOK, DEAD, T5_SECOND),
    ], _times(loop)
    assert loop.sent[1].at - loop.sent[0].at == DEAD_EVERY
    assert loop.state.memory.dead_base == {"enrich_item": 1, "publish_feed": 7}
    assert loop.state.notices[DEAD].last_at == at("2026-11-24 11:02")


def test_t5_the_first_check_sets_the_baseline_and_sends_nothing() -> None:
    loop = Loop()

    outcome = loop.tick(at("2026-11-24 09:58"), _t5(at("2026-11-24 09:58")))

    assert outcome.send == ()
    assert loop.state.memory.dead_base == {"enrich_item": 1, "publish_feed": 2}
    assert loop.state.outbox == ()


def test_t5_the_notice_at_1002_has_the_totals_as_facts_and_moves_the_baseline() -> None:
    loop = Loop()

    loop.run(at("2026-11-24 09:58"), at("2026-11-24 10:01"), _t5)
    outcome = loop.tick(at("2026-11-24 10:02"), _t5(at("2026-11-24 10:02")))

    assert [dict(message.facts) for message in outcome.state.outbox] == [
        {"enrich_item": 1, "publish_feed": 5}
    ]
    assert loop.state.memory.dead_base == {"enrich_item": 1, "publish_feed": 5}
    assert loop.state.notices[DEAD] == Notice(
        seen=2, last_at=at("2026-11-24 10:02"), last_day="2026-11-24"
    )


def test_t5_at_1003_the_result_is_a_clear_and_seen_is_0() -> None:
    loop = Loop()

    loop.run(at("2026-11-24 09:58"), at("2026-11-24 10:03"), _t5)

    assert loop.state.notices[DEAD].seen == 0
    assert len(loop.sent) == 1


def test_t5_at_1032_the_gate_is_closed_and_nothing_waits() -> None:
    loop = Loop()

    outcomes = loop.run(at("2026-11-24 09:58"), at("2026-11-24 11:01"), _t5)

    assert len(loop.sent) == 1
    assert loop.state.notices[DEAD].seen == 31
    assert all(outcome.state.outbox == () for outcome in outcomes[5:])


T5_ONE = T5_FIRST.replace(
    "3 jobs failed for good (publish_feed: 3)", "1 job failed for good (publish_feed: 1)"
)


def _back(now: float) -> Observation:
    """After the clock went back 2 h: the 3 jobs of 10:00 are dead, and one more publish_feed
    job fails at 08:10 by the new clock."""
    died = 4 if now >= at("2026-11-24 08:10") else 3
    dead = DeadJobs(
        totals=(("enrich_item", 1), ("publish_feed", 2 + died)),
        newest_kind="publish_feed",
        newest_error=T5_ERROR,
    )
    return view(now, money=Budget(Decimal("0.10"), Decimal("1.00"), waiting=0), dead=dead)


def test_t5_after_the_clock_went_back_2_h_the_next_notice_waits_for_1102() -> None:
    # The notice goes out at 10:02. After the check at 10:05, the clock goes back 2 h. The last
    # delivery is then in the future, and the gate opens 3600 s after it: at 11:02 by the new
    # clock, not at 08:11, the second finding of the new job.
    loop = Loop()

    loop.run(at("2026-11-24 09:58"), at("2026-11-24 10:05"), _t5)
    loop.run(at("2026-11-24 08:06"), at("2026-11-24 11:10"), _back)

    assert loop.sent == [
        Sent(at("2026-11-24 10:02"), Kind.NEEDS_A_LOOK, DEAD, T5_FIRST),
        Sent(at("2026-11-24 11:02"), Kind.NEEDS_A_LOOK, DEAD, T5_ONE),
    ], _times(loop)
    assert loop.state.memory.dead_base == {"enrich_item": 1, "publish_feed": 6}


# --- The alerts: helpers ------------------------------------------------------------------

MODEL = "model.refused"
WORKER = "worker.silent"
BOT = "bot.silent"
WEB = "web.down"
DATABASE = "database.down"
QUEUE = "queue.stuck"
# The fixes and the details of the texts, character for character.
KEY_FIX = (
    "Fix: put a working ANTHROPIC_API_KEY into .env, run docker compose up -d --wait, "
    "then run docker compose exec worker unshelve llm check."
)
HANGS_FIX = (
    "Fix: run docker compose restart worker; if it stops again, "
    "run docker compose logs --tail 100 worker."
)
TELEGRAM_FIX = (
    "Fix: run docker compose restart bot; if that does not help, "
    "check the network and UNSHELVE_TELEGRAM_BOT_TOKEN in .env."
)
TELEGRAM = "New posts wait at Telegram for up to 24 h."
NO_CARD = "1 item was saved without a card. Open it in the web app, and press Process again."
NO_SCORES = "1 item got no scores. Run docker compose exec worker unshelve goals rescore."
RETRY = "The jobs that waited try again within 60 min."


def _start_fix(part: str) -> str:
    """The fix of a process that stopped, or that has no liveness file."""
    return (
        f"Fix: run docker compose ps {part}; if it restarts again and again, "
        f"run docker compose logs --tail 50 {part}; if it did not start, "
        "run docker compose up -d --wait, then run docker compose logs migrate."
    )


def _marks(now: float, first: float, every: float = 10.0) -> float | None:
    """The newest mark at ``now`` of a process that marks each ``every`` s from ``first``, or
    None before its first mark."""
    if now < first:
        return None
    return first + every * math.floor((now - first) / every)


def _with(
    now: float,
    *,
    worker: Liveness | None = None,
    bot: Liveness | None = None,
    model: Refusals | None = None,
    queue: Queue | None = None,
    web_ok: bool | None = True,
) -> Observation:
    """``view(now)`` with the parts of a timeline. A part that is None stays as ``view`` has
    it, except ``web_ok``."""
    seen = view(now)
    database = seen.database
    assert database is not None
    return replace(
        seen,
        worker=seen.worker if worker is None else worker,
        bot=seen.bot if bot is None else bot,
        database=replace(
            database,
            model=model,
            queue=database.queue if queue is None else queue,
        ),
        web_ok=web_ok,
    )


def _every(
    loop: Loop,
    start: float,
    end: float,
    observe: Callable[[float], Observation],
    *,
    delivery: Delivery = Delivery.SENT,
) -> dict[float, Outcome]:
    """A check at each minute from ``start`` to ``end``, both included, each with ``delivery``.
    The outcome of each check, by its time."""
    outcomes: dict[float, Outcome] = {}
    now = start
    while now <= end:
        outcomes[now] = loop.tick(now, observe(now), delivery=delivery)
        now += CHECK_EVERY
    return outcomes


# --- T1: a revoked key ----------------------------------------------------------------------

# Tue 24 Nov 2026 in Europe/Helsinki (UTC+2). The newest call of the model is at 01:50. At
# 02:00 the key is revoked. The five tries of an enrich_item job fail; the waits are 2, 8, 32
# and 60 min. The fifth try saves the item without a card and writes enrich_failed.
T1_ERROR = "model: 401 authentication_error: a person must fix it"
T1_SUCCESS = at("2026-11-24 01:50")
T1_TRIES = (
    at("2026-11-24 02:03:10"),
    at("2026-11-24 02:05:10"),
    at("2026-11-24 02:13:10"),
    at("2026-11-24 02:45:10"),
    at("2026-11-24 03:45:10"),
)
# The variant with an active goal: a score_item job starts when the item is ready.
T1_SCORES = (
    at("2026-11-24 03:45:15"),
    at("2026-11-24 03:47:15"),
    at("2026-11-24 03:55:15"),
    at("2026-11-24 04:27:15"),
    at("2026-11-24 05:27:15"),
)
# llm check writes one row of the model after the new key is in .env.
T1_CHECK = at("2026-11-24 09:12:25")
N_T1 = (
    "Unshelve needs a look: the Claude API refuses the key (401 authentication_error).\n"
    "1 enrich_item job waits. Its next try is at 02:05.\n" + KEY_FIX
)
F_T1 = (
    "Unshelve is fine again: the Claude API answers again (a call at 09:12 worked). "
    "The alert was open for 7 h 9 min.\n" + NO_CARD
)
R_T1 = (
    "Unshelve reminder: 1 alert still open.\n"
    "- Open since Tue 24 Nov 02:05 (1 d): the Claude API refuses the key "
    "(401 authentication_error). " + KEY_FIX
)


def _t1_model(now: float, *, goal: bool = False, fixed: bool = True) -> Refusals:
    """The view of the Claude API at ``now``: the waiting job, or the marked events that are
    newer than the newest success. The newest failure is not filtered by the success."""
    success = T1_CHECK if fixed and now >= T1_CHECK else T1_SUCCESS
    tries = [t for t in T1_TRIES if t <= now]
    scores = [t for t in T1_SCORES if t <= now] if goal else []
    if not tries:
        return Refusals(newest_failure_at=None, newest_success_at=success)
    waiting: list[tuple[str, int]] = []
    next_try = None
    events: list[tuple[str, float]] = []
    if len(tries) < len(T1_TRIES):
        waiting.append(("enrich_item", 1))
        next_try = T1_TRIES[len(tries)]
    else:
        events.append(("enrich_failed", T1_TRIES[-1]))
    if scores and len(scores) < len(T1_SCORES):
        waiting.append(("score_item", 1))
        next_try = T1_SCORES[len(scores)]
    elif scores:
        events.append(("score_failed", T1_SCORES[-1]))
    return Refusals(
        newest_failure_at=max([tries[-1], *scores]),
        newest_success_at=success,
        error=T1_ERROR,
        waiting=tuple(waiting) if tries[-1] > success else (),
        next_try_at=next_try,
        last_try_at=next_try,
        gave_up=tuple((kind, 1) for kind, when in events if when > success),
    )


def _t1(now: float) -> Observation:
    return _with(now, model=_t1_model(now))


def test_t1_a_revoked_key_gives_a_needs_a_look_at_0205_and_fine_again_at_0914() -> None:
    loop = Loop()

    _every(loop, at("2026-11-24 02:00"), at("2026-11-24 09:20"), _t1)

    assert loop.sent == [
        Sent(at("2026-11-24 02:05"), Kind.NEEDS_A_LOOK, MODEL, N_T1),
        Sent(at("2026-11-24 09:14"), Kind.FINE_AGAIN, MODEL, F_T1),
    ], _times(loop)


def test_t1_the_end_of_the_waiting_job_is_no_proof_and_the_alert_stays_open() -> None:
    # At 03:45:10 the fifth try gives up, and no marked job waits. The marked enrich_failed event
    # keeps the failure in view: a finding with the line about the item without a card.
    loop = Loop()

    outcomes = _every(loop, at("2026-11-24 02:00"), at("2026-11-24 09:12"), _t1)

    before = outcomes[at("2026-11-24 03:45")].state.alerts[MODEL]
    after = outcomes[at("2026-11-24 03:46")].state.alerts[MODEL]
    assert before.details == ("1 enrich_item job waits. Its next try is at 03:45.",)
    assert before.after == (RETRY,)
    assert after.details == (NO_CARD,)
    assert after.after == (NO_CARD,)
    assert all(
        outcome.state.alerts[MODEL].phase is Phase.OPEN
        for now, outcome in outcomes.items()
        if now >= at("2026-11-24 02:05")
    )
    assert [sent.at for sent in loop.sent] == [at("2026-11-24 02:05")]


def test_t1_with_an_active_goal_the_fine_again_names_the_item_with_no_scores() -> None:
    loop = Loop()

    outcomes = _every(
        loop,
        at("2026-11-24 02:00"),
        at("2026-11-24 09:14"),
        lambda now: _with(now, model=_t1_model(now, goal=True)),
    )

    assert outcomes[at("2026-11-24 03:46")].state.alerts[MODEL].details == (
        "1 score_item job waits. Its next try is at 03:47.",
        NO_CARD,
    )
    assert outcomes[at("2026-11-24 03:46")].state.alerts[MODEL].after == (NO_CARD, RETRY)
    # The fifth try of the scores writes a marked score_failed at 05:27:15.
    assert outcomes[at("2026-11-24 05:27")].state.memory.failed_at == {
        MODEL: at("2026-11-24 04:27:15")
    }
    assert outcomes[at("2026-11-24 05:28")].state.memory.failed_at == {
        MODEL: at("2026-11-24 05:27:15")
    }
    assert loop.sent == [
        Sent(at("2026-11-24 02:05"), Kind.NEEDS_A_LOOK, MODEL, N_T1),
        Sent(at("2026-11-24 09:14"), Kind.FINE_AGAIN, MODEL, f"{F_T1}\n{NO_SCORES}"),
    ], _times(loop)


def test_t1_a_restart_of_the_watcher_at_0912_delays_the_fine_again_by_one_check() -> None:
    # up -d also makes a new watch container. Its first check, at 09:13, is a wake check: the
    # alert stays open, and nothing goes out. The fine again comes 2 normal checks later.
    loop = Loop()

    _every(loop, at("2026-11-24 02:00"), at("2026-11-24 09:12"), _t1)
    loop.state = restarted(loop.state)
    outcomes = _every(loop, at("2026-11-24 09:13"), at("2026-11-24 09:20"), _t1)

    assert outcomes[at("2026-11-24 09:13")].send == ()
    assert outcomes[at("2026-11-24 09:13")].state.alerts[MODEL].phase is Phase.OPEN
    assert loop.sent == [
        Sent(at("2026-11-24 02:05"), Kind.NEEDS_A_LOOK, MODEL, N_T1),
        Sent(
            at("2026-11-24 09:15"),
            Kind.FINE_AGAIN,
            MODEL,
            F_T1.replace("open for 7 h 9 min", "open for 7 h 10 min"),
        ),
    ], _times(loop)


def test_t1_if_nobody_fixes_the_key_the_reminder_goes_out_on_wed_at_0205() -> None:
    loop = Loop()

    _every(
        loop,
        at("2026-11-24 02:00"),
        at("2026-11-25 02:06"),
        lambda now: _with(now, model=_t1_model(now, fixed=False)),
    )

    assert loop.sent == [
        Sent(at("2026-11-24 02:05"), Kind.NEEDS_A_LOOK, MODEL, N_T1),
        Sent(at("2026-11-25 02:05"), Kind.REMINDER, None, R_T1),
    ], _times(loop)


# --- T4: no progress ------------------------------------------------------------------------

# Tue 24 Nov 2026. The newest attempt ends at 10:59:40. A deploy at 10:59:50 enqueues a job of a
# kind that the running worker does not know, so it stays ready. The worker marks at each round.
# After up -d --build at 11:20, a job finishes at 11:20:40.
T4_END = at("2026-11-24 10:59:40")
T4_READY = at("2026-11-24 10:59:50")
T4_DONE = at("2026-11-24 11:20:40")
N_T4 = (
    "Unshelve needs a look: 1 job is ready, the oldest for 6 min 10 s, "
    "and no attempt of a job ended for 6 min 20 s.\n"
    "Fix: run docker compose logs --tail 100 worker; if it shows no job.finished line, "
    "run docker compose up -d --build --wait."
)
F_T4 = (
    "Unshelve is fine again: the worker makes progress again (a job ended at 11:20). "
    "The alert was open for 16 min."
)


def _t4(now: float) -> Observation:
    if now < T4_END:
        queue = Queue(ready=0, oldest_ready_at=None, newest_attempt_end_at=now - 30.0)
    elif now < T4_READY:
        queue = Queue(ready=0, oldest_ready_at=None, newest_attempt_end_at=T4_END)
    elif now < T4_DONE:
        queue = Queue(ready=1, oldest_ready_at=T4_READY, newest_attempt_end_at=T4_END)
    else:
        queue = Queue(ready=0, oldest_ready_at=None, newest_attempt_end_at=T4_DONE)
    return _with(now, queue=queue)


def test_t4_no_progress_gives_a_needs_a_look_at_1106_and_fine_again_at_1122() -> None:
    loop = Loop()

    outcomes = _every(loop, at("2026-11-24 10:55"), at("2026-11-24 11:25"), _t4)

    assert QUEUE not in outcomes[at("2026-11-24 11:04")].state.alerts
    assert outcomes[at("2026-11-24 11:05")].state.alerts[QUEUE].phase is Phase.PENDING
    assert loop.sent == [
        Sent(at("2026-11-24 11:06"), Kind.NEEDS_A_LOOK, QUEUE, N_T4),
        Sent(at("2026-11-24 11:22"), Kind.FINE_AGAIN, QUEUE, F_T4),
    ], _times(loop)


# The import case: 500 fetch jobs are ready from 10:00. One ends each 3 s. From 10:30, 12 links
# to one host time out after 30 s each.
T4_IMPORT = at("2026-11-24 10:00")
T4_TIMEOUTS = at("2026-11-24 10:30")


def _import(now: float) -> Observation:
    if T4_TIMEOUTS <= now < T4_TIMEOUTS + 12 * 30.0:
        end = _marks(now, T4_TIMEOUTS, 30.0)
    else:
        end = _marks(now, T4_IMPORT, 3.0)
    queue = Queue(ready=500, oldest_ready_at=T4_IMPORT, newest_attempt_end_at=end)
    return _with(now, queue=queue)


def test_t4_the_import_case_gives_a_clear_at_each_check() -> None:
    loop = Loop()

    outcomes = _every(loop, at("2026-11-24 10:00"), at("2026-11-24 11:00"), _import)

    assert loop.sent == []
    assert all(QUEUE not in outcome.state.alerts for outcome in outcomes.values())
    # Each check gives a clear, not only no finding: an end of an attempt at most 30 s ago is
    # the proof of progress.
    for now, outcome in outcomes.items():
        result = evaluate(_import(now), outcome.state.memory, now=now, zone=HELSINKI)[QUEUE]
        assert isinstance(result, Clear), (clock(now), result)


# --- T6: the worker hangs -------------------------------------------------------------------

# Tue 24 Nov 2026. The last mark is at 09:00:00. At 09:20 a restart kills the blocked process,
# and the new process marks at 09:20:12 and each 10 s after it.
T6_LAST = at("2026-11-24 09:00")
T6_NEW = at("2026-11-24 09:20:12")
N_T6 = "Unshelve needs a look: the worker gave no sign of life for 5 min.\n" + HANGS_FIX
F_T6 = (
    "Unshelve is fine again: the worker gives signs of life again (a mark at 09:21). "
    "The alert was open for 17 min."
)


def _t6(now: float) -> Observation:
    if now < T6_NEW:
        worker = Liveness(mtime=min(_marks(now, 0.0) or 0.0, T6_LAST), started=1795400000)
    else:
        worker = Liveness(mtime=_marks(now, T6_NEW), started=int(T6_NEW))
    return _with(now, worker=worker)


def test_t6_the_worker_hangs_and_the_needs_a_look_comes_at_0905() -> None:
    loop = Loop()

    outcomes = _every(loop, at("2026-11-24 08:55"), at("2026-11-24 09:25"), _t6)

    # 09:03: the mark is 180 s old, and 180 is not more than 180.
    assert WORKER not in outcomes[at("2026-11-24 09:03")].state.alerts
    assert outcomes[at("2026-11-24 09:04")].state.alerts[WORKER].phase is Phase.PENDING
    assert outcomes[at("2026-11-24 09:04")].send == ()
    assert loop.sent == [
        Sent(at("2026-11-24 09:05"), Kind.NEEDS_A_LOOK, WORKER, N_T6),
        Sent(at("2026-11-24 09:22"), Kind.FINE_AGAIN, WORKER, F_T6),
    ], _times(loop)


def _t6_hung(now: float) -> Observation:
    """The worker of T6 that still hangs: its mark stays at 09:00, also on a clock that went
    back."""
    return _with(now, worker=Liveness(mtime=T6_LAST, started=1795400000))


def test_t6_after_the_clock_went_back_10_min_the_old_mark_gives_no_fine_again() -> None:
    # The alert opens at 09:05. After the check at 09:10, the clock goes back 10 min, so the
    # next check is a wake check at 09:01 on the new clock. At 09:02 the mark of 09:00 is 2 min
    # old by the real clock, but it is from before the wake check: an unknown, not a clear.
    loop = Loop()

    _every(loop, at("2026-11-24 08:55"), at("2026-11-24 09:10"), _t6)
    after = _every(loop, at("2026-11-24 09:01"), at("2026-11-24 09:12"), _t6_hung)

    assert after[at("2026-11-24 09:01")].state.memory.awake_since == at("2026-11-24 09:01")
    assert all(outcome.state.alerts[WORKER].phase is Phase.OPEN for outcome in after.values())
    assert loop.sent == [Sent(at("2026-11-24 09:05"), Kind.NEEDS_A_LOOK, WORKER, N_T6)]


def test_t6_a_step_back_longer_than_the_age_of_the_mark_still_gives_a_false_fine_again() -> None:
    # A limit. After the check at 09:11, the clock goes back 12 min 40 s, and the wake check of
    # the step is at 08:59:20. The mark of 09:00 is after it, so it looks new: two clears close
    # the alert at 09:01:20. The mark gets old again, and the alert opens again at 09:04:20.
    loop = Loop()

    _every(loop, at("2026-11-24 08:55"), at("2026-11-24 09:11"), _t6)
    _every(loop, at("2026-11-24 08:59:20"), at("2026-11-24 09:06:20"), _t6_hung)

    assert loop.sent == [
        Sent(at("2026-11-24 09:05"), Kind.NEEDS_A_LOOK, WORKER, N_T6),
        Sent(
            at("2026-11-24 09:01:20"),
            Kind.FINE_AGAIN,
            WORKER,
            "Unshelve is fine again: the worker gives signs of life again (a mark at 09:00). "
            "The alert was open for 0 s.",
        ),
        Sent(
            at("2026-11-24 09:04:20"),
            Kind.NEEDS_A_LOOK,
            WORKER,
            "Unshelve needs a look: the worker gave no sign of life for 4 min 20 s.\n" + HANGS_FIX,
        ),
    ], _times(loop)


# --- T9: the migration fails after an update ------------------------------------------------

# Tue 24 Nov 2026. At 19:59:55 the old worker and bot stop cleanly. Migrate fails, so they never
# start again. The watch service starts at 20:00:06, and its first check is a wake check.
T9_STOP = at("2026-11-24 19:59:55")
T9_START = at("2026-11-24 20:00:06")
N_T9_WORKER = (
    "Unshelve needs a look: the worker stopped at 19:59 and gave no sign of life since.\n"
    + _start_fix("worker")
)
N_T9_BOT = (
    "Unshelve needs a look: the bot stopped at 19:59 and gave no sign of life since.\n"
    f"{TELEGRAM}\n" + _start_fix("bot")
)
N_T9_WEB = (
    "Unshelve needs a look: the web app takes no connection on port 3000.\n"
    "Fix: run docker compose ps; if web did not start, run docker compose up -d --wait, "
    "then run docker compose logs migrate; else run docker compose logs --tail 100 web."
)


def _t9(now: float, *, web: bool = True) -> Observation:
    stopped = Liveness(mtime=T9_STOP, started=1795400000, stopped=int(T9_STOP))
    queue = Queue(ready=0, oldest_ready_at=None, newest_attempt_end_at=T9_STOP - 5.0)
    return _with(now, worker=stopped, bot=stopped, queue=queue, web_ok=web)


def test_t9_the_worker_and_the_bot_that_stopped_give_two_needs_a_look_at_200506() -> None:
    loop = Loop()

    outcomes = _every(loop, T9_START, at("2026-11-24 20:10:06"), _t9)

    # The grace after the wake check of the start: unknown at 20:01:06, 20:02:06 and 20:03:06.
    for now in (at("2026-11-24 20:01:06"), at("2026-11-24 20:02:06"), at("2026-11-24 20:03:06")):
        assert outcomes[now].state.alerts == {}, clock(now)
    assert outcomes[at("2026-11-24 20:04:06")].state.alerts[WORKER].phase is Phase.PENDING
    assert loop.sent == [
        Sent(at("2026-11-24 20:05:06"), Kind.NEEDS_A_LOOK, BOT, N_T9_BOT),
        Sent(at("2026-11-24 20:05:06"), Kind.NEEDS_A_LOOK, WORKER, N_T9_WORKER),
    ], _times(loop)


def test_t9_when_the_web_app_does_not_start_three_needs_a_look_go_out() -> None:
    # A TCP probe has no age, so the web app gets no grace.
    loop = Loop()

    _every(loop, T9_START, at("2026-11-24 20:10:06"), lambda now: _t9(now, web=False))

    assert loop.sent == [
        Sent(at("2026-11-24 20:02:06"), Kind.NEEDS_A_LOOK, WEB, N_T9_WEB),
        Sent(at("2026-11-24 20:05:06"), Kind.NEEDS_A_LOOK, BOT, N_T9_BOT),
        Sent(at("2026-11-24 20:05:06"), Kind.NEEDS_A_LOOK, WORKER, N_T9_WORKER),
    ], _times(loop)


# --- T11: the Mac sleeps --------------------------------------------------------------------

# Mon 23 Nov 2026 to Tue 24 Nov. The last check before the sleep is at 22:59:00, and the bot's
# last mark is 22:58:50. The Mac sleeps from 23:00 to 07:00. The wake check is at 07:00:20. The
# worker marks from 07:00:30, and the bot from 07:01:45, after its first getUpdates answer.
T11_SLEEP = at("2026-11-23 23:00")
T11_WAKE = at("2026-11-24 07:00:20")
T11_WORKER = at("2026-11-24 07:00:30")
T11_BOT = at("2026-11-24 07:01:45")


def _t11(now: float) -> Observation:
    if now < T11_SLEEP:
        worker, bot = _marks(now, 0.0), (_marks(now, 0.0) or 0.0) - 10.0
    else:
        worker = _marks(now, T11_WORKER) or at("2026-11-23 22:59:50")
        bot = _marks(now, T11_BOT, 60.0) or at("2026-11-23 22:58:50")
    return _with(now, worker=Liveness(mtime=worker), bot=Liveness(mtime=bot))


def test_t11_after_a_sleep_of_8_h_nothing_goes_out_and_no_alert_starts() -> None:
    loop = Loop()

    before = _every(loop, at("2026-11-23 22:50"), at("2026-11-23 22:59"), _t11)
    after = _every(loop, T11_WAKE, at("2026-11-24 07:10:20"), _t11)

    assert before[at("2026-11-23 22:59")].state.alerts == {}
    # The wake check starts the grace. At 07:01:20 the bot mark is 8 h old by the real clock and
    # 60 s old since the wake: an unknown, so no alert starts.
    assert after[T11_WAKE].state.memory.awake_since == T11_WAKE
    assert all(outcome.state.alerts == {} for outcome in after.values())
    assert loop.sent == []


T11_DEAD = at("2026-11-23 22:00")
N_T11 = "Unshelve needs a look: the worker gave no sign of life for 5 min.\n" + HANGS_FIX


def _t11_dead(now: float) -> Observation:
    seen = _t11(now)
    return replace(seen, worker=Liveness(mtime=min(_marks(now, 0.0) or 0.0, T11_DEAD)))


def test_t11_the_alert_of_a_worker_that_died_before_the_sleep_gets_no_false_fine_again() -> None:
    loop = Loop()

    _every(loop, at("2026-11-23 21:55"), at("2026-11-23 22:59"), _t11_dead)
    after = _every(loop, T11_WAKE, at("2026-11-24 07:10:20"), _t11_dead)

    assert loop.sent == [Sent(at("2026-11-23 22:05"), Kind.NEEDS_A_LOOK, WORKER, N_T11)]
    assert all(outcome.state.alerts[WORKER].phase is Phase.OPEN for outcome in after.values())
    # 07:01:20, 07:02:20 and 07:03:20 give unknowns (60, 120 and 180 s since the wake): the
    # alert keeps the texts of 22:59. 07:04:20 gives a finding with the real age.
    assert after[at("2026-11-24 07:03:20")].state.alerts[WORKER].problem == (
        "the worker gave no sign of life for 59 min"
    )
    assert after[at("2026-11-24 07:04:20")].state.alerts[WORKER].problem == (
        "the worker gave no sign of life for 9 h 4 min"
    )


# --- T12: Telegram cannot be reached --------------------------------------------------------

# Tue 24 Nov 2026. At 15:00 the internet connection is lost. The bot's last mark is 14:59:50.
# Each send fails until the internet is back at 16:00:30. The bot marks again from 16:00:40.
T12_LOST = at("2026-11-24 15:00")
T12_LAST = at("2026-11-24 14:59:50")
T12_BACK = at("2026-11-24 16:00:30")
T12_MARK = at("2026-11-24 16:00:40")
N_T12 = (
    f"Unshelve needs a look: the bot has not reached Telegram for 1 h.\n{TELEGRAM}\n{TELEGRAM_FIX}"
)
F_T12 = (
    "Unshelve is fine again: the bot reaches Telegram again (a mark at 16:02). "
    "The alert was open for 58 min."
)


def _t12(now: float) -> Observation:
    if now < T12_LOST:
        bot = _marks(now, 0.0)
    elif now < T12_MARK:
        bot = T12_LAST
    else:
        bot = _marks(now, T12_MARK)
    return _with(now, bot=Liveness(mtime=bot))


def test_t12_the_needs_a_look_goes_out_when_telegram_is_back_and_fine_again_follows() -> None:
    loop = Loop()

    _every(loop, at("2026-11-24 14:55"), at("2026-11-24 15:03"), _t12)
    failed = _every(
        loop, at("2026-11-24 15:04"), at("2026-11-24 16:00"), _t12, delivery=Delivery.FAILED
    )
    _every(loop, at("2026-11-24 16:01"), at("2026-11-24 16:05"), _t12)

    assert [message.key for message in failed[at("2026-11-24 15:04")].send] == [BOT]
    # The text of the waiting message is rendered at each finding: at 16:00, "for 1 h".
    assert loop.sent == [
        Sent(at("2026-11-24 16:01"), Kind.NEEDS_A_LOOK, BOT, N_T12),
        Sent(at("2026-11-24 16:02"), Kind.FINE_AGAIN, BOT, F_T12),
    ], _times(loop)


def test_t12_the_ping_fails_from_1535_for_the_untold_alert_of_the_bot() -> None:
    loop = Loop()
    verdicts: dict[str, PingVerdict] = {}

    _every(loop, at("2026-11-24 14:55"), at("2026-11-24 15:03"), _t12)
    for minute in range(4, 37):
        now = at("2026-11-24 15:04") + (minute - 4) * CHECK_EVERY
        loop.tick(now, _t12(now), delivery=Delivery.FAILED)
        verdicts[clock(now)] = ping_verdict(loop.state, now=now)

    assert verdicts["Tue 24 Nov 15:34:00 EET"] == PingVerdict(ok=True, untold=(), blind=False)
    assert verdicts["Tue 24 Nov 15:35:00 EET"] == PingVerdict(ok=False, untold=(BOT,), blind=False)
    assert loop.sent == []


# --- T13: the token is revoked, or Start was not pressed ------------------------------------

# Tue 24 Nov 2026. At 10:00 the token is revoked: getUpdates fails, so the marks stop. Each
# send gets Unauthorized, which the loop maps to FAILED.
T13_LAST = at("2026-11-24 10:00")
T13_STOP = at("2026-11-24 10:00:02")
N_T13 = (
    "Unshelve needs a look: the bot has not reached Telegram for 5 min.\n"
    f"{TELEGRAM}\n{TELEGRAM_FIX}"
)
N_T13_RESTART = (
    "Unshelve needs a look: the bot stopped at 10:00 and gave no sign of life since.\n"
    f"{TELEGRAM}\n" + _start_fix("bot")
)


def _t13(now: float) -> Observation:
    return _with(now, bot=Liveness(mtime=min(_marks(now, 0.0) or 0.0, T13_LAST)))


def _t13_restart(now: float) -> Observation:
    # up -d with a revoked token: the old bot stops cleanly at 10:00:02. Each new bot fails at
    # getMe before its first mark, so the file keeps stopped=.
    if now < T13_STOP:
        return _with(now, bot=Liveness(mtime=_marks(now, 0.0)))
    return _with(now, bot=Liveness(mtime=T13_STOP, stopped=int(T13_STOP)))


def _t13_run(observe: Callable[[float], Observation]) -> tuple[Loop, dict[float, Outcome]]:
    loop = Loop()
    outcomes = _every(
        loop, at("2026-11-24 09:55"), at("2026-11-24 10:40"), observe, delivery=Delivery.FAILED
    )
    return loop, outcomes


def test_t13_a_revoked_token_gives_a_needs_a_look_that_no_send_delivers() -> None:
    loop, outcomes = _t13_run(_t13)

    assert outcomes[at("2026-11-24 10:04")].send == ()
    assert [message.text for message in outcomes[at("2026-11-24 10:05")].send] == [N_T13]
    assert loop.sent == []
    assert [message.text for message in loop.state.outbox] == [
        N_T13.replace("for 5 min", "for 40 min")
    ]


def test_t13_the_ping_tells_the_owner_at_1036() -> None:
    loop = Loop()
    verdicts: list[bool] = []

    for minute in range(55, 97):
        now = at("2026-11-24 09:00") + minute * CHECK_EVERY
        loop.tick(now, _t13(now), delivery=Delivery.FAILED)
        verdicts.append(ping_verdict(loop.state, now=now).ok)

    # 09:55 to 10:35 ok, 10:36 not ok.
    assert verdicts == [True] * 41 + [False]


def test_t13_the_restart_with_a_revoked_token_gives_the_needs_a_look_of_a_stopped_bot() -> None:
    loop, outcomes = _t13_run(_t13_restart)

    assert outcomes[at("2026-11-24 10:03")].state.alerts == {}
    assert outcomes[at("2026-11-24 10:04")].state.alerts[BOT].phase is Phase.PENDING
    assert [message.text for message in outcomes[at("2026-11-24 10:05")].send] == [N_T13_RESTART]
    assert loop.sent == []
    assert ping_verdict(loop.state, now=at("2026-11-24 10:36")).untold == (BOT,)


# --- T17: the first start, with no files and no state ---------------------------------------

# Tue 24 Nov 2026. up -d --wait on a new clone at 12:00:00. The watch service starts at 12:00:05
# with no state file. The worker marks from 12:00:07, and the bot from 12:00:09.
T17_START = at("2026-11-24 12:00:05")
N_T17_WORKER = "Unshelve needs a look: the worker has no liveness file.\n" + _start_fix("worker")
N_T17_BOT = f"Unshelve needs a look: the bot has no liveness file.\n{TELEGRAM}\n" + _start_fix(
    "bot"
)


def _t17(now: float, *, migrated: bool = True) -> Observation:
    worker = _marks(now, at("2026-11-24 12:00:07")) if migrated else None
    bot = _marks(now, at("2026-11-24 12:00:09")) if migrated else None
    return _with(now, worker=Liveness(mtime=worker), bot=Liveness(mtime=bot))


def test_t17_the_first_start_sets_the_baseline_and_sends_nothing() -> None:
    loop = Loop()

    outcomes = _every(loop, T17_START, at("2026-11-24 12:10:05"), _t17)

    assert outcomes[T17_START].state.memory.dead_base == {}
    assert outcomes[T17_START].state.last_normal_at is None
    assert all(outcome.state.alerts == {} for outcome in outcomes.values())
    assert loop.sent == []


def test_t17_if_migrate_fails_the_missing_files_give_two_needs_a_look_at_120505() -> None:
    loop = Loop()

    outcomes = _every(
        loop, T17_START, at("2026-11-24 12:10:05"), lambda now: _t17(now, migrated=False)
    )

    assert outcomes[at("2026-11-24 12:03:05")].state.alerts == {}
    assert outcomes[at("2026-11-24 12:04:05")].state.alerts[WORKER].phase is Phase.PENDING
    assert loop.sent == [
        Sent(at("2026-11-24 12:05:05"), Kind.NEEDS_A_LOOK, BOT, N_T17_BOT),
        Sent(at("2026-11-24 12:05:05"), Kind.NEEDS_A_LOOK, WORKER, N_T17_WORKER),
    ], _times(loop)


# --- T18: the database is down --------------------------------------------------------------

# Tue 24 Nov 2026. Just after the check at 16:00:00 the db container stops. The worker still
# marks. At 16:30 up -d --wait starts it, and the check reads it again from 16:30:20.
T18_DOWN = at("2026-11-24 16:00")
T18_UP = at("2026-11-24 16:30:20")
T18_ERROR = "OperationalError: connection refused"
N_T18 = (
    "Unshelve needs a look: the watcher cannot read the database: "
    "OperationalError: connection refused.\n"
    "Fix: run docker compose ps db, then run docker compose up -d --wait."
)
F_T18 = (
    "Unshelve is fine again: the watcher reads the database again. The alert was open for 30 min."
)
# The key is revoked at 15:00: an enrich_item job waits with the mark from 15:00:10.
T18_MODEL = Refusals(
    newest_failure_at=at("2026-11-24 15:00:10"),
    newest_success_at=at("2026-11-24 14:50"),
    error=T1_ERROR,
    waiting=(("enrich_item", 1),),
    next_try_at=at("2026-11-24 17:00:10"),
    last_try_at=at("2026-11-24 17:00:10"),
)
N_T18_MODEL = (
    "Unshelve needs a look: the Claude API refuses the key (401 authentication_error).\n"
    "1 enrich_item job waits. Its next try is at 17:00.\n" + KEY_FIX
)


def _t18(now: float, *, model: Refusals | None = None) -> Observation:
    if T18_DOWN < now < T18_UP:
        seen = _with(now)
        return replace(seen, database=None, database_error=T18_ERROR)
    failed = None if model is None else model.newest_failure_at
    if model is not None and failed is not None and now < failed:
        model = Refusals(newest_failure_at=None, newest_success_at=model.newest_success_at)
    return _with(now, model=model)


def test_t18_the_database_is_down_from_1601_to_1630() -> None:
    loop = Loop()

    _every(loop, at("2026-11-24 15:55"), at("2026-11-24 16:35"), _t18)

    assert loop.sent == [
        Sent(at("2026-11-24 16:02"), Kind.NEEDS_A_LOOK, DATABASE, N_T18),
        Sent(at("2026-11-24 16:32"), Kind.FINE_AGAIN, DATABASE, F_T18),
    ], _times(loop)


def test_t18_an_open_model_alert_stays_open_while_the_database_is_down() -> None:
    # While the database is down, each rule that reads it gives an unknown. An unknown changes
    # nothing: the alert of the model stays open, and it gets no fine again.
    loop = Loop()

    outcomes = _every(
        loop,
        at("2026-11-24 14:58"),
        at("2026-11-24 16:35"),
        lambda now: _t18(now, model=T18_MODEL),
    )

    assert loop.sent == [
        Sent(at("2026-11-24 15:02"), Kind.NEEDS_A_LOOK, MODEL, N_T18_MODEL),
        Sent(at("2026-11-24 16:02"), Kind.NEEDS_A_LOOK, DATABASE, N_T18),
        Sent(at("2026-11-24 16:32"), Kind.FINE_AGAIN, DATABASE, F_T18),
    ], _times(loop)
    assert all(
        outcome.state.alerts[MODEL].phase is Phase.OPEN
        for now, outcome in outcomes.items()
        if now >= at("2026-11-24 15:02")
    )
    assert outcomes[at("2026-11-24 16:01")].unknown == (
        "model.refused: the watcher cannot read the database",
    )


# --- T19: a batch gives up while the key is revoked -----------------------------------------

# Mon 23 Nov 2026 to Tue 24 Nov. The newest call of the model is Mon 00:50. The key is revoked
# at 01:30. The collect_batch job looks at the batch each 5 min, 2 s after its run_after: each
# look from Mon 01:35:02 to Tue 01:55:02 gets a 401. The 300th look, at about Tue 02:00:10,
# gives up with no event, and the job is DONE. At 09:12:25 llm check writes a row with a new key.
T19_SUCCESS = at("2026-11-23 00:50")
T19_FIRST = at("2026-11-23 01:35:02")
T19_LAST = at("2026-11-24 01:55:02")
T19_GIVE_UP = at("2026-11-24 02:00:10")
T19_ERROR = "batch: 401 authentication_error: a person must fix it"
N_T19 = (
    "Unshelve needs a look: the Claude API refuses the key (401 authentication_error).\n"
    "1 collect_batch job waits. Its next try is at 01:40.\n" + KEY_FIX
)
R_T19 = (
    "Unshelve reminder: 1 alert still open.\n"
    "- Open since Mon 23 Nov 01:37 (1 d): the Claude API refuses the key "
    "(401 authentication_error). " + KEY_FIX
)
# A limit: the RETRY line comes from the last finding, when the collect_batch job waited. At
# 09:14 that job is DONE, so no job tries again. A clear cannot show the jobs that wait.
F_T19 = (
    "Unshelve is fine again: the Claude API answers again (a call at 09:12 worked). "
    f"The alert was open for 1 d 7 h.\n{RETRY}"
)


def _t19(now: float) -> Observation:
    success = T1_CHECK if now >= T1_CHECK else T19_SUCCESS
    if T19_FIRST <= now < T19_GIVE_UP:
        look = min(_marks(now, T19_FIRST, 300.0) or T19_FIRST, T19_LAST)
        model = Refusals(
            newest_failure_at=look,
            newest_success_at=success,
            error=T19_ERROR,
            waiting=(("collect_batch", 1),),
            next_try_at=look + 298.0,
            last_try_at=look + 298.0,
        )
    else:
        model = Refusals(newest_failure_at=None, newest_success_at=success)
    return _with(now, model=model)


def test_t19_the_batch_gives_up_and_the_alert_stays_open_until_a_call_works() -> None:
    loop = Loop()

    outcomes = _every(loop, at("2026-11-23 01:30"), at("2026-11-24 09:20"), _t19)

    assert loop.sent == [
        Sent(at("2026-11-23 01:37"), Kind.NEEDS_A_LOOK, MODEL, N_T19),
        Sent(at("2026-11-24 01:37"), Kind.REMINDER, None, R_T19),
        Sent(at("2026-11-24 09:14"), Kind.FINE_AGAIN, MODEL, F_T19),
    ], _times(loop)
    # From Tue 02:01 no failure is in view. The success of Mon 00:50 is older than the failure
    # of Tue 01:55 that a check saw: an unknown, so the alert stays open.
    assert outcomes[at("2026-11-24 02:01")].state.memory.failed_at == {MODEL: T19_LAST}
    assert outcomes[at("2026-11-24 02:01")].unknown == (
        "model.refused: the marked failure left the view, and no success came after it",
    )
    assert all(
        outcome.state.alerts[MODEL].phase is Phase.OPEN
        for now, outcome in outcomes.items()
        if at("2026-11-23 01:37") <= now <= at("2026-11-24 09:12")
    )


# --- T20: a marked failure, then a retry without the mark -----------------------------------

# As T1 until the needs a look at 02:05. At 02:05:10 the Wi-Fi drops: try 2 gets
# "model: APIConnectionError", with no mark, so no marked job waits. At 02:13:10 try 3 gets a
# 401 again.
T20_UNMARKED = at("2026-11-24 02:05:10")
T20_AGAIN = at("2026-11-24 02:13:10")


def _t20(now: float) -> Observation:
    if T20_UNMARKED <= now < T20_AGAIN:
        model = Refusals(newest_failure_at=None, newest_success_at=T1_SUCCESS)
    else:
        model = _t1_model(now)
    return _with(now, model=model)


def test_t20_a_retry_without_the_mark_gives_an_unknown_and_no_fine_again() -> None:
    loop = Loop()

    outcomes = _every(loop, at("2026-11-24 02:00"), at("2026-11-24 02:20"), _t20)

    assert loop.sent == [Sent(at("2026-11-24 02:05"), Kind.NEEDS_A_LOOK, MODEL, N_T1)]
    for now in (at("2026-11-24 02:06"), at("2026-11-24 02:07")):
        assert outcomes[now].state.alerts[MODEL].phase is Phase.OPEN, clock(now)
        assert outcomes[now].unknown == (
            "model.refused: the marked failure left the view, and no success came after it",
        )
    assert outcomes[at("2026-11-24 02:14")].state.alerts[MODEL].details == (
        "1 enrich_item job waits. Its next try is at 02:45.",
    )
