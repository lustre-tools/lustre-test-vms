"""The Lustre mounts of a suite queue's machines: when a job may run on
the one its machine has, and the memory snapshots of --snapshots.
"""

from __future__ import annotations

import time
from typing import Any

from . import disk_floor, mount_state, queue_base, suite_watch
from .queue_base import (
    MAX_SETUP_FAILURES,
    RETRY_PAUSE,
    WAIT_WINDOW,
    Outcome,
    _fmt,
    job_shape,
)
from .queue_job import Job
from .queue_ops import SNAPSHOT_TAG
from .queue_state import QueueState
from .suite_run import RunStatus, Unreachable


def run_key(job: Job) -> list[Any]:
    """What two jobs share when one may run on the Lustre the other left
    mounted: the suite auster runs and its environment (the machine fixes
    the shape)."""
    suite = job.outer["suite"] if job.outer else job.suite
    return [suite, sorted(job.env or [])]


# The longest a mount for a snapshot may take: a format and mount, as
# at the start of a job.
MOUNT_TIMEOUT = 1800


def snapshot_key(job: Job) -> list[str]:
    """What a mount depends on beyond the machine: the job's
    environment.  Jobs of any suite with the same one start from the
    same snapshot."""
    return sorted(job.env or [])


class RestoreLost(Exception):
    """A restore failed and left the machine stopped or unknown."""


class Mounts:
    """Takes and restores the snapshots, and knows which shapes run
    without."""

    def __init__(self, q: QueueState) -> None:
        self.q = q
        # --snapshots: restores that left a machine stopped, per shape,
        # and the shapes that run without snapshots after too many.
        self.snap_failures: dict[str, int] = {}
        self.snap_off: dict[str, str] = {}

    def usable_snapshot(
        self, rec: dict[str, Any] | None, shape: str
    ) -> dict[str, Any] | None:
        """The machine's snapshot, when its jobs start from it."""
        if (
            not rec
            or not self.q.cfg.get("snapshots")
            or rec.get("snapshot_off")
            or shape in self.snap_off
        ):
            return None
        snap: dict[str, Any] | None = rec.get("snapshot")
        return snap

    def snapshot_start(
        self, vm: str, job: Job, att: dict[str, Any]
    ) -> bool | None:
        """Bring *vm* to its snapshot for *job*, taking the snapshot on
        the machine's first job.  True: the job runs on the mount it
        holds; False: it cleans up and formats; None: no snapshot
        applies, and the job starts as without --snapshots.  Raises
        RestoreLost when the machine must be remade."""
        if not self.q.cfg.get("snapshots"):
            return None
        shape = job_shape(job)
        with self.q.lock:
            rec = self.q.live_record(vm)
            if rec is None:
                return None
            snap = self.usable_snapshot(rec, shape)
            dirty = bool(rec.get("dirty"))
            fresh = rec.get("snapshot") is None and not rec.get("snapshot_off")
        if dirty and snap is None:
            raise RestoreLost("its snapshot is not used any more")
        if snap is None:
            if fresh and shape not in self.snap_off:
                return self.first_mount(vm, job, att, rec)
            return None
        fits = bool(snap["key"] == snapshot_key(job))
        if not fits and not dirty:
            return None
        if not dirty and not job.fresh and rec.get("mounted") == run_key(job):
            # A kept mount starts the job sooner than a restore.
            return None
        if fits and rec.get("at_snapshot"):
            att["start"] = {"from": "snapshot", "tag": snap["tag"]}
            att["state_base"] = snap.get("base")
            return True
        if not self.restore_machine(vm, shape, att, rec):
            return False
        if fits:
            att["state_base"] = snap.get("base")
        return fits

    def first_mount(
        self,
        vm: str,
        job: Job,
        att: dict[str, Any],
        rec: dict[str, Any],
    ) -> bool | None:
        """Format and mount Lustre as *job* would, and save the machine
        as its snapshot.  A machine that cannot be saved runs its jobs
        as without --snapshots."""
        shape = job_shape(job)
        why = self.q.ops.snapshot_refusal(vm, shape)
        if why:
            with self.q.lock:
                rec["snapshot_off"] = why
                self.q.save()
            self.q.log(
                f"{vm}: no memory snapshot ({why}); its jobs clean up "
                "and format"
            )
            return None
        run_id = f"{job.id}.mount.{time.strftime('%Y%m%d-%H%M%S')}"
        self.q.log(f"{vm}: formatting and mounting Lustre for its snapshot")
        t0 = queue_base.now()
        base = self.mount_for_snapshot(vm, job, run_id)
        mount_s = round(queue_base.now() - t0, 1)
        if base is None:
            with self.q.lock:
                rec["snapshot_off"] = "the mount for it failed"
                self.q.save()
            self.q.log(
                f"{vm}: the mount for its snapshot failed (see "
                f"{self.q.qdir / 'mounts' / vm / run_id}); its jobs clean up "
                "and format"
            )
            att["start"] = {"from": "format", "mount_failed": True}
            return False
        t1 = queue_base.now()
        got = self.q.ops.snapshot(vm, shape)
        save_s = round(queue_base.now() - t1, 1)
        if got is None:
            if not self.all_running(vm, shape):
                raise RestoreLost("the snapshot failed and left it stopped")
            with self.q.lock:
                rec["snapshot_off"] = "the snapshot failed"
                self.q.save()
            self.q.log(
                f"{vm}: the snapshot failed (see "
                f"{self.q.qdir / 'vms' / (vm + '.log')}); this job runs on "
                "the new mount, the next ones clean up and format"
            )
            att["start"] = {"from": "mounted", "snapshot_failed": True}
            att["state_base"] = base or None
            return True
        timings = got.get("timings") or {}
        snap = {
            "tag": SNAPSHOT_TAG,
            "key": snapshot_key(job),
            "base": base or None,
            "taken": queue_base.now(),
            "mount_s": mount_s,
            "save_s": save_s,
            "paused_s": timings.get("paused_s"),
            "bytes": got.get("bytes"),
        }
        with self.q.lock:
            rec["snapshot"] = snap
            rec["at_snapshot"] = True
            self.q.save()
        size = (
            f", {disk_floor.fmt(float(got['bytes']))}"
            if got.get("bytes")
            else ""
        )
        self.q.log(
            f"{vm}: mounted in {_fmt(mount_s)}, snapshot saved in "
            f"{_fmt(save_s)}{size}"
        )
        att["start"] = {
            "from": "snapshot",
            "tag": SNAPSHOT_TAG,
            "mount_s": mount_s,
            "save_s": save_s,
        }
        att["state_base"] = base or None
        return True

    def mount_for_snapshot(
        self,
        vm: str,
        job: Job,
        run_id: str,
        *,
        preparing: bool = False,
    ) -> str | None:
        """Run the mount (Ops.mount) and collect it to
        mounts/<vm>/<run_id>.  The settings sample it took, relative to
        the queue directory ("" without one), or None when it failed."""
        dest = self.q.qdir / "mounts" / vm / run_id
        watch = suite_watch.Watch(
            self.q.ops.nodes(vm, job_shape(job)),
            "mount",
            clock=queue_base.now,
            gone=lambda: self.q.ops.nodes_down(vm),
        )
        try:
            if preparing:
                self.q.ops.mount(vm, job, run_id, fresh=True)
            else:
                self.q.ops.mount(vm, job, run_id)
        except (Unreachable, RuntimeError, OSError) as e:
            self.q.log(f"{vm}: the mount did not start: {e}")
            return None
        deadline = queue_base.now() + MOUNT_TIMEOUT
        status: RunStatus | None = None
        end: suite_watch.End | None = None
        while not (end or self.q.stopping) and queue_base.now() < deadline:
            left = max(1, int(deadline - queue_base.now()))
            try:
                self.q.ops.wait(
                    vm, run_id, min(5 if preparing else WAIT_WINDOW, left)
                )
                status = self.q.ops.status(vm, run_id)
                end = watch.see(status)
            except Unreachable as e:
                if end := watch.unanswered(str(e)):
                    break
                if preparing and self.q.ops.cancel is not None:
                    if self.q.ops.cancel.wait(RETRY_PAUSE):
                        return None
                else:
                    self.q.sleep(RETRY_PAUSE)
        if preparing and self.q.stopping:
            return None
        # Nothing starts on a machine with a node that crashed.
        ok = end == suite_watch.End("done") and status and status.rc == 0
        if end and end.why:
            self.q.log(f"{vm}: the mount {end.verdict}: {end.why}")
        if not self.q.ops.collect(vm, run_id, dest):
            self.q.log(f"{vm}: could not collect {run_id}")
        if not ok:
            return None
        start = dest / mount_state.START
        return str(start.relative_to(self.q.qdir)) if start.is_file() else ""

    def all_running(self, vm: str, shape: str) -> bool:
        nodes = self.q.ops.nodes(vm, shape)
        states = self.q.ops.run_states(vm, shape)
        return bool(nodes) and all(states.get(n) == "running" for n in nodes)

    def restore_machine(
        self,
        vm: str,
        shape: str,
        att: dict[str, Any],
        rec: dict[str, Any],
    ) -> bool:
        """Restore *vm* to its snapshot.  False when the restore failed
        but changed nothing, on a machine no job left broken: the job
        then cleans up and formats, as do the machine's later ones.
        Raises RestoreLost otherwise."""
        t0 = queue_base.now()
        got = self.q.ops.restore(vm, shape)
        took = round(queue_base.now() - t0, 1)
        if got is not None:
            with self.q.lock:
                rec["at_snapshot"] = True
                rec["dirty"] = False
                rec["restores"] = int(rec.get("restores") or 0) + 1
                self.q.save()
            att["start"] = {
                "from": "restore",
                "tag": rec["snapshot"]["tag"],
                "restore_s": took,
            }
            timings = got.get("timings")
            if timings:
                att["start"]["timings"] = timings
            self.q.log(f"{vm}: restored its snapshot in {_fmt(took)}")
            return True
        log = self.q.qdir / "vms" / f"{vm}.log"
        with self.q.lock:
            rec["snapshot_off"] = "a restore failed"
            dirty = bool(rec.get("dirty"))
            self.q.save()
        if not dirty and self.all_running(vm, shape):
            self.q.log(
                f"{vm}: the restore failed before it stopped anything "
                f"(see {log}); its jobs clean up and format from now"
            )
            att["start"] = {"from": "format", "restore_failed": True}
            return False
        raise RestoreLost(f"the restore failed (see {log})")

    def restore_lost(self, vm: str, job: Job, why: str) -> Outcome:
        """The machine has to be remade: the job goes back to pending,
        not counted.  Past MAX_SETUP_FAILURES of these, the shape's
        machines run without snapshots."""
        shape = job_shape(job)
        with self.q.lock:
            n = self.snap_failures[shape] = self.snap_failures.get(shape, 0) + 1
            off = n >= MAX_SETUP_FAILURES and shape not in self.snap_off
            if off:
                self.snap_off[shape] = f"{n} snapshots or restores failed"
            job.state = "pending"
            job.vm = None
            self.q.save()
        self.q.log(
            f"{vm}: {why}; {job.id} back to pending, not counted, and "
            "the machine is remade"
        )
        if off:
            self.q.log(
                f"{shape}: {n} snapshots or restores failed; its machines "
                "clean up and format from now"
            )
        return Outcome("restore-failed", rebuild=True)

    def keep_for_restore(self, vm: str, shape: str, outcome: Outcome) -> bool:
        """With a snapshot, a machine a job left crashed, hung or lost
        is restored before its next job rather than remade."""
        if outcome.verdict in ("evicted", "restore-failed"):
            return False
        with self.q.lock:
            rec = self.q.live_record(vm)
            if (
                rec is None
                or rec.get("crash_error")
                or not self.usable_snapshot(rec, shape)
            ):
                return False
            rec["dirty"] = True
            rec["at_snapshot"] = False
            self.q.save()
        self.q.log(f"{vm}: kept, to restore its snapshot before the next job")
        return True
