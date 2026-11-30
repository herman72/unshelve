"""The timelines of the notices through ``check`` and a fake loop: the budget (T3) and the dead
jobs (T5) of the spec of m6-7c, section 4.10 (docs/learn/55, part 6).

The checks come at :00 of each minute, and each loop body takes 0.4 s. A message is delivered at
the time of its check. Each test checks the exact texts and the exact times of the messages.
"""

from decimal import Decimal

from tests.watch.timeline import Loop, Sent, at, budget, clock, view
from unshelve.watch.decide import Delivery
from unshelve.watch.limits import DEAD_EVERY
from unshelve.watch.observations import Budget, DeadJobs, Observation
from unshelve.watch.state import Kind, Notice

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
