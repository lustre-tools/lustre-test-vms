"""Whether the host has room for a VM, and the wait until it has.

A start is let through while the running VMs and it fit the host's
memory and CPUs: by their ``-m`` (the reserved count) or by what guests
hold (``[memory] packing``, mem_packing and mem_pool), and by the queues'
shares of the host (queue_share).  _admit checks under the launch lock
and waits in line for room; room_for and keep_room hold it for a whole
cluster and for a VM that is stopped and started again.  host_memory
reads the host.
"""

from __future__ import annotations

import contextlib
import math
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeVar

from . import (
    guest_reclaim,
    host_ksm,
    host_memory,
    host_wait,
    l3_bind,
    launch_hold,
    launch_waits,
    mem_packing,
    mem_pool,
    mem_watch,
    qemu_run,
    qemu_scope,
    queue_share,
    refusal_log,
    site_config,
    vcpu_pin,
)
from .host_memory import (
    PODMAN_LABEL,
    REFUSING_PRESSURE,
    LiveMemory,
    MemoryBudget,
)
from .host_setup import is_macos
from .mem_packing import resident_mb
from .vm_state import VMInfo, VMNotFound, clusters_of_vms

# How often a launch waiting for host memory looks again.
_MEMORY_POLL_SECONDS = 5


@dataclass(frozen=True)
class _Shortfall:
    message: str
    # Whether stopping the running VMs would make room at all.
    fits_when_idle: bool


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
        if qemu_run.is_running(other):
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
    return qemu_scope._guest_cgroup(vm) or mem_pool.cgroup_of(os.getpid())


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
        (
            vm.name,
            host_memory.charged_mb(working_mb(vm), vm.unmerged_ram, overcommit),
        )
        for vm in _memory_vms(skip)
    ] + host_memory.podman_machine_memory()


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
    live = host_memory.live_memory(vm)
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
    overcommit = host_memory._memory_overcommit()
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
    room = available - int(untouched) - host_memory._HOST_MEM_RESERVE_FLOOR_MB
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
    resumed: bool | Sequence[bool] = False,
) -> tuple[bool, int, int, LiveMemory] | None:
    """Whether guests of *mems* MiB fit the host's live numbers now,
    with what they must find room for, the room and those numbers; None
    when the host cannot say.  Measured packing admits whatever the
    reserved count would, unless memory pressure stops everything.
    Under pooled packing *owner* (the new guests' owner id) says
    whether a suite queue may evict them (mem_watch.evictable); on
    macOS guests none may are held to the reserved count's live check
    (macos_fixed).  *vm*
    is the new guest, for its cgroup (host_memory.live_memory)."""
    packing = mem_packing.settings()
    if packing is not None and packing.pooled:
        live = host_memory.live_memory(vm)
        if live is None:
            return None
        if macos_fixed(packing, owner, skip):
            need = sum(mems)
            headroom = _reserved_room(live, skip, len(mems), fixed=True)
            fits = need <= headroom and live.pressure != REFUSING_PRESSURE
            return fits, need, headroom, live
        pool, live = pooled_room(
            mems, unmerged, skip, packing, live, kind, owner, reclaim, resumed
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
    reserve = host_memory._memory_reserve(
        host_memory._read_meminfo_mb("MemTotal"), pooled=False
    )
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
    resumed: bool | Sequence[bool] = False,
) -> tuple[mem_pool.Room, LiveMemory]:
    """The pooled count (mem_pool) for new guests of *mems* MiB owned by
    *owner* (*skip* names the new guest), with guest reclaim when
    *reclaim*, *resumed* from a saved boot or not, with the live numbers;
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
        host_memory._memory_reserve(
            host_memory._read_meminfo_mb("MemTotal"), pooled=True
        ),
        guests,
        tenants,
        [
            mem_pool.New(m, kind, u and not counts, evict, r)
            for m, u, r in zip(
                mems, _each(unmerged, mems), _each(resumed, mems), strict=True
            )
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
    total = host_memory._read_meminfo_mb("MemTotal")
    return room.with_ceiling(
        total - host_memory._memory_reserve(total, pooled=False)
    )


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
        pss = (
            mem_packing.recent_pss_mb(o.pid)
            if o.fork_mb or o.cluster_fork
            else None
        )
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
                mem_pool.resumed(o.pid) if o.pid else o.resumes,
                o.owner_id or "",
                reclaim=guest_reclaim.booted_with(o.pid)
                if o.pid
                else guest_reclaim.expected(o),
                memory=forecast.memory if forecast else None,
                cpu=forecast.cpu if forecast else None,
                forked=bool(o.fork_mb or (forecast and forecast.forked)),
                cgroup=_cgroup_of(o),
                cluster=clusters.get(o.name, ""),
                swapped=mem_pool.swapped_mb(o.pid, counters),
            )
        )
    qemus = mem_pool.qemu_pids()
    tenants = mem_pool.foreign_qemus(
        pids, packing.foreign, qemus, starting
    ) + mem_pool.builds(packing.build_mb)
    tenants += host_memory.podman_tenants(packing.foreign)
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
    live = host_memory.live_memory()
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
    nodes = launch_hold.reserved(nodes=True)
    out = {vm.name: "(being created)" for vm in nodes}
    return out | clusters_of_vms()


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
    resumed = [v.resumes for v in (vm, *others)]
    asked = [v.mem for v in (vm, *others)]
    verdict = live_admits(
        mems,
        unmerged,
        skip=vm.name,
        kind=kind,
        owner=vm.owner_id,
        reclaim=reclaim,
        vm=vm,
        resumed=resumed,
    )
    if verdict is None:
        return None
    fits, need, headroom, live = verdict
    if fits:
        return None
    lines = [f"not enough free host memory to start {_named(vm, others)} now"]
    if live.pressure:
        lines.append(f"  memory pressure: {live.describe_pressure()}")
    lines.append(_requested(vm, others, asked))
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
            resumed=resumed,
        )
        lines += pool.describe()
    elif need != sum(asked):
        lines.append(
            f"  expected:     {need} MiB at its peak ([memory] packing = "
            "measured)"
        )
    less = (
        "may yet grow into and the reserve"
        if packing is not None and not fixed
        else f"may yet fault in and {host_memory._HOST_MEM_RESERVE_FLOOR_MB} MiB"
    )
    lines += [
        f"  available:    "
        f"{(live.compressible_mb if fixed else 0) or live.available_mb} MiB",
        *(limit.describe() for limit in live.limits),
        f"  room:         {max(0, headroom)} MiB, less what running VMs {less}",
        "",
    ]
    budget = host_memory.memory_budget(qemu_scope._guest_cgroup(vm))
    if budget is not None and (fixed or packing is None or not packing.pooled):
        # With nothing else on the host.
        most = budget.total_mb - host_memory._HOST_MEM_RESERVE_FLOOR_MB
        if need > most:
            lines.append(
                f"this host never has more than {most} MiB for VMs; try a "
                f"smaller --mem{' or fewer nodes' if others else ''}"
            )
            return _Shortfall("\n".join(lines), False)
    lines.append(
        "running VMs and other programs hold this memory; close "
        "programs, stop VMs, or --wait SECONDS"
    )
    # Other programs may let go of it, so waiting can help.
    return _Shortfall("\n".join(lines), True)


def macos_fixed(
    packing: mem_packing.Packing, owner: str | None, name: str = ""
) -> bool:
    """Whether a new guest is one the reserved count still decides on
    although packing is pooled: on macOS, any that no suite queue may
    evict.

    Nothing can make room once such guests are in, and a build may start
    the podman machine later (host_memory.podman_machine_memory).  macOS
    has no cgroup to hold a build to, nor KSM to shrink an ordinary
    guest."""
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
    ] + host_memory.podman_machine_memory()
    reserve = host_memory._memory_reserve(budget.total_mb, pooled=False)
    return int(
        (budget.total_mb - reserve) * host_memory._memory_overcommit()
    ), counted


def _fixed_shortfall(
    vm: VMInfo, budget: MemoryBudget, others: Sequence[VMInfo]
) -> _Shortfall | None:
    """Why ``vm`` does not fit fixed_count's limit, if it is held to it."""
    if budget.packing is None or not macos_fixed(
        budget.packing, vm.owner_id, vm.name
    ):
        return None
    limit, counted = fixed_count(budget, vm.name)
    mems = [v.mem for v in (vm, *others)]
    need = sum(mems)
    used = sum(mb for _, mb in counted)
    if used + need <= limit:
        return None
    lines = [
        f"not enough host memory to start {_named(vm, others)}",
        _requested(vm, others, mems),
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


def _named(vm: VMInfo, others: Sequence[VMInfo]) -> str:
    """The VMs that start together, as a message names them."""
    return f"VM '{vm.name}'" + (f" and {len(others)} more" if others else "")


def _requested(vm: VMInfo, others: Sequence[VMInfo], mems: list[int]) -> str:
    """The memory they ask for, and each one's when there are several."""
    line = f"  requested:    {sum(mems)} MiB"
    if others:
        each = zip((vm, *others), mems, strict=True)
        line += f" ({', '.join(f'{v.name} {mb}' for v, mb in each)})"
    return line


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
    VMs together commit that multiple of the budget; each single VM must
    still fit the budget itself.
    """
    sizes = [v.fork_mb or v.mem for v in (vm, *others)]
    largest_mb = max(sizes)
    budget = host_memory.memory_budget(qemu_scope._guest_cgroup(vm))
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
        host_memory.charged_mb(v.fork_mb or v.mem, v.unmerged_ram, overcommit)
        for v in (vm, *others)
    )
    if largest_mb <= budget_mb and committed_mb + charged <= limit_mb:
        return _fixed_shortfall(vm, budget, others) or _live_shortfall(
            vm, *others, kind=kind
        )

    shortfall_mb = max(
        committed_mb + charged - limit_mb, largest_mb - budget_mb
    )
    # Stopping VMs does not shrink the podman machine's count.
    machines = [m for n, m in running if n.startswith(PODMAN_LABEL)]
    podman_mb = sum(machines)
    vm_count = len(running) - len(machines)
    lines = [
        f"not enough host memory to start {_named(vm, others)}",
        _requested(vm, others, sizes),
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
            + ("fewer nodes, " if others else "")
            + "or free host memory."
        )
    from . import host_ksm

    hint = host_ksm.shortfall_hint(overcommit)
    if hint:
        lines.append("")
        lines.extend(hint)
    return _Shortfall(
        "\n".join(lines),
        largest_mb <= budget_mb and podman_mb + charged <= limit_mb,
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
    lines = [f"not enough host CPU to start {_named(vm, others)} now"]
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
    lines = [f"not enough host CPU to start {_named(vm, others)} now"]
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
def keep_room(vms: Sequence[VMInfo]) -> Iterator[set[str]]:
    """Hold the room of the running ones of *vms* while they are stopped
    and started again; yields their names, for launch_qemu's *kept*.

    Without it a start waiting for room takes a stopped VM's, and a host
    that has since filled up refuses to have the VM back.
    """
    with contextlib.ExitStack() as holds:
        with launch_hold._launch_lock():
            kept = {
                vm.name
                for vm in vms
                if not vm.backend and qemu_run.is_running(vm)
            }
            try:
                holds.enter_context(launch_hold.hold(sorted(kept)))
            except launch_hold.Starting as exc:
                qemu_run.die(str(exc))
        yield kept


def _read_working_sets() -> None:
    """Read what every fork holds, and find the host's QEMUs, before the
    launch lock is taken, for the memory check under it."""
    for vm in _running_vms():
        if vm.fork_mb or vm.cluster_fork:
            mem_packing.recent_pss_mb(vm.pid)
    packing = mem_packing.settings()
    if packing is not None and packing.pooled:
        mem_pool.qemu_pids()


def _cpu_loads(vms: Sequence[VMInfo]) -> dict[int, float]:
    """Each CPU's load, where the placement of *vms* needs it."""
    if any(vcpu_pin.wanted(vm, note=False) for vm in vms):
        return vcpu_pin.cpu_busy()
    if any(l3_bind.wanted(vm, note=False) for vm in vms):
        return vcpu_pin.cpu_busy(l3_bind.LOAD_INTERVAL)
    return {}


@contextmanager
def room_for(
    vms: Sequence[VMInfo],
    wait_seconds: int = 0,
    *,
    kind: str = mem_pool.NODE,
    restart: bool = False,
) -> Iterator[None]:
    """Reserve room for all of *vms* that do not run, or none, waiting up
    to *wait_seconds* for it.  They are then started one at a time, by
    other ltvms too, without a check.  They are a cluster's nodes, or with
    *kind* "" what the first one is.  *restart*: also those that run, and
    are to be stopped and started again."""
    # A fork's whole RAM: a cold start shares none of its template's.
    vms = [
        replace(vm, fork_mb=0)
        for vm in vms
        if not vm.backend and (restart or not qemu_run.is_running(vm))
    ]
    if not vms:
        yield
        return
    kind = kind or _kind(vms[0])
    single = kind == mem_pool.SINGLE
    with contextlib.ExitStack() as holds:
        _admit(
            vms,
            lambda loads: holds.enter_context(
                launch_hold.reserve(vms, single=single)
            ),
            wait_seconds=wait_seconds,
            admitted=lambda: reserved(vms),
            kind=kind,
        )
        yield


def reserved(vms: Sequence[VMInfo]) -> bool:
    """Whether the room of all of *vms* is reserved."""
    room = {v.name: v for v in launch_hold.reserved()}
    return all(
        v.name in room
        and room[v.name].mem >= (v.fork_mb or v.mem)
        and room[v.name].vcpus >= v.vcpus
        and (v.resumes or not room[v.name].resumes)
        for v in vms
    )


_T = TypeVar("_T")

# Room is held for the first in line up to this much, or a quarter of
# the host's memory when that is more (host_wait.HELD_SHARE).
HELD_MB = 8192


def _held_for(want: dict[str, Any]) -> bool:
    share = int(host_memory._read_meminfo_mb("MemTotal") * host_wait.HELD_SHARE)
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
    what = _named(vm, others)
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
                with launch_hold._launch_lock():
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
