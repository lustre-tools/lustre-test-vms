"""How a run of a suite ends: the one place that decides it, for
`suite run --wait`, the queue (so bisect too), the flake farm and a
queue's mounts.  Each has a Watch and tells it what every look at the run
found; Watch.see() and Watch.unanswered() return an End once the run is
over, or will come to nothing.  What a caller does then, and its own time
limit, are the caller's.

A suite whose subtest hangs goes on "running" until somebody looks, and
nothing in the guest ends it: test-framework.sh has no limit on a
subtest.  A Watch has one: LIMIT_FACTOR times what the subtest usually
takes, at most LIMIT_EXTRA over it, and at least LIMIT_MIN.  The usual
time is from the timing store and CI's (suite_plan), whatever the
machine's shape, the longest of them.

A kernel that reports a task blocked, or an LBUG, during the subtest
shortens its limit to TROUBLE_FACTOR times the usual and at least
TROUBLE_MIN.  It does not end the wait by itself: some subtests block
tasks on purpose.  The reports are read from the consoles on this host,
so they are known at once and from a node that no longer answers ssh.

Time is this host's, from when the subtest was first seen.  A runner
that starts again (`--resume`) gives the subtest its whole limit again.
"""

from __future__ import annotations

import os
import re
import statistics
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import remote_host, suite_require
from .host_dump import POWER_OFF
from .vm_state import VMInfo, VMNotFound

if TYPE_CHECKING:
    from .suite_run import RunStatus

# How long a node may not answer before its run is lost.  A crash, dumped
# and rebooted, is back well inside it.
LOST_SECONDS = 600
# Of the 27,536 durations one host had on record, 4 were over the limit
# that the other records gave.  A minimum of 600 also cut off passes: one
# of sanity 55b took 1130 s, where it usually takes 53.
LIMIT_MIN = 1800
LIMIT_FACTOR = 10
LIMIT_EXTRA = 3600
TROUBLE_MIN = 300
TROUBLE_FACTOR = 3
# These go on for a day when no DURATION is set.
SCALE_SECONDS = 86400.0
SCALE_SUITES = (
    "recovery-double-scale",
    "recovery-mds-scale",
    "recovery-oss-scale",
    "recovery-random-scale",
)
# What a look reads of a console, from its end.
READ_MAX = 1 << 20

_TEST = re.compile(r"^== (\S+) test (\S+?):")
_COMPLETE = re.compile(r"^== (\S+) test complete\b")
_BLOCKED = re.compile(rb"INFO: task (\S+) blocked for more than (\d+) sec")
_LBUG = re.compile(rb"\bLBUG\b")
# How test-framework.sh puts each banner on the consoles, and a subtest's
# description may name what its kernel must not do.
_MARKER = b"DEBUG MARKER:"
_PANIC = re.compile(rb"Kernel panic - not syncing: ?([^\r\n]{0,100})")
_BOOT = b"Linux version "


def usual_seconds(suite: str, test: str) -> float | None:
    """What *test* usually takes, or None when no run of it is known."""
    from . import suite_plan

    known = [
        float(statistics.median(suites[suite][test]))
        for suites in suite_plan.TimingStore().load()["fstypes"].values()
        if suites.get(suite, {}).get(test)
    ]
    ci = suite_plan.ci_means(suite).get(test)
    if ci is not None:
        known.append(ci)
    return max(known, default=None)


def limit_seconds(usual: float | None, trouble: bool = False) -> float:
    if usual is None:
        limit: float = LIMIT_MIN
    else:
        limit = min(LIMIT_FACTOR * usual, usual + LIMIT_EXTRA)
        limit = max(LIMIT_MIN, limit)
    if trouble:
        limit = min(limit, max(TROUBLE_MIN, TROUBLE_FACTOR * (usual or 0)))
    return limit


def asked_seconds(env: Iterable[str]) -> float | None:
    """How long the run was asked to go on: the DURATION its environment
    sets (racer, recovery-*-scale) or smoke_DURATION (lnet-selftest), the
    longer where it sets both."""
    have = dict(item.partition("=")[::2] for item in env)
    asked = [have.get(name, "") for name in ("DURATION", "smoke_DURATION")]
    return max((float(s) for s in asked if s.isdigit()), default=None)


def _fmt(seconds: float) -> str:
    s = int(seconds)
    if s < 120:
        return f"{s}s"
    return f"{s // 60}m" if s < 7200 else f"{s / 3600:.1f}h"


@dataclass(frozen=True)
class End:
    """How a run ended, or why it is given up while it goes on.

    - done: it left its exit status.  *nodes* crashed as it ended.
    - died: it is gone and left none.
    - crash: the kernels of *nodes* crashed under it.
    - timeout: a subtest has gone on for too long.
    - lost: *nodes* do not answer, or their QEMU is gone.
    - vanished: the guest has no record of it.
    """

    verdict: str
    why: str = ""
    nodes: tuple[str, ...] = ()


@dataclass
class _Console:
    path: str
    offset: int
    # ltvm-power is cutting the node's power, which it does by a panic.
    off: bool = False


@dataclass
class Watch:
    """One run of *suite* on *nodes*.  *marks* is run_console.mark()'s,
    from the run's launch.  *minutes* replaces a subtest's limit, and a
    shorter one leaves the suite's setup and cleanup theirs; 0 turns the
    limits off.

    *gone* returns the nodes whose QEMU has ended, which then are lost at
    once.  A runner that made its machines gives it.  `suite run` does
    not: a person's VM may be started again in time.

    With *dumped* a crash counts once the node is back.  The flake farm
    asks for it: it stops the machine at a crash and takes the dump, which
    the host writes before the node boots."""

    nodes: list[str]
    suite: str
    env: Iterable[str] = ()
    marks: dict[str, dict[str, Any]] | None = None
    minutes: float | None = None
    clock: Callable[[], float] = time.monotonic
    gone: Callable[[], list[str]] | None = None
    dumped: bool = False
    # What the kernels reported during the subtest that runs now, and
    # since the last look.
    trouble: list[str] = field(default_factory=list)
    new_reports: list[str] = field(default_factory=list)
    # The nodes that crashed, whether they are back or not.
    panicked: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        asked = asked_seconds(self.env)
        if asked is None:
            asked = SCALE_SECONDS if self.suite in SCALE_SUITES else 0.0
        self._asked = asked
        self._seen: tuple[str, int | None] | None = None
        self._since = 0.0
        self._label = (self.suite, "setup")
        self._usual: float | None = None
        self._consoles: dict[str, _Console] = {}
        # Since when each node has not answered; "" is the run's own.
        self._silent: dict[str, float] = {}
        self._crashed_at: float | None = None
        for node in self.nodes:
            self._open(node)

    def _open(self, node: str) -> None:
        try:
            vm = VMInfo.load(node)
            if remote_host.host_of(vm):
                return
            path = str(vm.log_path)
            size = os.path.getsize(path)
        except (OSError, ValueError, VMNotFound):
            return
        mark = (self.marks or {}).get(node) or {}
        self._consoles[node] = _Console(path, int(mark.get("offset", size)))

    def reports(self) -> list[str]:
        """What the nodes' kernels have reported since the last call."""
        out = []
        for node, console in self._consoles.items():
            try:
                with open(console.path, "rb") as f:
                    size = f.seek(0, os.SEEK_END)
                    if size < console.offset:  # its QEMU started again
                        console.offset = 0
                    f.seek(max(console.offset, size - READ_MAX))
                    text = f.read(READ_MAX)
            except OSError:
                continue
            # Up to the last whole line, so that no report is cut in two.
            whole = text.rfind(b"\n") + 1
            console.offset = size - (len(text) - whole)
            for line in text[:whole].splitlines():
                if POWER_OFF in line or _BOOT in line:
                    console.off = POWER_OFF in line
                if _MARKER in line:
                    continue
                if m := _BLOCKED.search(line):
                    task = m[1].decode(errors="replace")
                    out.append(
                        f"{node}: task {task} blocked for over {int(m[2])}s"
                    )
                elif m := _PANIC.search(line):
                    if console.off:
                        continue
                    self.panicked.add(node)
                    why = m[1].decode(errors="replace").strip()
                    out.append(f"{node}: kernel panic: {why}")
                elif _LBUG.search(line):
                    out.append(f"{node}: LBUG")
        return list(dict.fromkeys(out))

    def see(self, status: RunStatus | None, paused: float = 0.0) -> End | None:
        """What a look that the run's node answered says: None while the
        run goes on.  *status* is None when the guest has no record of
        it, *paused* as look() has it."""
        now = self.clock() - paused
        self._silent.pop("", None)
        if status is None:
            return End("vanished", "the guest has no record of it")
        hung = ""
        if status.state == "running":
            hung = self.look(status.current, status.test_started, paused)
        else:
            self.new_reports = self.reports()
        down = tuple(sorted({*status.rebooted, *self.panicked}))
        if down and self._dumping(down, status.rebooted, now):
            return None
        names = ", ".join(down)
        if status.state == "done":
            return End(
                "done", f"{names} crashed as it ended" * bool(down), down
            )
        if down:
            return End("crash", f"{names} crashed under the run", down)
        if status.state != "running":
            return End("died", "the run is gone and left no exit status")
        if hung:
            return End("timeout", hung)
        silent = [n for n in status.unreachable if n not in status.powered]
        self._silent = {n: self._silent.get(n, now) for n in silent}
        return self._lost(silent, now) if silent else None

    def unanswered(self, why: str, paused: float = 0.0) -> End | None:
        """What a look that the run's own node did not answer, for *why*,
        says of the run."""
        now = self.clock() - paused
        self._silent.setdefault("", now)
        return self._lost([""], now, why)

    def forgive(self) -> None:
        """Count a node's silence from the next look again."""
        self._silent.clear()

    def _lost(self, silent: list[str], now: float, why: str = "") -> End | None:
        if self.gone and (gone := self.gone()):
            return End("lost", f"QEMU gone on {', '.join(gone)}", tuple(gone))
        late = [n for n in silent if now - self._silent[n] > LOST_SECONDS]
        if not late:
            return None
        why = why or f"{', '.join(late)} has not answered for {LOST_SECONDS}s"
        return End("lost", why, tuple(n for n in late if n))

    def _dumping(
        self, down: tuple[str, ...], back: Iterable[str], now: float
    ) -> bool:
        """Is a crashed node still to come back, for a caller that waits
        for it?"""
        if not self.dumped or set(down) <= set(back):
            return False
        if self._crashed_at is None:
            self._crashed_at = now
        return now - self._crashed_at <= LOST_SECONDS

    def look(
        self, line: str, started: int | None = None, paused: float = 0.0
    ) -> str:
        """Note the run's last `== ` line, when the guest printed it
        (*started*), and the kernels' reports.  Returns why the run counts
        as hung, or "".  *paused* is how long the machine has been held
        paused in all, which counts for nothing."""
        now = self.clock() - paused
        self.new_reports = self.reports()
        # The time too: a subtest that repeats prints the same line, cut
        # before what differs.
        if (line, started) != self._seen:
            self._seen, self._since = (line, started), now
            # What was reported since the last look may be of the subtest
            # before.  A task that stays blocked is reported again.
            self.trouble = []
            if m := _TEST.match(line):
                self._label = (m[1], m[2])
            elif m := _COMPLETE.match(line):
                self._label = (m[1], "cleanup")
            self._usual = usual_seconds(*self._label)
        else:
            self.trouble += self.new_reports
        if self.minutes == 0:
            return ""
        suite, test = self._label
        limit = max(
            limit_seconds(self._usual, bool(self.trouble)),
            self._asked + LIMIT_EXTRA if self._asked else 0,
        )
        if self.minutes is not None:
            own = self.minutes * 60
            whole = test in suite_require.FRAMEWORK_ROWS
            limit = max(own, limit) if whole else own
        ran = now - self._since
        if ran <= limit:
            return ""
        what = (
            f"{suite} {test}"
            if test in suite_require.FRAMEWORK_ROWS
            else (f"{suite} test {test}")
        )
        why = f"{what} has run for {_fmt(ran)}"
        if self._usual is not None:
            why += f" and usually takes {_fmt(self._usual)}"
        if self.trouble:
            why += f"; {self.trouble[0]}"
        return why
