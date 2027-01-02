"""--timewarp: skip a VM's idle time while a command runs in it.

What the rest of ltvm asks about it is here, whichever command it is:
options() declares it, why_not() says whether a VM can have it, and
boot_args() what a VM that is to have it boots with.  Timewarp.of() is what
a command is to have, run() runs a shell command in the guest with it, and
report() and record() say what was skipped.

timewarp_module.py is how it is done, for a command and for a suite, whose
run.sh has lines of its own for it.
"""

from __future__ import annotations

import argparse
import contextlib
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
    by_default,
    capable,
    check,
    check_platform,
    clock_stats,
    guard_tripped,
    lock_lines,
    payload,
    reset_lines,
    run,
    run_line,
    same_args,
    stop_script,
    unpack,
)
from .timewarp_module import default_args as default_boot_args
from .timewarp_module import tickless_args as boot_args
from .vm_options import Option
from .vm_state import CommandError, VMInfo, VMNotFound, load_nodes

# What is the same however the time is skipped is below.  The rest is:
__all__ = [
    # What a guest boots with for it, and which can have it.
    "boot_args",
    "by_default",
    "capable",
    "check_platform",
    "default_boot_args",
    "same_args",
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
    what: str,
    limited: str = "the command",
    more: str = "",
    *,
    follows: bool = True,
) -> tuple[Option, ...]:
    """--timewarp and --timewarp-budget for a command that skips the idle
    time of *what*.  The budget is for *limited*, and *more* is help.  A
    command that *follows* does as its VM is set to without the option."""
    return (
        Option(
            ("--timewarp",),
            spelling="tristate" if follows else "switch",
            help=f"Skip the guest's idle time during {what}: a wait for a "
            "timer ends at once.  For a single VM only, "
            "never for nodes that talk to each other.  The guest's date "
            "runs ahead until Lustre is unloaded, and times taken in the "
            f"guest are not real ones{more} (docs/TIMEWARP.md)"
            + (
                ".  Default: as `ltvm vm timewarp` has set the VM"
                if follows
                else ""
            ),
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
                f"command with timewarp; {then}",
                file=sys.stderr,
            )


def check_guest(vm: VMInfo) -> None:
    """Raise RuntimeError, which says what to do instead, where a VM cannot
    have it."""
    if why := timewarp_nodes.not_alone(vm):
        raise RuntimeError(why)
    check(vm)


def one_vm(name: str) -> VMInfo:
    """The VM *name*.  Raises CommandError for a cluster, whose name many
    commands take as well."""
    if not load_nodes(name, "vm", "cluster").single:
        raise CommandError(timewarp_nodes.refusal("a cluster"))
    return VMInfo.load(name)


def why_not(vm: VMInfo) -> str:
    """Why *vm* cannot have it, and what to do instead, or ""."""
    try:
        check_guest(vm)
    except RuntimeError as e:
        return str(e)
    if capable(vm):
        return ""
    return (
        f"{vm.name} was created without what that needs, with --no-timewarp "
        "or by an older ltvm: create it again with `ltvm create --timewarp`"
    )


@dataclass
class Timewarp:
    """What one command of ltvm has of it: of() for its options, then any
    number of run(), then report() or record()."""

    vm: VMInfo
    # 0 is none.
    budget: int = BUDGET
    # By its option.  Otherwise the VM is set to have it, and the command
    # runs on ordinary time where it cannot.
    asked: bool = True
    skipped: float = field(default=0.0, init=False)
    # Seconds that the guest's date is ahead now.
    ahead: float = field(default=0.0, init=False)
    ran_out: bool = field(default=False, init=False)
    # Something was not counted.
    incomplete: bool = field(default=False, init=False)
    ran: bool = field(default=False, init=False)
    off: bool = field(default=False, init=False)

    @classmethod
    def of(
        cls, args: argparse.Namespace, name: str, *, any_vm: bool = False
    ) -> Timewarp | None:
        """What a command on *name* has: what its option says, and without
        one what the VM is set to.  None is ordinary time.

        Raises CommandError where the option asks for what the VM cannot
        have.  *any_vm* lets it have a VM that was not created for it, which
        then skips less."""
        asked = getattr(args, "timewarp", None)
        budget = getattr(args, "timewarp_budget", None)
        vm = None
        if asked:
            vm = one_vm(name)
        elif asked is None:
            with contextlib.suppress(VMNotFound):
                vm = VMInfo.load(name)
        if vm is None or not (asked or vm.timewarp):
            if budget is not None:
                raise CommandError("--timewarp-budget needs --timewarp")
            return None
        warp = cls(vm, BUDGET if budget is None else budget, bool(asked))
        why = why_not(vm)
        try:
            if why and any_vm and asked:
                check_guest(vm)
                print(f"note: it skips less: {why}", file=sys.stderr)
            elif why:
                raise RuntimeError(why)
            # The first time it takes a while, which no time limit is for.
            payload(vm, "")
        except RuntimeError as e:
            if asked:
                raise CommandError(str(e)) from e
            warp.give_up(str(e))
            return None
        return warp

    def give_up(self, why: str) -> None:
        """Ordinary time from here on, where the VM's setting is all that
        asks for another."""
        self.off = True
        print(
            f"note: {self.vm.name} runs this on ordinary time, though "
            f"timewarp is on for it: {why}",
            file=sys.stderr,
        )

    def run(
        self,
        command: str,
        timeout: float,
        *,
        stream: IO[str] | None = None,
        check: Callable[[], None] | None = None,
    ) -> subprocess.CompletedProcess[str] | None:
        """Run *command* in the guest with the clock on, without standard
        input, and otherwise as run_ssh() does: the result has its output
        unless *stream* takes that, and status 255 if the guest went away.
        None is for the caller to run it on ordinary time: see *asked*.

        *timeout* is in real seconds.  When it is over, or at Ctrl-C, the
        command is stopped in the guest too.  *check* is called about once
        a second and may raise."""
        if self.off:
            return None
        try:
            ran = run(self.vm, command, self.budget, timeout, stream, check)
        except NotOn as e:
            if not self.asked:
                self.give_up(str(e))
                return None
            raise CommandError(f"--timewarp on {self.vm.name}: {e}") from e
        self.ran = True
        self.skipped += ran.skipped
        if ran.known:
            self.ahead = ran.ahead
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
        """A line for people, or "" if nothing ran with it."""
        name = self.vm.name
        if not self.ran:
            return ""
        if self.incomplete:
            text = f"timewarp: {name} did not say how much it skipped"
        else:
            text = (
                f"timewarp: skipped {self.skipped:.1f}s of {name}'s idle time"
            )
        if not self.asked:
            text += " (it is on for this VM)"
            if self.skipped >= 0.05 or self.incomplete:
                text += (
                    ", so times taken there are not real; --no-timewarp is "
                    "ordinary time"
                )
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
        return text

    def say(self) -> None:
        """Print report() on stderr."""
        if text := self.report():
            print(text, file=sys.stderr)
