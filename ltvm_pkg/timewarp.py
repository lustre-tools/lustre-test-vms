"""--timewarp: skip a VM's idle time while a command runs in it.

What the rest of ltvm asks about it is here, whichever command it is:
options() declares it, check_guest() says whether a VM can have it, and
boot_args() what a VM that is to have it boots with.  Timewarp.of() is what
a command was given, run() runs a shell command in the guest with it, and
report() and record() say what was skipped.

timewarp_module.py is how it is done, for a command and for a suite, whose
run.sh has lines of its own for it.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import IO, Any

from . import timewarp_nodes
from .timewarp_module import (
    AHEAD,
    NOT_ON,
    PUT_RIGHT,
    RUN_LINE,
    NotOn,
    check,
    check_platform,
    clock_stats,
    guard_tripped,
    lock_lines,
    payload,
    reset_lines,
    run,
    run_line,
    stop_script,
    unpack,
)
from .timewarp_module import tickless_args as boot_args
from .vm_options import Option
from .vm_state import CommandError, VMInfo, load_nodes

# What is the same however the time is skipped is below.  The rest is:
__all__ = [
    # What a guest boots with for it, and which can have it.
    "boot_args",
    "check_platform",
    # Shell for an ordinary command to put before, and after, its own.
    "AHEAD",
    "NOT_ON",
    "PUT_RIGHT",
    # A suite: its launch, the lines of its run.sh, its end and its result.
    "RUN_LINE",
    "clock_stats",
    "guard_tripped",
    "lock_lines",
    "payload",
    "reset_lines",
    "run_line",
    "stop_script",
    "unpack",
]

# Guest seconds a command may skip, or a suite between two lines of
# progress, before ordinary time returns.
BUDGET = 1800


def _budget_seconds(value: str) -> int:
    """argparse type for --timewarp-budget: whole seconds, 0 for none."""
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"not a whole number of seconds: {value!r}"
        ) from None
    if seconds < 0:
        raise argparse.ArgumentTypeError(f"negative budget {seconds}s")
    return seconds


def options(
    what: str, limited: str = "the command", more: str = ""
) -> tuple[Option, ...]:
    """--timewarp and --timewarp-budget for a command that skips the idle
    time of *what*.  The budget is for *limited*, and *more* is help."""
    return (
        Option(
            ("--timewarp",),
            spelling="switch",
            help=f"Skip the guest's idle time during {what}: a wait for a "
            "timer ends at once.  For a single VM, best one made with create "
            "--timewarp, and never for nodes that talk to each other.  The "
            "guest's date runs ahead until Lustre is unloaded, and times "
            f"taken in the guest are not real ones{more} (docs/TIMEWARP.md)",
        ),
        Option(
            ("--timewarp-budget",),
            type=_budget_seconds,
            metavar="SECONDS",
            help=f"With --timewarp: guest seconds {limited} may skip before "
            f"the clock returns to ordinary time (default {BUDGET}, 0 for no "
            "limit)",
        ),
    )


def notes(stderr: str | None) -> None:
    """Pass on what PUT_RIGHT said in an ssh whose stderr was kept."""
    for line in (stderr or "").splitlines():
        if "the guest's date was" in line or "the guest's clock right" in line:
            print(line, file=sys.stderr)


def ahead(name: str, said: str, then: str) -> None:
    """Say so if VM *name*'s date is ahead, by what AHEAD printed, and with
    *then* when it is put right."""
    for line in said.splitlines():
        if line.startswith("ltvm-ahead "):
            print(
                f"note: {name}'s date is {line.split()[1]}s ahead since a "
                f"command with --timewarp; {then}",
                file=sys.stderr,
            )


def check_guest(vm: VMInfo) -> None:
    """Raise RuntimeError, which says what to do instead, where a VM cannot
    have it."""
    if why := timewarp_nodes.not_alone(vm):
        raise RuntimeError(why)
    check(vm)


@dataclass
class Timewarp:
    """What one command of ltvm has of it: of() for its options, then any
    number of run(), then report() or record()."""

    vm: VMInfo
    # 0 is none.
    budget: int = BUDGET
    skipped: float = field(default=0.0, init=False)
    # Seconds that the guest's date is ahead now.
    ahead: float = field(default=0.0, init=False)
    ran_out: bool = field(default=False, init=False)
    # Something was not counted.
    incomplete: bool = field(default=False, init=False)

    @classmethod
    def of(cls, args: argparse.Namespace, name: str) -> Timewarp | None:
        """What a command on VM *name* was given, None without --timewarp.
        Raises CommandError where the VM cannot have it."""
        budget = getattr(args, "timewarp_budget", None)
        if not getattr(args, "timewarp", False):
            if budget is not None:
                raise CommandError("--timewarp-budget needs --timewarp")
            return None
        if not load_nodes(name, "vm", "cluster").single:
            raise CommandError(timewarp_nodes.refusal("a cluster"))
        vm = VMInfo.load(name)
        try:
            check_guest(vm)
            # The first time it takes a while, which no time limit is for.
            payload(vm, "")
        except RuntimeError as e:
            raise CommandError(str(e)) from e
        return cls(vm, BUDGET if budget is None else budget)

    def run(
        self,
        command: str,
        timeout: float,
        *,
        stream: IO[str] | None = None,
        check: Callable[[], None] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run *command* in the guest with the clock on, without standard
        input, and otherwise as run_ssh() does: the result has its output
        unless *stream* takes that, and status 255 if the guest went away.

        *timeout* is in real seconds.  When it is over, or at Ctrl-C, the
        command is stopped in the guest too.  *check* is called about once
        a second and may raise."""
        try:
            ran = run(self.vm, command, self.budget, timeout, stream, check)
        except NotOn as e:
            raise CommandError(f"--timewarp on {self.vm.name}: {e}") from e
        self.skipped += ran.skipped
        self.ahead = max(ran.ahead, 0 if ran.known else self.ahead)
        self.ran_out |= ran.ran_out
        self.incomplete |= not ran.known
        return ran.result

    def record(self) -> dict[str, Any]:
        """For --json."""
        return {
            "skipped_s": round(self.skipped, 3),
            "ahead_s": round(self.ahead, 3),
            "budget_s": self.budget,
            "ran_out": self.ran_out,
            **({"incomplete": True} if self.incomplete else {}),
        }

    def report(self) -> str:
        name = self.vm.name
        text = f"timewarp: skipped {self.skipped:.1f}s of {name}'s idle time"
        if self.incomplete:
            text += ", or more: the guest did not say"
        if self.ran_out:
            text += (
                f"; it ran on ordinary time after {self.budget}s of that "
                "(--timewarp-budget)"
            )
        if self.ahead >= 1:
            text += (
                f"; its date stays {self.ahead:.0f}s ahead until Lustre is "
                "unloaded"
            )
        if "nohz=on" not in self.vm.kernel_args.split():
            text += (
                "; a VM made with create --timewarp skips more, as no tick "
                "ends its waits"
            )
        return text
