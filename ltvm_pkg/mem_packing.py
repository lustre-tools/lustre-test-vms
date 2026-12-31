"""``[memory] packing``: how ``create`` and ``start`` admit guests.

``packing = pooled`` is the default.  Set ``reserved`` or
``measured`` in ``[memory]`` to choose one of the others.

``pooled`` (mem_pool, mem_watch) counts guests at their expected hold,
not their peak, with one margin for all of them, because their peaks do
not come together: k standard deviations of their summed hold plus what
they may grow while the watcher reacts.  A guest that no suite queue may
evict (``ltvm create``, clusters, ``suite run``, other sessions') counts
so once it has run five minutes.  Until then it counts at its worst
case, the most a test guest was seen to hold while KSM merges, all of
its ``-m`` when KSM does not, and the margin always has room for one
such VM or cluster to go there.  It does not
need KSM (which priors apply follows what KSM is doing), it counts
other users' QEMUs and build containers, and the suite queue runs a
watcher that pauses or evicts only its own guests when the host runs
short (queue_watch.QueueWatch).  It never falls back to the reserved
count, which would admit under the watcher's lines.  An evictable
guest is admitted on CPU by the host's measured busy share plus its
expected use (admission._pooled_cpu_shortfall); any other guest only
by a loose ceiling on vCPUs.

``reserved`` counts each running guest at its ``-m``, which
``[memory] overcommit`` may stretch, and the live check takes what
every guest may still fault in, so a host holds a guest for every
``-m`` it can see coming.

``measured`` is for a host that does nothing but run test guests: with
KSM a rocky9 guest running sanity holds a third to a half of its
``-m`` (plans/ltvm-test-time/research/free-page-reporting.md in the
design docs).  The hold is what KSM leaves, so measured mode needs KSM
running and uses the reserved count without it.  In measured mode:

- The running guests' ``-m`` together, with the new one, may be at most
  ``packing_cap`` times the budget (MemTotal less ``[memory] reserve``).
  This is the hard cap: what the guests could take between them if
  they all filled their memory with data KSM cannot merge.
- A merged guest is expected to hold at most ``packing_hold`` of its
  ``-m``.  A running guest that holds less now, by its PSS (which
  divides KSM's shared pages among the guests that map them), may grow
  to that.  That growth, the new guest's expected hold and ``[memory]
  reserve`` must fit MemAvailable.  A guest whose RAM is not merged
  (--no-ksm, shared memory) is expected to hold all of its ``-m``, and
  one whose PSS cannot be read (another user's QEMU) holds its RSS.
- A guest the reserved count would admit is admitted too, short of
  memory pressure, so measured never packs tighter than reserved
  (``admission.live_admits``).
- Nothing is admitted while the host is short of memory: memory PSI's
  ``some avg10`` above ``packing_psi`` percent.  The kernel's reclaim
  shows there well before the OOM killer runs.
- Packed by memory, a host runs more guests than it has cores, so the
  running guests' vCPUs together may be at most ``packing_vcpu_ratio``
  times the host's CPUs, and nothing is admitted while CPU PSI's
  ``some avg10`` is above ``packing_cpu_psi`` (``admission._cpu_shortfall``).

measured is Linux only, since it needs KSM.  pooled covers a suite
queue's guests on macOS; the rest keep the reserved count there
(admission.macos_fixed), and mac_host reads what /proc says on Linux.
"""

from __future__ import annotations

import configparser
import math
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

from . import host_ksm, mac_host, site_config
from .host_setup import is_macos

MODES = ("reserved", "measured", "pooled")
DEFAULT_MODE = "pooled"
# Defaults from the 2026-12-13 measurements: a guest's PSS while its
# tests ran was at most about HOLD of its -m in nearly every sample,
# and tests slowed once vCPUs passed the host's CPUs.
DEFAULT_HOLD = 0.5
DEFAULT_CAP = 3.0
DEFAULT_PSI = 5.0
DEFAULT_VCPU_RATIO = 1.0
DEFAULT_CPU_PSI = 5.0
# pooled (mem_pool, mem_watch); the reasons are in those modules.
DEFAULT_POOLED_CAP = 4.0
DEFAULT_K = 3.0
DEFAULT_FOREIGN = 0.25
DEFAULT_BUILD_MB = 8192
DEFAULT_REACT = 4.0
DEFAULT_STAGGER = 5.0
DEFAULT_PAUSE = 60.0
DEFAULT_EVICTIONS = 2
DEFAULT_PSI_HARD = 20.0
DEFAULT_SWAP_SOFT = 64.0
# pooled admits on the CPU the host burns, not the vCPUs it hands out
# (admission._pooled_cpu_shortfall, mem_pool.CPU_PRIORS): busy share
# plus the new guest's expected use at most CPU_TARGET of the CPUs.
# On Sookie, CPU PSI some avg10 sat at 7 to 13 with the host 70 to 100%
# busy, so the pooled PSI line is above that, and the vCPU ratio is only
# a ceiling against a runaway count.
DEFAULT_CPU_TARGET = 0.85
DEFAULT_POOLED_CPU_PSI = 20.0
DEFAULT_POOLED_VCPU_RATIO = 8.0
CPU_WINDOW_S = 2.0
# How old a PSS that admission counts may be.  The kernel walks the whole
# guest for one (30 ms each on a busy Sookie), and admission wants every
# fork's under the host's launch lock.  An old one errs to the safe side:
# what the guest has grown since is out of MemAvailable and is still
# counted as growth to come.
PSS_AGE_S = 10.0

PSI_PATH = Path("/proc/pressure/memory")
MEMINFO = Path("/proc/meminfo")
CPU_PSI_PATH = Path("/proc/pressure/cpu")
STAT = Path("/proc/stat")

_warned: set[str] = set()


@dataclass(frozen=True)
class Packing:
    hold: float
    cap: float
    psi: float
    vcpu_ratio: float = DEFAULT_VCPU_RATIO
    cpu_psi: float = DEFAULT_CPU_PSI
    mode: str = "measured"
    # pooled only.  Lines are MiB of MemAvailable; 0 takes them from
    # the reserve (mem_watch.Lines.for_host).
    k: float = DEFAULT_K
    foreign: float = DEFAULT_FOREIGN
    # The share of -m a running guest nobody may evict can reach; None
    # takes the most a test guest was seen to hold (mem_pool.PEAKS).
    others: float | None = None
    # [memory] overcommit: divides the worst case of a guest nobody may
    # evict (mem_pool.fixed_share), as it stretches the reserved count.
    overcommit: float = 1.0
    build_mb: int = DEFAULT_BUILD_MB
    react: float = DEFAULT_REACT
    stagger: float = DEFAULT_STAGGER
    soft_mb: int = 0
    hard_mb: int = 0
    kill_mb: int = 0
    pause: float = DEFAULT_PAUSE
    evictions: int = DEFAULT_EVICTIONS
    psi_hard: float = DEFAULT_PSI_HARD
    swap_soft: float = DEFAULT_SWAP_SOFT
    cpu_target: float = DEFAULT_CPU_TARGET

    @property
    def pooled(self) -> bool:
        return self.mode == "pooled"


def _warn(problem: str) -> None:
    if problem not in _warned:
        _warned.add(problem)
        print(
            f"warning: ignoring [memory] in {site_config.path()}: {problem}",
            file=sys.stderr,
        )


def _note(text: str) -> None:
    if text not in _warned:
        _warned.add(text)
        print(f"note: {text}", file=sys.stderr)


def _number(
    parser: configparser.ConfigParser,
    key: str,
    default: float,
    low: float,
    high: float,
) -> float:
    try:
        value = parser.getfloat("memory", key, fallback=default)
    except ValueError as e:
        _warn(str(e))
        return default
    if not (math.isfinite(value) and low <= value <= high):
        _warn(f"{key} must be between {low:g} and {high:g}, not {value}")
        return default
    return value


def settings() -> Packing | None:
    """The measured or pooled mode's settings (pooled unless
    ``[memory] packing`` says otherwise), or None for the reserved
    count."""
    try:
        parser = site_config.load()
        mode = parser.get("memory", "packing", fallback=DEFAULT_MODE).strip()
    except configparser.Error as e:
        _warn(str(e))
        return None
    if mode not in MODES:
        _warn(f"packing must be one of {', '.join(MODES)}, not {mode!r}")
        return None
    if mode == "reserved":
        return None
    if mode == "measured" and host_ksm.running() is not True:
        _note(
            "[memory] packing = measured needs KSM, which is off on this "
            "host; using the reserved count"
        )
        return None
    pooled = mode == "pooled"
    base = Packing(
        hold=_number(parser, "packing_hold", DEFAULT_HOLD, 0.05, 1.0),
        cap=_number(
            parser,
            "packing_cap",
            DEFAULT_POOLED_CAP if pooled else DEFAULT_CAP,
            1.0,
            20.0,
        ),
        psi=_number(parser, "packing_psi", DEFAULT_PSI, 0.0, 100.0),
        vcpu_ratio=_number(
            parser,
            "packing_vcpu_ratio",
            DEFAULT_POOLED_VCPU_RATIO if pooled else DEFAULT_VCPU_RATIO,
            0.1,
            64.0,
        ),
        cpu_psi=_number(
            parser,
            "packing_cpu_psi",
            DEFAULT_POOLED_CPU_PSI if pooled else DEFAULT_CPU_PSI,
            0.0,
            100.0,
        ),
        mode=mode,
    )
    if not pooled:
        return base
    return replace(
        base,
        k=_number(parser, "packing_k", DEFAULT_K, 0.0, 10.0),
        foreign=_number(parser, "packing_foreign", DEFAULT_FOREIGN, 0.0, 1.0),
        others=(
            _number(parser, "packing_others", 0.0, 0.0, 1.0)
            if parser.has_option("memory", "packing_others")
            else None
        ),
        overcommit=_number(parser, "overcommit", 1.0, 1.0, 100.0),
        build_mb=int(
            _number(parser, "packing_build_mb", DEFAULT_BUILD_MB, 0, 1 << 22)
        ),
        react=_number(parser, "packing_react", DEFAULT_REACT, 0.0, 600.0),
        stagger=_number(parser, "packing_stagger", DEFAULT_STAGGER, 0.0, 600.0),
        soft_mb=_size(parser, "packing_soft"),
        hard_mb=_size(parser, "packing_hard"),
        kill_mb=_size(parser, "packing_kill"),
        pause=_number(parser, "packing_pause", DEFAULT_PAUSE, 0.0, 86400.0),
        evictions=int(
            _number(parser, "packing_evictions", DEFAULT_EVICTIONS, 0, 100)
        ),
        psi_hard=_number(parser, "packing_psi_hard", DEFAULT_PSI_HARD, 0, 100),
        swap_soft=_number(
            parser, "packing_swap_soft", DEFAULT_SWAP_SOFT, 0.0, 1e6
        ),
        cpu_target=_number(
            parser, "packing_cpu_target", DEFAULT_CPU_TARGET, 0.05, 1.0
        ),
    )


_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([mMgG]i?[bB]?|%)?")


def _size(parser: configparser.ConfigParser, key: str) -> int:
    """A line in MiB: MiB, NM, NG or N% of MemTotal; 0 when unset."""
    try:
        value = parser.get("memory", key, raw=True, fallback=None)
    except configparser.Error as e:
        _warn(str(e))
        return 0
    if value is None:
        return 0
    m = _SIZE_RE.fullmatch(value.strip())
    if m is None:
        _warn(f"{key} must be MiB, NM, NG or N%, not {value.strip()!r}")
        return 0
    number, unit = float(m.group(1)), (m.group(2) or "").lower()
    if unit == "%":
        return int(_meminfo_mb("MemTotal") * number / 100)
    if unit.startswith("g"):
        return int(number * 1024)
    return int(number)


def _meminfo_mb(key: str) -> int:
    if is_macos() and key == "MemTotal":
        return mac_host.sysctl_int("hw.memsize") >> 20
    try:
        for line in MEMINFO.read_text().splitlines():
            if line.startswith(key + ":"):
                return int(line.split()[1]) // 1024
    except (OSError, IndexError, ValueError):
        pass
    return 0


def pss_mb(pid: int) -> int | None:
    """*pid*'s proportional set size in MiB, or None if unreadable.  On
    macOS, which merges no pages, all it holds; a fork's pages that are
    still its template's belong to the page cache there."""
    if pid <= 0:
        return None
    if is_macos():
        return mac_host.held_mb(pid)
    try:
        text = Path(f"/proc/{pid}/smaps_rollup").read_text()
    except OSError:
        return None
    m = re.search(r"^Pss:\s+(\d+) kB", text, re.M)
    return int(m.group(1)) // 1024 if m else None


_pss: dict[int, tuple[float, int | None]] = {}
_pss_lock = threading.Lock()


def recent_pss_mb(pid: int) -> int | None:
    """pss_mb, or what this process read at most PSS_AGE_S ago."""
    with _pss_lock:
        at, held = _pss.get(pid, (-math.inf, None))
        if time.monotonic() - at > PSS_AGE_S:
            held = pss_mb(pid)
            _pss[pid] = (time.monotonic(), held)
        return held


def resident_mb(pid: int) -> int | None:
    """Memory a running QEMU holds, in MiB, or None if unknown.

    QEMU faults guest RAM in lazily, so a VM configured with 8G may be
    holding a fraction of that.  On Linux this is the resident set.  On
    macOS it is footprint(1)'s figure (mac_host.footprints), which counts
    the process's compressed pages too: the RSS leaves them out, so a
    guest the compressor had squeezed looked as if it had memory still to
    fault in, which the host's available figure had already taken off (on
    2026-12-02 each 4 GiB guest held about 700 MiB more than its RSS).
    Anyone may read it, unlike the PSS.
    """
    if pid <= 0:
        return None
    if is_macos():
        return mac_host.held_mb(pid)
    try:
        fields = Path(f"/proc/{pid}/statm").read_text().split()
        return int(fields[1]) * os.sysconf("SC_PAGE_SIZE") // (1 << 20)
    except (OSError, IndexError, ValueError):
        return None


def psi_some_avg10(path: Path | None = None) -> float | None:
    """Memory PSI's ``some avg10`` (or *path*'s), a percentage, or None."""
    try:
        text = (path or PSI_PATH).read_text()
    except OSError:
        return None
    m = re.search(r"^some avg10=([\d.]+)", text, re.M)
    return float(m.group(1)) if m else None


def cpu_psi_some_avg10() -> float | None:
    """CPU PSI's ``some avg10``, a percentage, or None."""
    return psi_some_avg10(CPU_PSI_PATH)


def cpu_ticks() -> tuple[int, int] | None:
    """The host's (busy, total) CPU ticks from /proc/stat, or None."""
    if is_macos():
        return mac_host.cpu_ticks()
    try:
        first = STAT.read_text().split("\n", 1)[0].split()
    except OSError:
        return None
    if not first or first[0] != "cpu":
        return None
    # user nice system idle iowait irq softirq steal; guest and
    # guest_nice are already counted in user and nice.
    ticks = [int(x) for x in first[1:9]]
    if len(ticks) < 5:
        return None
    total = sum(ticks)
    return total - ticks[3] - ticks[4], total


def cpu_busy(window: float = CPU_WINDOW_S) -> float | None:
    """The share of the host's CPU time spent busy over *window*
    seconds from now, or None when /proc/stat cannot say."""
    a = cpu_ticks()
    if a is None:
        return None
    time.sleep(window)
    b = cpu_ticks()
    if b is None or b[1] <= a[1]:
        return None
    return (b[0] - a[0]) / (b[1] - a[1])


def host_cpus() -> int:
    """The CPUs this process may run on, which its guests share."""
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def expected_mb(mem: int, unmerged: bool, packing: Packing) -> int:
    """What a guest of *mem* MiB is expected to hold at its peak."""
    return mem if unmerged else math.ceil(mem * packing.hold)


def growth_mb(mem: int, unmerged: bool, pid: int, packing: Packing) -> int:
    """What a running guest may still take beyond what it holds now."""
    held = pss_mb(pid) or resident_mb(pid) or 0
    return max(0, expected_mb(mem, unmerged, packing) - held)
