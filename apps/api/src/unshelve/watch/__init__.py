"""The core of the watcher: it decides which message a person gets (docs/learn/55, issue #154).

The core is pure. It reads no database, no network, no Telegram and no clock: a function that
needs the time gets it as an argument. It imports only the standard library, pydantic and
structlog. Only ``state`` reads and writes a file, and only ``state`` logs. A test checks these
rules (tests/watch/test_pure.py).

The modules:

- ``limits``: the limits of the watcher, as constants.
- ``observations``: what one check saw, as frozen dataclasses.
- ``hide``: the secrets that the watcher holds, and ``hide_secrets``, which removes each secret
  from a text before the text leaves the watcher. ``scrub`` does it for each error text of an
  observation.
- ``format``: durations, local times and dollars, as the page /stats writes them.
- ``results``: the result of a rule for one check: a finding, a clear or an unknown.
- ``messages``: the three forms of a message: "needs a look", "fine again" and the reminder.
- ``state``: what the watcher remembers from one check to the next, in one JSON file.
- ``rules``: what one check means for each part: a finding, a clear or an unknown. The notices
  of the budget and of the dead jobs.
- ``decide``: the state machine: when an alert opens and closes, which message waits for a send,
  and the wake check after a sleep of the computer. It also says when a notice and the reminder
  go out. ``check`` runs one whole check, and ``ping_verdict`` says what the ping from outside
  may say.

This file imports nothing.
"""
