"""Recent suite queue disk allocations, in bytes of host space."""

from __future__ import annotations

import fcntl
import json
import math
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import disk_floor, suite_plan, suite_shape
from .disk_floor import Growth

KEEP = 64


def profile(spec: dict[str, Any], cfg: dict[str, Any]) -> str:
    """Use the actual shape settings so two queue defaults do not mix."""
    shape = {k: v for k, v in spec.items() if k != "lustre_tree"}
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
        self.samples = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def estimate(self, key: str, suites: Iterable[str]) -> Growth | None:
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

    def record(self, key: str, suite: str, peak: Growth) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._load()
            groups = data.get(key)
            if not isinstance(groups, dict):
                groups = data[key] = {}
            for name in ("", suite):
                rows = groups.get(name)
                if not isinstance(rows, list):
                    rows = []
                groups[name] = (rows + [[peak.root, peak.data]])[-KEEP:]
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}")
            try:
                tmp.write_text(json.dumps(data, separators=(",", ":")))
                tmp.replace(self.path)
            finally:
                tmp.unlink(missing_ok=True)
            self.samples = data
