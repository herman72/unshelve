"""The state of the watcher in one JSON file: the format, a round trip, a broken file, and an
atomic write (docs/learn/55, part 4)."""

import codecs
import errno
import json
import math
import os
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import NoneType
from typing import Any, cast, get_args
from zoneinfo import ZoneInfo, available_timezones

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError
from structlog.testing import capture_logs
from structlog.typing import EventDict

from unshelve.watch.format import local_time
from unshelve.watch.limits import LAST_TIME
from unshelve.watch.messages import fine_again
from unshelve.watch.state import (
    Alert,
    BrokenStateError,
    Kind,
    Memory,
    Message,
    Notice,
    Phase,
    WatchState,
    dumps,
    empty,
    load,
    loads,
    save,
)

PROBLEM = "the Claude API refuses the key (401 authentication_error)"
FIX = (
    "put a working ANTHROPIC_API_KEY into .env, run docker compose up -d --wait, "
    "then run docker compose exec worker unshelve llm check"
)
AFTER = "1 item was saved without a card. Open it in the web app, and press Process again."
# Made up for the tests: 40 upper case letters and digits.
SECRET = "MADE0UP0KEY0FOR0THE0WATCH0TESTS0ABCDEFGH"  # noqa: S105 - made up for the tests

# The state of T1 at Tue 09:13:00: the alert is CLOSING (docs/learn/55). The text is the
# example of the file format, as a person reads it.
T1_FILE = """{
  "version": 1,
  "audience": "telegram:111111111:42",
  "last_check_at": 1795504380.0,
  "last_done_at": 1795504380.4,
  "last_normal_at": 1795504380.0,
  "woke_at": 1795449600.0,
  "memory": {
    "awake_since": 1795449600.0,
    "dead_base": {"enrich_item": 1, "publish_feed": 2},
    "failed_at": {"model.refused": 1795484710.0}
  },
  "alerts": {
    "model.refused": {
      "phase": "closing", "seen": 0, "clear": 1,
      "opened_at": 1795478700.0, "delivered_at": 1795478700.0, "told": true,
      "problem": "the Claude API refuses the key (401 authentication_error)",
      "fix": "put a working ANTHROPIC_API_KEY into .env, run docker compose up -d --wait, then run docker compose exec worker unshelve llm check",
      "details": ["1 item was saved without a card. Open it in the web app, and press Process again."],
      "after": ["1 item was saved without a card. Open it in the web app, and press Process again."]
    }
  },
  "notices": {"budget.used": {"seen": 0, "last_at": null, "last_day": null},
              "dead.new": {"seen": 0, "last_at": null, "last_day": null}},
  "reminder_at": null,
  "outbox": [],
  "next_id": 2
}"""  # noqa: E501 - the example as it is
T1 = WatchState(
    audience="telegram:111111111:42",
    last_check_at=1795504380.0,
    last_done_at=1795504380.4,
    last_normal_at=1795504380.0,
    woke_at=1795449600.0,
    memory=Memory(
        awake_since=1795449600.0,
        dead_base={"enrich_item": 1, "publish_feed": 2},
        failed_at={"model.refused": 1795484710.0},
    ),
    alerts={
        "model.refused": Alert(
            phase=Phase.CLOSING,
            clear=1,
            opened_at=1795478700.0,
            delivered_at=1795478700.0,
            told=True,
            problem=PROBLEM,
            fix=FIX,
            details=(AFTER,),
            after=(AFTER,),
        )
    },
    notices={"budget.used": Notice(), "dead.new": Notice()},
    next_id=2,
)
# The "fine again" of T1 that waits at 09:14:00.
T1_MESSAGE = (
    '{"id": 2, "kind": "fine_again", "key": "model.refused", '
    '"text": "Unshelve is fine again: the Claude API answers again (a call at 09:12 worked). '
    "The alert was open for 7 h 9 min.\\n1 item was saved without a card. Open it in the web "
    'app, and press Process again.", "created_at": 1795504440.0, "tries": 0, "facts": {}}'
)

# A state in which each field has a value that is not its default. Only version has one value.
FULL = WatchState(
    audience="log",
    last_check_at=1795504440.0,
    last_done_at=1795504440.25,
    last_normal_at=1795504380.0,
    woke_at=1795496420.0,
    memory=Memory(
        awake_since=1795496420.0,
        dead_base={"publish_feed": 2},
        failed_at={"model.refused": 1795484710.0, "voyage.refused": 1795480000.5},
    ),
    alerts={
        "model.refused": Alert(
            phase=Phase.CLOSED,
            seen=1,
            clear=2,
            opened_at=1795478700.0,
            delivered_at=1795478701.5,
            told=True,
            problem=PROBLEM,
            fix=FIX,
            details=("1 enrich_item job waits.", "Its next try is at 02:05."),
            after=(AFTER,),
        )
    },
    notices={"budget.used": Notice(seen=1, last_at=1795477020.0, last_day="2026-11-24")},
    reminder_at=1795478700.0,
    outbox=(
        Message(
            id=2,
            kind=Kind.FINE_AGAIN,
            key="model.refused",
            text="Unshelve is fine again: …",
            created_at=1795504440.0,
            tries=3,
            facts={"publish_feed": 5},
        ),
        Message(
            id=3,
            kind=Kind.REMINDER,
            key=None,
            text="Unshelve reminder: …",
            created_at=1795504440.0,
            tries=1,
            facts={"enrich_item": 1},
        ),
    ),
    next_id=4,
)
EMPTY_FILE = (
    '{"version":1,"audience":null,"last_check_at":null,"last_done_at":null,'
    '"last_normal_at":null,"woke_at":null,'
    '"memory":{"awake_since":0.0,"dead_base":null,"failed_at":{}},'
    '"alerts":{},"notices":{},"reminder_at":null,"outbox":[],"next_id":1}'
)
MODELS: tuple[type[BaseModel], ...] = (WatchState, Memory, Alert, Notice, Message)

type Lines = list[EventDict]


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "state.json"


@pytest.fixture
def lines() -> Iterator[Lines]:
    """The lines that the module writes to the log during the test."""
    with capture_logs() as captured:
        yield captured


def _names(folder: Path) -> list[str]:
    return sorted(entry.name for entry in folder.iterdir())


def _mode(file: Path) -> int:
    return stat.S_IMODE(file.stat().st_mode)


def _kinds(text: str) -> dict[str, str]:
    """The type of each number and each true or false in a JSON text, by its path:
    {"next_id": "int", "alerts/web.down/told": "bool"}. In Python, 1 == 1.0 and 1 == True, so a
    comparison of the values cannot see a count that the file writes as 1.0."""
    found: dict[str, str] = {}

    def walk(value: object, where: str) -> None:
        if isinstance(value, dict):
            for key, child in cast("dict[str, object]", value).items():
                walk(child, f"{where}/{key}" if where else key)
        elif isinstance(value, list):
            for at, child in enumerate(cast("list[object]", value)):
                walk(child, f"{where}/{at}")
        elif isinstance(value, bool | int | float):
            found[where] = type(value).__name__

    walk(json.loads(text), "")
    return found


# --- The format of the file --------------------------------------------------------------


def test_the_example_of_t1_is_a_state() -> None:
    assert loads(T1_FILE) == T1


def test_the_state_of_t1_goes_through_the_file_unchanged() -> None:
    # The same fields and values as the example, and each type stays.
    text = dumps(T1)

    assert loads(text) == T1
    assert json.loads(text) == json.loads(T1_FILE)
    assert _kinds(text) == _kinds(T1_FILE)
    assert isinstance(loads(text).alerts["model.refused"].phase, Phase)
    assert isinstance(loads(text).alerts["model.refused"].details, tuple)
    assert isinstance(loads(text).alerts["model.refused"].after, tuple)


def test_the_counts_of_t1_are_whole_numbers_and_the_times_are_floats() -> None:
    assert _kinds(T1_FILE) == {
        "version": "int",
        "last_check_at": "float",
        "last_done_at": "float",
        "last_normal_at": "float",
        "woke_at": "float",
        "memory/awake_since": "float",
        "memory/dead_base/enrich_item": "int",
        "memory/dead_base/publish_feed": "int",
        "memory/failed_at/model.refused": "float",
        "alerts/model.refused/seen": "int",
        "alerts/model.refused/clear": "int",
        "alerts/model.refused/opened_at": "float",
        "alerts/model.refused/delivered_at": "float",
        "alerts/model.refused/told": "bool",
        "notices/budget.used/seen": "int",
        "notices/dead.new/seen": "int",
        "next_id": "int",
    }


def test_the_message_of_t1_that_waits_is_a_message() -> None:
    message = Message.model_validate_json(T1_MESSAGE)
    text = fine_again(
        "the Claude API answers again",
        "a call at 09:12 worked",
        open_for=1795504440.0 - 1795478700.0,
        after=[AFTER],
    )

    assert message == Message(
        id=2, kind=Kind.FINE_AGAIN, key="model.refused", text=text, created_at=1795504440.0
    )
    assert Message.model_validate_json(message.model_dump_json()) == message
    assert _kinds(message.model_dump_json()) == _kinds(T1_MESSAGE)
    assert _kinds(T1_MESSAGE) == {"id": "int", "created_at": "float", "tries": "int"}


def _children(value: object) -> list[BaseModel]:
    """The models in a field: the model itself, or each model in a dict or a tuple."""
    if isinstance(value, BaseModel):
        return [value]
    items: Iterable[object] = ()
    if isinstance(value, dict):
        items = cast("dict[object, object]", value).values()
    elif isinstance(value, tuple):
        items = cast("tuple[object, ...]", value)
    return [item for item in items if isinstance(item, BaseModel)]


def _same_as_default(model: BaseModel, where: str) -> list[str]:
    """Each field of ``model``, and of each model in it, whose value is its default."""
    same: list[str] = []
    for name, field in type(model).model_fields.items():
        value = getattr(model, name)
        default = None if field.is_required() else field.get_default(call_default_factory=True)
        if name != "version" and not field.is_required() and value == default:
            same.append(f"{where}.{name}")
        for at, child in enumerate(_children(value)):
            same += _same_as_default(child, f"{where}.{name}[{at}]")
    return same


def test_each_field_goes_through_the_file_with_a_value_that_is_not_its_default() -> None:
    loaded = loads(dumps(FULL))

    assert _same_as_default(FULL, "state") == []
    assert loaded == FULL
    assert loaded.alerts["model.refused"].phase is Phase.CLOSED
    assert [message.kind for message in loaded.outbox] == [Kind.FINE_AGAIN, Kind.REMINDER]
    assert loaded.outbox[1].key is None
    assert isinstance(loaded.outbox, tuple)
    assert isinstance(loaded.alerts["model.refused"].after, tuple)


def test_each_count_in_the_file_is_a_whole_number_and_each_time_a_float() -> None:
    assert _kinds(dumps(FULL)) == {
        "version": "int",
        "last_check_at": "float",
        "last_done_at": "float",
        "last_normal_at": "float",
        "woke_at": "float",
        "memory/awake_since": "float",
        "memory/dead_base/publish_feed": "int",
        "memory/failed_at/model.refused": "float",
        "memory/failed_at/voyage.refused": "float",
        "alerts/model.refused/seen": "int",
        "alerts/model.refused/clear": "int",
        "alerts/model.refused/opened_at": "float",
        "alerts/model.refused/delivered_at": "float",
        "alerts/model.refused/told": "bool",
        "notices/budget.used/seen": "int",
        "notices/budget.used/last_at": "float",
        "reminder_at": "float",
        "outbox/0/id": "int",
        "outbox/0/created_at": "float",
        "outbox/0/tries": "int",
        "outbox/0/facts/publish_feed": "int",
        "outbox/1/id": "int",
        "outbox/1/created_at": "float",
        "outbox/1/tries": "int",
        "outbox/1/facts/enrich_item": "int",
        "next_id": "int",
    }


@pytest.mark.parametrize("phase", list(Phase))
def test_each_phase_goes_through_the_file(phase: Phase) -> None:
    state = WatchState(alerts={"web.down": Alert(phase=phase)})

    assert json.loads(dumps(state))["alerts"]["web.down"]["phase"] == phase.value
    assert loads(dumps(state)).alerts["web.down"].phase is phase


@pytest.mark.parametrize("kind", list(Kind))
def test_each_kind_goes_through_the_file(kind: Kind) -> None:
    message = Message(id=1, kind=kind, key=None, text="t", created_at=0.0)
    state = WatchState(outbox=(message,))

    assert json.loads(dumps(state))["outbox"][0]["kind"] == kind.value
    assert loads(dumps(state)).outbox[0].kind is kind


def test_the_phases_and_the_three_kinds_of_a_message() -> None:
    assert [phase.value for phase in Phase] == ["pending", "open", "closing", "closed"]
    assert [kind.value for kind in Kind] == ["needs_a_look", "fine_again", "reminder"]


def test_a_phase_and_a_kind_are_their_texts() -> None:
    # StrEnum: an f-string and a line of the log show "open", not "Phase.OPEN".
    assert [f"{phase}" for phase in Phase] == ["pending", "open", "closing", "closed"]
    assert [f"{kind}" for kind in Kind] == ["needs_a_look", "fine_again", "reminder"]
    assert Phase.CLOSING == "closing"
    assert Kind.REMINDER == "reminder"


def _defaults(model: type[BaseModel]) -> dict[str, object]:
    return {
        name: field.get_default(call_default_factory=True)
        for name, field in model.model_fields.items()
        if not field.is_required()
    }


def _required(model: type[BaseModel]) -> list[str]:
    return [name for name, field in model.model_fields.items() if field.is_required()]


def test_the_default_of_each_field() -> None:
    assert _defaults(WatchState) == {
        "version": 1,
        "audience": None,
        "last_check_at": None,
        "last_done_at": None,
        "last_normal_at": None,
        "woke_at": None,
        "memory": Memory(),
        "alerts": {},
        "notices": {},
        "reminder_at": None,
        "outbox": (),
        "next_id": 1,
    }
    assert _defaults(Memory) == {"awake_since": 0.0, "dead_base": None, "failed_at": {}}
    assert _defaults(Alert) == {
        "seen": 0,
        "clear": 0,
        "opened_at": None,
        "delivered_at": None,
        "told": False,
        "problem": "",
        "fix": "",
        "details": (),
        "after": (),
    }
    assert _defaults(Notice) == {"seen": 0, "last_at": None, "last_day": None}
    assert _defaults(Message) == {"tries": 0, "facts": {}}


def test_the_type_of_each_default_that_is_not_none() -> None:
    # 0 == 0.0 and 1 == True in Python, so the test of the defaults cannot see a default of
    # another type, such as the whole number 0 for a time.
    assert {
        f"{model.__name__}.{name}": type(value).__name__
        for model in MODELS
        for name, value in _defaults(model).items()
        if value is not None
    } == {
        "WatchState.version": "int",
        "WatchState.memory": "Memory",
        "WatchState.alerts": "dict",
        "WatchState.notices": "dict",
        "WatchState.outbox": "tuple",
        "WatchState.next_id": "int",
        "Memory.awake_since": "float",
        "Memory.failed_at": "dict",
        "Alert.seen": "int",
        "Alert.clear": "int",
        "Alert.told": "bool",
        "Alert.problem": "str",
        "Alert.fix": "str",
        "Alert.details": "tuple",
        "Alert.after": "tuple",
        "Notice.seen": "int",
        "Message.tries": "int",
        "Message.facts": "dict",
    }


def test_the_fields_that_have_no_default() -> None:
    assert {model.__name__: _required(model) for model in MODELS} == {
        "WatchState": [],
        "Memory": [],
        "Alert": ["phase"],
        "Notice": [],
        "Message": ["id", "kind", "key", "text", "created_at"],
    }


def test_the_fields_that_may_be_null() -> None:
    # The models are strict, so null in each other field makes the file broken. A later part
    # computes with such a field, such as now - created_at or next_id + 1.
    assert {
        f"{model.__name__}.{name}"
        for model in MODELS
        for name, field in model.model_fields.items()
        if NoneType in get_args(field.annotation)
    } == {
        "WatchState.audience",
        "WatchState.last_check_at",
        "WatchState.last_done_at",
        "WatchState.last_normal_at",
        "WatchState.woke_at",
        "WatchState.reminder_at",
        "Memory.dead_base",
        "Alert.opened_at",
        "Alert.delivered_at",
        "Notice.last_at",
        "Notice.last_day",
        "Message.key",
    }


def test_the_fields_keep_their_order_in_the_file() -> None:
    assert {model.__name__: list(model.model_fields) for model in MODELS} == {
        "WatchState": [
            "version",
            "audience",
            "last_check_at",
            "last_done_at",
            "last_normal_at",
            "woke_at",
            "memory",
            "alerts",
            "notices",
            "reminder_at",
            "outbox",
            "next_id",
        ],
        "Memory": ["awake_since", "dead_base", "failed_at"],
        "Alert": [
            "phase",
            "seen",
            "clear",
            "opened_at",
            "delivered_at",
            "told",
            "problem",
            "fix",
            "details",
            "after",
        ],
        "Notice": ["seen", "last_at", "last_day"],
        "Message": ["id", "kind", "key", "text", "created_at", "tries", "facts"],
    }


def test_an_empty_state_is_one_line_of_json_with_each_default() -> None:
    assert empty() == WatchState()
    assert dumps(empty()) == EMPTY_FILE
    assert loads("{}") == empty()


def test_two_states_share_no_dict() -> None:
    # A default dict is a new dict for each state.
    one, two = WatchState(), WatchState()

    assert one.alerts is not two.alerts
    assert one.memory.failed_at is not two.memory.failed_at


@pytest.mark.parametrize("model", MODELS)
def test_each_model_is_frozen_and_refuses_a_field_that_it_does_not_have(
    model: type[BaseModel],
) -> None:
    assert model.model_config.get("frozen") is True
    assert model.model_config.get("extra") == "forbid"


def test_a_field_of_a_state_cannot_change() -> None:
    state = empty()

    with pytest.raises(ValidationError, match="frozen"):
        state.next_id = 5  # pyright: ignore[reportAttributeAccessIssue]


@pytest.mark.parametrize("model", MODELS)
def test_each_model_is_strict_and_takes_only_finite_numbers(model: type[BaseModel]) -> None:
    assert model.model_config.get("strict") is True
    assert model.model_config.get("allow_inf_nan") is False


# A model with each time in it. A time is a finite number from 0 to just below LAST_TIME. JSON
# has no value for NaN or infinity, so the file would hold null in its place. local_time cannot
# write each later time in each zone.
WITH_A_TIME: dict[str, Callable[[float], BaseModel]] = {
    "WatchState.last_check_at": lambda at: WatchState(last_check_at=at),
    "WatchState.last_done_at": lambda at: WatchState(last_done_at=at),
    "WatchState.last_normal_at": lambda at: WatchState(last_normal_at=at),
    "WatchState.woke_at": lambda at: WatchState(woke_at=at),
    "WatchState.reminder_at": lambda at: WatchState(reminder_at=at),
    "Memory.awake_since": lambda at: Memory(awake_since=at),
    "Memory.failed_at": lambda at: Memory(failed_at={"model.refused": at}),
    "Alert.opened_at": lambda at: Alert(phase=Phase.OPEN, opened_at=at),
    "Alert.delivered_at": lambda at: Alert(phase=Phase.OPEN, delivered_at=at),
    "Notice.last_at": lambda at: Notice(last_at=at),
    "Message.created_at": lambda at: Message(
        id=1, kind=Kind.REMINDER, key=None, text="t", created_at=at
    ),
}
# The same times in the text of a state, as the file holds them.
IN_A_TEXT: dict[str, Callable[[float], dict[str, Any]]] = {
    "WatchState.last_check_at": lambda at: {"last_check_at": at},
    "WatchState.last_done_at": lambda at: {"last_done_at": at},
    "WatchState.last_normal_at": lambda at: {"last_normal_at": at},
    "WatchState.woke_at": lambda at: {"woke_at": at},
    "WatchState.reminder_at": lambda at: {"reminder_at": at},
    "Memory.awake_since": lambda at: {"memory": {"awake_since": at}},
    "Memory.failed_at": lambda at: {"memory": {"failed_at": {"model.refused": at}}},
    "Alert.opened_at": lambda at: {"alerts": {"web.down": {"phase": "open", "opened_at": at}}},
    "Alert.delivered_at": lambda at: {
        "alerts": {"web.down": {"phase": "open", "delivered_at": at}}
    },
    "Notice.last_at": lambda at: {"notices": {"dead.new": {"last_at": at}}},
    "Message.created_at": lambda at: {
        "outbox": [{"id": 1, "kind": "reminder", "key": None, "text": "t", "created_at": at}]
    },
}
# The largest time that a state can hold.
LAST_BELOW = math.nextafter(LAST_TIME, 0)
EDGES = [
    pytest.param(0.0, id="0"),
    pytest.param(LAST_BELOW, id="the largest float below LAST_TIME"),
]
OUTSIDE = [
    pytest.param(math.nextafter(0.0, -1), id="the largest float below 0"),
    pytest.param(-1.5e308, id="-1.5e308"),
    pytest.param(LAST_TIME, id="LAST_TIME"),
    pytest.param(1795504440000.0, id="a time in milliseconds: the year 58867"),
    pytest.param(1e300, id="1e300"),
]


def test_the_list_holds_each_field_with_a_time() -> None:
    times = {
        f"{model.__name__}.{name}"
        for model in MODELS
        for name, field in model.model_fields.items()
        if "float" in str(field.annotation)
    }

    assert times == set(WITH_A_TIME) == set(IN_A_TEXT)


def test_the_last_time_is_31_dec_9999_at_00_00_in_utc() -> None:
    # The largest time below it is 31 Dec 9999 13:59 in UTC+14. datetime stops at the year 9999.
    assert datetime.fromtimestamp(LAST_TIME, UTC) == datetime(9999, 12, 31, tzinfo=UTC)


@pytest.mark.parametrize("at", [math.inf, -math.inf, math.nan], ids=["inf", "-inf", "nan"])
@pytest.mark.parametrize("field", list(WITH_A_TIME))
def test_a_time_that_is_not_a_finite_number_is_refused(field: str, at: float) -> None:
    with pytest.raises(ValidationError, match="finite"):
        WITH_A_TIME[field](at)


@pytest.mark.parametrize("at", OUTSIDE)
@pytest.mark.parametrize("field", list(WITH_A_TIME))
def test_a_time_before_0_or_from_last_time_is_refused(field: str, at: float) -> None:
    # A time in milliseconds is in the year 58867: local_time would raise at each reminder.
    with pytest.raises(ValidationError, match=r"greater than or equal to 0|less than 253402214400"):
        WITH_A_TIME[field](at)


@pytest.mark.parametrize("at", EDGES)
@pytest.mark.parametrize("field", list(WITH_A_TIME))
def test_a_time_at_each_edge_of_the_bound_goes_through_the_file(field: str, at: float) -> None:
    model = WITH_A_TIME[field](at)

    assert type(model).model_validate_json(model.model_dump_json()) == model


def _holds(whole: object, part: object) -> bool:
    """True if each key and each value of ``part`` is in ``whole``, at the same place."""
    if isinstance(part, dict):
        if not isinstance(whole, dict):
            return False
        found = cast("dict[str, object]", whole)
        return all(
            key in found and _holds(found[key], value)
            for key, value in cast("dict[str, object]", part).items()
        )
    if isinstance(part, list):
        if not isinstance(whole, list):
            return False
        found, items = cast("list[object]", whole), cast("list[object]", part)
        return len(found) == len(items) and all(map(_holds, found, items))
    return type(whole) is type(part) and whole == part


@pytest.mark.parametrize("at", EDGES)
@pytest.mark.parametrize("field", list(IN_A_TEXT))
def test_a_text_with_a_time_at_each_edge_of_the_bound_is_a_state(field: str, at: float) -> None:
    text = json.dumps(IN_A_TEXT[field](at))

    assert _holds(json.loads(dumps(loads(text))), IN_A_TEXT[field](at))


@pytest.mark.parametrize("at", OUTSIDE)
@pytest.mark.parametrize("field", list(IN_A_TEXT))
def test_a_text_with_a_time_before_0_or_from_last_time_raises_broken_state(
    field: str, at: float
) -> None:
    with pytest.raises(BrokenStateError) as caught:
        loads(json.dumps(IN_A_TEXT[field](at)))

    assert isinstance(caught.value.__cause__, ValidationError)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("", id="an empty text"),
        pytest.param("{", id="half an object"),
        pytest.param("not json", id="no JSON"),
        pytest.param("[]", id="a list"),
        pytest.param("null", id="null"),
        pytest.param('"state"', id="a string"),
        pytest.param("[" * 100_000, id="a deep list"),
        pytest.param("﻿{}", id="a byte order mark"),
        pytest.param('{"version": 2}', id="version 2"),
        pytest.param('{"version": 1, "muted": true}', id="a field that the state does not have"),
        pytest.param('{"memory": {"starts": {}}}', id="a field that the memory does not have"),
        pytest.param(
            '{"alerts": {"web.down": {"phase": "open", "muted": true}}}',
            id="a field that an alert does not have",
        ),
        pytest.param('{"alerts": {"web.down": {}}}', id="an alert with no phase"),
        pytest.param('{"alerts": {"web.down": {"phase": "gone"}}}', id="a phase that is unknown"),
        pytest.param(
            '{"outbox": [{"id": 1, "kind": "digest", "key": null, "text": "", "created_at": 0}]}',
            id="a kind that is unknown",
        ),
        pytest.param('{"outbox": [{"id": 1}]}', id="a message with no kind"),
        pytest.param('{"next_id": "two"}', id="a wrong type"),
        pytest.param('{"outbox": {}}', id="an outbox that is not a list"),
        pytest.param('{"next_id": null}', id="null for the next id"),
        pytest.param('{"alerts": {"web.down": {"phase": null}}}', id="null for a phase"),
        pytest.param(
            '{"outbox": [{"id": 1, "kind": "reminder", "key": null, "text": "",'
            ' "created_at": null}]}',
            id="null for the time of a message",
        ),
        # The models are strict: a value of a wrong type is not changed into the right type.
        pytest.param('{"next_id": "2"}', id="a number in a string"),
        pytest.param('{"next_id": 2.0}', id="a whole number with a point"),
        pytest.param('{"next_id": true}', id="true for a number"),
        pytest.param('{"version": true}', id="true for the version"),
        pytest.param('{"version": 1.0}', id="the version with a point"),
        pytest.param('{"last_check_at": "1e9"}', id="a time in a string"),
        pytest.param('{"alerts": {"web.down": {"phase": "OPEN"}}}', id="a phase in capitals"),
        pytest.param(
            '{"alerts": {"web.down": {"phase": "open", "told": "yes"}}}', id="yes for true"
        ),
        pytest.param('{"alerts": {"web.down": {"phase": "open", "told": 1}}}', id="1 for true"),
        pytest.param(
            '{"alerts": {"web.down": {"phase": "open", "seen": "3"}}}', id="a count in a string"
        ),
        pytest.param('{"memory": {"dead_base": {"enrich_item": 1.5}}}', id="a part of a job"),
        # JSON has no NaN and no infinity, but the parser reads these words, and 1e400.
        pytest.param('{"last_check_at": Infinity}', id="infinity"),
        pytest.param('{"memory": {"awake_since": NaN}}', id="NaN"),
        pytest.param('{"woke_at": 1e400}', id="a number too large for a float"),
    ],
)
def test_a_text_that_is_not_a_state_raises_broken_state(text: str) -> None:
    with pytest.raises(BrokenStateError) as caught:
        loads(text)

    assert isinstance(caught.value, ValueError)
    assert isinstance(caught.value.__cause__, ValidationError)


def test_the_text_of_broken_state_does_not_quote_the_file() -> None:
    with pytest.raises(BrokenStateError) as caught:
        loads(f'{{"audience": 5, "note": "{SECRET}"}}')

    assert str(caught.value) == "not a state of the watcher: ValidationError"


# --- load --------------------------------------------------------------------------------


def test_a_missing_file_gives_an_empty_state_and_one_info_line(path: Path, lines: Lines) -> None:
    assert load(path) == empty()
    assert lines == [{"event": "watch.state_new", "log_level": "info", "path": str(path)}]
    assert _names(path.parent) == []


def test_a_good_file_gives_its_state_and_no_line(path: Path, lines: Lines) -> None:
    path.write_text(T1_FILE, encoding="utf-8")

    assert load(path) == T1
    assert lines == []
    assert _names(path.parent) == ["state.json"]


@pytest.mark.parametrize(
    ("content", "error"),
    [
        pytest.param(b"", "ValidationError", id="an empty file"),
        pytest.param(b"{", "ValidationError", id="half an object"),
        pytest.param(b'{"version": 2}', "ValidationError", id="version 2"),
        pytest.param(b'{"version": 1, "muted": true}', "ValidationError", id="an extra field"),
        pytest.param(b'{"next_id": "two"}', "ValidationError", id="a wrong type"),
        pytest.param(b'{"next_id": "2"}', "ValidationError", id="a number in a string"),
        pytest.param(b'{"last_check_at": Infinity}', "ValidationError", id="infinity"),
        pytest.param(
            b'{"last_check_at": 1795504440000.0}', "ValidationError", id="a time in milliseconds"
        ),
        pytest.param(b"\xff\xfe{}", "UnicodeDecodeError", id="not UTF-8"),
        # loads refuses the text "\ufeff{}", and load reads the file as loads reads a text.
        pytest.param(b"\xef\xbb\xbf{}", "ValidationError", id="a byte order mark"),
    ],
)
def test_a_broken_file_gives_an_empty_state_a_copy_and_one_warning(
    path: Path, lines: Lines, content: bytes, error: str
) -> None:
    path.write_bytes(content)
    copy = path.with_name("state.json.broken")

    assert load(path) == empty()
    assert _names(path.parent) == ["state.json.broken"]
    assert copy.read_bytes() == content
    assert lines == [
        {
            "event": "watch.state_broken",
            "log_level": "warning",
            "path": str(path),
            "error": error,
            "copy": str(copy),
        }
    ]


def test_the_warning_names_the_class_of_the_error_and_not_its_text(
    path: Path, lines: Lines
) -> None:
    path.write_text(f'{{"audience": 5, "note": "{SECRET}"}}', encoding="utf-8")

    load(path)

    assert [line["error"] for line in lines] == ["ValidationError"]
    assert SECRET not in repr(lines)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads each file")
def test_a_file_that_cannot_be_read_gives_an_empty_state_and_a_copy(
    path: Path, lines: Lines
) -> None:
    path.write_text(dumps(FULL), encoding="utf-8")
    path.chmod(0)

    assert load(path) == empty()
    assert _names(path.parent) == ["state.json.broken"]
    assert [(line["event"], line["error"]) for line in lines] == [
        ("watch.state_broken", "PermissionError")
    ]


def test_a_folder_in_the_place_of_the_file_gives_an_empty_state(path: Path, lines: Lines) -> None:
    path.mkdir()

    assert load(path) == empty()
    assert _names(path.parent) == ["state.json.broken"]
    assert [(line["event"], line["error"]) for line in lines] == [
        ("watch.state_broken", "IsADirectoryError")
    ]


def test_a_path_under_a_file_gives_an_empty_state_and_one_warning(
    tmp_path: Path, lines: Lines
) -> None:
    # The file is not missing: its folder is a file. So this is not a first start.
    (tmp_path / "var").write_text("a file, not a folder", encoding="utf-8")

    assert load(tmp_path / "var" / "state.json") == empty()
    assert [(line["event"], line["log_level"], line["error"], line["copy"]) for line in lines] == [
        ("watch.state_broken", "warning", "NotADirectoryError", None)
    ]
    assert _names(tmp_path) == ["var"]


@pytest.mark.parametrize(
    ("name", "error"),
    [
        pytest.param("", "IsADirectoryError", id="no name: the folder ."),
        pytest.param("/", "IsADirectoryError", id="no name: the folder /"),
        pytest.param("a\0b.json", "ValueError", id="a NUL character"),
    ],
)
def test_a_path_with_no_name_or_a_nul_character_gives_an_empty_state_and_one_warning(
    tmp_path: Path, lines: Lines, name: str, error: str
) -> None:
    # Such a path has no name for a copy, or the system refuses it with a ValueError.
    path = tmp_path / name if "\0" in name else Path(name)

    assert load(path) == empty()
    assert [(line["event"], line["error"], line["copy"]) for line in lines] == [
        ("watch.state_broken", error, None)
    ]
    assert _names(tmp_path) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into each folder")
def test_a_broken_file_that_cannot_be_renamed_still_gives_an_empty_state(
    path: Path, lines: Lines
) -> None:
    path.write_text("{", encoding="utf-8")
    path.parent.chmod(0o500)
    try:
        state = load(path)
    finally:
        path.parent.chmod(0o700)

    assert state == empty()
    assert _names(path.parent) == ["state.json"]
    assert lines == [
        {
            "event": "watch.state_broken",
            "log_level": "warning",
            "path": str(path),
            "error": "ValidationError",
            "copy": None,
        }
    ]


def test_a_new_broken_file_keeps_the_old_copy(path: Path, lines: Lines) -> None:
    # A copy is never replaced. The new broken file stays in its place, and the next save
    # replaces it.
    copy = path.with_name("state.json.broken")
    path.write_text("{", encoding="utf-8")
    load(path)
    path.write_text("[", encoding="utf-8")

    assert load(path) == empty()
    assert copy.read_text(encoding="utf-8") == "{"
    assert path.read_text(encoding="utf-8") == "["
    assert [(line["event"], line["copy"]) for line in lines] == [
        ("watch.state_broken", str(copy)),
        ("watch.state_broken", None),
    ]
    assert save(path, T1) is True
    assert load(path) == T1


def test_a_link_with_the_name_of_the_copy_is_never_replaced(path: Path, lines: Lines) -> None:
    # Each name in the folder counts, also a symbolic link to a file that is not there.
    copy = path.with_name("state.json.broken")
    copy.symlink_to(path.with_name("gone"))
    path.write_text("{", encoding="utf-8")

    assert load(path) == empty()
    assert copy.is_symlink()
    assert path.read_text(encoding="utf-8") == "{"
    assert [(line["event"], line["copy"]) for line in lines] == [("watch.state_broken", None)]


def test_a_read_error_of_the_process_twice_keeps_the_good_state_in_the_copy(
    path: Path, lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Too many open files: the error comes from the process, not from the file. load moves the
    # good file aside, and the loop then saves a new state. A second such error must not put
    # the new state in the place of the good one.
    def too_many_open_files(*_: object, **__: object) -> str:
        raise OSError(errno.EMFILE, "Too many open files")

    copy = path.with_name("state.json.broken")
    save(path, FULL)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", too_many_open_files)
        assert load(path) == empty()
    save(path, empty())
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", too_many_open_files)
        assert load(path) == empty()

    assert loads(copy.read_text(encoding="utf-8")) == FULL
    assert [(line["error"], line["copy"]) for line in lines] == [
        ("OSError", str(copy)),
        ("OSError", None),
    ]


@given(st.binary())
def test_load_of_any_bytes_never_raises(content: bytes) -> None:
    with tempfile.TemporaryDirectory() as folder, capture_logs():
        path = Path(folder) / "state.json"
        path.write_bytes(content)

        assert isinstance(load(path), WatchState)


@given(st.text())
def test_loads_of_any_text_gives_a_state_or_raises_broken_state(text: str) -> None:
    try:
        state = loads(text)
    except BrokenStateError:
        return
    assert isinstance(state, WatchState)


# --- save --------------------------------------------------------------------------------


def test_save_writes_the_state_and_load_reads_it_back(path: Path, lines: Lines) -> None:
    assert save(path, FULL) is True

    assert path.read_text(encoding="utf-8") == dumps(FULL)
    assert load(path) == FULL
    assert _names(path.parent) == ["state.json"]
    assert lines == []


def test_save_replaces_the_old_state(path: Path) -> None:
    save(path, T1)

    assert save(path, FULL) is True
    assert load(path) == FULL


def test_save_makes_a_folder_that_is_missing(tmp_path: Path) -> None:
    path = tmp_path / "var" / "watch" / "state.json"

    assert save(path, T1) is True
    assert load(path) == T1


@pytest.mark.parametrize("umask", [0o022, 0, 0o077, 0o777], ids=oct)
def test_the_file_has_the_mode_0600_with_each_umask(path: Path, umask: int) -> None:
    # The file holds error texts and times. mkstemp gives 0600 less the umask, so the mode
    # is set after the write: with the umask 0777, the owner could not read the file.
    old = os.umask(umask)
    try:
        assert save(path, T1) is True
    finally:
        os.umask(old)

    assert _mode(path) == 0o600


def test_a_file_with_another_mode_gets_0600(path: Path) -> None:
    path.write_text(dumps(T1), encoding="utf-8")
    path.chmod(0o644)

    save(path, FULL)

    assert _mode(path) == 0o600


def _failing(name: str) -> Callable[..., None]:
    def fail(*_: object, **__: object) -> None:
        raise OSError(28, f"No space left on device ({name})")

    return fail


@pytest.mark.parametrize("name", ["fsync", "chmod", "replace"])
def test_a_save_that_fails_keeps_the_old_file_whole(
    path: Path, lines: Lines, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # A power cut between the write and the rename leaves the old file as it was.
    save(path, T1)
    old = path.read_bytes()
    monkeypatch.setattr(os, name, _failing(name))

    assert save(path, FULL) is False

    assert path.read_bytes() == old
    assert _names(path.parent) == ["state.json"]
    assert lines == [
        {
            "event": "watch.state_not_saved",
            "log_level": "warning",
            "path": str(path),
            "error": "OSError",
        }
    ]


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into each folder")
def test_a_folder_that_takes_no_file_gives_false(path: Path, lines: Lines) -> None:
    save(path, T1)
    path.parent.chmod(0o500)
    try:
        saved = save(path, FULL)
    finally:
        path.parent.chmod(0o700)

    assert saved is False
    assert load(path) == T1
    assert [(line["event"], line["error"]) for line in lines] == [
        ("watch.state_not_saved", "PermissionError")
    ]


def test_a_folder_that_cannot_be_made_gives_false(tmp_path: Path, lines: Lines) -> None:
    (tmp_path / "var").write_text("a file, not a folder", encoding="utf-8")

    assert save(tmp_path / "var" / "state.json", T1) is False
    assert [line["event"] for line in lines] == ["watch.state_not_saved"]


@pytest.mark.parametrize("umask", [0o022, 0, 0o177, 0o277, 0o777], ids=oct)
def test_the_folder_that_save_makes_gets_0700_and_a_new_parent_the_mode_of_mkdir_p(
    tmp_path: Path, lines: Lines, umask: int
) -> None:
    # Only the owner can see the names in the folder of the file, or put a file into it in the
    # place of the state. A new parent gets 0777 less the umask: the parent can also hold the
    # folders of other programs. As with mkdir -p, the owner keeps the rights to write and to
    # search a new parent: with the umask 0177, it would get 0600, and each save would fail.
    path = tmp_path / "var" / "watch" / "state.json"
    old = os.umask(umask)
    try:
        saved = [save(path, T1), save(path, FULL)]
    finally:
        os.umask(old)
        parent = _mode(tmp_path / "var")
        (tmp_path / "var").chmod(0o700)  # pytest can then remove the folder, also after a failure

    assert saved == [True, True]
    assert [parent, _mode(path.parent)] == [(0o777 & ~umask) | 0o300, 0o700]
    assert load(path) == FULL
    assert lines == []


def test_save_makes_the_folder_with_the_mode_0700_before_it_sets_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With the mode 0777 and the umask 0, each user could put a file into the folder between
    # mkdir and chmod.
    made: list[tuple[str, int]] = []
    mkdir = os.mkdir

    def record(name: str, mode: int = 0o777) -> None:
        made.append((os.fspath(name), mode))
        mkdir(name, mode)

    monkeypatch.setattr(os, "mkdir", record)
    path = tmp_path / "watch" / "state.json"
    old = os.umask(0)
    try:
        assert save(path, T1) is True
    finally:
        os.umask(old)

    assert made == [(str(path.parent), 0o700)]
    assert _mode(path.parent) == 0o700


@pytest.mark.parametrize("umask", [0o177, 0o277, 0o777], ids=oct)
def test_the_folder_that_save_makes_gets_0700_also_with_a_umask_that_takes_rights_of_the_owner(
    tmp_path: Path, lines: Lines, umask: int
) -> None:
    # mkdir takes the umask off the mode 0700: with the umask 0177, the folder would get 0600.
    # With no right to search the folder, no file could go into it, and each save would fail.
    path = tmp_path / "watch" / "state.json"
    old = os.umask(umask)
    try:
        saved = [save(path, T1), save(path, FULL)]
        mode = _mode(path.parent)
    finally:
        os.umask(old)
        path.parent.chmod(0o700)  # pytest can then remove the folder, also after a failure

    assert saved == [True, True]
    assert mode == 0o700
    assert load(path) == FULL
    assert lines == []


def test_save_does_not_hide_a_bug_of_the_code_that_calls_it(path: Path, lines: Lines) -> None:
    # save catches OSError and ValueError only. A value that is not a state is a bug in the
    # code that calls save: it raises, and it does not become a warning.
    with pytest.raises(AttributeError):
        save(path, cast("WatchState", {"next_id": 2}))

    assert _names(path.parent) == []
    assert lines == []


def test_save_to_a_path_with_a_nul_character_gives_false(tmp_path: Path, lines: Lines) -> None:
    # The system refuses such a path with a ValueError, not with an OSError.
    assert save(tmp_path / "a\0b.json", T1) is False

    assert _names(tmp_path) == []
    assert [(line["event"], line["error"]) for line in lines] == [
        ("watch.state_not_saved", "ValueError")
    ]


def test_a_text_that_utf_8_cannot_hold_gives_false(path: Path, lines: Lines) -> None:
    # A lone surrogate is half of a pair of UTF-16 codes. json.loads makes one from the text
    # "\ud800", so the error text of a service can hold one. UTF-8 cannot hold it.
    save(path, WatchState(next_id=2))
    state = WatchState(alerts={"backup.failed": Alert(phase=Phase.OPEN, problem="restic: \ud800")})

    assert save(path, state) is False

    assert load(path) == WatchState(next_id=2)
    assert _names(path.parent) == ["state.json"]
    assert [(line["event"], line["error"]) for line in lines] == [
        ("watch.state_not_saved", "PydanticSerializationError")
    ]


@pytest.mark.parametrize(
    "state",
    [
        # model_copy does not check a value. JSON writes null for NaN, so load would give None.
        pytest.param(empty().model_copy(update={"last_check_at": math.nan}), id="NaN for a time"),
        # null for a time that is not optional: load would give a broken file.
        pytest.param(
            empty().model_copy(
                update={"memory": Memory().model_copy(update={"awake_since": math.inf})}
            ),
            id="infinity for a time",
        ),
        pytest.param(
            empty().model_copy(update={"next_id": 2.0}),
            id="a float for a whole number",
            marks=pytest.mark.filterwarnings("ignore:Pydantic serializer warnings"),
        ),
        # model_copy keeps a list for a tuple, and load would give a tuple: a tuple is not equal
        # to a list.
        pytest.param(
            empty().model_copy(update={"outbox": list(FULL.outbox)}),
            id="a list for a tuple",
            marks=pytest.mark.filterwarnings("ignore:Pydantic serializer warnings"),
        ),
        # The parser of pydantic refuses a number of more than 4300 digits.
        pytest.param(WatchState(next_id=10**4300), id="a number with 4301 digits"),
        # model_copy does not check the bound of a time either, and loads refuses such a time.
        pytest.param(
            empty().model_copy(update={"last_check_at": 1795504440000.0}),
            id="a time in milliseconds",
        ),
        pytest.param(
            empty().model_copy(
                update={"outbox": (FULL.outbox[0].model_copy(update={"created_at": -1.0}),)}
            ),
            id="a time before 1970 in a message",
        ),
        pytest.param(
            empty().model_copy(
                update={"memory": Memory().model_copy(update={"failed_at": {"x": LAST_TIME}})}
            ),
            id="LAST_TIME in a dict",
        ),
    ],
)
def test_a_state_that_load_would_not_give_back_is_not_saved(
    path: Path, lines: Lines, state: WatchState
) -> None:
    save(path, T1)

    assert save(path, state) is False

    assert load(path) == T1
    assert _names(path.parent) == ["state.json"]
    assert [(line["event"], line["error"]) for line in lines] == [
        ("watch.state_not_saved", "BrokenStateError")
    ]


@given(
    st.lists(st.characters(exclude_categories=()) | st.characters(categories=["Cs"])).map("".join)
)
def test_save_of_any_text_never_raises(text: str) -> None:
    # Each character, also a lone surrogate (the category Cs), in a text and in a key. With
    # st.text, a lone surrogate is rare: about 4 in 5 of these texts have one.
    state = WatchState(audience=text, alerts={text: Alert(phase=Phase.OPEN, problem=text)})
    surrogate = any(0xD800 <= ord(character) <= 0xDFFF for character in text)
    with tempfile.TemporaryDirectory() as folder, capture_logs():
        path = Path(folder) / "state.json"

        assert save(path, state) is not surrogate
        assert load(path) == (empty() if surrogate else state)


# A Python in the C locale with no UTF-8 mode: there, the default encoding of a text file is
# ASCII.
ASCII_PYTHON = {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
SAVE_IN_ASCII = """
import sys
from pathlib import Path
from unshelve.watch.state import WatchState, save
print(save(Path(sys.argv[1]), WatchState(audience="caf\\u00e9 \\u2026")))
"""
LOAD_IN_ASCII = """
import sys
from pathlib import Path
from unshelve.watch.state import load
print(load(Path(sys.argv[1])).audience == "caf\\u00e9 \\u2026")
"""


@pytest.fixture
def ascii_python() -> dict[str, str]:
    """The environment of a Python whose default encoding of a text file is not UTF-8."""
    environment = {**os.environ, **ASCII_PYTHON}
    probe = subprocess.run(
        [sys.executable, "-c", "import locale; print(locale.getencoding())"],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    if codecs.lookup(probe.stdout.strip()).name == "utf-8":
        pytest.skip("the C locale of this computer is UTF-8")
    return environment


def _run(script: str, path: Path, environment: dict[str, str]) -> None:
    """Run ``script`` with ``path`` in a separate Python. The script must print True."""
    done = subprocess.run(  # noqa: S603 - this Python, with a script of this test
        [sys.executable, "-c", script, str(path)],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (done.returncode, done.stdout) == (0, "True\n"), done.stdout + done.stderr


def test_the_file_is_utf_8_also_in_a_locale_of_another_encoding(
    path: Path, ascii_python: dict[str, str]
) -> None:
    _run(SAVE_IN_ASCII, path, ascii_python)

    assert path.read_bytes() == dumps(WatchState(audience="café …")).encode("utf-8")


def test_load_reads_utf_8_also_in_a_locale_of_another_encoding(
    path: Path, ascii_python: dict[str, str]
) -> None:
    # In ASCII, the file is not a text: load would rename the good file and forget each alert.
    path.write_bytes(dumps(WatchState(audience="café …")).encode("utf-8"))

    _run(LOAD_IN_ASCII, path, ascii_python)

    assert _names(path.parent) == ["state.json"]


def test_the_next_save_after_a_failed_one_works(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    save(path, T1)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", _failing("replace"))
        assert save(path, FULL) is False

    assert save(path, FULL) is True
    assert load(path) == FULL


def test_a_stop_during_the_write_removes_the_temporary_file(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stop(_: int) -> None:
        raise KeyboardInterrupt

    save(path, T1)
    monkeypatch.setattr(os, "fsync", stop)

    with pytest.raises(KeyboardInterrupt):
        save(path, FULL)

    assert _names(path.parent) == ["state.json"]
    assert load(path) == T1


def test_the_rename_comes_after_fsync_of_the_whole_temporary_file(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # At fsync, the file holds each byte of the new state: a text that waits in the buffer of
    # Python is not on the disk. At the rename, the old file is whole, and the temporary file
    # holds the whole new state with the mode 0600, in the same folder.
    real_fsync, real_replace = os.fsync, os.replace
    seen: list[tuple[str, int, int]] = []
    at_rename: dict[str, Any] = {}

    def fsync(handle: int) -> None:
        status = os.fstat(handle)
        seen.append(("fsync", status.st_ino, status.st_size))
        real_fsync(handle)

    def replace(source: str | Path, target: str | Path) -> None:
        temporary = Path(source)
        status = temporary.stat()
        seen.append(("replace", status.st_ino, status.st_size))
        at_rename.update(
            folder=temporary.parent,
            name=temporary.name,
            text=temporary.read_text(encoding="utf-8"),
            mode=_mode(temporary),
            old=Path(target).read_text(encoding="utf-8"),
        )
        real_replace(source, target)

    save(path, T1)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)

    assert save(path, FULL) is True

    assert [event for event, _, _ in seen] == ["fsync", "replace"]
    assert seen[0][1] == seen[1][1]
    assert seen[0][2] == seen[1][2] == len(dumps(FULL).encode("utf-8"))
    assert at_rename["folder"] == path.parent
    assert at_rename["name"].startswith(".state.json.")
    assert at_rename["name"].endswith(".tmp")
    assert at_rename["text"] == dumps(FULL)
    assert at_rename["mode"] == 0o600
    assert at_rename["old"] == dumps(T1)


# --- Properties --------------------------------------------------------------------------

# Each time that a state can hold, and each finite time that it cannot hold.
_TIMES = st.floats(min_value=0.0, max_value=LAST_TIME, exclude_max=True)
_OTHER_TIMES = st.floats(max_value=math.nextafter(0.0, -1), allow_infinity=False) | st.floats(
    min_value=LAST_TIME, allow_infinity=False
)
_SOME_TIMES = st.none() | _TIMES
_TEXTS = st.text(max_size=30)
_SENTENCES = st.lists(_TEXTS, max_size=3).map(tuple)
_COUNTS = st.dictionaries(_TEXTS, st.integers(), max_size=3)
_ALERTS = st.builds(
    Alert,
    phase=st.sampled_from(Phase),
    seen=st.integers(),
    clear=st.integers(),
    opened_at=_SOME_TIMES,
    delivered_at=_SOME_TIMES,
    told=st.booleans(),
    problem=_TEXTS,
    fix=_TEXTS,
    details=_SENTENCES,
    after=_SENTENCES,
)
_NOTICES = st.builds(Notice, seen=st.integers(), last_at=_SOME_TIMES, last_day=st.none() | _TEXTS)
_MESSAGES = st.builds(
    Message,
    id=st.integers(),
    kind=st.sampled_from(Kind),
    key=st.none() | _TEXTS,
    text=_TEXTS,
    created_at=_TIMES,
    tries=st.integers(),
    facts=_COUNTS,
)
_STATES = st.builds(
    WatchState,
    audience=st.none() | _TEXTS,
    last_check_at=_SOME_TIMES,
    last_done_at=_SOME_TIMES,
    last_normal_at=_SOME_TIMES,
    woke_at=_SOME_TIMES,
    memory=st.builds(
        Memory,
        awake_since=_TIMES,
        dead_base=st.none() | _COUNTS,
        failed_at=st.dictionaries(_TEXTS, _TIMES, max_size=3),
    ),
    alerts=st.dictionaries(_TEXTS, _ALERTS, max_size=3),
    notices=st.dictionaries(_TEXTS, _NOTICES, max_size=2),
    reminder_at=_SOME_TIMES,
    outbox=st.lists(_MESSAGES, max_size=3).map(tuple),
    next_id=st.integers(),
)


@given(_STATES)
def test_each_state_goes_through_the_file_unchanged(state: WatchState) -> None:
    # Each time is a finite number of seconds: JSON keeps each float exactly.
    assert loads(dumps(state)) == state


@given(st.sampled_from(list(WITH_A_TIME)), _OTHER_TIMES)
def test_each_finite_time_before_0_or_from_last_time_is_refused(field: str, at: float) -> None:
    with pytest.raises(ValidationError):
        WITH_A_TIME[field](at)


# Zones at the edges. Etc/GMT-14 is always UTC+14. Etc/GMT+12 is always UTC-12. The sign of an
# Etc zone is the other way. Pacific/Kiritimati is UTC+14 now, but it was UTC-10:40 in 1970.
# Asia/Kathmandu is UTC+5:45. Australia/Lord_Howe is UTC+10:30, with a summer time of 30 minutes.
EXTREME_ZONES = (
    "UTC",
    "Etc/GMT-14",
    "Pacific/Kiritimati",
    "Etc/GMT+12",
    "Asia/Kathmandu",
    "Australia/Lord_Howe",
)


@pytest.mark.parametrize("zone", EXTREME_ZONES)
@given(at=_TIMES, now=_TIMES)
@example(at=0.0, now=LAST_BELOW)
@example(at=LAST_BELOW, now=0.0)
def test_local_time_writes_each_time_that_a_state_can_hold_in_each_zone_at_the_edges(
    zone: str, at: float, now: float
) -> None:
    # The reminder writes the opening time of each alert with local_time. If local_time raised
    # for a time of the state, each check would raise.
    assert local_time(at, now=now, zone=ZoneInfo(zone))


def test_local_time_writes_both_edges_of_the_bound_in_each_zone_of_the_tz_database() -> None:
    zones = available_timezones()
    failed: list[tuple[str, float, str]] = []
    for name in sorted(zones):
        zone = ZoneInfo(name)
        for at, now in ((0.0, LAST_BELOW), (LAST_BELOW, 0.0)):
            try:
                local_time(at, now=now, zone=zone)
            except (ValueError, OverflowError) as error:
                failed.append((name, at, type(error).__name__))

    assert {"Etc/GMT-14", "Pacific/Kiritimati", "Etc/GMT+12"} <= zones
    assert failed == []
