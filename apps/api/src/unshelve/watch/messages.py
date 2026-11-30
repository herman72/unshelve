"""The three forms of a message: "needs a look", "fine again" and the reminder (docs/learn/55).

Each text is plain text, with no parse mode. Each text starts with one of three prefixes, so a
person sees the kind of a message in its first words:

    Unshelve needs a look: <problem>.
    <details, one sentence on each line>
    Fix: <fix>.

    Unshelve is fine again: <clause> (<proof>). The alert was open for <duration>.
    <after, one sentence on each line>

    Unshelve reminder: <n> alerts still open.
    - Open since <local time> (<duration>): <problem>. Fix: <fix>.
"""

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Final

from unshelve.watch.format import duration, local_time
from unshelve.watch.limits import MESSAGE_CHARS

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

NEEDS_A_LOOK: Final = "Unshelve needs a look: "
FINE_AGAIN: Final = "Unshelve is fine again: "
REMINDER: Final = "Unshelve reminder: "
PREFIXES: Final = (NEEDS_A_LOOK, FINE_AGAIN, REMINDER)


def needs_a_look(problem: str, details: Sequence[str], fix: str) -> str:
    """The message when an alert opens, and the form of a notice."""
    return "\n".join([f"{NEEDS_A_LOOK}{problem}.", *details, f"Fix: {fix}."])


def fine_again(clause: str, proof: str, *, open_for: float, after: Sequence[str]) -> str:
    """The message when an alert closes. If ``proof`` is "", the brackets are left out. A clock
    that went back gives no negative time: the alert was open for 0 s."""
    evidence = f" ({proof})" if proof else ""
    head = f"{FINE_AGAIN}{clause}{evidence}. The alert was open for {_since(open_for)}."
    return "\n".join([head, *after])


def reminder(
    lines: Sequence[tuple[float, str, str]],
    *,
    now: float,
    zone: "ZoneInfo",
    hide: Callable[[str], str] = lambda text: text,
) -> str:
    """The reminder of the open alerts. ``lines`` holds (opened_at, problem, fix) of each alert.

    The alerts come in the order of their opening. If the text is longer than
    ``MESSAGE_CHARS`` UTF-16 code units, the last alerts are dropped, and a line says how many:
    "2 more alerts are open."

    ``hide`` runs on the text before its length is measured, and the result is the text after
    ``hide``. A hidden text can be longer: "http://a@web" becomes "http://<secret>@web".
    """
    items = [
        f"- Open since {local_time(at, now=now, zone=zone)} ({_since(now - at)}): {problem}. "
        f"Fix: {fix}."
        for at, problem, fix in sorted(lines, key=lambda line: line[0])
    ]
    head = f"{REMINDER}{_alerts(len(items))} still open."
    text = hide("\n".join([head, *items]))
    kept = len(items)
    while _length(text) > MESSAGE_CHARS and kept > 0:
        kept -= 1
        more = len(items) - kept
        text = hide(
            "\n".join([head, *items[:kept], f"{_alerts(more, 'more ')} {_are(more)} open."])
        )
    return text


def _length(text: str) -> int:
    """The length of ``text`` in UTF-16 code units: an emoji counts 2. This length is never less
    than the count of characters, so a text that it lets pass is short enough by each count."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _since(seconds: float) -> str:
    return duration(max(seconds, 0.0))


def _alerts(count: int, more: str = "") -> str:
    return f"{count} {more}alert" + ("" if count == 1 else "s")


def _are(count: int) -> str:
    return "is" if count == 1 else "are"
