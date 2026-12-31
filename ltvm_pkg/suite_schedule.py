"""Resource accounting and EASY backfill for one suite queue."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import (
    admission,
    disk_floor,
    disk_reserve,
    guest_reclaim,
    host_memory,
    mem_packing,
    mem_pool,
    resource_estimate,
    suite_plan,
    suite_shape,
)

DEFAULT_TARGET = 85.0
BRING_UP = {suite_shape.SINGLE: 110.0, suite_shape.CLUSTER: 65.0}
CLUSTER_CREATE_SECONDS = 16.0


@dataclass(frozen=True)
class Demand:
    kind: str
    mem: int
    cpu: float
    vcpus: int
    disk: dict[str, int] = field(default_factory=dict)
    spreads: tuple[float, ...] = ()
    disk_claims: dict[str, disk_floor.Remaining] = field(default_factory=dict)

    def disk_mean(self, path: str) -> float:
        claim = self.disk_claims.get(path)
        return self.disk.get(path, 0) + (claim.mean if claim else 0)


@dataclass(frozen=True)
class Host:
    mem: int
    cpu: float
    vcpus: int | float
    disk: dict[str, int]
    caps: dict[str, int]
    packing: mem_packing.Packing | None = None
    pool: mem_pool.Room | None = None
    reclaim: bool = False
    overcommit: float = 1.0
    disk_paths: dict[Path, str] = field(default_factory=dict)
    disk_k: float = mem_packing.DEFAULT_K
    held: dict[str, int] = field(default_factory=dict)

    def demand(
        self,
        kind: str,
        nodes: int,
        mem: int,
        vcpus: int,
        unmerged: bool,
        machine: disk_reserve.Machine | None,
        forecast: dict[str, resource_estimate.Estimate] | None = None,
        *,
        pool_unmerged: bool = False,
    ) -> Demand:
        forecast = forecast or {}
        node = mem_pool.NODE if kind == suite_shape.CLUSTER else mem_pool.SINGLE
        cpu = forecast.get(resource_estimate.CPU)
        cores = (
            min(cpu.mean, vcpus) if cpu else nodes * mem_pool.CPU_PRIORS[node]
        )
        spreads: tuple[float, ...] = ()
        if self.pool is not None and (not unmerged or pool_unmerged):
            ksm = self.pool.ksm
            label = mem_pool.label(node, mem_pool.reclaims(ksm, self.reclaim))
            memory = forecast.get(resource_estimate.MEMORY)
            if memory is not None:
                memory = resource_estimate.Estimate(
                    memory.mean / nodes,
                    memory.spread / math.sqrt(nodes),
                    memory.peak / nodes,
                )
            estimate = mem_pool.guest_estimate(
                mem,
                node,
                ksm,
                self.reclaim,
                history=memory,
                share=self.pool.shares.get(label),
            )
            charge = nodes * math.ceil(estimate.mean)
            spreads = (estimate.spread,) * nodes
        else:
            charge = nodes * host_memory.charged_mb(
                mem, unmerged, self.overcommit
            )
        disk: dict[str, int] = {}
        pooled: dict[str, disk_floor.Remaining] = {}
        if machine is not None:
            claims: list[disk_floor.DiskClaim] = []
            for folder, size in machine.new(claims):
                if (path := self.disk_paths.get(folder)) is not None:
                    disk[path] = disk.get(path, 0) + size
            for claim in claims:
                if (path := self.disk_paths.get(claim.path)) is not None:
                    pooled.setdefault(path, disk_floor.Remaining()).add(
                        claim.estimate, claim.capacity, 0
                    )
        return Demand(kind, charge, cores, vcpus, disk, spreads, pooled)

    def fits(self, demands: Iterable[Demand]) -> bool:
        return not self.lacks(demands)

    def lacks(self, demands: Iterable[Demand]) -> dict[str, str]:
        """What the host is short of for *demands*: a reason (as in
        queue_base.WAIT_LABELS, or "limit") and its numbers."""
        items = list(demands)
        out: dict[str, str] = {}
        kinds = Counter(d.kind for d in items)
        for kind, n in self.caps.items():
            if kinds[kind] > n:
                out["limit"] = f"{kinds[kind]} {kind} machines, limit {n}"
        mem = sum(d.mem for d in items)
        if self.pool is not None and self.packing is not None:
            mem += mem_pool.margin(
                (spread for d in items for spread in d.spreads), self.packing
            )
        if mem > self.mem:
            out["memory"] = f"{mem} MiB wanted, {self.mem} for this queue"
        cpu = sum(d.cpu for d in items)
        vcpus = sum(d.vcpus for d in items)
        if cpu > self.cpu:
            out["cpu"] = f"{cpu:.1f} CPUs wanted, {self.cpu:.1f} for this queue"
        elif vcpus > self.vcpus:
            out["cpu"] = f"{vcpus} vCPUs wanted, {self.vcpus} for this queue"
        for path, room in self.disk.items():
            grow = sum(
                d.disk.get(path, 0) for d in items
            ) + disk_floor.pooled_growth(
                (d.disk_claims[path] for d in items if path in d.disk_claims),
                self.disk_k,
            )
            if grow > room:
                out["disk"] = (
                    f"{disk_floor.fmt(grow)} wanted on {path}, "
                    f"{disk_floor.fmt(room)} for this queue after the floor "
                    f"and other machines' growth"
                )
        return out


def host(
    target: float, owner: str | None, disk: dict[str, int], caps: dict[str, int]
) -> Host:
    """Queue room after external users, before charging this queue's work."""
    cpus = mem_packing.host_cpus()
    budget = host_memory.guest_memory_budget()
    packing = budget.packing if budget is not None else None
    live = host_memory.live_memory()
    overcommit = budget.overcommit if budget is not None else 1.0
    pool = None
    held: dict[str, int] = {}
    vcpus = math.inf
    busy = mem_packing.cpu_busy(window=0.2)
    target_cpus = cpus * (packing.cpu_target if packing else 1.0)
    reclaim = False
    running = admission._running_vms()
    own_names = {v.name for v in running if owner and v.owner_id == owner}
    other_vcpus = sum(v.vcpus for v in running if v.name not in own_names)
    if packing is not None:
        vcpus = max(0, int(cpus * packing.vcpu_ratio) - other_vcpus)
    if packing is not None and packing.pooled and live is not None:
        reclaim = guest_reclaim.site_default()
        guests, tenants, ksm = admission.pooled_inputs(packing)
        mine = [g for g in guests if owner and g.owner == owner]
        held = {g.name: g.held for g in mine}
        others = [g for g in guests if not owner or g.owner != owner]
        pool = admission.pooled_ceiling(
            mem_pool.plan(
                live.available_mb + sum(g.held for g in mine),
                host_memory.watch_reserve(
                    host_memory._read_meminfo_mb("MemTotal")
                ),
                others,
                tenants,
                [],
                packing,
                ksm,
                reclaim,
                limits=tuple(
                    replace(
                        x,
                        room_mb=x.room_mb
                        + sum(g.held for g in mine if x.holds(g.cgroup)),
                    )
                    for x in live.limits
                ),
                shares=mem_pool.expected_shares(guests, ksm, reclaim),
            )
        )
        mem = (
            min(pool.room, budget.budget_mb)
            if budget is not None
            else pool.room
        )
        own_cpu = sum(
            g.cpu.mean if g.cpu is not None else mem_pool.CPU_PRIORS[g.kind]
            for g in mine
        )
        overcommit = 1.0
    else:
        charged = admission.running_vm_memory(overcommit=overcommit)
        mem = (budget.limit_mb if budget else 0) - sum(
            mb for name, mb in charged if name not in own_names
        )
        own_cpu = len(own_names) * mem_pool.CPU_PRIORS[mem_pool.SINGLE]
    external_cpu = max(0.0, busy * cpus - own_cpu) if busy is not None else 0
    return Host(
        int(max(0, mem) * target / 100),
        max(0.0, target_cpus - external_cpu) * target / 100,
        vcpus,
        disk,
        caps,
        packing,
        pool,
        reclaim,
        overcommit,
        held=held,
    )


@dataclass
class Job:
    entry: dict[str, Any]
    shape: str
    demand: Demand
    setup: float
    reuse_setup: float = 0.0
    mount_key: tuple[Any, ...] = ()
    reusable: bool = True

    @property
    def estimate(self) -> float:
        return float(self.entry["est"]) + self.setup

    @property
    def reserve(self) -> float:
        return self.estimate + float(self.entry.get("spread", 0))


@dataclass(frozen=True)
class Allocation:
    demand: Demand
    until: float


def choose(
    pending: list[Job],
    active: list[Allocation],
    host: Host,
    *,
    reusable: set[int] | None = None,
) -> Job | None:
    """LPT with one EASY reservation when the head is a cluster.

    At each running job's projected completion test whether the whole
    cluster fits. Backfill may overlap that time if both fit then.
    Active allocations are never assumed to have ended for immediate fit.
    One with no end (until is infinite) holds its room and its place under
    the cap, but nothing waits for it.
    """
    if not pending:
        return None
    ordered = sorted(pending, key=lambda j: -float(j.entry["est"]))
    head = ordered[0]
    current = [a.demand for a in active]
    if host.fits([*current, head.demand]):
        if reusable and id(head.entry) not in reusable:
            return next(
                (
                    j
                    for j in ordered[1:]
                    if id(j.entry) in reusable
                    and host.fits([*current, head.demand, j.demand])
                ),
                head,
            )
        return head
    ends = sorted({a.until for a in active if a.until < math.inf})
    if not ends:
        # A shape can exceed a soft target. Try it alone through admission.
        up = Counter(d.kind for d in current)
        return next(
            (
                j
                for j in ordered
                if up[j.demand.kind] < host.caps.get(j.demand.kind, math.inf)
            ),
            None,
        )
    if head.demand.kind == suite_shape.SINGLE:
        return next(
            (j for j in ordered[1:] if host.fits([*current, j.demand])), None
        )
    for end in ends:
        reserved = [head.demand, *(a.demand for a in active if a.until > end)]
        if host.fits(reserved):
            return next(
                (
                    j
                    for j in ordered[1:]
                    if host.fits([*current, j.demand])
                    and (j.reserve <= end or host.fits([*reserved, j.demand]))
                ),
                None,
            )
    return None


def project(jobs: list[Job], capacity: Host, stagger: float) -> dict[str, Any]:
    """Replay admission at start/completion events, with same-shape reuse."""
    time = next_create = next_cluster = 0.0
    waiting = list(jobs)
    active: list[tuple[float, Job]] = []
    idle: list[Job] = []
    timeline: list[dict[str, Any]] = []
    while waiting or active:
        idle.extend(j for end, j in active if end <= time and j.reusable)
        active = [(end, j) for end, j in active if end > time]
        while waiting:
            reusable = {}
            choices = []
            for j in waiting:
                same = [i for i, x in enumerate(idle) if x.shape == j.shape]
                if j.entry.get("fresh") or not j.reusable or not same:
                    choices.append(j)
                    continue
                mounted = next(
                    (
                        i
                        for i in same
                        if j.mount_key and idle[i].mount_key == j.mount_key
                    ),
                    None,
                )
                reuse = j.reuse_setup
                if mounted is not None:
                    reuse -= (
                        suite_plan.MOUNT_JOB_SECONDS
                        - suite_plan.KEPT_MOUNT_JOB_SECONDS
                    )
                reusable[id(j.entry)] = (
                    mounted if mounted is not None else same[0]
                )
                choices.append(replace(j, setup=reuse))
            chosen = choose(
                choices,
                [Allocation(j.demand, end - time) for end, j in active],
                capacity,
                reusable=set(reusable),
            )
            if chosen is None:
                break
            j = next(j for j in waiting if j.entry is chosen.entry)
            waiting.remove(j)
            start = time
            reused = reusable.get(id(j.entry))
            if reused is not None:
                idle.pop(reused)
            else:
                start = max(time, next_create)
                next_create = start + stagger
                if j.demand.kind == suite_shape.CLUSTER:
                    start = max(start, next_cluster)
                    next_cluster = start + CLUSTER_CREATE_SECONDS
            active.append((start + max(1.0, chosen.estimate), j))
            wanted = {
                j.shape
                for j in waiting
                if j.reusable and not j.entry.get("fresh")
            }
            idle = [j for j in idle if j.shape in wanted]
            running = [j.demand for _, j in active]
            while idle and not capacity.fits(
                [*running, *(j.demand for j in idle)]
            ):
                idle.pop()
        reusable_shapes = {
            j.shape for j in waiting if j.reusable and not j.entry.get("fresh")
        }
        idle = [j for j in idle if j.shape in reusable_shapes]
        shapes = dict(
            sorted(
                Counter(
                    [*(j.shape for _, j in active), *(j.shape for j in idle)]
                ).items()
            )
        )
        if not timeline or shapes != timeline[-1]["shapes"]:
            timeline.append({"at_s": round(time), "shapes": shapes})
        if not active:
            break
        time = min(end for end, _ in active)
    return {"finish_s": round(time), "timeline": timeline}
