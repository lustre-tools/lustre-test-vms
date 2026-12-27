"""L3 binding: each VM's QEMU on the CPUs of one L3 cache group.

On a host with more than one L3 cache (AMD EPYC's CCXs, a multi-socket
Intel) the scheduler moves vCPU threads between caches, and each move
costs the guest its warm cache.  A bound VM's threads all run on the
CPUs that share one L3, so they move only within it.  On Sookie (dual
EPYC 7551: 16 groups of 4 cores, 8 threads) binding cut the QEMU
processes' host CPU by 9% and job time by 5% on whole suites, and CPU
by 16% with tickless guests (docs/VM_EXIT_OVERHEAD.md).

Each start picks a group on a NUMA node that has memory, then the group
with the fewest vCPUs of other running ltvm VMs bound to it (pinned VMs
count against the groups their cores are in), then one whose NUMA node
has the guest's memory free, then the least busy over a short sample,
within ``--host-node``'s node when one is given.  QEMU is launched under
``taskset`` on that group's CPUs, so every thread it starts inherits
them and guest memory faults in on the group's NUMA node.  The group is
``L3_CPUS`` in the VM's .info while its QEMU runs; ``kill_qemu`` clears
it, and a VM whose QEMU is gone holds nothing whatever it says.

A VM with more vCPUs than a group has CPUs is not bound, nor is a
``--pin`` VM: pinning is finer and is done instead.  Nothing happens on
macOS, on a host that is itself a VM (WSL2, cloud, nested: its CPUs and
caches say nothing about the physical ones), or on a host with one L3
group.  ``[host] l3_bind = off`` in /etc/ltvm.conf turns the default
off; ``--no-l3-bind`` turns it off for one VM.
"""

from __future__ import annotations

import configparser
import os
import shutil
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from . import launch_hold, site_config
from .host_setup import is_macos, is_wsl2
from .vcpu_pin import cpu_busy, cpu_nodes, format_cpulist, parse_cpulist
from .vm_state import VMInfo, VMNotFound

SYS_CPU = Path("/sys/devices/system/cpu")
SYS_NODE = Path("/sys/devices/system/node")
CPUINFO = Path("/proc/cpuinfo")
LOAD_INTERVAL = 0.2
DEFAULT_ON = True

Group = tuple[int, ...]


@dataclass(frozen=True)
class Choice:
    """The L3 group one VM's QEMU is bound to."""

    cpus: Group
    node: int  # -1 when the group spans NUMA nodes or there is no NUMA


def site_default() -> bool:
    """``[host] l3_bind`` in /etc/ltvm.conf; on unless set."""
    try:
        parser = site_config.load()
        return parser.getboolean("host", "l3_bind", fallback=DEFAULT_ON)
    except (configparser.Error, ValueError):
        return DEFAULT_ON


def l3_groups() -> list[Group]:
    """The host's L3 cache groups, each as the CPUs this process may use.

    Read from ``cpu*/cache/index3/shared_cpu_list``; a group with no
    allowed CPU (a cpuset that excludes it) is left out.
    """
    if not hasattr(os, "sched_getaffinity"):
        return []
    allowed = set(os.sched_getaffinity(0))
    seen: dict[str, Group] = {}
    for d in SYS_CPU.glob("cpu[0-9]*"):
        try:
            text = (d / "cache" / "index3" / "shared_cpu_list").read_text()
            cpus = tuple(c for c in parse_cpulist(text) if c in allowed)
        except (OSError, ValueError):
            continue
        if cpus:
            seen.setdefault(text.strip(), cpus)
    return sorted(seen.values())


def host_is_vm() -> bool:
    """Whether this host is itself a virtual machine: every x86
    hypervisor sets the CPUID hypervisor flag for its guests (Hyper-V
    under WSL2 among them) and bare metal never has it."""
    try:
        with CPUINFO.open() as f:
            for line in f:
                if line.startswith("flags"):
                    return "hypervisor" in line.split()
    except OSError:
        pass
    return False


def unsupported() -> str | None:
    """Why this host cannot bind VMs to L3 groups, or None."""
    if is_macos():
        return "macOS has no thread affinity"
    if is_wsl2() or host_is_vm():
        return "this host is a VM, whose caches are not the host's"
    if not hasattr(os, "sched_getaffinity"):
        return "this platform has no thread affinity"
    if len(l3_groups()) < 2:
        return "this host has one L3 cache group"
    return None


def wanted(vm: VMInfo, *, note: bool = True) -> bool:
    """Whether *vm* is to be bound on this host.

    With *note*, a VM that asked for it by name gets one when the host
    cannot; one that only inherits ``[host] l3_bind`` does not.
    """
    on = site_default() if vm.l3_bind is None else vm.l3_bind
    if not on:
        return False
    why = unsupported()
    if why:
        if vm.l3_bind and note:
            print(f"note: --l3-bind does nothing here: {why}", file=sys.stderr)
        return False
    return True


def group_load(name: str, groups: list[Group], backend: str = "") -> list[int]:
    """vCPUs of ltvm VMs other than *name*, running or being started,
    bound to each group.

    A pinned VM counts against every group its cores are in.
    """
    from .qemu_run import is_running

    load = [0] * len(groups)
    sets = [set(g) for g in groups]
    for peer in VMInfo.all_names():
        if peer == name:
            continue
        starting = launch_hold.held(peer)
        try:
            vm = VMInfo.load(peer)
        except (VMNotFound, OSError, ValueError):
            continue
        held = vm.l3_cpus or vm.pin_cpus
        if vm.backend != backend or not held:
            continue
        if not starting and not is_running(vm):
            continue
        try:
            cpus = set(parse_cpulist(held))
        except ValueError:
            continue
        for i, s in enumerate(sets):
            if not s.isdisjoint(cpus):
                load[i] += vm.vcpus
    return load


def _node_meminfo(field: str) -> dict[int, int]:
    """Each host NUMA node's meminfo *field* in MiB; empty without
    node sysfs."""
    got: dict[int, int] = {}
    for d in SYS_NODE.glob("node[0-9]*"):
        try:
            for line in (d / "meminfo").read_text().splitlines():
                f = line.split()
                if len(f) >= 4 and f[2] == field:
                    got[int(d.name.removeprefix("node"))] = int(f[3]) // 1024
                    break
        except (OSError, ValueError):
            continue
    return got


def node_free_mb() -> dict[int, int]:
    """Each host NUMA node's MemFree in MiB; empty without node sysfs."""
    return _node_meminfo("MemFree:")


def memless_nodes() -> set[int]:
    """The host NUMA nodes with no memory: CPUs whose DIMMs are missing
    or failed, which reach all memory across the fabric."""
    return {n for n, mb in _node_meminfo("MemTotal:").items() if mb == 0}


def choose(
    vcpus: int,
    groups: list[Group],
    load: list[int],
    busy: dict[int, float],
    node_of: dict[int, int],
    node: int = -1,
    mem_mb: int = 0,
    free_mb: dict[int, int] | None = None,
    memless: set[int] | None = None,
) -> Choice | str:
    """The group for a VM of *vcpus*: a Choice, or why there is none.

    A group on a node with memory first: one on a *memless* node is
    taken only when no other fits, since every guest access from it is
    remote, however few VMs it holds.  Then fewest bound vCPUs, then a
    group whose NUMA node has *mem_mb* free (guest memory faults in on
    the faulting CPU's node only while that node has room), then least
    busy, then lowest CPU.  A group with fewer CPUs than *vcpus* is
    never chosen.  *node* >= 0 confines the choice to groups wholly on
    that host node.
    """
    free_mb = free_mb or {}
    memless = memless or set()

    def group_node(g: Group) -> int:
        nodes = {node_of.get(c, -1) for c in g}
        return nodes.pop() if len(nodes) == 1 else -1

    def short(g: Group) -> int:
        n = group_node(g)
        return int(n in free_mb and free_mb[n] < mem_mb)

    cands = [
        (
            int(group_node(g) in memless),
            load[i],
            short(g),
            sum(busy.get(c, 0.0) for c in g),
            g,
        )
        for i, g in enumerate(groups)
        if len(g) >= vcpus and (node < 0 or group_node(g) == node)
    ]
    if not cands:
        biggest = max((len(g) for g in groups), default=0)
        if node >= 0:
            return f"host node {node} has no L3 group of {vcpus} CPUs"
        return f"{vcpus} vCPUs, and an L3 group has at most {biggest} CPUs"
    best = min(cands)[-1]
    return Choice(best, group_node(best))


def plan_for(vm: VMInfo, busy: dict[int, float] | None = None) -> Choice | None:
    """The L3 group *vm* is to be bound to at this start, or None.

    Called under the launch lock, so two starts never both count a
    group before either records it.  *busy* is cpu_busy's answer from
    before the lock (None: read it now, which sleeps).
    """
    if not wanted(vm):
        return None
    groups = l3_groups()
    got = choose(
        vm.vcpus,
        groups,
        group_load(vm.name, groups),
        cpu_busy(LOAD_INTERVAL) if busy is None else busy,
        cpu_nodes(),
        vm.host_node,
        vm.mem,
        node_free_mb(),
        memless_nodes(),
    )
    if isinstance(got, str):
        if vm.l3_bind:
            print(f"note: {vm.name} is not L3 bound: {got}", file=sys.stderr)
        return None
    return got


def launch_prefix(
    choice: Choice | None, host_node: int = -1, qemu_binds: bool = True
) -> list[str]:
    """What QEMU's launch runs under to bind it to *choice*'s CPUs.

    Threads inherit the affinity across -daemonize, so the vCPUs never
    run elsewhere and their memory faults in on the group's node.  A
    ``--host-node`` VM whose QEMU cannot bind its own memory keeps
    numactl's membind.
    """
    if choice is None:
        return []
    cpus = format_cpulist(choice.cpus)
    if host_node >= 0 and not qemu_binds and shutil.which("numactl"):
        return ["numactl", f"--physcpubind={cpus}", f"--membind={host_node}"]
    if not shutil.which("taskset"):
        return []
    return ["taskset", "-c", cpus]


def describe(cpus: Iterable[int], node: int) -> str:
    where = f"host node {node}" if node >= 0 else "several nodes"
    return f"L3 group {format_cpulist(cpus)} ({where})"
