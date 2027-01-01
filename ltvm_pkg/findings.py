"""What a check of the host found, and the one loop that reports it.

Every check of ``ltvm doctor`` yields Findings and prints nothing.
settle() prints them, runs their repairs and counts, so no check can say
"fixed" for something that is still broken, or forget to count it.

Three levels:

* a *fact*: nothing is wrong, or ltvm cannot tell as this user;
* *advice*: VMs run, but something they or ltvm could have is missing,
  older than this ltvm or filling up, or a VM or cluster that is gone
  left files.  Doctor says it and ``--fix`` does it where it can, and the
  exit code does not change;
* an *issue*: a VM or a build does not work, or the name or TAP of a VM
  that is gone is still there: its address may be another VM's now.
  Doctor exits 1.

A host that an older ltvm set up and that still works has advice, not
issues: scripts stop on doctor's exit code.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

FACT, ADVICE, ISSUE = "fact", "advice", "issue"

# How a repair says that it did not work.
FAILURES = (OSError, RuntimeError, subprocess.SubprocessError)
NO_REPAIR = "doctor has no repair for this"

# What doctor puts before the lines of a level.
MARKS: Mapping[str, str] = {ADVICE: "note: "}

Repair = Callable[[], str]


@dataclass(frozen=True)
class Finding:
    """*lines* are what was found, one thing each.

    *repair* puts all of them right and returns what it did, or raises
    one of FAILURES.  It must look again where the thing it calls does
    not report a failure.  *how* is what the user can do instead.
    """

    level: str
    lines: tuple[str, ...]
    how: str = ""
    repair: Repair | None = None


def fact(*lines: str) -> Finding:
    return Finding(FACT, lines)


def advice(*lines: str, how: str = "", repair: Repair | None = None) -> Finding:
    return Finding(ADVICE, lines, how, repair)


def issue(*lines: str, how: str = "", repair: Repair | None = None) -> Finding:
    return Finding(ISSUE, lines, how, repair)


def settle(
    found: Iterable[Finding],
    fix: bool,
    *,
    say: Callable[[str], object] = print,
    marks: Mapping[str, str] = MARKS,
) -> tuple[int, int]:
    """Say what was found and, with *fix*, repair it.

    Returns (issues, what could not be fixed).  With *fix*, an issue
    without a repair could not be fixed, and nor could anything whose
    repair failed, advice included.  *found* is read one at a time, so a
    check that is a generator sees what the repairs before it did.
    *marks* go before the lines of each level.
    """
    issues = unfixed = 0
    for f in found:
        for line in f.lines:
            say(marks.get(f.level, "") + line)
        count = len(f.lines) if f.level == ISSUE else 0
        issues += count
        if fix and f.repair is not None:
            try:
                say(f"  fixed: {f.repair()}")
            except FAILURES as e:
                say(f"  NOT fixed: {e}")
                unfixed += max(count, 1)
        elif fix and count:
            say(f"  NOT fixed: {f.how or NO_REPAIR}")
            unfixed += count
        elif f.how:
            say(f"  fix: {f.how}")
    return issues, unfixed
