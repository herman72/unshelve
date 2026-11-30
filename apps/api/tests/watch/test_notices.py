"""The two notice rules at their edges: the daily budget is used, and more jobs failed for good
(docs/learn/55, part 6).

A notice uses the form "needs a look", and it never gets "fine again". ``remember`` keeps the
baseline of the dead jobs, and ``evaluate`` gives one result for each key of ``NOTICES``.
"""

from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from unshelve.watch.observations import (
    Budget,
    DatabaseView,
    DeadJobs,
    Liveness,
    Observation,
    Queue,
)
from unshelve.watch.results import Clear, Finding, Result, Unknown
from unshelve.watch.rules import BUDGET_USED, DEAD_NEW, NOTICES, evaluate, remember
from unshelve.watch.state import Memory

HELSINKI = ZoneInfo("Europe/Helsinki")
NOW = 1795523220.0  # Tue 24 Nov 2026 14:27 in Europe/Helsinki
BUDGET_FIX = (
    "to run more today, raise UNSHELVE_LLM_DAILY_BUDGET_USD in .env, "
    "then run docker compose up -d --wait"
)
DEAD_FIX = "run docker compose logs --since 2h worker, or open the page /stats"
NO_DATABASE = "the watcher cannot read the database"


def _view(
    *,
    money: Budget | None = None,
    totals: tuple[tuple[str, int], ...] = (),
    error: str | None = None,
) -> Observation:
    alive = Liveness(mtime=NOW - 5.0)
    return Observation(
        worker=alive,
        bot=alive,
        database=DatabaseView(
            queue=Queue(ready=0, oldest_ready_at=None, newest_attempt_end_at=None),
            dead=DeadJobs(totals=totals, newest_kind=None, newest_error=error),
            budget=money,
        ),
    )


def _money(spent: str, limit: str = "1.00", waiting: int = 1) -> Budget:
    return Budget(spent_usd=Decimal(spent), budget_usd=Decimal(limit), waiting=waiting)


def _results(obs: Observation, base: dict[str, int] | None = None) -> dict[str, Result]:
    return evaluate(obs, Memory(dead_base=base), now=NOW, zone=HELSINKI)


def test_the_notices_are_the_budget_and_the_dead_jobs() -> None:
    assert NOTICES == ("budget.used", "dead.new")
    assert (BUDGET_USED, DEAD_NEW) == NOTICES


# --- R7: budget.used ----------------------------------------------------------------------


def test_the_budget_is_used_from_the_limit_itself() -> None:
    results = _results(_view(money=_money("1.00")), base={})

    assert results[BUDGET_USED] == Finding(
        key=BUDGET_USED,
        problem="the daily budget of $1.00 is used ($1.00 today)",
        fix=BUDGET_FIX,
        details=(
            "1 job waits for the next day.",
            "Nothing is lost: the job goes on after 00:00 (Europe/Helsinki).",
            "A higher budget helps only new jobs.",
        ),
    )


def test_one_micro_dollar_below_the_limit_is_a_clear() -> None:
    results = _results(_view(money=_money("0.999999")), base={})

    assert results[BUDGET_USED] == Clear(key=BUDGET_USED, clause="the daily budget is not used")


def test_a_used_budget_with_no_waiting_job_is_a_clear() -> None:
    results = _results(_view(money=_money("5.00", waiting=0)), base={})

    assert results[BUDGET_USED] == Clear(key=BUDGET_USED, clause="no job waits for the next day")


def test_a_budget_of_0_with_a_waiting_job_is_used() -> None:
    results = _results(_view(money=_money("0", "0")), base={})

    assert results[BUDGET_USED] == Finding(
        key=BUDGET_USED,
        problem="the daily budget of $0.00 is used ($0.00 today)",
        fix=BUDGET_FIX,
        details=(
            "1 job waits for the next day.",
            "Nothing is lost: the job goes on after 00:00 (Europe/Helsinki).",
            "A higher budget helps only new jobs.",
        ),
    )


def test_the_text_of_t3_has_more_decimals_only_when_they_are_not_zero() -> None:
    results = _results(_view(money=_money("1.002100", "1.00", waiting=3)), base={})

    assert results[BUDGET_USED] == Finding(
        key=BUDGET_USED,
        problem="the daily budget of $1.00 is used ($1.0021 today)",
        fix=BUDGET_FIX,
        details=(
            "3 jobs wait for the next day.",
            "Nothing is lost: the jobs go on after 00:00 (Europe/Helsinki).",
            "A higher budget helps only new jobs.",
        ),
    )


def test_the_text_names_the_zone_of_the_budget() -> None:
    results = evaluate(
        _view(money=_money("2.50", "2.50", waiting=2)),
        Memory(dead_base={}),
        now=NOW,
        zone=ZoneInfo("UTC"),
    )

    finding = results[BUDGET_USED]
    assert isinstance(finding, Finding)
    assert finding.details[1] == "Nothing is lost: the jobs go on after 00:00 (UTC)."


def test_no_budget_is_a_clear_with_its_own_clause() -> None:
    # UNSHELVE_PROVIDERS is not live: the model has no budget.
    results = _results(_view(money=None), base={})

    assert results[BUDGET_USED] == Clear(
        key=BUDGET_USED,
        clause="the model has no daily budget (UNSHELVE_PROVIDERS is not live)",
    )


@pytest.mark.parametrize(
    ("spent", "limit"),
    [("NaN", "1.00"), ("1.00", "NaN"), ("Infinity", "1.00"), ("1.00", "-Infinity")],
)
def test_a_budget_that_is_not_a_number_is_unknown(spent: str, limit: str) -> None:
    results = _results(_view(money=_money(spent, limit)), base={})

    assert results[BUDGET_USED] == Unknown(
        key=BUDGET_USED, why=f"the budget is not a number: {spent} of {limit}"
    )


def test_no_database_makes_each_notice_unknown() -> None:
    obs = Observation(
        worker=None, bot=None, database=None, database_error="OperationalError: refused"
    )

    results = evaluate(obs, Memory(dead_base={"publish_feed": 2}), now=NOW, zone=HELSINKI)

    assert results == {
        BUDGET_USED: Unknown(key=BUDGET_USED, why=NO_DATABASE),
        DEAD_NEW: Unknown(key=DEAD_NEW, why=NO_DATABASE),
    }
    assert list(results) == list(NOTICES)


def test_evaluate_gives_one_result_for_each_notice_in_the_order_of_notices() -> None:
    results = _results(_view(money=_money("0.10")), base={})

    assert list(results) == list(NOTICES)
    assert [result.key for result in results.values()] == list(NOTICES)


# --- R8: dead.new -------------------------------------------------------------------------


def test_the_jobs_above_the_baseline_are_new() -> None:
    results = _results(_view(totals=(("publish_feed", 5),)), base={"publish_feed": 2})

    assert results[DEAD_NEW] == Finding(
        key=DEAD_NEW,
        problem="3 jobs failed for good (publish_feed: 3)",
        fix=DEAD_FIX,
        facts=(("publish_feed", 5),),
    )


def test_one_new_job_has_the_singular_form() -> None:
    results = _results(_view(totals=(("publish_feed", 3),)), base={"publish_feed": 2})

    assert results[DEAD_NEW] == Finding(
        key=DEAD_NEW,
        problem="1 job failed for good (publish_feed: 1)",
        fix=DEAD_FIX,
        facts=(("publish_feed", 3),),
    )


def test_equal_totals_are_a_clear() -> None:
    totals = (("enrich_item", 1), ("publish_feed", 2))

    results = _results(_view(totals=totals), base={"enrich_item": 1, "publish_feed": 2})

    assert results[DEAD_NEW] == Clear(
        key=DEAD_NEW, clause="no job failed for good since the last notice"
    )


def test_a_total_below_the_baseline_counts_no_job() -> None:
    # The totals only grow. A lower total gives no negative count.
    results = _results(_view(totals=(("publish_feed", 1),)), base={"publish_feed": 2})

    assert results[DEAD_NEW] == Clear(
        key=DEAD_NEW, clause="no job failed for good since the last notice"
    )


def test_a_kind_that_is_not_in_the_baseline_counts_from_0() -> None:
    results = _results(
        _view(totals=(("enrich_item", 2), ("publish_feed", 2))), base={"publish_feed": 2}
    )

    assert results[DEAD_NEW] == Finding(
        key=DEAD_NEW,
        problem="2 jobs failed for good (enrich_item: 2)",
        fix=DEAD_FIX,
        facts=(("enrich_item", 2), ("publish_feed", 2)),
    )


def test_each_kind_with_new_jobs_is_listed_in_the_order_of_the_kinds() -> None:
    totals = (("score_item", 4), ("enrich_item", 3), ("publish_feed", 2), ("embed_item", 1))

    results = _results(
        _view(totals=totals), base={"enrich_item": 1, "embed_item": 1, "score_item": 3}
    )

    assert results[DEAD_NEW] == Finding(
        key=DEAD_NEW,
        problem="5 jobs failed for good (enrich_item: 2, publish_feed: 2, score_item: 1)",
        fix=DEAD_FIX,
        facts=(("embed_item", 1), ("enrich_item", 3), ("publish_feed", 2), ("score_item", 4)),
    )


def test_the_newest_error_is_a_detail() -> None:
    error = "cannot run git: [Errno 2] No such file or directory: 'git'"

    results = _results(_view(totals=(("publish_feed", 3),), error=error), base={"publish_feed": 2})

    finding = results[DEAD_NEW]
    assert isinstance(finding, Finding)
    assert finding.details == (
        "The last error: cannot run git: [Errno 2] No such file or directory: 'git'.",
    )


@pytest.mark.parametrize("error", [None, ""], ids=["none", "empty"])
def test_no_error_text_gives_no_detail(error: str | None) -> None:
    results = _results(_view(totals=(("publish_feed", 3),), error=error), base={"publish_feed": 2})

    finding = results[DEAD_NEW]
    assert isinstance(finding, Finding)
    assert finding.details == ()


def test_no_baseline_is_unknown() -> None:
    results = _results(_view(totals=(("publish_feed", 5),)), base=None)

    assert results[DEAD_NEW] == Unknown(
        key=DEAD_NEW, why="the baseline of the dead jobs is not set"
    )


# --- remember -----------------------------------------------------------------------------


def test_the_first_view_of_the_database_sets_the_baseline() -> None:
    memory = Memory(awake_since=NOW - 60, failed_at={"model.refused": NOW - 600})

    after = remember(memory, _view(totals=(("enrich_item", 1), ("publish_feed", 2))), now=NOW)

    assert after == memory.model_copy(update={"dead_base": {"enrich_item": 1, "publish_feed": 2}})
    assert type(after.dead_base) is dict


def test_the_first_view_with_no_dead_job_sets_an_empty_baseline() -> None:
    # Each later dead job is new.
    after = remember(Memory(), _view(totals=()), now=NOW)

    assert after.dead_base == {}
    assert _results(_view(totals=(("publish_feed", 1),)), base=after.dead_base)[
        DEAD_NEW
    ] == Finding(
        key=DEAD_NEW,
        problem="1 job failed for good (publish_feed: 1)",
        fix=DEAD_FIX,
        facts=(("publish_feed", 1),),
    )


def test_a_later_view_keeps_the_baseline() -> None:
    memory = Memory(dead_base={"publish_feed": 2})

    after = remember(memory, _view(totals=(("publish_feed", 9),)), now=NOW)

    assert after == memory


def test_a_check_with_no_database_sets_no_baseline() -> None:
    obs = Observation(worker=None, bot=None, database_error="OperationalError: refused")

    assert remember(Memory(), obs, now=NOW) == Memory()


def test_the_baseline_and_then_evaluate_give_no_finding_for_old_dead_jobs() -> None:
    obs = _view(totals=(("enrich_item", 1), ("publish_feed", 2)))

    memory = remember(Memory(), obs, now=NOW)

    assert evaluate(obs, memory, now=NOW, zone=HELSINKI)[DEAD_NEW] == Clear(
        key=DEAD_NEW, clause="no job failed for good since the last notice"
    )
