"""``[memory] packing = pooled``: admit guests against the host's total.

``measured`` packing (mem_packing) leaves room for every guest's own
peak, as if all of them peaked at once.  They do not: a test guest's
hold wanders around its mean, and the sum of many independent guests
wanders by the square root of their count, not by the count.  So pooled
packing admits a guest while

    available - reserve
        >= growth of everything running        (to its expected hold)
         + the new guests' expected hold
         + k * sqrt(sum of the queue guests' variances, new ones too)
         + RISE_MB_S * react * sqrt(queue guests)

and leaves the rare excursion past that to the suite queue's watcher
(mem_watch), which pauses and then evicts queue guests.

Who counts how:

- A suite queue's guest (owner ``suite-queue:...``) is expected to hold
  its kind's mean share of ``-m``, or what it holds now when that is
  more, with its kind's variance.  The mean is the prior below, or the
  mean share the queue's guests that have run five minutes hold now
  when that is higher: the prior is a floor, so a host where KSM merges
  less than it did where the priors were measured packs looser, not
  tighter.
- Any other ltvm guest may be a developer's and nobody evicts it, so it
  is expected to reach the most a test guest was seen to hold (PEAKS),
  with no pooling, or ``packing_others`` of its ``-m`` when that is set
  (0 counts it at what it holds now).  A guest whose RAM KSM cannot merge
  (--no-ksm, shared memory) is expected to hold all of it.
- A QEMU ltvm did not start (libvirt) may still grow into
  ``packing_foreign`` of the ``-m`` it has not touched: on Sookie two
  libvirt guests grew to 57 GB one night.
- A build container (a podman container with a compiler or make in it)
  may grow to its ``memory.max``, or to ``packing_build_mb`` without
  one.  What every process holds now is already out of MemAvailable.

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

and the most any guest held: 0.86 single (2.5 GiB) and 0.79 for a node
(its RSS without merging, which KSM can only lower) with KSM, 0.82
without (0.91 for one 4 GB guest on Sookie, taken as 0.85).  Run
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
"""

from __future__ import annotations

import math
import os
import re
import statistics
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from . import host_ksm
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
# The most of its -m a guest was seen to hold while its tests ran: what
# a guest that is not the queue's is expected to reach.
PEAKS: dict[tuple[bool, str], float] = {
    (True, SINGLE): 0.86,
    (True, NODE): 0.79,
    (False, SINGLE): 0.85,
    (False, NODE): 0.85,
}
# Host CPUs a guest's QEMU burns while its tests run, all vCPUs and
# QEMU's own threads: Sookie's dense ldiskfs run, 4 vCPU guests, mean
# over 5 s samples (sd about equal to the mean; in setup 1.46 and
# 0.98).  Their run-queue wait was 2 to 3% of their run time.
CPU_PRIORS: dict[str, float] = {SINGLE: 0.72, NODE: 0.62}
RISE_MB_S = 45.0
# A queue guest counts toward the observed mean once it has run this
# long: boot and deploy hold less than tests do.
SETTLED_S = 300
# KSM counts as merging when the pages it saves are at least this share
# of what the ltvm guests touch, or, with almost no guests, when it
# scans at least SCAN_PAGES_S.  Sookie on 2026-12-14 ran KSM at 500
# pages a second, saving 2% of 40 GB of guests.
KSM_SAVES = 0.15
SCAN_PAGES_S = 5000

PROC = Path("/proc")
CGROUP = Path("/sys/fs/cgroup")
_BUILD_COMMS = frozenset(
    {"make", "gmake", "cc1", "cc1plus", "gcc", "ld", "ld.bfd", "rpmbuild"}
)
_CONTAINER = re.compile(r"^libpod-([0-9a-f]{12,64})\.scope$")


@dataclass(frozen=True)
class Guest:
    """An ltvm guest on the host."""

    name: str
    mem: int  # -m, MiB
    held: int  # what it holds now, MiB
    kind: str = SINGLE
    queue: bool = False
    unmerged: bool = False
    age: float = 0.0  # seconds since QEMU started


@dataclass(frozen=True)
class Tenant:
    """Anything else that may grow: a foreign QEMU or a build."""

    name: str
    kind: str  # "qemu" or "build"
    held: int
    growth: int
    path: str = ""  # a container's cgroup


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

    @property
    def room(self) -> int:
        return self.available - self.reserve - self.growth - self.margin

    @property
    def fits(self) -> bool:
        return self.need <= self.room

    def describe(self) -> list[str]:
        mean = ", ".join(f"{k} {v:.2f}" for k, v in sorted(self.shares.items()))
        return [
            f"  pooled:       expected {self.need} MiB; running guests "
            f"may grow {self.growth - self.tenants} MiB, builds and other "
            f"QEMUs {self.tenants} MiB",
            f"  margin:       {self.margin} MiB (k sigma and the rise "
            f"before the watcher acts); KSM "
            f"{'merging' if self.ksm else 'not merging'}, shares of -m "
            f"{mean}",
        ]


def prior(kind: str, ksm: bool) -> tuple[float, float]:
    return PRIORS[(ksm, kind if kind in (SINGLE, NODE) else SINGLE)]


def observed_shares(guests: Iterable[Guest]) -> dict[str, float]:
    """The mean share of -m the settled queue guests hold, per kind,
    where at least three have settled."""
    by: dict[str, list[float]] = {}
    for g in guests:
        if g.queue and not g.unmerged and g.age >= SETTLED_S and g.mem:
            by.setdefault(g.kind, []).append(g.held / g.mem)
    return {k: statistics.mean(v) for k, v in by.items() if len(v) >= 3}


def plan(
    available: int,
    reserve: int,
    guests: list[Guest],
    tenants: list[Tenant],
    new: list[tuple[int, str, bool]],
    packing: Packing,
    ksm: bool,
) -> Room:
    """The pooled count for guests *new* ((MiB, kind, unmerged) each) on
    a host with *available* MiB, *guests* and *tenants* running."""
    seen = observed_shares(guests)
    shares = {}
    for kind in (SINGLE, NODE):
        mean, _ = prior(kind, ksm)
        shares[kind] = max(mean, seen.get(kind, 0.0))
    var = 0.0
    growth = 0
    pooled = 0
    for g in guests:
        mean, sd = prior(g.kind, ksm)
        share = shares[g.kind]
        if g.unmerged:
            expect = g.mem
        elif g.queue:
            expect = max(g.held, math.ceil(share * g.mem))
            var += (sd * g.mem) ** 2
            pooled += 1
        else:
            peak = packing.others
            if peak is None:
                peak = max(share, PEAKS[(ksm, g.kind)])
            expect = max(g.held, math.ceil(peak * g.mem))
        growth += max(0, expect - g.held)
    others = sum(t.growth for t in tenants)
    need = 0
    for mem, kind, unmerged in new:
        _, sd = prior(kind, ksm)
        if unmerged:
            need += mem
            continue
        need += math.ceil(shares.get(kind, shares[SINGLE]) * mem)
        var += (sd * mem) ** 2
        pooled += 1
    margin = packing.k * math.sqrt(var) + RISE_MB_S * packing.react * (
        math.sqrt(pooled)
    )
    return Room(
        available=available,
        reserve=reserve,
        growth=growth + others,
        tenants=others,
        need=need,
        margin=math.ceil(margin),
        ksm=ksm,
        shares={k: round(v, 3) for k, v in shares.items()},
    )


# -- reading the host -----------------------------------------------------


def _read(path: Path) -> str:
    try:
        return path.read_text()
    except OSError:
        return ""


def ksm_counters() -> dict[str, int]:
    out = {}
    for name in ("run", "pages_shared", "pages_sharing", "pages_to_scan"):
        text = _read(host_ksm.KSM_DIR / name).strip()
        out[name] = int(text) if text.isdigit() else 0
    text = _read(host_ksm.KSM_DIR / "sleep_millisecs").strip()
    out["sleep_millisecs"] = int(text) if text.isdigit() else 20
    return out


def ksm_merging(counters: dict[str, int], guests_rss: int) -> bool:
    """Whether KSM saves the guests enough to use its priors."""
    if counters.get("run") != 1:
        return False
    saved = counters.get("pages_sharing", 0) * 4 // 1024
    if guests_rss >= 1024:
        return saved >= KSM_SAVES * guests_rss
    rate = (
        counters.get("pages_to_scan", 0)
        * 1000
        / max(1, counters.get("sleep_millisecs", 20))
    )
    return rate >= SCAN_PAGES_S


def rss_mb(pid: int) -> int:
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


def foreign_qemus(ours: set[int], share: float) -> list[Tenant]:
    """Every QEMU on the host that is not one of the pids *ours*."""
    out = []
    for d in PROC.iterdir():
        if not d.name.isdigit() or int(d.name) in ours:
            continue
        argv = _read(d / "cmdline").split("\0")
        if not argv or not os.path.basename(argv[0]).startswith("qemu-system"):
            continue
        mem = qemu_mem_mb(argv)
        rss = rss_mb(int(d.name))
        name = next(
            (v for f, v in zip(argv, argv[1:]) if f == "-name"), d.name
        ).split(",")[0]
        out.append(
            Tenant(
                f"qemu {name.removeprefix('guest=')}",
                "qemu",
                rss,
                int(share * max(0, mem - rss)),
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


def builds(allowance_mb: int) -> list[Tenant]:
    """Running podman containers with a build in them, from cgroup v2:
    what each holds (memory.current) and may still take (to memory.max,
    or *allowance_mb* without one)."""
    out = []
    for scope in _container_dirs(CGROUP):
        pids = _procs(scope)
        comms = {_read(PROC / str(p) / "comm").strip() for p in pids}
        if not comms & _BUILD_COMMS:
            continue
        cur = (_number(scope / "memory.current") or 0) >> 20
        cap = _number(scope / "memory.max")
        top = (cap >> 20) if cap is not None else allowance_mb
        m = _CONTAINER.match(scope.name)
        out.append(
            Tenant(
                f"build {m.group(1)[:12] if m else scope.name}",
                "build",
                cur,
                max(0, top - cur),
                str(scope),
            )
        )
    return out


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
