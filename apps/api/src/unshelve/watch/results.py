"""The result of a rule for one check: a finding, a clear or an unknown (docs/learn/55).

- A ``Finding`` says that a part does not work, and how a person fixes it.
- A ``Clear`` says that a part works. A rule gives it only on positive evidence: a fact that
  shows that the part works again, such as a successful call. The end of a symptom is not such
  a fact.
- An ``Unknown`` says that the rule cannot see the part, for example while the database is
  down. It never changes an alert.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Finding:
    key: str
    # One clause with a lower case start and no final period: the message adds the period.
    problem: str
    # Commands or a setting only, with no final period.
    fix: str
    # Full sentences, one for each line under the problem.
    details: tuple[str, ...] = ()
    # Full sentences for "fine again": what a person must still do after the fix.
    after: tuple[str, ...] = ()
    # The notice dead.new only: the totals (job kind, count) that the notice covers.
    facts: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class Clear:
    key: str
    # The clause of "fine again", such as "the Claude API answers again".
    clause: str
    # The positive evidence, such as "a call at 09:12 worked". "" for none.
    proof: str = ""


@dataclass(frozen=True, slots=True)
class Unknown:
    key: str
    # Why the rule cannot see the part. It goes to the log only, never into a message.
    why: str


type Result = Finding | Clear | Unknown
