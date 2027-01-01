"""This host's /proc/meminfo, and a Mac's memory.

The one reader.  It is below every module that holds something against
these figures: host_memory, which most ask, imports some of them.
"""

from __future__ import annotations

import platform
from pathlib import Path

MEMINFO = Path("/proc/meminfo")


def read(key: str) -> int | None:
    """*key* in bytes, or None where it cannot be read (macOS)."""
    try:
        for line in MEMINFO.read_text().splitlines():
            if line.startswith(f"{key}:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def total() -> int | None:
    """What the host has, in bytes, on macOS too."""
    if platform.system() != "Darwin":
        return read("MemTotal")
    from . import mac_host

    try:
        return mac_host.sysctl_int("hw.memsize")
    except OSError:
        return None
