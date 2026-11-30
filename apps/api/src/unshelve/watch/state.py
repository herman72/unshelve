"""The state of the watcher, in one JSON file (docs/learn/55, part 4).

The watcher must remember some facts from one check to the next, also after a restart: the
alerts and their counters, the notices, the messages that wait for a send, and a few times.
``WatchState`` holds them, and the file holds ``WatchState`` as one JSON object.

- ``save`` writes the file atomically: first a temporary file in the same folder, then fsync,
  then a rename. A rename is one step, so a reader finds the old file or the new file, never a
  part. If the process stops before the rename, the old file stays whole. The mode of the file
  is 0600: it holds error texts (hidden) and times. If ``save`` makes the folder of the file,
  the folder gets 0700, with each umask. A missing parent of that folder gets the mode of
  ``mkdir -p``: 0777 less the umask, plus the rights of the owner to write and to search.
  Before the write, ``save`` checks that ``loads`` gives the same state back from the text:
  ``model_copy`` checks no value, so a state can hold NaN or a time in milliseconds. ``save``
  never raises an ``OSError`` or a ``ValueError``, also for a text that UTF-8 cannot hold (a lone
  surrogate): it logs ``watch.state_not_saved`` and returns False, and the loop tries again at
  the next check.
- ``load`` never raises, also for a path with no name or with a NUL character. A missing file
  gives an empty state and the info line ``watch.state_new``. A file that it cannot use gives
  an empty state, the warning ``watch.state_broken``, and a rename of the file to
  ``<name>.broken``. The warning holds the class of the error, not its text, because the text
  can quote the file. A copy is never replaced: if ``<name>.broken`` is there, the file stays
  in its place, and the next save replaces it. So after an error of the process, such as too
  many open files, the copy keeps the last good state.

Each time is in seconds since 1970 on the clock of ``time.time()``. This is the one module of
the core that reads or writes a file, and the one module that logs (tests/watch/test_pure.py).
The models are frozen: the code makes a new model with ``model_copy(update=...)``, and it never
changes a dict inside a model. Each value in ``model_copy`` must have the type of its field, such
as a tuple and not a list. For a list, ``loads`` gives a tuple back, so ``save`` gives False.
The models are strict: a value of a wrong type is an error, also "2" for a number. A time must
be a finite number: JSON has no NaN and no infinity, so the file would hold null in its place.
A time must also be at least 0 and less than ``LAST_TIME`` (31 Dec 9999 00:00 UTC). With this
bound, ``local_time`` can write each time in each zone, also in UTC+14 and UTC-12. A time in
milliseconds is in the year 58867. Such a time also makes the file broken.
"""

import contextlib
import os
import stat
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from unshelve.watch.limits import LAST_TIME

log = structlog.get_logger()

# A time in seconds since 1970: a finite number, at least 0 and less than LAST_TIME. The bound
# is in each field with a time, also in an optional time and in the values of a dict.
_Time = Annotated[float, Field(ge=0.0, lt=LAST_TIME)]


class Phase(StrEnum):
    PENDING = "pending"
    OPEN = "open"
    CLOSING = "closing"
    CLOSED = "closed"  # "fine again" waits in the outbox


class Kind(StrEnum):
    NEEDS_A_LOOK = "needs_a_look"
    FINE_AGAIN = "fine_again"
    REMINDER = "reminder"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)


class Alert(_Frozen):
    phase: Phase
    seen: int = 0  # findings in a row while PENDING or CLOSED
    clear: int = 0  # clears in a row while CLOSING
    opened_at: _Time | None = None
    delivered_at: _Time | None = None  # "needs a look" was sent or logged
    told: bool = False  # "needs a look" was sent: a person got it
    problem: str = ""
    fix: str = ""
    details: tuple[str, ...] = ()
    after: tuple[str, ...] = ()


class Notice(_Frozen):
    seen: int = 0
    last_at: _Time | None = None  # the delivery time of the last notice
    last_day: str | None = None  # its local date, such as "2026-11-24"


class Memory(_Frozen):
    # The last wake check: the start of the grace.
    awake_since: _Time = 0.0
    # The dead totals, by job kind, that the delivered notices covered.
    dead_base: dict[str, int] | None = None
    # The newest marked failure that a check saw, by key.
    failed_at: dict[str, _Time] = {}


class Message(_Frozen):
    id: int
    kind: Kind
    key: str | None  # None for the reminder
    text: str
    created_at: _Time
    tries: int = 0
    facts: dict[str, int] = {}  # dead.new: the totals that the text covers


class WatchState(_Frozen):
    version: Literal[1] = 1
    audience: str | None = None  # "telegram:<bot id>:<owner id>" or "log"
    last_check_at: _Time | None = None  # the now of the last check
    last_done_at: _Time | None = None  # the end of the last loop body
    last_normal_at: _Time | None = None  # the now of the last check that was not a wake check
    woke_at: _Time | None = None  # the blind verdict counts from it (decide.prepare)
    memory: Memory = Memory()
    alerts: dict[str, Alert] = {}
    notices: dict[str, Notice] = {}
    reminder_at: _Time | None = None  # the delivery time of the last reminder
    outbox: tuple[Message, ...] = ()  # the messages that wait for a send
    next_id: int = 1  # an id is never used again

    @field_validator("version", mode="before")
    @classmethod
    def _whole_number(cls, value: object) -> object:
        # Literal[1] takes true and 1.0 too, because they are equal to 1.
        if type(value) is not int:
            msg = "the version is the whole number 1"
            raise ValueError(msg)
        return value


class BrokenStateError(ValueError):
    """The text is not a state of version 1. The text of this error names the class of the
    cause only: the text of the cause can quote the file."""


def empty() -> WatchState:
    return WatchState()


def dumps(state: WatchState) -> str:
    return state.model_dump_json()


def loads(text: str) -> WatchState:
    """The state in ``text``. Raises ``BrokenStateError`` for a text that is not a state: bad JSON,
    an empty text, a field that the model does not have, a wrong type, a time that is not a
    finite number, a time before 0 or from ``LAST_TIME``, or a version that is not 1."""
    try:
        return WatchState.model_validate_json(text)
    except ValidationError as error:
        msg = f"not a state of the watcher: {type(error).__name__}"
        raise BrokenStateError(msg) from error


def load(path: Path) -> WatchState:
    """The state in the file ``path``, or an empty state. It never raises."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        log.info("watch.state_new", path=str(path))
        return empty()
    except (OSError, ValueError) as error:  # no right to read, a folder, or not UTF-8
        return _broken(path, error)
    try:
        return loads(text)
    except BrokenStateError as error:
        return _broken(path, error.__cause__ or error)


def save(path: Path, state: WatchState) -> bool:
    """Write ``state`` into the file ``path`` atomically. Returns False when the write failed,
    when a text of the state has a character that UTF-8 cannot hold, or when ``loads`` would
    not give ``state`` back from its text. It never raises an ``OSError`` or a ``ValueError``."""
    try:
        _write(path, _text(state))
    # A ValueError: a lone surrogate (PydanticSerializationError), BrokenStateError from _text,
    # or a NUL character in the path.
    except (OSError, ValueError) as error:
        log.warning("watch.state_not_saved", path=str(path), error=type(error).__name__)
        return False
    return True


def _text(state: WatchState) -> str:
    """The text of ``state``. ``model_copy`` checks no value, so a state can hold NaN for a
    time: JSON writes null in its place, and ``load`` would give another state or a broken
    file. A state can also hold a time in milliseconds, and ``loads`` refuses it. So this
    raises ``BrokenStateError`` when ``loads`` does not give ``state`` back."""
    text = dumps(state)
    if loads(text) != state:
        msg = "loads does not give the same state back"
        raise BrokenStateError(msg)
    return text


def _write(path: Path, text: str) -> None:
    _make_folder(path.parent)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(0o600)
        temporary.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


def _make_folder(folder: Path, *, parent: bool = False) -> None:
    """Make ``folder`` and each missing parent of it, as ``mkdir -p`` does. mkdir takes the
    umask off the mode, so the mode is set after mkdir: with the umask 0177, a new folder would
    get 0600, and no file or folder could go into it. The folder of the file gets 0700. A new
    parent gets 0777 less the umask, plus the rights of the owner to write and to search: a
    parent can also hold the folders of other programs."""
    # mkdir gets 0700 too: with 0777 and the umask 0, each user could put a file into the
    # folder before the chmod.
    mode = 0o777 if parent else 0o700
    try:
        try:
            folder.mkdir(mode=mode)
        except FileNotFoundError:
            if folder.parent == folder:
                raise
            _make_folder(folder.parent, parent=True)
            folder.mkdir(mode=mode)
    except FileExistsError:
        return
    if parent:
        folder.chmod(stat.S_IMODE(folder.stat().st_mode) | stat.S_IWUSR | stat.S_IXUSR)
    else:
        folder.chmod(0o700)


def _broken(path: Path, error: BaseException) -> WatchState:
    kept = None
    # A path with no name, such as Path(""), or with a NUL character raises ValueError.
    with contextlib.suppress(OSError, ValueError):
        copy = path.with_name(f"{path.name}.broken")
        if not os.path.lexists(copy):  # a copy is never replaced: it can hold the last good state
            path.replace(copy)
            kept = str(copy)
    log.warning("watch.state_broken", path=str(path), error=type(error).__name__, copy=kept)
    return empty()
