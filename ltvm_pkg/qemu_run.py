"""QEMU process management and subprocess helpers."""

from __future__ import annotations

import configparser
import functools
import hashlib
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from . import (
    bridge_addresses,
    disk_io,
    fork_net,
    guest_reclaim,
    host_dump,
    host_ksm,
    host_nics,
    l3_bind,
    numa_dist,
    page_reporting,
    power_api,
    qemu_scope,
    rootless,
    shmrdma,
    site_config,
    vcpu_pin,
    vm_state,
    whpx_qmp,
)
from .host_setup import is_macos, socket_vmnet_socket_path
from .kernel_store import initramfs_for
from .nic_cmdline import fork_nics, network_names, prefixes
from .nic_spec import NicSpec, speed_device_opts
from .priv import invoking_user, sudo_run
from .vm_state import (
    BRIDGE,
    EXIT_ERROR,
    GATEWAY,
    SHARED_DISK_CACHE,
    VMInfo,
    VMNotFound,
    qemu_binary_for_arch,
    qemu_machine_for_arch,
)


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


def hvf_el2_supported() -> bool:
    """Return whether this Apple Silicon host can expose Arm EL2."""
    if not is_macos() or platform.machine() != "arm64":
        return False

    import ctypes

    try:
        hvf = ctypes.CDLL(
            "/System/Library/Frameworks/Hypervisor.framework/Hypervisor"
        )
        query = hvf.hv_vm_config_get_el2_supported
    except (OSError, AttributeError):
        return False
    query.argtypes = [ctypes.POINTER(ctypes.c_bool)]
    query.restype = ctypes.c_int
    supported = ctypes.c_bool()
    return query(ctypes.byref(supported)) == 0 and supported.value


def qemu_supports_hvf_vgic(binary: str) -> bool:
    """QEMU 11.1 introduced both the HVF platform GIC and EL2 support."""
    try:
        result = run([binary, "--version"], check=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    version = re.search(r"\bversion (\d+)\.(\d+)\.(\d+)\b", result.stdout)
    return version is not None and tuple(map(int, version.groups())) >= (
        11,
        1,
        0,
    )


def mem_merge_arg(no_ksm: bool) -> str:
    """The -machine suffix that keeps a --no-ksm VM's RAM out of KSM.

    Nothing on macOS, which has no page merging to opt out of.
    """
    return ",mem-merge=off" if no_ksm and not is_macos() else ""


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


# shmrdmad maps at most this many guest RAM regions (VU_MAX_REGIONS).
# Shared RAM is one memfd per NUMA node.  On x86 the 32-bit PCI hole
# and the VGA hole at 0xa0000 each split a node, for two more regions.
SHMRDMAD_MAX_REGIONS = 8


def shared_numa_problem(nodes: int, arch: str = "x86_64") -> str | None:
    """Why shmrdmad cannot map a VM of *nodes* NUMA nodes, or None."""
    most = SHMRDMAD_MAX_REGIONS - (2 if arch in ("x86_64", "amd64") else 1)
    if nodes > most:
        return (
            f"--numa-nodes {nodes} with --shmrdma or a shmnet NIC: "
            f"shmrdmad maps at most {most} nodes on {arch}"
        )
    return None


def numa_problem(
    vcpus: int, mem: int, nodes: int, shared: bool = False, arch: str = "x86_64"
) -> str | None:
    """Why *nodes* NUMA nodes cannot split this VM, or None if they can."""
    if nodes < 0:
        return f"--numa-nodes must be >= 0 (got {nodes})"
    if nodes <= 1:
        return None
    if shared and (problem := shared_numa_problem(nodes, arch)):
        return problem
    if vcpus % nodes:
        return f"--numa-nodes {nodes} must divide the {vcpus} vCPUs evenly"
    if mem // nodes < 128:
        return f"{mem} MB is under 128 MB for each of {nodes} NUMA nodes"
    return None


def host_node_cpus(node: int) -> str:
    """The cpulist of host NUMA node *node*, or "" if it has none."""
    try:
        return (
            Path(f"/sys/devices/system/node/node{node}/cpulist")
            .read_text()
            .strip()
        )
    except OSError:
        return ""


@functools.cache
def ksmtuned_visible(qemu_bin: str, kvm: bool) -> list[str]:
    """argv that runs *qemu_bin* with its bare name as argv[0] under KVM.

    ksmtuned counts guest memory from ``pgrep -f
    '^qemu-system.*-enable-kvm'``, which a full path such as
    /opt/qemu/bin/qemu-system-x86_64 never matches, so it saw no ltvm
    guests and kept KSM off.  comm and /proc/PID/exe are unchanged.
    """
    if not kvm:
        return [qemu_bin]
    return ["bash", "-c", 'exec -a "${0##*/}" "$0" "$@"', qemu_bin]


_MACHINE_RE = re.compile(r"^(?:pc-q35|virt)-(\d+)\.(\d+)$")


@functools.cache
def machine_types(qemu_bin: str) -> dict[str, bool]:
    """The machine types *qemu_bin* has, and whether each is current
    (not deprecated)."""
    try:
        r = subprocess.run(
            [qemu_bin, "-machine", "help"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return {
        line.split()[0]: "(deprecated)" not in line
        for line in r.stdout.splitlines()[1:]
        if line.strip()
    }


def newest_machine(arch: str, qemu_bin: str = "") -> str:
    """The newest upstream machine type of *qemu_bin* (the installed
    QEMU), such as pc-q35-11.2, or "" when it has none.

    A distro's own alias (Ubuntu's pc-q35-noble) is passed over: no other
    QEMU has it.
    """
    prefix = "virt-" if arch == "aarch64" else "pc-q35-"
    qemu_bin = qemu_bin or qemu_binary_for_arch(arch)
    found = [
        (int(m[1]), int(m[2]), name)
        for name, current in machine_types(qemu_bin).items()
        if current
        and name.startswith(prefix)
        and (m := _MACHINE_RE.match(name))
    ]
    return max(found)[2] if found else ""


def bound_node(vm: VMInfo, qemu_bin: str) -> int:
    """The host node QEMU itself binds *vm*'s RAM to, or -1."""
    bind = vm.host_node >= 0 and qemu_binds_numa(qemu_bin)
    return vm.host_node if bind else -1


def machine_for(vm: VMInfo) -> str:
    """The -machine value for *vm*, before the options its RAM adds."""
    arch = vm.arch or "x86_64"
    machine = qemu_machine_for_arch(arch)
    if not vm.machine:
        return machine
    options = machine.partition(",")[2]
    # The guest never uses the HPET, and QEMU 9.2 and later wake the host
    # 1000 times a second to run it.
    hpet = ",hpet=off" if arch == "x86_64" else ""
    return f"{vm.machine},{options}{hpet}"


@dataclass(frozen=True)
class Accel:
    """How QEMU runs a guest: the accelerator's name, its arguments, the
    -machine value before the options its RAM adds, and the -cpu model."""

    name: str
    args: list[str]
    machine: str
    cpu: str


def _warn_no_nesting(vm: VMInfo, why: str) -> None:
    print(
        f"warning: '{vm.name}' starts without nested virtualization: {why}",
        file=sys.stderr,
    )


def accel_options(vm: VMInfo, qemu_bin: str) -> Accel:
    """The accelerator *vm* starts with, and what it asks of QEMU."""
    arch = vm.arch or "x86_64"
    name = vm_state.accel_for(arch)
    machine = machine_for(vm)
    args = []
    if name == "kvm":
        # ksmtuned starts KSM only for processes whose command line
        # starts with "qemu-system" and holds -enable-kvm.
        args = ["-enable-kvm"]
    elif name == "hvf" and arch == "aarch64":
        macos_major = int(platform.mac_ver()[0].partition(".")[0] or 0)
        if not qemu_supports_hvf_vgic(qemu_bin):
            # It has no GIC but its own.
            if vm.nesting:
                _warn_no_nesting(vm, "it needs QEMU 11.1 (./ltvm install)")
        elif vm.nesting and not vm.fork_ram and hvf_el2_supported():
            # A guest at EL2 needs Apple's GIC, and hangs after its saved
            # state is loaded, so a fork gets none.
            machine += ",virtualization=on"
        else:
            if vm.nesting and not vm.fork_ram:
                _warn_no_nesting(vm, "it needs an M3 or later and macOS 15")
            # Apple's GIC needs macOS 15.
            if macos_major < 15:
                machine = machine.replace(",accel=hvf", "")
                args = ["-accel", "hvf,kernel-irqchip=off"]
    # "-cpu host" is only valid with a hardware accelerator; TCG needs a
    # real model.
    #
    # For x86_64 TCG we use Nehalem rather than the default qemu64.  Rocky
    # 9 (and any EL9-derived userspace) ships glibc compiled for the
    # x86-64-v2 microarchitecture level, which requires CMPXCHG16B, LAHF
    # /SAHF, POPCNT, SSE3/SSSE3/SSE4.1/SSE4.2.  qemu64 exposes none of
    # those, so /sbin/init aborts with "Fatal glibc error: CPU does not
    # support x86-64-v2" and the kernel panics.  Nehalem (Intel 2008) is
    # the baseline CPU model that satisfies v2 in full.
    if name != "tcg":
        cpu = "host"
    else:
        cpu = "cortex-a57" if arch == "aarch64" else "Nehalem"
    return Accel(name, args, machine, cpu)


def _settle_machine(vm: VMInfo, qemu_bin: str) -> None:
    """Move a cold-starting *vm* to a machine type *qemu_bin* has, after
    a change to an older QEMU or one that dropped the recorded type."""
    types = machine_types(qemu_bin)
    if not vm.machine or not types or vm.machine in types:
        return
    new = newest_machine(vm.arch or "x86_64", qemu_bin)
    if not new:
        die(f"'{vm.name}' needs machine type {vm.machine}, not in {qemu_bin}")
    print(
        f"note: {qemu_bin} has no machine type {vm.machine}; "
        f"'{vm.name}' now uses {new}, and its memory snapshots no longer "
        f"restore",
        file=sys.stderr,
    )
    vm.machine = new
    vm._update_fields({"MACHINE": new})


def qemu_binds_numa(qemu_bin: str) -> bool:
    """Whether *qemu_bin* can bind memory backends to host nodes.

    host-nodes= needs a QEMU built with libnuma; without it QEMU
    refuses to start ("NUMA node binding are not supported").
    """
    try:
        r = subprocess.run(
            ["ldd", qemu_bin], capture_output=True, text=True, check=False
        )
    except OSError:
        return False
    return "libnuma" in r.stdout


def host_node_prefix(node: int, qemu_binds: bool) -> list[str]:
    """The command that runs QEMU on host node *node*'s CPUs.

    When QEMU cannot bind its memory itself, numactl binds it from
    outside if the host has it; otherwise the vCPU threads, pinned to
    the node, still fault guest memory in there first.
    """
    if not qemu_binds and shutil.which("numactl"):
        return ["numactl", f"--cpunodebind={node}", f"--membind={node}"]
    return ["taskset", "-c", host_node_cpus(node)]


def host_node_problem(node: int, *, backend: str = "") -> str | None:
    """Why *node* cannot hold a VM on this host, or None if it can."""
    if backend:
        from . import whpx_placement

        return whpx_placement.host_node_problem(node)
    if node < 0:
        return None
    if not host_node_cpus(node):
        nodes = sorted(
            p.name.removeprefix("node")
            for p in Path("/sys/devices/system/node").glob("node[0-9]*")
        )
        return (
            f"--host-node {node}: this host has no NUMA node {node} with "
            f"CPUs (its nodes: {', '.join(nodes) or 'none'})"
        )
    return None


_FILE_BACKEND = "memory-backend-file"


def smp_args(
    vcpus: int,
    mem: int,
    nodes: int,
    dist: str = "",
    shared: bool = False,
    host_node: int = -1,
    shared_backend: str = "",
    host_policy: str = "bind",
    ram_backend: str = "memory-backend-ram",
    ram_options: str = "",
    ram_id: str = "ram0",
) -> list[str]:
    """-smp, -m and, for a simulated NUMA layout, -numa arguments.

    Each node is one socket with an equal share of the vCPUs and its own
    memory backend; memory is split in whole 2 MB units, the last node
    taking the remainder, so the backends add up to -m exactly.  *dist*
    is the stored distance table (numa_dist.format_matrix); empty leaves
    QEMU's 10/20 default.

    *shared* backs guest RAM with a shared memfd (POSIX shm on macOS),
    which a vhost-user backend (shmrdmad) can map.  *host_node* binds
    guest RAM to that host NUMA node. Without guest NUMA nodes, -machine
    must name the explicit backend using *ram_id*.  A memory-backend-file's
    file, named in *ram_options*, holds the RAM of every node in turn.
    """
    shared_backend = shared_backend or shmrdma.SHARED_RAM_BACKEND
    backend = shared_backend if shared else ram_backend
    share = ",share=on" if shared else ""
    options = share + ram_options
    if host_node >= 0:
        options += f",host-nodes={host_node},policy={host_policy}"
    if nodes <= 1:
        if shared or ram_options or host_node >= 0:
            return [
                "-smp",
                str(vcpus),
                "-m",
                str(mem),
                "-object",
                f"{backend},id={ram_id},size={mem}M{options}",
            ]
        return ["-smp", str(vcpus), "-m", str(mem)]
    per_cpu = vcpus // nodes
    per_mem = (mem // nodes) // 2 * 2
    args = [
        "-smp",
        f"{vcpus},sockets={nodes},cores={per_cpu},threads=1",
        "-m",
        str(mem),
    ]
    for i in range(nodes):
        size = per_mem if i < nodes - 1 else mem - per_mem * (nodes - 1)
        first = i * per_cpu
        cpus = f"{first}-{first + per_cpu - 1}" if per_cpu > 1 else f"{first}"
        part = f",offset={i * per_mem}M" if backend == _FILE_BACKEND else ""
        args += [
            "-object",
            f"{backend},id=numa{i},size={size}M{options}{part}",
            "-numa",
            f"node,nodeid={i},cpus={cpus},memdev=numa{i}",
        ]
    if dist:
        args += numa_dist.qemu_args(numa_dist.parse_matrix(dist))
    return args


def _disk_arg(
    vm: VMInfo,
    drive_id: str,
    disk: Path,
    cache: str,
    prealloc: str,
    fmt: str = "raw",
    *,
    iothread: bool = True,
) -> str:
    # Discard and zero writes would punch holes in a preallocated disk.
    zeroes = (
        "discard=ignore,detect-zeroes=off"
        if prealloc
        else "discard=unmap,detect-zeroes=unmap"
    )
    drive = f"id={drive_id},file={disk},format={fmt},if=none,{zeroes}"
    if cache:
        drive += f",cache={cache}"
    return drive + disk_io.drive_options(
        vm, disk, fmt, cache, iothread=iothread
    )


def data_disk_args(vm: VMInfo, blk_driver: str = "virtio-blk-pci") -> list[str]:
    """The -device/-drive pairs for *vm*'s data disks (vdb, vdc, ...).

    A failover partner (``disks_from``) has no disks of its own and
    attaches its primary's, in the primary's order, so /dev/vdb is the
    same target on both guests.  QEMU locks an image against a second
    writer unless every QEMU that opens it says share-rw=on, so the
    primary (``share_disks``) and the partner both do.  A VM with
    neither gets its own disks exactly as before.

    Each takes the VM's cache mode, or SHARED_DISK_CACHE when shared.
    Preallocated disks ignore the guest's discards and zero writes,
    which would otherwise punch holes in them (mkfs discards the whole
    device).
    """
    if vm.disks_from:
        try:
            owner = VMInfo.load(vm.disks_from)
        except VMNotFound:
            die(
                f"'{vm.name}' attaches the disks of '{vm.disks_from}', "
                f"which does not exist"
            )
        if vm.backend != owner.backend:
            die(
                f"'{vm.name}' and '{owner.name}' use different backends: "
                "Windows and native QEMU cannot share the data disks"
            )
        if not owner.share_disks:
            die(
                f"'{vm.name}' attaches the disks of '{owner.name}', which "
                f"was not created with --share-disks"
            )
        source = owner
        shared = True
    else:
        source = vm
        shared = vm.share_disks
    cache = SHARED_DISK_CACHE if shared else vm.cache_mode
    disks = source.disk_paths()
    if source.ost_pi:
        disks = disks[: source.mdt_disks]
    if disks and source.disk_dir and not source.disk_dir_path.is_dir():
        die(
            f"the data disk directory of '{source.name}', "
            f"{source.disk_dir}, is not there (not mounted?)"
        )
    args: list[str] = []
    for n, disk in enumerate(disks, start=1):
        if not disk.exists():
            die(f"disk{n} missing for '{vm.name}': {disk}")
        device = f"{blk_driver},drive=disk{n}{disk_io.device_options(vm)}"
        if shared:
            device += ",share-rw=on"
        # Two QEMUs cannot both write a qcow2, so a pair has raw copies.
        fmt = "qcow2" if vm.fork_mb and not shared else "raw"
        drive = _disk_arg(
            vm, f"disk{n}", disk, cache, source.disk_prealloc, fmt
        )
        args += ["-device", device, "-drive", drive]
    return args


def nvme_disk_args(vm: VMInfo) -> list[str]:
    """Attach each local NVMe disk to its own PCI controller."""
    args: list[str] = []
    for n, disk in enumerate(vm.nvme_paths()):
        drive_id = f"nvme{n}"
        if not disk.exists():
            die(f"{drive_id} missing for '{vm.name}': {disk}")
        serial = f"ltvm-{vm.name}-{drive_id}"
        if len(serial) > 20:
            # The NVMe Identify Controller serial field is 20 bytes.
            serial = (
                "ltvm"
                + hashlib.blake2s(serial.encode(), digest_size=8).hexdigest()
            )
        drive = _disk_arg(
            vm,
            drive_id,
            disk,
            vm.cache_mode,
            vm.disk_prealloc,
            iothread=False,
        )
        args += [
            "-drive",
            drive,
            "-device",
            f"nvme,drive={drive_id},serial={serial}",
        ]
    if vm.ost_pi:
        from . import nvme_pi

        for n in range(1, vm.ost_disks + 1):
            drive_id = f"pi-ost{n}"
            disk = vm.disk_path(vm.mdt_disks + n)
            if not disk.exists():
                die(f"{drive_id} missing for '{vm.name}': {disk}")
            drive = _disk_arg(
                vm,
                drive_id,
                disk,
                vm.cache_mode,
                vm.disk_prealloc,
                "qcow2" if vm.backend else "raw",
                iothread=False,
            )
            args += [
                "-drive",
                drive,
                "-device",
                f"nvme,id={drive_id},serial={nvme_pi.serial(vm.name, n)}",
                "-device",
                f"nvme-ns,bus={drive_id},drive={drive_id},nsid=1,ms=8,mset=0,pi=1,"
                f"logical_block_size={nvme_pi.interval(vm.ost_pi, n)},"
                "physical_block_size=4096",
            ]
    return args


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


def _as_root(cmd: list[str]) -> list[str]:
    """Prefix sudo unless we already are root."""
    if os.geteuid() == 0:
        return cmd
    return ["sudo", *cmd]


def _prepare_log(vm: Any) -> None:
    """Make the QEMU log writable by whoever is running ltvm.

    SOCKETS is root-owned 0755 on purpose -- `doctor` asserts that mode
    -- so an unprivileged process cannot create a file in it, though it
    can write one it already owns.  Create the log as root once and hand
    it over, the same bargain the .info files get.  Without this,
    `ltvm create` and `ltvm start` fail for a non-root user with a
    PermissionError naming the log, which reads like a bug in the
    logging rather than a privilege boundary.
    """
    if os.access(vm.log_path, os.W_OK):
        return
    if os.geteuid() != 0:
        try:
            fd = os.open(
                vm.log_path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                0o644,
            )
            os.close(fd)
            return
        except PermissionError:
            pass
    sudo_run(["touch", str(vm.log_path)], quiet=True)
    owner = invoking_user()
    if owner:
        sudo_run(
            ["chown", f"{owner[0]}:{owner[1]}", str(vm.log_path)], quiet=True
        )
    sudo_run(["chmod", "644", str(vm.log_path)], quiet=True)


VHOST_NET = Path("/dev/vhost-net")


def vhost_net_setting() -> str:
    """``auto`` or ``off``: LTVM_VHOST_NET, else /etc/ltvm.conf's
    ``[network] vhost_net``, else auto."""
    where = "LTVM_VHOST_NET"
    value = os.environ.get(where)
    if value is None:
        where = f"[network] vhost_net in {site_config.path()}"
        try:
            parser = site_config.load()
            value = parser.get("network", "vhost_net", fallback="auto")
        except configparser.Error as e:
            _warn_ignored(where, str(e))
            value = "auto"
    value = value.strip().lower()
    if value in ("off", "0", "no", "false"):
        return "off"
    if value not in ("auto", "on", "1", "yes", "true", ""):
        _warn_ignored(where, f"it must be auto or off, not {value!r}")
    return "auto"


def vhost_net_usable(as_user: bool) -> bool:
    """Whether QEMU can turn on vhost-net, so vhost=on will not stop it.

    QEMU refuses to start when vhost=on cannot be set up, so the device
    must open read-write for whoever runs QEMU: this user when QEMU
    runs as the user, root otherwise (then the vhost_net module must be
    loaded, since root can open the node but gets ENODEV without it).
    """
    if vhost_net_setting() == "off" or not VHOST_NET.exists():
        return False
    try:
        fd = os.open(VHOST_NET, os.O_RDWR | os.O_CLOEXEC)
    except PermissionError:
        return not as_user and Path("/sys/module/vhost_net").is_dir()
    except OSError:
        return False
    os.close(fd)
    return True


def _off_lan(vm: VMInfo, addrs: list[str]) -> list[str]:
    """*addrs* (one per extra NIC) with a lan= NIC's left empty.

    A NIC on a host's own network must not take ltvm's automatic data
    address: other hosts' VMs on that network pick theirs from the same
    pool.  The guest leaves an empty entry unaddressed; a cluster across
    hosts gives the NIC its --cluster-subnet address.
    """
    return [
        "" if i < len(vm.nics) and vm.nics[i].lan else a
        for i, a in enumerate(addrs)
    ]


def _lan_refusal(vm: VMInfo, as_user: bool) -> str:
    """Why *vm*'s lan= NICs cannot be had, or ""."""
    lan = [n for n in vm.nics if n.lan]
    if not lan:
        return ""
    if vm.fork_ram:
        return "a fork has its source's MAC addresses: no lan= NIC"
    for nic in lan:
        if problem := host_nics.problem(nic):
            return problem
    if as_user:
        return ""
    # Install gives the devices to users; a root QEMU is the old way,
    # on a host install did not prepare or for a device it was not told of.
    why = [
        host_nics.problem(n) for n in vm.nics if host_nics.needs_root(n)
    ] or rootless.readiness().problems
    return "a lan= NIC is for a VM run without root: " + (
        "; ".join(why) or "run ltvm as your own user"
    )


def bridge_netdev(
    netdev_id: str,
    tap: str,
    helper: Path | None,
    vhost: bool,
    bridge: str = BRIDGE,
) -> str:
    """The -netdev of a virtio-net NIC on a bridge (Linux).

    -netdev bridge has no vhost option, but a tap netdev runs the same
    bridge helper given helper= and br=, so that is the spelling when
    vhost-net is on.  Without a helper ltvm made the TAP itself.
    """
    on = ",vhost=on" if vhost else ""
    if helper is not None:
        if vhost:
            return f"tap,id={netdev_id},helper={helper},br={bridge}{on}"
        return f"bridge,id={netdev_id},br={bridge},helper={helper}"
    return f"tap,id={netdev_id},ifname={tap},script=,downscript={on}"


@dataclass(frozen=True)
class _Place:
    """The host CPUs a VM's QEMU goes on."""

    pin: vcpu_pin.Plan | None = None
    l3: l3_bind.Choice | None = None


def _shmrdma_preflight(vm: VMInfo) -> None:
    """Refuse *vm* if the host or its image lacks what its shmrdma
    device, shmnet NICs or --host-node need, and start ltvm's shmrdmad
    for it if it uses that one."""
    from . import shmrdma_req

    feats = shmrdma_req.features_of(
        vm.shmrdma, vm.nics, vm.host_node, vm.p2pmem
    )
    if not feats:
        return
    rdma = bool(vm.shmrdma) or any(n.type == "shmrdma" for n in vm.nics)
    if not vm.kernel:
        die(f"VM '{vm.name}' has no kernel path set — recreate with --target")
    target = shmrdma_req.Target(
        vm.os_id or "this target",
        image=Path(vm.image) if vm.image else None,
        kernel_dir=Path(vm.kernel).parent,
        arch=vm.arch or None,
        has_kmod=shmrdma.vm_has_kmod(vm) if rdma else None,
    )
    why = shmrdma_req.refusal(
        feats,
        target if rdma and vm.image else None,
        arch=vm.arch or None,
        backend=vm.backend,
    )
    if why:
        die(f"{vm.name}: {why}")
    if vm.shared_ram and not vm.backend:
        shmrdma.start_for(vm)


# An NMI injected from the host (`ltvm vm nmi`) panics into kdump with
# no ssh needed, which is when it is wanted: the guest has stopped
# answering.  QEMU delivers it as an ISA SERR NMI, which panics only
# with panic_on_unrecovered_nmi; the other two cover other kernels.
# sysctl.* on the cmdline needs 5.8 or later; the guest's sysctl.d
# drop-in (vm_commands.NMI_SYSCTL_CONF) covers rocky8's 4.18.  x86 only:
# the knobs are CONFIG_X86.
NMI_PANIC_ARGS = (
    " unknown_nmi_panic sysctl.kernel.panic_on_unrecovered_nmi=1"
    " sysctl.kernel.panic_on_io_nmi=1"
)

# With [host] tick = periodic (docs/VM_EXIT_OVERHEAD.md).
KVM_TICK_ARGS = " nohz=off"
TICK_SETTINGS = ("auto", "periodic", "tickless")

# The TSC as the guest's clock (docs/VM_EXIT_OVERHEAD.md).  tsc=reliable
# because the guest cannot see that the host's TSC is invariant: an AMD
# guest with several CPUs otherwise takes the TSC out of the running.
KVM_TSC_CLOCK_ARGS = " clocksource=tsc tsc=reliable"
CLOCK_SETTINGS = ("auto", "tsc", "kvm-clock")
HOST_CLOCKSOURCE = Path(
    "/sys/devices/system/clocksource/clocksource0/current_clocksource"
)


def _host_setting(key: str, settings: tuple[str, ...]) -> str:
    """``[host] key`` from /etc/ltvm.conf: one of *settings*, the first
    when the file does not say or says something else."""
    where = f"[host] {key} in {site_config.path()}"
    try:
        parser = site_config.load()
        setting = parser.get("host", key, fallback=settings[0]).strip()
    except configparser.Error as e:
        _warn_ignored(where, str(e))
        return settings[0]
    if setting not in settings:
        _warn_ignored(
            where,
            f"{key} must be one of {', '.join(settings)}, not {setting!r}",
        )
        return settings[0]
    return setting


# What _warn_ignored has said: a setting is read at every start.
_host_settings_warned: set[str] = set()


def _warn_ignored(setting: str, problem: str) -> None:
    warned = f"warning: ignoring {setting}: {problem}"
    if warned not in _host_settings_warned:
        _host_settings_warned.add(warned)
        print(warned, file=sys.stderr)


def periodic_tick() -> bool:
    """Whether an x86_64 KVM guest boots with ``nohz=off``.

    Whole suites ran as fast tickless as with the tick and took 8% less
    host CPU (docs/VM_EXIT_OVERHEAD.md), so ``auto`` is tickless.
    ``[host] tick = periodic`` in /etc/ltvm.conf turns the tick on.
    """
    return _host_setting("tick", TICK_SETTINGS) == "periodic"


def tsc_clock() -> bool:
    """Whether an x86_64 KVM guest boots with the TSC as its clock.

    QEMU's ``-cpu host`` leaves out the invariant TSC flag, so a guest
    chooses kvm-clock and every time read goes through the paravirtual
    clock (docs/VM_EXIT_OVERHEAD.md).  ``auto`` gives it the TSC when
    the host's own clock is the TSC, which is the host kernel saying
    the counter is stable and the same on every CPU.  ``[host] clock =
    kvm-clock`` in /etc/ltvm.conf keeps the guest kernel's choice, and
    ``tsc`` does not look at the host.
    """
    setting = _host_setting("clock", CLOCK_SETTINGS)
    if setting != "auto":
        return setting == "tsc"
    try:
        return HOST_CLOCKSOURCE.read_text().strip() == "tsc"
    except OSError:
        return False


def _boot_address(vm: VMInfo) -> tuple[str, str, str]:
    """The IP, MAC and gateway eth0 boots with."""
    if vm.fork_network:
        # Images put LNet on the extra TCP interface.
        ip = vm.ip.replace("10.77.", "10.78.", 1)
        return ip, "52:54:00:78:00:15", "10.78.0.2"
    return vm.ip, vm.mac, "10.77.0.2" if vm.fork_ram else GATEWAY


def _clock_args(vm: VMInfo) -> str:
    """The guest kernel's tick and clock arguments under KVM."""
    if vm.arch not in ("", "x86_64") or vm_state.accel_for("x86_64") != "kvm":
        return ""
    args = KVM_TICK_ARGS if periodic_tick() else ""
    if vm.fork_ram or vm.cluster_fork:
        args += " clocksource=kvm-clock"
    elif tsc_clock():
        args += KVM_TSC_CLOCK_ARGS
    return args


def _boot_args(vm: VMInfo, clock: str, memory: str) -> str:
    """The guest's kernel command line.

    *clock* and *memory* are the arguments that depend on the host and
    its accelerator, each empty or starting with a space.
    """
    # aarch64 virt uses PL011 UART (ttyAMA0); x86 uses 8250 (ttyS0)
    console = "ttyAMA0" if vm.arch == "aarch64" else "ttyS0"

    # Thread the list of extra NIC *types* onto the kernel cmdline as
    # fc_nics=<csv>.  rc.local uses this to drive per-type setup for
    # each extra interface (eth1, eth2, ...).  The mgmt NIC (eth0) is
    # still configured from fc_ip / fc_gw / fc_name as before.
    # Empty list -> omit the parameter entirely so existing single-NIC
    # VMs' cmdline is byte-identical to the pre-feature path.
    extra_nics = vm.extra_nics()
    fc_nics_fragment = ""
    fc_nic_ips_fragment = ""
    fc_nic_prefixes_fragment = ""
    fc_nic_ip6s_fragment = ""
    fc_nic_ip6_prefixes_fragment = ""
    fc_nic_numa_fragment = ""
    if extra_nics:
        # Each entry is TYPE[;BDF] (NicSpec.cmdline_entry); rc.local
        # turns the BDF's ';' back into ':'.
        cmdline_types = [
            nic.cmdline_entry() for (_idx, nic, _tap, _mac) in extra_nics
        ]
        fc_nics_fragment = f" fc_nics={','.join(cmdline_types)}"
        # Extra-NIC IPs.  Same index order as fc_nics; i.e. the Nth
        # entry in fc_nic_ips is the IP that rc.local should assign
        # to eth{N+1}.  Empty IPs (shouldn't happen on a freshly
        # created VM but may on an old .info file) become bare commas
        # so rc.local can count positions.
        #
        # fc_nic_ips carries bare dotted quads, never a /prefix: an
        # image older than fc_nic_prefixes appends its own "/24" and
        # would silently assign nothing if the address already had one.
        # The prefix travels in its own parallel array, which such an
        # image simply ignores -- and 24 is what it assumes anyway.
        if vm.nic_ips:
            fc_nic_ips_fragment = (
                f" fc_nic_ips={','.join(_off_lan(vm, vm.nic_ips))}"
            )
            fc_nic_prefixes_fragment = " fc_nic_prefixes=" + prefixes(vm)
        # The extras' IPv6 addresses travel in their own pair of
        # parallel arrays, omitted entirely when there are none: a VM
        # created before extras carried IPv6 keeps a byte-identical
        # cmdline, and an image built before them ignores two unknown
        # parameters.
        if vm.nic_ip6s:
            fc_nic_ip6s_fragment = (
                f" fc_nic_ip6s={','.join(_off_lan(vm, vm.nic_ip6s))}"
            )
            fc_nic_ip6_prefixes_fragment = " fc_nic_ip6_prefixes=" + prefixes(
                vm, ipv6=True
            )
        # NUMA node per extra NIC (--nic ...,node=N), empty for none.
        # rc.local sets each node through sysfs and rebinds the driver
        # before it gives the NIC its address; see the comment there.
        # Omitted when no NIC has a node, so the cmdline of every other
        # VM is unchanged; an older image ignores it.
        if any(nic.node is not None for (_i, nic, _t, _m) in extra_nics):
            fc_nic_numa_fragment = " fc_nic_numa=" + ",".join(
                "" if nic.node is None else str(nic.node)
                for (_i, nic, _t, _m) in extra_nics
            )
    boot_ip, _, gateway = _boot_address(vm)
    boot_args = (
        f"console={console} reboot=k {host_dump.boot_args(vm)} "
        f"net.ifnames=0 biosdevname=0 "
        f"systemd.journald.forward_to_console=1 systemd.log_target=console "
        f"root=/dev/vda rootflags=discard rw fc_ip={boot_ip} fc_gw={gateway} "
        f"fc_name={vm.fork_hostname or vm.name}"
    )
    if vm.fork_network:
        boot_args += fork_nics(vm)
    else:
        boot_args += (
            f"{fc_nics_fragment}"
            f"{fc_nic_ips_fragment}"
            f"{fc_nic_prefixes_fragment}"
            f"{fc_nic_ip6s_fragment}"
            f"{fc_nic_ip6_prefixes_fragment}"
            f"{fc_nic_numa_fragment}"
            f"{network_names(vm)}"
            f"{' fc_shmrdma=1' if vm.shmrdma else ''}"
        )
    if vm.arch in ("", "x86_64"):
        boot_args += NMI_PANIC_ARGS
    boot_args += clock
    # Quiet kernel boot messages: each console byte is a VM exit, and
    # nested on a loaded host the kernel's boot log alone cost 2.5s of
    # every create.  journald still forwards to the console, so a boot
    # keeps showing progress (wait_for_ssh watches for it), and once
    # ssh answers _seed_kdump_boot puts the kernel's own console level
    # back for the rest of this boot and every later one, so oopses and
    # Lustre console messages during tests are logged as before.
    # Before the user's arguments, so loglevel= or debug there wins.
    boot_args += " quiet"
    boot_args += memory
    # QEMU places the P2P BAR at the top of the 64-bit window, above the
    # direct map KASLR sizes from RAM, and the P2PDMA core then refuses it.
    if vm.p2pmem:
        boot_args += " nokaslr"
    # Last, so that a parameter whose last occurrence wins
    # (crashkernel=, panic=) takes the user's value.
    if vm.kernel_args:
        boot_args += f" {vm.kernel_args}"

    # Linux reserves one byte of COMMAND_LINE_SIZE for the final NUL.
    # Check the complete UTF-8 request before changing TAPs or starting QEMU.
    try:
        boot_size = len(boot_args.encode("utf-8"))
    except UnicodeEncodeError:
        die("guest kernel command line is not valid UTF-8")
    if boot_size >= 2048:
        die(
            f"guest kernel command line is {boot_size} bytes; "
            "the limit is 2047 bytes"
        )
    return boot_args


def _verified_shm_sockets(vm: VMInfo) -> list[str]:
    """The shmrdmad sockets *vm*'s QEMU is to connect to, in vm_sockets()
    order, checked and recorded with the daemon behind them."""
    shm_socks = shmrdma.verify_sockets(vm) if vm.shared_ram else []
    shm_daemon = shmrdma.daemon_identity(vm, shm_socks)
    if shm_socks != vm.shm_sockets or shm_daemon != vm.shm_daemon:
        vm.shm_sockets = list(shm_socks)
        vm.shm_daemon = shm_daemon
        vm._update_fields(
            {"SHM_SOCKETS": "|".join(shm_socks), "SHM_DAEMON": shm_daemon}
        )
    return shm_socks


def _runs_as_user(vm: VMInfo, macos: bool) -> tuple[bool, Path | None]:
    """Whether *vm*'s QEMU runs as the user, not as root, and the bridge
    helper it then makes its TAPs with, if any.  Dies for a lan= NIC
    this host or this user cannot have."""
    # On a shared host QEMU runs as the user.  On Linux each NIC's tap
    # is created by the bridge helper and goes away with QEMU; on macOS
    # QEMU connects to socket_vmnet's socket itself.  Passthrough needs
    # a root QEMU unless install gave users the device (host_nics).
    helper: Path | None = None
    as_user = bool(vm.fork_ram)
    if macos and any(n.lan for n in vm.nics):
        die(f"{vm.name}: --nic tcp:lan= works on Linux hosts only")
    needs_root = any(host_nics.needs_root(n) for n in vm.nics)
    if not as_user and not needs_root and os.geteuid() != 0:
        ready = rootless.readiness()
        if ready.ok:
            helper = ready.helper
            as_user = True
    if problem := _lan_refusal(vm, as_user):
        die(f"{vm.name}: {problem}")
    return as_user, helper


@dataclass(frozen=True)
class _Network:
    """What the NICs of a VM being launched attach to on this host."""

    # socket_vmnet's socket, on macOS.
    vmnet_socket: str | None
    # QEMU's setuid bridge helper, on a shared Linux host.
    helper: Path | None
    # The TAPs ltvm made itself, to remove if the launch fails.
    taps: list[str]
    # NIC index -> descriptor of its macvtap port on a host interface.
    lan_taps: dict[int, int]


def _unknown_nic(vm: VMInfo, nic: NicSpec) -> NoReturn:
    die(
        f"internal error: launch_qemu saw unknown NIC type "
        f"{str(nic)!r} on VM {vm.name!r}"
    )


def _remove_taps(taps: list[str]) -> None:
    for tap in taps:
        sudo_run(["ip", "link", "del", tap], check=False, quiet=True)


def _add_tap(tap: str, user: str) -> None:
    """Make *tap*, which *user* may open, and join it to the bridge."""
    sudo_run(
        ["ip", "tuntap", "add", "dev", tap, "mode", "tap", "user", user],
        check=True,
        quiet=True,
    )
    sudo_run(
        ["ip", "link", "set", tap, "master", BRIDGE],
        check=True,
        quiet=True,
    )
    sudo_run(["ip", "link", "set", tap, "up"], check=True, quiet=True)


def _set_up_network(
    vm: VMInfo, macos: bool, helper: Path | None, ports: host_nics.Ports
) -> _Network:
    """Make the TAPs *vm*'s NICs need and take their ports."""
    extra_nics = vm.extra_nics()
    taps: list[str] = []
    tap_user: str | None = None
    vmnet_socket: str | None = None
    if macos:
        # No per-VM host device: socket_vmnet multiplexes every guest
        # onto one Unix socket managed by launchd.
        vmnet_socket = str(socket_vmnet_socket_path())
    elif helper is None and not vm.fork_ram:
        # On Linux the TAP is created with ``user $LOGNAME`` so QEMU can
        # attach to it without root via TUNSETIFF; the ``ip`` calls
        # themselves still need sudo for CAP_NET_ADMIN.
        import getpass

        tap_user = getpass.getuser()
        taps = [vm.tap] + [t for (_i, _n, t, _m) in extra_nics]
        try:
            bridge_addresses.refuse_running("TAP device", taps)
        except bridge_addresses.AddressError as exc:
            die(str(exc))
        # Recreate TAP and flush any stale ARP entry for this IP.  Also
        # tear down any extra-NIC TAPs from a previous launch so ``ltvm
        # start`` on a VM created with ``--nic tcp`` doesn't leak TAPs
        # across restarts.
        _remove_taps(taps)
        sudo_run(
            ["ip", "neigh", "flush", vm.ip, "dev", BRIDGE],
            check=False,
            quiet=True,
        )
        _add_tap(vm.tap, tap_user)

    lan_taps: dict[int, int] = {}
    for idx, nic, tap, mac in extra_nics:
        if nic.lan:
            if not host_nics.is_bridge(nic.lan):
                try:
                    lan_taps[idx] = ports.take(nic.lan, mac)
                except host_nics.NicUnavailable as e:
                    die(f"{vm.name}: {e}")
        elif nic.type in ("tcp", "softroce"):
            # softroce presents to QEMU exactly like tcp (a virtio-net
            # on the bridge); the rxe layer is built inside the guest
            # at boot via setup-nic-softroce.sh.
            if macos or helper is not None:
                continue
            # No fork has such a NIC (suite_fork.job_problem).
            assert tap_user is not None
            _add_tap(tap, tap_user)
        elif nic.type in ("passthrough", "shmnet", "shmrdma"):
            # No host TAP: the VF is attached directly to the guest
            # via vfio-pci (the host-side bind-to-vfio happened in
            # cmd_create), and a shmnet or shmrdma NIC is a port on
            # shmrdmad's switch.
            pass
        else:
            _unknown_nic(vm, nic)
    return _Network(vmnet_socket, helper, taps, lan_taps)


# q35 (x86) and virt (aarch64) both have a PCI bus, so virtio
# devices attach as virtio-*-pci.  Previously x86 used microvm and
# virtio-*-device (MMIO); q35 replaced microvm after benchmarking
# showed only ~300 ms of boot overhead.
_BLK_DRIVER = "virtio-blk-pci"
_NET_DRIVER = "virtio-net-pci"
_RNG_DRIVER = "virtio-rng-pci"


def _is_fork(vm: VMInfo) -> bool:
    """Whether *vm* is a fork or the template of one, whose RAM is that
    of _fork_ram_backend."""
    return bool(vm.fork_ram) or vm.cluster_fork


def _machine_args(
    vm: VMInfo,
    qemu_bin: str,
    accel: Accel,
    bind_node: int,
    fork_ram: tuple[str, str] | None,
) -> list[str]:
    """The QEMU binary, then the machine, CPUs and memory of *vm*."""
    shared = vm.shared_ram and not fork_ram
    machine = accel.machine
    if (shared or bind_node >= 0) and vm.numa_nodes <= 1:
        machine = f"{machine},memory-backend=ram0"
    if fork_ram and vm.numa_nodes <= 1:
        machine += ",memory-backend=pc.ram"
    machine += mem_merge_arg(vm.no_ksm)
    ram_backend, ram_options = "memory-backend-ram", ""
    if fork_ram and vm.numa_nodes > 1:
        ram_backend, ram_options = fork_ram
    return [
        *ksmtuned_visible(qemu_bin, accel.name == "kvm"),
        "-name",
        vm.name,
        *accel.args,
        "-machine",
        machine,
        "-cpu",
        accel.cpu,
        *smp_args(
            vm.vcpus,
            vm.mem,
            vm.numa_nodes,
            vm.numa_dist,
            shared=shared,
            host_node=bind_node,
            ram_backend=ram_backend,
            ram_options=ram_options,
        ),
    ]


def _nic_opts(vm: VMInfo) -> str:
    # The guest boots from -kernel, never from a NIC, and a boot ROM whose
    # size differs between QEMU builds stops a memory snapshot loading.
    return ",romfile=" if vm.machine else ""


def _netdev(
    net: _Network, netdev_id: str, tap: str, vhost: bool, lan: str = ""
) -> str:
    """The -netdev of a virtio-net NIC on ltvm's own network or, when it
    has a *lan*, on that bridge."""
    if net.vmnet_socket is not None:
        return (
            f"stream,id={netdev_id},addr.type=unix,"
            f"addr.path={net.vmnet_socket},server=off"
        )
    return bridge_netdev(netdev_id, tap, net.helper, vhost, lan or BRIDGE)


def _eth0_args(vm: VMInfo, net: _Network, vhost: bool) -> list[str]:
    """eth0 and, in a cluster fork, the NIC on its private segment."""
    boot_ip, boot_mac, gateway = _boot_address(vm)
    nic_opts = _nic_opts(vm)
    speed = speed_device_opts(vm.eth0_speed)
    if vm.fork_ram:
        subnet = "10.78.0.0" if vm.fork_network else "10.77.0.0"
        netdev = (
            f"user,id=net0,restrict=on,net={subnet}/24,host={gateway},"
            f"ipv6=off,dhcpstart={boot_ip},"
            f"hostfwd=tcp:127.0.0.1:{vm.ssh_port}-{boot_ip}:22,"
            + power_api.fork_forward(vm.name, subnet)
        )
    else:
        netdev = _netdev(net, "net0", vm.tap, vhost)
    args = [
        "-netdev",
        netdev,
        "-device",
        f"{_NET_DRIVER},netdev=net0,mac={boot_mac}{nic_opts}"
        + ("" if vm.fork_network else speed),
    ]
    if vm.fork_ram and vm.fork_network:
        # Lets the nodes send each other 64 KiB segments without checksums.
        vnet = fork_net.has_vnet_hdr(Path(vm.fork_network))
        args += [
            "-netdev",
            "stream,id=forklan,addr.type=unix,server=off,addr.path="
            + vm.fork_network.replace(",", ",,")
            + (",vnet-hdr=on" if vnet else ""),
            "-device",
            f"{_NET_DRIVER},netdev=forklan,mac={vm.mac}{nic_opts}" + speed,
        ]
    return args


def _switch_nic_args(
    vm: VMInfo, idx: int, nic: NicSpec, mac: str, sock: str
) -> list[str]:
    """A shmnet or shmrdma NIC: a port on shmrdmad's switch at *sock*."""
    # One queue pair unless queues=N: more spread many TCP
    # streams over the guest's vCPUs, but slowed socklnd with
    # conns_per_peer=4 on Sookie (2.0-2.4 GB/s against 2.7-3.3).
    q = nic.queues
    mq = f",queues={q}" if q > 1 else ""
    dev_mq = f",mq=on,vectors={2 * q + 2}" if q > 1 else ""
    # guest_ecn depends on receive TSO in the virtio spec.
    tso = "" if nic.tso else ",guest_tso4=off,guest_tso6=off,guest_ecn=off"
    return [
        "-chardev",
        f"socket,id=charnet{idx},path={sock}",
        "-netdev",
        f"vhost-user,id=net{idx},chardev=charnet{idx}{mq}",
        "-device",
        f"{_NET_DRIVER},netdev=net{idx},mac={mac},mrg_rxbuf=on"
        f"{dev_mq}{tso}{_nic_opts(vm)}",
    ]


def _extra_nic_args(
    vm: VMInfo, net: _Network, vhost: bool, shm_socks: list[str]
) -> list[str]:
    """The extra NICs, and the P2P memory and RDMA devices beside them.

    The netdevs are net1, net2, ... so they correspond 1:1 to the
    guest's eth1, eth2, ... (QEMU assigns PCI slots in args order on
    q35 / aarch64 virt).
    """
    # --p2pmem: its switch must exist before an RDMA device placed on it
    from . import p2pmem

    p2p = p2pmem.qemu_plan(vm, shmrdma.SHARED_RAM_BACKEND)
    args = [] if p2p is None else list(p2p.args)

    def rdma_device(idx: int, sock: str, tag: str) -> list[str]:
        bus = ""
        if p2p is not None and p2p.near == f"eth{idx}":
            bus = f",bus={p2p.rdma_bus}"
        return [
            "-chardev",
            f"socket,id=shmrdma{idx},path={sock}",
            "-device",
            # QEMU will not create its generic vhost-user-device from
            # the command line, so shmrdma rides on vhost-user-fs: three
            # vqs, and the guest driver claims the "shmrdma" tag.
            f"vhost-user-fs-pci,chardev=shmrdma{idx},tag={tag},"
            f"num-request-queues=2,queue-size=256{bus}",
        ]

    # vm_sockets() order: eth0's device, then each NIC's in NIC order
    socks = list(shm_socks)
    eth0_sock = socks.pop(0) if vm.shmrdma else ""
    for idx, nic, tap, mac in vm.extra_nics():
        if nic.type in ("tcp", "softroce"):
            if idx in net.lan_taps:
                netdev = f"tap,id=net{idx},fd={net.lan_taps[idx]}" + (
                    ",vhost=on" if vhost else ""
                )
            else:
                netdev = _netdev(net, f"net{idx}", tap, vhost, nic.lan)
            args += [
                "-netdev",
                netdev,
                "-device",
                f"{_NET_DRIVER},netdev=net{idx},mac={mac}{_nic_opts(vm)}"
                + speed_device_opts(nic.speed),
            ]
        elif nic.type in ("shmnet", "shmrdma"):
            args += _switch_nic_args(vm, idx, nic, mac, socks.pop(0))
            if nic.type == "shmrdma":
                # The RDMA device bound to this NIC: the guest driver
                # takes its GIDs from eth<idx>, named in the tag.
                args += rdma_device(idx, socks.pop(0), nic.shmrdma_tag(idx))
        elif nic.type == "passthrough":
            # pcie-root-port gives the vfio'd device a dedicated slot;
            # q35 and aarch64 virt both expose a PCIe root complex.
            # Chassis numbers must be unique per root port.
            args += [
                "-device",
                f"pcie-root-port,id=rp{idx},chassis={idx}",
                "-device",
                f"vfio-pci,host={nic.bdf},bus=rp{idx}",
            ]
        else:
            _unknown_nic(vm, nic)
    if vm.shmrdma:
        # A cluster fork's nodes only reach each other on eth1.
        tag = f"shmrdma{'@eth1' if vm.fork_network else ''}"
        args += rdma_device(0, eth0_sock, tag)
    return args


def _maps_template_privately(
    vm: VMInfo, incoming: bool, ram: Path | None
) -> bool:
    """Whether *vm* starts as a copy-on-write copy of a template's RAM."""
    return (
        _is_fork(vm)
        and incoming
        and not vm.shared_ram
        and (not vm.cluster_fork or ram is not None)
    )


def _fork_ram_backend(
    vm: VMInfo, incoming: bool, ram: Path | None, macos: bool
) -> tuple[str, str]:
    """The kind of backend that is a fork's or a fork template's RAM, and
    its options but the id and size."""
    if vm.shared_ram and macos:
        # macOS memory has no path by which ltvm could fill it.  QEMU saves
        # and loads it with the devices, as x-ignore-shared leaves out only
        # the RAM in a file.
        return shmrdma.SHARED_RAM_BACKEND, ",share=on"
    if (vm.fork_mb and not incoming) or (vm.cluster_fork and ram is None):
        # Never the template's file, which a boot would write to.
        if vm.shared_ram:
            return shmrdma.SHARED_RAM_BACKEND, ",share=on"
        return "memory-backend-ram", ""
    if incoming and vm.shared_ram:
        # A private mapping of the template's file would hide the
        # guest's writes from shmrdmad.
        assert ram is not None
        return _FILE_BACKEND, f",mem-path={ram},merge=off,share=on"
    fork_ram = vm.fork_ram or str(ram)
    merge = "on" if incoming and not (vm.no_ksm or macos) else "off"
    return (
        _FILE_BACKEND,
        f",mem-path={fork_ram.replace(',', ',,')},merge={merge},"
        + ("share=off,readonly=on,rom=off" if incoming else "share=on"),
    )


def _fork_args(vm: VMInfo, fork_ram: tuple[str, str]) -> list[str]:
    """What a fork or a fork template has that no other VM does: its RAM
    (a NUMA guest's is with its nodes, in _machine_args), and the port
    through which the guest is given a new identity."""
    backend, options = fork_ram
    ram = ["-object", f"{backend},id=pc.ram,size={vm.mem}M{options}"]
    return [
        *(ram if vm.numa_nodes <= 1 else []),
        "-uuid",
        str(uuid.uuid4()),
        # An aarch64 guest boots without ACPI, which describes it.
        *(
            ["-device", f"vmgenid,guid={uuid.uuid4()}"]
            if vm.arch in ("", "x86_64")
            else []
        ),
        "-chardev",
        f"socket,id=identity,path={vm.identity_path},server=on,wait=off",
        "-device",
        "virtio-serial-pci,id=forkserial",
        "-device",
        "virtserialport,bus=forkserial.0,chardev=identity,name=org.ltvm.fork",
    ]


def _fork_env(private: bool, macos: bool) -> dict[str, str]:
    """The environment of a fork's QEMU, or a fork template's."""
    env = dict(os.environ, QEMU_TEMPLATE_ANON_RECLAIM="1" if private else "0")
    if macos:
        # Saving the GIC's state uses Objective-C, which otherwise
        # aborts a process that -daemonize forked.
        env["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
    return env


def _run_qemu(
    vm: VMInfo,
    qemu_args: list[str],
    *,
    as_user: bool,
    env: dict[str, str] | None,
    fds: list[int],
) -> bool:
    """Run QEMU until it daemonizes, or die; True when it has a scope of
    its own."""
    _prepare_log(vm)
    with open(vm.log_path, "a") as log:
        # QEMU runs as root: it creates its pidfile and QMP socket in
        # the root-owned SOCKETS dir, and attaches the TAP.  The log
        # is opened here, unprivileged, and inherited as fd 1/2 --
        # sudo preserves those.
        argv = qemu_args if as_user else _as_root(qemu_args)
        scope = qemu_scope._guest_scope(vm) if as_user else []
        log.flush()
        logged = os.fstat(log.fileno()).st_size
        r = subprocess.run(
            [*scope, *argv],
            stdout=log,
            stderr=log,
            env=env,
            pass_fds=fds,
        )
        if (
            r.returncode != 0
            and scope
            and qemu_scope._scope_refused(vm.log_path, logged)
        ):
            r = subprocess.run(
                argv, stdout=log, stderr=log, env=env, pass_fds=fds
            )
            scope = []
    if r.returncode != 0:
        die(
            f"QEMU failed to start for '{vm.name}' "
            f"(rc={r.returncode}); see {vm.log_path}"
        )
    return bool(scope)


def _wait_for_pidfile(vm: VMInfo) -> None:
    # -daemonize returns once the parent exits, but the child may not
    # have written its pidfile yet.  Poll briefly so we don't false-
    # positive a successful launch into a rollback.
    for _ in range(20):
        if vm.pid_path.exists():
            break
        time.sleep(0.1)
    if not vm.pid_path.exists():
        die(
            f"QEMU pidfile not written within 2s: {vm.pid_path}; "
            f"QEMU likely failed to start"
        )


def _hand_over(vm: VMInfo, as_user: bool) -> int:
    """Give the user the pidfile and sockets QEMU made, and return its
    pid."""
    # QEMU wrote its pidfile as root, 0600, in a directory the
    # invoking user cannot write.  Hand it over before reading it,
    # the same bargain the QMP socket gets below -- a pid is not a
    # secret, and without this an unprivileged ltvm cannot read the
    # pid of the VM it just started.
    owner = invoking_user() if not as_user else None
    if owner is not None:
        sudo_run(
            ["chown", f"{owner[0]}:{owner[1]}", str(vm.pid_path)],
            check=False,
            quiet=True,
        )
    pid = int(vm.pid_path.read_text().strip())
    # QMP socket is created by QEMU (running as root) as 0600.  The
    # invoking human should be able to send NMI and other QMP
    # commands without sudo, so hand them the socket -- but keep it
    # 0600.  QMP exposes human-monitor-command and `migrate exec:`,
    # both of which spawn a shell as the QEMU process owner (root
    # for a VM created under sudo), so a world-writable socket in
    # the 0755 SOCKETS dir is local code execution as that owner.
    try:
        sockets = [vm.socket_path]
        if _is_fork(vm):
            sockets.append(vm.identity_path)
        if host_dump.watch_socket(vm.name).exists():
            sockets.append(host_dump.watch_socket(vm.name))
        if owner is not None:
            sudo_run(
                ["chown", f"{owner[0]}:{owner[1]}", *map(str, sockets)],
                check=False,
                quiet=True,
            )
        for sock in sockets:
            os.chmod(sock, 0o600)
    except OSError:
        pass
    return pid


def _start_qemu(
    vm: VMInfo,
    *,
    incoming: bool = False,
    ram: Path | None = None,
    place: _Place = _Place(),
    ports: host_nics.Ports,
) -> None:
    """Launch QEMU for ``vm``, held (launch_hold) with its memory
    admitted.  Other VMs start at the same time."""
    try:
        bridge_addresses.verify_start(vm)
    except bridge_addresses.AddressError as exc:
        die(str(exc))
    boot_args = _boot_args(vm, _clock_args(vm), guest_reclaim.kernel_args(vm))

    # Every refusal comes before the TAPs below: nothing removes them
    # if launch dies before QEMU starts.
    if not vm.kernel:
        die(f"VM '{vm.name}' has no kernel path set. Recreate with --target")
    kernel = Path(vm.kernel)

    shm_socks = _verified_shm_sockets(vm)
    problem = host_node_problem(vm.host_node)
    if problem:
        die(f"{vm.name}: {problem}")

    macos = is_macos()
    as_user, helper = _runs_as_user(vm, macos)
    has_passthrough = any(n.type == "passthrough" for n in vm.nics)
    if as_user and has_passthrough:
        host_nics.lift_memlock()
    if shm_socks and not as_user:
        shmrdma.check_root_reach(vm, shm_socks)
    net = _set_up_network(vm, macos, helper, ports)

    qemu_bin = qemu_binary_for_arch(vm.arch)
    if not incoming:
        _settle_machine(vm, qemu_bin)
    accel = accel_options(vm, qemu_bin)
    bind_node = bound_node(vm, qemu_bin)
    # In-kernel virtio-net datapath, where QEMU will be able to use it.
    vhost = not (macos or vm.fork_ram) and vhost_net_usable(as_user)

    fork_ram = (
        _fork_ram_backend(vm, incoming, ram, macos) if _is_fork(vm) else None
    )

    # The order of the devices decides their PCI addresses in the guest.
    qemu_args = [
        *_machine_args(vm, qemu_bin, accel, bind_node, fork_ram),
        "-kernel",
        str(kernel),
        "-append",
        boot_args,
        "-nodefaults",
        "-no-user-config",
        "-nographic",
        "-object",
        "rng-random,id=rng0,filename=/dev/urandom",
        "-device",
        f"{_RNG_DRIVER},rng=rng0",
        # Puts the guest's VMCOREINFO in dump-guest-memory output, which
        # drgn and crash need to read the dump.
        "-device",
        "vmcoreinfo",
        "-serial",
        "chardev:serial0",
        "-chardev",
        f"file,id=serial0,path={vm.log_path}",
        *disk_io.iothread_args(vm),
        "-device",
        f"{_BLK_DRIVER},drive=rootfs{disk_io.device_options(vm)}",
        "-drive",
        f"id=rootfs,file={vm.overlay_path},format=qcow2,if=none,"
        f"discard=unmap,cache={vm.cache_mode}"
        + disk_io.drive_options(vm, vm.overlay_path, "qcow2", vm.cache_mode),
        *_eth0_args(vm, net, vhost),
        "-daemonize",
        "-pidfile",
        str(vm.pid_path),
        "-qmp",
        f"unix:{vm.socket_path},server,nowait",
    ]
    # A distro kernel has virtio_blk and ext4 as modules.
    initrd = initramfs_for(kernel)
    if initrd is not None:
        qemu_args += ["-initrd", str(initrd)]
    if has_passthrough:
        # vfio-pci pins guest memory; QEMU needs -mem-prealloc up-front
        # so DMA translations are stable at launch time.  Harmless for
        # VMs without passthrough but we scope it to avoid the RAM
        # commit cost on the common case.
        qemu_args += ["-mem-prealloc"]
    qemu_args += _extra_nic_args(vm, net, vhost, shm_socks)
    qemu_args += host_dump.qemu_args(vm)
    qemu_args += data_disk_args(vm, _BLK_DRIVER)
    qemu_args += nvme_disk_args(vm)
    qemu_args += page_reporting.qemu_args(vm)
    env = None
    private = _maps_template_privately(vm, incoming, ram)
    if fork_ram:
        vm.identity_path.unlink(missing_ok=True)
        qemu_args += _fork_args(vm, fork_ram)
        env = _fork_env(private, macos)
    if incoming:
        qemu_args += ["-S", "-incoming", "defer"]

    pin_plan, l3 = place.pin, place.l3
    # QEMU's threads inherit the affinity across -daemonize.
    l3_prefix = l3_bind.launch_prefix(l3, vm.host_node, bind_node >= 0)
    if l3_prefix:
        qemu_args = [*l3_prefix, *qemu_args]
    elif vm.host_node >= 0:
        qemu_args = [
            *host_node_prefix(vm.host_node, bind_node >= 0),
            *qemu_args,
        ]
    else:
        qemu_args = [*vcpu_pin.launch_prefix(pin_plan), *qemu_args]
    if private and not (vm.no_ksm or macos):
        qemu_args = [*host_ksm.MERGE_ALL, *qemu_args]

    try:
        scoped = _run_qemu(
            vm, qemu_args, as_user=as_user, env=env, fds=ports.fds
        )
        _wait_for_pidfile(vm)
        pid = _hand_over(vm, as_user)
    except BaseException:
        # TAPs were created above; tear them down so we don't leak
        # devices.  cmd_create has its own broader rollback, but
        # cmd_start, cmd_ensure and cmd_cluster_* call launch_qemu
        # directly with no rollback path, so the TAPs would otherwise
        # leak until the next restart of this VM.  BaseException
        # catches SystemExit raised by die() so cleanup runs before
        # the process exits.  macOS has no TAPs -- socket_vmnet owns
        # the L2 fabric and no per-VM host state was created here.
        _remove_taps(net.taps)
        raise

    vm.update_pid(pid)
    vm.update_last_boot(int(time.time()))
    if not host_dump.kdump_wanted(vm):
        # QEMU's file chardev truncated the console log, so from 0.
        host_dump.start_watcher(
            vm, 0, qemu_scope._guest_scope(vm) if scoped else []
        )
    if pin_plan is not None:
        vcpu_pin.apply(vm, pin_plan)
    elif l3 is not None and l3_prefix:
        print(f"{vm.name}: QEMU bound to {l3_bind.describe(l3.cpus, l3.node)}")
    elif l3 is not None:
        vm.update_l3_cpus("")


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


def _signal_qemu(vm: VMInfo, sig: int) -> bool:
    """Signal a VM's QEMU, escalating to sudo when it isn't ours.

    A VM created with `sudo ltvm create` runs QEMU as root, but stop
    and destroy are documented as unprivileged commands, so the direct
    os.kill() gets EPERM.  Fall back to `sudo kill` rather than
    silently doing nothing.  Returns False when the signal could not
    be sent: sudo refused, or had no terminal to ask for a password.
    """
    # pid 0 would signal our own process group: a VM record with no
    # QEMU here (never started, or a cluster node on another host).
    if vm.pid <= 0 or vm.remote_host:
        return False
    try:
        os.kill(vm.pid, sig)
        return True
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    except OSError:
        return False
    r = sudo_run(
        ["kill", f"-{int(sig)}", str(vm.pid)],
        check=False,
        quiet=True,
    )
    return r.returncode == 0


def evict_qemu(vm: VMInfo) -> bool:
    """Signal only the recorded guest. The queue tears it down separately."""
    return (
        not vm.remote_host
        and is_running(vm)
        and _signal_qemu(vm, signal.SIGKILL)
    )


KILL_WAIT_S = 60


def kill_qemu(vm: VMInfo) -> None:
    """Kill the QEMU process and tear down the TAP device.

    Validates that vm.pid actually points at a qemu process before
    sending any signals.  Without this guard, after a host reboot or
    PID wraparound vm.pid can refer to an unrelated process (a shell,
    editor, another VM's qemu) and a SIGTERM/SIGKILL would happily
    take it down.  is_running() does the /proc/<pid>/comm check.

    Dies, leaving PID in .info, when QEMU outlives both signals -- most
    often a root QEMU whose `sudo kill` had no password.  Recording it
    as stopped hid a live guest from list, stop and destroy, and the
    next start failed on QEMU's locked pidfile.
    """
    if is_running(vm):
        sent = _signal_qemu(vm, signal.SIGTERM)
        # Wait up to 5s for clean shutdown (qcow2 flush)
        for _ in range(50 if sent else 0):
            if not _pid_alive(vm.pid):
                break
            time.sleep(0.1)
        else:
            # Still alive after 5s, force kill.  Re-check is_running
            # so we don't SIGKILL a PID that QEMU released to another
            # process during the 5-second wait.
            # A killed QEMU exits only once its threads leave the disk
            # I/O they wait in, which takes long on a disk that is behind.
            killed = evict_qemu(vm)
            for _ in range(10 * KILL_WAIT_S if killed else 0):
                if not _pid_alive(vm.pid):
                    break
                time.sleep(0.1)
            if _pid_alive(vm.pid) and is_running(vm):
                if killed:
                    die(
                        f"{vm.name}: QEMU pid {vm.pid} was killed "
                        f"{KILL_WAIT_S}s ago and has not exited; it "
                        f"probably waits for the host's disk. Try again "
                        f"once it is gone."
                    )
                die(
                    f"{vm.name}: QEMU pid {vm.pid} is still running and "
                    f"could not be signalled; it belongs to another "
                    f"user. Stop it from a terminal: sudo ltvm stop "
                    f"{vm.name}"
                )
    try:
        vm.update_pid(0)
        if vm.pin_cpus:
            vm.update_pin_cpus("")
        if vm.l3_cpus:
            vm.update_l3_cpus("")
    except VMNotFound:
        # Race with cmd_destroy: the .info file was removed between
        # VMInfo.load and now.  We're tearing the VM down anyway, so
        # this is benign.
        pass
    # Delete the mgmt TAP plus every extra NIC TAP.  Missing TAPs are
    # ignored (capture_output swallows the ip-link error), so this is
    # safe even when launch_qemu never created them (e.g. a kill on a
    # VM that failed partway through its own launch).  On macOS there
    # are no per-VM TAPs -- socket_vmnet multiplexes every guest onto
    # one Unix socket -- so teardown is a no-op there.
    if vm.backend:
        whpx_qmp.remove_credentials(vm.socket_path, vm.backend_state.qmp_tls)
        return
    if is_macos() or vm.fork_ram:
        return
    # This VM's QEMU is gone, so one in use is another VM directory's.
    in_use = bridge_addresses.running_nics()
    taps = [vm.tap] + [t for (_i, _n, t, _m) in vm.extra_nics()]
    taps = [t for t in taps if t not in in_use]
    if os.geteuid() != 0 and rootless.readiness().ok:
        # A helper-attached tap closes with QEMU.  Only one left by an
        # earlier privileged start can still be here, and removing it
        # is worth a try but not a password prompt.
        for tap in taps:
            if Path("/sys/class/net", tap).exists():
                sudo_run(
                    ["ip", "link", "del", tap],
                    check=False,
                    quiet=True,
                    noninteractive=True,
                )
        return
    for tap in taps:
        sudo_run(["ip", "link", "del", tap], check=False, quiet=True)
    # Flush stale ARP entry so the bridge doesn't poison new VMs or
    # re-creations of this VM that may get a different MAC.
    sudo_run(
        ["ip", "neigh", "flush", vm.ip, "dev", BRIDGE],
        check=False,
        quiet=True,
    )
