"""Recent resource usage alongside the suite queue timing history."""

from __future__ import annotations

import fcntl
import json
import math
import os
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from . import disk_floor, resource_estimate, suite_plan, suite_shape
from .disk_floor import Growth
from .host_setup import is_macos

KEEP = 64
JOB_SAMPLES = "resource_samples"
ORDINARY = "ordinary"
FORK = "fork"
TEMPLATE = "template"


def queue_memory(
    spec: dict[str, Any], cfg: dict[str, Any], kind: str
) -> resource_estimate.Estimate | None:
    """PSS, including resident template pages, for standard queue guests.

    On macOS those pages are file cache, and nothing is merged: what the
    guests held there while mem_pool.MAC_PRIORS were measured.
    """
    cluster = spec["kind"] == suite_shape.CLUSTER
    nodes, _, memory = suite_shape.size(spec)
    if (
        not 1536 <= memory / nodes <= 2560
        or suite_shape.on_zfs(cfg, spec)
        # The RAM is a shared memfd.
        or spec.get("rdma")
        or cfg.get("no_ksm")
        or cfg.get("cluster_create_opts" if cluster else "create_opts")
        or suite_shape.uses_snapshots(cfg, spec)
    ):
        return None
    mean, spread = {
        ORDINARY: (530, 225) if cluster else (720, 240),
        FORK: (400, 100) if cluster else (680, 260),
        TEMPLATE: (1152, 180),
    }[kind]
    if is_macos():
        # A template is a guest still booting, deploying and mounting; its
        # shared RAM is not given back.
        mean, spread = {
            True: (450, 100) if kind == TEMPLATE else (530, 190),
            False: (1550, 100) if kind == TEMPLATE else (940, 300),
        }[cluster]
    return resource_estimate.Estimate(
        mean * nodes, spread * math.sqrt(nodes), memory
    )


def queue_prior(
    spec: dict[str, Any], cfg: dict[str, Any]
) -> dict[str, resource_estimate.Estimate]:
    """Cold forecasts for the standard sparse ldiskfs queue layouts."""
    cluster = spec["kind"] == suite_shape.CLUSTER
    opts = cfg.get("cluster_create_opts" if cluster else "create_opts")
    size = disk_floor.disk_size(spec)
    if (
        opts
        or cfg.get("disk_size")
        or cfg.get("root_size")
        or suite_shape.on_zfs(cfg, spec)
        or spec.get("nvme")
        or size > 5 * disk_floor.GIB
        or suite_shape.uses_snapshots(cfg, spec)
    ):
        return {}
    nodes = suite_shape.size(spec)[0]
    disks = disk_floor.data_disks(spec)
    mib = disk_floor.MIB
    # Review roots clustered around 440 MiB per node. Formatted target
    # allocation grows with disk size, even in the absence of test I/O.
    root = 512 * mib * nodes
    data = disks * min(size, 64 * mib + size * 0.14)
    return {
        resource_estimate.ROOT: resource_estimate.Estimate(
            root, 128 * mib * math.sqrt(nodes), root
        ),
        resource_estimate.DATA: resource_estimate.Estimate(
            data, max(128 * mib, size * 0.04) * math.sqrt(disks), data
        ),
    }


def fork_prior(spec: dict[str, Any]) -> dict[str, resource_estimate.Estimate]:
    nodes = suite_shape.size(spec)[0]

    def disk(mean: int, spread: int, peak: int) -> resource_estimate.Estimate:
        m = disk_floor.MIB
        return resource_estimate.Estimate(
            mean * m, spread * m, max(mean, peak) * m
        )

    return {
        resource_estimate.ROOT: disk(32 * nodes, 32, 128),
        resource_estimate.DATA: (
            disk(192, 192, 1152) if nodes == 1 else disk(32 * nodes, 64, 512)
        ),
    }


def profile(spec: dict[str, Any], cfg: dict[str, Any]) -> str:
    """Use the actual shape settings so two queue defaults do not mix."""
    shape = {k: v for k, v in spec.items() if k != "lustre_tree"}
    # Left out when unset: profiles recorded before a setting have none.
    for key, unset in (("zfs", 0), ("numa", 1), ("cgroup1", 0), ("rdma", 0)):
        if shape.get(key, unset) == unset:
            shape.pop(key, None)
    if suite_shape.uses_snapshots(cfg, spec):
        shape["snapshots"] = True
    cluster = shape["kind"] == suite_shape.CLUSTER
    opts = cfg.get("cluster_create_opts" if cluster else "create_opts") or []
    return json.dumps(
        [
            shape,
            cfg.get("target"),
            cfg.get("root_size"),
            cfg.get("disk_size"),
            bool(cfg.get("zfs")),
            bool(cfg.get("image_lustre")),
            opts,
        ],
        sort_keys=True,
        separators=(",", ":"),
    )


def _budget(values: Iterable[int], margin: int) -> int:
    ordered = sorted(values)
    p95 = ordered[math.ceil(0.95 * len(ordered)) - 1]
    return p95 + max((p95 + 3) // 4, margin)


class History:
    """Bounded shape and suite samples beside the queue's timing store."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or suite_plan.timings_path().with_suffix(".disk.json")
        self.samples: dict[str, Any] = {}
        self._stamp: tuple[int, int] | None = None
        self._refresh()

    def _refresh(self) -> None:
        try:
            st = self.path.stat()
        except OSError:
            self.samples = {}
            self._stamp = None
            return
        stamp = (st.st_ino, st.st_mtime_ns)
        if stamp != self._stamp:
            self.samples = self._load()
            self._stamp = stamp

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def estimate(self, key: str, suites: Iterable[str]) -> Growth | None:
        self._refresh()
        groups = self.samples.get(key, {})
        if not isinstance(groups, dict):
            return None
        budgets = []
        for suite in ("", *suites):
            rows = groups.get(suite, [])
            if not isinstance(rows, list):
                continue
            good = [
                row
                for row in rows
                if isinstance(row, list)
                and len(row) == 2
                and all(type(n) is int and n >= 0 for n in row)
                and row[0] > 0
            ]
            if good:
                budgets.append(
                    Growth(
                        _budget((row[0] for row in good), 256 * disk_floor.MIB),
                        _budget((row[1] for row in good), 128 * disk_floor.MIB),
                    )
                )
        if not budgets:
            return None
        return Growth(
            max(b.root for b in budgets), max(b.data for b in budgets)
        )

    def forecast(
        self, key: str, suites: Iterable[str], *, kind: str = ORDINARY
    ) -> dict[str, resource_estimate.Estimate]:
        """Read usage by suite, falling back to the shape in the same kind."""
        self._refresh()
        shapes = self.samples.get(JOB_SAMPLES, {})
        shape = shapes.get(key, {}) if isinstance(shapes, dict) else {}
        groups = shape.get(kind, {}) if isinstance(shape, dict) else {}
        if not isinstance(groups, dict):
            return {}
        suites = tuple(suites) or ("",)
        out = {}
        for resource in resource_estimate.RESOURCES:

            def jobs(suite: str) -> list[resource_estimate.Estimate]:
                rows = groups.get(suite, [])
                return (
                    [
                        estimate
                        for row in rows
                        if isinstance(row, dict)
                        and (
                            estimate := resource_estimate.Estimate.of(
                                row.get(resource)
                            )
                        )
                        is not None
                    ]
                    if isinstance(rows, list)
                    else []
                )

            fallback = jobs("")
            estimates = [
                resource_estimate.combined(samples)
                for suite in suites
                if (samples := jobs(suite) or fallback)
            ]
            if estimates:
                out[resource] = resource_estimate.Estimate(
                    max(e.mean for e in estimates),
                    max(e.spread for e in estimates),
                    max(e.peak for e in estimates),
                )
        return out

    def record_job(
        self,
        key: str,
        suite: str,
        usage: dict[str, resource_estimate.Estimate],
        *,
        kind: str = ORDINARY,
        legacy_peak: Growth | None = None,
    ) -> None:
        if not usage and legacy_peak is None:
            return

        def update(data: dict[str, Any]) -> None:
            if usage:
                row = {
                    metric: estimate.row() for metric, estimate in usage.items()
                }
                groups = self._group(self._group(data, JOB_SAMPLES), key)
                self._append(self._group(groups, kind), suite, row)
            if legacy_peak is not None:
                self._append(
                    self._group(data, key),
                    suite,
                    [legacy_peak.root, legacy_peak.data],
                )

        self._save(update)

    def record(self, key: str, suite: str, peak: Growth) -> None:
        def update(data: dict[str, Any]) -> None:
            self._append(self._group(data, key), suite, [peak.root, peak.data])

        self._save(update)

    @staticmethod
    def _group(data: dict[str, Any], key: str) -> dict[str, Any]:
        group = data.get(key)
        if not isinstance(group, dict):
            group = data[key] = {}
        return group

    @staticmethod
    def _append(groups: dict[str, Any], suite: str, row: Any) -> None:
        for name in {"", suite}:
            rows = groups.get(name)
            if not isinstance(rows, list):
                rows = []
            groups[name] = (rows + [row])[-KEEP:]

    def _save(self, update: Callable[[dict[str, Any]], None]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._load()
            update(data)
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}")
            try:
                tmp.write_text(json.dumps(data, separators=(",", ":")))
                tmp.replace(self.path)
            finally:
                tmp.unlink(missing_ok=True)
            self.samples = data
            self._stamp = None
