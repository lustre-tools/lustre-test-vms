"""Starting VMs: check each, wait until the host has room for all of them
(admission), claim what no other start may take, and start their QEMUs.

A start holds its VMs (launch_hold) from the moment admission lets them
through until their QEMUs' pids are recorded, so starts overlap.
qemu_run builds the command line and runs QEMU; whpx_launch does the
same for a Windows one.
"""

from __future__ import annotations

import contextlib
import socket
import sys
from collections.abc import Sequence
from pathlib import Path

from . import (
    admission,
    bridge_addresses,
    fork_net,
    host_nics,
    interrupts,
    l3_bind,
    launch_hold,
    qemu_run,
    vcpu_pin,
    whpx_launch,
)
from .host_setup import is_macos
from .vm_state import VMInfo, VMNotFound


def launch_qemu(
    vm: VMInfo,
    *,
    wait_seconds: int = 0,
    incoming: bool = False,
    plans: dict[str, whpx_launch.Launch] | None = None,
    kept: bool = False,
) -> None:
    """Launch QEMU for an existing VM. Recreates TAP device.

    A host whose memory budget cannot take the VM is refused at once, or
    with ``wait_seconds`` waited on for up to that long.  ``incoming``
    starts it paused, waiting for a memory snapshot to be loaded
    (mem_snapshot).  ``kept`` says the caller holds its room (keep_room),
    so nothing is checked.
    """
    launch_together(
        [vm],
        wait_seconds=wait_seconds,
        incoming=incoming,
        plans=plans,
        kept=kept,
    )


def _launchable(vm: VMInfo, incoming: bool) -> bool:
    """Check *vm* before the launch lock; False when it already runs."""
    if qemu_run.is_running(vm):
        print(f"VM '{vm.name}' is already running", file=sys.stderr)
        return False

    if not vm.overlay_path.exists():
        qemu_run.die(f"overlay missing for '{vm.name}'")

    from .image_store import check_backing
    from .kernel_store import check_kernel

    refusal = check_backing(vm) or check_kernel(vm)
    if refusal:
        qemu_run.die(refusal)

    if is_macos():
        from .host_setup import ensure_socket_vmnet_running

        try:
            ensure_socket_vmnet_running()
        except RuntimeError as e:
            qemu_run.die(str(e))

    if vm.backend:
        return True

    if vm.fork_mb and not incoming:
        # Nothing of the template's RAM is left to share.
        vm.fork_mb = vm.mem
        vm._update_fields({"FORK_MB": str(vm.fork_mb)})

    # Outside the launch lock, which every user's starts share: the
    # daemon may have to be built first.
    qemu_run._shmrdma_preflight(vm)
    return True


def _refuse_started(vms: Sequence[VMInfo]) -> None:
    """Refuse a VM another ltvm started since _launchable looked."""
    for vm in vms:
        with contextlib.suppress(VMNotFound):
            if qemu_run.is_running(VMInfo.load(vm.name)):
                qemu_run.die(f"VM '{vm.name}' is already running")


def _claim(vm: VMInfo, loads: dict[int, float]) -> qemu_run._Place:
    """Choose what no other start may choose too, and record it, under
    the launch lock with *vm* held."""
    pin = vcpu_pin.plan_for(vm, loads)
    l3 = l3_bind.plan_for(vm, loads) if pin is None else None
    pin_cpus = vcpu_pin.format_cpulist(pin.cpus) if pin else ""
    l3_cpus = vcpu_pin.format_cpulist(l3.cpus) if l3 else ""
    fields = {}
    if vm.pid:
        # Of a QEMU that is gone: with 0, is_running finds the new one by
        # its pidfile if this process dies before it records the pid.
        vm.pid = 0
        fields["PID"] = "0"
    if pin_cpus != vm.pin_cpus:
        vm.pin_cpus = fields["PIN_CPUS"] = pin_cpus
    if l3_cpus != vm.l3_cpus:
        vm.l3_cpus = fields["L3_CPUS"] = l3_cpus
    if vm.fork_ram:
        taken = {
            port
            for o in admission._running_vms(skip=vm.name)
            if not o.pid
            for port in (o.ssh_port, o.command_port)
        }
        vm.ssh_port = _free_port(taken)
        vm.command_port = _free_port({*taken, vm.ssh_port})
        fields["SSH_PORT"] = str(vm.ssh_port)
        fields["COMMAND_PORT"] = str(vm.command_port)
    if fields:
        vm._update_fields(fields)
    return qemu_run._Place(pin, l3)


def _free_port(taken: set[int]) -> int:
    """A free TCP port but *taken*, which starting QEMUs have yet to bind."""
    while True:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = int(listener.getsockname()[1])
        if port not in taken:
            return port


def _fork_lan(
    vm: VMInfo, incoming: bool, fds: list[int]
) -> contextlib.AbstractContextManager[object]:
    """What *vm*'s QEMU connects to as a fork, up until it has."""
    if vm.fork_ram and vm.shared_ram and not vm.fork_network:
        return fork_net.own(vm, fds)
    if vm.fork_network and vm.fork_mb and not incoming:
        return fork_net.rejoin(vm.fork_lan, shared=vm.shared_ram)
    # Whoever started its cluster has the network up.
    return contextlib.nullcontext()


def launch_together(
    vms: Sequence[VMInfo],
    *,
    wait_seconds: int = 0,
    incoming: bool = False,
    waits: dict[str, float] | None = None,
    plans: dict[str, whpx_launch.Launch] | None = None,
    ram: dict[str, Path] | None = None,
    kept: bool = False,
) -> None:
    """launch_qemu for all of *vms* or, while the host has no room for
    all of them, none: clusters that each held some of their nodes would
    wait on each other for the rest.  Adds the seconds spent waiting to
    *waits*, by reason.  *ram* names, by VM, the file that is the RAM of a
    fork with shared RAM or a freshly forked cluster node."""
    vms = [vm for vm in vms if _launchable(vm, incoming)]
    if any(vm.backend for vm in vms):
        vms = whpx_launch.launch_ours(vms, wait_seconds, incoming, plans or {})
    if not vms:
        return

    with contextlib.ExitStack() as holds:

        def take(loads: dict[int, float]) -> list[qemu_run._Place]:
            holds.enter_context(launch_hold._older_kept_out())
            if not kept:
                try:
                    holds.enter_context(launch_hold.hold(v.name for v in vms))
                except launch_hold.Starting as exc:
                    qemu_run.die(str(exc))
            _refuse_started(vms)
            return [_claim(v, loads) for v in vms]

        places = admission._admit(
            vms,
            take,
            wait_seconds=wait_seconds,
            waits=waits,
            admitted=lambda: kept or admission.reserved(vms),
        )
        if len(vms) > 1:
            bridge_addresses.probe_starts(vms)
        for v, place in zip(vms, places, strict=True):
            # An interrupt waits until the record has its pid.
            with (
                interrupts.deferred(),
                host_nics.Ports() as ports,
                _fork_lan(v, incoming, ports.fds),
            ):
                qemu_run._start_qemu(
                    v,
                    incoming=incoming,
                    ram=(ram or {}).get(v.name),
                    place=place,
                    ports=ports,
                )
