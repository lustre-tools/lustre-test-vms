"""Where a run was when it broke off.

results.yml, the suite's log, each node's console, the kernel log of a
crash and what the runner saw while it waited each show a part of the
subtests that a run started and ended, and a crash can cut any of them
short.  look() puts them together, in the order things happened.  It is
the one answer to "which subtest did it stop in" for the suite queue and
for `ltvm bisect`.

It knows nothing of what the run was asked for.  What of that is left to
run is the queue's question (queue_collect), and whether the subtest
decides anything is bisect's.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from . import run_console, suite_require
from .log_cuts import Cut, Cuts, scan

# A suite that only runs another one's script prints that one's name.
WRAPS = {
    "parallel-scale-nfsv3": "parallel-scale-nfs",
    "parallel-scale-nfsv4": "parallel-scale-nfs",
}

# A subtest as run_test names it, and its status: None when its row in
# results.yml has none, which is so until it ends.
Row = tuple[str, str | None]


@dataclass(frozen=True)
class Step:
    """One round of a subtest, or the suite's setup or cleanup."""

    test: str
    round: int = 1
    # PASS, FAIL or SKIP once it ended.
    status: str | None = None
    # The suite went on to something else.
    over: bool = False


@dataclass(frozen=True)
class Seen:
    """What a run was seen to do."""

    # Each step that began.
    began: frozenset[str] = frozenset()
    last: Step | None = None

    @property
    def stopped_in(self) -> str | None:
        """The subtest that had started and not ended."""
        last = self.last
        if (
            last is None
            or last.over
            or last.status
            or last.test in suite_require.FRAMEWORK_ROWS
        ):
            return None
        return last.test


def _own(log: Cuts, suite: str | None) -> list[Cut]:
    names = (suite, WRAPS.get(suite or ""))
    return [c for c in log.cuts if suite is None or c.suite in names]


def _reach(cuts: list[Cut]) -> tuple[int, int, bool, bool]:
    """How far a log goes.  All of a run's logs have the same lines, each
    with the time on the client, so the one with the latest is furthest;
    of two that end in the same second, the one with more in it."""
    at = n = 0
    for c in cuts:
        if (c.epoch or 0) > at:
            at, n = c.epoch or 0, 0
        n += 1
    return at, n, not cuts[-1].open, cuts[-1].status is not None


def furthest(logs: Iterable[Cuts], suite: str | None) -> Cuts | None:
    """The log that shows the most of *suite*'s run, None when none shows
    any of it."""
    some = [log for log in logs if _own(log, suite)]
    return max(some, key=lambda x: _reach(_own(x, suite)), default=None)


def heard(lines: str, at: int | None = None) -> Cuts:
    """What *lines* of the suite's output show, the last of them printed
    at *at*."""
    seen = scan(lines.encode(), console=False)
    if at and seen.cuts:
        seen.cuts[-1].epoch = at
    return seen


def both(new: Cuts, old: Cuts | None, suite: str | None) -> Cuts | None:
    """Two looks at one log in one: that which shows more of *suite*'s
    run, after what only the other has.  A guest that crashed can come
    back without the end of it."""
    top = furthest([new, old or Cuts()], suite)
    if top is None or old is None:
        return top
    known = {c.test for c in top.cuts}
    other = old if top is new else new
    lost = [c for c in _own(other, suite) if c.test not in known]
    return Cuts(top.size, lost + top.cuts)


def look(
    logs: Sequence[Cuts],
    suite: str | None,
    rows: Sequence[Row],
    rounds: int = 1,
) -> Seen:
    """What *logs* and *rows*, the suite's own results in their order,
    show of the run.  *rounds* is how often each subtest was to run."""
    began = {name for name, _ in rows}
    for log in logs:
        began |= {c.test for c in _own(log, suite)}
    last: Step | None = None
    if longest := furthest(logs, suite):
        cuts = _own(longest, suite)
        cut = cuts[-1]
        # A log can have lost the earlier rounds, or the end of the line
        # that says which one it is.
        n = max(cut.iteration, sum(c.test == cut.test for c in cuts))
        last = Step(cut.test, n, cut.status, not cut.open)

    def results(test: str) -> list[str | None]:
        return [status for name, status in rows if name == test]

    if rows and (last is None or len(results(last.test)) >= last.round):
        # results.yml has that step too, so it goes at least as far.
        name = rows[-1][0]
        found = results(name)
        if last is None or (last.test, last.round) != (name, len(found)):
            last = Step(name, len(found))
        last = replace(last, status=last.status or found[-1])
    if last and last.status == "PASS" and not last.over and last.round < rounds:
        last = Step(last.test, last.round + 1)
    return Seen(frozenset(began), last)


def rounds(env: Iterable[str], suite: str, only: bool) -> int:
    """How often a run with *env* starts each subtest that passes: the
    framework heeds ONLY_REPEAT when something selects the subtests
    (*only*), and ONLY_MINUTES can end it earlier."""
    asked = dict(e.partition("=")[::2] for e in env)
    times = asked.get("ONLY_REPEAT", "")
    if asked.get("ONLY_MINUTES") or not times.isdigit():
        return 1
    if not only and not suite_require.suite_vars(list(env), suite, "ONLY"):
        return 1
    return int(times)


def _part(data: bytes, run_id: str, since: int) -> Cuts:
    """The cuts of a node's log that are the run's.  A crash's kernel log
    goes back to the boot, over the runs before it."""
    noted = [
        (m.start(), m[1].decode()) for m in run_console.NOTED.finditer(data)
    ]
    if not noted:
        # Cut short, or from before runs were noted.
        found = scan(data, console=True)
        found.cuts = [c for c in found.cuts if (c.epoch or since) >= since]
        return found
    ours = [i for i, (_, name) in enumerate(noted) if name == run_id]
    if not ours:
        return Cuts()
    ends = [at for at, _ in noted[ours[-1] + 1 :]]
    return scan(
        data[noted[ours[-1]][0] : ends[0] if ends else None], console=True
    )


def logs(directory: Path, run_id: str) -> list[Cuts]:
    """What the logs in the results of run *run_id* have of it."""

    def read(path: Path) -> bytes:
        try:
            return path.read_bytes()
        except OSError:
            return b""

    began = read(directory / "started").strip()
    since = int(began) if began.isdigit() else 0
    return [
        *(
            _part(read(path), run_id, since)
            for pattern in ("console.*.log", "**/crash-dmesg.txt")
            for path in sorted(directory.glob(pattern))
        ),
        *(
            scan(read(path), console=False)
            for path in sorted(directory.glob("**/*.suite_log.*.log"))
        ),
    ]
