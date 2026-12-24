"""Time weighted job usage and the margin shared by pooled admission."""

from __future__ import annotations

import math
import os
import statistics
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import mac_host
from .host_setup import is_macos

ROOT = "root"
DATA = "data"
MEMORY = "memory"
CPU = "cpu"
RESOURCES = (ROOT, DATA, MEMORY, CPU)


@dataclass(frozen=True)
class Estimate:
    mean: float
    spread: float
    peak: float

    def row(self) -> list[float]:
        return [self.mean, self.spread, self.peak]

    @classmethod
    def of(cls, row: Any) -> Estimate | None:
        if (
            isinstance(row, list)
            and len(row) == 3
            and all(type(n) in (int, float) and 0 <= n <= 2**63 for n in row)
            and row[0] <= row[2]
        ):
            return cls(*row)
        return None


def pool_margin(variances: Iterable[float], k: float) -> float:
    return k * math.sqrt(math.fsum(variances))


def combined(jobs: list[Estimate]) -> Estimate:
    """Give each job equal weight, including its variation over time."""
    mean = statistics.fmean(job.mean for job in jobs)
    variance = statistics.fmean(
        job.spread**2 + (job.mean - mean) ** 2 for job in jobs
    )
    return Estimate(mean, math.sqrt(variance), max(job.peak for job in jobs))


def summarize(samples: list[dict[str, float]]) -> dict[str, Estimate]:
    """Summarize gauges and CPU rates over intervals with both samples."""
    out = {}
    for resource in RESOURCES:
        peak = max((p.get(resource, 0.0) for p in samples), default=0.0)
        intervals = []
        for a, b in zip(samples, samples[1:]):
            elapsed = b["t"] - a["t"]
            if elapsed <= 0 or resource not in b:
                continue
            end = b[resource]
            if resource == CPU:
                intervals.append((elapsed, end, 0.0))
            elif resource in a:
                start = a[resource]
                intervals.append(
                    (elapsed, (start + end) / 2, (end - start) ** 2 / 12)
                )
        duration = sum(dt for dt, _, _ in intervals)
        if duration:
            mean = sum(dt * value for dt, value, _ in intervals) / duration
            variance = (
                sum(
                    dt * (var + (value - mean) ** 2)
                    for dt, value, var in intervals
                )
                / duration
            )
            out[resource] = Estimate(min(peak, mean), math.sqrt(variance), peak)
    return out


def process_cpu(
    pids: list[int],
) -> tuple[tuple[tuple[int, str], ...], float] | None:
    """Process identities and cumulative user plus system CPU seconds."""
    if is_macos():
        return _process_cpu_macos(pids)
    identities = []
    ticks = 0
    try:
        for pid in pids:
            stat = (
                Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            )
            identities.append((pid, stat[19]))
            ticks += int(stat[11]) + int(stat[12])
    except (OSError, IndexError, ValueError):
        return None
    return tuple(identities), ticks / os.sysconf("SC_CLK_TCK")


def _process_cpu_macos(
    pids: list[int],
) -> tuple[tuple[tuple[int, str], ...], float] | None:
    identities = []
    seconds = 0.0
    for pid in pids:
        start, used = mac_host.started(pid), mac_host.cpu_seconds(pid)
        if start is None or used is None:
            return None
        identities.append((pid, f"{start[0]}.{start[1]:06d}"))
        seconds += used
    return tuple(identities), seconds
