"""Starts a WHPX guest: a Windows QEMU launched from WSL2.

vm_launch.launch_together checks what every backend shares (the overlay,
its image, the kernel) and hands its WHPX VMs to launch_ours() here. The command
line is separate from the native one in qemu_run._start_qemu: a change
there does not reach WHPX guests.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import (
    admission,
    bridge_addresses,
    disk_floor,
    disk_reserve,
    guest_reclaim,
    host_dump,
    host_wait,
    launch_hold,
    p2pmem,
    page_reporting,
    qemu_run,
    queue_share,
    whpx,
    whpx_placement,
)
from .nic_spec import speed_device_opts
from .vm_state import VMInfo


@dataclass(frozen=True)
class Launch:
    """What prepare() worked out before the launch lock is taken."""

    accel: str
    boot_args: str
    kernel: str
    disk_args: list[str]
    standalone_pipe: str
    shm_endpoints: dict[str, tuple[str, int]]
    ram_dir: Path | None = None


def prepare(vm: VMInfo) -> Launch:
    if problem := whpx.host_problem():
        raise whpx.WhpxError(problem)
    whpx.ensure_qemu()
    if problem := whpx.vm_problem(vm):
        raise whpx.WhpxError(problem)
    if vm.shared_ram:
        qemu_run._shmrdma_preflight(vm)
    boot_args = qemu_run._boot_args(
        vm,
        clock="",
        memory=guest_reclaim.kernel_args(vm)
        + " sysctl.net.ipv4.conf.all.arp_notify=1",
    )
    if not vm.kernel:
        raise whpx.WhpxError(
            f"VM '{vm.name}' has no kernel path set. Recreate with --target"
        )
    whpx.qmp_port(vm)
    kernel = whpx.win_path(whpx.cached_kernel(vm.kernel))
    disk_args = qemu_run.data_disk_args(vm) + qemu_run.nvme_disk_args(vm)
    _check_pi_disks(vm)
    standalone_pipe = "" if vm.shmrdma == "auto" else vm.shmrdma
    shm_sockets = {nic.socket for nic in vm.nics if nic.on_switch}
    if vm.shmrdma:
        shm_sockets.add(standalone_pipe)
    shm_endpoints = {
        sock: whpx.ensure_shmrdmad(sock) for sock in sorted(shm_sockets)
    }
    whpx.prepare_memory_check()
    return Launch(
        whpx.accel(disable_nesting=vm.disable_nesting, arch=vm.arch),
        boot_args,
        kernel,
        disk_args,
        standalone_pipe,
        shm_endpoints,
        whpx.file_ram_dir(),
    )


def _check_pi_disks(vm: VMInfo) -> None:
    if not vm.ost_pi:
        return
    for n in range(1, vm.ost_disks + 1):
        disk = vm.disk_path(vm.mdt_disks + n)
        with disk.open("rb") as image:
            if image.read(4) != b"QFI\xfb":
                qemu_run.die(
                    f"{disk}: WHPX NVMe PI requires a qcow2 disk. Recreate the VM."
                )


def ram_room(
    directory: Path, requests: dict[str, tuple[Path, int]]
) -> disk_floor.Room | None:
    """Check backing allocations beyond the RAM already reserved for
    these nodes. Call with host_lock held until QEMU records its PID."""
    s = disk_reserve.scan(directory)
    new = []
    for name, (path, size) in requests.items():
        old_path, old_size = s.ram.get(name, (path, 0))
        if (disk_floor.device_of(old_path) or old_path) == (
            disk_floor.device_of(path) or path
        ):
            size -= old_size
        if size > 0:
            new.append((path, size))
    if not new:
        return None
    s.keep_only(path for path, _ in new)
    return disk_floor.room(
        disk_floor.floor_of({}),
        new,
        s.running,
        claims=s.claims,
        guard=disk_floor.GUARD if s.claims else 0,
    )


def _first_mb(want: dict[str, Any]) -> int:
    """What is held for a waiting VM: its RAM, or nothing for a big one."""
    mb = int(queue_share.number(want.get("mem_mb")))
    return mb if mb <= admission.HELD_MB else 0


def _shortfall(
    vm: VMInfo,
    ram_dir: Path | None,
    reserve_dir: Path | None,
    first_mb: int = 0,
) -> tuple[str, bool] | None:
    """Why Windows has no room for *vm*, with *first_mb* more for the
    first in line, and whether that can clear.
    With *ram_dir*, call with *reserve_dir*'s host lock held."""
    first = [first_mb] if first_mb else []
    mems = [vm.mem, *first]
    problem = whpx.memory_shortfall(
        [
            whpx.guest_memory_mb(vm.mem, vm.p2pmem, ram_dir),
            *(whpx.guest_memory_mb(mb, "", ram_dir) for mb in first),
        ],
        build_helper=False,
        ram_files=(ram_dir, sum(mems)) if ram_dir is not None else None,
    )
    if problem is not None or ram_dir is None or reserve_dir is None:
        return problem
    room = ram_room(
        reserve_dir,
        {vm.name: (ram_dir, whpx.ram_file_bytes(sum(mems), len(mems)))},
    )
    if room is None or room.ok:
        return None
    return f"no room for WHPX RAM backing: {room.reason}", True


def launch_ours(
    vms: list[VMInfo],
    wait_seconds: int,
    incoming: bool,
    plans: dict[str, Launch],
) -> list[VMInfo]:
    """Start the WHPX VMs of *vms* one by one and return the others.
    Unlike a native cluster fork, a group can be left partly started."""
    for vm in vms:
        if vm.backend:
            launch(
                vm,
                wait_seconds=wait_seconds,
                incoming=incoming,
                plan=plans.get(vm.name),
            )
    return [vm for vm in vms if not vm.backend]


def launch(
    vm: VMInfo,
    *,
    wait_seconds: int = 0,
    incoming: bool = False,
    plan: Launch | None = None,
) -> None:
    """Start *vm* once Windows has room for it. *plan* is prepare()'s
    result when the caller already has it."""
    try:
        plan = plan or prepare(vm)
    except (OSError, whpx.WhpxError) as exc:
        qemu_run.die(f"{vm.name}: {exc}")
    if vm.machine and not incoming:
        qemu_run._settle_machine(vm, whpx.qemu_binary(vm.arch))
    reserve_dir = (
        disk_reserve.reserve_dir() if plan.ram_dir is not None else None
    )
    with host_wait.Wait(
        "whpx", f"VM '{vm.name}'", wait_seconds, admission._MEMORY_POLL_SECONDS
    ) as wait:
        while True:
            try:
                with whpx.network_launch():
                    guest_socket = whpx.ensure_network()
                    with (
                        launch_hold._launch_lock(),
                        disk_reserve.host_lock(reserve_dir)
                        if reserve_dir is not None
                        else nullcontext(),
                    ):
                        if qemu_run.is_running(vm):
                            return
                        problem = _shortfall(vm, plan.ram_dir, reserve_dir)
                        first = wait.first(_first_mb)
                        if (
                            problem is None
                            and first is not None
                            and _shortfall(
                                vm,
                                plan.ram_dir,
                                reserve_dir,
                                _first_mb(first.want),
                            )
                        ):
                            problem = (
                                f"Windows memory is held for "
                                f"{first.describe()}, first in line",
                                True,
                            )
                        if problem is None:
                            _start(vm, plan, guest_socket, incoming=incoming)
                            return
            except (OSError, whpx.WhpxError) as exc:
                qemu_run.die(f"{vm.name}: {exc}")
            admission.wait_launch(wait, *problem, {"mem_mb": vm.mem})


def _start(
    vm: VMInfo,
    plan: Launch,
    guest_socket: str,
    *,
    incoming: bool = False,
) -> None:
    from .vm_commands import qmp_execute

    try:
        bridge_addresses.verify_start(vm)
    except bridge_addresses.AddressError as exc:
        qemu_run.die(str(exc))
    shm_endpoints = plan.shm_endpoints
    # The guest never boots from a NIC (see qemu_run's nic_opts).
    nic_opts = f",host_mtu={whpx.GUEST_MTU}" + (
        ",romfile=" if vm.machine else ""
    )
    backend = "memory-backend-win32-shared"
    ram_options = ""
    if plan.ram_dir is not None:
        path = whpx.win_path(plan.ram_dir).replace(",", ",,")
        ram_options = f",backing-dir={path}"

    def shm_device(socket: str) -> str:
        pipe, pid = shm_endpoints[socket]
        return f"virtio-win32-shm-pci,pipe={pipe},daemon-pid={pid}"

    shared_bar = bool(vm.p2pmem and p2pmem.rdma_nics(vm.shmrdma, vm.nics))
    p2p = p2pmem.qemu_plan(
        vm, backend if shared_bar else "memory-backend-ram", shared=shared_bar
    )

    def rdma_bus(nic: str) -> str:
        return f",bus={p2p.rdma_bus}" if p2p and p2p.near == nic else ""

    qemu_args = [
        whpx.qemu_binary(vm.arch),
        "-name",
        vm.name,
        "-machine",
        whpx.machine(vm, plan.ram_dir),
        "-accel",
        plan.accel,
        "-cpu",
        "cortex-a57" if whpx.uses_tcg(vm.arch) else "host",
        *qemu_run.smp_args(
            vm.vcpus,
            vm.mem,
            vm.numa_nodes,
            vm.numa_dist,
            shared=bool(shm_endpoints),
            shared_backend=backend,
            host_node=vm.host_node,
            host_policy="preferred",
            ram_backend=backend if ram_options else "memory-backend-ram",
            ram_options=ram_options,
            ram_id=whpx.memory_id(vm),
        ),
        *(p2p.args if p2p else []),
        "-kernel",
        plan.kernel,
        "-append",
        plan.boot_args,
        "-nodefaults",
        "-no-user-config",
        "-nographic",
        "-object",
        "rng-builtin,id=rng0",
        "-device",
        "virtio-rng-pci,rng=rng0",
        "-device",
        "vmcoreinfo",
        # The console is QEMU's standard output, which is the VM's log.
        "-serial",
        "chardev:serial0",
        "-chardev",
        "stdio,id=serial0,signal=off",
        "-device",
        "virtio-blk-pci,drive=rootfs",
        "-drive",
        f"id=rootfs,file={vm.overlay_path},format=qcow2,if=none,"
        f"cache={vm.cache_mode}",
        "-netdev",
        whpx.netdev("net0", guest_socket),
        "-device",
        f"virtio-net-pci,netdev=net0,mac={vm.mac}{nic_opts}"
        + speed_device_opts(vm.eth0_speed),
    ]
    for idx, nic, _tap, mac in vm.extra_nics():
        if nic.on_switch:
            tso = "on" if nic.tso else "off"
            device = (
                f"{shm_device(nic.socket)},id=shmnet{idx},net=on,mac={mac},tso={tso},"
                f"queues={nic.queues}"
            )
            qemu_args += ["-device", device]
            if nic.type == "shmrdma":
                qemu_args += [
                    "-device",
                    f"{shm_device(nic.socket)},tag={nic.shmrdma_tag(idx)}"
                    + rdma_bus(f"eth{idx}"),
                ]
            continue
        qemu_args += [
            "-netdev",
            whpx.netdev(f"net{idx}", guest_socket),
            "-device",
            f"virtio-net-pci,netdev=net{idx},mac={mac}{nic_opts}"
            + speed_device_opts(nic.speed),
        ]
    if vm.shmrdma:
        qemu_args += [
            "-device",
            f"{shm_device(plan.standalone_pipe)},tag=shmrdma"
            + rdma_bus("eth0"),
        ]
    qemu_args += plan.disk_args
    qemu_args += page_reporting.qemu_args(vm)
    placement = whpx_placement.plan_for(vm)
    if incoming or placement is not None:
        qemu_args += ["-S"]
    if incoming:
        qemu_args += ["-incoming", "defer"]
    qemu_run._prepare_log(vm)
    shm_control = ("", "")
    if shm_endpoints:
        shm_control = (
            str((whpx.qemu_dir() / "shmrdmad.exe").resolve()),
            shm_endpoints.get("", ("", 0))[0],
        )
    try:
        with whpx.qmp_credentials(vm) as tls:
            qemu_args += ["-object", tls, "-qmp", whpx.monitor_arg(vm)]
            qemu_args += host_dump.qemu_args(vm)
            with open(vm.log_path, "w") as log:
                whpx.start(
                    vm,
                    whpx.windows_args(qemu_args),
                    log,
                    shm_control=shm_control,
                )
    except (OSError, whpx.WhpxError) as e:
        qemu_run.die(
            f"QEMU failed to start for '{vm.name}': {e}; see {vm.log_path}"
        )

    if placement is None:
        whpx.pin_vm(vm)
    else:
        try:
            if not whpx_placement.apply(vm, placement):
                whpx.pin_vm(vm)
        finally:
            if not incoming:
                try:
                    qmp_execute(vm.socket_path, "cont")
                except (OSError, RuntimeError, ValueError) as e:
                    qemu_run.kill_qemu(vm)
                    qemu_run.die(
                        f"{vm.name}: could not resume QEMU after CPU placement: {e}"
                    )
    if not host_dump.kdump_wanted(vm):
        host_dump.start_watcher(vm, 0, [])
