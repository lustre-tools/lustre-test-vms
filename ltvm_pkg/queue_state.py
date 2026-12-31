"""A suite queue's state: queue.json in memory, and the queries and
changes that every part of the runner makes of it.
"""

from __future__ import annotations

import errno
import os
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import queue_base, queue_share, suite_shape
from .queue_base import LOG, STATE, machine_caps, machine_name
from .queue_job import Job, dumps
from .queue_ops import Ops

if TYPE_CHECKING:
    from .queue_watch import DiskWatch, QueueWatch


class QueueState:
    """The state dict and the lock that guards it.  A thread that changes
    the state holds the lock, and saves before it acts on the change."""

    def __init__(
        self,
        qdir: Path,
        state: dict[str, Any],
        ops: Ops,
        use_json: bool = False,
    ) -> None:
        self.qdir = qdir
        self.state = state
        self.ops = ops
        self.use_json = use_json
        self.lock = threading.RLock()
        self.sleep = time.sleep
        ops.on_child = self.note_child
        for rec in state.get("vms") or []:
            ops.kinds[rec["name"]] = self.kind_of(
                str(rec.get("shape") or "single")
            )
        # Set when the runner stops: workers change nothing after it, so
        # the state the runner saved last is what --resume reads.
        self.stopping = False
        # The memory watcher, under [memory] packing = pooled.
        self.watch: QueueWatch | None = None
        # The queue's entry in the host's queue registry (queue_share),
        # while the runner runs under pooled packing.
        self.registration: queue_share.Held | None = None
        # Free disk space (DiskWatch), while the runner runs.
        self.disk: DiskWatch | None = None
        # Set while the state could not be written (a full filesystem):
        # the next save tries again.
        self.unsaved = False
        self._log_failed = False

    @property
    def cfg(self) -> dict[str, Any]:
        cfg: dict[str, Any] = self.state["config"]
        return cfg

    def jobs(self) -> list[Job]:
        jobs: list[Job] = self.state["jobs"]
        return jobs

    def log(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        with self.lock:
            print(
                line,
                file=sys.stderr if self.use_json else sys.stdout,
                flush=True,
            )
            try:
                with open(self.qdir / LOG, "a") as f:
                    f.write(line + "\n")
                self._log_failed = False
            except OSError as e:
                if e.errno != errno.ENOSPC:
                    raise
                if not self._log_failed:
                    self._log_failed = True
                    print(
                        f"{time.strftime('%H:%M:%S')} cannot write "
                        f"{self.qdir / LOG}: {e.strerror}",
                        file=sys.stderr,
                        flush=True,
                    )

    def save(self, force: bool = False) -> bool:
        """Write the state.  Every change to it is made under self.lock,
        which this holds while it serializes."""
        with self.lock:
            if self.stopping and not force:
                return False
            text = dumps(self.state)
            tmp = self.qdir / f".{STATE}.tmp"
            try:
                with open(tmp, "w") as f:
                    f.write(text)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.qdir / STATE)
            except OSError as e:
                if e.errno != errno.ENOSPC:
                    raise
                # Keep going on the state in memory: the next save
                # writes it all, and a half-written temp file must not
                # hold the space it needs.
                tmp.unlink(missing_ok=True)
                if not self.unsaved:
                    self.unsaved = True
                    self.log(f"cannot write {self.qdir / STATE}: {e.strerror}")
                return False
            if self.unsaved:
                self.unsaved = False
                self.log(f"{STATE} written again")
            return True

    def vm_name(self, idx: int) -> str:
        return machine_name(self.cfg["prefix"], False, idx)

    def cluster_name(self, idx: int) -> str:
        return machine_name(self.cfg["prefix"], True, idx)

    def machine_name(self, kind: str, idx: int) -> str:
        if kind == suite_shape.CLUSTER:
            return self.cluster_name(idx)
        return self.vm_name(idx)

    def kind_of(self, shape: str) -> str:
        return str(self.ops.spec(shape)["kind"])

    def max_of(self, kind: str) -> int:
        return machine_caps(self.cfg).get(kind, len(self.jobs()))

    def planned_vcpus(self, shape: str) -> int:
        _, vcpus, _ = suite_shape.size(self.ops.spec(shape))
        if shape in self.cfg.get("timewarp_shapes", ()):
            return int(self.cfg.get("timewarp_vcpus") or vcpus)
        return vcpus

    def timewarp_key(self, suite: str, shape: str, vcpus: int) -> str:
        spec = self.ops.spec(shape)
        fs = "zfs" if suite_shape.on_zfs(self.cfg, spec) else "ldiskfs"
        warp = shape in self.cfg.get("timewarp_shapes", ()) or (
            self.cfg.get("timewarp") and "timewarp_shapes" not in self.cfg
        )
        return "|".join(
            (
                fs,
                self.ops.target_of(spec) or "",
                suite_shape.tag(spec, self.cfg),
                str(vcpus),
                str(bool(warp)),
                suite,
            )
        )

    def shape_of(self, vm: str) -> str:
        """The shape of the machine of that name, by its last record."""
        for rec in reversed(self.state["vms"]):
            if rec["name"] == vm:
                return str(rec.get("shape") or "single")
        return "single"

    def live_record(self, vm: str) -> dict[str, Any] | None:
        for rec in reversed(self.state["vms"]):
            if rec["name"] == vm and rec["destroyed"] is None:
                r: dict[str, Any] = rec
                return r
        return None

    def index_of(self, vm: str) -> int:
        for rec in reversed(self.state["vms"]):
            if rec["name"] == vm:
                return int(rec["index"])
        raise KeyError(vm)

    def vm_record(
        self, vm: str, idx: int, shape: str = "single"
    ) -> dict[str, Any]:
        with self.lock:
            rec: dict[str, Any] = {
                "name": vm,
                "index": idx,
                "shape": shape,
                "kind": self.kind_of(shape),
                "nodes": suite_shape.size(self.ops.spec(shape))[0],
                "created": queue_base.now(),
                "booted": None,
                "up": None,
                "destroyed": None,
                "vcpus": None,
                "mem": None,
                "result": "creating",
                "waiting": None,
                "waits": {},
            }
            self.state["vms"].append(rec)
            self.save()
            return rec

    def not_made(
        self, rec: dict[str, Any], *, result: str = "not made"
    ) -> None:
        """Close the record of a machine whose create was given up
        before it began, and give back the disk room it was let
        through for."""
        with self.lock:
            rec["destroyed"] = queue_base.now()
            rec["result"] = result
            rec["waiting"] = None
            self.save()
        if self.disk is not None and rec.get("disk_admitted"):
            self.disk.unreserve()

    def note_child(self, vm: str, child: dict[str, Any] | None) -> None:
        with self.lock:
            rec = self.live_record(vm)
            if rec is None:
                return
            if child is None:
                rec.pop("child", None)
            else:
                rec["child"] = child
            self.save()

    def release(self, job: Job) -> None:
        with self.lock:
            job.state = "pending"
            job.vm = None
            self.save()

    def drop_attempt(self, job: Job, verdict: str | None = None) -> None:
        """Let go of a job whose worker failed on it.  An attempt that
        was judged stands.  Any other ends with *verdict*, or without one
        is forgotten and the job pending again."""
        with self.lock:
            if job.state == "running" and job.attempts:
                att = job.attempts[-1]
                if verdict and not att.get("verdict"):
                    att.update(verdict=verdict, ended=queue_base.now(), rc=None)
                    att.setdefault("counts", {})
                if att.get("verdict"):
                    self.settle_judged(job)
                else:
                    job.attempts.pop()
            if job.state in ("assigned", "running"):
                job.state = "pending"
                job.vm = None
            self.save()

    def settle_judged(self, job: Job) -> None:
        """The verdict of the job's last attempt stands."""
        ok = job.attempts[-1]["verdict"] in ("done", "skip")
        job.state = "done" if ok else "failed"
        job.vm = None

    def paused(self, vm: str) -> bool:
        """The watcher paused the machine, or QEMU did on a disk write
        error: either way the guest is not running, so the time counts
        toward neither the job's limit nor the wait for a lost node."""
        if self.disk is not None and vm in self.disk.io_error:
            return True
        return self.watch is not None and vm in self.watch.paused

    def evicted(self, vm: str) -> bool:
        return (self.disk is not None and self.disk.evicted(vm)) or (
            self.watch is not None and vm in self.watch.evicting
        )
