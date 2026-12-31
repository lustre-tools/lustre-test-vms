"""``ltvm host capacity``: what this host would admit now, for a
scheduler above ltvm that decides which patch runs where.

It reads the host the way pooled admission does (qemu_run.pooled_room,
mem_pool.plan) and reports, under stable JSON keys (version 1):

- ``memory``: MemTotal, MemAvailable, the reserve and margin admission
  holds back, what everything running is expected to grow, and what
  each class of guest and tenant holds now and is
  counted at (``evictable``: running suite queues' guests; ``fixed``:
  every other ltvm guest; ``builds``; ``other_qemus``), the room free
  to admit, and ``admittable_mb``, that room plus what the guests and
  tenants are counted at;
- ``ksm``: whether admission counts KSM as merging, and its counters;
- ``cpu``: CPUs, the busy share, packing_cpu_target and the room under
  it, CPU pressure, and the vCPU ceiling;
- ``admit_now``: how many more guests of ``--mem`` MiB and ``--vcpus``
  would be admitted now, as queue guests (evictable) and as ordinary
  VMs, single and as cluster nodes;
- ``queues``: each running suite queue's weight, entitled share
  (weight over the sum of weights), fair share now (weighted max-min,
  counting what the others leave unused), use, and what it holds, as
  fractions of ``queue_capacity`` (queue_share).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
from typing import Any

from . import (
    guest_reclaim,
    host_memory,
    mem_packing,
    mem_pool,
    queue_share,
)
from .vm_state import VMInfo

VERSION = 1
# Past this many, the count is reported as at least it.
MAX_COUNT = 4096


def _count(fits: Any) -> int:
    """The largest n in 0..MAX_COUNT with fits(n), fits monotone."""
    if not fits(1):
        return 0
    lo, hi = 1, 2
    while hi <= MAX_COUNT and fits(hi):
        lo, hi = hi, hi * 2
    hi = min(hi, MAX_COUNT + 1)
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if fits(mid):
            lo = mid
        else:
            hi = mid
    return lo


def admit_counts(
    room: mem_pool.Room,
    guests: list[mem_pool.Guest],
    tenants: list[mem_pool.Tenant],
    packing: mem_packing.Packing,
    mem: int,
    vcpus: int,
    cpus: int,
    busy: float | None,
    vcpus_used: int,
    reclaim: bool = False,
) -> dict[str, int]:
    """How many more guests of *mem* MiB and *vcpus* vCPUs pooled
    admission would take now, by kind and evictability: memory by
    mem_pool.plan, CPU for queue guests by the busy share and
    packing_cpu_target, and for every guest the vCPU ceiling.
    *reclaim* says they boot with guest reclaim."""
    ceiling = max(0, int(cpus * packing.vcpu_ratio) - vcpus_used)
    by_vcpu = ceiling // max(1, vcpus)
    out = {}
    for label, kind, evict in (
        ("queue_single", mem_pool.SINGLE, True),
        ("queue_node", mem_pool.NODE, True),
        ("single", mem_pool.SINGLE, False),
        ("node", mem_pool.NODE, False),
    ):

        def fits(n: int, kind: str = kind, evict: bool = evict) -> bool:
            r = mem_pool.plan(
                room.available,
                room.reserve,
                guests,
                tenants,
                [(mem, kind, False, evict)] * n,
                packing,
                room.ksm,
                reclaim,
                limits=room.limits,
            )
            if room.ceiling_room is not None:
                # What room.margin already took off, r.margin replaces.
                left = room.ceiling_room + room.margin - r.margin
                return r.fits and r.need <= left
            return r.fits

        n = min(_count(fits), by_vcpu)
        if evict and busy is not None:
            left = packing.cpu_target * cpus - busy * cpus
            n = min(n, max(0, math.floor(left / mem_pool.CPU_PRIORS[kind])))
        out[label] = n
    return out


def fixed_admits(
    packing: mem_packing.Packing, live: host_memory.LiveMemory, mem: int
) -> int | None:
    """How many guests of *mem* MiB that no queue may evict macOS takes
    now (qemu_run.macos_fixed); None where admit_counts says."""
    from . import qemu_run

    if not qemu_run.macos_fixed(packing, None):
        return None
    budget = host_memory.memory_budget()
    if budget is None:
        return None
    limit, counted = qemu_run.fixed_count(budget)
    left = min(
        limit - sum(mb for _, mb in counted),
        qemu_run._reserved_room(live, "", 1, fixed=True),
    )
    return max(0, left) // max(1, mem)


def report(mem: int = 1792, vcpus: int = 4) -> dict[str, Any]:
    """The capacity report; ``{"version", "packing", "error"}`` when
    the host's packing is not pooled or its memory cannot be read."""
    from . import qemu_run

    packing = mem_packing.settings()
    out: dict[str, Any] = {"version": VERSION}
    if packing is None or not packing.pooled:
        out["packing"] = packing.mode if packing else "reserved"
        out["error"] = "host capacity needs [memory] packing = pooled"
        return out
    out["packing"] = "pooled"
    live = host_memory.live_memory()
    if live is None:
        out["error"] = "cannot read the host's memory"
        return out
    busy = mem_packing.cpu_busy()
    queues = queue_share.running()
    psi = mem_packing.psi_some_avg10()
    if psi is not None and psi > packing.psi:
        live = dataclasses.replace(
            live, pressure=host_memory.REFUSING_PRESSURE, psi=psi
        )
    guests, tenants, ksm = qemu_run.pooled_inputs(packing)
    total = host_memory._read_meminfo_mb("MemTotal")
    pool = qemu_run.pooled_ceiling(
        mem_pool.plan(
            live.available_mb,
            host_memory._memory_reserve(total, pooled=True),
            guests,
            tenants,
            [],
            packing,
            ksm,
            limits=live.limits,
        )
    )
    ordinary = fixed_admits(packing, live, mem)
    cap, room_cpus = qemu_run.fill_queues(pool, queues, packing, busy)
    cpus = mem_packing.host_cpus()
    vcpus_used = sum(o.vcpus for o in qemu_run._running_vms())
    counters = mem_pool.ksm_counters()
    page = os.sysconf("SC_PAGE_SIZE")
    bd = pool.breakdown
    counted = sum(b["counted_mb"] for b in bd.values())
    out.update(
        {
            "memory": {
                "total_mb": total,
                "available_mb": pool.available,
                "reserve_mb": pool.reserve,
                "growth_mb": pool.growth,
                "margin_mb": pool.margin,
                "swing_mb": pool.swing,
                "swing_of": pool.swing_of or None,
                "evictable": bd["evictable"],
                "fixed": {
                    **bd["fixed"],
                    "settled": pool.settled,
                    "swapped_mb": sum(
                        g.swapped or 0 for g in guests if not g.evictable
                    ),
                },
                "builds": bd["build"],
                "other_qemus": bd["qemu"],
                "free_to_admit_mb": max(0, pool.room),
                "admittable_mb": max(0, pool.room) + counted,
                "pressure": live.pressure or None,
            },
            "ksm": {
                "merging": pool.ksm,
                "run": counters.get("run", 0),
                "pages_to_scan": counters.get("pages_to_scan", 0),
                "sleep_millisecs": counters.get("sleep_millisecs", 0),
                "saved_mb": (
                    counters.get("pages_sharing", 0)
                    + counters.get("ksm_zero_pages", 0)
                )
                * page
                >> 20,
                "shares": {k: round(v, 3) for k, v in pool.shares.items()},
            },
            "cpu": {
                "cpus": cpus,
                "busy": None if busy is None else round(busy, 3),
                "target": packing.cpu_target,
                "free_cpus": (
                    None if busy is None else round(max(0.0, room_cpus), 1)
                ),
                "pressure_some_avg10": mem_packing.cpu_psi_some_avg10(),
                "vcpus_running": vcpus_used,
                "vcpu_ceiling": int(cpus * packing.vcpu_ratio),
            },
            "admit_now": {
                "mem_mb": mem,
                "vcpus": vcpus,
                **admit_counts(
                    pool,
                    guests,
                    tenants,
                    packing,
                    mem,
                    vcpus,
                    cpus,
                    busy,
                    vcpus_used,
                    guest_reclaim.expected(VMInfo(name="ltvm-new", ip="")),
                ),
                **(
                    {}
                    if ordinary is None
                    else {"single": ordinary, "node": ordinary}
                ),
            },
            "queue_capacity": {
                "mem_mb": cap.mem_mb,
                "cpus": round(cap.cpus, 1),
            },
            "queues": queue_share.describe(cap, queues),
        }
    )
    return out


def print_report(r: dict[str, Any]) -> None:
    if r.get("error"):
        print(r["error"])
        return
    m, c, a = r["memory"], r["cpu"], r["admit_now"]
    print(
        f"memory: {m['available_mb']} MiB available of {m['total_mb']}; "
        f"{m['free_to_admit_mb']} MiB free to admit after a "
        f"{m['reserve_mb']} MiB reserve, {m['growth_mb']} MiB for what runs "
        f"to grow and {m['margin_mb']} MiB margin"
    )
    if m["swing_mb"]:
        print(
            f"  the margin has room for {m['swing_of']} to take "
            f"{m['swing_mb']} MiB more"
        )
    for label, key in (
        ("queue guests", "evictable"),
        ("other guests", "fixed"),
        ("builds", "builds"),
        ("other QEMUs", "other_qemus"),
    ):
        b = m[key]
        if b["count"]:
            settled = f" ({b['settled']} settled)" if "settled" in b else ""
            swapped = (
                f" and {b['swapped_mb']} MiB in swap"
                if b.get("swapped_mb")
                else ""
            )
            print(
                f"  {label}: {b['count']}{settled}, hold {b['held_mb']} MiB"
                f"{swapped}, counted at {b['counted_mb']} MiB"
            )
    print(f"KSM: {'merging' if r['ksm']['merging'] else 'not merging'}")
    busy = "unknown" if c["busy"] is None else f"{c['busy']:.0%} busy"
    print(
        f"CPU: {c['cpus']} CPUs, {busy}, target {c['target']:g}; "
        f"{c['vcpus_running']} vCPUs running of a {c['vcpu_ceiling']} ceiling"
    )
    print(
        f"admit now, {a['mem_mb']} MiB and {a['vcpus']} vCPUs each: "
        f"{a['queue_single']} queue VMs or {a['queue_node']} queue cluster "
        f"nodes; {a['single']} ordinary VMs or {a['node']} nodes"
    )
    qs = r["queues"]
    if not qs:
        print("queues: none running")
        return
    cap = r["queue_capacity"]
    print(f"queues: sharing {cap['mem_mb']} MiB and {cap['cpus']:g} CPUs")
    for q in qs:
        print(
            f"  {q.get('queue_dir') or q['owner']}: weight {q['weight']:g}, "
            f"share {q['share']:.0%}, fair share now {q['fair_share']:.0%}, "
            f"using {q['use']:.0%} ({q['guests']} guests, {q['mem_mb']} MiB)"
            + (", waiting for room" if q["waiting"] else "")
        )


def cmd_host_capacity(args: argparse.Namespace) -> int:
    r = report(mem=args.mem, vcpus=args.vcpus)
    if args.json:
        print(json.dumps(r, indent=2))
    else:
        print_report(r)
    return 0 if not r.get("error") else 1
