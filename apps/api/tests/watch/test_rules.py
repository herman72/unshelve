"""The rules of the alerts at their edges (docs/learn/55, part 7).

A rule gives a finding, a clear or an unknown for one key. A clear needs positive evidence: a
fact that shows that the part works again. An age gives a finding with the age since the last
wake check, and a clear with the real age. Between the two, the result is unknown.

The times are in Europe/Helsinki. Most examples are at Tue 24 Nov 2026 02:05, as T1 of the spec.
"""

import math
import re
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
import yaml

from unshelve.watch.limits import (
    BACKUP_VERDICT_AGE,
    LAST_TIME,
    NO_PROGRESS_AFTER,
    SILENT_AFTER,
)
from unshelve.watch.observations import (
    BackupVerdict,
    DatabaseView,
    DeadJobs,
    Liveness,
    Observation,
    Queue,
    Refusals,
)
from unshelve.watch.results import Clear, Finding, Result, Unknown
from unshelve.watch.rules import ALERTS, FINE, evaluate
from unshelve.watch.state import Memory

HELSINKI = ZoneInfo("Europe/Helsinki")
NOW = 1795478700.0  # Tue 24 Nov 2026 02:05 in Europe/Helsinki (UTC+2)
REPO = Path(__file__).resolve().parents[4]

DATABASE = "database.down"
WORKER = "worker.silent"
BOT = "bot.silent"
CHATS = "bot.chats"
WEB = "web.down"
QUEUE = "queue.stuck"
BACKUP_FAILED = "backup.failed"
BACKUP_SILENT = "backup.silent"
NO_DATABASE = "the watcher cannot read the database"
DATABASE_FIX = "run docker compose ps db, then run docker compose up -d --wait"
WORKER_FIX = (
    "run docker compose restart worker; if it stops again, "
    "run docker compose logs --tail 100 worker"
)
BOT_FIX = (
    "run docker compose restart bot; if that does not help, "
    "check the network and UNSHELVE_TELEGRAM_BOT_TOKEN in .env"
)
TELEGRAM = ("New posts wait at Telegram for up to 24 h.",)
CHATS_FIX = (
    "if the bot is an administrator of each chat in UNSHELVE_CAPTURE_CHAT_IDS already, "
    "run docker compose restart bot; else make it an administrator first"
)
WEB_FIX = (
    "run docker compose ps; if web did not start, run docker compose up -d --wait, "
    "then run docker compose logs migrate; else run docker compose logs --tail 100 web"
)
QUEUE_FIX = (
    "run docker compose logs --tail 100 worker; "
    "if it shows no job.finished line, run docker compose up -d --build --wait"
)
BACKUP_FAILED_FIX = "run make backup-status to see why; when the cause is fixed, run make backup"
BACKUP_SILENT_FIX = "run docker compose ps backup, then run docker compose up -d --wait"


def _start_fix(part: str) -> str:
    return (
        f"run docker compose ps {part}; if it restarts again and again, "
        f"run docker compose logs --tail 50 {part}; if it did not start, "
        "run docker compose up -d --wait, then run docker compose logs migrate"
    )


def _alive(
    age: float | None = 5.0,
    *,
    stopped: int | None = None,
    chats_ready: tuple[int, int] | None = None,
) -> Liveness:
    """A liveness file with a mark ``age`` seconds before NOW, or no file for None."""
    return Liveness(
        mtime=None if age is None else NOW - age, stopped=stopped, chats_ready=chats_ready
    )


def _database(
    queue: Queue | None = None,
    *,
    totals: tuple[tuple[str, int], ...] = (),
    model: Refusals | None = None,
    voyage: Refusals | None = None,
) -> DatabaseView:
    """A view of the database: by default no job is ready, and a job ended 30 s ago."""
    return DatabaseView(
        queue=Queue(ready=0, oldest_ready_at=None, newest_attempt_end_at=NOW - 30.0)
        if queue is None
        else queue,
        dead=DeadJobs(totals=totals),
        model=model,
        voyage=voyage,
    )


def _obs(**fields: Any) -> Observation:
    """What a check at NOW sees when each part works: the worker and the bot marked 5 s ago,
    the database, the web app, and an ok verdict of the backup from 60 s ago."""
    fine = Observation(
        worker=_alive(),
        bot=_alive(),
        database=_database(),
        web_ok=True,
        backup=BackupVerdict(ok=True, text="", at=NOW - 60.0),
    )
    return replace(fine, **fields)


def _results(obs: Observation, *, awake: float = 0.0, now: float = NOW) -> dict[str, Result]:
    return evaluate(obs, Memory(awake_since=awake, dead_base={}), now=now, zone=HELSINKI)


def _result(key: str, obs: Observation, *, awake: float = 0.0, now: float = NOW) -> Result:
    return _results(obs, awake=awake, now=now)[key]


# --- The keys, the clauses and the limits ---------------------------------------------------


def test_the_alerts_are_ten_keys_in_their_order() -> None:
    assert ALERTS == (
        "database.down",
        "worker.silent",
        "bot.silent",
        "bot.chats",
        "web.down",
        "model.refused",
        "voyage.refused",
        "queue.stuck",
        "backup.failed",
        "backup.silent",
    )


def test_each_alert_of_a_process_the_database_the_web_app_and_the_backup_has_its_clause() -> None:
    assert {key: FINE[key] for key in ALERTS if not key.endswith(".refused")} == {
        DATABASE: "the watcher reads the database again",
        WORKER: "the worker gives signs of life again",
        BOT: "the bot reaches Telegram again",
        CHATS: "the bot can read each capture chat",
        WEB: "the web app takes connections again",
        QUEUE: "the worker makes progress again",
        BACKUP_FAILED: "the last backup worked",
        BACKUP_SILENT: "the backup service gives a verdict again",
    }


def test_the_limits_of_the_rules_have_their_values() -> None:
    assert SILENT_AFTER == 180.0
    assert NO_PROGRESS_AFTER == 300.0
    assert BACKUP_VERDICT_AGE == 300.0


@pytest.mark.parametrize("service", ["worker", "bot"])
def test_silent_after_is_the_max_age_of_the_docker_check(service: str) -> None:
    # A process with no mark for SILENT_AFTER is silent for the watcher and unhealthy for
    # Docker at the same age.
    compose = yaml.safe_load((REPO / "deploy" / "compose.yaml").read_text(encoding="utf-8"))
    test = compose["services"][service]["healthcheck"]["test"]

    assert test[test.index("--max-age") + 1] == "180"
    assert float(test[test.index("--max-age") + 1]) == SILENT_AFTER


def test_no_progress_after_is_the_long_wait_of_the_stats_page() -> None:
    # The page /stats warns about a wait of more than this, and the watcher uses the same limit.
    text = (REPO / "apps" / "web" / "src" / "lib" / "stats.ts").read_text(encoding="utf-8")
    found = re.findall(r"^export const LONG_WAIT_SECONDS = (\d+) \* (\d+);$", text, re.MULTILINE)

    assert found == [("5", "60")]
    assert int(found[0][0]) * int(found[0][1]) == NO_PROGRESS_AFTER


# --- R11: database.down ---------------------------------------------------------------------


def test_r11_an_error_of_the_database_gives_a_finding_with_the_error() -> None:
    obs = Observation(
        worker=_alive(), bot=_alive(), database_error="OperationalError: connection refused"
    )

    assert _result(DATABASE, obs) == Finding(
        key=DATABASE,
        problem="the watcher cannot read the database: OperationalError: connection refused",
        fix=DATABASE_FIX,
    )


@pytest.mark.parametrize(
    ("error", "problem"),
    [
        pytest.param(
            "OperationalError: connection refused.\n\tIs the server running?",
            "the watcher cannot read the database: "
            "OperationalError: connection refused. Is the server running?",
            id="two lines",
        ),
        pytest.param(
            "QueryCanceled: timeout. . ",
            "the watcher cannot read the database: QueryCanceled: timeout",
            id="final periods",
        ),
        pytest.param("", "the watcher cannot read the database", id="empty"),
        pytest.param(" .\n. ", "the watcher cannot read the database", id="only periods"),
    ],
)
def test_r11_the_error_of_the_database_is_the_end_of_one_clause(error: str, problem: str) -> None:
    obs = Observation(worker=_alive(), bot=_alive(), database_error=error)

    assert _result(DATABASE, obs) == Finding(key=DATABASE, problem=problem, fix=DATABASE_FIX)


def test_r11_a_view_of_the_database_gives_a_clear() -> None:
    assert _result(DATABASE, _obs()) == Clear(
        key=DATABASE, clause="the watcher reads the database again"
    )


def test_r11_an_error_gives_a_finding_also_with_a_view_of_the_database() -> None:
    obs = _obs(database_error="OperationalError: connection refused")

    assert isinstance(_result(DATABASE, obs), Finding)


def test_r11_no_view_and_no_error_gives_an_unknown() -> None:
    assert _result(DATABASE, Observation(worker=None, bot=None)) == Unknown(
        key=DATABASE, why="the check did not read the database"
    )


def test_r11_with_no_view_of_the_database_each_rule_that_reads_it_is_unknown() -> None:
    obs = _obs(database=None, database_error="OperationalError: connection refused")

    results = _results(obs)

    assert {key: results[key] for key in ("budget.used", "dead.new", QUEUE)} == {
        key: Unknown(key=key, why=NO_DATABASE) for key in ("budget.used", "dead.new", QUEUE)
    }
    # The rules that do not read the database still see their parts.
    assert isinstance(results[WORKER], Clear)
    assert isinstance(results[WEB], Clear)
    assert isinstance(results[BACKUP_FAILED], Clear)


# --- R1: worker.silent ----------------------------------------------------------------------


def test_r1_a_mark_of_180_s_gives_a_clear_with_the_mark_as_proof() -> None:
    assert _result(WORKER, _obs(worker=_alive(180.0))) == Clear(
        key=WORKER, clause="the worker gives signs of life again", proof="a mark at 02:02"
    )


def test_r1_a_mark_of_181_s_gives_a_finding() -> None:
    assert _result(WORKER, _obs(worker=_alive(181.0))) == Finding(
        key=WORKER, problem="the worker gave no sign of life for 3 min 1 s", fix=WORKER_FIX
    )


def test_r1_a_missing_file_181_s_after_the_wake_gives_a_finding() -> None:
    obs = _obs(worker=_alive(None))

    assert _result(WORKER, obs, awake=NOW - 181.0) == Finding(
        key=WORKER, problem="the worker has no liveness file", fix=_start_fix("worker")
    )


@pytest.mark.parametrize("since", [180.0, 179.0, 0.0])
def test_r1_a_missing_file_180_s_or_less_after_the_wake_gives_an_unknown(since: float) -> None:
    obs = _obs(worker=_alive(None))

    assert _result(WORKER, obs, awake=NOW - since) == Unknown(
        key=WORKER, why="the worker has no liveness file yet, in the grace of a wake"
    )


def test_r1_a_clean_stop_181_s_ago_gives_a_finding_with_the_local_time_of_the_stop() -> None:
    # 02:01:59 in Helsinki is 00:01:59 UTC.
    obs = _obs(worker=_alive(181.0, stopped=int(NOW - 181.0)))

    assert _result(WORKER, obs) == Finding(
        key=WORKER,
        problem="the worker stopped at 02:01 and gave no sign of life since",
        fix=_start_fix("worker"),
    )


def test_r1_a_clean_stop_names_the_time_of_the_stop_not_the_time_of_the_file() -> None:
    # A clean stop gives the file the time of stopped=. A copy of the file can give it a later
    # time: the text still names the stop at 02:00, not the time of the file at 02:01.
    obs = _obs(worker=_alive(181.0, stopped=int(NOW - 300.0)))

    assert _result(WORKER, obs) == Finding(
        key=WORKER,
        problem="the worker stopped at 02:00 and gave no sign of life since",
        fix=_start_fix("worker"),
    )


def test_r1_a_clean_stop_on_another_day_names_the_day() -> None:
    obs = _obs(worker=_alive(86400.0, stopped=int(NOW - 86400.0)))

    result = _result(WORKER, obs)

    assert isinstance(result, Finding)
    assert result.problem == (
        "the worker stopped at Mon 23 Nov 02:05 and gave no sign of life since"
    )


@pytest.mark.parametrize(
    ("age", "awake"),
    [
        pytest.param(180.0, 0.0, id="180 s ago"),
        pytest.param(10.0, 0.0, id="10 s ago"),
        pytest.param(30000.0, NOW - 60.0, id="old, in the grace of a wake"),
    ],
)
def test_r1_a_clean_stop_is_never_a_clear(age: float, awake: float) -> None:
    # Docker can still start the process again.
    obs = _obs(worker=_alive(age, stopped=int(NOW - age)))

    assert _result(WORKER, obs, awake=awake) == Unknown(
        key=WORKER, why="the worker stopped cleanly, and it can start again"
    )


def test_r1_a_clean_stop_counts_from_the_time_of_the_file() -> None:
    # A clean stop writes stopped=int(now) and gives the file the time now in the same write
    # (alive.stopped). At 02:05:00.9, the file is 179.95 s old, and the stop 180.9 s.
    mtime = NOW - 180.0 + 0.95
    obs = _obs(worker=Liveness(mtime=mtime, stopped=int(mtime)))

    assert _result(WORKER, obs, now=NOW + 0.9) == Unknown(
        key=WORKER, why="the worker stopped cleanly, and it can start again"
    )


def test_r1_an_old_mark_in_the_grace_of_a_wake_gives_an_unknown() -> None:
    obs = _obs(worker=_alive(30000.0))

    assert _result(WORKER, obs, awake=NOW - 60.0) == Unknown(
        key=WORKER,
        why="the last mark of the worker is 8 h 20 min old, in the grace of a wake",
    )


def test_r1_after_the_grace_the_finding_names_the_real_age() -> None:
    obs = _obs(worker=_alive(30000.0))

    assert _result(WORKER, obs, awake=NOW - 181.0) == Finding(
        key=WORKER, problem="the worker gave no sign of life for 8 h 20 min", fix=WORKER_FIX
    )


def test_r1_a_mark_after_the_wake_gives_a_clear_also_in_the_grace_of_a_wake() -> None:
    assert _result(WORKER, _obs(worker=_alive(20.0)), awake=NOW - 30.0) == Clear(
        key=WORKER, clause="the worker gives signs of life again", proof="a mark at 02:04"
    )


@pytest.mark.parametrize(
    ("key", "clause"),
    [(WORKER, "the worker gives signs of life again"), (BOT, "the bot reaches Telegram again")],
)
def test_r1_r2_a_mark_at_the_time_of_the_wake_check_gives_a_clear(key: str, clause: str) -> None:
    obs = _obs(worker=_alive(30.0), bot=_alive(30.0))

    assert _result(key, obs, awake=NOW - 30.0) == Clear(
        key=key, clause=clause, proof="a mark at 02:04"
    )


@pytest.mark.parametrize(("key", "part"), [(WORKER, "worker"), (BOT, "bot")])
@pytest.mark.parametrize(
    "awake",
    [
        pytest.param(NOW - 30.0, id="1 s after the mark"),
        pytest.param(math.nextafter(NOW - 31.0, math.inf), id="the next float after the mark"),
    ],
)
def test_r1_r2_a_fresh_mark_from_before_the_wake_check_gives_an_unknown(
    key: str, part: str, awake: float
) -> None:
    # The clock went back: the mark is 31 s old by the real clock, but it is from before the
    # wake check of the step. Only a mark from the last wake check or later is a proof, also
    # when the wake check is only the next float after the mark.
    obs = _obs(worker=_alive(31.0), bot=_alive(31.0))

    assert _result(key, obs, awake=awake) == Unknown(
        key=key, why=f"the last mark of the {part} is 31 s old, in the grace of a wake"
    )


def test_r1_a_mark_from_a_clock_that_is_ahead_has_the_age_0() -> None:
    assert _result(WORKER, _obs(worker=_alive(-100.0))) == Clear(
        key=WORKER, clause="the worker gives signs of life again", proof="a mark at 02:06"
    )


def test_r1_no_view_of_the_file_gives_an_unknown() -> None:
    assert _result(WORKER, _obs(worker=None)) == Unknown(
        key=WORKER, why="the liveness file of the worker cannot be read"
    )


@pytest.mark.parametrize(
    "worker",
    [
        pytest.param(Liveness(mtime=-1.0), id="before 1970"),
        pytest.param(Liveness(mtime=math.nan), id="NaN"),
        pytest.param(Liveness(mtime=math.inf), id="infinity"),
        pytest.param(Liveness(mtime=LAST_TIME), id="the last time"),
        pytest.param(Liveness(mtime=NOW - 300.0, stopped=-5), id="a stop before 1970"),
        pytest.param(Liveness(mtime=NOW - 300.0, stopped=int(LAST_TIME)), id="a stop too late"),
    ],
)
def test_r1_a_time_out_of_the_bound_gives_an_unknown(worker: Liveness) -> None:
    assert _result(WORKER, _obs(worker=worker)) == Unknown(
        key=WORKER, why="the liveness file of the worker holds a time out of bound"
    )


# --- R2: bot.silent -------------------------------------------------------------------------


def test_r2_a_bot_that_has_not_reached_telegram_gives_a_finding_with_the_details() -> None:
    assert _result(BOT, _obs(bot=_alive(240.0))) == Finding(
        key=BOT,
        problem="the bot has not reached Telegram for 4 min",
        fix=BOT_FIX,
        details=TELEGRAM,
    )


def test_r2_a_bot_that_stopped_gives_the_fix_that_starts_with_its_state() -> None:
    result = _result(BOT, _obs(bot=_alive(181.0, stopped=int(NOW - 181.0))))

    assert result == Finding(
        key=BOT,
        problem="the bot stopped at 02:01 and gave no sign of life since",
        fix=_start_fix("bot"),
        details=TELEGRAM,
    )
    assert isinstance(result, Finding)
    assert result.fix.startswith("run docker compose ps bot;")


def test_r2_a_bot_with_no_file_gives_a_finding_with_the_details() -> None:
    assert _result(BOT, _obs(bot=_alive(None)), awake=NOW - 181.0) == Finding(
        key=BOT, problem="the bot has no liveness file", fix=_start_fix("bot"), details=TELEGRAM
    )


def test_r2_a_mark_of_180_s_gives_a_clear() -> None:
    assert _result(BOT, _obs(bot=_alive(180.0))) == Clear(
        key=BOT, clause="the bot reaches Telegram again", proof="a mark at 02:02"
    )


def test_r2_after_the_grace_the_finding_names_the_real_age() -> None:
    # The bot cannot reach Telegram after a sleep: its last mark is from before the sleep.
    obs = _obs(bot=_alive(30000.0))

    assert _result(BOT, obs, awake=NOW - 181.0) == Finding(
        key=BOT,
        problem="the bot has not reached Telegram for 8 h 20 min",
        fix=BOT_FIX,
        details=TELEGRAM,
    )


def test_r2_no_view_of_the_file_gives_an_unknown() -> None:
    assert _result(BOT, _obs(bot=None)) == Unknown(
        key=BOT, why="the liveness file of the bot cannot be read"
    )


# --- R3: bot.chats --------------------------------------------------------------------------


@pytest.mark.parametrize(("ready", "chats"), [(0, 1), (2, 3), (0, 9)])
def test_r3_a_fresh_bot_that_cannot_read_each_chat_gives_a_finding(ready: int, chats: int) -> None:
    obs = _obs(bot=_alive(180.0, chats_ready=(ready, chats)))

    assert _result(CHATS, obs) == Finding(
        key=CHATS,
        problem=f"at its start, the bot could read {ready} of {chats} capture chats",
        fix=CHATS_FIX,
    )


@pytest.mark.parametrize("chats", [(1, 1), (0, 0), (12, 12)])
def test_r3_a_fresh_bot_that_reads_each_chat_gives_a_clear(chats: tuple[int, int]) -> None:
    obs = _obs(bot=_alive(chats_ready=chats))

    assert _result(CHATS, obs) == Clear(
        key=CHATS,
        clause="the bot can read each capture chat",
        proof=f"{chats[0]} of {chats[1]}",
    )


def test_r3_a_fresh_mark_from_before_the_wake_check_still_shows_the_fact() -> None:
    # The fact changes only at a start of the bot, so a mark from before the wake check shows
    # the fact of the newest start.
    obs = _obs(bot=_alive(31.0, chats_ready=(1, 1)))

    assert _result(CHATS, obs, awake=NOW - 30.0) == Clear(
        key=CHATS, clause="the bot can read each capture chat", proof="1 of 1"
    )


def test_r3_a_fresh_bot_with_no_token_reads_no_chat_and_gives_a_clear_of_its_own() -> None:
    assert _result(CHATS, _obs(bot=_alive())) == Clear(
        key=CHATS, clause="the bot reads no capture chat now", proof="it runs without a token"
    )


@pytest.mark.parametrize(
    "bot",
    [
        pytest.param(_alive(181.0, chats_ready=(0, 1)), id="a mark of 181 s"),
        pytest.param(_alive(5.0, chats_ready=(0, 1), stopped=int(NOW - 5.0)), id="stopped"),
        pytest.param(_alive(None, chats_ready=(0, 1)), id="no file"),
        pytest.param(_alive(181.0), id="a mark of 181 s and no token"),
        pytest.param(Liveness(mtime=math.nan, chats_ready=(0, 1)), id="NaN"),
    ],
)
def test_r3_a_bot_with_no_fresh_mark_gives_an_unknown(bot: Liveness) -> None:
    assert _result(CHATS, _obs(bot=bot)) == Unknown(
        key=CHATS, why="the bot runs with no fresh mark"
    )


def test_r3_no_view_of_the_file_gives_an_unknown() -> None:
    assert _result(CHATS, _obs(bot=None)) == Unknown(
        key=CHATS, why="the liveness file of the bot cannot be read"
    )


@pytest.mark.parametrize(
    "chats",
    [(2, 1), (-1, 1), (True, 1), (1, True), (1.0, 1), (0, 2**63), (1,), (1, 2, 3)],
    ids=repr,
)
def test_r3_a_fact_that_is_not_n_of_m_chats_gives_an_unknown(chats: tuple[int, ...]) -> None:
    obs = _obs(bot=_alive(chats_ready=cast("tuple[int, int]", chats)))

    assert _result(CHATS, obs) == Unknown(
        key=CHATS, why=f"the fact chats_ready is not N of M chats: {chats!r}"
    )


# --- R12: web.down --------------------------------------------------------------------------


def test_r12_a_web_app_that_takes_no_connection_gives_a_finding_with_the_fix() -> None:
    assert _result(WEB, _obs(web_ok=False)) == Finding(
        key=WEB, problem="the web app takes no connection on port 3000", fix=WEB_FIX
    )


def test_r12_a_connection_gives_a_clear() -> None:
    assert _result(WEB, _obs(web_ok=True)) == Clear(
        key=WEB, clause="the web app takes connections again"
    )


def test_r12_no_try_gives_an_unknown() -> None:
    assert _result(WEB, _obs(web_ok=None)) == Unknown(
        key=WEB, why="the check did not try the web app"
    )


def test_r12_a_wake_gives_the_web_app_no_grace() -> None:
    assert isinstance(_result(WEB, _obs(web_ok=False), awake=NOW), Finding)


# --- R9: queue.stuck ------------------------------------------------------------------------


def _queue(ready: int, oldest: float | None, end: float | None) -> Observation:
    """A queue with ``ready`` jobs, the oldest ``oldest`` seconds old, and the newest end of an
    attempt ``end`` seconds old. The worker gives signs of life."""
    return _obs(
        database=_database(
            Queue(
                ready=ready,
                oldest_ready_at=None if oldest is None else NOW - oldest,
                newest_attempt_end_at=None if end is None else NOW - end,
            )
        )
    )


def _progress(proof: str) -> Clear:
    return Clear(key=QUEUE, clause="the worker makes progress again", proof=proof)


def test_r9_ready_jobs_with_no_end_of_an_attempt_for_301_s_give_a_finding() -> None:
    assert _result(QUEUE, _queue(3, 301.0, 301.0)) == Finding(
        key=QUEUE,
        problem="3 jobs are ready, the oldest for 5 min 1 s, "
        "and no attempt of a job ended for 5 min 1 s",
        fix=QUEUE_FIX,
    )


def test_r9_one_ready_job_and_no_end_yet_give_a_finding() -> None:
    assert _result(QUEUE, _queue(1, 400.0, None)) == Finding(
        key=QUEUE,
        problem="1 job is ready, the oldest for 6 min 40 s, and no attempt of a job ended yet",
        fix=QUEUE_FIX,
    )


@pytest.mark.parametrize(
    ("ready", "oldest", "end", "proof"),
    [
        pytest.param(3, 300.0, 300.0, "a job ended at 02:00", id="both 300 s"),
        pytest.param(3, 301.0, 300.0, "a job ended at 02:00", id="an end of 300 s"),
        pytest.param(
            3, 300.0, 301.0, "no job is ready for more than 5 min", id="the oldest of 300 s"
        ),
        pytest.param(3, 300.0, None, "no job is ready for more than 5 min", id="no end yet"),
        pytest.param(0, None, 3000.0, "no job is ready", id="no ready job"),
        pytest.param(0, None, None, "no job is ready", id="no job at all"),
        pytest.param(500, 3600.0, 3.0, "a job ended at 02:04", id="the import case"),
    ],
)
def test_r9_a_recent_end_or_no_old_ready_job_gives_a_clear(
    ready: int, oldest: float | None, end: float | None, proof: str
) -> None:
    assert _result(QUEUE, _queue(ready, oldest, end)) == _progress(proof)


def test_r9_twelve_timeouts_of_30_s_in_a_row_give_a_clear_at_each_check() -> None:
    # 12 links to one host: each fetch job times out after 30 s, and each timeout ends an
    # attempt. The oldest ready job waits for 1 h.
    for timeout in range(12):
        now = NOW + 30.0 * timeout
        obs = _obs(
            database=_database(
                Queue(ready=12, oldest_ready_at=NOW - 3600.0, newest_attempt_end_at=now - 30.0)
            )
        )

        assert isinstance(_result(QUEUE, obs, now=now), Clear), timeout


@pytest.mark.parametrize(
    "worker",
    [
        pytest.param(_alive(181.0), id="silent"),
        pytest.param(None, id="unknown"),
        pytest.param(_alive(5.0, stopped=int(NOW - 5.0)), id="stopped"),
    ],
)
def test_r9_a_worker_that_gives_no_sign_of_life_gives_an_unknown(worker: Liveness | None) -> None:
    # One cause, one alert: worker.silent covers it.
    obs = replace(_queue(3, 3600.0, 3600.0), worker=worker)

    assert _result(QUEUE, obs) == Unknown(
        key=QUEUE, why="the worker gives no sign of life: worker.silent"
    )


@pytest.mark.parametrize("end", [1000.0, None], ids=["an old end", "no end yet"])
def test_r9_old_times_in_the_grace_of_a_wake_give_an_unknown(end: float | None) -> None:
    assert _result(QUEUE, _queue(3, 1000.0, end), awake=NOW - 200.0) == Unknown(
        key=QUEUE, why="the queue waits, in the grace of a wake"
    )


@pytest.mark.parametrize("end", [2000.0, None], ids=["an old end", "no end yet"])
def test_r9_a_wake_300_s_ago_is_still_the_grace(end: float | None) -> None:
    assert _result(QUEUE, _queue(3, 1000.0, end), awake=NOW - 300.0) == Unknown(
        key=QUEUE, why="the queue waits, in the grace of a wake"
    )


@pytest.mark.parametrize(
    ("oldest", "end", "proof"),
    [
        pytest.param(1000.0, 100.0, "a job ended at 02:03", id="an end"),
        pytest.param(100.0, None, "no job is ready for more than 5 min", id="the oldest job"),
    ],
)
def test_r9_a_time_of_the_wake_check_gives_a_clear(
    oldest: float, end: float | None, proof: str
) -> None:
    assert _result(QUEUE, _queue(3, oldest, end), awake=NOW - 100.0) == _progress(proof)


@pytest.mark.parametrize(
    ("oldest", "end"),
    [
        pytest.param(1000.0, 101.0, id="an end"),
        pytest.param(101.0, None, id="the oldest job"),
    ],
)
@pytest.mark.parametrize(
    "awake",
    [
        pytest.param(NOW - 100.0, id="1 s after the time"),
        pytest.param(math.nextafter(NOW - 101.0, math.inf), id="the next float after the time"),
    ],
)
def test_r9_a_recent_time_from_before_the_wake_check_gives_no_clear(
    oldest: float, end: float | None, awake: float
) -> None:
    # The clock went back: 101 s by the real clock is recent, but the time is from before the
    # wake check of the step.
    assert _result(QUEUE, _queue(3, oldest, end), awake=awake) == Unknown(
        key=QUEUE, why="the queue waits, in the grace of a wake"
    )


def test_r9_after_the_grace_the_finding_names_the_real_ages() -> None:
    assert _result(QUEUE, _queue(3, 1000.0, 2000.0), awake=NOW - 301.0) == Finding(
        key=QUEUE,
        problem="3 jobs are ready, the oldest for 16 min 40 s, "
        "and no attempt of a job ended for 33 min 20 s",
        fix=QUEUE_FIX,
    )


def test_r9_ready_jobs_with_no_time_give_an_unknown() -> None:
    assert _result(QUEUE, _queue(2, None, 3600.0)) == Unknown(
        key=QUEUE, why="jobs are ready, but the oldest one has no time"
    )


@pytest.mark.parametrize(
    "queue",
    [
        pytest.param(Queue(ready=-1, oldest_ready_at=None, newest_attempt_end_at=None), id="-1"),
        pytest.param(
            Queue(ready=True, oldest_ready_at=None, newest_attempt_end_at=None), id="bool"
        ),
        pytest.param(Queue(ready=2**63, oldest_ready_at=NOW, newest_attempt_end_at=NOW), id="big"),
        pytest.param(Queue(ready=1, oldest_ready_at=math.nan, newest_attempt_end_at=NOW), id="NaN"),
        pytest.param(Queue(ready=1, oldest_ready_at=NOW, newest_attempt_end_at=-1.0), id="-1 s"),
        pytest.param(
            Queue(ready=1, oldest_ready_at=NOW, newest_attempt_end_at=LAST_TIME), id="last time"
        ),
    ],
)
def test_r9_a_strange_view_of_the_queue_gives_an_unknown(queue: Queue) -> None:
    assert _result(QUEUE, _obs(database=_database(queue))) == Unknown(
        key=QUEUE, why="the view of the queue holds a strange value"
    )


# --- R10: backup.failed and backup.silent ---------------------------------------------------


def _backup(ok: bool, age: float, text: str = "") -> Observation:
    return _obs(backup=BackupVerdict(ok=ok, text=text, at=NOW - age))


def _both(obs: Observation, *, awake: float = 0.0) -> tuple[Result, Result]:
    results = _results(obs, awake=awake)
    return results[BACKUP_FAILED], results[BACKUP_SILENT]


def test_r10_no_verdict_gives_two_unknowns() -> None:
    assert _both(_obs(backup=None)) == (
        Unknown(key=BACKUP_FAILED, why="no verdict of the backup service is known"),
        Unknown(key=BACKUP_SILENT, why="no verdict of the backup service is known"),
    )


def test_r10_a_fresh_ok_verdict_gives_two_clears() -> None:
    assert _both(_backup(ok=True, age=300.0)) == (
        Clear(key=BACKUP_FAILED, clause="the last backup worked"),
        Clear(key=BACKUP_SILENT, clause="the backup service gives a verdict again"),
    )


def test_r10_a_fresh_verdict_that_is_not_ok_gives_a_finding_and_a_clear() -> None:
    obs = _backup(ok=False, age=300.0, text="rclone: 403 Forbidden.\n")

    assert _both(obs) == (
        Finding(
            key=BACKUP_FAILED,
            problem="the last backup failed: rclone: 403 Forbidden",
            fix=BACKUP_FAILED_FIX,
        ),
        Clear(key=BACKUP_SILENT, clause="the backup service gives a verdict again"),
    )


def test_r10_a_verdict_with_no_text_gives_the_plain_problem() -> None:
    failed, _ = _both(_backup(ok=False, age=10.0, text=" "))

    assert failed == Finding(
        key=BACKUP_FAILED, problem="the last backup failed", fix=BACKUP_FAILED_FIX
    )


@pytest.mark.parametrize("ok", [True, False])
def test_r10_a_verdict_of_301_s_gives_an_unknown_and_a_finding(ok: bool) -> None:
    assert _both(_backup(ok=ok, age=301.0)) == (
        Unknown(key=BACKUP_FAILED, why="the verdict of the backup service is old"),
        Finding(
            key=BACKUP_SILENT,
            problem="the backup service gave no verdict for 5 min 1 s",
            fix=BACKUP_SILENT_FIX,
        ),
    )


def test_r10_an_old_verdict_in_the_grace_of_a_wake_gives_two_unknowns() -> None:
    assert _both(_backup(ok=True, age=1000.0), awake=NOW - 100.0) == (
        Unknown(key=BACKUP_FAILED, why="the verdict of the backup service is old"),
        Unknown(key=BACKUP_SILENT, why="the verdict is old, in the grace of a wake"),
    )


def test_r10_a_wake_300_s_ago_is_still_the_grace() -> None:
    _, silent = _both(_backup(ok=True, age=30000.0), awake=NOW - 300.0)

    assert silent == Unknown(key=BACKUP_SILENT, why="the verdict is old, in the grace of a wake")


def test_r10_a_verdict_at_the_time_of_the_wake_check_gives_two_clears() -> None:
    assert _both(_backup(ok=True, age=100.0), awake=NOW - 100.0) == (
        Clear(key=BACKUP_FAILED, clause="the last backup worked"),
        Clear(key=BACKUP_SILENT, clause="the backup service gives a verdict again"),
    )


@pytest.mark.parametrize(
    "awake",
    [
        pytest.param(NOW - 100.0, id="1 s after the verdict"),
        pytest.param(math.nextafter(NOW - 101.0, math.inf), id="the next float after the verdict"),
    ],
)
def test_r10_a_fresh_verdict_from_before_the_wake_check_gives_no_clear_of_backup_silent(
    awake: float,
) -> None:
    # The clock went back: the verdict is 101 s old by the real clock, but it is from before
    # the wake check of the step. Only a new verdict changes backup.failed, so its clear stays.
    assert _both(_backup(ok=True, age=101.0), awake=awake) == (
        Clear(key=BACKUP_FAILED, clause="the last backup worked"),
        Unknown(key=BACKUP_SILENT, why="the verdict is old, in the grace of a wake"),
    )


def test_r10_after_the_grace_the_finding_names_the_real_age() -> None:
    # The backup service stopped before a sleep: its last verdict is from before the sleep.
    _, silent = _both(_backup(ok=True, age=30000.0), awake=NOW - 301.0)

    assert silent == Finding(
        key=BACKUP_SILENT,
        problem="the backup service gave no verdict for 8 h 20 min",
        fix=BACKUP_SILENT_FIX,
    )


@pytest.mark.parametrize("at", [-1.0, math.nan, LAST_TIME])
def test_r10_a_time_out_of_the_bound_gives_two_unknowns(at: float) -> None:
    obs = _obs(backup=BackupVerdict(ok=False, text="x", at=at))

    assert _both(obs) == (
        Unknown(key=BACKUP_FAILED, why="the time of the backup verdict is out of bound"),
        Unknown(key=BACKUP_SILENT, why="the time of the backup verdict is out of bound"),
    )
