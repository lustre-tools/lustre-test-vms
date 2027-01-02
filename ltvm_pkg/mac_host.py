"""What pooled packing reads of a macOS host, where Linux reads /proc.

The figures come from the Mach host statistics and libproc, through
ctypes: admission and the queue's watcher read them every few seconds,
and a vm_stat, ps or top each time would cost more than the answer.

``kern.memorystatus_level``, the kernel's own "percentage available",
is no use for packing.  It counts every page that is neither wired nor
in the compressor, so the memory programs and guests hold counts as
available, since it could be compressed: 57% of a 24 GiB Mac with 6 GiB
unused (2026-12-23).  ``available_mb`` is what can be had without
compressing or swapping anything: free pages, the file cache and
purgeable memory, the counterpart of Linux's MemAvailable.
"""

from __future__ import annotations

import ctypes
import functools
import math
import os
import re
import struct
import subprocess
import threading
import time
from collections.abc import Iterable
from typing import Any

_PROCESSOR_CPU_LOAD_INFO = 2
_HOST_VM_INFO64 = 4
# struct vm_statistics64 (<mach/vm_statistics.h>), in the order it has
# been in since macOS 10.9; later versions only add to its end.
_VM_STATS = struct.Struct("=4I9Q2I4Q4IQ")
_VM_FIELDS = (
    "free active inactive wire "
    "zero_fill reactivations pageins pageouts faults cow lookups hits purges "
    "purgeable speculative "
    "decompressions compressions swapins swapouts "
    "compressor throttled external internal "
    "uncompressed_in_compressor"
).split()

_PROC_PIDTBSDINFO = 3
# struct proc_bsdinfo (<sys/proc_info.h>).
_BSDINFO = struct.Struct("=12I16s32s5IiQQ")
_PROC_ALL_PIDS = 1
_CTL_KERN = 1
_KERN_PROCARGS2 = 49
_PATH_MAX = 4096

_RUSAGE_INFO_V0 = 0
# struct rusage_info_v0 (<sys/resource.h>): a 16-byte uuid, then ten
# uint64_t, of which user and system time are the first two (in Mach
# ticks).
_RUSAGE = struct.Struct("=16s10Q")


@functools.cache
def _libc() -> Any:
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    lib.mach_host_self.restype = ctypes.c_uint
    return lib


@functools.cache
def _host_port() -> int:
    # One per process: each mach_host_self() call adds a reference.
    return int(_libc().mach_host_self())


@functools.cache
def _seconds_per_tick() -> float:
    class Timebase(ctypes.Structure):
        _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]

    tb = Timebase()
    _libc().mach_timebase_info(ctypes.byref(tb))
    return float(tb.numer) / float(tb.denom or 1) / 1e9


def vm_stats() -> dict[str, int] | None:
    """The host's page counts, or None."""
    buf = ctypes.create_string_buffer(1024)
    count = ctypes.c_uint32(len(buf) // 4)
    rc = _libc().host_statistics64(
        _host_port(), _HOST_VM_INFO64, buf, ctypes.byref(count)
    )
    if rc != 0 or count.value * 4 < _VM_STATS.size:
        return None
    return dict(zip(_VM_FIELDS, _VM_STATS.unpack_from(buf)))


def sysctl_int(name: str) -> int:
    """An integer sysctl; OSError when there is none."""
    value = ctypes.c_uint64(0)
    size = ctypes.c_size_t(8)
    rc = _libc().sysctlbyname(
        name.encode(), ctypes.byref(value), ctypes.byref(size), None, 0
    )
    if rc != 0:
        raise OSError(ctypes.get_errno(), f"sysctl {name}")
    return value.value


def available_mb(total_mb: int) -> int | None:
    """MiB of *total_mb* the host can hand out without compressing or
    swapping: all but what is wired, anonymous or in the compressor,
    and the purgeable part of the anonymous memory."""
    s = vm_stats()
    if s is None:
        return None
    held = s["wire"] + s["internal"] + s["compressor"] - s["purgeable"]
    return max(0, total_mb - (held * os.sysconf("SC_PAGE_SIZE") >> 20))


def swapped_out() -> int:
    """Pages written to swap since boot."""
    s = vm_stats()
    return s["swapouts"] if s else 0


def cpu_ticks() -> tuple[int, int] | None:
    """The host's (busy, total) CPU ticks since boot, or None.

    Summed over the CPUs: the kernel serves the host's own sum
    (HOST_CPU_LOAD_INFO) from a cache that stands still for most of a
    second at a time, longer than some callers' window."""
    lib = _libc()
    cpus = ctypes.c_uint32(0)
    info = ctypes.POINTER(ctypes.c_uint32)()
    count = ctypes.c_uint32(0)
    rc = lib.host_processor_info(
        _host_port(),
        _PROCESSOR_CPU_LOAD_INFO,
        ctypes.byref(cpus),
        ctypes.byref(info),
        ctypes.byref(count),
    )
    if rc != 0:
        return None
    ticks = info[: count.value]
    lib.vm_deallocate(
        ctypes.c_uint.in_dll(lib, "mach_task_self_"),
        ctypes.cast(info, ctypes.c_void_p),
        ctypes.c_size_t(count.value * 4),
    )
    # user, system, idle, nice for each CPU.
    total, idle = sum(ticks), sum(ticks[2::4])
    return total - idle, total


def pids() -> list[int]:
    """Every process on the host."""
    lib = _libc()
    need = lib.proc_listpids(_PROC_ALL_PIDS, 0, None, 0)
    if need <= 0:
        return []
    buf = (ctypes.c_int * (need // 4 + 64))()
    got = lib.proc_listpids(_PROC_ALL_PIDS, 0, buf, ctypes.sizeof(buf))
    return [p for p in buf[: max(0, got) // 4] if p > 0]


def exe(pid: int) -> str:
    """The path of *pid*'s program (any user's), or ""."""
    buf = ctypes.create_string_buffer(_PATH_MAX)
    n = _libc().proc_pidpath(pid, buf, _PATH_MAX)
    return buf.raw[:n].decode(errors="replace") if n > 0 else ""


def _args_and_env(pid: int) -> tuple[list[bytes], list[bytes]]:
    """*pid*'s command line and its environment when it was started, both
    empty for another user's process and for one that is gone."""
    lib = _libc()
    mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, pid)
    size = ctypes.c_size_t(0)
    if lib.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0:
        return [], []
    buf = ctypes.create_string_buffer(size.value)
    if lib.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return [], []
    # argc, the program's path, NUL padding, argv, then the environment.
    raw = buf.raw[: size.value]
    if len(raw) < 4:
        return [], []
    argc = int.from_bytes(raw[:4], "little")
    rest = raw[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0")
    return rest[:argc], rest[argc:]


def argv(pid: int) -> list[str]:
    """*pid*'s command line, or [] (another user's process, or gone)."""
    return [a.decode(errors="replace") for a in _args_and_env(pid)[0]]


def started_with(pid: int, variable: str) -> bool:
    """Whether *pid* was started with *variable* ("NAME=value") in its
    environment.  False for another user's process."""
    return variable.encode() in _args_and_env(pid)[1]


def started(pid: int) -> tuple[int, int] | None:
    """When *pid* started: (epoch seconds, microseconds), or None."""
    buf = ctypes.create_string_buffer(_BSDINFO.size)
    n = _libc().proc_pidinfo(
        pid, _PROC_PIDTBSDINFO, ctypes.c_uint64(0), buf, _BSDINFO.size
    )
    if n != _BSDINFO.size:
        return None
    sec, usec = _BSDINFO.unpack(buf.raw)[-2:]
    return sec, usec


def _rusage(pid: int) -> tuple[int, ...] | None:
    buf = ctypes.create_string_buffer(_RUSAGE.size)
    if pid <= 0 or _libc().proc_pid_rusage(pid, _RUSAGE_INFO_V0, buf) != 0:
        return None
    return _RUSAGE.unpack(buf.raw)[1:]


# What the QEMUs held when they were last asked about, and when that was.
_held: tuple[float, dict[int, int | None]] = (-math.inf, {})
_held_lock = threading.Lock()
HELD_AGE_S = 3.0
_FOOTPRINT = "/usr/bin/footprint"
_FOOTPRINT_LINE = re.compile(r"\[(\d+)\]:.*?Footprint: (\d+) B\b")


def footprints(which: Iterable[int]) -> dict[int, int]:
    """MiB each of the processes *which* holds, its compressed pages
    included; those of other users and those that are gone are left out.

    From footprint(1), which adds up the process's memory by VM object.
    The kernel's own total (phys_footprint: proc_pid_rusage, top,
    Activity Monitor) counts guest memory once for QEMU's mapping and
    again for the guest's, and does not take off what QEMU gave back.
    When two forks exited, the host regained 963 and 633 MiB: this had
    said 989 and 650, footprint's default mode 846 and 497, and
    phys_footprint 1664 and 1006.
    """
    pids = [str(p) for p in which if p > 0]
    if not pids:
        return {}
    argv = [_FOOTPRINT, "--vmObjectDirty", "--noCategories", "-f", "bytes"]
    for pid in pids:
        argv += ["-p", pid]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return {}
    return {
        int(pid): int(held) >> 20
        for pid, held in _FOOTPRINT_LINE.findall(r.stdout)
    }


def held_mb(pid: int) -> int | None:
    """What *pid* holds in MiB, or None.  Every QEMU is asked about at
    once (0.15 s for five) and the answers kept for HELD_AGE_S."""
    global _held
    if pid <= 0:
        return None
    with _held_lock:
        at, held = _held
        if time.monotonic() - at > HELD_AGE_S or pid not in held:
            asked = {pid, *qemus()}
            # An unreadable one is remembered too, so that a tool that
            # fails or hangs is not run again for every guest.
            held = dict.fromkeys(asked) | footprints(asked)
            _held = (time.monotonic(), held)
        return held.get(pid)


def qemus() -> set[int]:
    """The pid of every QEMU on the host, any user's."""
    return {
        p
        for p in pids()
        if os.path.basename(exe(p)).startswith(("qemu-system", "qemu-kvm"))
    }


def cpu_seconds(pid: int) -> float | None:
    """The user and system time *pid* has used, or None."""
    usage = _rusage(pid)
    return (usage[0] + usage[1]) * _seconds_per_tick() if usage else None
