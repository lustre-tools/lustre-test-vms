"""The suite queue's escape hatch under ``[memory] packing = pooled``,
the default.

Pooled admission (mem_pool) leaves a small chance that the guests'
holds, a build or another tenant outgrow the host.  A thread in the
queue reads the host every ``POLL_S`` seconds and steps this state
machine, which returns what to do:

- **soft** (MemAvailable under the soft line, memory PSI ``some avg10``
  over ``packing_psi``, or swapping out faster than ``packing_swap_soft``
  MB/s): the queue makes no new machine.
- **hard** (MemAvailable under the hard line, or PSI ``full avg10`` over
  ``packing_psi_hard``): pause a candidate, a build container first
  (frozen: it loses nothing and grows fastest), then the queue machine
  whose job has the least work to lose.  A cluster pauses whole.  A
  further pause waits SETTLE_S and for MemAvailable to have fallen
  FALL_MB more since the last: a pause frees nothing, it stops growth.
- **kill** (MemAvailable under the kill line), or a candidate paused
  ``packing_pause`` seconds with the host still hard: kill the paused
  candidate with the least work, or a running one if none is paused.
  The queue destroys the machine and requeues its job as evicted.
- Once MemAvailable is back over the resume line for RESUME_HOLD_S,
  resume the paused candidate with the most work, one per SETTLE_S.  A
  candidate paused STUCK_PAUSES times ``packing_pause`` without that is
  killed: it holds memory and does nothing.

Only the queue's own guests and build containers are candidates, and of
its guests only those whose job may still be evicted.  When the host is
short and there is no candidate left, the watcher holds the queue's
creates and says so; it never touches another session's guest or
build.

A guest is evictable while the queue that made it is watching
(``evictable``): the watcher writes ``WATCH_FILE`` in the queue's
directory every poll, naming the running pid and the machines it will
not evict (jobs at ``packing_evictions``), and removes it when it
stops.  Pooled admission (mem_pool) reads it to decide which guests
share the pooled margin.  A guest whose owner is not a queue, whose
queue's file is missing, stale or unreadable (another user's), or whose
machine the file protects, is not evictable.

Lines, by default, from the host's ``[memory] reserve`` R, or without
one the reserved count's default (25%, 1 to 8 GiB,
qemu_run.watch_reserve), not pooled admission's 4 GiB: soft at R,
hard at R/2, kill at R/4, resume halfway between hard and soft (a
paused guest's memory is already out of MemAvailable, so resuming it
adds only its growth).  On Sookie R is 8 GiB: 8, 4, 2 and 6 GiB.
Admission holds back only 4 GiB there, so the guests' expected hold
plus the k sigma margin sits above the soft line, and only an
excursion past 3 sigma reaches the hard line.
The summed hold of its guests rose at most about 400 MB/s over 5 s
outside a burst of 18 boots, and a kill frees a guest's 0.7 to 2 GB
within a second or two of the 2 s poll that sees it, so the kill line
holds about one poll and a kill of growth.  Each line can be set in
``[memory]`` (``packing_soft``, ``packing_hard``, ``packing_kill``) as
MiB, NG or N% of MemTotal.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from . import mac_host, resource_estimate
from .host_setup import is_macos
from .mem_packing import Packing

POLL_S = 2.0
SETTLE_S = 5.0
KILL_SETTLE_S = 2.0
RESUME_HOLD_S = 10.0
# Under the hard line, another candidate is paused only if MemAvailable
# fell this much more since the last pause.
FALL_MB = 256
# A candidate paused this many times packing_pause while the host is
# still under the resume line is killed: it holds memory and does
# nothing.
STUCK_PAUSES = 3

OK, SOFT, HARD, KILL = "ok", "soft", "hard", "kill"
LEVELS = (OK, SOFT, HARD, KILL)

VM, BUILD = "vm", "build"


@dataclass(frozen=True)
class Lines:
    soft: int
    hard: int
    kill: int
    resume: int

    @classmethod
    def for_host(cls, packing: Packing, reserve_mb: int) -> Lines:
        soft = packing.soft_mb or reserve_mb
        hard = packing.hard_mb or reserve_mb // 2
        kill = packing.kill_mb or reserve_mb // 4
        hard = min(hard, soft)
        kill = min(kill, hard)
        return cls(soft, hard, kill, hard + max(256, (soft - hard) // 2))


@dataclass(frozen=True)
class Reading:
    t: float
    available: int  # MiB
    psi_some: float | None = None
    psi_full: float | None = None
    swapout: int = 0  # pages, cumulative (pswpout + zswpout)
    page_kb: int = 4  # the size of those pages
    critical: bool = False  # macOS's own critical memory pressure


@dataclass(frozen=True)
class Candidate:
    """Something the watcher may pause or kill."""

    name: str
    kind: str  # VM (a queue machine) or BUILD
    work: float  # seconds of work a kill loses
    paused_at: float | None = None


def _since(c: Candidate, t: float) -> float:
    """When *c* was paused (now if it is not)."""
    return t if c.paused_at is None else c.paused_at


@dataclass(frozen=True)
class Action:
    what: str  # pause, resume, kill
    name: str
    kind: str
    reason: str


@dataclass
class Watch:
    lines: Lines
    packing: Packing
    level: str = OK
    reason: str = ""
    swap_mb_s: float = 0.0
    _prev: Reading | None = None
    _next: float = 0.0
    _clear_since: float | None = None
    _paused_avail: int = 0
    log: list[str] = field(default_factory=list)

    @property
    def admitting(self) -> bool:
        return self.level == OK

    def classify(self, r: Reading) -> tuple[str, str]:
        p, ln = self.packing, self.lines
        if r.available < ln.kill:
            return KILL, f"MemAvailable {r.available} MiB < kill {ln.kill}"
        if r.available < ln.hard:
            return HARD, f"MemAvailable {r.available} MiB < hard {ln.hard}"
        if r.critical:
            return HARD, "critical memory pressure"
        if r.psi_full is not None and r.psi_full > p.psi_hard:
            return HARD, f"memory PSI full avg10 {r.psi_full:g}%"
        if r.available < ln.soft:
            return SOFT, f"MemAvailable {r.available} MiB < soft {ln.soft}"
        if r.psi_some is not None and r.psi_some > p.psi:
            return SOFT, f"memory PSI some avg10 {r.psi_some:g}%"
        if self.swap_mb_s > p.swap_soft:
            return SOFT, f"swapping out {self.swap_mb_s:.0f} MB/s"
        return OK, ""

    def step(self, r: Reading, cands: list[Candidate]) -> list[Action]:
        """One look at the host: what to do now."""
        if self._prev is not None and r.t > self._prev.t:
            self.swap_mb_s = (
                max(0, r.swapout - self._prev.swapout)
                * r.page_kb
                / 1024
                / (r.t - self._prev.t)
            )
        self._prev = r
        self.level, self.reason = self.classify(r)
        if r.available >= self.lines.resume and self.level in (OK, SOFT):
            if self._clear_since is None:
                self._clear_since = r.t
        else:
            self._clear_since = None
        if r.t < self._next:
            return []
        paused = [c for c in cands if c.paused_at is not None]
        running = [c for c in cands if c.paused_at is None]
        least = sorted(paused, key=lambda c: c.work)
        act: Action | None = None
        if self.level == KILL:
            first = (least or sorted(running, key=lambda c: c.work))[:1]
            if first:
                act = Action("kill", first[0].name, first[0].kind, self.reason)
        elif self.level == HARD:
            stale = [
                c for c in least if r.t - _since(c, r.t) >= self.packing.pause
            ]
            if stale:
                act = Action(
                    "kill",
                    stale[0].name,
                    stale[0].kind,
                    f"{self.reason}, still after "
                    f"{r.t - _since(stale[0], r.t):.0f}s paused",
                )
            elif running and (
                not paused or r.available < self._paused_avail - FALL_MB
            ):
                # Another pause only while memory still falls: a pause
                # frees nothing, it stops growth.  A build first:
                # freezing it loses nothing, and builds grow fastest.
                # Then the job with the least to lose.
                order = sorted(running, key=lambda c: (c.kind != BUILD, c.work))
                act = Action("pause", order[0].name, order[0].kind, self.reason)
                self._paused_avail = r.available
        else:
            stuck = [
                c
                for c in least
                if r.t - _since(c, r.t) >= STUCK_PAUSES * self.packing.pause
                and self._clear_since is None
            ]
            if stuck:
                act = Action(
                    "kill",
                    stuck[0].name,
                    stuck[0].kind,
                    f"paused {r.t - _since(stuck[0], r.t):.0f}s and "
                    f"MemAvailable {r.available} MiB still under resume "
                    f"{self.lines.resume}",
                )
            elif (
                paused
                and self._clear_since is not None
                and r.t - self._clear_since >= RESUME_HOLD_S
            ):
                pick = max(paused, key=lambda c: c.work)
                act = Action(
                    "resume",
                    pick.name,
                    pick.kind,
                    f"MemAvailable {r.available} MiB >= resume "
                    f"{self.lines.resume}",
                )
        if act is None:
            return []
        self._next = r.t + (KILL_SETTLE_S if act.what == "kill" else SETTLE_S)
        if act.what == "resume":
            # The next resume waits for the host to stay clear again.
            self._clear_since = r.t
        return [act]


# -- the host -------------------------------------------------------------

MEMINFO = Path("/proc/meminfo")
PSI = Path("/proc/pressure/memory")
VMSTAT = Path("/proc/vmstat")


def _read(path: Path) -> str:
    try:
        return path.read_text()
    except OSError:
        return ""


def read_host(t: float) -> Reading | None:
    if is_macos():
        return _read_macos(t)
    m = re.search(r"^MemAvailable:\s+(\d+) kB", _read(MEMINFO), re.M)
    if not m:
        return None
    psi = _read(PSI)
    some = re.search(r"^some avg10=([\d.]+)", psi, re.M)
    full = re.search(r"^full avg10=([\d.]+)", psi, re.M)
    vm = _read(VMSTAT)
    out = sum(
        int(x.group(1))
        for x in re.finditer(r"^(?:pswpout|zswpout) (\d+)", vm, re.M)
    )
    return Reading(
        t,
        int(m.group(1)) // 1024,
        float(some.group(1)) if some else None,
        float(full.group(1)) if full else None,
        out,
    )


def _read_macos(t: float) -> Reading | None:
    from .qemu_run import REFUSING_PRESSURE, live_memory

    live = live_memory()
    if live is None:
        return None
    return Reading(
        t,
        live.available_mb,
        swapout=mac_host.swapped_out(),
        page_kb=os.sysconf("SC_PAGE_SIZE") // 1024,
        critical=live.pressure == REFUSING_PRESSURE,
    )


def cgroup_write(scope: str, name: str, value: str) -> bool:
    """Write to a container's cgroup file: freeze, thaw or kill it.
    False when it is not ours to touch."""
    try:
        (Path(scope) / name).write_text(value)
    except OSError:
        return False
    return True


# -- which guests a queue may evict ---------------------------------------

QUEUE_OWNER = "suite-queue:"
WATCH_FILE = "memory-watch.json"
# The watcher writes its file every POLL_S; older than this, the queue
# is taken as not watching.
FRESH_S = 30.0


def _proc_start(pid: int) -> str | None:
    if is_macos():
        at = mac_host.started(pid)
        return None if at is None else f"{at[0]}.{at[1]:06d}"
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def queue_dir(owner: str | None) -> Path | None:
    """The queue directory an owner id ``suite-queue:<dir>`` names."""
    if not owner or not owner.startswith(QUEUE_OWNER):
        return None
    path = owner[len(QUEUE_OWNER) :]
    return Path(path) if path.startswith("/") else None


@dataclass(frozen=True)
class Forecast:
    memory: resource_estimate.Estimate | None = None
    cpu: resource_estimate.Estimate | None = None
    forked: bool = False


def forecasts(
    owner: str | None,
    cache: dict[Path, dict[str, Forecast]] | None = None,
) -> dict[str, Forecast]:
    """The active queue's per-guest forecasts, indexed by guest name."""
    from .disk_reserve import SharedBase

    qdir = queue_dir(owner)
    if qdir is None:
        return {}
    if cache is not None and qdir in cache:
        return cache[qdir]
    out = {}
    try:
        state = json.loads((qdir / "queue.json").read_text())
        for rec in state.get("vms", []):
            if rec.get("destroyed") is not None:
                continue
            names = rec.get("resource_nodes") or [rec["name"]]
            metrics = {}
            for metric in (resource_estimate.MEMORY, resource_estimate.CPU):
                row = rec.get("resource_forecast", {}).get(metric)
                estimate = resource_estimate.Estimate.of(row)
                if estimate is not None:
                    n = len(names)
                    metrics[metric] = resource_estimate.Estimate(
                        estimate.mean / n,
                        estimate.spread / math.sqrt(n),
                        estimate.peak / n,
                    )
            forked = SharedBase.of(rec) is not None
            if metrics or forked:
                for name in [rec["name"], *names]:
                    out[name] = Forecast(
                        metrics.get(resource_estimate.MEMORY),
                        metrics.get(resource_estimate.CPU),
                        forked,
                    )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        out = {}
    if cache is not None:
        cache[qdir] = out
    return out


def write_watching(
    qdir: Path, protected: Iterable[str], t: float | None = None
) -> None:
    """Say the queue in *qdir* is watching, and which of its machines
    it will not evict."""
    data = {
        "pid": os.getpid(),
        "start": _proc_start(os.getpid()),
        "t": time.time() if t is None else t,
        "protected": sorted(set(protected)),
    }
    tmp = qdir / f".{WATCH_FILE}.{os.getpid()}"
    try:
        tmp.write_text(json.dumps(data))
        os.replace(tmp, qdir / WATCH_FILE)
    except OSError:
        pass


def stop_watching(qdir: Path) -> None:
    try:
        (qdir / WATCH_FILE).unlink()
    except OSError:
        pass


def _watching(qdir: Path, t: float) -> dict[str, object] | None:
    try:
        data = json.loads((qdir / WATCH_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        pid = int(data.get("pid") or 0)
        fresh = t - float(data.get("t") or 0) <= FRESH_S
    except (TypeError, ValueError):
        return None
    if pid <= 0 or not fresh:
        return None
    start = _proc_start(pid)
    if start is None or start != data.get("start"):
        return None
    return data


def evictable(
    owner: str | None,
    name: str,
    t: float | None = None,
    cache: dict[Path, dict[str, object] | None] | None = None,
) -> bool:
    """Whether a guest *name* of *owner* belongs to a queue whose
    watcher may evict it now.  *cache* keeps one read per queue."""
    qdir = queue_dir(owner)
    if qdir is None:
        return False
    if cache is not None and qdir in cache:
        data = cache[qdir]
    else:
        data = _watching(qdir, time.time() if t is None else t)
        if cache is not None:
            cache[qdir] = data
    if data is None:
        return False
    protected = data.get("protected")
    return not (isinstance(protected, list) and name in protected)
