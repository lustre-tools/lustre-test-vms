"""The processes ltvm runs, and whether a VM's QEMU is one that lives.

Apart from qemu_run.py because nearly every command needs this much, and
loading what starts a QEMU takes longer than many of them run."""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any, NoReturn

from .vm_state import EXIT_ERROR, VMInfo


def is_macos() -> bool:
    return platform.system() == "Darwin"


def run(
    cmd: list[str] | str, **kwargs: Any
) -> subprocess.CompletedProcess[Any]:
    """Run a command, return CompletedProcess."""
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    return subprocess.run(cmd, **kwargs)


def die(msg: str, code: int = EXIT_ERROR) -> NoReturn:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def argv(pid: int) -> list[bytes]:
    """*pid*'s command line, or [] where it cannot be read: gone, or on
    macOS another user's."""
    if is_macos():
        from . import mac_host

        return [os.fsencode(a) for a in mac_host.argv(pid)]
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return []


def is_running(vm: VMInfo) -> bool:
    """True iff vm.pid is alive AND points at a qemu process for this VM.

    We check /proc/<pid>/comm directly rather than `os.kill(pid, 0)`:

      * /proc/<pid>/comm is world-readable on standard Linux so an
        unprivileged `ltvm list` correctly sees a root-owned qemu
        as running.  `os.kill(pid, 0)` against another user's pid
        returns EPERM (OSError), which previously made `ltvm list`
        claim "stopped" for every VM to a non-root caller.
      * The /proc read doubles as the PID-reuse guard the old
        implementation added os.kill for: if pid was reused by an
        unrelated process, comm won't start with "qemu-system" and
        we correctly return False.  cmd_doctor / cmd_ensure keep
        working across host reboots.

    The Linux comm field is truncated to 15 chars (TASK_COMM_LEN-1)
    so we substring-match "qemu-system" rather than equality-test.

    comm alone only rules out reuse by a *non-QEMU* process, which is
    not enough: after a host reboot without `ltvm stop`, PIDs restart
    low and so do the stale PIDs left in .info files, so VM A's stale
    pid can land on VM B's live QEMU.  `ltvm list` then shows A
    running, `ltvm start A` says "already running" and never boots it,
    and `ltvm stop A` / `ltvm destroy A` SIGTERMs -- then SIGKILLs --
    B's QEMU while tearing down A's artifacts.  QEMU is launched with
    ``-name <vm.name>``, so the command line carries the identity;
    check it.  If the command line can't be read we fall back to the
    comm check rather than regress `ltvm list` for an unprivileged
    caller.

    A VM whose .info says PID=0 is checked against its pidfile too: QEMU
    holds that file while it runs, so a live QEMU named there was
    recorded as stopped by mistake (a stop whose signal never landed).
    Its pid is adopted into *vm*, in memory only, so that list shows it,
    stop kills it and start refuses rather than tripping on the lock.
    """
    if vm.pid > 0:
        return _qemu_pid_is(vm.pid, vm.name)
    pid = _pidfile_pid(vm)
    if pid > 0 and _qemu_pid_is(pid, vm.name):
        vm.pid = pid
        return True
    return False


def may_be_running(vm: VMInfo) -> bool:
    """is_running(), for who removes what a VM runs on: a process that
    this user may not look at counts.  /proc can be mounted so that the
    processes of others are hidden (hidepid)."""
    if is_running(vm):
        return True
    pid = vm.pid if vm.pid > 0 else _pidfile_pid(vm)
    if pid <= 0:
        # QEMU makes its pidfile 0600.
        return vm.pid_path.exists() and not os.access(vm.pid_path, os.R_OK)
    return (
        not is_macos()  # where ps shows them all
        and _pid_alive(pid)
        and not os.access(f"/proc/{pid}/comm", os.R_OK)
    )


def _pidfile_pid(vm: VMInfo) -> int:
    try:
        return int(vm.pid_path.read_text().strip())
    except (OSError, ValueError):
        return 0


def _qemu_pid_is(pid: int, name: str) -> bool:
    """Is *pid* a live QEMU launched for the VM called *name*?"""
    if is_macos():
        # Only args=, not comm=: macOS truncates comm to 16 characters
        # *including the directory*, so /opt/qemu/bin/qemu-system-aarch64
        # came back as "/opt/qemu/bin/qe" and every running VM -- whose
        # root-owned QEMU the caller cannot signal to check otherwise --
        # was listed as stopped.  argv[0] carries the whole path.
        try:
            r = subprocess.run(
                ["ps", "-p", str(pid), "-o", "args="],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return False
        if r.returncode != 0:
            return False
        ps_args = r.stdout.split()
        if not ps_args:
            return False
        if not Path(ps_args[0]).name.startswith("qemu-system"):
            return False
        return _cmdline_names_vm(ps_args, name, strict=False)
    try:
        comm = Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return False
    if not comm.startswith("qemu-system"):
        return False
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        # Unreadable: keep the pre-identity behavior rather than
        # reporting a live VM as stopped.
        return True
    parts = [a.decode(errors="replace") for a in argv.split(b"\0") if a]
    if not parts:
        # Zombie or otherwise empty cmdline: no identity information,
        # so don't call a live VM stopped.
        return True
    return _cmdline_names_vm(parts, name, strict=True)


def _cmdline_names_vm(argv: list[str], name: str, *, strict: bool) -> bool:
    """True if *argv* is a QEMU invocation for the VM called *name*.

    Matches the ``-name <name>`` pair launch_qemu passes.  When the
    argv carries no ``-name`` at all we cannot tell (``strict=False``
    for the macOS ``ps`` path, whose output may be truncated), so we
    accept rather than declare a running VM stopped.
    """
    for i, arg in enumerate(argv):
        if arg == "-name":
            return i + 1 < len(argv) and argv[i + 1] == name
        if arg.startswith("-name="):
            return arg.split("=", 1)[1] == name
    return not strict


def _pid_alive(pid: int) -> bool:
    """Is *pid* still around?

    EPERM means the process exists but belongs to another uid -- the
    normal case for an unprivileged `ltvm stop` against a QEMU started
    by `sudo ltvm create`.  Treating it as "gone" (which a bare
    `except OSError: break` does) made kill_qemu report a clean
    shutdown while QEMU kept running, then mark the VM stopped and
    delete its TAP, leaving an unreachable orphan that `ltvm destroy`
    would not kill and whose overlay it would unlink underneath.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True
