"""What memory this host has: how much ltvm's guests may commit, and what
is available now.

The budget is MemTotal, or a cgroup's memory.max, less the reserve
``[memory] reserve`` sets.  On macOS the podman machine's memory comes
out of it.  admission.py holds the running and new guests against both.
"""

from __future__ import annotations

import configparser
import json
import math
import os
import pwd
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import (
    mac_host,
    mem_packing,
    mem_pool,
    qemu_scope,
    site_config,
)
from .host_setup import is_macos
from .priv import invoking_user
from .vm_state import VMInfo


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
    for d in _cgroup_dirs(qemu_scope._PROC_SELF_CGROUP, _CGROUP_ROOT, relative):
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
    return memory_budget(
        qemu_scope._guest_cgroup(VMInfo(name="ltvm-budget", ip=""))
    )


def charged_mb(mem: int, unmerged: bool, overcommit: float) -> int:
    """What a VM of *mem* MiB counts against the overcommitted limit.

    Guest RAM in a shared memfd (shmrdma, shmnet) or kept out of KSM
    (--no-ksm) is not merged, so such a VM is charged at its full size:
    overcommit times its -m.
    """
    return int(mem * overcommit) if unmerged else mem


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
        cgroup = qemu_scope._guest_cgroup(vm or VMInfo(name="ltvm-live", ip=""))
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
