"""Cut a running VM's power and give it back, through QEMU.

Off stops every vCPU at once, resets the machine and takes its links
down, all in the QEMU process that is there.  The guest runs nothing on
the way out: no panic path, no flush, no FIN or reset to its peers.  The
reset comes with off, not with on, so what the guest was doing is gone
the moment it is off: whatever resumes that QEMU gets a fresh boot, never
a server that wakes up holding targets its partner has taken over.

Keeping the process is what lets a node come back every time: its memory
stays admitted, its disks, addresses and console stay open, and a suite
queue's fork stays a fork.  QEMU says "prelaunch" of a machine that was
reset and not started, which is how the state is known; nothing else
records it.

What this does not model is a disk's volatile write cache.  QEMU ends the
requests it has already taken, and the host keeps what was written, so a
write that the disk acknowledged survives whether the guest flushed it or
not.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import time
from collections.abc import Iterator
from typing import Any

from . import remote_host, vm_claim
from .qmp import Qmp
from .vm_state import CommandError, VMInfo

# QEMU's run state of a machine that was reset and not started.
OFF = "prelaunch"
# States in which QEMU is moving the machine's memory: a reset would
# spoil what is being saved or loaded.
_BUSY = (
    "colo",
    "finish-migrate",
    "inmigrate",
    "postmigrate",
    "restore-vm",
    "save-vm",
)
# A loaded host can take a while to end the requests in flight.
_TIMEOUT = 30.0
_LINKED = ("tcp", "softroce")


class PowerError(RuntimeError):
    """The VM's power could not be changed or read."""


def _netdevs(vm: VMInfo) -> list[str]:
    """The netdevs whose link set_link moves.  A passthrough, shmnet or
    shmrdma NIC has none here: the reset stops the device itself."""
    ids = ["net0"]
    if vm.fork_network:
        ids.append("forklan")
    ids += [
        f"net{idx}" for idx, nic, _, _ in vm.extra_nics() if nic.type in _LINKED
    ]
    return ids


class _Machine:
    """One QMP connection to a VM.  QEMU serves one client at a time, so
    holding it also keeps two power changes of a VM apart."""

    def __init__(self, vm: VMInfo) -> None:
        self.vm = vm
        self.tag = f"ltvm-power-{os.getpid()}"
        self.qmp = Qmp(vm.socket_path, _TIMEOUT, tag=self.tag)

    def run(self, command: str, **arguments: Any) -> Any:
        frame = self.qmp.request(
            command, arguments or None, f"{self.tag}-{command}", _TIMEOUT
        )
        if "error" in frame:
            why = frame["error"].get("desc", frame["error"])
            raise PowerError(f"{self.vm.name}: QMP {command}: {why}")
        return frame["return"]

    def state(self) -> str:
        return str(self.run("query-status")["status"])

    def links(self, up: bool) -> None:
        for netdev in _netdevs(self.vm):
            self.run("set_link", name=netdev, up=up)


@contextlib.contextmanager
def _machine(vm: VMInfo) -> Iterator[_Machine]:
    from .qemu_run import is_running

    if not is_running(vm):
        raise PowerError(f"{vm.name} has no QEMU running: ltvm start {vm.name}")
    try:
        machine = _Machine(vm)
        with contextlib.closing(machine.qmp):
            yield machine
    except PowerError:
        raise
    except (OSError, RuntimeError, ValueError) as e:
        raise PowerError(f"{vm.name}: QEMU does not answer: {e}") from e


def is_off(vm: VMInfo) -> bool:
    """Whether *vm* has a QEMU whose machine is powered off.  False when
    it cannot be asked."""
    from .vm_commands import run_state

    return run_state(vm) == OFF


def state(vm: VMInfo) -> str:
    """ "on", "off" or, for a guest QEMU has paused, its run state."""
    with _machine(vm) as machine:
        now = machine.state()
    return {"running": "on", OFF: "off"}.get(now, now)


def off(vm: VMInfo) -> None:
    """Cut *vm*'s power.  Nothing to do when it is off already."""
    with _machine(vm) as machine:
        now = machine.state()
        if now in _BUSY:
            raise PowerError(f"{vm.name} is being saved or loaded ({now})")
        if now != OFF:
            machine.run("stop")
            machine.run("system_reset")
            # QEMU replies before its main loop does the reset.
            deadline = time.monotonic() + _TIMEOUT
            while (now := machine.state()) != OFF:
                if time.monotonic() > deadline:
                    raise PowerError(
                        f"{vm.name}: QEMU did not reset the machine (state "
                        f"{now})"
                    )
                time.sleep(0.02)
        # A stopped QEMU leaves its packets queued: the next boot would
        # get them, and on macOS they hold up every VM on the switch.
        machine.links(up=False)


def on(vm: VMInfo) -> None:
    """Give *vm* its power back; it boots.  Returns without waiting for
    the boot, as a power switch does, and does nothing to one that is on."""
    with _machine(vm) as machine:
        now = machine.state()
        if now == "running":
            return
        if now != OFF:
            raise PowerError(
                f"{vm.name} is not off: QEMU has paused it (state {now})"
            )
        machine.links(up=True)
        machine.run("cont")


def switch(vm: VMInfo, action: str) -> None:
    """off or on, on whichever host runs *vm*."""
    host = remote_host.host_of(vm)
    if not host:
        (off if action == "off" else on)(vm)
        return
    try:
        r = remote_host.run_host_ltvm(
            host, ["vm", "power", vm.name, action], timeout=2 * _TIMEOUT
        )
    except subprocess.TimeoutExpired:
        raise PowerError(f"{vm.name}: no answer from {host}") from None
    if r.returncode != 0:
        said = (r.stderr or r.stdout).strip()[-500:]
        raise PowerError(f"{vm.name} on {host}: {said}")


def cmd_power(args: argparse.Namespace) -> int:
    """`ltvm vm power NAME [status|off|on]`, on the VM's own host."""
    from .vm_commands import _in_hand

    vm = VMInfo.load(args.name)
    action = args.action
    try:
        if action == "status":
            now = state(vm)
        else:
            vm_claim.require(vm.name, f"power {action}")
            with _in_hand([vm.name], "power"):
                switch(vm, action)
            now = action
    except PowerError as e:
        raise CommandError(str(e), json_line="stdout") from e
    if args.json:
        print(json.dumps({"name": vm.name, "power": now}))
    else:
        print(f"{vm.name}: {now}")
    return 0
