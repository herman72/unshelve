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
from hypothesis import given
from hypothesis import strategies as st
from structlog.testing import capture_logs

from unshelve.contracts.enums import JobKind
from unshelve.contracts.errors import FIX_BY_HAND
from unshelve.pipeline.items import MODEL_LONGEST_WAIT
from unshelve.watch.hide import Secrets, scrub
from unshelve.watch.limits import (
    BACKUP_VERDICT_AGE,
    LAST_TIME,
    MARK,
    MESSAGE_CHARS,
    NO_PROGRESS_AFTER,
    RETRY_WITHIN,
    SILENT_AFTER,
)
from unshelve.watch.messages import fine_again, needs_a_look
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
from unshelve.watch.rules import ALERTS, FINE, NOTICES, evaluate, remember, status_of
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


# --- The providers: helpers -----------------------------------------------------------------

MODEL = "model.refused"
VOYAGE = "voyage.refused"
PROVIDERS = (MODEL, VOYAGE)
# Tue 24 Nov 2026 in Europe/Helsinki, as T1: the newest call at 01:50, the first try of a job
# fails at 02:03:10, and its next try is at 02:05:10.
T0150 = NOW - 900.0
T020310 = NOW - 110.0
T020510 = NOW + 10.0
T024510 = NOW + 2410.0
T034510 = NOW + 6010.0
T0346 = NOW + 6060.0
T091225 = NOW + 25645.0
T0913 = NOW + 25680.0
ERROR_401 = "model: 401 authentication_error: a person must fix it"
VOYAGE_401 = "embed: voyage 401: a person must fix it: Provided API key is invalid."
LLM_CHECK = "docker compose exec worker unshelve llm check"
MODEL_FIXES = {
    401: "put a working ANTHROPIC_API_KEY into .env, run docker compose up -d --wait, "
    f"then run {LLM_CHECK}",
    402: f"add credit to the Anthropic account, then run {LLM_CHECK}",
    403: "check that the key in ANTHROPIC_API_KEY may use the model in UNSHELVE_LLM_MODEL, "
    f"then run {LLM_CHECK}",
    404: "check UNSHELVE_LLM_MODEL in .env (the default is claude-opus-5-5), "
    f"run docker compose up -d --wait, then run {LLM_CHECK}",
    0: f"run docker compose logs --tail 100 worker, then run {LLM_CHECK}",
}
VOYAGE_KEY_FIX = (
    "put a working VOYAGE_API_KEY into .env, run docker compose up -d --wait, "
    "then run docker compose exec worker unshelve embeddings backfill"
)
VOYAGE_FIX = "run docker compose logs --tail 100 worker"
RETRY = "The jobs that waited try again within 60 min."
NO_CARD = "1 item was saved without a card. Open it in the web app, and press Process again."
GOALS = (
    "Only the vectors of the goals wait. The alert closes when the next new item gets its vectors."
)
LEFT = "the marked failure left the view, and no success came after it"
# The finding of T1 at 02:05.
MODEL_401 = Finding(
    key=MODEL,
    problem="the Claude API refuses the key (401 authentication_error)",
    fix=MODEL_FIXES[401],
    details=("1 enrich_item job waits. Its next try is at 02:05.",),
    after=(RETRY,),
)


def _refusals(**fields: Any) -> Refusals:
    """The view of the Claude API of T1 at 02:05: one enrich_item job waits with the mark."""
    waits = Refusals(
        newest_failure_at=T020310,
        newest_success_at=T0150,
        error=ERROR_401,
        waiting=(("enrich_item", 1),),
        next_try_at=T020510,
        last_try_at=T020510,
    )
    return replace(waits, **fields)


def _with(key: str, refusals: Refusals | None) -> Observation:
    if key == MODEL:
        return _obs(database=_database(model=refusals))
    return _obs(database=_database(voyage=refusals))


def _provider(
    key: str, refusals: Refusals | None, *, failed: float | None = None, now: float = NOW
) -> Result:
    """The result of the rule of ``key`` after ``remember``, as check runs them. ``failed`` is
    the newest marked failure that an earlier check saw."""
    obs = _with(key, refusals)
    memory = Memory(dead_base={}, failed_at={} if failed is None else {key: failed})
    return evaluate(obs, remember(memory, obs, now=now), now=now, zone=HELSINKI)[key]


def _found(result: Result) -> Finding:
    assert isinstance(result, Finding), result
    return result


# --- The provider keys, the limits and the frame --------------------------------------------


def test_each_provider_alert_has_its_clause_and_each_alert_has_one() -> None:
    assert FINE[MODEL] == "the Claude API answers again"
    assert FINE[VOYAGE] == "Voyage makes vectors again"
    assert list(FINE) == list(ALERTS)


def test_the_limits_of_the_provider_rules_have_their_values() -> None:
    assert RETRY_WITHIN == 3600.0
    assert MARK == "a person must fix it"


def test_mark_is_the_mark_of_the_errors_that_a_person_must_fix() -> None:
    assert MARK == FIX_BY_HAND


def test_retry_within_is_the_longest_wait_of_a_job_of_the_model() -> None:
    assert MODEL_LONGEST_WAIT.total_seconds() == RETRY_WITHIN


@pytest.mark.parametrize(
    "obs",
    [
        pytest.param(_obs(), id="each part works"),
        pytest.param(Observation(worker=None, bot=None), id="nothing is known"),
        pytest.param(_obs(database=None, database_error="OperationalError: x"), id="no database"),
    ],
)
def test_evaluate_gives_one_result_for_each_notice_and_each_alert_in_their_order(
    obs: Observation,
) -> None:
    results = _results(obs)

    assert list(results) == [*NOTICES, *ALERTS]
    assert [result.key for result in results.values()] == list(results)


# --- R13: status_of -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ERROR_401, (401, "authentication_error")),
        ("embed: voyage 403: a person must fix it: Provided API key is invalid.", (403, None)),
        ("ProviderError: voyage 401: a person must fix it: xxx", (401, None)),
        (
            "model: 402 billing_error: a person must fix it: the account has no credit",
            (402, "billing_error"),
        ),
        ("batch: 404 not_found_error: a person must fix it", (404, "not_found_error")),
        ("the 404 page, then 401: a person must fix it", (401, None)),
        (
            "model: 529 overloaded_error: retry; 401 authentication_error: a person must fix it",
            (401, "authentication_error"),
        ),
        ("fetch: http_error 503", None),
        ("model: 500 api_error", None),
        ("model: 302 found: a person must fix it", None),
        ("model: 200: a person must fix it", None),
        ("embed: voyage 4011: a person must fix it", None),
        ("in 1401 x: a person must fix it", None),
        ("model: 401 Authentication_Error: a person must fix it", None),
        ("model: a person must fix it", None),
        ("", None),
    ],
)
def test_r13_status_of_reads_the_status_right_before_the_mark(
    error: str, status: tuple[int, str | None] | None
) -> None:
    assert status_of(error) == status


# --- R5: model.refused ----------------------------------------------------------------------


def test_r5_a_marked_failure_after_the_newest_success_gives_a_finding() -> None:
    assert _provider(MODEL, _refusals()) == MODEL_401


@pytest.mark.parametrize(
    ("error", "problem", "status"),
    [
        (
            "model: 402 billing_error: a person must fix it: the account has no credit",
            "the Anthropic account has no credit (402 billing_error)",
            402,
        ),
        (
            "model: 403 permission_error: a person must fix it",
            "the Claude API refuses the request (403 permission_error)",
            403,
        ),
        (
            "model: 404 not_found_error: a person must fix it",
            "the Claude API does not know the model in UNSHELVE_LLM_MODEL (404 not_found_error)",
            404,
        ),
        (
            "batch: 429 rate_limit_error: a person must fix it",
            "the Claude API refuses the request (429 rate_limit_error)",
            0,
        ),
        (
            "model: 500 api_error: a person must fix it",
            "the Claude API refuses the request (500 api_error)",
            0,
        ),
        ("model: 401: a person must fix it", "the Claude API refuses the key (401)", 401),
        ("model: a person must fix it", "the Claude API refuses the request", 0),
    ],
)
def test_r5_each_status_gives_its_problem_and_its_fix(
    error: str, problem: str, status: int
) -> None:
    assert _provider(MODEL, _refusals(error=error)) == replace(
        MODEL_401, problem=problem, fix=MODEL_FIXES[status]
    )


def test_r5_an_item_saved_without_a_card_keeps_the_alert_open() -> None:
    # T1 at 03:46: the fifth try gave up, so no marked job waits. The marked enrich_failed event
    # is newer than the newest success.
    refusals = _refusals(
        newest_failure_at=T034510,
        waiting=(),
        next_try_at=None,
        last_try_at=None,
        gave_up=(("enrich_failed", 1),),
    )

    assert _provider(MODEL, refusals, now=T0346) == Finding(
        key=MODEL,
        problem=MODEL_401.problem,
        fix=MODEL_401.fix,
        details=(NO_CARD,),
        after=(NO_CARD,),
    )


def test_r5_a_success_at_the_time_of_the_failure_is_no_proof() -> None:
    assert _provider(MODEL, _refusals(newest_success_at=T020310)) == MODEL_401


def test_r5_a_success_one_second_after_the_failure_gives_a_clear() -> None:
    assert _provider(MODEL, _refusals(newest_success_at=T020310 + 1.0)) == Clear(
        key=MODEL, clause="the Claude API answers again", proof="a call at 02:03 worked"
    )


def test_r5_a_success_between_two_failures_that_a_check_saw_is_no_proof() -> None:
    # A check saw the failure of 02:03:10 first. Now a failure of 03:45:10 is in view, and the
    # newest success is at 02:30: older than the newest failure.
    refusals = _refusals(newest_failure_at=T034510, newest_success_at=NOW + 1500.0)

    assert isinstance(_provider(MODEL, refusals, failed=T020310, now=T0346), Finding)


def test_r5_a_success_after_an_older_failure_in_view_is_no_proof() -> None:
    # A check saw the failure of 03:45:10. Now only the failure of 02:03:10 is in view, and the
    # newest success is at 02:30.
    refusals = _refusals(newest_success_at=NOW + 1500.0)

    assert isinstance(_provider(MODEL, refusals, failed=T034510, now=T0346), Finding)


def test_r5_evaluate_compares_the_success_also_with_the_failure_in_view() -> None:
    # The memory holds an older failure of 01:40 only: here evaluate runs without remember. The
    # success of 01:50 is newer than it, but not newer than the failure of 02:03:10 in view.
    memory = Memory(dead_base={}, failed_at={MODEL: T0150 - 600.0})

    assert evaluate(_with(MODEL, _refusals()), memory, now=NOW, zone=HELSINKI)[MODEL] == MODEL_401


def test_r5_a_failure_that_left_the_view_with_no_success_after_it_gives_an_unknown() -> None:
    # T20: a retry without the mark. T19: a batch gives up with no event.
    refusals = Refusals(newest_failure_at=None, newest_success_at=T0150)

    assert _provider(MODEL, refusals, failed=T020310) == Unknown(key=MODEL, why=LEFT)


def test_r5_a_success_after_the_failure_that_left_the_view_gives_a_clear() -> None:
    refusals = Refusals(newest_failure_at=None, newest_success_at=T091225)

    assert _provider(MODEL, refusals, failed=T034510, now=T0913) == Clear(
        key=MODEL, clause="the Claude API answers again", proof="a call at 09:12 worked"
    )


@pytest.mark.parametrize("success", [None, T0150])
def test_r5_no_marked_failure_that_a_check_saw_gives_an_unknown(success: float | None) -> None:
    refusals = Refusals(newest_failure_at=None, newest_success_at=success)

    assert _provider(MODEL, refusals) == Unknown(key=MODEL, why="no check saw a marked failure")


@pytest.mark.parametrize("key", PROVIDERS)
def test_r5_r6_no_view_of_the_database_gives_an_unknown(key: str) -> None:
    obs = _obs(database=None, database_error="OperationalError: connection refused")
    memory = Memory(dead_base={}, failed_at={key: T020310})

    assert evaluate(obs, memory, now=NOW, zone=HELSINKI)[key] == Unknown(key=key, why=NO_DATABASE)


@pytest.mark.parametrize("failed", [None, T020310])
def test_r5_the_claude_api_that_is_not_in_use_gives_a_clear_of_its_own(
    failed: float | None,
) -> None:
    assert _provider(MODEL, None, failed=failed) == Clear(
        key=MODEL, clause="the Claude API is not in use now", proof="UNSHELVE_PROVIDERS is fake"
    )


@pytest.mark.parametrize(
    ("next_try", "line"),
    [
        pytest.param(
            NOW + 10.0, "1 enrich_item job waits. Its next try is at 02:05.", id="10 s ahead"
        ),
        pytest.param(
            NOW - 5.0, "1 enrich_item job waits. The next try is due now.", id="5 s behind"
        ),
        pytest.param(NOW, "1 enrich_item job waits. The next try is due now.", id="now"),
        pytest.param(
            NOW + 86400.0,
            "1 enrich_item job waits. Its next try is at Wed 25 Nov 02:05.",
            id="the next day",
        ),
        pytest.param(None, "1 enrich_item job waits.", id="no time"),
    ],
)
def test_r5_the_line_of_one_waiting_job_names_its_next_try(
    next_try: float | None, line: str
) -> None:
    refusals = _refusals(next_try_at=next_try, last_try_at=next_try)

    assert _found(_provider(MODEL, refusals)).details == (line,)


@pytest.mark.parametrize(
    ("waiting", "next_try", "last_try", "line"),
    [
        pytest.param(
            (("enrich_item", 2), ("fetch_item", 1)),
            T020510,
            T024510,
            "3 jobs wait (enrich_item 2, fetch_item 1). "
            "The next try is at 02:05, the last one by 02:45.",
            id="two kinds",
        ),
        pytest.param(
            (("fetch_item", 1), ("enrich_item", 2)),
            T020510,
            T024510,
            "3 jobs wait (enrich_item 2, fetch_item 1). "
            "The next try is at 02:05, the last one by 02:45.",
            id="sorted by kind",
        ),
        pytest.param(
            (("enrich_item", 1), ("enrich_item", 2)),
            T020510,
            T020510,
            "3 jobs wait (enrich_item 3). The next try is at 02:05.",
            id="one kind twice",
        ),
        pytest.param(
            (("enrich_item", 2),),
            NOW - 5.0,
            T024510,
            "2 jobs wait (enrich_item 2). The next try is due now, the last one by 02:45.",
            id="the next try is due",
        ),
        pytest.param(
            (("enrich_item", 2),),
            NOW - 50.0,
            NOW - 5.0,
            "2 jobs wait (enrich_item 2). The next try is due now.",
            id="each try is due",
        ),
        pytest.param(
            (("enrich_item", 2),),
            T020510,
            None,
            "2 jobs wait (enrich_item 2). The next try is at 02:05.",
            id="no last try",
        ),
        pytest.param(
            (("enrich_item", 2),), None, None, "2 jobs wait (enrich_item 2).", id="no time"
        ),
    ],
)
def test_r5_the_line_of_more_jobs_names_the_kinds_and_the_tries(
    waiting: tuple[tuple[str, int], ...],
    next_try: float | None,
    last_try: float | None,
    line: str,
) -> None:
    refusals = _refusals(waiting=waiting, next_try_at=next_try, last_try_at=last_try)

    assert _found(_provider(MODEL, refusals)).details == (line,)


@pytest.mark.parametrize(
    ("kinds", "listed"),
    [
        (5, "5 jobs wait (kind_0 1, kind_1 1, kind_2 1, kind_3 1, kind_4 1)"),
        (6, "6 jobs wait (kind_0 1, kind_1 1, kind_2 1, kind_3 1, kind_4 1, and 1 more kind)"),
        (7, "7 jobs wait (kind_0 1, kind_1 1, kind_2 1, kind_3 1, kind_4 1, and 2 more kinds)"),
    ],
)
def test_r5_the_line_names_at_most_5_kinds(kinds: int, listed: str) -> None:
    waiting = tuple((f"kind_{n}", 1) for n in range(kinds))

    assert _found(_provider(MODEL, _refusals(waiting=waiting))).details == (
        f"{listed}. The next try is at 02:05.",
    )


EVENT_LINES = {
    "embed_failed": (
        "1 item was saved without vectors. "
        "Run docker compose exec worker unshelve embeddings backfill.",
        "2 items were saved without vectors. "
        "Run docker compose exec worker unshelve embeddings backfill.",
    ),
    "enrich_failed": (
        NO_CARD,
        "2 items were saved without a card. Open each one in the web app, and press Process again.",
    ),
    "fetch_failed": (
        "1 item was saved without a reading of the image. "
        "Open it in the web app, and press Process again.",
        "2 items were saved without a reading of the image. "
        "Open each one in the web app, and press Process again.",
    ),
    "score_failed": (
        "1 item got no scores. Run docker compose exec worker unshelve goals rescore.",
        "2 items got no scores. Run docker compose exec worker unshelve goals rescore.",
    ),
}


@pytest.mark.parametrize("event", sorted(EVENT_LINES))
@pytest.mark.parametrize("items", [1, 2])
def test_r5_r6_each_event_type_has_a_line_for_one_item_and_for_more(event: str, items: int) -> None:
    refusals = _refusals(waiting=(), gave_up=((event, items),))

    result = _found(_provider(MODEL, refusals))

    line = EVENT_LINES[event][items - 1]
    assert result.details == (line,)
    assert result.after == (line,)


def test_r5_the_lines_of_the_events_come_after_the_waiting_jobs_sorted_by_type() -> None:
    gave_up = (("score_failed", 2), ("fetch_failed", 2), ("enrich_failed", 1), ("embed_failed", 1))

    result = _found(_provider(MODEL, _refusals(gave_up=gave_up)))

    lines = (
        EVENT_LINES["embed_failed"][0],
        NO_CARD,
        EVENT_LINES["fetch_failed"][1],
        EVENT_LINES["score_failed"][1],
    )
    assert result.details == ("1 enrich_item job waits. Its next try is at 02:05.", *lines)
    assert result.after == (*lines, RETRY)


@pytest.mark.parametrize(
    "refusals",
    [
        pytest.param(_refusals(waiting=(("Enrich_item", 1),)), id="a capital"),
        pytest.param(_refusals(waiting=(("", 1),)), id="no kind"),
        pytest.param(_refusals(waiting=(("enrich item", 1),)), id="a space"),
        pytest.param(_refusals(waiting=(("enrich_item\n", 1),)), id="a line break"),
        pytest.param(_refusals(waiting=(("a" * 65, 1),)), id="65 characters"),
        pytest.param(_refusals(waiting=(("enrich_item", 0),)), id="0 jobs"),
        pytest.param(_refusals(waiting=(("enrich_item", -1),)), id="-1 jobs"),
        pytest.param(_refusals(waiting=(("enrich_item", True),)), id="a bool"),
        pytest.param(_refusals(waiting=(("enrich_item", 1.0),)), id="a float"),
        pytest.param(_refusals(waiting=(("enrich_item", 2**63),)), id="more than a bigint"),
        pytest.param(_refusals(gave_up=(("x_failed", 1),)), id="an event type of no step"),
        pytest.param(
            _refusals(gave_up=(("enrich_failed ", 1),)), id="a space after the event type"
        ),
        pytest.param(_refusals(gave_up=(("enrich_failed", 0),)), id="0 items"),
        pytest.param(_refusals(waiting=((5, 1),)), id="a number as the kind"),
        pytest.param(_refusals(waiting=((None, 1),)), id="no text as the kind"),
        pytest.param(_refusals(gave_up=((["enrich_failed"], 1),)), id="a list as the event type"),
    ],
)
def test_r5_a_strange_kind_or_count_gives_an_unknown(refusals: Refusals) -> None:
    assert _provider(MODEL, refusals) == Unknown(
        key=MODEL, why="a kind or a count of the failures is strange"
    )


def test_r5_a_kind_of_the_job_kind_enum_is_a_text() -> None:
    # The query can give the kinds as members of JobKind, a subclass of str. A member and the
    # plain text of the same kind add up.
    refusals = _refusals(waiting=((JobKind.ENRICH_ITEM, 2), ("enrich_item", 1)))

    assert _found(_provider(MODEL, refusals)).details == (
        "3 jobs wait (enrich_item 3). The next try is at 02:05.",
    )


def test_r5_a_kind_of_64_characters_and_a_count_of_a_bigint_are_good() -> None:
    kind = "a" * 64
    refusals = _refusals(waiting=((kind, 2**63 - 1),), next_try_at=None, last_try_at=None)

    assert _found(_provider(MODEL, refusals)).details == (
        f"{2**63 - 1} jobs wait ({kind} {2**63 - 1}).",
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("newest_failure_at", math.nan),
        ("newest_failure_at", -1.0),
        ("newest_failure_at", LAST_TIME),
        ("newest_success_at", math.inf),
        ("next_try_at", math.nan),
        ("last_try_at", -5.0),
    ],
)
def test_r5_a_time_out_of_the_bound_gives_an_unknown(field: str, value: float) -> None:
    refusals = _refusals(**{field: value})

    assert _provider(MODEL, refusals, failed=T020310) == Unknown(
        key=MODEL, why="a time of the provider is out of bound"
    )


def test_r5_a_failure_in_view_with_no_error_text_gives_an_unknown() -> None:
    assert _provider(MODEL, _refusals(error=None)) == Unknown(
        key=MODEL, why="the failure in view has no error text"
    )


# --- R9b: the MARK guard --------------------------------------------------------------------


@pytest.mark.parametrize("key", PROVIDERS)
@pytest.mark.parametrize(
    ("success", "failed"),
    [(None, None), (T0150, None), (T091225, T020310)],
)
def test_r9b_an_error_with_no_mark_gives_an_unknown_and_logs_nothing(
    key: str, success: float | None, failed: float | None, capsys: pytest.CaptureFixture[str]
) -> None:
    refusals = Refusals(
        newest_failure_at=T020310, newest_success_at=success, error="model: the batch runs"
    )

    with capture_logs() as logs:
        result = _provider(key, refusals, failed=failed, now=T0913)

    assert result == Unknown(key=key, why="the error in view has no mark: the query is wrong")
    assert logs == []
    assert capsys.readouterr() == ("", "")


# --- remember: the failures that a check saw ------------------------------------------------


def test_remember_raises_failed_at_to_the_failure_in_view() -> None:
    obs = _with(MODEL, _refusals())

    memory = remember(Memory(dead_base={}, failed_at={MODEL: T020310 - 600.0}), obs, now=NOW)

    assert memory.failed_at == {MODEL: T020310}


def test_remember_never_lowers_failed_at() -> None:
    # The newer failure left the view, and an older one is in view again.
    memory = Memory(dead_base={}, failed_at={MODEL: T034510})

    assert remember(memory, _with(MODEL, _refusals()), now=T0346) is memory


def test_remember_keeps_the_failure_of_each_provider_apart() -> None:
    obs = _obs(
        database=_database(
            model=_refusals(),
            voyage=_refusals(newest_failure_at=T020310 - 60.0, error=VOYAGE_401),
        )
    )

    memory = remember(Memory(dead_base={}), obs, now=NOW)

    assert memory.failed_at == {MODEL: T020310, VOYAGE: T020310 - 60.0}


def test_remember_keeps_a_time_as_a_float() -> None:
    memory = remember(
        Memory(dead_base={}), _with(MODEL, _refusals(newest_failure_at=1795478590)), now=NOW
    )

    assert memory.failed_at == {MODEL: 1795478590.0}
    assert type(memory.failed_at[MODEL]) is float


@pytest.mark.parametrize("at", [-1.0, math.nan, math.inf, LAST_TIME, 1e15])
def test_remember_keeps_no_time_out_of_the_bound(at: float) -> None:
    # Each time of the state must stay in [0, LAST_TIME), or save fails at each check.
    memory = Memory(dead_base={})

    assert remember(memory, _with(MODEL, _refusals(newest_failure_at=at)), now=NOW) is memory


def test_remember_keeps_a_marked_failure_in_view_with_no_error_text() -> None:
    # A failure in view is a marked failure, also with no error text. 02:05: a failure at 02:05
    # with no text. 02:06: the failure left the view, and the newest call is at 02:04. The call
    # is older than the failure of 02:05, so it is no proof.
    memory = Memory(dead_base={}, failed_at={MODEL: NOW - 600.0})
    first = _with(MODEL, Refusals(newest_failure_at=NOW, newest_success_at=None, error=None))
    second = _with(MODEL, Refusals(newest_failure_at=None, newest_success_at=NOW - 1.0))

    memory = remember(memory, first, now=NOW)
    assert memory.failed_at == {MODEL: NOW}
    memory = remember(memory, second, now=NOW + 60.0)

    assert evaluate(second, memory, now=NOW + 60.0, zone=HELSINKI)[MODEL] == Unknown(
        key=MODEL, why=LEFT
    )


def test_remember_keeps_failed_at_with_no_view_of_the_database() -> None:
    memory = Memory(dead_base={}, failed_at={MODEL: T020310})
    obs = _obs(database=None, database_error="OperationalError: connection refused")

    assert remember(memory, obs, now=NOW) is memory


@pytest.mark.parametrize("key", PROVIDERS)
@pytest.mark.parametrize("failed", [None, T020310])
def test_remember_keeps_no_failure_of_an_error_with_no_mark(key: str, failed: float | None) -> None:
    # The query is wrong (R9b): its failure is no marked failure.
    memory = Memory(dead_base={}, failed_at={} if failed is None else {key: failed})
    unmarked = Refusals(
        newest_failure_at=NOW + 240.0, newest_success_at=None, error="model: the batch runs"
    )

    assert remember(memory, _with(key, unmarked), now=NOW + 300.0) is memory


def test_r9b_an_error_with_no_mark_changes_no_later_result() -> None:
    # 02:10: the query is wrong, and its newest failure is at 02:09. 02:11: a marked failure at
    # 02:00 and a call at 02:08 that worked. The call is newer than each marked failure.
    unmarked = _with(
        MODEL,
        Refusals(
            newest_failure_at=NOW + 240.0, newest_success_at=None, error="model: the batch runs"
        ),
    )
    marked = _with(MODEL, _refusals(newest_failure_at=NOW - 300.0, newest_success_at=NOW + 180.0))

    memory = remember(Memory(dead_base={}), unmarked, now=NOW + 300.0)
    memory = remember(memory, marked, now=NOW + 360.0)

    assert evaluate(marked, memory, now=NOW + 360.0, zone=HELSINKI)[MODEL] == Clear(
        key=MODEL, clause="the Claude API answers again", proof="a call at 02:08 worked"
    )


# --- R6: voyage.refused ---------------------------------------------------------------------


def _voyage(error: str = VOYAGE_401, **fields: Any) -> Refusals:
    return _refusals(**{"error": error, "waiting": (("embed_item", 1),), **fields})


def test_r6_a_new_vector_after_the_failure_gives_a_clear() -> None:
    refusals = Refusals(
        newest_failure_at=T020310, newest_success_at=T020310 + 1200.0, error=VOYAGE_401
    )

    assert _provider(VOYAGE, refusals, now=NOW + 1260.0) == Clear(
        key=VOYAGE, clause="Voyage makes vectors again", proof="a vector at 02:23 was stored"
    )


@pytest.mark.parametrize(
    ("error", "problem", "fix"),
    [
        (VOYAGE_401, "Voyage refuses the key (voyage 401)", VOYAGE_KEY_FIX),
        (
            "embed: voyage 403: a person must fix it: forbidden",
            "Voyage refuses the key (voyage 403)",
            VOYAGE_KEY_FIX,
        ),
        (
            "embed: voyage 404: a person must fix it: not found",
            "Voyage refuses the request (voyage 404)",
            VOYAGE_FIX,
        ),
        ("embed: voyage: a person must fix it", "Voyage refuses the request", VOYAGE_FIX),
        (
            "embed: voyage 403 forbidden_error: a person must fix it",
            "Voyage refuses the key (voyage 403 forbidden_error)",
            VOYAGE_KEY_FIX,
        ),
    ],
)
def test_r6_each_status_gives_its_problem_and_its_fix(error: str, problem: str, fix: str) -> None:
    assert _provider(VOYAGE, _voyage(error)) == Finding(
        key=VOYAGE,
        problem=problem,
        fix=fix,
        details=("1 embed_item job waits. Its next try is at 02:05.",),
        after=(RETRY,),
    )


def test_r6_an_item_saved_without_vectors_gives_the_line_of_the_backfill() -> None:
    refusals = _voyage(waiting=(), gave_up=(("embed_failed", 2),))

    result = _found(_provider(VOYAGE, refusals))

    assert result.details == (EVENT_LINES["embed_failed"][1],)
    assert result.after == (EVENT_LINES["embed_failed"][1],)


def test_r6_only_waiting_jobs_of_the_goal_vectors_give_a_line_about_them() -> None:
    refusals = _voyage(
        "embed goals: voyage 403: a person must fix it: forbidden", waiting=(("score_item", 1),)
    )

    assert _provider(VOYAGE, refusals) == Finding(
        key=VOYAGE,
        problem="Voyage refuses the key (voyage 403)",
        fix=VOYAGE_KEY_FIX,
        details=("1 score_item job waits. Its next try is at 02:05.", GOALS),
        after=(RETRY,),
    )


def test_r6_a_waiting_job_of_another_kind_gives_no_line_about_the_goal_vectors() -> None:
    refusals = _voyage(waiting=(("embed_item", 1), ("score_item", 1)))

    assert _found(_provider(VOYAGE, refusals)).details == (
        "2 jobs wait (embed_item 1, score_item 1). The next try is at 02:05.",
    )


def test_r6_the_claude_api_gets_no_line_about_the_goal_vectors() -> None:
    refusals = _refusals(waiting=(("score_item", 1),))

    assert _found(_provider(MODEL, refusals)).details == (
        "1 score_item job waits. Its next try is at 02:05.",
    )


def test_r6_voyage_that_is_not_in_use_gives_a_clear_of_its_own() -> None:
    assert _provider(VOYAGE, None, failed=T020310) == Clear(
        key=VOYAGE, clause="Voyage is not in use now", proof="UNSHELVE_EMBEDDER is fake"
    )


def test_r6_a_failure_that_left_the_view_with_no_success_after_it_gives_an_unknown() -> None:
    refusals = Refusals(newest_failure_at=None, newest_success_at=T0150)

    assert _provider(VOYAGE, refusals, failed=T020310) == Unknown(key=VOYAGE, why=LEFT)


# --- The longest texts ----------------------------------------------------------------------


def _units(text: str) -> int:
    """The length of ``text`` in UTF-16 code units, as Telegram counts it."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def test_the_longest_texts_of_a_provider_fit_into_one_message() -> None:
    # The longest type of a status that the cut of 200 characters keeps, 7 kinds of 64
    # characters, and each count as large as a bigint.
    error = f"model: 404 {'a' * 160}: a person must fix it"
    big = 2**63 - 1
    refusals = _refusals(
        error=error,
        waiting=tuple((f"{letter * 63}{n}", big) for n, letter in enumerate("bcdefgh")),
        next_try_at=NOW + 86400.0,
        last_try_at=NOW + 2 * 86400.0,
        gave_up=tuple((event, big) for event in EVENT_LINES),
    )
    obs = scrub(_with(MODEL, refusals), Secrets())
    memory = remember(Memory(dead_base={}), obs, now=NOW)

    result = _found(evaluate(obs, memory, now=NOW, zone=HELSINKI)[MODEL])

    assert result.problem.endswith(f"(404 {'a' * 160})")
    assert len(result.details) == 5
    assert _units(needs_a_look(result.problem, result.details, result.fix)) <= MESSAGE_CHARS
    proof = "a call at Wed 25 Nov 02:05 worked"
    text = fine_again(FINE[MODEL], proof, open_for=10.0**9, after=result.after)
    assert _units(text) <= MESSAGE_CHARS


# --- PR1 and the texts of each rule, on generated observations ------------------------------

_JOB_KINDS = tuple(kind.value for kind in JobKind)
_EVENTS = tuple(EVENT_LINES)
# Times near NOW, so that a success and a failure are often equal or 1 s apart, and any time in
# the bound of the state.
_NEAR = st.sampled_from([NOW - 3600.0, NOW - 600.0, NOW - 1.0, NOW, NOW + 1.0])
_IN_BOUND = _NEAR | st.floats(min_value=0.0, max_value=LAST_TIME, exclude_max=True)
_OUT_OF_BOUND = st.sampled_from([-1.0, math.nan, math.inf, -math.inf, LAST_TIME, 1e300])
_TIMES = st.one_of(st.none(), _IN_BOUND, _IN_BOUND, _IN_BOUND, _OUT_OF_BOUND)
_ERRORS = st.one_of(
    st.none(),
    st.sampled_from(
        [
            ERROR_401,
            VOYAGE_401,
            "model: 402 billing_error: a person must fix it: the account has no credit",
            "embed goals: voyage 403: a person must fix it: forbidden",
            "model: the batch runs",
            "model: APIConnectionError",
        ]
    ),
    st.text(max_size=40).map(lambda text: f"{text}: {MARK}"),
    st.text(max_size=300),
)
_KINDS = st.one_of(
    st.sampled_from(_JOB_KINDS),
    st.from_regex(r"[a-z][a-z0-9_]{0,63}", fullmatch=True),
    st.text(max_size=8),
)
_COUNTS = st.one_of(st.integers(1, 3), st.integers(1, 2**63 - 1), st.sampled_from([0, -1, True]))
_REFUSALS = st.builds(
    Refusals,
    newest_failure_at=_TIMES,
    newest_success_at=_TIMES,
    error=_ERRORS,
    waiting=st.lists(st.tuples(_KINDS, _COUNTS), max_size=7).map(tuple),
    next_try_at=_TIMES,
    last_try_at=_TIMES,
    gave_up=st.lists(
        st.tuples(st.sampled_from(_EVENTS) | st.text(max_size=12), _COUNTS), max_size=5
    ).map(tuple),
)


@given(
    key=st.sampled_from(PROVIDERS),
    failed=st.none() | _IN_BOUND,
    checks=st.lists(_REFUSALS, min_size=1, max_size=5),
)
def test_pr1_a_provider_gives_a_clear_only_after_a_success_that_is_newer_than_each_failure(
    key: str, failed: float | None, checks: list[Refusals]
) -> None:
    # The reference model: the failures that a check saw are the failure of the memory and the
    # failure in view of each check so far. The state keeps only a time in its bound, so a
    # failure out of the bound counts only at its own check. An error with no mark is no marked
    # failure: the query is wrong (R9b).
    memory = Memory(dead_base={}, failed_at={} if failed is None else {key: failed})
    seen = [] if failed is None else [failed]
    for refusals in checks:
        obs = _with(key, refusals)
        memory = remember(memory, obs, now=NOW)
        in_view, error = refusals.newest_failure_at, refusals.error
        marked = error is None or MARK in error
        if marked and in_view is not None and 0.0 <= in_view < LAST_TIME:
            seen.append(in_view)

        result = evaluate(obs, memory, now=NOW, zone=HELSINKI)[key]

        if isinstance(result, Clear):
            success = refusals.newest_success_at
            assert seen, "a clear needs a marked failure that a check saw"
            assert success is not None
            assert all(success > failure for failure in seen), (success, seen)
            assert in_view is None or success > in_view


@st.composite
def _after_each_failure(draw: st.DrawFn) -> tuple[float | None, Refusals]:
    """A failure that a check saw, a failure in view or both, and a success after each one. Each
    time is in the bound, and the error has the mark or no text."""
    near = st.sampled_from([NOW - 3600.0, NOW - 1.0, NOW]) | st.floats(0.0, LAST_TIME - 1000.0)
    failed = draw(st.none() | near)
    in_view = draw(st.none() | near)
    failures = [at for at in (failed, in_view) if at is not None]
    if not failures:
        failed = NOW
        failures = [NOW]
    success = max(failures) + draw(st.sampled_from([0.001, 1.0]) | st.floats(0.001, 500.0))
    error = draw(
        st.none()
        | st.sampled_from([ERROR_401, VOYAGE_401])
        | st.text(max_size=20).map(lambda text: f"{MARK}{text}")
    )
    refusals = Refusals(
        newest_failure_at=in_view,
        newest_success_at=success,
        error=error,
        waiting=draw(st.lists(st.tuples(_KINDS, _COUNTS), max_size=3).map(tuple)),
        next_try_at=draw(st.none() | near),
        last_try_at=draw(st.none() | near),
        gave_up=draw(st.lists(st.tuples(st.sampled_from(_EVENTS), _COUNTS), max_size=2).map(tuple)),
    )
    return failed, refusals


@given(key=st.sampled_from(PROVIDERS), case=_after_each_failure())
def test_pr1_a_success_after_each_failure_that_a_check_saw_gives_a_clear(
    key: str, case: tuple[float | None, Refusals]
) -> None:
    failed, refusals = case

    result = _provider(key, refusals, failed=failed)

    assert isinstance(result, Clear), result
    assert result.clause == FINE[key]
    assert result.proof.startswith("a call at " if key == MODEL else "a vector at ")


# A provider that refuses: each time in the bound, a marked error, and a success before the
# failure or none, so that the rule gives a finding with each kind of line.
_FAILING = st.builds(
    Refusals,
    newest_failure_at=_NEAR,
    newest_success_at=st.none() | st.just(NOW - 7200.0),
    error=st.sampled_from([ERROR_401, VOYAGE_401])
    | st.text(max_size=300).map(lambda text: f"{text}: {MARK}"),
    waiting=st.lists(
        st.tuples(
            st.sampled_from(_JOB_KINDS) | st.from_regex(r"[a-z]{64}", fullmatch=True), _COUNTS
        ),
        max_size=7,
    ).map(tuple),
    next_try_at=st.none() | _IN_BOUND,
    last_try_at=st.none() | _IN_BOUND,
    gave_up=st.lists(st.tuples(st.sampled_from(_EVENTS), _COUNTS), max_size=5).map(tuple),
)
_LIVENESS = st.none() | st.builds(
    Liveness,
    mtime=_TIMES,
    started=st.none() | st.integers(),
    stopped=st.none()
    | st.sampled_from([int(NOW - 200.0), int(NOW - 10.0)])
    | st.integers(-10, 2**40),
    chats_ready=st.none() | st.tuples(st.integers(-1, 4), st.integers(-1, 4)),
)
_QUEUES = st.builds(
    Queue,
    ready=st.integers(0, 4) | st.integers(-1, 2**64),
    oldest_ready_at=_TIMES,
    newest_attempt_end_at=_TIMES,
)
_OBSERVATIONS = st.builds(
    Observation,
    worker=_LIVENESS,
    bot=_LIVENESS,
    database=st.none()
    | st.builds(
        DatabaseView,
        queue=_QUEUES,
        dead=st.builds(
            DeadJobs,
            totals=st.dictionaries(st.sampled_from(_JOB_KINDS), st.integers(0, 10**9)).map(
                lambda totals: tuple(sorted(totals.items()))
            ),
            newest_error=st.none() | st.text(max_size=300),
        ),
        model=st.none() | _REFUSALS | _FAILING,
        voyage=st.none() | _REFUSALS | _FAILING,
    ),
    database_error=st.none() | st.text(max_size=300),
    web_ok=st.none() | st.booleans(),
    backup=st.none()
    | st.builds(
        BackupVerdict, ok=st.booleans(), text=st.text(max_size=300), at=_IN_BOUND | _OUT_OF_BOUND
    ),
)


@given(
    obs=_OBSERVATIONS,
    awake=_IN_BOUND,
    failed=st.dictionaries(st.sampled_from(PROVIDERS), _IN_BOUND),
)
def test_each_problem_and_fix_is_one_clause_and_each_text_fits_into_one_message(
    obs: Observation, awake: float, failed: dict[str, float]
) -> None:
    # The spec of m6-7c, section 11, item 3: a problem and a fix have no line break and no
    # final period, because the message adds one. Each "needs a look" and each "fine again" with
    # the lines of the finding fits into one message.
    memory = remember(Memory(awake_since=awake, failed_at=failed), obs, now=NOW)

    results = evaluate(scrub(obs, Secrets()), memory, now=NOW, zone=HELSINKI)

    assert list(results) == [*NOTICES, *ALERTS]
    for key, result in results.items():
        assert result.key == key
        if isinstance(result, Finding):
            for text in (result.problem, result.fix):
                assert text, key
                assert len(text.splitlines()) == 1, (key, text)
                assert not text.endswith("."), (key, text)
            for line in (*result.details, *result.after):
                assert len(line.splitlines()) == 1, (key, line)
            assert _units(needs_a_look(result.problem, result.details, result.fix)) <= MESSAGE_CHARS
            if key in FINE:
                proof = "a vector at Wed 25 Nov 02:05 was stored"
                text = fine_again(FINE[key], proof, open_for=10.0**9, after=result.after)
                assert _units(text) <= MESSAGE_CHARS
        elif isinstance(result, Clear):
            for text in (result.clause, result.proof):
                assert len(text.splitlines()) <= 1, (key, text)
                assert not text.endswith("."), (key, text)
