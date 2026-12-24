"""Why a suite queue's ``ltvm create`` waited before QEMU started.

The queue runs create with ENV naming a file; launch_qemu appends a
line there each time the reason it holds a node back changes (host
memory, host CPUs, fair share) and once more when it stops holding it,
so the queue can say how long its machine waited, and for what.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

ENV = "LTVM_LAUNCH_WAITS"


def note(vm: str, reason: str | None) -> None:
    """Record that *vm*'s launch is now held for *reason* (None: no
    longer held), when the caller asked for a record."""
    path = os.environ.get(ENV)
    if not path:
        return
    line = json.dumps({"vm": vm, "reason": reason, "at": time.time()})
    try:
        with open(path, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _union(spans: list[tuple[float, float]]) -> float:
    total = 0.0
    end = float("-inf")
    for a, b in sorted(spans):
        if b <= end:
            continue
        total += b - max(a, end)
        end = b
    return total


def read(path: Path) -> tuple[dict[str, float], str | None]:
    """Seconds held per reason, counted while any node was held for it,
    and the reason a node is held for now (None when none is)."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return {}, None
    spans: dict[str, list[tuple[float, float]]] = {}
    held: dict[str, tuple[str, float]] = {}
    for line in lines:
        try:
            e = json.loads(line)
            vm, at, reason = str(e["vm"]), float(e["at"]), e.get("reason")
        except (ValueError, KeyError, TypeError):
            continue
        prev = held.pop(vm, None)
        if prev is not None:
            spans.setdefault(prev[0], []).append((prev[1], at))
        if reason:
            held[vm] = (str(reason), at)
    current = min(held.values(), key=lambda h: h[1])[0] if held else None
    return {r: _union(s) for r, s in spans.items()}, current
