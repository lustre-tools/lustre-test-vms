"""`ltvm vm exec`: run a command in a guest.

Apart from vm_commands.py so that it loads little: it is the command that
runs most often, and it waits for everything that is imported here."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import select
import shlex
import stat
import struct
import subprocess
import sys
import termios
from typing import Any, NoReturn

from . import remote_host, timewarp, vm_claim
from .processes import is_running
from .vm_net import run_ssh, ssh_never_connected
from .vm_state import (
    EXIT_ERROR,
    EXIT_TIMEOUT,
    EXIT_UNREACHABLE,
    CommandError,
    VMInfo,
)


def _die_on_stdout(msg: str, code: int = EXIT_ERROR) -> NoReturn:
    """die(), for a command whose --json error is a line on stdout."""
    raise CommandError(msg, code, json_line="stdout")


def cmd_exec(args: argparse.Namespace) -> int:
    if not args.exec_command:
        _die_on_stdout("vm exec requires a command to run")
    if (first := args.exec_command[0]).startswith("-"):
        _die_on_stdout(
            f"vm exec: options go before the VM's name, not after it: {first}"
        )
    vm_claim.require(args.name, "run commands on")
    use_json = bool(getattr(args, "json", False))
    command = remote_command(args.exec_command)
    warp = timewarp.Timewarp.of(args, args.name)
    if warp and (why := _reads_stdin(warp.asked)):
        if warp.asked:
            _die_on_stdout(f"--timewarp: {why}")
        warp.give_up(why)
    r, why = exec_on(
        VMInfo.load(args.name),
        command,
        args.timeout,
        use_json=use_json,
        warp=warp,
    )
    if warp:
        warp.say()
        if warp.ran:
            r["timewarp"] = warp.record()
    if why and not (use_json and r["timed_out"]):
        _die_on_stdout(why, r["rc"])
    if use_json:
        doc = {"name": args.name, "command": command, **r}
        print(json.dumps(doc, indent=2))
    return int(r["rc"])


def _reads_stdin(certain: bool) -> str:
    """Why the command may need our standard input, which ssh passes on and
    a detached command cannot have, or "".  A pipe that is open and empty
    may yet be written to; *certain* lets that pass."""
    try:
        st = os.fstat(0)
        if stat.S_ISREG(st.st_mode):
            waiting = st.st_size > os.lseek(0, 0, os.SEEK_CUR)
            closed = not waiting
        elif stat.S_ISFIFO(st.st_mode) or stat.S_ISSOCK(st.st_mode):
            n = struct.unpack("i", fcntl.ioctl(0, termios.FIONREAD, bytes(4)))
            waiting = n[0] > 0
            # At its end it can be read, and has nothing.
            closed = not waiting and bool(select.select([0], [], [], 0)[0])
        else:
            return ""
    except (OSError, ValueError):
        return ""
    if closed or (certain and not waiting):
        return ""
    return (
        "the command would not get its standard input (</dev/null says "
        "that it needs none)"
    )


def remote_command(argv: list[str]) -> str:
    """One argument is a command line the user already quoted; several
    are an argv, which has to survive the remote shell's re-parse."""
    return argv[0] if len(argv) == 1 else shlex.join(argv)


def exec_on(
    vm: VMInfo,
    command: str,
    timeout: int,
    *,
    use_json: bool,
    warp: timewarp.Timewarp | None = None,
) -> tuple[dict[str, Any], str]:
    """Run *command* on *vm* for `vm exec` and `cluster exec`: what their
    JSON says about it, and why ltvm gave up, or "".  Without *use_json*
    the output goes to the terminal as it comes, with the hint."""

    def gave_up(rc: int, why: str) -> tuple[dict[str, Any], str]:
        timed_out = rc == EXIT_TIMEOUT
        r = {"rc": rc, "timed_out": timed_out, "stdout": "", "stderr": why}
        return r, why

    # A cluster node on another host has no QEMU here: ssh, which goes
    # through that host, finds out whether it is up.
    if not remote_host.host_of(vm) and not is_running(vm):
        return gave_up(EXIT_UNREACHABLE, f"VM '{vm.name}' not running")
    stream = None if use_json else sys.stdout
    try:
        r = warp.run(command, timeout, stream=stream) if warp else None
        if r is None:
            # The command gets our standard input.
            r = run_ssh(
                vm.ssh_host, command, timeout=timeout, stream=stream, stdin=0
            )
    except subprocess.TimeoutExpired:
        return gave_up(EXIT_TIMEOUT, f"timeout after {timeout}s")
    hint = _connection_lost_hint(vm.name, r.returncode, r.stderr)
    if hint and not use_json:
        print(hint, file=sys.stderr)
    return {
        "rc": r.returncode,
        "timed_out": False,
        "stdout": r.stdout or "",
        "stderr": r.stderr or "",
        **({"hint": hint} if hint else {}),
    }, ""


def _connection_lost_hint(
    name: str, returncode: int, stderr: str | None
) -> str:
    """What to look at when ssh lost a guest mid-command, or "".

    A guest that panics (an LBUG) drops the connection with nothing but
    ssh's 255, which read as a command that ended silently.
    """
    if returncode != 255 or ssh_never_connected(returncode, stderr):
        return ""
    return (
        f"ssh lost the connection to {name} mid-command; if the guest "
        f"crashed, `ltvm vm console-log {name}` shows the panic and "
        f"`ltvm vm crash-collect {name}` collects the vmcore"
    )
