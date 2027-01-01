"""What `ltvm create`, `set` and `destroy` do for WHPX VMs.

Choosing the backend of a new VM, the checks of its options, its disks
on the Windows store and the room they need there.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import qemu_run, vm_claim, vm_state, whpx
from .nic_spec import NicSpec
from .vm_state import DEFAULT_TARGET, QEMU_IMG, ClusterNode, VMInfo

# -- the backend ---------------------------------------------------------


# Set by a suite queue for the create of a fork template.
_FORK_SOURCE = ("LTVM_FORK_SOURCE_RAM", "LTVM_FORK_SOURCE_NODES")


def _choose(asked: str | None) -> str:
    if asked is None:
        return whpx.BACKEND if whpx.site_default() else ""
    return whpx.BACKEND if asked == whpx.BACKEND else ""


def backend_for(args: argparse.Namespace) -> str:
    """The backend a new VM gets: --backend, else the site's default."""
    backend = _choose(getattr(args, "backend", None))
    if backend and any(name in os.environ for name in _FORK_SOURCE):
        qemu_run.die("a WHPX VM cannot be the source of forks")
    return backend


def backend_of_opts(opts: Iterable[str]) -> str:
    """The same, for the create options of a queue."""
    return _choose(_option(opts, "--backend"))


def fork_problem(opts: Iterable[str]) -> str | None:
    """Why VMs made with *opts* cannot be forks. The fork checks of the
    host look at the QEMU in WSL, not at the one these VMs run."""
    return "the WHPX backend" if backend_of_opts(opts) else None


def snapshot_opts(
    opts: Iterable[str], native: dict[str, str]
) -> dict[str, str]:
    """The create options a queue's snapshots cannot save, with what each
    one adds: *native*, or its WHPX counterpart when *opts* choose WHPX."""
    if not backend_of_opts(opts):
        return native
    out = {word: what for word, what in native.items() if word != "--p2pmem"}
    return {
        "shmrdma": "shmrdma devices or NICs on the WHPX backend",
        "shmnet": "shmnet NICs on the WHPX backend",
        **out,
    }


def _option(opts: Iterable[str], name: str) -> str | None:
    opts = list(opts)
    value = None
    for i, opt in enumerate(opts):
        if opt == name and i + 1 < len(opts):
            value = opts[i + 1]
        elif opt.startswith(f"{name}="):
            value = opt.partition("=")[2]
    return value


def name_of(backend: str) -> str:
    """What --backend and `ltvm list` call *backend*."""
    return backend or "native"


def node_option(backend: str) -> str | None:
    """The --backend a cluster passes to its nodes' creates; None where
    each would choose the same without it."""
    return name_of(backend) if backend or whpx.site_default() else None


# -- checks before a create ----------------------------------------------


def _refuse(problem: str | None) -> None:
    if problem:
        qemu_run.die(problem)


def check_args(args: argparse.Namespace, nics: list[NicSpec]) -> None:
    if any(nic.bdf for nic in nics):
        _refuse(whpx.pci_assignment_problem())
    check_shared(args, nics)


def check_shared(args: argparse.Namespace, nics: list[NicSpec]) -> None:
    shm = getattr(args, "shmrdma", "") or ""
    if shm or any(nic.on_switch for nic in nics):
        _refuse(
            whpx.shared_create_problem(
                shm,
                nics,
                getattr(args, "numa_nodes", 0) or 0,
                getattr(args, "dry_run", False),
            )
        )


def check_disk_options(args: argparse.Namespace, disk_dir: str) -> None:
    _refuse(whpx.disk_problem(disk_dir))
    check_platform(getattr(args, "arch", None) or "")


def check_platform(arch: str) -> None:
    _refuse(whpx.platform_problem(arch))


def prepare_host(arch: str) -> None:
    """Fetch the Windows QEMU, whose machine type the record takes,
    before anything is written."""
    _refuse(whpx.host_problem())
    try:
        whpx.ensure_qemu()
    except whpx.WhpxError as exc:
        qemu_run.die(str(exc))


def base_image(image: str) -> str:
    """The copy of *image* in the store that an overlay sits on."""
    try:
        return str(whpx.cached_image(image))
    except whpx.WhpxError as e:
        qemu_run.die(str(e))


def check_vm(vm: VMInfo) -> None:
    """Check *vm* before its record is written, and fix its store
    and QMP port."""
    vm.backend_state = replace(vm.backend_state, store=str(whpx.store()))
    _refuse(whpx.host_problem() or whpx.vm_problem(vm))
    try:
        port = whpx.qmp_port(vm)
    except whpx.WhpxError as exc:
        qemu_run.die(str(exc))
    vm.backend_state = replace(vm.backend_state, qmp_port=port)


# -- disks ---------------------------------------------------------------

# Extended L2 preserves unwritten status at 512-byte granularity.
_PI_OPTIONS = "extended_l2=on,cluster_size=16384"


def data_disk(
    vm: VMInfo, disk: Path, size: int, make: Callable[[list[str]], None]
) -> None:
    """Create one data disk of *vm* on NTFS."""
    if vm.ost_pi and disk in vm.disk_paths()[vm.mdt_disks :]:
        _pi_disk(vm, disk, size, make)
    elif vm.disk_prealloc:
        _preallocated_disk(vm, disk, size, make)
    else:
        # NTFS allocates a plain file in full.
        make(["truncate", "-s", "0", str(disk)])
        whpx.make_sparse(disk)
        make(["truncate", "-s", str(size), str(disk)])


def _allocated(disk: Path) -> int:
    return disk.stat().st_blocks * 512


def _preallocated_disk(
    vm: VMInfo, disk: Path, size: int, make: Callable[[list[str]], None]
) -> None:
    if vm.disk_prealloc == "falloc":
        # Extending a nonsparse NTFS file reserves its full allocation.
        make(["truncate", "-s", str(size), str(disk)])
        if _allocated(disk) >= size:
            return
        vm.disk_prealloc = "full"
    make(
        [
            "dd",
            "if=/dev/zero",
            f"of={disk}",
            "bs=1M",
            "iflag=count_bytes",
            f"count={size}",
            "conv=fsync",
            "status=none",
        ]
    )
    if _allocated(disk) < size:
        qemu_run.die(
            f"{disk}: the Windows filesystem did not allocate all {size} bytes"
        )


def _pi_disk(
    vm: VMInfo, disk: Path, size: int, make: Callable[[list[str]], None]
) -> None:
    def create(mode: str) -> None:
        options = _PI_OPTIONS
        if mode:
            # Extending the NTFS file reserves its clusters without writing.
            how = "metadata" if mode == "falloc" else mode
            options = f"preallocation={how},{_PI_OPTIONS}"
        make(
            [QEMU_IMG, "create", "-q", "-f", "qcow2"]
            + ["-o", options, str(disk), str(size)]
        )
        if mode and _allocated(disk) < size:
            raise RuntimeError(
                f"{disk}: filesystem allocated fewer than {size} bytes"
            )

    try:
        create(vm.disk_prealloc)
    except RuntimeError as e:
        if vm.disk_prealloc != "falloc" or "No space left" in str(e):
            raise
        print(
            f"{vm.name}: preallocation=falloc failed in {disk.parent} "
            f"({e}); writing the disks out in full instead",
            file=sys.stderr,
        )
        vm.disk_prealloc = "full"
        create("full")


def disk_room(
    backend: str, sizes: Callable[[], dict[str, int]]
) -> dict[str, Any]:
    """The arguments of disk_floor.create_shortfall that differ from a
    native VM's. *sizes* gives each VM's memory in MiB."""
    if not backend:
        return {}
    try:
        ram_dir = whpx.file_ram_dir()
        ram = (
            {n: whpx.ram_file_bytes(m) for n, m in sizes().items()}
            if (ram_dir)
            else {}
        )
    except (OSError, ValueError, whpx.WhpxError) as exc:
        qemu_run.die(str(exc))
    return {"root_dir": whpx.overlays(), "ram_dir": ram_dir, "ram": ram}


def queue_ram(
    nodes: Iterable[str], opts: Iterable[str], mem: int
) -> dict[str, int]:
    """The Windows files that back the RAM of a queue's *nodes*, whose
    shape has *mem* MiB unless *opts* say otherwise."""
    size = whpx.ram_file_bytes(int(_option(opts, "--mem") or mem))
    return dict.fromkeys(nodes, size)


# -- clusters ------------------------------------------------------------


def cluster_sizes(
    nodes: list[ClusterNode],
    mem: int | None,
    node_targets: dict[str, str | None],
    os_target: str | None,
) -> dict[str, int]:
    """Each node's memory in MiB."""
    from .target_config import TargetConfig

    if mem is not None:
        return {node.name: mem for node in nodes}
    return {
        node.name: TargetConfig(
            node_targets.get(node.name) or os_target or DEFAULT_TARGET
        ).default_mem
        for node in nodes
    }


def cluster_memory(
    nodes: list[ClusterNode],
    mem: int | None,
    node_targets: dict[str, str | None],
    os_target: str | None,
    p2pmem: str,
    wait_seconds: int,
) -> None:
    """Refuse a cluster Windows has no memory for. A shortage that can
    clear is left to the nodes when they may wait."""
    try:
        sizes = cluster_sizes(nodes, mem, node_targets, os_target)
    except (ValueError, FileNotFoundError):
        return
    try:
        ram_dir = whpx.file_ram_dir()
    except (OSError, whpx.WhpxError) as exc:
        qemu_run.die(str(exc))
    problem = whpx.memory_shortfall(
        [
            whpx.guest_memory_mb(
                sizes[node.name], p2pmem if node.is_client else "", ram_dir
            )
            for node in nodes
        ],
        ram_files=(ram_dir, sum(sizes.values())) if ram_dir else None,
    )
    if problem and (not wait_seconds or not problem[1]):
        qemu_run.die(problem[0])


# -- set and destroy -----------------------------------------------------

_SET_ARGS = (
    "vcpus",
    "numa_nodes",
    "numa_dist",
    "numa_dist_file",
    "disk_cache",
    "shmrdma",
    "host_node",
    "p2pmem",
    "ksm",
    "pin",
    "l3_bind",
    "page_reporting",
    "guest_reclaim",
    "init_on_free",
    "kdump",
    "eth0_speed",
)


def check_set(vm: VMInfo, args: argparse.Namespace) -> None:
    if getattr(args, "ksm", None) == "on":
        qemu_run.die(
            f"{vm.name}: Windows cannot merge private memory across QEMU processes"
        )
    if getattr(args, "l3_bind", None) == "on":
        qemu_run.die(
            f"{vm.name}: --l3-bind needs Linux CPU affinity for the QEMU process"
        )


def set_live(args: argparse.Namespace) -> None:
    """`ltvm set --live --mem`: the balloon target of a running VM."""
    from .vm_commands import _in_hand, qmp_execute

    mem = args.mem
    if (
        mem is None
        or getattr(args, "current_kernel", None)
        or any(getattr(args, name, None) is not None for name in _SET_ARGS)
    ):
        qemu_run.die("--live requires --mem and accepts no other changes")
    if mem <= 0:
        qemu_run.die(f"--mem must be > 0 (got {mem})")
    vm_claim.require(args.name, "change")
    with _in_hand([args.name], "set"):
        vm = VMInfo.load(args.name)
        if not vm.backend or not qemu_run.is_running(vm):
            qemu_run.die(f"{vm.name}: --live needs a running WHPX VM")
        if mem > vm.mem:
            qemu_run.die(
                f"{vm.name}: balloon target exceeds its boot size of "
                f"{vm.mem} MiB"
            )
        try:
            qmp_execute(vm.socket_path, "balloon", {"value": mem << 20})
        except (OSError, RuntimeError) as exc:
            qemu_run.die(f"{vm.name}: could not set the balloon target: {exc}")
        print(f"{vm.name}: requested a balloon target of {mem} MiB")


def _overlays_of(vm: VMInfo | None) -> Path:
    if vm is not None and vm.backend:
        return vm.overlay_path.parent
    return whpx.overlays()


def artifacts(vm: VMInfo | None, name: str) -> list[Path]:
    """The files of VM *name* in the store. By name, not through its
    record: a create that is rolled back has not written one yet."""
    from .vm_commands import _disk_dir_files

    store = _overlays_of(vm)
    if not store.is_dir():
        return []
    files = [store / f"{name}.qcow2", *_disk_dir_files(store, name)]
    # Windows does not delete a file a running QEMU has open, so a
    # primary destroyed before its failover partner left its disks.
    owner = vm.disks_from if vm is not None and vm.backend else ""
    if owner and not (vm_state.SOCKETS / f"{owner}.info").exists():
        files += _disk_dir_files(store, owner)
    return files


def prune_after_destroy(vm: VMInfo | None) -> None:
    if _overlays_of(vm).is_dir():
        with contextlib.suppress(OSError, whpx.WhpxError):
            whpx.prune_store()
