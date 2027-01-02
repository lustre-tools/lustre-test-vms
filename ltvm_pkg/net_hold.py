"""Keep a paused guest from stopping the network of a whole Mac.

On macOS every VM's NICs are clients of one socket_vmnet, which writes
each frame to every client but its sender, and waits for each write.  A
QEMU whose guest is stopped keeps the next frame for the guest and reads
no more, so once its socket is full no VM on the host gets a packet until
the guest runs again.  Taking the link down after the stop is too late:
the frame that blocks it is there already.  Before the stop the guest
sees its cable pulled, and LNet marks the interface down.

So a hold goes on before QMP ``stop``: a filter-buffer on each such
netdev, which takes every frame QEMU reads, keeps up to 10000 of them
and drops the rest.  After ``cont`` it comes off, and what it kept goes
to the guest.  While the guest runs, a hold only delays its packets by
up to a millisecond, so one left on by a failure does little harm.  A
QEMU that starts stopped, to load a saved guest, starts with the hold
on (qemu_args).

Measured with 20 MB/s between two other VMs: a stop cut their 20 pings a
second to none, and under a hold all of them came back.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from typing import Any

from .processes import is_macos
from .vm_state import VMInfo

# Runs one QMP command of a VM, with its arguments.
Run = Callable[[str, dict[str, Any]], Any]

_LINKED = ("tcp", "softroce")
# Microseconds of the guest's clock between two deliveries.
_INTERVAL = 1000


def netdevs(vm: VMInfo) -> list[str]:
    """The netdevs of *vm* that carry a virtio-net NIC.  A passthrough,
    shmnet or shmrdma NIC has none."""
    ids = ["net0"]
    if vm.fork_network:
        ids.append("forklan")
    ids += [
        f"net{idx}" for idx, nic, _, _ in vm.extra_nics() if nic.type in _LINKED
    ]
    return ids


def _filters(vm: VMInfo) -> list[dict[str, Any]]:
    """The holds *vm* needs: none but on macOS, and none for a fork, whose
    networks are its own."""
    if not is_macos() or vm.fork_ram or vm.backend:
        return []
    return [
        {
            "qom-type": "filter-buffer",
            "id": f"hold-{netdev}",
            "netdev": netdev,
            "queue": "tx",
            "interval": _INTERVAL,
        }
        for netdev in netdevs(vm)
    ]


def qemu_args(vm: VMInfo) -> list[str]:
    """What starts *vm*'s QEMU with the hold on."""
    args = []
    for f in _filters(vm):
        rest = ",".join(f"{k}={v}" for k, v in f.items() if k != "qom-type")
        args += ["-object", f"{f['qom-type']},{rest}"]
    return args


def take(vm: VMInfo, run: Run) -> None:
    """Put the hold on, before a ``stop``.  One that is on stays on."""
    for f in _filters(vm):
        try:
            run("object-add", f)
        except RuntimeError as e:
            if "duplicate property" not in str(e):
                raise


def release(vm: VMInfo, run: Run) -> None:
    """Take the hold off, after a ``cont``."""
    for f in _filters(vm):
        # Not there, or QEMU is going away: the guest runs either way.
        with contextlib.suppress(OSError, RuntimeError):
            run("object-del", {"id": f["id"]})
