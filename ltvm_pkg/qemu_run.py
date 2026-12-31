"""QEMU process management and subprocess helpers."""

from __future__ import annotations

import configparser
import contextlib
import fcntl
import functools
import hashlib
import json
import math
import os
import platform
import pwd
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, TypeVar

from . import (
    bridge_addresses,
    disk_io,
    fork_net,
    guest_reclaim,
    host_dump,
    host_ksm,
    host_nics,
    host_wait,
    l3_bind,
    launch_hold,
    launch_waits,
    mac_host,
    mem_packing,
    mem_pool,
    mem_watch,
    numa_dist,
    page_reporting,
    power_api,
    queue_share,
    refusal_log,
    rootless,
    shmrdma,
    site_config,
    vcpu_pin,
    vm_state,
    whpx_qmp,
)
from .host_setup import is_macos, socket_vmnet_socket_path
from .kernel_store import initramfs_for
from .mem_packing import resident_mb
from .nic_cmdline import fork_nics, network_names, prefixes
from .nic_spec import NicSpec, speed_device_opts
from .priv import ensure_dir, ensure_lock_file, invoking_user, sudo_run
from .vm_state import (
    BRIDGE,
    EXIT_ERROR,
    GATEWAY,
    SHARED_DISK_CACHE,
    ClusterInfo,
    ClusterNotFound,
    VMInfo,
    VMNotFound,
    qemu_binary_for_arch,
    qemu_machine_for_arch,
)

if TYPE_CHECKING:
    from . import whpx_launch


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


def _read_meminfo_mb(key: str) -> int:
    """Return /proc/meminfo's <key> value in MiB, or 0 if unreadable.

    On macOS only MemTotal is supported, resolved via
    ``sysctl -n hw.memsize``.  Other keys return 0.
    """
    if is_macos():
        if key != "MemTotal":
            return 0
        try:
            r = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                check=True,
            )
            return int(r.stdout.strip()) // (1024 * 1024)
        except (OSError, subprocess.CalledProcessError, ValueError):
            return 0
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith(key + ":"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


_CGROUP_ROOT = Path("/sys/fs/cgroup")


def _cgroup_dirs(
    proc_cgroup: Path, root: Path, relative: str | None
) -> list[Path]:
    """The directories of a cgroup and its parents, up to ``root``: the
    one ``relative`` to ``root`` when given, else this process's own."""
    if relative is None:
        try:
            text = proc_cgroup.read_text()
        except OSError:
            return []
        relative = next(
            (line[3:] for line in text.splitlines() if line.startswith("0::")),
            None,
        )
    if relative is None:
        return []
    directory = root / relative.strip().lstrip("/")
    dirs = [directory]
    while directory != root and root in directory.parents:
        directory = directory.parent
        dirs.append(directory)
    return dirs


# What the kernel drops from a cgroup at its memory.max.
_CGROUP_RECLAIMABLE = re.compile(
    r"^(?:active_file|inactive_file|slab_reclaimable) (\d+)$", re.MULTILINE
)


def _cgroup_limits(
    relative: str | None, total_mb: int
) -> tuple[mem_pool.Limit, ...]:
    """The cgroup (as for _cgroup_memory_limit_mb) and its parents that
    have a memory.max under ``total_mb``, with what each may still take."""
    limits = []
    for d in _cgroup_dirs(_PROC_SELF_CGROUP, _CGROUP_ROOT, relative):
        try:
            top = int((d / "memory.max").read_text())
            used = int((d / "memory.current").read_text())
            stat = (d / "memory.stat").read_text()
        except (OSError, ValueError):  # no limit reads "max"
            continue
        if top >> 20 >= total_mb:
            continue
        used -= sum(int(n) for n in _CGROUP_RECLAIMABLE.findall(stat))
        path = d.relative_to(_CGROUP_ROOT).as_posix()
        limits.append(
            mem_pool.Limit(
                "/" if path == "." else f"/{path}",
                top >> 20,
                (top - max(0, used)) >> 20,
            )
        )
    return tuple(limits)


def _cgroup_memory_limit_mb(
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    root: Path = _CGROUP_ROOT,
    relative: str | None = None,
) -> int:
    """The tightest memory.max over a cgroup and its parents, in MiB, or 0
    for none.  The cgroup is ``relative`` to ``root`` when given, else this
    process's own.

    In a container MemTotal is the host's, not what the container's QEMU
    may use: past its limit the kernel kills a guest instead.
    """
    limits = []
    for directory in _cgroup_dirs(proc_cgroup, root, relative):
        try:
            value = (directory / "memory.max").read_text().strip()
        except OSError:
            value = "max"
        if value.isdigit():
            limits.append(int(value))
    return min(limits) // (1024 * 1024) if limits else 0


# Reserve for the host kernel + userspace: 25% of total RAM, at least
# 1 GiB and at most 8 GiB, unless ``[memory] reserve`` says otherwise.
# Host bookkeeping (page cache, sshd, the QEMU monitor processes
# themselves) needs slack -- without it, the OOM killer fires on the host
# instead of refusing the launch up front -- and a desktop host runs far
# more beside its VMs.  Past 32 GiB the 8 GiB cap leaves the guests the
# rest.
_HOST_MEM_RESERVE_FLOOR_MB = 1024
_HOST_MEM_RESERVE_CAP_MB = 8192
# Pooled packing's admission reserve: it is held back from MemAvailable,
# not MemTotal, so the reserved count's 8 GiB would cost a desktop that
# much on top of what its other programs already hold.
_POOLED_RESERVE_CAP_MB = 4096
_HOST_MEM_RESERVE_PERCENT = 25
# On macOS pooled packing holds back a sixteenth.  What it counts as
# available there leaves out all that could be compressed, and macOS
# compresses idle memory to keep several GiB of file cache: with nine
# guests on a 24 GiB Mac that never fell under 4.5 GiB and nothing was
# swapped (2026-12-23), where 4 GiB held back would have stopped at two.
_MACOS_POOLED_RESERVE_PERCENT = 6.25

# ``[memory] reserve``: MiB, or with a M/G suffix, or a percentage.
_RESERVE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(%|[mMgG](?:i?[bB])?)?")

# How often a launch waiting for host memory looks again.
_MEMORY_POLL_SECONDS = 5


@dataclass(frozen=True)
class _Shortfall:
    message: str
    # Whether stopping the running VMs would make room at all.
    fits_when_idle: bool


# A --wait re-reads the site file every few seconds; say what is wrong once.
_site_config_warned: set[str] = set()


def _memory_overcommit() -> float:
    """/etc/ltvm.conf's ``[memory] overcommit``, or 1.0 if unset or bad."""
    try:
        parser = site_config.load()
        ratio = parser.getfloat("memory", "overcommit", fallback=1.0)
    except (configparser.Error, ValueError) as e:
        problem = str(e)
    else:
        if math.isfinite(ratio) and ratio >= 1.0:
            return ratio
        problem = f"overcommit must be a number >= 1.0, not {ratio}"
    _warn_site_config(problem)
    return 1.0


def _warn_site_config(problem: str) -> None:
    if problem not in _site_config_warned:
        _site_config_warned.add(problem)
        print(
            f"warning: ignoring [memory] in {site_config.path()}: {problem}",
            file=sys.stderr,
        )


def _memory_reserve(total_mb: int, pooled: bool | None = None) -> int:
    """/etc/ltvm.conf's ``[memory] reserve`` for a host of ``total_mb``,
    or the default: 25%, at least 1 GiB and at most 8 GiB, or at most
    4 GiB when *pooled* (None: when ``[memory] packing`` is pooled),
    from 6.25% on macOS.
    The pooled watcher's lines take the 8 GiB default (watch_reserve),
    except on macOS.

    A desktop host -- a Mac running a podman machine, a browser and the
    agents' apps beside its VMs -- needs a good share for itself;
    without it the guests are admitted, the host swaps, and they and
    everything else crawl.  The default's 25% covers a 24 GiB Mac; the
    setting is for a host that needs more, or less.
    """
    if pooled is None:
        packing = mem_packing.settings()
        pooled = packing is not None and packing.pooled
    default = min(
        _POOLED_RESERVE_CAP_MB if pooled else _HOST_MEM_RESERVE_CAP_MB,
        max(
            _HOST_MEM_RESERVE_FLOOR_MB,
            int(
                total_mb
                * (
                    _MACOS_POOLED_RESERVE_PERCENT
                    if pooled and is_macos()
                    else _HOST_MEM_RESERVE_PERCENT
                )
                // 100
            ),
        ),
    )
    try:
        parser = site_config.load()
        value = parser.get("memory", "reserve", raw=True, fallback=None)
    except configparser.Error as e:
        _warn_site_config(str(e))
        return default
    if value is None:
        return default
    match = _RESERVE_RE.fullmatch(value.strip())
    if match is None:
        _warn_site_config(
            f"reserve must be MiB, NM, NG or N%, not {value.strip()!r}"
        )
        return default
    number, unit = float(match.group(1)), (match.group(2) or "").lower()
    if unit == "%":
        reserve_mb = int(total_mb * number / 100)
    elif unit.startswith("g"):
        reserve_mb = int(number * 1024)
    else:
        reserve_mb = int(number)
    if reserve_mb >= total_mb:
        _warn_site_config(
            f"reserve {value.strip()} leaves nothing of {total_mb} MiB"
        )
        return default
    return reserve_mb


def watch_reserve(total_mb: int) -> int:
    """The reserve the pooled watcher's lines come from: ``[memory]
    reserve``, or the default without pooled admission's 4 GiB cap, so
    a large host keeps its 8 GiB soft, 4 GiB hard and 2 GiB kill lines.
    macOS compresses idle memory to keep a few GiB of file cache, so what
    is available there settles just above pooled admission's reserve
    however little is running, and the lines come from that one."""
    return _memory_reserve(total_mb, pooled=is_macos())


@dataclass(frozen=True)
class MemoryBudget:
    """What the VMs on this host may commit, as create and start count it."""

    total_mb: int  # MemTotal, or the cgroup's memory.max when smaller
    source: str  # which of the two
    reserve_mb: int
    overcommit: float
    # [memory] packing = measured; overcommit is then its packing_cap.
    packing: mem_packing.Packing | None = None

    @property
    def budget_mb(self) -> int:
        """The most one VM may have."""
        return self.total_mb - self.reserve_mb

    @property
    def limit_mb(self) -> int:
        """The most the running VMs may have together."""
        return int(self.budget_mb * self.overcommit)

    def describe(self) -> str:
        text = (
            f"{self.source} {self.total_mb} MiB - {self.reserve_mb} MiB reserve"
        )
        if self.packing is not None and self.packing.pooled:
            text += (
                f", packing pooled (k {self.packing.k:g}, "
                f"cap {self.packing.cap:g})"
            )
        elif self.packing is not None:
            text += (
                f", packing measured (hold {self.packing.hold:g}, "
                f"cap {self.packing.cap:g})"
            )
        return text


def memory_budget(cgroup: str | None = None) -> MemoryBudget | None:
    """The budget for guests in ``cgroup`` (None: this process's), or
    None when the host's memory cannot be read."""
    total_mb = _read_meminfo_mb("MemTotal")
    if total_mb <= 0:
        return None
    source = "MemTotal"
    cgroup_mb = _cgroup_memory_limit_mb(relative=cgroup)
    if 0 < cgroup_mb < total_mb:
        total_mb, source = cgroup_mb, "cgroup memory.max"
    packing = mem_packing.settings()
    return MemoryBudget(
        total_mb,
        source,
        _memory_reserve(total_mb, packing is not None and packing.pooled),
        max(packing.cap, _memory_overcommit())
        if packing
        else _memory_overcommit(),
        packing,
    )


def guest_memory_budget() -> MemoryBudget | None:
    """The budget a plain VM started now from this process is held to."""
    return memory_budget(_guest_cgroup(VMInfo(name="ltvm-budget", ip="")))


def charged_mb(mem: int, unmerged: bool, overcommit: float) -> int:
    """What a VM of *mem* MiB counts against the overcommitted limit.

    Guest RAM in a shared memfd (shmrdma, shmnet) or kept out of KSM
    (--no-ksm) is not merged, so such a VM is charged at its full size:
    overcommit times its -m.
    """
    return int(mem * overcommit) if unmerged else mem


def mem_merge_arg(no_ksm: bool) -> str:
    """The -machine suffix that keeps a --no-ksm VM's RAM out of KSM.

    Nothing on macOS, which has no page merging to opt out of.
    """
    return ",mem-merge=off" if no_ksm and not is_macos() else ""


# How running_vm_memory names a podman machine.
PODMAN_LABEL = "podman machine "


def podman_machine_memory() -> list[tuple[str, int]]:
    """(label, MiB) of each of the invoking user's podman machines on
    macOS, at the size each is configured for, running or not.

    ltvm's builds run in the podman machine, and a build starts it
    after the guests were admitted.  Counted only while it was running,
    the machine was left out of the budget when a launch came first: on
    2026-12-01 a 16 GiB machine, 31 GiB of guests and the desktop took
    48 GiB of a 48 GiB Mac, and WindowServer stopped.  The machine's
    configuration file is read, not ``podman machine inspect``: the
    check runs every few seconds under ``--wait``, and as root under
    sudo, where podman would look at root's machines.  podman keeps
    the file under $XDG_CONFIG_HOME when that is set; under sudo the
    user's value is gone, so ``~/.config`` is all there is to read.
    When no file is found and this is not root, podman is asked.
    """
    if not is_macos():
        return []
    from .host_setup import LTVM_PODMAN_PROVIDER

    user = invoking_user()
    if user is None:
        return []
    try:
        home = Path(pwd.getpwnam(user[0]).pw_dir)
    except KeyError:
        return []
    found: list[tuple[str, int]] = []
    config = os.environ.get("XDG_CONFIG_HOME", "")
    if os.environ.get("SUDO_USER") or not os.path.isabs(config):
        config = str(home / ".config")
    machine_dir = Path(config) / "containers/podman/machine"
    for path in sorted((machine_dir / LTVM_PODMAN_PROVIDER).glob("*.json")):
        try:
            mem = int(json.loads(path.read_text())["Resources"]["Memory"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if mem > 0:
            found.append((f"{PODMAN_LABEL}{path.stem}", mem))
    if not found and os.geteuid() != 0:
        found = _inspect_podman_machines()
    return found


def podman_tenants(share: float) -> list[mem_pool.Tenant]:
    """The running podman machines, as pooled packing counts them on
    macOS: like another program's QEMU, at what they hold and *share* of
    what they may still take.  A suite queue's watcher makes room when a
    machine starts or grows past that, and guests nobody may evict leave
    it all it is configured for, running or not (_fixed_shortfall)."""
    machines = podman_machine_memory()
    if not machines:
        return []
    helpers = {}
    guests = {}
    for pid in mac_host.pids():
        name = os.path.basename(mac_host.exe(pid))
        if name in ("vfkit", "krunkit"):
            helpers[pid] = " ".join(mac_host.argv(pid))
        elif name == "com.apple.Virtualization.VirtualMachine":
            guests[pid] = mac_host.started(pid) or (0, 0)
    out = []
    for label, mem in machines:
        machine = label.removeprefix(PODMAN_LABEL)
        for pid, command in helpers.items():
            if machine not in command:
                continue
            # vfkit's guest is a process of the system's that starts just
            # after it and does not say whose it is.
            start = (mac_host.started(pid) or (0, 0))[0]
            mine = sorted(
                (at[0] - start, g)
                for g, at in guests.items()
                if 0 <= at[0] - start <= 30
            )
            theirs = {guest for _, guest in mine[:1]}
            for guest in theirs:
                del guests[guest]
            held = min(mem, sum(mac_host.footprints({pid, *theirs}).values()))
            out.append(
                mem_pool.Tenant(label, "qemu", held, int(share * (mem - held)))
            )
            break
    return out


def _inspect_podman_machines() -> list[tuple[str, int]]:
    """(label, MiB) of the user's podman machines, as podman reports
    them, or [] when there is no podman or no machine."""
    try:
        r = subprocess.run(
            [
                "podman",
                "machine",
                "inspect",
                "--format",
                "{{.Name}} {{.Resources.Memory}}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    found = []
    for line in r.stdout.splitlines():
        name, _, mem = line.rpartition(" ")
        if name and mem.isdigit() and int(mem) > 0:
            found.append((f"{PODMAN_LABEL}{name}", int(mem)))
    return found


def _memory_vms(skip: str = "") -> list[VMInfo]:
    """The running VMs but ``skip`` whose memory is this host's.

    A whpx guest's memory is Windows', outside the WSL virtual machine
    whose numbers the budget reads.
    """
    return [vm for vm in _running_vms(skip) if not vm.backend]


def _running_vms(skip: str = "") -> list[VMInfo]:
    """Every running ltvm VM but ``skip``, and those being started or
    with their room reserved (launch_hold), which have pid 0."""
    running: list[VMInfo] = []
    # Before the walk: a node is reserved until it runs.
    reserved = launch_hold.reserved()
    for name in VMInfo.all_names():
        if name == skip:
            continue
        # Before the load: see launch_hold.
        starting = launch_hold.held(name)
        try:
            other = VMInfo.load(name)
        except VMNotFound:
            continue
        except ValueError as e:
            # VMInfo.load fails loud on a corrupt int field by design
            # (TestVMInfoLoadCorruption), and that must stay scoped to
            # the damaged VM.  This walk runs before every launch, so
            # letting it out meant one truncated .info made `create`
            # and `start` fail for every *other* VM on the host -- and
            # inside cmd_create the raise lands in `except
            # BaseException`, which rolls back the healthy VM being
            # built.  vm_net._used_ips_by_net guards the same hazard for the
            # same reason; this call site was missed.
            print(
                f"warning: ignoring corrupt VM state for {name!r} "
                f"while checking host memory: {e}",
                file=sys.stderr,
            )
            continue
        if is_running(other):
            running.append(other)
        elif starting:
            other.pid = 0
            running.append(other)
    seen = {skip, *(vm.name for vm in running)}
    return running + [vm for vm in reserved if vm.name not in seen]


def _cgroup_of(vm: VMInfo) -> str:
    """The cgroup of *vm*'s QEMU, or the one it is about to start in."""
    if vm.pid:
        return mem_pool.cgroup_of(vm.pid)
    return _guest_cgroup(vm) or mem_pool.cgroup_of(os.getpid())


def working_mb(vm: VMInfo) -> int:
    if not vm.fork_mb:
        return vm.mem
    held = mem_packing.recent_pss_mb(vm.pid) or 0
    return max(vm.fork_mb, held)


def running_vm_memory(
    skip: str = "", overcommit: float = 1.0
) -> list[tuple[str, int]]:
    """(name, MiB) of every running VM but ``skip``, as charged, and of
    the podman machine on macOS."""
    return [
        (vm.name, charged_mb(working_mb(vm), vm.unmerged_ram, overcommit))
        for vm in _memory_vms(skip)
    ] + podman_machine_memory()


# kern.memorystatus_vm_pressure_level: 1 normal, 2 warning, 4 critical.
_MACOS_PRESSURE = {2: "warning", 4: "critical"}

# The level that refuses a launch whatever the room.  Not warning: a
# busy Mac sits there for hours, often from ltvm's own guests, and a
# --wait then waited out its whole time for nothing.
REFUSING_PRESSURE = "critical"


@dataclass(frozen=True)
class LiveMemory:
    """What the host has now, beside what ltvm has committed."""

    available_mb: int
    # The kernel's own pressure level when it is not normal, else "".
    pressure: str = ""
    # macOS: what the kernel counts as available, all it could compress
    # included, when available_mb is what is unused (pooled packing).
    compressible_mb: int = 0
    # Memory PSI's some avg10 when it made the pressure critical.
    psi: float | None = None
    # The limited cgroups a new guest will live in.
    limits: tuple[mem_pool.Limit, ...] = ()

    def describe_pressure(self) -> str:
        if self.psi is None:
            return self.pressure
        return f"{self.pressure} (PSI some avg10 {self.psi:g}%)"


def live_memory(vm: VMInfo | None = None) -> LiveMemory | None:
    """The host's available memory and pressure now, or None.

    On Linux, MemAvailable, and the limits of the cgroup the QEMU of
    *vm* (None: of a plain VM) will live in.  On macOS,
    kern.memorystatus_level (the percentage of RAM the kernel counts as
    available, which includes what it could compress) and the pressure
    level; under pooled packing, which needs to know what is unused, what
    can be had without compressing anything (mac_host.available_mb).
    vm_stat's free pages are no use there: macOS keeps few pages free,
    88 MiB of 48 GiB with 82% available.
    """
    if not is_macos():
        available = _read_meminfo_mb("MemAvailable")
        if available <= 0:
            return None
        cgroup = _guest_cgroup(vm or VMInfo(name="ltvm-live", ip=""))
        return LiveMemory(
            available,
            limits=_cgroup_limits(cgroup, _read_meminfo_mb("MemTotal")),
        )
    total = _read_meminfo_mb("MemTotal")
    try:
        percent = mac_host.sysctl_int("kern.memorystatus_level")
        level = mac_host.sysctl_int("kern.memorystatus_vm_pressure_level")
    except OSError:
        return None
    if total <= 0:
        return None
    unused = kernels = total * percent // 100
    packing = mem_packing.settings()
    if packing is not None and packing.pooled:
        found = mac_host.available_mb(total)
        if found is None:
            return None
        return LiveMemory(
            found, _MACOS_PRESSURE.get(level, ""), compressible_mb=kernels
        )
    return LiveMemory(unused, _MACOS_PRESSURE.get(level, ""))


def _within_limits(
    room: int,
    live: LiveMemory,
    new: int,
    growth: list[tuple[VMInfo, int, float]],
) -> int:
    """*room*, or the least left in one of the *new* guests' cgroups
    after the growth of the running guests in it: *growth* has each one,
    what it is expected to hold and how much of that is to come.  Every
    QEMU uses QEMU_EXTRA_MB more."""
    if not live.limits:
        return room
    extra = mem_pool.QEMU_EXTRA_MB
    inside = [
        (
            _cgroup_of(o),
            up + min(extra, max(0, want + extra - (resident_mb(o.pid) or 0))),
        )
        for o, want, up in growth
    ]
    return min(
        room,
        *(
            limit.room_mb
            - extra * new
            - math.ceil(sum(up for c, up in inside if limit.holds(c)))
            for limit in live.limits
        ),
    )


def live_headroom(
    skip: str = "", vm: VMInfo | None = None, new: int = 1
) -> tuple[int, LiveMemory] | None:
    """MiB *new* guests may take now by the host's live numbers, and
    those numbers; None when the host cannot say.

    The running guests have not all touched their ``-m`` yet, so what
    they may still fault in (``-m`` less resident) is taken off what is
    available, and 1 GiB more.  A guest whose size cannot be read
    counts at its whole ``-m``.  Under ``[memory] overcommit`` the admin
    says guests hold that much less than their ``-m`` (KSM), so the part
    still to come counts at ``1 / overcommit``, except for a guest whose
    RAM is not merged (shared memory, --no-ksm).
    """
    live = live_memory(vm)
    if live is None:
        return None
    packing = mem_packing.settings()
    if packing is not None and packing.pooled:
        found = pooled_room([], False, skip, packing, live)
        return found[0].room, found[1]
    if packing is not None:
        return _measured_headroom(live, packing, skip, new)
    return _reserved_room(live, skip, new), live


def _reserved_room(
    live: LiveMemory, skip: str, new: int, fixed: bool = False
) -> int:
    """live_headroom's room under the reserved count, or for *fixed*
    guests under pooled packing (macos_fixed), where a guest that a
    suite queue may evict grows only to its expected hold."""
    seen: dict[Path, dict[str, object] | None] = {}
    now = time.time()
    untouched = 0.0
    growth = []
    overcommit = _memory_overcommit()
    for other in _memory_vms(skip=skip):
        # Unknown (another user's root QEMU, hidepid): assume it may
        # yet fault in all of its -m.
        resident = resident_mb(other.pid) or 0
        want = other.mem
        if fixed and mem_watch.evictable(other.owner_id, other.name, now, seen):
            share, _ = mem_pool.prior(
                mem_pool.SINGLE, False, guest_reclaim.expected(other)
            )
            want = math.ceil(mem_pool.expected_share(share, want) * want)
        left = max(0, want - resident)
        up = left if other.unmerged_ram else left / overcommit
        untouched += up
        growth.append((other, other.mem, up))
    available = live.compressible_mb or live.available_mb
    room = available - int(untouched) - _HOST_MEM_RESERVE_FLOOR_MB
    return _within_limits(room, live, new, growth)


def _each(unmerged: bool | Sequence[bool], mems: Sequence[int]) -> list[bool]:
    if isinstance(unmerged, bool):
        return [unmerged] * len(mems)
    return list(unmerged)


def live_admits(
    mems: list[int],
    unmerged: bool | Sequence[bool],
    skip: str = "",
    kind: str = "single",
    owner: str | None = None,
    reclaim: bool = False,
    vm: VMInfo | None = None,
) -> tuple[bool, int, int, LiveMemory] | None:
    """Whether guests of *mems* MiB fit the host's live numbers now,
    with what they must find room for, the room and those numbers; None
    when the host cannot say.  Measured packing admits whatever the
    reserved count would, unless memory pressure stops everything.
    Under pooled packing *owner* (the new guests' owner id) says
    whether a suite queue may evict them (mem_watch.evictable); on
    macOS guests none may are held to the reserved count's live check
    (macos_fixed).  *vm*
    is the new guest, for its cgroup (live_memory)."""
    packing = mem_packing.settings()
    if packing is not None and packing.pooled:
        live = live_memory(vm)
        if live is None:
            return None
        if macos_fixed(packing, owner, skip):
            need = sum(mems)
            headroom = _reserved_room(live, skip, len(mems), fixed=True)
            fits = need <= headroom and live.pressure != REFUSING_PRESSURE
            return fits, need, headroom, live
        pool, live = pooled_room(
            mems, unmerged, skip, packing, live, kind, owner, reclaim
        )
        headroom, need = pool.room, pool.need
    else:
        room = live_headroom(skip=skip, vm=vm, new=len(mems))
        if room is None:
            return None
        headroom, live = room
        need = sum(
            admitted_mb(m, u)
            for m, u in zip(mems, _each(unmerged, mems), strict=True)
        )
    if live.pressure == REFUSING_PRESSURE:
        return False, need, headroom, live
    if need <= headroom:
        return True, need, headroom, live
    # Not under pooled packing: the reserved count admits down to 1 GiB
    # available, under the watcher's lines, and the watcher would then
    # evict what it let in.
    fits = (
        packing is not None
        and not packing.pooled
        and sum(mems) <= _reserved_room(live, skip, len(mems))
    )
    return fits, need, headroom, live


def _measured_headroom(
    live: LiveMemory, packing: mem_packing.Packing, skip: str, new: int
) -> tuple[int, LiveMemory]:
    """live_headroom under ``[memory] packing = measured``: what is
    available, less what the running guests may yet grow into and the
    reserve; critical pressure when memory PSI is over packing_psi."""
    psi = mem_packing.psi_some_avg10()
    if psi is not None and psi > packing.psi:
        live = replace(live, pressure=REFUSING_PRESSURE, psi=psi)
    growth = [
        (
            o,
            mem_packing.expected_mb(working_mb(o), o.unmerged_ram, packing),
            mem_packing.growth_mb(
                working_mb(o), o.unmerged_ram, o.pid, packing
            ),
        )
        for o in _memory_vms(skip=skip)
    ]
    reserve = _memory_reserve(_read_meminfo_mb("MemTotal"), pooled=False)
    room = live.available_mb - sum(up for _, _, up in growth) - reserve
    return _within_limits(room, live, new, list(growth)), live


def pooled_room(
    mems: list[int],
    unmerged: bool | Sequence[bool],
    skip: str,
    packing: mem_packing.Packing,
    live: LiveMemory,
    kind: str = "single",
    owner: str | None = None,
    reclaim: bool = False,
) -> tuple[mem_pool.Room, LiveMemory]:
    """The pooled count (mem_pool) for new guests of *mems* MiB owned by
    *owner* (*skip* names the new guest), booted with guest reclaim when
    *reclaim*, with the live numbers;
    critical pressure when memory PSI is over packing_psi."""
    psi = mem_packing.psi_some_avg10()
    if psi is not None and psi > packing.psi:
        live = replace(live, pressure=REFUSING_PRESSURE, psi=psi)
    guests, tenants, ksm = pooled_inputs(packing, skip)
    evict = mem_watch.evictable(owner, skip)
    forecast = mem_watch.forecasts(owner).get(skip) if evict else None
    counts = _forecast_counts(forecast)
    room = mem_pool.plan(
        live.available_mb,
        _memory_reserve(_read_meminfo_mb("MemTotal"), pooled=True),
        guests,
        tenants,
        [
            (m, kind, u and not counts, evict)
            for m, u in zip(mems, _each(unmerged, mems), strict=True)
        ],
        packing,
        ksm,
        reclaim,
        new_memory=forecast.memory if forecast else None,
        limits=live.limits,
    )
    return pooled_ceiling(room), live


def pooled_ceiling(room: mem_pool.Room) -> mem_pool.Room:
    """*room* under macOS's ceiling: the memory the reserved count hands
    out, for what the guests, the podman machine and other QEMUs are
    counted at.  Linux needs none: MemAvailable falls as guests grow."""
    if not is_macos():
        return room
    total = _read_meminfo_mb("MemTotal")
    return room.with_ceiling(total - _memory_reserve(total, pooled=False))


def _forecast_counts(forecast: mem_watch.Forecast | None) -> bool:
    """Whether a queue guest whose RAM KSM cannot merge (a fork, a fork
    template) counts at its forecast instead of its whole size: on
    macOS, where no guest's is merged and the forecasts are of that."""
    return is_macos() and forecast is not None and forecast.memory is not None


def _age(vm: VMInfo, now: float) -> float:
    """How long *vm*'s QEMU has run.  Its record keeps the last boot's
    time until the new one is written."""
    if not vm.pid:
        return 0.0
    since = mem_pool.started(vm.pid)
    return max(0.0, now - (since or float(vm.last_boot or now)))


def pooled_inputs(
    packing: mem_packing.Packing, skip: str = ""
) -> tuple[list[mem_pool.Guest], list[mem_pool.Tenant], bool]:
    """What pooled packing counts: every ltvm guest running or being
    started but *skip*, the other QEMUs and build containers, and
    whether KSM merges."""
    counters = mem_pool.ksm_counters()
    clusters = _clusters()
    guests = []
    pids = {os.getpid()}
    starting = []
    now = time.time()
    seen: dict[Path, dict[str, object] | None] = {}
    forecasts: dict[Path, dict[str, mem_watch.Forecast]] = {}
    for o in _memory_vms(skip=skip):
        if o.pid:
            pids.add(o.pid)
        else:
            starting.append(str(o.pid_path))
        evict = mem_watch.evictable(o.owner_id, o.name, now, seen)
        forecast = (
            mem_watch.forecasts(o.owner_id, forecasts).get(o.name)
            if evict
            else None
        )
        # A fork maps its template's file, whose pages held_mb counts whole
        # in each.
        fork = o.fork_mb or o.cluster_fork
        pss = mem_packing.recent_pss_mb(o.pid) if fork else None
        held = mem_pool.held_mb(o.pid, counters) if pss is None else pss
        guests.append(
            mem_pool.Guest(
                o.name,
                # A fork nobody may evict may fill all of its memory
                # where nothing is merged.
                max(o.fork_mb, held)
                if o.fork_mb and (evict or not is_macos())
                else o.mem,
                held,
                mem_pool.NODE if o.name in clusters else mem_pool.SINGLE,
                evict,
                o.unmerged_ram and not _forecast_counts(forecast),
                _age(o, now),
                o.owner_id or "",
                reclaim=guest_reclaim.booted_with(o.pid)
                if o.pid
                else guest_reclaim.expected(o),
                memory=forecast.memory if forecast else None,
                cpu=forecast.cpu if forecast else None,
                forked=bool(fork or (forecast and forecast.forked)),
                cgroup=_cgroup_of(o),
                cluster=clusters.get(o.name, ""),
                swapped=mem_pool.swapped_mb(o.pid, counters),
            )
        )
    qemus = mem_pool.qemu_pids()
    tenants = mem_pool.foreign_qemus(
        pids, packing.foreign, qemus, starting
    ) + mem_pool.builds(packing.build_mb)
    tenants += podman_tenants(packing.foreign)
    guests_mb = host_ksm.guest_pages(qemus) * os.sysconf("SC_PAGE_SIZE") >> 20
    return guests, tenants, mem_pool.ksm_merging(counters, guests_mb)


@dataclass
class ShareView:
    """The host as the queues' fair share sees it (queue_share)."""

    pool: mem_pool.Room
    live: LiveMemory
    cap: queue_share.Capacity
    queues: list[queue_share.QueueUse]
    room_cpus: float  # CPU admission's room for queue guests, before new


def share_view(
    mems: list[int],
    kind: str,
    owner: str | None,
    skip: str = "",
    busy: float | None = None,
    queues: list[queue_share.QueueUse] | None = None,
    reclaim: bool = False,
    unmerged: bool | Sequence[bool] = False,
) -> ShareView | None:
    """The pooled count for new guests *mems* of *owner*, with the
    running queues (from the registry unless given), what each uses and
    what they share; None when packing is not pooled or the host cannot
    say.  *busy* is the host's busy CPU share (None: CPU unknown);
    *reclaim* says the new guests boot with guest reclaim."""
    packing = mem_packing.settings()
    if packing is None or not packing.pooled:
        return None
    live = live_memory()
    if live is None:
        return None
    if queues is None:
        queues = queue_share.running()
    pool, live = pooled_room(
        mems, unmerged, skip, packing, live, kind, owner, reclaim
    )
    cap, room_cpus = fill_queues(pool, queues, packing, busy)
    return ShareView(pool, live, cap, queues, room_cpus)


def fill_queues(
    pool: mem_pool.Room,
    queues: list[queue_share.QueueUse],
    packing: mem_packing.Packing,
    busy: float | None,
) -> tuple[queue_share.Capacity, float]:
    """Fill in each queue's use from *pool*'s count of its guests, and
    return what the queues share and CPU admission's room (inf when
    *busy* is unknown)."""
    for q in queues:
        u = pool.owners.get(q.owner)
        if u is not None:
            q.mem_mb, q.cpus, q.guests = u.mem_mb, u.cpus, u.guests
    cpus = mem_packing.host_cpus()
    cap = queue_share.capacity(
        pool.room, queues, cpus, packing.cpu_target, busy
    )
    room_cpus = (
        math.inf if busy is None else packing.cpu_target * cpus - busy * cpus
    )
    return cap, room_cpus


def _cluster_started(vm: VMInfo) -> bool:
    """Whether another node of the queue machine *vm* is part of (named
    by queue_share.MACHINE_ENV) already runs or is being started."""
    machine = os.environ.get(queue_share.MACHINE_ENV, "")
    if not machine or machine == vm.name:
        return False
    return any(
        o.owner_id == vm.owner_id and o.name.startswith(f"{machine}-")
        for o in _running_vms(skip=vm.name)
    )


def _share_shortfall(
    vm: VMInfo,
    busy: float | None,
    evictable: bool,
    others: Sequence[VMInfo] = (),
) -> _Shortfall | None:
    """Under pooled packing, hold a suite queue's guest while another
    queue waiting for room is further below its fair share and the room
    would not take both (queue_share)."""
    if not evictable or not vm.owner_id:
        return None
    queues = queue_share.running()
    if len(queues) < 2 or not any(q.owner == vm.owner_id for q in queues):
        return None
    if not any(q.waiting and q.owner != vm.owner_id for q in queues):
        return None
    if _cluster_started(vm):
        return None
    kind = _kind(vm)
    view = share_view(
        [v.fork_mb or v.mem for v in (vm, *others)],
        kind,
        vm.owner_id,
        vm.name,
        busy,
        queues,
        guest_reclaim.expected(vm),
        unmerged=[v.unmerged_ram for v in (vm, *others)],
    )
    if view is None:
        return None
    me = next(q for q in queues if q.owner == vm.owner_id)
    other = queue_share.yield_to(
        view.cap,
        me,
        view.pool.need,
        mem_pool.CPU_PRIORS[kind] * (1 + len(others)),
        view.pool.room,
        view.room_cpus,
        queues,
    )
    if other is None:
        return None
    use = queue_share.use_of(view.cap, me)
    theirs = queue_share.use_of(view.cap, other)
    return _Shortfall(
        f"holding VM '{vm.name}' for a queue further below its fair share\n"
        f"  this queue:   weight {me.weight:g}, using {use:.0%} of what "
        f"the queues share ({me.mem_mb} MiB, {me.cpus:.1f} CPUs)\n"
        f"  waiting:      {other.info.get('queue_dir') or other.owner}, "
        f"weight {other.weight:g}, using {theirs:.0%}\n"
        f"  shared:       {view.cap.mem_mb} MiB, {view.cap.cpus:.1f} CPUs "
        f"among {len(queues)} queues",
        True,
    )


def queue_want(mem: int, kind: str, unmerged: bool) -> tuple[int, float]:
    """What a queue's new guest of *mem* MiB waits for: its expected
    hold with KSM merging (all of it unmerged) and its expected CPU."""
    share, _ = mem_pool.prior(kind, True)
    share = mem_pool.expected_share(share, mem)
    mb = mem if unmerged else math.ceil(share * mem)
    return mb, mem_pool.CPU_PRIORS.get(kind, mem_pool.CPU_PRIORS["single"])


def _clusters() -> dict[str, str]:
    """Every cluster's nodes, each with its cluster's name; one name for
    all of those being created."""
    out = {vm.name: "(being created)" for vm in launch_hold.reserved()}
    for c in ClusterInfo.all_names():
        try:
            nodes = ClusterInfo.load(c).get_nodes()
        except (ClusterNotFound, RuntimeError, ValueError, OSError):
            continue
        out.update((n.name, c) for n in nodes)
    return out


def _cluster_nodes() -> set[str]:
    """The names of every cluster's nodes, those being created included."""
    return set(_clusters())


def admitted_mb(mem: int, unmerged: bool) -> int:
    """What a new guest of *mem* MiB must find room for now: its whole
    ``-m``, or under ``[memory] packing = measured`` what it is
    expected to hold."""
    packing = mem_packing.settings()
    if packing is None:
        return mem
    return mem_packing.expected_mb(mem, unmerged, packing)


def _kind(vm: VMInfo) -> str:
    return mem_pool.NODE if vm.name in _cluster_nodes() else mem_pool.SINGLE


def _live_shortfall(
    vm: VMInfo, *others: VMInfo, kind: str = mem_pool.SINGLE
) -> _Shortfall | None:
    """Why the host has no room for ``vm`` now, whatever ltvm counts.

    The committed count sees only ltvm's guests and podman machine.  A
    browser, another hypervisor's VMs or a second podman install use
    the same memory, and only the host's live numbers show them.  The
    reserve is not taken off again: what is already in use is out of
    the available figure.
    """
    reclaim = guest_reclaim.expected(vm)
    packing = mem_packing.settings()
    fixed = packing is not None and macos_fixed(packing, vm.owner_id, vm.name)
    mems = [v.mem if fixed else v.fork_mb or v.mem for v in (vm, *others)]
    unmerged = [v.unmerged_ram for v in (vm, *others)]
    asked = sum(v.mem for v in (vm, *others))
    verdict = live_admits(
        mems,
        unmerged,
        skip=vm.name,
        kind=kind,
        owner=vm.owner_id,
        reclaim=reclaim,
        vm=vm,
    )
    if verdict is None:
        return None
    fits, need, headroom, live = verdict
    if fits:
        return None
    lines = [f"not enough free host memory to start VM '{vm.name}' now"]
    if live.pressure:
        lines.append(f"  memory pressure: {live.describe_pressure()}")
    lines.append(f"  requested:    {asked} MiB")
    if packing is not None and packing.pooled and not fixed:
        pool, _ = pooled_room(
            mems,
            unmerged,
            vm.name,
            packing,
            live,
            kind,
            owner=vm.owner_id,
            reclaim=reclaim,
        )
        lines += pool.describe()
    elif need != asked:
        lines.append(
            f"  expected:     {need} MiB at its peak ([memory] packing = "
            "measured)"
        )
    less = (
        "may yet grow into and the reserve"
        if packing is not None and not fixed
        else f"may yet fault in and {_HOST_MEM_RESERVE_FLOOR_MB} MiB"
    )
    lines += [
        f"  available:    "
        f"{(live.compressible_mb if fixed else 0) or live.available_mb} MiB",
        *(limit.describe() for limit in live.limits),
        f"  room:         {max(0, headroom)} MiB, less what running VMs {less}",
        "",
        "running VMs and other programs hold this memory; close "
        "programs, stop VMs, or --wait SECONDS",
    ]
    # Other programs may let go of it, so waiting can help.
    return _Shortfall("\n".join(lines), True)


def macos_fixed(
    packing: mem_packing.Packing, owner: str | None, name: str = ""
) -> bool:
    """Whether a new guest is one the reserved count still decides on
    although packing is pooled: on macOS, any that no suite queue may
    evict.

    Nothing can make room once such guests are in, and a build may start
    the podman machine later (podman_machine_memory).  macOS has no
    cgroup to hold a build to, nor KSM to shrink an ordinary guest."""
    return (
        packing.pooled and is_macos() and not mem_watch.evictable(owner, name)
    )


def fixed_count(
    budget: MemoryBudget, skip: str = ""
) -> tuple[int, list[tuple[str, int]]]:
    """macos_fixed guests' limit in MiB, and what counts against it: the
    running guests like them at all of their ``-m``, and the podman
    machine at its configured size, running or not.  A suite queue's
    guests are left out: its watcher evicts them when memory runs
    short."""
    seen: dict[Path, dict[str, object] | None] = {}
    now = time.time()
    counted = [
        (o.name, o.mem)
        for o in _memory_vms(skip=skip)
        if not mem_watch.evictable(o.owner_id, o.name, now, seen)
    ] + podman_machine_memory()
    reserve = _memory_reserve(budget.total_mb, pooled=False)
    return int((budget.total_mb - reserve) * _memory_overcommit()), counted


def _fixed_shortfall(
    vm: VMInfo, budget: MemoryBudget, others: Sequence[VMInfo]
) -> _Shortfall | None:
    """Why ``vm`` does not fit fixed_count's limit, if it is held to it."""
    if budget.packing is None or not macos_fixed(
        budget.packing, vm.owner_id, vm.name
    ):
        return None
    limit, counted = fixed_count(budget, vm.name)
    need = sum(v.mem for v in (vm, *others))
    used = sum(mb for _, mb in counted)
    if used + need <= limit:
        return None
    lines = [
        f"not enough host memory to start VM '{vm.name}'",
        f"  requested:    {need} MiB",
        f"  already used: {used} MiB by VMs no suite queue may evict and "
        "the podman machine",
        f"  host budget:  {limit} MiB ({budget.source} {budget.total_mb} "
        "MiB less the reserve)",
        "",
        "counted (largest first):",
        *(
            f"  {name:<24} {mb} MiB"
            for name, mb in sorted(counted, key=lambda x: (-x[1], x[0]))
        ),
        "",
        "stop VMs, give the podman machine less, or --wait SECONDS",
    ]
    podman = sum(mb for n, mb in counted if n.startswith(PODMAN_LABEL))
    return _Shortfall("\n".join(lines), podman + need <= limit)


def _memory_shortfall(
    vm: VMInfo, *others: VMInfo, kind: str = mem_pool.SINGLE
) -> _Shortfall | None:
    """Why the host can't accommodate ``vm``'s RAM now, with that of the
    *others* that must start beside it, or None if it can.

    /proc/meminfo's MemAvailable alone is not a safe signal: QEMU
    allocates guest RAM lazily, so a 4 GiB VM that just booted may
    only show as using ~500 MiB.  A naive "free memory" check would
    happily green-light a second 4 GiB VM and then OOM the host
    minutes later when the first VM faulted in the rest of its pages.

    Instead we sum the *committed* memory of all running VMs (each
    VM's ``-m`` value) and add the new VM, comparing against the
    host's physical RAM minus a reserve.  Conservative but predictable.

    A host that merges identical guest pages (KSM) holds far less than
    that.  ``[memory] overcommit`` in /etc/ltvm.conf lets the running
    VMs together commit that multiple of the budget; a single VM must
    still fit the budget itself.
    """
    needed_mb = sum(v.fork_mb or v.mem for v in (vm, *others))
    budget = memory_budget(_guest_cgroup(vm))
    if budget is None:
        # Can't read /proc/meminfo (non-Linux test host?); skip the
        # check rather than block legitimate launches.
        return None
    host_total_mb, total_source = budget.total_mb, budget.source
    reserve_mb, budget_mb = budget.reserve_mb, budget.budget_mb
    overcommit, limit_mb = budget.overcommit, budget.limit_mb

    running = running_vm_memory(skip=vm.name, overcommit=overcommit)
    committed_mb = sum(m for _, m in running)
    charged = sum(
        charged_mb(v.fork_mb or v.mem, v.unmerged_ram, overcommit)
        for v in (vm, *others)
    )
    if needed_mb <= budget_mb and committed_mb + charged <= limit_mb:
        return _fixed_shortfall(vm, budget, others) or _live_shortfall(
            vm, *others, kind=kind
        )

    shortfall_mb = max(committed_mb + charged - limit_mb, needed_mb - budget_mb)
    # Stopping VMs does not shrink the podman machine's count.
    machines = [m for n, m in running if n.startswith(PODMAN_LABEL)]
    podman_mb = sum(machines)
    vm_count = len(running) - len(machines)
    lines = [
        f"not enough host memory to start VM '{vm.name}'",
        f"  requested:    {needed_mb} MiB",
        f"  already used: {committed_mb} MiB across {vm_count} running "
        f"VM(s)"
        + (f" and {len(machines)} podman machine(s)" if machines else ""),
        f"  host budget:  {budget_mb} MiB "
        f"({total_source} {host_total_mb} MiB - {reserve_mb} MiB reserve)",
    ]
    if budget.packing is not None:
        lines.append(
            f"  packing:      {budget.packing.mode} ({site_config.path()}), "
            "so running "
            f"VMs may commit {limit_mb} MiB, packing_cap {overcommit:g} "
            f"times the budget"
        )
    elif overcommit != 1.0:
        lines.append(
            f"  overcommit:   {overcommit:g} ({site_config.path()}), so "
            f"running VMs may commit {limit_mb} MiB, but no single VM "
            f"more than the budget; shared-memory (shmrdma, shmnet) "
            f"and --no-ksm VMs count {overcommit:g} times their size"
        )
    lines.append(f"  shortfall:    {shortfall_mb} MiB")
    if running:
        lines.append("")
        lines.append("counted (largest first):")
        for name, mb in sorted(running, key=lambda x: (-x[1], x[0])):
            lines.append(f"  {name:<24} {mb} MiB")
        lines.append("")
        if vm_count:
            lines.append("free memory by stopping one or more VMs:")
            lines.append("  ltvm stop <name> [<name>...]")
        if machines:
            lines.append(
                ("or give" if vm_count else "give")
                + " the podman machine less: "
                "podman machine set --memory MiB (stop it first)"
            )
    else:
        lines.append("")
        lines.append(
            "no other VMs are running -- try a smaller --mem value, "
            "or free host memory."
        )
    from . import host_ksm

    hint = host_ksm.shortfall_hint(overcommit)
    if hint:
        lines.append("")
        lines.extend(hint)
    return _Shortfall(
        "\n".join(lines),
        needed_mb <= budget_mb and podman_mb + charged <= limit_mb,
    )


def _cpu_shortfall(
    vm: VMInfo,
    busy: float | None = None,
    evictable: bool | None = None,
    others: Sequence[VMInfo] = (),
) -> _Shortfall | None:
    """Why the host has no CPU for ``vm`` now, under ``[memory] packing
    = measured`` or ``pooled``; None in the reserved mode, which leaves
    CPU alone.  *evictable* (None: look it up) says whether a suite
    queue may evict ``vm``, which pooled's CPU rule needs.

    Packed by memory, a host runs more guests than it has cores, so
    their vCPUs are capped at packing_vcpu_ratio times the host's CPUs,
    and nothing starts while CPU PSI's some avg10 is above
    packing_cpu_psi: runnable threads already wait for a CPU.
    """
    packing = mem_packing.settings()
    if packing is None:
        return None
    if packing.pooled:
        if evictable is None:
            evictable = mem_watch.evictable(vm.owner_id, vm.name)
        return _pooled_cpu_shortfall(vm, packing, busy, evictable, others)
    cpus = mem_packing.host_cpus()
    vcpus = sum(v.vcpus for v in (vm, *others))
    limit = int(cpus * packing.vcpu_ratio)
    used = sum(o.vcpus for o in _running_vms(skip=vm.name))
    psi = mem_packing.cpu_psi_some_avg10()
    busy = psi is not None and psi > packing.cpu_psi
    if used + vcpus <= limit and not busy:
        return None
    lines = [f"not enough host CPU to start VM '{vm.name}' now"]
    if busy:
        lines.append(
            f"  CPU pressure: PSI some avg10 {psi:g}% "
            f"(packing_cpu_psi {packing.cpu_psi:g}%)"
        )
    lines += [
        f"  requested:    {vcpus} vCPUs",
        f"  running VMs:  {used} vCPUs of {limit} "
        f"(packing_vcpu_ratio {packing.vcpu_ratio:g} x {cpus} CPUs)",
        "",
        "stop VMs, or --wait SECONDS",
    ]
    return _Shortfall("\n".join(lines), vcpus <= limit)


def _expected_cpus(vm: VMInfo, evictable: bool) -> float:
    """The host CPUs *vm* is expected to burn, under pooled packing."""
    forecast = (
        mem_watch.forecasts(vm.owner_id).get(vm.name) if evictable else None
    )
    if forecast is not None and forecast.cpu is not None:
        return min(forecast.cpu.mean, vm.vcpus)
    kind = _kind(vm)
    return mem_pool.CPU_PRIORS[kind]


def _with_new_guests(busy: float, since: float, skip: str) -> float:
    """The host's *busy* share with what the guests started after the
    time *since*, when it was sampled, are expected to burn."""
    new = [
        vm
        for vm in _running_vms(skip=skip)
        if not vm.pid or int(vm.last_boot or 0) >= int(since)
    ]
    burn = sum(
        _expected_cpus(vm, mem_watch.evictable(vm.owner_id, vm.name))
        for vm in new
    )
    return busy + burn / mem_packing.host_cpus()


def _pooled_cpu_shortfall(
    vm: VMInfo,
    packing: mem_packing.Packing,
    busy: float | None,
    evictable: bool = True,
    others: Sequence[VMInfo] = (),
) -> _Shortfall | None:
    """Under pooled packing, CPU is what the host burns: for a guest a
    suite queue may evict, its busy share (*busy*, read before the
    launch lock) plus the new guest's expected use must stay within
    packing_cpu_target of its CPUs, with CPU PSI under packing_cpu_psi.
    Any other guest is someone's to use now, as under the reserved
    count, so only the ceiling holds it: the running guests' vCPUs
    under packing_vcpu_ratio times the CPUs, far above the others."""
    cpus = mem_packing.host_cpus()
    expect = _expected_cpus(vm, evictable)
    vcpus = sum(v.vcpus for v in (vm, *others))
    # A host too small for all of a cluster's nodes takes them when idle.
    if expect * (1 + len(others)) <= packing.cpu_target * cpus:
        expect *= 1 + len(others)
    burned = None if busy is None or not evictable else busy * cpus
    over_busy = (
        burned is not None and burned + expect > packing.cpu_target * cpus
    )
    limit = int(cpus * packing.vcpu_ratio)
    used = sum(o.vcpus for o in _running_vms(skip=vm.name))
    psi = mem_packing.cpu_psi_some_avg10() if evictable else None
    pressed = psi is not None and psi > packing.cpu_psi
    if not over_busy and not pressed and used + vcpus <= limit:
        return None
    lines = [f"not enough host CPU to start VM '{vm.name}' now"]
    if burned is not None:
        lines.append(
            f"  host busy:    {burned:.1f} of {cpus} CPUs, and the new "
            f"guest is expected to burn {expect:g} "
            f"(packing_cpu_target {packing.cpu_target:g})"
        )
    if pressed:
        lines.append(
            f"  CPU pressure: PSI some avg10 {psi:g}% "
            f"(packing_cpu_psi {packing.cpu_psi:g}%)"
        )
    lines += [
        f"  running VMs:  {used} vCPUs, ceiling {limit} "
        f"(packing_vcpu_ratio {packing.vcpu_ratio:g} x {cpus} CPUs)",
        "",
        "stop VMs, or --wait SECONDS",
    ]
    return _Shortfall("\n".join(lines), vcpus <= limit)


@contextmanager
def _launch_lock() -> Iterator[None]:
    """Serialise the check for room with the count of what it lets
    through.

    Two launches that each find room in the same free memory would
    otherwise both start and overcommit the host, and memory freed by a
    stopping VM wakes every waiting ``--wait`` at once.  Held until the
    new VMs are (launch_hold), with the CPUs they take recorded, or
    their pids are.

    Two files, for an older ltvm in the same VM directory.  It starts
    its QEMU under ``.launch.lock`` alone and knows no holds, so every
    start shares that one (_older_kept_out) until its pids are recorded.
    """
    with _older_kept_out(), _flock(".admit.lock", fcntl.LOCK_EX):
        yield


def _older_kept_out() -> contextlib.AbstractContextManager[None]:
    return _flock(".launch.lock", fcntl.LOCK_SH)


@contextmanager
def _flock(name: str, mode: int) -> Iterator[None]:
    path = vm_state.VM_DIR / name
    ensure_dir(path.parent)
    try:
        ensure_lock_file(path)
    except (OSError, RuntimeError):
        pass
    try:
        fh = open(path, "a")
    except PermissionError:
        fh = open(path)
    with fh:
        fcntl.flock(fh, mode)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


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
    must name the explicit backend using *ram_id*.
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
        args += [
            "-object",
            f"{backend},id=numa{i},size={size}M{options}",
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


GUEST_SLICE = "ltvm-guests.slice"
_PROC_SELF_CGROUP = Path("/proc/self/cgroup")
_LINGER_DIR = Path("/var/lib/systemd/linger")
_SCOPE_REFUSALS = (
    "Failed to connect to bus",
    "Failed to connect to user scope bus",
    "Failed to start transient scope unit",
)


def _manager_outlives_login(uid: int) -> bool:
    """Will ``user@UID.service`` outlive the caller's login?

    It stops at logout unless the user lingers, while a login's session
    scope survives it.  A caller already running under it is tied to it
    anyway.
    """
    try:
        cgroup = _PROC_SELF_CGROUP.read_text()
    except OSError:
        cgroup = ""
    for line in cgroup.splitlines():
        if line.startswith("0::"):
            if f"user@{uid}.service" in line[3:].split("/"):
                return True
            break
    try:
        user = pwd.getpwuid(uid).pw_name
    except KeyError:
        user = None
    if user is not None:
        return (_LINGER_DIR / user).exists()
    if not shutil.which("loginctl"):
        return False
    try:
        r = subprocess.run(
            ["loginctl", "show-user", str(uid), "-p", "Linger", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and r.stdout.strip() == "yes"


def _guest_cgroup(vm: VMInfo) -> str | None:
    """The cgroup a launched guest's QEMU will live in, when not ltvm's own.

    A guest that gets a user scope of its own (``_guest_scope``) leaves the
    caller's cgroup, so a memory.max on that -- a tool's transient scope, a
    service -- does not bound it, and GUEST_SLICE does.
    ``None`` means the caller's cgroup, as for a root QEMU.
    """
    if os.geteuid() == 0 or any(host_nics.needs_root(n) for n in vm.nics):
        return None
    if not _guest_scope(vm) or not rootless.readiness().ok:
        return None
    uid = os.geteuid()
    # systemd puts a-b.slice inside a.slice.
    parts = GUEST_SLICE.removesuffix(".slice").split("-")
    nested = "/".join(
        "-".join(parts[: i + 1]) + ".slice" for i in range(len(parts))
    )
    return f"/user.slice/user-{uid}.slice/user@{uid}.service/{nested}"


VHOST_NET = Path("/dev/vhost-net")


def vhost_net_setting() -> str:
    """``auto`` or ``off``: LTVM_VHOST_NET, else /etc/ltvm.conf's
    ``[network] vhost_net``, else auto."""
    value = os.environ.get("LTVM_VHOST_NET")
    if value is None:
        try:
            parser = site_config.load()
            value = parser.get("network", "vhost_net", fallback="auto")
        except configparser.Error as e:
            _warn_site_config(str(e))
            value = "auto"
    value = value.strip().lower()
    if value in ("off", "0", "no", "false"):
        return "off"
    if value not in ("auto", "on", "1", "yes", "true", ""):
        _warn_site_config(
            f"[network] vhost_net must be auto or off, not {value!r}"
        )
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


def _guest_scope(vm: VMInfo) -> list[str]:
    """A ``systemd-run`` prefix that gives an unprivileged QEMU a scope of its own.

    QEMU daemonizes but keeps its caller's cgroup, so a guest started from a
    service, or from a tool in a transient scope, dies when that unit is
    stopped or killed.  In a user scope of its own it belongs to no caller.
    ``[]`` where there is no user manager to ask, where the manager stops at
    logout, or ``LTVM_GUEST_SCOPE=0``.
    """
    if os.environ.get("LTVM_GUEST_SCOPE", "1") == "0" or os.geteuid() == 0:
        return []
    # Through a variable: mypy evaluates a sys.platform test, so on a Mac
    # the rest of the function would be "unreachable".
    linux = sys.platform.startswith("linux")
    if not linux or not shutil.which("systemd-run"):
        return []
    if not (
        os.environ.get("XDG_RUNTIME_DIR")
        or os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    ):
        return []
    if not _manager_outlives_login(os.geteuid()):
        return []
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", vm.name)
    return [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        f"--unit=ltvm-{name}-{int(time.time())}-{secrets.token_hex(4)}.scope",
        f"--slice={GUEST_SLICE}",
        f"--description=ltvm guest {vm.name}",
        "--",
    ]


def _scope_refused(log_path: Path, offset: int) -> bool:
    """Did systemd-run fail to make the scope, rather than QEMU fail to start?"""
    try:
        with open(log_path, "rb") as log:
            log.seek(offset)
            text = log.read().decode(errors="replace")
    except OSError:
        return False
    return any(refusal in text for refusal in _SCOPE_REFUSALS)


@contextmanager
def keep_room(vms: Sequence[VMInfo]) -> Iterator[set[str]]:
    """Hold the room of the running ones of *vms* while they are stopped
    and started again; yields their names, for launch_qemu's *kept*.

    Without it a start waiting for room takes a stopped VM's, and a host
    that has since filled up refuses to have the VM back.
    """
    with contextlib.ExitStack() as holds:
        with _launch_lock():
            kept = {vm.name for vm in vms if not vm.backend and is_running(vm)}
            try:
                holds.enter_context(launch_hold.hold(sorted(kept)))
            except launch_hold.Starting as exc:
                die(str(exc))
        yield kept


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
    if is_running(vm):
        print(f"VM '{vm.name}' is already running", file=sys.stderr)
        return False

    if not vm.overlay_path.exists():
        die(f"overlay missing for '{vm.name}'")

    from .image_store import check_backing
    from .kernel_store import check_kernel

    refusal = check_backing(vm) or check_kernel(vm)
    if refusal:
        die(refusal)

    if is_macos():
        from .host_setup import ensure_socket_vmnet_running

        try:
            ensure_socket_vmnet_running()
        except RuntimeError as e:
            die(str(e))

    if vm.backend:
        return True

    if vm.fork_mb and not incoming:
        # Nothing of the template's RAM is left to share.
        vm.fork_mb = vm.mem
        vm._update_fields({"FORK_MB": str(vm.fork_mb)})

    # Outside the launch lock, which every user's starts share: the
    # daemon may have to be built first.
    _shmrdma_preflight(vm)
    return True


def _read_working_sets() -> None:
    """Read what every fork holds, and find the host's QEMUs, before the
    launch lock is taken, for the memory check under it."""
    for vm in _running_vms():
        if vm.fork_mb or vm.cluster_fork:
            mem_packing.recent_pss_mb(vm.pid)
    packing = mem_packing.settings()
    if packing is not None and packing.pooled:
        mem_pool.qemu_pids()


@dataclass(frozen=True)
class _Place:
    """The host CPUs a VM's QEMU goes on."""

    pin: vcpu_pin.Plan | None = None
    l3: l3_bind.Choice | None = None


def _cpu_loads(vms: Sequence[VMInfo]) -> dict[int, float]:
    """Each CPU's load, where the placement of *vms* needs it."""
    if any(vcpu_pin.wanted(vm, note=False) for vm in vms):
        return vcpu_pin.cpu_busy()
    if any(l3_bind.wanted(vm, note=False) for vm in vms):
        return vcpu_pin.cpu_busy(l3_bind.LOAD_INTERVAL)
    return {}


def _refuse_started(vms: Sequence[VMInfo]) -> None:
    """Refuse a VM another ltvm started since _launchable looked."""
    for vm in vms:
        with contextlib.suppress(VMNotFound):
            if is_running(VMInfo.load(vm.name)):
                die(f"VM '{vm.name}' is already running")


def _claim(vm: VMInfo, loads: dict[int, float]) -> _Place:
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
        vm.ssh_port = _free_port(
            {o.ssh_port for o in _running_vms(skip=vm.name) if not o.pid}
        )
        fields["SSH_PORT"] = str(vm.ssh_port)
    if fields:
        vm._update_fields(fields)
    return _Place(pin, l3)


def _free_port(taken: set[int]) -> int:
    """A free TCP port but *taken*, which starting QEMUs have yet to bind."""
    while True:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = int(listener.getsockname()[1])
        if port not in taken:
            return port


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
        from . import whpx_launch

        vms = whpx_launch.launch_ours(vms, wait_seconds, incoming, plans or {})
    if not vms:
        return

    def admitted() -> bool:
        room = {v.name: v for v in launch_hold.reserved()}
        return kept or all(
            v.name in room
            and room[v.name].mem >= (v.fork_mb or v.mem)
            and room[v.name].vcpus >= v.vcpus
            for v in vms
        )

    with contextlib.ExitStack() as holds:

        def take(loads: dict[int, float]) -> list[_Place]:
            holds.enter_context(_older_kept_out())
            if not kept:
                try:
                    holds.enter_context(launch_hold.hold(v.name for v in vms))
                except launch_hold.Starting as exc:
                    die(str(exc))
            _refuse_started(vms)
            return [_claim(v, loads) for v in vms]

        places = _admit(
            vms,
            take,
            wait_seconds=wait_seconds,
            waits=waits,
            admitted=admitted,
        )
        for v, place in zip(vms, places, strict=True):
            with (
                fork_net.rejoin(Path(v.fork_network), shared=v.shared_ram)
                if v.fork_network and v.fork_mb and not incoming
                else contextlib.nullcontext(),
                host_nics.Ports() as ports,
            ):
                _start_qemu(
                    v,
                    incoming=incoming,
                    ram=(ram or {}).get(v.name),
                    place=place,
                    ports=ports,
                )


@contextmanager
def room_for(vms: Sequence[VMInfo], wait_seconds: int = 0) -> Iterator[None]:
    """Reserve room for all of a cluster's nodes *vms* that do not run,
    or none, waiting up to *wait_seconds* for it.  The nodes are then
    started one at a time, by other ltvms too, without a check."""
    # A fork's whole RAM: a cold start shares none of its template's.
    vms = [
        replace(vm, fork_mb=0)
        for vm in vms
        if not vm.backend and not is_running(vm)
    ]
    if not vms:
        yield
        return
    with contextlib.ExitStack() as holds:
        _admit(
            vms,
            lambda loads: holds.enter_context(launch_hold.reserve(vms)),
            wait_seconds=wait_seconds,
            kind=mem_pool.NODE,
        )
        yield


_T = TypeVar("_T")

# Room is held for the first in line up to this much, or a quarter of
# the host's memory when that is more (host_wait.HELD_SHARE).
HELD_MB = 8192


def _held_for(want: dict[str, Any]) -> bool:
    share = int(_read_meminfo_mb("MemTotal") * host_wait.HELD_SHARE)
    return sum(vm.mem for vm in _wanted(want)) <= max(HELD_MB, share)


def _wanted(want: dict[str, Any]) -> list[VMInfo]:
    """The VMs a place in line is for."""
    vms = want.get("vms")
    found = [
        launch_hold.of_counted(d)
        for d in (vms if isinstance(vms, list) else [])
    ]
    return [vm for vm in found if vm is not None]


def _line_shortfall(
    vms: Sequence[VMInfo], first: host_wait.Place | None, kind: str
) -> _Shortfall | None:
    """Why *vms*, which the host has room for, wait for the *first* in
    line: it has no room for both."""
    if first is None:
        return None
    vm, *others = [*vms, *_wanted(first.want)]
    if (
        _memory_shortfall(vm, *others, kind=kind) is None
        and _cpu_shortfall(vm, None, False, others) is None
    ):
        return None
    wants = sum(v.mem for v in _wanted(first.want))
    return _Shortfall(
        f"host memory is held for {first.describe()}, first in line for "
        f"{wants} MiB",
        True,
    )


def _admit(
    vms: Sequence[VMInfo],
    take: Callable[[dict[int, float]], _T],
    *,
    wait_seconds: int = 0,
    waits: dict[str, float] | None = None,
    admitted: Callable[[], bool] = lambda: False,
    kind: str = "",
) -> _T:
    """Wait until the host has room for all of *vms* at once and it is
    their turn, then return *take*, called under the launch lock with
    the CPUs' loads.  *admitted* says whether they have their room
    already."""
    vm, *others = vms
    waits = {} if waits is None else waits
    kind = kind or _kind(vm)
    marker: queue_share.Held | None = None
    held_for: str | None = None
    refusal = ""
    started = False
    begun = time.monotonic()
    what = f"VM '{vm.name}'" + (f" and {len(others)} more" if others else "")
    with host_wait.Wait("vm", what, wait_seconds, _MEMORY_POLL_SECONDS) as wait:
        try:
            while True:
                since = time.monotonic()
                sampled = time.time()
                # Outside the lock: it takes CPU_WINDOW_S of /proc/stat, and
                # only a guest a suite queue may evict is held to it.
                packing = mem_packing.settings()
                evict = (
                    not admitted()
                    and packing is not None
                    and packing.pooled
                    and all(
                        mem_watch.evictable(v.owner_id, v.name) for v in vms
                    )
                )
                busy = None
                loads: dict[int, float] = {}
                if evict:
                    reader = threading.Thread(target=_read_working_sets)
                    reader.start()
                    placer = threading.Thread(
                        target=lambda out=loads: out.update(_cpu_loads(vms))
                    )
                    placer.start()
                    busy = mem_packing.cpu_busy()
                    reader.join()
                    placer.join()
                else:
                    _read_working_sets()
                    loads.update(_cpu_loads(vms))
                asked = time.monotonic()
                if held_for:
                    _add_wait(waits, held_for, asked - since)
                with _launch_lock():
                    _add_wait(waits, "launch_lock", time.monotonic() - asked)
                    # Whoever reserved the room may have ended since.
                    if admitted():
                        started = True
                        return take(loads)
                    reason = "memory"
                    shortfall = _memory_shortfall(vm, *others, kind=kind)
                    if shortfall is None:
                        if busy is not None:
                            busy = _with_new_guests(busy, sampled, vm.name)
                        reason = "cpu"
                        shortfall = _cpu_shortfall(vm, busy, evict, others)
                    if shortfall is None:
                        reason = "share"
                        shortfall = _share_shortfall(vm, busy, evict, others)
                    if shortfall is None and not evict:
                        reason = "line"
                        shortfall = _line_shortfall(
                            vms, wait.first(_held_for), kind
                        )
                    if shortfall is None:
                        started = True
                        return take(loads)
                refusal = shortfall.message
                if reason != held_for:
                    launch_waits.note(vm.name, reason)
                    held_for = reason
                if evict and marker is None and wait_seconds and vm.owner_id:
                    # Other queues' creates hold back for this one while it
                    # is further below its share (queue_share).
                    wants = [
                        queue_want(v.fork_mb or v.mem, kind, v.unmerged_ram)
                        for v in vms
                    ]
                    marker = queue_share.wait_marker(
                        vm.owner_id,
                        sum(mb for mb, _ in wants),
                        sum(cpus for _, cpus in wants),
                    )
                since = time.monotonic()
                wait_launch(
                    wait,
                    shortfall.message,
                    shortfall.fits_when_idle,
                    # A queue's guests are in no line: its share decides.
                    None
                    if evict
                    else {"vms": [launch_hold.counted(v) for v in vms]},
                )
                _add_wait(waits, reason, time.monotonic() - since)
        finally:
            if held_for:
                launch_waits.note(vm.name, None)
                if not evict:
                    refusal_log.note(
                        [v.name for v in vms],
                        sum(v.mem for v in vms),
                        vm.owner_id,
                        held_for,
                        refusal,
                        waited_s=time.monotonic() - begun,
                        started=started,
                    )
            if marker is not None:
                marker.close()


def wait_launch(
    wait: host_wait.Wait,
    message: str,
    can_clear: bool,
    want: dict[str, Any] | None = None,
) -> None:
    """Refuse a VM for *message*, or wait a poll for room."""
    wait.again(
        message,
        want,
        say=f"{message.splitlines()[0]}; waiting up to {wait.seconds}s for room",
        hint="\nor wait for room: --wait SECONDS",
        can_clear=can_clear,
    )


def _add_wait(waits: dict[str, float], reason: str, seconds: float) -> None:
    waits[reason] = waits.get(reason, 0.0) + seconds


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
    try:
        parser = site_config.load()
        setting = parser.get("host", key, fallback=settings[0]).strip()
    except configparser.Error as e:
        _warn_host_setting(key, str(e))
        return settings[0]
    if setting not in settings:
        _warn_host_setting(
            key,
            f"{key} must be one of {', '.join(settings)}, not {setting!r}",
        )
        return settings[0]
    return setting


def _warn_host_setting(key: str, problem: str) -> None:
    if (warned := f"{key}: {problem}") not in _site_config_warned:
        _site_config_warned.add(warned)
        print(
            f"warning: ignoring [host] {key} in {site_config.path()}: "
            f"{problem}",
            file=sys.stderr,
        )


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
    """Whether *vm* is a fork or the template of one, whose RAM is the
    pc.ram backend of _fork_args."""
    return bool(vm.fork_ram) or vm.cluster_fork


def _machine_args(
    vm: VMInfo, qemu_bin: str, accel: Accel, bind_node: int
) -> list[str]:
    """The QEMU binary, then the machine, CPUs and memory of *vm*."""
    fork = _is_fork(vm)
    shared = vm.shared_ram and not fork
    machine = accel.machine
    if (shared or bind_node >= 0) and vm.numa_nodes <= 1:
        machine = f"{machine},memory-backend=ram0"
    if fork:
        machine += ",memory-backend=pc.ram"
    machine += mem_merge_arg(vm.no_ksm)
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
        args += [
            "-netdev",
            "stream,id=forklan,addr.type=unix,server=off,addr.path="
            + vm.fork_network.replace(",", ",,"),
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
) -> str:
    """The -object that is a fork's or a fork template's RAM."""
    if (vm.fork_mb and not incoming) or (vm.cluster_fork and ram is None):
        # Never the template's file, which a boot would write to.
        if vm.shared_ram:
            return (
                f"{shmrdma.SHARED_RAM_BACKEND},id=pc.ram,"
                f"size={vm.mem}M,share=on"
            )
        return f"memory-backend-ram,id=pc.ram,size={vm.mem}M"
    if incoming and vm.shared_ram:
        # A private mapping of the template's file would hide the
        # guest's writes from shmrdmad.
        assert ram is not None
        return (
            f"memory-backend-file,id=pc.ram,size={vm.mem}M,"
            f"mem-path={ram},merge=off,share=on"
        )
    fork_ram = vm.fork_ram or str(ram)
    merge = "on" if incoming and not (vm.no_ksm or macos) else "off"
    return (
        f"memory-backend-file,id=pc.ram,size={vm.mem}M,"
        f"mem-path={fork_ram.replace(',', ',,')},merge={merge},"
        + ("share=off,readonly=on,rom=off" if incoming else "share=on")
    )


def _fork_args(
    vm: VMInfo, incoming: bool, ram: Path | None, macos: bool
) -> list[str]:
    """What a fork or a fork template has that no other VM does: its RAM,
    and the port through which the guest is given a new identity."""
    return [
        "-object",
        _fork_ram_backend(vm, incoming, ram, macos),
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
        scope = _guest_scope(vm) if as_user else []
        log.flush()
        logged = os.fstat(log.fileno()).st_size
        r = subprocess.run(
            [*scope, *argv],
            stdout=log,
            stderr=log,
            env=env,
            pass_fds=fds,
        )
        if r.returncode != 0 and scope and _scope_refused(vm.log_path, logged):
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

    # The order of the devices decides their PCI addresses in the guest.
    qemu_args = [
        *_machine_args(vm, qemu_bin, accel, bind_node),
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
    if _is_fork(vm):
        vm.identity_path.unlink(missing_ok=True)
        qemu_args += _fork_args(vm, incoming, ram, macos)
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
        host_dump.start_watcher(vm, 0, _guest_scope(vm) if scoped else [])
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
            if evict_qemu(vm):
                for _ in range(20):
                    if not _pid_alive(vm.pid):
                        break
                    time.sleep(0.1)
            if _pid_alive(vm.pid) and is_running(vm):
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
