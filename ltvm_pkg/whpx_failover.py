"""Freezing and recovering a WHPX primary for `ltvm cluster failover`.

SIGSTOP does not reach a Windows QEMU, so the guest is stopped over QMP
with its clock running, and comes back through a reset.
"""

from __future__ import annotations

import sys
import time
from typing import Any

from . import whpx
from .processes import die
from .qemu_run import kill_qemu
from .vm_state import VMInfo


def _qmp(
    vm: VMInfo, command: str, *, timeout: float = 5, **arguments: Any
) -> Any:
    from .vm_commands import qmp_execute

    return qmp_execute(
        vm.socket_path, command, arguments or None, timeout=timeout
    )


def _link_up(vm: VMInfo) -> None:
    from .cluster_failover import _NETDEV

    _qmp(vm, "set_link", name=_NETDEV, up=True)


def check_freeze(primary: VMInfo, client: VMInfo) -> None:
    if whpx.uses_tcg(primary.arch):
        die("--how freeze needs WHPX acceleration on the Windows backend")
    if primary.name == client.name:
        die("--how freeze needs the first client on a node that stays up")


def freeze(vm: VMInfo, timeout: int) -> None:
    """Stop *vm*, whose link is already down."""
    try:
        _qmp(vm, "x-stop-keep-clock-running", timeout=timeout)
    except (OSError, RuntimeError) as exc:
        _qmp(vm, "cont")
        _link_up(vm)
        die(f"cannot freeze {vm.name}; nothing moved: {exc}")


def _reset_paused(vm: VMInfo, timeout: int) -> None:
    _qmp(vm, "system_reset")
    deadline = time.monotonic() + min(timeout, 10)
    while (left := deadline - time.monotonic()) > 0:
        state = _qmp(vm, "query-status", timeout=min(5, left))["status"]
        # QEMU enters prelaunch after the asynchronous cold reset completes.
        if state == "prelaunch":
            _qmp(vm, "cont")
            return
        if state != "paused":
            raise RuntimeError(f"unexpected QMP state after reset: {state}")
        time.sleep(min(0.1, left))
    raise RuntimeError("QEMU did not confirm the reset")


def recover(vm: VMInfo, timeout: int, *, frozen: bool) -> bool:
    """Bring a running *vm* back from a fault. False when its QEMU had to
    be stopped and needs a start."""
    recovering = frozen
    try:
        state = _qmp(vm, "query-status")["status"]
        recovering = frozen or state in ("paused", "prelaunch")
        if state == "prelaunch":
            _qmp(vm, "cont")
        elif state == "paused":
            _reset_paused(vm, timeout)
        elif frozen:
            raise RuntimeError(f"expected paused QEMU, found {state}")
    except (OSError, RuntimeError) as exc:
        if not recovering:
            raise
        print(
            f"{vm.name}: reset failed, restarting QEMU: {exc}",
            file=sys.stderr,
        )
        kill_qemu(vm)
        return False
    _link_up(vm)
    return True
