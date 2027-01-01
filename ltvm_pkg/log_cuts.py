"""Where each subtest is in a log: byte ranges, not copies.

The test framework prints a line as each subtest starts, in the suite's
log and, with `lctl mark`, on the console of every node:

    == sanity test 27a: create two stripes f01 ============ 12:00:01 (1798690801)

A subtest's cut goes from its line to the next one the same suite
prints: another subtest, the start of cleanup, the end of the suite.  A
suite that runs inside a subtest of another (sanity-compr's sanity)
prints lines of its own within that subtest's cut.  With no further line
the cut is `open` and goes to the end of the log: the subtest the node
crashed in, or the last one before it stopped printing.
"""

from __future__ import annotations

import contextlib
import functools
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

MARK = b"DEBUG MARKER: "
_IN_LOG = re.compile(
    rb"^(?:== |=== | ?SKIP: |-----=+ acceptance-small: )[^\n]*", re.M
)
_TEST = re.compile(r"== (\S+) test (\S+?): ")
_STEP = re.compile(r"=== (\S+): (start|finish) (setup|cleanup)\b")
_COMPLETE = re.compile(r"== (\S+) test complete\b")
_EXCLUDED = re.compile(r"SKIP: (\S+) test_(\S+) ")
_TITLE = re.compile(r"-----=+ acceptance-small: ")
# From the second iteration of ONLY_REPEAT on.
_REPEAT = re.compile(r"\(repeat (\d+)/")
_EPOCH = re.compile(r"\((\d{9,})\)[ =]*$")


@dataclass
class Cut:
    suite: str
    test: str
    start: int
    end: int
    iteration: int = 1
    # When it started, by the guest's clock.
    epoch: int | None = None
    open: bool = False


@dataclass
class Cuts:
    """The cuts of one log, in the order the subtests started."""

    size: int = 0
    cuts: list[Cut] = field(default_factory=list)

    @functools.cached_property
    def _by_test(self) -> dict[str, list[Cut]]:
        out: dict[str, list[Cut]] = {}
        for c in self.cuts:
            out.setdefault(c.test, []).append(c)
        return out

    @functools.cached_property
    def suites(self) -> set[str]:
        return {c.suite for c in self.cuts}

    def find(
        self, suite: str, test: str, iteration: int | None = None
    ) -> list[Cut]:
        """The cuts of *suite*'s *test*, of one iteration of it or all.
        A suite whose script runs another's (parallel-scale-nfsv3) may
        print that one's name, so in a log of a single suite the
        subtest's name is enough."""
        return [
            c
            for c in self._by_test.get(test, ())
            if self._is_of(c, suite) and iteration in (None, c.iteration)
        ]

    def _is_of(self, cut: Cut, suite: str) -> bool:
        return cut.suite == suite or (
            suite not in self.suites and len(self.suites) == 1
        )

    def started(self, suite: str) -> list[str]:
        """The subtests of *suite* that start in the log, in order."""
        return list(
            dict.fromkeys(c.test for c in self.cuts if self._is_of(c, suite))
        )

    def last_open(self) -> Cut | None:
        """The subtest the log ends in."""
        return next((c for c in reversed(self.cuts) if c.open), None)


def _console_lines(data: bytes) -> Iterator[tuple[int, int]]:
    """Each marker in a console: where its text starts and ends."""
    at = 0
    while (at := data.find(MARK, at)) >= 0:
        end = data.find(b"\n", at)
        end = len(data) if end < 0 else end
        yield at + len(MARK), end
        at = end


def _lines(data: bytes, console: bool) -> Iterator[tuple[int, int, str]]:
    """Each line of the framework's: its bytes, and what it says."""
    texts = (
        _console_lines(data)
        if console
        else (m.span() for m in _IN_LOG.finditer(data))
    )
    for text, end in texts:
        yield (
            data.rfind(b"\n", 0, text) + 1,
            min(end + 1, len(data)),
            data[text:end].decode(errors="replace").strip(),
        )


def scan(data: bytes, *, console: bool) -> Cuts:
    out = Cuts(len(data))
    # The cuts still open: a suite's own subtest, and inside it those of
    # a suite that it runs.
    going: list[Cut] = []

    def close(suite: str | None, at: int) -> None:
        """End *suite*'s open cut and those inside it; None ends all."""
        for i, cut in enumerate(going):
            if suite in (None, cut.suite):
                for ended in going[i:]:
                    ended.end, ended.open = at, False
                del going[i:]
                return

    def begin(suite: str, test: str, at: int, text: str) -> None:
        close(suite, at)
        repeat, epoch = _REPEAT.search(text), _EPOCH.search(text)
        cut = Cut(
            suite,
            test,
            at,
            out.size,
            int(repeat[1]) if repeat else 1,
            int(epoch[1]) if epoch else None,
            open=True,
        )
        out.cuts.append(cut)
        going.append(cut)

    for start, end, text in _lines(data, console):
        if m := _TEST.match(text):
            begin(m[1], m[2], start, text)
        elif m := _STEP.match(text):
            if m[2] == "start":
                begin(m[1], m[3], start, text)
            elif any(c.suite == m[1] and c.test == m[3] for c in going):
                close(m[1], end)
        elif m := _EXCLUDED.match(text):
            # A subtest that skips itself says so within its own cut;
            # one the run leaves out has this line and no other.
            if not any(c.suite == m[1] and c.test == m[2] for c in going):
                begin(m[1], m[2], start, text)
                close(m[1], end)
        elif m := _COMPLETE.match(text):
            close(m[1], start)
        elif _TITLE.match(text):
            close(None, start)
    return out


def of_console(path: Path) -> Cuts:
    return scan(path.read_bytes(), console=True)


def of_suite_log(path: Path) -> Cuts:
    return scan(path.read_bytes(), console=False)


def started_in(directory: Path, suite: str) -> list[str]:
    """What Cuts.started() finds in the logs of a run's results.  A guest
    that crashed can lose the end of what it wrote; the host has its
    console.  When no console shows a start (none was saved, or the
    guest's loglevel keeps the markers from it) there is the kernel log
    of the crash."""

    def found(pattern: str, read: Callable[[Path], Cuts]) -> list[str]:
        out: list[str] = []
        for path in directory.glob(pattern):
            with contextlib.suppress(OSError):
                out += read(path).started(suite)
        return out

    out = (
        found("console.*.log", of_console)
        or found("**/crash-dmesg.txt", of_console)
    ) + found("**/*.suite_log.*.log", of_suite_log)
    return list(dict.fromkeys(out))
