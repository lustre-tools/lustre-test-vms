"""--pin: each vCPU thread on a host core of its own.

A pinned VM gets one physical core per vCPU.  Each vCPU thread runs on
the first CPU of its core and QEMU's other threads (main loop, I/O,
vhost workers) on those cores' SMT siblings, so a woken vCPU finds its
core's caches warm and is never queued behind QEMU's own work.  On
Sookie it took a 4-vCPU guest's sanity subset from 178 s to 153 s and
made no difference to a 2-vCPU one (docs/VM_EXIT_OVERHEAD.md).

Cores are allocated under the launch lock that every start already
takes (``launch_hold._launch_lock``), and recorded there.  A VM holds the
CPUs in its ``PIN_CPUS`` only while it starts (launch_hold) and its QEMU
runs, so a stopped, destroyed or crashed VM holds none, and a host
reboot frees them all.  Only other
pinned ltvm VMs are kept off a VM's cores: unpinned VMs and every other
process on the host may still run there.  Among the free cores the
least busy over the last half second are chosen, all on one NUMA node
when one node has enough.

``[host] pin = on`` in /etc/ltvm.conf pins every VM that does not say
otherwise (``--no-pin``). Native pinning uses Linux CPU topology and
affinity. The WHPX backend reuses the placement logic with Windows
topology and thread affinity (whpx_placement.py).
"""

from __future__ import annotations

import configparser
import os
import shutil
import sys
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from . import launch_hold, site_config
from .host_setup import is_macos, is_wsl2
from .vm_state import VMInfo, VMNotFound

SYS_CPU = Path("/sys/devices/system/cpu")
SYS_NODE = Path("/sys/devices/system/node")
PROC_STAT = Path("/proc/stat")
PROC = Path("/proc")
LOAD_INTERVAL = 0.5
QMP_TRIES = 10

Core = tuple[int, ...]


def parse_cpulist(text: str) -> list[int]:
    """A Linux cpulist such as ``0-15,64-79``."""
    cpus: list[int] = []
    for part in text.strip().split(","):
        if not part:
            continue
        lo, _, hi = part.partition("-")
        cpus += range(int(lo), int(hi or lo) + 1)
    return cpus


def format_cpulist(cpus: Iterable[int]) -> str:
    out: list[list[int]] = []
    for c in sorted(set(cpus)):
        if out and out[-1][1] == c - 1:
            out[-1][1] = c
        else:
            out.append([c, c])
    return ",".join(f"{a}" if a == b else f"{a}-{b}" for a, b in out)


@dataclass(frozen=True)
class Plan:
    """The host CPUs one VM's QEMU threads are pinned to."""

    vcpu_cpus: tuple[int, ...]  # one per vCPU, in vCPU order
    other_cpus: tuple[int, ...]  # the SMT siblings, for the other threads
    node: int  # -1 when the cores span NUMA nodes

    @property
    def cpus(self) -> list[int]:
        return sorted({*self.vcpu_cpus, *self.other_cpus})

    @property
    def rest(self) -> tuple[int, ...]:
        """Where QEMU's other threads go: without SMT, the vCPUs' cores."""
        return self.other_cpus or self.vcpu_cpus


def site_default() -> bool:
    """Whether /etc/ltvm.conf says ``[host] pin = on``."""
    try:
        parser = site_config.load()
        return parser.getboolean("host", "pin", fallback=False)
    except (configparser.Error, ValueError):
        return False


def unsupported() -> str | None:
    """Why this host cannot pin, or None."""
    if is_macos():
        return "macOS has no thread affinity"
    if is_wsl2():
        return "WSL2's CPUs are virtual processors, not host cores"
    if not hasattr(os, "sched_setaffinity"):
        return "this platform has no thread affinity"
    return None


def wanted(vm: VMInfo, *, note: bool = True) -> bool:
    """Whether *vm* is to be pinned on this host.

    With *note*, a VM that asked for it by name gets one when the host
    cannot; one that only inherits ``[host] pin`` does not.
    """
    on = site_default() if vm.pin is None else vm.pin
    if not on:
        return False
    why = unsupported()
    if why:
        if vm.pin and note:
            print(f"note: --pin does nothing here: {why}", file=sys.stderr)
        return False
    return True


def host_cores() -> list[Core]:
    """The physical cores this process may run on, each as its CPUs.

    A core counts only when every one of its SMT siblings is allowed,
    so a taskset or cpuset that splits a core leaves it out.
    """
    allowed = set(os.sched_getaffinity(0))
    seen: set[int] = set()
    cores: list[Core] = []
    for cpu in sorted(allowed):
        if cpu in seen:
            continue
        try:
            sibs = parse_cpulist(
                (
                    SYS_CPU / f"cpu{cpu}" / "topology" / "thread_siblings_list"
                ).read_text()
            )
        except (OSError, ValueError):
            sibs = [cpu]
        seen.update(sibs)
        if cpu in sibs and allowed.issuperset(sibs):
            cores.append(tuple(sorted(sibs)))
    return cores


def cpu_nodes() -> dict[int, int]:
    """Each CPU's host NUMA node; empty on a host without node sysfs."""
    nodes: dict[int, int] = {}
    for d in SYS_NODE.glob("node[0-9]*"):
        try:
            cpus = parse_cpulist((d / "cpulist").read_text())
        except (OSError, ValueError):
            continue
        for c in cpus:
            nodes[c] = int(d.name.removeprefix("node"))
    return nodes


def _stat_sample() -> dict[int, tuple[int, int]]:
    """Per-CPU (busy, total) jiffies from /proc/stat."""
    out: dict[int, tuple[int, int]] = {}
    try:
        lines = PROC_STAT.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        f = line.split()
        if not f or not f[0].startswith("cpu") or f[0] == "cpu":
            continue
        try:
            vals = [int(v) for v in f[1:9]]
        except ValueError:
            continue
        total = sum(vals)
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        out[int(f[0][3:])] = (total - idle, total)
    return out


def cpu_busy(interval: float = LOAD_INTERVAL) -> dict[int, float]:
    """Each CPU's busy fraction over *interval* seconds."""
    a = _stat_sample()
    time.sleep(interval)
    b = _stat_sample()
    busy: dict[int, float] = {}
    for cpu, (b_busy, b_total) in b.items():
        a_busy, a_total = a.get(cpu, (b_busy, b_total))
        span = b_total - a_total
        busy[cpu] = (b_busy - a_busy) / span if span > 0 else 0.0
    return busy


def held_cpus(name: str, backend: str = "") -> set[int]:
    """CPUs that pinned VMs other than *name* hold, running or being
    started."""
    from .qemu_run import is_running

    held: set[int] = set()
    for peer in VMInfo.all_names():
        if peer == name:
            continue
        starting = launch_hold.held(peer)
        try:
            vm = VMInfo.load(peer)
        except (VMNotFound, OSError, ValueError):
            continue
        if vm.backend != backend or not vm.pin_cpus:
            continue
        if not starting and not is_running(vm):
            continue
        try:
            held.update(parse_cpulist(vm.pin_cpus))
        except ValueError:
            continue
    return held


def choose(
    vcpus: int,
    cores: list[Core],
    node_of: dict[int, int],
    held: set[int],
    busy: dict[int, float],
    node: int = -1,
) -> Plan | str:
    """Pick *vcpus* free cores; a Plan, or why none could be had.

    A core is free when none of its CPUs is *held*.  Within a node the
    least busy cores win; the node is the one whose best cores are
    least busy in sum.  *node* >= 0 confines the choice to that node
    (``--host-node``).  When no node has enough, the least busy free
    cores anywhere are taken, across nodes.
    """
    free = [c for c in cores if held.isdisjoint(c)]

    def load(core: Core) -> float:
        return sum(busy.get(c, 0.0) for c in core)

    def least(cs: list[Core]) -> list[Core]:
        return sorted(cs, key=lambda c: (load(c), c))[:vcpus]

    def plan(picked: list[Core], n: int) -> Plan:
        picked = sorted(picked)
        return Plan(
            tuple(c[0] for c in picked),
            tuple(s for c in picked for s in c[1:]),
            n,
        )

    by_node: dict[int, list[Core]] = defaultdict(list)
    for c in free:
        by_node[node_of.get(c[0], 0)].append(c)
    if node >= 0:
        cands = by_node.get(node, [])
        if len(cands) < vcpus:
            return (
                f"host node {node} has {len(cands)} free cores for "
                f"{vcpus} vCPUs"
            )
        return plan(least(cands), node)
    best: tuple[tuple[float, int], list[Core], int] | None = None
    for n, cs in by_node.items():
        if len(cs) < vcpus:
            continue
        picked = least(cs)
        score = (sum(load(c) for c in picked), n)
        if best is None or score < best[0]:
            best = (score, picked, n)
    if best is not None:
        return plan(best[1], best[2])
    if len(free) < vcpus:
        return f"{len(free)} free cores on this host for {vcpus} vCPUs"
    return plan(least(free), -1)


def plan_for(vm: VMInfo, busy: dict[int, float] | None = None) -> Plan | None:
    """The cores *vm* is to be pinned to at this start, or None.

    Called under the launch lock, so no other start can take the same
    cores before this one records them.  *busy* is cpu_busy's answer
    from before the lock (None: read it now, which sleeps).  Too few free cores starts the
    VM unpinned, with a warning, rather than not at all.
    """
    if not wanted(vm):
        return None
    held = held_cpus(vm.name)
    got = choose(
        vm.vcpus,
        host_cores(),
        cpu_nodes(),
        held,
        cpu_busy() if busy is None else busy,
        vm.host_node,
    )
    if isinstance(got, str):
        print(
            f"warning: {vm.name} starts unpinned: {got} (other pinned VMs "
            f"hold {len(held)} CPUs)",
            file=sys.stderr,
        )
        return None
    return got


def launch_prefix(plan: Plan | None) -> list[str]:
    """taskset for QEMU's launch, so guest memory faults in on the
    chosen cores' node before the threads are pinned one by one."""
    if plan is None or not shutil.which("taskset"):
        return []
    return ["taskset", "-c", format_cpulist(plan.cpus)]


def _vcpu_threads(vm: VMInfo) -> list[int]:
    """The vCPU thread ids, in vCPU order, from QMP."""
    from .vm_commands import qmp_execute

    for attempt in range(QMP_TRIES):
        try:
            cpus = qmp_execute(vm.socket_path, "query-cpus-fast")
            break
        except (OSError, RuntimeError, ValueError):
            if attempt == QMP_TRIES - 1:
                raise
            time.sleep(0.2)
    return [
        int(c["thread-id"])
        for c in sorted(cpus, key=lambda c: int(c.get("cpu-index", 0)))
    ]


def _threads(pid: int) -> list[int]:
    try:
        return sorted(int(t.name) for t in (PROC / str(pid) / "task").iterdir())
    except (OSError, ValueError):
        return []


def _set_affinity(tid: int, cpus: Iterable[int]) -> bool:
    """Pin thread *tid*; through sudo when QEMU is not ours."""
    cpus = list(cpus)
    try:
        os.sched_setaffinity(tid, cpus)
        return True
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    except OSError:
        return False
    from .priv import sudo_run

    r = sudo_run(
        ["taskset", "-pc", format_cpulist(cpus), str(tid)],
        check=False,
        quiet=True,
    )
    return r.returncode == 0


def apply(vm: VMInfo, plan: Plan) -> bool:
    """Pin *vm*'s running QEMU to *plan* and record the CPUs it holds.

    Threads QEMU starts later (its I/O thread pool) inherit the
    affinity of the thread that starts them, which is never a vCPU.
    """
    try:
        vcpu_tids = _vcpu_threads(vm)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as e:
        print(
            f"warning: {vm.name} left unpinned: QMP query-cpus-fast "
            f"failed: {e}",
            file=sys.stderr,
        )
        vm.update_pin_cpus("")
        return False
    if len(vcpu_tids) != len(plan.vcpu_cpus):
        print(
            f"warning: {vm.name} left unpinned: QEMU reports "
            f"{len(vcpu_tids)} vCPU threads for {len(plan.vcpu_cpus)} cores",
            file=sys.stderr,
        )
        vm.update_pin_cpus("")
        return False
    ok = all(
        _set_affinity(tid, plan.rest)
        for tid in _threads(vm.pid)
        if tid not in vcpu_tids
    )
    ok = (
        all(
            _set_affinity(tid, [cpu])
            for tid, cpu in zip(vcpu_tids, plan.vcpu_cpus)
        )
        and ok
    )
    if not ok:
        print(
            f"warning: {vm.name}: some QEMU threads could not be pinned",
            file=sys.stderr,
        )
    vm.update_pin_cpus(format_cpulist(plan.cpus))
    where = f"host node {plan.node}" if plan.node >= 0 else "several nodes"
    print(
        f"{vm.name}: vCPUs pinned to host CPUs "
        f"{','.join(map(str, plan.vcpu_cpus))}, QEMU's other threads to "
        f"{format_cpulist(plan.rest)} ({where})"
    )
    return ok
