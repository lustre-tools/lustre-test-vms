"""``refusals.jsonl`` in the VM directory: every VM or cluster this host
refused, or kept waiting a minute or more, for want of memory or CPU.

One JSON object a line, for whoever asks how often that happens and what
held the host then:

- ``at`` (epoch seconds), ``vms``, ``mem_mb`` (their ``-m`` together),
  ``owner``;
- ``reason``: ``memory``, ``cpu``, ``share`` or ``line`` (room held for an
  earlier command), and ``message``, what the user was told;
- ``waited_s``, and ``started``: whether it got its room in the end;
- ``running``: each running ltvm guest's ``name``, ``mem_mb``,
  ``held_mb``, ``swapped_mb``, ``age_s`` and ``cpu_s`` (what its QEMU has
  burned since it started), which tell the idle ones.

A suite queue's guests are left out, since a queue always waits.  The
file is only a record: whatever goes wrong with it is ignored.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import mem_pool, resource_estimate, vm_state

NAME = "refusals.jsonl"
# A shorter wait that ended in a start is not worth a line.
LONG_WAIT_S = 60
# Past this the older half goes.
MAX_BYTES = 8 << 20


def path() -> Path:
    return vm_state.VM_DIR / NAME


def note(
    vms: Iterable[str],
    mem_mb: int,
    owner: str | None,
    reason: str,
    message: str,
    *,
    waited_s: float = 0.0,
    started: bool = False,
) -> None:
    """Record that *vms* were refused, or *started* after *waited_s*."""
    if started and waited_s < LONG_WAIT_S:
        return
    try:
        _append(
            {
                "at": round(time.time()),
                "vms": list(vms),
                "mem_mb": mem_mb,
                "owner": owner or "",
                "reason": reason,
                "message": message,
                "waited_s": round(waited_s),
                "started": started,
                "running": _running(),
            }
        )
    except (OSError, ValueError):
        pass


def _running() -> list[dict[str, Any]]:
    from . import admission

    counters = mem_pool.ksm_counters()
    now = time.time()
    out = []
    for vm in admission._memory_vms():
        if not vm.pid:
            continue
        since = mem_pool.started(vm.pid)
        cpu = resource_estimate.process_cpu([vm.pid])
        out.append(
            {
                "name": vm.name,
                "mem_mb": vm.mem,
                "held_mb": mem_pool.held_mb(vm.pid, counters),
                "swapped_mb": mem_pool.swapped_mb(vm.pid, counters),
                "age_s": None if since is None else round(now - since),
                "cpu_s": None if cpu is None else round(cpu[1]),
            }
        )
    return out


def _open(p: Path) -> int:
    flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW
    try:
        # Without O_CREAT: fs.protected_regular refuses that on another
        # user's file in a sticky directory.
        return os.open(p, flags)
    except FileNotFoundError:
        fd = os.open(p, flags | os.O_CREAT, 0o666)
        os.fchmod(fd, 0o666)
        return fd


def _append(entry: dict[str, Any]) -> None:
    line = json.dumps(entry).encode() + b"\n"
    with os.fdopen(_open(path()), "r+b") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        size = f.seek(0, os.SEEK_END)
        if size > MAX_BYTES:
            f.seek(size - MAX_BYTES // 2)
            f.readline()
            kept = f.read()
            f.truncate(0)
            line = kept + line
        f.write(line)
