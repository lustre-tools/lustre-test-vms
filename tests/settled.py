"""findings.settle() for a test: what was found, apart from how it went."""

from __future__ import annotations

from collections.abc import Iterable, Iterator

from ltvm_pkg import kernel_setting
from ltvm_pkg.findings import ADVICE, ISSUE, Finding, settle


def settled(
    found: Iterable[Finding], fix: bool = False, level: str = ISSUE
) -> tuple[list[str], list[str], int]:
    """(the lines of *level*, every other line, what could not be fixed).

    The other lines are those of the other levels, without the mark that
    doctor puts before advice, how to fix what was found, and how each
    repair went.
    """
    picked: list[str] = []
    said: list[str] = []

    def watch() -> Iterator[Finding]:
        for f in found:
            if f.level == level:
                picked.extend(f.lines)
            yield f

    _, unfixed = settle(watch(), fix, say=said.append, marks={})
    return picked, [line for line in said if line not in picked], unfixed


def doctor_setting(
    setting: kernel_setting.Setting, fix: bool
) -> tuple[list[str], list[str], int]:
    """settled() of a kernel setting, whose problems are advice."""
    data = kernel_setting.look(setting)
    return settled(kernel_setting.say(setting, data), fix, ADVICE)
