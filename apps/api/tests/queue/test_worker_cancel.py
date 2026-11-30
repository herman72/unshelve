"""A cancel ends the loop of the worker at once, also when the CancelledError is lost on the way.

A library can lose it. SQLAlchemy opens the first connection of an engine in a ``try``, and its
``finally`` rolls back. A cancel in that moment can leave psycopg in a state where the rollback
fails, and the error of the rollback then replaces the CancelledError. The loop sees an
ordinary error, logs it and goes on. A test that cancels the worker and awaits it then waits
forever: CI waited 6 hours (run 46307548143).
"""

import asyncio
import contextlib
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from structlog.testing import capture_logs

from tests.queue.test_worker import make_worker
from unshelve.queue.registry import Registry
from unshelve.queue.worker import Worker

QUICK = timedelta(seconds=0.01)
# Seconds. A worker that took its cancel ends in milliseconds.
LIMIT = 5


async def cancelled_in_time(task: asyncio.Task[None], stop: asyncio.Event) -> bool:
    """Cancel ``task`` and give it ``LIMIT`` seconds to end. True: the cancel ended it.

    ``asyncio.wait`` gives up after the limit, and it does not cancel the task again. A test that
    awaits the task itself has no limit: ``asyncio.wait_for`` too waits until the task ends. A
    task that still runs after the limit gets ``stop``, so that no worker outlives its test.
    """
    task.cancel()
    await asyncio.wait({task}, timeout=LIMIT)
    if task.done():
        return task.cancelled()
    stop.set()
    await asyncio.wait({task}, timeout=LIMIT)
    return False


def idle_worker(monkeypatch: pytest.MonkeyPatch) -> Worker:
    """A worker that never finds a job, and that needs no database."""
    worker = make_worker(async_sessionmaker(), Registry(), poll_interval=QUICK)

    async def no_job() -> bool:
        return False

    async def nothing_to_reap() -> int:
        return 0

    monkeypatch.setattr(worker, "run_one", no_job)
    monkeypatch.setattr(worker, "reap", nothing_to_reap)
    return worker


async def test_a_cancel_that_a_library_turns_into_an_error_ends_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = idle_worker(monkeypatch)
    inside = asyncio.Event()

    async def turns_the_cancel_into_an_error() -> int:
        if inside.is_set():  # only the first round waits for the cancel
            return 0
        inside.set()
        try:
            await asyncio.Event().wait()  # until the cancel comes
        except asyncio.CancelledError:
            # The words of psycopg, when the rollback of SQLAlchemy comes after the cancel.
            msg = "Explicit rollback() forbidden within a Transaction context."
            raise RuntimeError(msg) from None
        return 0

    monkeypatch.setattr(worker, "reap", turns_the_cancel_into_an_error)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run_forever(stop))
    await asyncio.wait_for(inside.wait(), timeout=LIMIT)

    assert await cancelled_in_time(task, stop)


async def test_a_cancel_that_a_round_swallows_ends_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No error reaches the loop: the round ends as if nothing happened. The lease keep-alive of a
    # job does this when the cancel comes while it waits for its heartbeat task.
    worker = idle_worker(monkeypatch)
    inside = asyncio.Event()

    async def swallows_the_cancel() -> bool:
        if inside.is_set():  # only the first round waits for the cancel
            return False
        inside.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        return True

    monkeypatch.setattr(worker, "run_one", swallows_the_cancel)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run_forever(stop))
    await asyncio.wait_for(inside.wait(), timeout=LIMIT)

    assert await cancelled_in_time(task, stop)


async def test_an_error_without_a_cancel_still_keeps_the_worker_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The other side of the check: an error alone is not a cancel. The worker logs it and goes on.
    worker = idle_worker(monkeypatch)
    rounds = 0
    three = asyncio.Event()

    async def fails() -> bool:
        nonlocal rounds
        rounds += 1
        if rounds == 3:
            three.set()
        msg = "the database restarted"
        raise ConnectionError(msg)

    monkeypatch.setattr(worker, "run_one", fails)
    stop = asyncio.Event()
    with capture_logs() as lines:
        task = asyncio.create_task(worker.run_forever(stop))
        await asyncio.wait_for(three.wait(), timeout=LIMIT)
        stop.set()
        await asyncio.wait({task}, timeout=LIMIT)

    assert task.done()
    assert not task.cancelled()
    assert {line["event"] for line in lines} == {"worker.loop_error"}
