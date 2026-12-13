"""``[memory] packing = measured``: admit guests by the memory they hold.

By default (``packing = reserved``) ``create`` and ``start`` count each
running guest at its ``-m``, which ``[memory] overcommit`` may stretch,
and the live check takes what every guest may still fault in, so a
host holds a guest for every ``-m`` it can see coming.  A developer's
machine wants that.  A host that does nothing but run test guests (a
CI host, Sookie) holds far more of them: with KSM a rocky9 guest
running sanity holds a third to a half of its ``-m``
(plans/ltvm-test-time/research/free-page-reporting.md in the design
docs).

The hold is what KSM leaves, so measured mode needs KSM running and
uses the reserved count without it.  In measured mode:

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
  (``qemu_run.live_admits``).
- Nothing is admitted while the host is short of memory: memory PSI's
  ``some avg10`` above ``packing_psi`` percent.  The kernel's reclaim
  shows there well before the OOM killer runs.
- Packed by memory, a host runs more guests than it has cores, so the
  running guests' vCPUs together may be at most ``packing_vcpu_ratio``
  times the host's CPUs, and nothing is admitted while CPU PSI's
  ``some avg10`` is above ``packing_cpu_psi`` (``qemu_run._cpu_shortfall``).

Linux only: macOS keeps the reserved count.
"""

from __future__ import annotations

import configparser
import math
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from . import host_ksm, site_config
from .host_setup import is_macos

MODES = ("reserved", "measured")
# Defaults from the 2026-12-13 measurements: a guest's PSS while its
# tests ran was at most about HOLD of its -m in nearly every sample,
# and tests slowed once vCPUs passed the host's CPUs.
DEFAULT_HOLD = 0.5
DEFAULT_CAP = 3.0
DEFAULT_PSI = 5.0
DEFAULT_VCPU_RATIO = 1.0
DEFAULT_CPU_PSI = 5.0

PSI_PATH = Path("/proc/pressure/memory")
CPU_PSI_PATH = Path("/proc/pressure/cpu")

_warned: set[str] = set()


@dataclass(frozen=True)
class Packing:
    hold: float
    cap: float
    psi: float
    vcpu_ratio: float = DEFAULT_VCPU_RATIO
    cpu_psi: float = DEFAULT_CPU_PSI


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
    """The measured mode's settings, or None for the reserved count."""
    if is_macos():
        return None
    parser = configparser.ConfigParser()
    try:
        parser.read(site_config.path())
        mode = parser.get("memory", "packing", fallback="reserved").strip()
    except configparser.Error as e:
        _warn(str(e))
        return None
    if mode not in MODES:
        _warn(f"packing must be one of {', '.join(MODES)}, not {mode!r}")
        return None
    if mode != "measured":
        return None
    if host_ksm.running() is not True:
        _note(
            "[memory] packing = measured needs KSM, which is off on this "
            "host; using the reserved count"
        )
        return None
    return Packing(
        hold=_number(parser, "packing_hold", DEFAULT_HOLD, 0.05, 1.0),
        cap=_number(parser, "packing_cap", DEFAULT_CAP, 1.0, 20.0),
        psi=_number(parser, "packing_psi", DEFAULT_PSI, 0.0, 100.0),
        vcpu_ratio=_number(
            parser, "packing_vcpu_ratio", DEFAULT_VCPU_RATIO, 0.1, 64.0
        ),
        cpu_psi=_number(parser, "packing_cpu_psi", DEFAULT_CPU_PSI, 0.0, 100.0),
    )


def pss_mb(pid: int) -> int | None:
    """*pid*'s proportional set size in MiB, or None if unreadable."""
    if pid <= 0:
        return None
    try:
        text = Path(f"/proc/{pid}/smaps_rollup").read_text()
    except OSError:
        return None
    m = re.search(r"^Pss:\s+(\d+) kB", text, re.M)
    return int(m.group(1)) // 1024 if m else None


def rss_mb(pid: int) -> int | None:
    """*pid*'s resident set in MiB: anyone may read it, unlike its PSS."""
    if pid <= 0:
        return None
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
    held = pss_mb(pid) or rss_mb(pid) or 0
    return max(0, expected_mb(mem, unmerged, packing) - held)
