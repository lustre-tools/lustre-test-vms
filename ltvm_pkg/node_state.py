"""What state a VM is in: the one answer of `ltvm list`, `cluster list`
and `cluster status`, for a VM here or on another host."""

from __future__ import annotations

from dataclasses import dataclass

from . import remote_host, vm_power
from .processes import is_running
from .vm_state import VMInfo, VMNotFound

_SHOWN = {"up": "running", "down": "stopped"}


@dataclass(frozen=True)
class NodeState:
    """*state* is "up" or "down", by whether it has a QEMU; "missing" or
    "corrupt", by its record; or "unknown", when its host gives no answer.

    *paused* says why a guest that is up does not run: "off", or QEMU's run
    state ("io-error", "paused").  None also when QEMU cannot be asked.
    """

    state: str
    paused: str | None = None
    vm: VMInfo | None = None
    error: str = ""

    def __str__(self) -> str:
        return self.paused or _SHOWN.get(self.state, self.state)


def of(vm: VMInfo) -> NodeState:
    host = remote_host.host_of(vm)
    if host:
        state, paused = remote_host.state(vm.name, host)
        return NodeState(state, paused, vm)
    if not is_running(vm):
        return NodeState("down", vm=vm)
    # QEMU keeps its process when it pauses a guest (a full disk under it)
    # and while the power is off, so ask QEMU itself.
    from .vm_commands import run_state

    now = run_state(vm)
    paused = None if now == "running" else now
    return NodeState("up", "off" if paused == vm_power.OFF else paused, vm)


def of_name(name: str) -> NodeState:
    """A record that does not load is a state too: one damaged file must
    not hide the other VMs of a listing."""
    try:
        vm = VMInfo.load(name)
    except VMNotFound:
        return NodeState("missing")
    except ValueError as e:
        return NodeState("corrupt", error=str(e))
    return of(vm)
