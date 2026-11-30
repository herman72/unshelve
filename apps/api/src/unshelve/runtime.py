"""Process lifecycle helpers shared by the long-running commands."""

import asyncio
import signal


def shutdown_event() -> asyncio.Event:
    """An event that is set when the process receives SIGINT or SIGTERM."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    return stop


def raise_if_cancelled() -> None:
    """Raise CancelledError when the current task was cancelled, but the error did not come through.

    A loop that runs until it is stopped catches each Exception, so that one error does not end
    it. A library can turn a cancel into such an error. SQLAlchemy 2.1.4 opens the first
    connection of an engine in a ``try``, and its ``finally`` rolls back. After a cancel in that
    moment, psycopg 3.3.6 refuses the rollback, and its ProgrammingError replaces the
    CancelledError. A ``contextlib.suppress(asyncio.CancelledError)`` loses a cancel too. The loop
    then goes on, and each task that waits for its end waits forever.

    ``Task.cancelling()`` counts the cancels that the task got and did not take back. Each
    ``asyncio.timeout`` takes back its own cancel when it ends. So between two rounds of a loop, a
    count above 0 is a cancel from outside, and the task must end.
    """
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError
