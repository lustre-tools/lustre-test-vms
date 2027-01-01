"""Whether a running suite is stuck: what `suite run --wait` and the
queue ask after each look at it.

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
from typing import Any

from . import remote_host
from .host_dump import POWER_OFF
from .vm_state import VMInfo, VMNotFound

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
    limits off."""

    nodes: list[str]
    suite: str
    env: Iterable[str] = ()
    marks: dict[str, dict[str, Any]] | None = None
    minutes: float | None = None
    clock: Callable[[], float] = time.monotonic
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
            whole = test in ("setup", "cleanup")
            limit = max(own, limit) if whole else own
        ran = now - self._since
        if ran <= limit:
            return ""
        what = (
            f"{suite} {test}"
            if test in ("setup", "cleanup")
            else (f"{suite} test {test}")
        )
        why = f"{what} has run for {_fmt(ran)}"
        if self._usual is not None:
            why += f" and usually takes {_fmt(self._usual)}"
        if self.trouble:
            why += f"; {self.trouble[0]}"
        return why
