"""Creating VMs: ``ltvm create``.

``create_nodes`` makes one VM or several, in one process.  It checks all
of them, finds room on the host for all, makes their addresses, disks and
records one after another, starts their QEMUs, and waits for all guests at
the same time.  Whatever fails or interrupts it, until its block ends,
undoes each VM it has made, and nothing else.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import io
import itertools
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path

from . import (
    artifact_lock,
    disk_floor,
    fork_net,
    host_dump,
    interrupts,
    mem_pool,
    numa_dist,
    nvme_pi,
    p2pmem,
    remote_host,
    rootless,
    shmrdma,
    timewarp,
    vfio,
    vm_fork,
    whpx,
    whpx_create,
)
from .admission import room_for
from .host_setup import is_macos
from .processes import die
from .qemu_run import kill_qemu, newest_machine, numa_problem
from .sizes import label as _size_label
from .vm_commands import (
    _NESTING_MAC_ONLY,
    _NO_KSM_MACOS,
    KERNEL_ARGS_MAX,
    Boots,
    _check_passthrough_conflicts,
    _check_root_size_fits,
    _chown_disks_to_sudo_user,
    _create_addresses,
    _create_disks,
    _destroy,
    _finish_boot,
    _handle_existing_vm,
    _image_id,
    _parse_disk_size,
    _parse_root_size,
    _probe_addresses,
    _refuse_destroyed,
    _resolve_os_and_kernel,
    _Unfit,
    _unlink,
    _validate_create_bounds,
    _validate_disk_options,
    _validate_failover_disks,
    _validate_kernel_args,
    _validate_vm_name,
    nvme_summary,
    parse_nvme_size,
)
from .vm_launch import launch_together
from .vm_net import (
    _ip_alloc_lock,
    check_tap_collision,
    mac_for_name,
    tap_for_name,
)
from .vm_options import OPTIONS, VMOptions
from .vm_owner import resolve_owner_id
from .vm_state import (
    CLUSTER_SSH_TIMEOUT,
    DEFAULT_TARGET,
    OVERLAYS,
    SSH_TIMEOUT,
    CommandError,
    VMInfo,
    VMNotFound,
    cluster_ssh_timeout,
    remote_dir,
    warn_of_namesake,
)

# How long an undo waits for the threads that wait for guests, once it has
# killed their QEMUs.
_UNDO_JOIN_S = 10


def cmd_create(args: argparse.Namespace) -> None:
    name = args.name
    _check_options(args)
    exists = VMInfo(name, "").info_path.exists()
    if not exists:
        warn_of_namesake(name)
    if getattr(args, "dry_run", False):
        vm = _checked(args)
        _pick(args, vm)
        _print_plan(args, vm, exists)
        return
    # Say what is about to happen before the first thing that can block.
    # An existing running VM goes straight into a silent wait for ssh,
    # which from the outside is indistinguishable from a hang, and that is
    # the case where the VM is in trouble.
    if not args.json:
        what = "converging existing VM" if exists else "creating"
        print(f"{name}: {what}", flush=True)
    if _handle_existing_vm(name, args):
        return
    with create_nodes([args], getattr(args, "wait", 0) or 0) as (vm,):
        pass
    _print_report(args, vm)


@contextlib.contextmanager
def create_nodes(
    specs: Sequence[argparse.Namespace],
    wait: int = 0,
    *,
    cluster: str = "",
    fork: bool = False,
) -> Iterator[list[VMInfo]]:
    """Create the VMs of *specs*, each as `ltvm create` parses it, and
    yield them once their guests are up.  They wait up to *wait* seconds,
    in all, for room on the host.

    They are the nodes of *cluster*, if that is given.  The ltvm of a
    spec's ``host`` creates one that goes on another host.  With *fork*,
    those that are alike may boot once, for all of them.

    If this or the block fails, or a signal interrupts it, every VM it has
    made is destroyed again.
    """
    from .cli.util import died_as_error

    begun = time.monotonic()

    def left() -> int:
        return max(1, math.ceil(begun + wait - time.monotonic())) if wait else 0

    away = [args for args in specs if getattr(args, "host", None)]
    here = [args for args in specs if args not in away]
    made: list[VMInfo] = []
    there: list[_Elsewhere] = []
    boots = Boots()
    with interrupts.handled(), contextlib.ExitStack() as held:
        vms: dict[str, VMInfo] = {}
        for args in here:
            with _about(args.name, cluster):
                if cluster:  # cmd_create has done it
                    _check_options(args)
                vms[args.name] = _checked(args, vms)
        with _picking(here):
            for args in here:
                with _about(args.name, cluster):
                    _pick(args, vms[args.name])
        new = list(vms.values())
        if windows := [vm for vm in new if vm.backend]:
            for arch in sorted({vm.arch for vm in windows}):
                whpx_create.prepare_host(arch)
            whpx_create.check_memory(windows, wait)
        fork = fork and not away
        if new:
            floor = getattr(here[0], "disk_floor", None)
            fork &= _take_disk(new, floor, wait, cluster, _alike(new, fork))
        kind = mem_pool.NODE if cluster else ""
        held.enter_context(room_for(new, left(), kind=kind))
        try:
            with interrupts.undoable(), died_as_error():
                for args in away:
                    with interrupts.deferred():
                        there.append(_Elsewhere(args, left()))
                    boots.wait_for(there[-1].wait)
                if len(new) > 1:
                    _probe_addresses(new)
                # What a fetch or a build has replaced since is picked
                # again: the lock is not held while waiting for room.
                with _picking(here):
                    for args in here:
                        _pick(args, vms[args.name])
                    groups = _alike(new, fork)
                    for vm in itertools.chain(*groups):
                        vm.cluster_fork = True
                    for args in here:
                        with _about(args.name, cluster):
                            _make(args, vms[args.name], made)
                for vm in new:
                    with _about(vm.name, cluster):
                        _bind_passthrough(vm)
                timeout = cluster_ssh_timeout() if cluster else SSH_TIMEOUT

                def up(vm: VMInfo) -> None:
                    with _about(vm.name, cluster):
                        _finish_boot(vm, ssh_timeout=timeout)
                    if cluster:
                        print(f"  {vm.name}: up\n", end="", flush=True)

                alone = [vm for vm in new if not vm.cluster_fork]
                kept = _keep_boots(held, groups)
                first = {
                    group[0].name: path / vm_fork.RAM
                    for path, group in kept.items()
                }
                launch_together(
                    [vm for vm in new if vm in alone or vm.name in first],
                    wait_seconds=left(),
                    ram=first,
                )
                for vm in alone:
                    boots.wait_for(partial(up, vm))
                if kept:
                    _freeze(kept, boots, timeout)
                    vm_fork.fork_nodes(kept, left())
                    for vm in itertools.chain(*groups):
                        boots.wait_for(partial(up, vm))
                boots.finish()
                for vm in new:
                    _refuse_destroyed(vm)
                for node in there:
                    vms[node.name] = node.copy_record()
                yield [vms[args.name] for args in specs]
                # They are whole: nothing undoes them while this lets go of
                # the room that it held for them.
                interrupts.ignore()
        except BaseException:
            if cluster:
                print("destroying the cluster's nodes...", file=sys.stderr)
            _undo(made, boots, there)
            raise


@contextlib.contextmanager
def _about(name: str, cluster: str | bool = True) -> Iterator[None]:
    """Say of which node an error is, if VM *name* is one of a cluster."""
    from .cli.util import died_as_error

    if not cluster:
        yield
        return
    try:
        with died_as_error():
            yield
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        why = str(e)
        raise CommandError(why if name in why else f"{name}: {why}") from e


# -- checks ----------------------------------------------------------------


def _check_options(args: argparse.Namespace) -> None:
    """Refuse what no VM can have, and settle *args*' owner, kernel
    arguments, NVMe sizes and NUMA distances."""
    _validate_vm_name(args.name)
    # Resolved once in the create that the user runs.  It is metadata, not
    # an authorization check: a VM that is there keeps its own.
    try:
        args.owner_id = resolve_owner_id(getattr(args, "owner_id", None))
    except ValueError as e:
        die(str(e))
    shares = getattr(args, "share_disks", False) or getattr(
        args, "disks_from", ""
    )
    kernel_args = getattr(args, "kernel_args", None)
    if getattr(args, "timewarp", False):
        if shares:
            die("--timewarp cannot run with shared data disks")
        try:
            kernel_args = timewarp.boot_args(kernel_args or "")
        except ValueError as e:
            die(str(e))
    args.kernel_args = _validate_kernel_args(kernel_args)
    args.nvme_sizes = [
        parse_nvme_size(size) for size in getattr(args, "nvme", None) or []
    ]
    if mode := getattr(args, "ost_pi", None):
        if problem := nvme_pi.layout_problem(mode, args.ost_disks):
            die(problem)
        if shares:
            die("--ost-pi cannot be used with shared failover disks")
        if getattr(args, "timewarp", False):
            die("--ost-pi cannot be used with --timewarp")
    if getattr(args, "no_ksm", False) and is_macos():
        print(_NO_KSM_MACOS, file=sys.stderr)
    if getattr(args, "nesting", False) and not is_macos():
        print(_NESTING_MAC_ONLY, file=sys.stderr)
    numa_nodes = getattr(args, "numa_nodes", 0) or 0
    if numa_nodes < 0:
        die(f"--numa-nodes must be >= 0 (got {numa_nodes})")
    # An existing VM is compared with this spelling of the table, and keeps
    # its layout, so only a new one must fit --numa-nodes.
    exists = VMInfo(args.name, "").info_path.exists()
    try:
        args.numa_dist = numa_dist.resolve(
            getattr(args, "numa_dist", None),
            getattr(args, "numa_dist_file", None),
            None if exists else numa_nodes,
        )
    except numa_dist.NumaDistError as e:
        die(str(e))


def _checked(
    args: argparse.Namespace, others: Mapping[str, VMInfo] | None = None
) -> VMInfo:
    """What the VM of *args* will be, but for its addresses and what it
    boots (_pick), or die on what it cannot have.  Writes nothing.
    *others* are made with it."""
    nics, _ = _validate_create_bounds(args)
    primary = _validate_failover_disks(args, others)
    _validate_disk_options(args)
    # Two VMs of one TAP would fight over it once both run.
    check_tap_collision(args.name, len(nics))
    options = VMOptions.from_args(args)
    if options.p2pmem:
        options = replace(options, p2pmem=str(p2pmem.parse(options.p2pmem)))
    ip, fork_ram, fork_network = _fork_source(args.name)
    return VMInfo(
        **options.info_fields(),
        name=args.name,
        ip=ip,
        fork_ram=fork_ram,
        fork_network=fork_network,
        tap="" if fork_ram else tap_for_name(args.name),
        mac=mac_for_name(args.name),
        # A partner's disks are its primary's.
        disk_size=primary.disk_size
        if primary
        else _parse_disk_size(getattr(args, "disk_size", None)),
        root_size=_parse_root_size(getattr(args, "root_size", None)),
        # SUDO_USER preserves the legacy ``sudo ltvm create`` path.
        creator=os.environ.get("SUDO_USER", "") or getpass.getuser(),
        nics=list(nics),
        nvme_sizes=args.nvme_sizes,
        backend=whpx_create.backend_for(args),
        timewarp=bool(getattr(args, "timewarp", False)),
    )


def _fork_source(name: str) -> tuple[str, str, str]:
    """The address, RAM file and network of VM *name* if it is one that a
    suite queue will fork others from."""
    if private := os.environ.get(vm_fork.SOURCE_NODES):
        source = json.loads(Path(private).read_text())
        node = source["nodes"][name]
        return node["ip"], node["ram"], source["network"]
    ram = os.environ.get("LTVM_FORK_SOURCE_RAM", "")
    return "10.77.0.15" if ram else "", ram, ""


def _picking(
    specs: Sequence[argparse.Namespace],
) -> contextlib.AbstractContextManager[None]:
    """Hold off whatever removes an image or a kernel that _pick chooses,
    until the record of the VM names it."""
    from .cli.util import arch_for
    from .target_config import ARTIFACTS_DIR

    picks = []
    for args in specs:
        target = getattr(args, "target", "") or DEFAULT_TARGET
        arch = arch_for(target, getattr(args, "arch", None))
        picks.append(ARTIFACTS_DIR / target / arch)
        if getattr(args, "image", ""):
            picks.append(Path(args.image))  # maybe of another target
    return artifact_lock.picking(*picks)


def _pick(args: argparse.Namespace, vm: VMInfo) -> None:
    """Choose what *vm* boots, or die if it cannot boot that."""
    os_arts, vm.image, vm.kernel, vm.kver, vm.os_id, vm.variant = (
        _resolve_os_and_kernel(args, vm.nics)
    )
    # So that it is announced only once as the default.
    args.target = vm.os_id
    vm.arch, vm.mem = os_arts.arch, args.mem
    vm.base_image = Path(vm.image).name
    if vm.backend:
        whpx_create.check_platform(vm.arch)
    if getattr(args, "timewarp", False):
        try:
            timewarp.check_platform(vm.os_id, vm.arch)
        except RuntimeError as e:
            die(str(e))
    elif getattr(args, "timewarp", None) is None and not (
        # A cluster's nodes, and VMs with such disks, can never have it.
        vm.creation_id or vm.share_disks or vm.disks_from or vm.ost_pi
    ):
        kernel_args = timewarp.default_boot_args(
            args.kernel_args, vm.os_id, vm.arch
        )
        if len(kernel_args) <= KERNEL_ARGS_MAX:
            args.kernel_args = vm.kernel_args = kernel_args
    _check_root_size_fits(vm.root_size, vm.image)
    shared = vm.shared_ram and not vm.backend
    problem = numa_problem(vm.vcpus, vm.mem, vm.numa_nodes, shared, vm.arch)
    if problem:
        die(problem)


# -- the steps -------------------------------------------------------------


def _alike(vms: list[VMInfo], fork: bool) -> list[list[VMInfo]]:
    """The groups of *vms* that can each be forked from one boot, if *fork*
    asks for that and this host can: QEMU loads the state of a VM only into
    one with the same devices, and ltvm forks plain VMs only."""
    from . import suite_fork

    if not (
        fork
        and sys.platform == "linux"
        and (os.geteuid() == 0 or rootless.ready())
        and suite_fork.host_arch() == "x86_64"
        and not any(vm.disks_from for vm in vms)
    ):
        return []
    groups: dict[tuple[object, ...], list[VMInfo]] = {}
    for vm in vms:
        if (vm.os_id, vm.variant, vm.arch) != ("rocky9", "base", "x86_64") or (
            vm.fork_ram
            or vm.backend
            or vm.nics
            or vm.nvme_sizes
            or vm.ost_pi
            or vm.shmrdma
            or vm.p2pmem
            or vm.numa_nodes
            or vm.host_node >= 0
            or vm.kernel_args
            or host_dump.kdump_wanted(vm)
        ):
            continue
        key = (vm.image, vm.kernel, vm.mem, vm.vcpus, vm.root_size)
        disks = (vm.mdt_disks, vm.ost_disks, vm.disk_size)
        groups.setdefault((*key, *disks), []).append(vm)
    found = [group for group in groups.values() if len(group) > 1]
    if found and (why := suite_fork.host_problem()):
        print(f"Booting nodes independently: {why}")
        return []
    return found


def _take_disk(
    vms: list[VMInfo],
    floor_arg: str | None,
    wait: int,
    cluster: str = "",
    groups: Sequence[list[VMInfo]] = (),
) -> bool:
    """Reserve the room that the disks of *vms* may grow to (disk_reserve),
    as one, waiting up to *wait* seconds for it, or die: a filesystem they
    go on would keep less than the disk floor (disk_floor) once they and
    every machine admitted on the host have grown.  A root overlay counts
    for its usual growth, and data disks for half of their size, or all
    of it preallocated.

    False if there is none for what _keep_boots() needs for *groups* too."""
    try:
        floor = disk_floor.floor_of({"disk_floor": floor_arg})
    except disk_floor.SizeError as e:
        die(f"--disk-floor: {e}")
    first = vms[0]
    room = whpx_create.disk_room(
        first.backend, lambda: {vm.name: vm.mem for vm in vms}
    )
    data = sum(
        (vm.mdt_disks + vm.ost_disks) * vm.disk_size + sum(vm.nvme_sizes)
        for vm in vms
    )
    machine = disk_floor.new_machine(
        Path(
            first.disk_dir or room.get("root_dir") or disk_floor.overlays_dir()
        ),
        len(vms) * disk_floor.ROOT_GROWTH,
        disk_floor.data_growth(data, bool(first.disk_prealloc)),
        nodes=[vm.name for vm in vms],
        name=cluster,
        **room,
    )
    if groups:
        boot = sum(
            (group[0].mem << 20) + disk_floor.ROOT_GROWTH for group in groups
        )
        with_boot = replace(machine, root=machine.root + boot)
        if not disk_floor.create_shortfall(floor, with_boot, extra_root=boot):
            return True
        print("No disk room for temporary RAM files, booting independently")
    disk_floor.wait_for_room(floor, machine, wait)
    return False


def _make(args: argparse.Namespace, vm: VMInfo, made: list[VMInfo]) -> None:
    """Give *vm* its addresses, and make its disks and its record.  It is
    in *made* from the moment that it has a record."""
    name = vm.name
    # One made since _checked looked, maybe by this create.
    check_tap_collision(name, len(vm.nics))
    # The addresses are reserved until the record shows them to others.
    with contextlib.ExitStack() as held:
        if vm.fork_ram:
            held.enter_context(_ip_alloc_lock())
            if vm.nics:
                vm.nic_ips, vm.nic_ip6s = fork_net.nic_addresses(
                    vm.ip, len(vm.nics)
                )
        else:
            ips, vm.nic_ip6s = held.enter_context(
                _create_addresses(
                    name, vm.nics, explicit_ip=getattr(args, "ip", None) or None
                )
            )
            vm.ip, *vm.nic_ips = ips
        # Nobody else can take the name from here on.
        if vm.info_path.exists():
            die(f"VM '{name}' already exists")
        backing = whpx_create.base_image(vm.image) if vm.backend else vm.image
        vm.image_id, vm.kernel_id = _image_id(backing), _image_id(vm.kernel)
        vm.shmrdma_kmod = shmrdma.image_has_kmod(vm.image)
        vm.machine = newest_machine(
            vm.arch, whpx.qemu_binary(vm.arch) if vm.backend else ""
        )
        vm.created = int(time.time())
        if vm.backend:
            whpx_create.check_vm(vm)
        if vm.fork_ram and vm.numa_nodes > 1:
            # QEMU would make it as big as the first node.
            with open(vm.fork_ram, "wb") as ram_file:
                ram_file.truncate(vm.mem << 20)
        try:
            with interrupts.undoable():
                if _create_disks(vm, backing):
                    _chown_disks_to_sudo_user(vm)
                with interrupts.deferred():
                    vm.save()
                    made.append(vm)
        except BaseException:
            if vm not in made:
                _unlink([vm.overlay_path, *vm.disk_paths(), *vm.nvme_paths()])
            raise


def _bind_passthrough(vm: VMInfo) -> None:
    """Bind *vm*'s passthrough devices to vfio-pci, and record the driver
    each one had, which its destroy gives back."""
    for bdf in [n.bdf for n in vm.nics if n.bdf]:
        # Another VM may have got it since _checked looked.
        _check_passthrough_conflicts([bdf])
        with interrupts.deferred():
            try:
                driver = vfio.bind_to_vfio(bdf)
            except vfio.VfioError as e:
                die(f"passthrough {bdf}: {e}")
            vm.passthrough_drivers[bdf] = driver or ""
            vm.save()


def _keep_boots(
    held: contextlib.ExitStack, groups: list[list[VMInfo]]
) -> dict[Path, list[VMInfo]]:
    """A directory for the boot of each of *groups*, while *held* is."""
    kept: dict[Path, list[VMInfo]] = {}
    if groups:
        top = held.enter_context(
            tempfile.TemporaryDirectory(prefix=".cluster-boot-", dir=OVERLAYS)
        )
        for n, group in enumerate(groups):
            path = Path(top, str(n))
            path.mkdir()
            kept[path] = group
    return kept


def _freeze(
    kept: dict[Path, list[VMInfo]], boots: Boots, ssh_timeout: int
) -> None:
    """Wait for the first VM of each group in *kept*, and keep its boot for
    the group."""

    def freeze(vm: VMInfo, path: Path) -> None:
        with _about(vm.name):
            vm_fork.freeze_node(vm, path, ssh_timeout)

    freezing = []
    for path, (first, *rest) in kept.items():
        alike = ", ".join(vm.name for vm in rest)
        print(f"  {first.name}: booting for {alike} too", flush=True)
        freezing.append(boots.wait_for(partial(freeze, first, path)))
    for thread in freezing:
        thread.join()
    if boots.failed:
        boots.finish()


class _Elsewhere:
    """A node that the ltvm of another host is creating.  That one undoes
    it when its connection to this one ends (remote_host._TIED)."""

    def __init__(self, args: argparse.Namespace, wait: int) -> None:
        self.name, self.host = args.name, args.host
        options = VMOptions.from_args(args)
        self.creation_id = options.creation_id
        argv = ["create", self.name, *options.argv()]
        if wait:
            argv += ["--wait", str(wait)]
        self.proc = remote_host.start_create(
            self.host,
            argv,
            env={"LTVM_SSH_TIMEOUT_DEFAULT": str(CLUSTER_SSH_TIMEOUT)},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

    def wait(self) -> None:
        """Show what it says, until it is done."""
        last = why = ""
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            last = line.strip() or last
            if line.startswith("error: "):
                why = last
            print(f"  {self.name}: {line.rstrip()}\n", end="", flush=True)
        if rc := self.proc.wait():
            why = why.removeprefix("error: ") or f"{last} (exit code {rc})"
            raise CommandError(f"{self.name} on {self.host}: {why}")

    def copy_record(self) -> VMInfo:
        """Its record, of which this host has a copy from now on."""
        name = self.name
        try:
            with VMInfo(name, "")._info_lock():
                if (remote_dir() / f"{name}.info").exists():
                    die(f"{name} already exists")
                remote_host.mirror_record(self.host, name)
        except (remote_host.RemoteHostError, ValueError, OSError) as e:
            die(f"{name}: {e}")
        vm = VMInfo.load(name)
        if vm.creation_id != self.creation_id:
            die(f"{name} was replaced during cluster creation")
        return vm

    def undo(self) -> None:
        remote_host.stop_tied(self.proc)
        # It may have been done already.
        argv = ["destroy", self.name, "--if-creation-id", self.creation_id]
        r = remote_host.run_host_ltvm(self.host, argv, timeout=120)
        if r.returncode:
            raise CommandError((r.stderr or r.stdout).strip()[-300:])
        with contextlib.suppress(VMNotFound):
            vm = VMInfo.load(self.name)
            if (vm.remote_host, vm.creation_id) == (
                self.host,
                self.creation_id,
            ):
                remote_host.drop_record(self.name)


def _undo(
    made: list[VMInfo], boots: Boots, there: Sequence[_Elsewhere] = ()
) -> None:
    """Destroy the VMs *made* here and *there*, but keep the logs of the
    QEMUs here."""
    from .cli.util import died_as_error

    for node in there:
        # All at once: each takes a while to undo what it did.
        with contextlib.suppress(OSError):
            if node.proc.stdin is not None:
                node.proc.stdin.close()
    ours = []
    for vm in made:
        # Not one that somebody destroyed, and maybe made again.
        with contextlib.suppress(_Unfit):
            ours.append(_refuse_destroyed(vm))
    # The QEMUs first, which ends the threads that wait for their guests.
    for vm in ours:
        if vm.log_path.exists():
            kept = vm.log_path.with_suffix(".log.failed")
            with contextlib.suppress(OSError):
                vm.log_path.rename(kept)
                print(f"  QEMU log preserved at {kept}", file=sys.stderr)
        with contextlib.suppress(Exception), died_as_error():
            kill_qemu(vm)
    boots.join(_UNDO_JOIN_S)
    undoing: list[tuple[str, Callable[[], None]]] = [
        # A partner before its primary.
        *((vm.name, partial(_destroy, [vm.name])) for vm in reversed(ours)),
        *((f"{node.name} on {node.host}", node.undo) for node in there),
    ]
    for name, destroy in undoing:
        try:
            with died_as_error(), contextlib.redirect_stdout(io.StringIO()):
                destroy()
        except Exception as e:  # noqa: BLE001 - the others have to go too
            print(f"warning: {name} is left behind: {e}", file=sys.stderr)


# -- what it says ----------------------------------------------------------


def _print_report(args: argparse.Namespace, vm: VMInfo) -> None:
    if args.json:
        created = {"action": "created", "name": vm.name, "status": "running"}
        print(json.dumps({**created, "owner_id": vm.owner_id}))
    elif not getattr(args, "_quiet", False):
        print(
            f"VM created: {vm.name}\n"
            f"  ip:    {vm.ip}\n"
            f"  pid:   {vm.pid}\n"
            f"  owner: {vm.owner_id}\n"
            f"  disks: {_disks_desc(vm)}\n"
            f"  cache: {_cache_desc(vm)}"
            + (f"\n  OST PI: {vm.ost_pi}" if vm.ost_pi else "")
            + (
                f"\n  nvme:  {nvme_summary(vm.nvme_sizes)}"
                if vm.nvme_sizes
                else ""
            )
        )


def _disks_desc(vm: VMInfo, each: str = "") -> str:
    """The data disks of *vm*, "1 MDT + 2 OST, in DIR, preallocated
    (MODE)", with *each* after their number."""
    if vm.disks_from:
        return f"those of {vm.disks_from}, shared"
    return (
        f"{vm.mdt_disks} MDT + {vm.ost_disks} OST{each}"
        + (", shared" if vm.share_disks else "")
        + (f", in {vm.disk_dir}" if vm.disk_dir else "")
        + (f", preallocated ({vm.disk_prealloc})" if vm.disk_prealloc else "")
    )


def _cache_desc(vm: VMInfo) -> str:
    """The QEMU cache mode of *vm*'s disks."""
    mode = vm.cache_mode + ("" if vm.disk_cache else " (default)")
    has_data = vm.mdt_disks + vm.ost_disks > 0 or vm.disks_from
    if has_data and vm.data_cache_mode != vm.cache_mode:
        return f"{mode}, {vm.data_cache_mode} on the shared data disks"
    return mode


def _print_plan(args: argparse.Namespace, vm: VMInfo, exists: bool) -> None:
    """Report what `create` would do, for --dry-run."""
    given = VMOptions.from_args(args)
    ip = getattr(args, "ip", None)
    if args.json:
        plan = {
            option.name: getattr(given, option.name)
            for option in OPTIONS
            if option.passed
        }
        # As `create --json` has them, or about this create alone.
        for name in ("mem", "disk_size", "root_size", "nic", "nvme"):
            del plan[name]
        for name in ("creation_id", "require_new"):
            del plan[name]
        plan |= {
            "action": "would-create",
            "name": vm.name,
            "already_exists": exists,
            "backend": whpx_create.name_of(vm.backend),
            "target": vm.os_id,
            "variant": vm.variant,
            "arch": vm.arch,
            "kernel": vm.kernel,
            "kernel_version": vm.kver,
            "image": vm.image,
            "mem_mb": vm.mem,
            "disk_size_mb": vm.disk_size >> 20,
            "root_size_mb": vm.root_size >> 20,
            "ip": ip,
            "tap": vm.tap,
            "mac": vm.mac,
            "extra_nics": [str(n) for n in vm.nics],
            "nvme_sizes": vm.nvme_sizes,
            "timewarp": bool(getattr(args, "timewarp", False)),
        }
        print(json.dumps(plan))
        return

    if exists:
        print(
            f"VM '{vm.name}' already exists -- create would converge it "
            f"(and start it if stopped) rather than build the below."
        )
    print(f"Would create VM: {vm.name}")
    if vm.backend:
        print(f"  backend: {vm.backend}")
    print(f"  target:  {vm.os_id} (arch={vm.arch} variant={vm.variant})")
    print(f"  kernel:  {vm.kver}")
    print(f"           {vm.kernel}")
    print(f"  image:   {vm.image}")
    print(f"  cpu/mem: {vm.vcpus} vcpus, {vm.mem} MB")
    print(f"  disks:   {_disks_desc(vm, f' @ {vm.disk_size >> 20}M each')}")
    print(f"  cache:   {_cache_desc(vm)}")
    if vm.nvme_sizes:
        print(f"  nvme:    {nvme_summary(vm.nvme_sizes)}")
    print(f"  root:    {_size_label(vm.root_size)}")
    # The IP is claimed under a lock by the step this stops short of, so
    # there is no honest way to name the one a real run would get.
    print(f"  ip:      {ip or 'next free (auto)'}")
    print(f"  tap/mac: {vm.tap} / {vm.mac}")
    for line in given.plan(
        *("target", "arch", "kernel", "variant", "backend", "vcpus", "mem"),
        *("mdt_disks", "ost_disks", "disk_size", "root_size", "nvme"),
        *("share_disks", "disks_from", "disk_dir", "disk_cache"),
        *("disk_prealloc", "owner_id", "creation_id", "require_new"),
    ):
        print(line)
    if vm.timewarp:
        print("  timewarp: on")
    print(f"  owner:   {vm.owner_id}")
    print("Nothing was written.  Re-run without --dry-run to create it.")
