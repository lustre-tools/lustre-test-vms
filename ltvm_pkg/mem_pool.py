"""``[memory] packing = pooled``, the default: admit guests
against the host's total.

``measured`` packing (mem_packing) leaves room for every guest's own
peak, as if all of them peaked at once.  They do not: a test guest's
hold wanders around its mean, and the sum of many independent guests
wanders by the square root of their count, not by the count.  So pooled
packing admits a guest while

    available - reserve
        >= growth of everything running        (to its expected hold)
         + the new guests' expected hold
         + k * sqrt(sum of the evictable guests' variances, new ones too)
         + RISE_MB_S * react * sqrt(evictable guests)

and leaves the rare excursion past that to the suite queue's watcher
(mem_watch), which pauses and then evicts the queue's own guests.  Only
guests the watcher may evict can lean on it, so guests are counted by
whether they can be evicted (mem_watch.evictable):

- An evictable guest (made by a suite queue whose watcher is running,
  and whose job has not reached ``packing_evictions``) is expected to
  hold its kind's mean share of ``-m``, or what it holds now when that
  is more, with its kind's variance in the shared margin.  The mean is
  the prior below, or the mean share the evictable guests that have run
  five minutes hold now when that is higher: the prior is a floor, so
  a host where KSM merges less than it did where the priors were
  measured packs looser, not tighter.
- Every other guest (``ltvm create``, ``ltvm cluster create``, a
  ``suite run`` cluster, another session's guests, a queue guest whose
  queue has stopped watching or whose file cannot be read) may hold
  someone's work and nobody evicts it, so it is counted alone at its
  worst case: the most of its ``-m`` a test guest was seen to hold
  (PEAKS) while KSM merges, all of its ``-m`` when KSM does not.  A
  running one may instead be counted at ``packing_others`` of its
  ``-m`` when that is set (0 counts it at what it holds now).  A new
  one always counts at its worst case.  ``[memory] overcommit`` divides
  that worst case, as it stretches the reserved count's budget, down to
  no less than an evictable guest's share (fixed_share).  Either way it
  adds nothing to the margin.  With KSM merging this is safer than measured mode's
  ``packing_hold`` (0.5 of ``-m``); without, it equals the reserved
  count's full ``-m``.
- A guest whose RAM KSM cannot merge (--no-ksm, shared memory) is
  expected to hold all of it.
- A QEMU ltvm did not start (libvirt) may still grow into
  ``packing_foreign`` of the ``-m`` it has not touched: on Sookie two
  libvirt guests grew to 57 GB one night.
- A build container (a podman container with a compiler or make in it)
  is counted at ``packing_build_mb``, or at what it holds plus a
  quarter once that is more, and never over its ``memory.max``: that
  limit is a peak for every job at once, 47 GB for a -j80 kernel build
  that held 3.5 GB.  Page cache is not held, since MemAvailable counts
  it as available.  A queue's watcher freezes or kills only the
  containers its own deploys started.  What every process holds now is
  already out of MemAvailable.

On 100 GB of room, a host with only ordinary guests admits 46 of
2.5 GB with KSM merging and 40 without, where the reserved count admits
40.  The reserve is held back from MemAvailable:
25% of MemTotal, at most 4 GiB unless ``[memory] reserve`` says
(qemu_run._memory_reserve).

KSM merging (ksm_merging) means ``run`` is 1 and either the pages KSM
saves (``pages_sharing`` plus ``ksm_zero_pages``) are at least
KSM_SAVES of the QEMUs' resident memory, or a full scan of that memory
(of the host's, with no guests yet) takes at most
``host_ksm.SLOW_SCAN_S``, by the same estimate ``ltvm doctor`` uses.
Otherwise the no-KSM priors and worst case apply.

The priors come from samples of each guest's memory while its tests
ran, rocky9 guests at 4 vCPUs running the single-VM review suites on
Sookie (lustre_design_docs plans/ltvm-test-time/scripts/ksm_compare.py
and pack_priors.py, data/sookie-ksm-1214/ and data/sookie-dense-1214/):

    KSM merging:  single VM 0.46 of -m (sd 0.13), the 2 GiB guests' PSS
                  (0.43 at 2.5 GiB); cluster node 0.44 (sd 0.10), not
                  measured: Sookie's nodes held the same RSS share as
                  its single VMs without merging (0.61 and 0.62), so a
                  node is scaled from that by the PSS/RSS ratio KSM
                  gave the 2 GiB single VMs (0.72), and its sd by
                  theirs (0.125 with KSM over 0.108 without)
    no KSM:       single VM 0.65 to 0.75 (sd 0.06 to 0.09); nodes not
                  measured, taken as the same

A guest booted with guest reclaim's arguments (init_on_free=1 and
page_reporting_order=3, guest_reclaim.py) gives back most of its free
memory, and with KSM merging takes RECLAIM_PRIORS: 2 GiB guests on
Sookie held 0.27 of -m (sd 0.07) as single VMs and 0.22 (sd 0.06) as
cluster nodes (data/sookie-reclaim-1214/, reclaim_compare.py).  Its
worst case stays at PEAKS: over their whole lives those guests peaked
at 0.77 single and 0.79 node, both while booting, and a crashing one
reached 0.98 while kdump wrote out its memory, so nothing supports a
lower figure.

The most any guest held with KSM: 0.86 single (2.5 GiB) and 0.79
for a node (its RSS without merging, which KSM can only lower).
Without KSM a guest held up to 0.82 (0.91 for one 4 GB guest on
Sookie), so a guest nobody may evict counts at all of its ``-m``.  Run
locally with KSM, sanity, sanityn and recovery-small alone held 0.29
(single) and 0.23 (node): the review mix holds more.

Sookie's review-mix run (about 40 guests, RSS every 5 s) put the busy
guests' summed hold up to 2.95 of those (independent) standard
deviations above its expectation, so k is 3.  The summed hold rose at
most about 45 MB/s times the square root of the guests (285 MB/s p99
with 40 guests there, 80 to 170 MB/s with 7 here); RISE_MB_S times
``packing_react`` seconds of it is what grows before the watcher acts.
Per suite priors were not worth it: on Sookie the suites' mean RSS
shares spread from 0.4 to 0.78, the high end the shapes with more
disks, and the observed mean above covers a mix that holds more.

Those shares are of 2 GiB guests' ``-m`` (PRIOR_MEM).  A smaller guest
holds about what a 2 GiB one does, not less in proportion: sanity 0a
to 103a on ldiskfs held a mean 725 MiB of PSS at 1536 MiB and 758 at
2048 (Sookie, 2026-12-20).  So a guest under PRIOR_MEM is expected to
hold its share of PRIOR_MEM, up to its own ``-m`` (expected_share), and
the observed mean is taken over the same basis.
"""

from __future__ import annotations

import math
import os
import re
import statistics
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import host_ksm, mac_host, resource_estimate
from .host_setup import is_macos
from .mem_packing import Packing

SINGLE = "single"
NODE = "node"

# (KSM merging?, kind) -> (mean, sd) share of -m held while tests run.
PRIORS: dict[tuple[bool, str], tuple[float, float]] = {
    (True, SINGLE): (0.46, 0.13),
    (True, NODE): (0.44, 0.10),
    (False, SINGLE): (0.72, 0.09),
    (False, NODE): (0.72, 0.09),
}
# The same, with KSM merging, for a guest booted with guest reclaim's
# arguments (guest_reclaim.active): it gives back most of its free memory.
RECLAIM_PRIORS: dict[str, tuple[float, float]] = {
    SINGLE: (0.27, 0.07),
    NODE: (0.22, 0.06),
}
# The same on macOS, where nothing is merged but ltvm's own QEMU gives
# back what the guest frees: rocky9 guests of the review suites on a
# 24 GiB M5, eight or nine at once, forks and ordinary VMs, by
# footprint(1) every 2 s (2026-12-23).  Cluster servers held 0.35 of
# PRIOR_MEM, clients 0.17 to 0.25.
MAC_PRIORS: dict[str, tuple[float, float]] = {
    SINGLE: (0.46, 0.15),
    NODE: (0.26, 0.09),
}
# The most of its -m a guest was seen to hold while its tests ran with
# KSM merging: what a guest nobody may evict is counted at.  Without
# KSM merging such a guest is counted at all of its -m (worst_share).
PEAKS: dict[str, float] = {SINGLE: 0.86, NODE: 0.79}
# Host CPUs a guest's QEMU burns while its tests run, all vCPUs and
# QEMU's own threads: Sookie's dense ldiskfs run, 4 vCPU guests, mean
# over 5 s samples (sd about equal to the mean; in setup 1.46 and
# 0.98).  Their run-queue wait was 2 to 3% of their run time.
CPU_PRIORS: dict[str, float] = {SINGLE: 0.72, NODE: 0.62}
RISE_MB_S = 45.0
# The -m the priors were measured at; a smaller guest is expected to
# hold as much as one of this size (expected_share).
PRIOR_MEM = 2048
# A queue guest counts toward the observed mean once it has run this
# long: boot and deploy hold less than tests do.
SETTLED_S = 300
# KSM counts as merging (ksm_merging) when it runs and either saves at
# least this share of the QEMUs' resident memory or scans fast enough
# to keep up (host_ksm.scan_estimate within host_ksm.SLOW_SCAN_S, as
# ltvm doctor reports it).  Sookie on 2026-12-14 ran KSM at 500 pages a
# second, saving 2% of 40 GB of guests: neither.
KSM_SAVES = 0.15

PROC = Path("/proc")
CGROUP = Path("/sys/fs/cgroup")
_BUILD_COMMS = frozenset(
    {"make", "gmake", "cc1", "cc1plus", "gcc", "ld", "ld.bfd", "rpmbuild"}
)
# What a QEMU uses beside its guest's RAM, its page tables included, taken
# off a cgroup's room; the host's reserve covers it there.  A guest of
# 2 GiB had 40 MiB resident outside its RAM.
QEMU_EXTRA_MB = 64

_CONTAINER = re.compile(r"^libpod-([0-9a-f]{12,64})\.scope$")


@dataclass(frozen=True)
class Guest:
    """An ltvm guest on the host."""

    name: str
    mem: int  # -m, MiB
    held: int  # what it holds now, MiB
    kind: str = SINGLE
    # A suite queue's watcher may evict it (mem_watch.evictable).
    evictable: bool = False
    unmerged: bool = False
    age: float = 0.0  # seconds since QEMU started
    owner: str = ""  # its owner id (a suite queue's: suite-queue:<dir>)
    # Booted with guest reclaim's arguments (guest_reclaim.booted_with).
    reclaim: bool = False
    memory: resource_estimate.Estimate | None = None
    cpu: resource_estimate.Estimate | None = None
    forked: bool = False
    cgroup: str = ""  # its QEMU's (cgroup_of)


@dataclass(frozen=True)
class Tenant:
    """Anything else that may grow: a foreign QEMU or a build."""

    name: str
    kind: str  # "qemu" or "build"
    held: int
    growth: int
    path: str = ""  # a container's cgroup
    cgroup: str = ""  # the same as cgroup_of has it, or a QEMU's


@dataclass(frozen=True)
class Limit:
    """A cgroup with a memory.max that new guests will live in or under."""

    cgroup: str
    max_mb: int
    room_mb: int  # what it may still take

    def holds(self, cgroup: str) -> bool:
        """Whether *cgroup* (cgroup_of) is this one or in it."""
        return cgroup == self.cgroup or (
            cgroup.startswith(self.cgroup.rstrip("/") + "/")
            and not cgroup.startswith("/..")
        )

    def describe(self) -> str:
        return (
            f"  cgroup:       {self.room_mb} MiB left of memory.max "
            f"{self.max_mb} MiB in {self.cgroup}"
        )


@dataclass
class Usage:
    """One owner's running guests, as pooled packing counts them."""

    guests: int = 0
    mem_mb: int = 0
    cpus: float = 0.0


@dataclass
class Room:
    """The arithmetic of one admission, for the verdict and its message."""

    available: int
    reserve: int
    growth: int  # running guests to their expectation, and tenants
    tenants: int  # of which, foreign QEMUs and builds
    need: int  # the new guests' expected hold
    margin: int  # k sigma, and the rise before the watcher acts
    ksm: bool
    shares: dict[str, float] = field(default_factory=dict)
    # Of need, what the new guests nobody may evict are counted at.
    fixed: int = 0
    # Running guests: evictable (pooled) and not.
    pooled: int = 0
    held: int = 0
    # What each class of running guest and tenant holds now and is
    # counted at (MiB): "evictable", "fixed" (not evictable), "build",
    # "qemu" (QEMUs ltvm did not start), each {count, held_mb,
    # counted_mb}.
    breakdown: dict[str, dict[str, int]] = field(default_factory=dict)
    # Per owner id, its running guests: count, counted MiB and the CPUs
    # they are expected to burn (CPU_PRIORS).
    owners: dict[str, Usage] = field(default_factory=dict)
    # [memory] overcommit, which divides the not-evictable worst case.
    overcommit: float = 1.0
    limits: tuple[Limit, ...] = ()
    # The room in the tightest of limits, after the growth and margin of
    # the guests in it; None without limits.
    limit_room: int | None = None
    # What with_ceiling leaves; None without one.
    ceiling_room: int | None = None

    def with_ceiling(self, ceiling_mb: int) -> Room:
        """This room, with everything counted held to *ceiling_mb* too.
        For macOS: what is available there recovers as the host
        compresses and swaps, so it alone would let guests in without
        end, while what guests are counted at is uncompressed."""
        counted = sum(b["counted_mb"] for b in self.breakdown.values())
        return replace(self, ceiling_room=ceiling_mb - counted - self.margin)

    @property
    def room(self) -> int:
        room = self.available - self.reserve - self.growth - self.margin
        if self.ceiling_room is not None:
            room = min(room, self.ceiling_room)
        return room if self.limit_room is None else min(room, self.limit_room)

    @property
    def fits(self) -> bool:
        return self.need <= self.room

    def describe(self) -> list[str]:
        mean = ", ".join(f"{k} {v:.2f}" for k, v in sorted(self.shares.items()))
        worst = "at the most a test guest held" if self.ksm else "at all its -m"
        if self.overcommit != 1.0:
            worst += f" over overcommit {self.overcommit:g}"
        new = (
            f"; {self.fixed} MiB of it not evictable, counted {worst}"
            if self.fixed
            else ""
        )
        return [
            f"  pooled:       expected {self.need} MiB{new}; running guests "
            f"may grow {self.growth - self.tenants} MiB, builds and other "
            f"QEMUs {self.tenants} MiB",
            f"  guests:       {self.pooled} a suite queue may evict, "
            f"{self.held} counted {worst}",
            f"  margin:       {self.margin} MiB (k sigma and the rise "
            f"before the watcher acts, for the evictable guests); KSM "
            f"{'merging' if self.ksm else 'not merging'}, shares of -m "
            f"{mean}",
            *(
                [
                    f"  ceiling:      {self.ceiling_room} MiB left for all "
                    "guests, counted uncompressed"
                ]
                if self.ceiling_room is not None
                else []
            ),
        ]


def prior(kind: str, ksm: bool, reclaim: bool = False) -> tuple[float, float]:
    kind = kind if kind in (SINGLE, NODE) else SINGLE
    if ksm and reclaim:
        return RECLAIM_PRIORS[kind]
    if reclaims(ksm, reclaim):
        return MAC_PRIORS[kind]
    return PRIORS[(ksm, kind)]


def reclaims(ksm: bool, reclaim: bool) -> bool:
    """Whether a guest booted with guest reclaim (*reclaim*) holds less
    for it: where KSM merges what it zeroes, or on macOS."""
    return reclaim and (ksm or is_macos())


def label(kind: str, reclaim: bool) -> str:
    return f"{kind} reclaim" if reclaim else kind


def worst_share(kind: str, ksm: bool) -> float:
    """The share of -m a guest nobody may evict is counted at."""
    if not ksm:
        return 1.0
    return PEAKS[kind if kind in (SINGLE, NODE) else SINGLE]


def basis(mem: int) -> int:
    """The -m a guest's prior share is a share of."""
    return max(mem, PRIOR_MEM)


def expected_share(share: float, mem: int) -> float:
    """A prior or observed *share* (of basis(mem)) as a share of the
    guest's own -m, at most all of it."""
    return min(1.0, share * basis(mem) / mem) if mem else share


def fixed_share(kind: str, ksm: bool, floor: float, overcommit: float) -> float:
    """The share of -m a guest nobody may evict is counted at: its worst
    case divided by ``[memory] overcommit``, as the reserved count
    stretches its budget, but never below *floor*, the share an
    evictable guest of its kind is expected to hold."""
    return max(floor, worst_share(kind, ksm) / overcommit)


def observed_shares(guests: Iterable[Guest]) -> dict[str, float]:
    """The mean share of basis(-m) the settled evictable guests hold,
    per kind (and "<kind> reclaim" for guests booted with guest
    reclaim), where at least three have settled."""
    by: dict[str, list[float]] = {}
    for g in guests:
        if (
            g.evictable
            and not g.forked
            and g.memory is None
            and not g.unmerged
            and g.age >= SETTLED_S
            and g.mem
        ):
            by.setdefault(label(g.kind, g.reclaim), []).append(
                g.held / basis(g.mem)
            )
    return {k: statistics.mean(v) for k, v in by.items() if len(v) >= 3}


def guest_estimate(
    mem: int,
    kind: str,
    ksm: bool,
    reclaim: bool = False,
    *,
    history: resource_estimate.Estimate | None = None,
    share: float | None = None,
) -> resource_estimate.Estimate:
    """One evictable guest's expected held memory, in MiB."""
    if history is not None:
        return resource_estimate.Estimate(
            min(history.mean, mem),
            min(history.spread, mem),
            min(history.peak, mem),
        )
    mean, spread = prior(kind, ksm, reclaim)
    held = expected_share(mean if share is None else share, mem) * mem
    return resource_estimate.Estimate(held, spread * basis(mem), mem)


def margin(spreads: Iterable[float], packing: Packing) -> int:
    spreads = list(spreads)
    sigma = resource_estimate.pool_margin((s**2 for s in spreads), packing.k)
    rise = RISE_MB_S * packing.react * math.sqrt(len(spreads))
    return math.ceil(math.nextafter(sigma + rise, 0))


def plan(
    available: int,
    reserve: int,
    guests: list[Guest],
    tenants: list[Tenant],
    new: list[tuple[int, str, bool, bool]],
    packing: Packing,
    ksm: bool,
    reclaim: bool = False,
    new_memory: resource_estimate.Estimate | None = None,
    limits: tuple[Limit, ...] = (),
) -> Room:
    """The pooled count for guests *new* ((MiB, kind, unmerged,
    evictable) each, booted with guest reclaim when *reclaim*) on a
    host with *available* MiB, *guests* and *tenants* running.

    Only evictable guests pool: each counts at its kind's mean share
    and adds its variance to the shared margin.  Every other guest
    counts at its own worst case (fixed_share; packing_others instead
    for running ones when set), with no margin, since nothing will
    evict it if the host runs short.

    The new guests must also fit each of *limits*, the cgroups they will
    live in, beside the running guests and tenants in it."""
    seen = observed_shares(guests)
    shares = {}
    used = {False, reclaim} | {g.reclaim for g in guests}
    for kind in (SINGLE, NODE):
        for r in {reclaims(ksm, u) for u in used}:
            mean, _ = prior(kind, ksm, r)
            name = label(kind, r)
            shares[name] = max(mean, seen.get(name, 0.0))

    def share_of(kind: str, r: bool) -> float:
        kind = kind if kind in (SINGLE, NODE) else SINGLE
        return shares[label(kind, reclaims(ksm, r))]

    spreads = []
    # (cgroup, growth, spread) of everything running, for limits.
    grown: list[tuple[str, int, float | None]] = []
    growth = 0
    pooled = 0
    breakdown = {
        c: {"count": 0, "held_mb": 0, "counted_mb": 0}
        for c in ("evictable", "fixed", "build", "qemu")
    }
    owners: dict[str, Usage] = {}
    for g in guests:
        share = share_of(g.kind, g.reclaim)
        spread = None
        if g.unmerged:
            want = expect = g.mem
        elif g.evictable:
            use = guest_estimate(
                g.mem, g.kind, ksm, g.reclaim, history=g.memory, share=share
            )
            want = math.ceil(use.mean)
            expect = max(g.held, want)
            spread = use.spread
            spreads.append(spread)
            pooled += 1
        else:
            peak = packing.others
            if peak is None:
                peak = fixed_share(
                    g.kind,
                    ksm,
                    expected_share(share, g.mem),
                    packing.overcommit,
                )
            want = math.ceil(peak * g.mem)
            expect = max(g.held, want)
        growth += max(0, expect - g.held)
        up = max(0, want + QEMU_EXTRA_MB - g.held)
        grown.append((g.cgroup, up, spread))
        b = breakdown["evictable" if g.evictable else "fixed"]
        b["count"] += 1
        b["held_mb"] += g.held
        b["counted_mb"] += expect
        if g.owner:
            u = owners.setdefault(g.owner, Usage())
            u.guests += 1
            u.mem_mb += expect
            u.cpus += (
                g.cpu.mean
                if g.cpu is not None
                else CPU_PRIORS.get(g.kind, CPU_PRIORS[SINGLE])
            )
    for t in tenants:
        b = breakdown["build" if t.kind == "build" else "qemu"]
        b["count"] += 1
        b["held_mb"] += t.held
        b["counted_mb"] += t.held + t.growth
        grown.append((t.cgroup, t.growth, None))
    running_pooled = pooled
    new_spreads = []
    others = sum(t.growth for t in tenants)
    need = 0
    fixed = 0
    for mem, kind, unmerged, evict in new:
        if unmerged:
            need += mem
            fixed += 0 if evict else mem
            continue
        share = share_of(kind, reclaim)
        if not evict:
            mean = expected_share(share, mem)
            worst = math.ceil(
                fixed_share(kind, ksm, mean, packing.overcommit) * mem
            )
            need += worst
            fixed += worst
            continue
        use = guest_estimate(
            mem, kind, ksm, reclaim, history=new_memory, share=share
        )
        need += math.ceil(use.mean)
        new_spreads.append(use.spread)

    def limit_room(limit: Limit) -> int:
        inside = [(up, s) for c, up, s in grown if limit.holds(c)]
        spreads = [s for _, s in inside if s is not None] + new_spreads
        return (
            limit.room_mb
            - sum(up for up, _ in inside)
            - margin(spreads, packing)
            - QEMU_EXTRA_MB * len(new)
        )

    return Room(
        available=available,
        reserve=reserve,
        growth=growth + others,
        tenants=others,
        need=need,
        margin=margin(spreads + new_spreads, packing),
        ksm=ksm,
        shares={k: round(v, 3) for k, v in shares.items()},
        fixed=fixed,
        pooled=running_pooled,
        held=len(guests) - running_pooled,
        breakdown=breakdown,
        owners=owners,
        overcommit=packing.overcommit,
        limits=limits,
        limit_room=min(map(limit_room, limits), default=None),
    )


# -- reading the host -----------------------------------------------------


def _read(path: Path) -> str:
    try:
        return path.read_text()
    except OSError:
        return ""


def cgroup_of(pid: int) -> str:
    """*pid*'s cgroup (v2) from the root this process sees, or ""."""
    for line in _read(PROC / str(pid) / "cgroup").splitlines():
        if line.startswith("0::"):
            return line[3:]
    return ""


def ksm_counters() -> dict[str, int]:
    out = {}
    for name in (
        "run",
        "pages_shared",
        "pages_sharing",
        "pages_to_scan",
        "ksm_zero_pages",
    ):
        text = _read(host_ksm.KSM_DIR / name).strip()
        out[name] = int(text) if text.isdigit() else 0
    text = _read(host_ksm.KSM_DIR / "sleep_millisecs").strip()
    out["sleep_millisecs"] = int(text) if text.isdigit() else 20
    return out


def ksm_merging(counters: dict[str, int], guests_mb: int) -> bool:
    """Whether KSM merges enough to use its priors: it runs, and either
    the pages it saves (pages_sharing and ksm_zero_pages) are at least
    KSM_SAVES of the QEMUs' resident *guests_mb*, or a full scan of
    them (of the host's memory, with no guests) takes at most
    host_ksm.SLOW_SCAN_S, the line ltvm doctor reports past."""
    if counters.get("run") != 1:
        return False
    page = os.sysconf("SC_PAGE_SIZE")
    saved = (
        counters.get("pages_sharing", 0) + counters.get("ksm_zero_pages", 0)
    ) * page >> 20
    if guests_mb >= 1024 and saved >= KSM_SAVES * guests_mb:
        return True
    pages = (guests_mb << 20) // page if guests_mb else host_ksm.host_pages()
    secs, _ = host_ksm.scan_estimate(pages)
    return secs <= host_ksm.SLOW_SCAN_S


def rss_mb(pid: int) -> int:
    if is_macos():
        return mac_host.held_mb(pid) or 0
    fields = _read(PROC / str(pid) / "statm").split()
    try:
        return int(fields[1]) * os.sysconf("SC_PAGE_SIZE") >> 20
    except (IndexError, ValueError):
        return 0


def held_mb(pid: int, counters: dict[str, int]) -> int:
    """What *pid* holds: its RSS less the pages KSM merged, plus its
    share of the pages they were merged into.  Within 10% of PSS in a
    check against smaps_rollup, at two small reads where PSS walks the
    page tables (17 ms for a 1.2 GB guest).  Another user's QEMU, whose
    ksm_stat is unreadable, counts its RSS."""
    rss = rss_mb(pid)
    m = re.search(
        r"^ksm_merging_pages (\d+)", _read(PROC / str(pid) / "ksm_stat"), re.M
    )
    if not m:
        return rss
    shared = counters.get("pages_shared", 0)
    sharing = counters.get("pages_sharing", 0)
    keep = shared / (shared + sharing) if shared + sharing else 1.0
    merged = int(m.group(1)) * os.sysconf("SC_PAGE_SIZE") >> 20
    return max(0, rss - int(merged * (1 - keep)))


_MEM = re.compile(r"^(?:size=)?(\d+(?:\.\d+)?)([kKmMgGtT]?)")


def qemu_mem_mb(argv: list[str]) -> int:
    """The -m of a QEMU command line in MiB (QEMU's default unit is M)."""
    for flag, value in zip(argv, argv[1:]):
        if flag != "-m":
            continue
        for part in value.split(","):
            m = _MEM.match(part)
            if m:
                n, unit = float(m.group(1)), m.group(2).lower()
                scale = {"k": 1 / 1024, "": 1, "m": 1, "g": 1024, "t": 1 << 20}
                return int(n * scale[unit])
    return 0


# What qemu_pids last found: when it read every process, under which
# /proc, the pids there were and the QEMUs among them.
_qemus: tuple[float, Path, set[int], set[int]] = (-math.inf, PROC, set(), set())
_qemus_lock = threading.Lock()
QEMUS_AGE_S = 10.0


def qemu_pids() -> set[int]:
    """The pid of every QEMU on the host.  Reading each process's
    command line takes 0.1 s on a busy host, so for QEMUS_AGE_S after
    that only those of new processes are read."""
    global _qemus
    if is_macos():
        return mac_host.qemus()
    with _qemus_lock:
        at, proc, seen, qemus = _qemus
        now = time.monotonic()
        if proc != PROC or now - at > QEMUS_AGE_S:
            at, seen, qemus = now, set(), set()
        try:
            pids = {int(name) for name in os.listdir(PROC) if name.isdigit()}
        except OSError:
            return set()
        found = qemus & pids
        for pid in pids - seen:
            argv0 = _read(PROC / str(pid) / "cmdline").split("\0", 1)[0]
            name = os.path.basename(argv0)
            if name.startswith("qemu-system") or name == "qemu-kvm":
                found.add(pid)
        _qemus = (at, PROC, pids, found)
    return found


def foreign_qemus(
    ours: set[int],
    share: float,
    qemus: Iterable[int] | None = None,
    starting: Iterable[str] = (),
) -> list[Tenant]:
    """Every QEMU on the host (*qemus*, when known) that is not one of
    the pids *ours* or writes one of the pidfiles *starting*, those of
    VMs counted before their pid is recorded."""
    starting = set(starting)
    out = []
    for pid in sorted(qemu_pids() if qemus is None else qemus):
        if pid in ours:
            continue
        d = PROC / str(pid)
        argv = (
            mac_host.argv(pid) or [mac_host.exe(pid)]
            if is_macos()
            else _read(d / "cmdline").split("\0")
        )
        if not os.path.basename(argv[0]).startswith("qemu-system"):
            continue
        if any(
            flag == "-pidfile" and value in starting
            for flag, value in zip(argv, argv[1:])
        ):
            continue
        mem = qemu_mem_mb(argv)
        rss = rss_mb(pid)
        name = next(
            (v for f, v in zip(argv, argv[1:]) if f == "-name"), str(pid)
        ).split(",")[0]
        out.append(
            Tenant(
                f"qemu {name.removeprefix('guest=')}",
                "qemu",
                rss,
                int(share * max(0, mem - rss)),
                cgroup=cgroup_of(pid),
            )
        )
    return out


def _container_dirs(root: Path, depth: int = 7) -> Iterable[Path]:
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for e in entries:
        if not e.is_dir(follow_symlinks=False):
            continue
        if _CONTAINER.match(e.name):
            yield Path(e.path)
        elif depth > 0 and (
            e.name.endswith((".slice", ".service")) or e.name == "user.slice"
        ):
            yield from _container_dirs(Path(e.path), depth - 1)


def _procs(scope: Path) -> list[int]:
    pids = []
    for dirpath, _dirs, files in os.walk(scope):
        if "cgroup.procs" in files:
            for line in _read(Path(dirpath) / "cgroup.procs").split():
                if line.isdigit():
                    pids.append(int(line))
    return pids


def _number(path: Path) -> int | None:
    text = _read(path).strip()
    return int(text) if text.isdigit() else None


def _build_hold_mb(scope: Path) -> int:
    """What *scope* holds that the kernel cannot reclaim, or all of its
    memory.current where memory.stat cannot be read."""
    stat = dict(
        parts
        for line in _read(scope / "memory.stat").splitlines()
        if len(parts := line.split()) == 2
    )
    try:
        held = sum(int(stat[key]) for key in ("anon", "kernel", "shmem"))
    except (KeyError, ValueError):
        held = _number(scope / "memory.current") or 0
    return held >> 20


def builds(allowance_mb: int) -> list[Tenant]:
    """Running podman containers with a build in them, from cgroup v2:
    what each holds, and may still take (to *allowance_mb*, or a quarter
    more than it holds when that is higher, within memory.max)."""
    out = []
    for scope in _container_dirs(CGROUP):
        pids = _procs(scope)
        comms = {_read(PROC / str(p) / "comm").strip() for p in pids}
        if not comms & _BUILD_COMMS:
            continue
        cur = _build_hold_mb(scope)
        cap = _number(scope / "memory.max")
        top = max(allowance_mb, cur + cur // 4)
        if cap is not None:
            top = min(top, cap >> 20)
        m = _CONTAINER.match(scope.name)
        out.append(
            Tenant(
                f"build {m.group(1)[:12] if m else scope.name}",
                "build",
                cur,
                max(0, top - cur),
                str(scope),
                f"/{scope.relative_to(CGROUP)}",
            )
        )
    return out


def build_owner(scope: str) -> str | None:
    """The LTVM_OWNER_ID a build container was started with
    (build_budget.container_command passes a suite queue's into its
    containers), read from its processes' environment; None when none
    carries it or it cannot be read (another user's)."""
    for pid in _procs(Path(scope)):
        for var in _read(PROC / str(pid) / "environ").split("\0"):
            if var.startswith("LTVM_OWNER_ID="):
                return var.split("=", 1)[1]
    return None


def started(pid: int) -> float | None:
    """When *pid* started, in epoch seconds."""
    stat = _read(PROC / str(pid) / "stat")
    try:
        ticks = int(stat.rsplit(")", 1)[1].split()[19])
        boot = time.time() - float(_read(PROC / "uptime").split()[0])
    except (IndexError, ValueError):
        return None
    return boot + ticks / os.sysconf("SC_CLK_TCK")


def build_age(scope: str) -> float:
    """How long the build in container cgroup *scope* has run."""
    starts = [s for p in _procs(Path(scope)) if (s := started(p)) is not None]
    return time.time() - min(starts) if starts else 0.0
