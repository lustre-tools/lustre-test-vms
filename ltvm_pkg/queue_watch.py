"""What a running suite queue watches: the run of each job a worker follows
(FollowedRun), the host's memory (QueueWatch) and the free space for its
machines' disks (DiskWatch).
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    disk_floor,
    disk_reserve,
    disk_usage,
    host_memory,
    mem_packing,
    mem_pool,
    mem_snapshot_qmp,
    mem_watch,
    page_reporting,
    queue_base,
    resource_estimate,
    suite_run,
    suite_shape,
    vm_claim,
)
from .queue_base import RETRY_PAUSE, job_shape, paused_seconds, run_order
from .suite_run import RunStatus, Unreachable
from .suite_shape import snapshot_shape_refusal
from .vm_state import VMInfo, VMNotFound

if TYPE_CHECKING:
    from .suite_queue import Outcome, Queue


# How often the disk watch measures free space and asks the queue's
# guests whether QEMU paused them on a write error.
DISK_POLL_S = 10
DISK_GUARD = disk_floor.GUARD
TERMINAL_RECOVERY_SECONDS = 60


class FollowedRun:
    """What Queue.follow knows of the attempt it watches, and the steps
    that change it.  Only the thread in follow uses it; what the watcher
    threads and a later --resume read is in the attempt's record,
    written under the queue's lock.

    A step that can end the wait returns the attempt's verdict, or ""
    for follow to look again."""

    def __init__(self, q: Queue, vm: str, job: dict[str, Any]) -> None:
        self.q = q
        self.vm = vm
        self.job = job
        self.att: dict[str, Any] = job["attempts"][-1]
        self.rid: str = self.att["run_id"]
        # A memory restore can undo even an acknowledged stop.
        self.needs_stop: bool = self.att.get("clock_stop_requested", False)
        self.stop_attempted = False
        self.limit = q.job_timeout(job)
        self.order = {
            t: i
            for i, t in enumerate(
                run_order(q.cfg, job, self.att.get("only") or job.get("tests"))
                or []
            )
        }
        # When the node stopped answering; None while it does.
        self.lost_since: float | None = None
        self.status: RunStatus | None = None
        # The furthest subtest seen starting, and its place in the order.
        self.current: str | None = None
        self.furthest = -1
        # Set when a timewarp run is first seen done.
        self.terminal_deadline: float | None = None

    def remember_progress(self, progress: str) -> None:
        for line in reversed(progress.splitlines()):
            marker = suite_run.CURRENT_TEST.match(line)
            if marker and marker[1] == self.job["suite"]:
                position = self.order.get(marker[2], -1)
                if position >= self.furthest and position >= 0:
                    self.furthest, self.current = position, marker[2]
                    break

    def remember_reboot(self, found: RunStatus | None) -> None:
        if found is not None and found.rebooted:
            with self.q.lock:
                self.att["rebooted"] = list(found.rebooted)

    def remember_ack(self, found: RunStatus | None) -> None:
        if found is not None and found.clock_stopped:
            with self.q.lock:
                if self.att.pop("cleanup_unconfirmed", None):
                    self.q.save()

    def log_crashes(self, status: RunStatus) -> None:
        q, vm, job, att = self.q, self.vm, self.job, self.att
        if status.rebooted:
            # On a cluster the run lives on a client: a server that
            # crashed and came back leaves it going, or ends it.
            with q.lock:
                att["rebooted"] = list(status.rebooted)
            q.log(
                f"{vm}: {', '.join(status.rebooted)} rebooted under {job['id']}"
            )
        if status.crashed_off and "crashed_off" not in att:
            with q.lock:
                att["crashed_off"] = list(status.crashed_off)
            q.log(
                f"{vm}: {job['id']} crashed "
                f"{', '.join(status.crashed_off)} instead of cutting its "
                f"power: no host power service in reach"
            )

    def deadline(self) -> float:
        """When the job is over its limit, by the time paused so far."""
        paused = paused_seconds(self.att, queue_base.now())
        return float(self.att["started"] + self.limit + paused)

    def over_limit(self) -> bool:
        return queue_base.now() > self.deadline()

    def verification_expired(self) -> bool:
        """Is the time up to have a timewarp run's end, or its stopped
        clock, confirmed?  Then the record says it was not."""
        deadline = (
            self.terminal_deadline
            if self.terminal_deadline is not None
            else self.deadline()
        )
        if queue_base.now() <= deadline:
            return False
        with self.q.lock:
            self.att["clock_stop_requested"] = True
            self.att["cleanup_unconfirmed"] = True
            self.q.save()
        return True

    def ended_unconfirmed(self) -> str:
        """The run ended and its clock was never seen stopped."""
        with self.q.lock:
            self.att["cleanup_unconfirmed"] = True
        return "crash" if self.att.get("rebooted") else "cleanup-failed"

    def stop_unanswered(self) -> str:
        """The guest did not confirm that it stopped the run's clock:
        see what became of the run."""
        q, vm, rid = self.q, self.vm, self.rid
        try:
            status = q.ops.status(vm, rid)
        except Unreachable:
            status = None
        self.status = status
        self.remember_reboot(status)
        self.remember_ack(status)
        if status is not None and status.clock_stopped:
            self.needs_stop = False
            self.lost_since = None
            return ""
        if status is not None and status.state != "running":
            return self.ended_unconfirmed()
        if status is not None:
            self.lost_since = None
            if self.over_limit():
                return "timeout"
            q.sleep(RETRY_PAUSE)
            return ""
        self.lost_since = self.lost_since or queue_base.now()
        if self.verification_expired():
            return "verification-failed"
        if queue_base.now() - self.lost_since > q.lost_seconds:
            q.log(f"{vm}: no clock stop acknowledgement for {rid}")
            return "lost"
        q.sleep(RETRY_PAUSE)
        return ""

    def start_over(self, found: RunStatus | None) -> None:
        """Know only what *found* says: the guest may be back at an
        earlier time than was seen."""
        self.status = found
        self.current = None
        self.furthest = -1
        if found is not None:
            self.remember_progress(found.current)
            self.remember_reboot(found)
            self.remember_ack(found)

    def rewound(self, found: RunStatus | None) -> str:
        """The end that was seen no longer holds, as after a memory
        restore: follow the run from *found*, its clock to be stopped
        again, unless it died or the time to confirm its end is up."""
        self.start_over(found)
        self.needs_stop = True
        with self.q.lock:
            self.att["clock_stop_requested"] = True
            self.q.save()
        if found is not None and found.state == "died":
            if not found.clock_stopped:
                with self.q.lock:
                    self.att["cleanup_unconfirmed"] = True
            return "crash" if self.att.get("rebooted") else "died"
        return "verification-failed" if self.verification_expired() else ""

    def settle(self) -> Outcome | str:
        """A timewarp run was seen done.  With deploys to its node held
        off, see that it still is and finish the attempt; the outcome
        then, else as any step."""
        q, vm, job, att = self.q, self.vm, self.job, self.att
        if self.terminal_deadline is None:
            self.terminal_deadline = (
                queue_base.now() + TERMINAL_RECOVERY_SECONDS
            )
        try:
            with vm_claim.deploy_lock(q.ops._t(vm).exec_node, required=True):
                fresh = q.ops.status(vm, self.rid)
                if (
                    fresh is None
                    or fresh.state != "done"
                    or not fresh.clock_stopped
                ):
                    return self.rewound(fresh)
                self.start_over(fresh)
                with q.lock:
                    att["ending"] = True
                try:
                    return q.finish_attempt(
                        vm, job, "done", fresh, self.current, terminal=fresh
                    )
                except suite_run.TerminalChanged:
                    with q.lock:
                        att.pop("ending", None)
                    try:
                        fresh = q.ops.status(vm, self.rid)
                    except Unreachable:
                        fresh = None
                    return self.rewound(fresh)
        except (
            vm_claim.DeployInProgress,
            vm_claim.ClaimError,
            Unreachable,
        ):
            if self.verification_expired():
                return "verification-failed"
            q.sleep(RETRY_PAUSE)
            return ""


class QueueWatch:
    """The watcher thread of a queue under ``[memory] packing =
    pooled``: it reads the host every mem_watch.POLL_S seconds, steps
    mem_watch.Watch, and pauses, resumes or kills the queue's machines
    (and the build containers its own deploys started) as that says.  A
    kill marks the machine evicting; its worker sees that, finishes the
    attempt as evicted, and destroys the machine.  It touches nothing
    else: with no candidate left it holds the queue's creates and logs
    it.  While it runs it keeps mem_watch.WATCH_FILE in the queue's
    directory, which is what makes the queue's guests evictable to
    pooled admission."""

    def __init__(
        self,
        q: Queue,
        packing: mem_packing.Packing,
        lines: mem_watch.Lines,
        read: Callable[[float], mem_watch.Reading | None] = (
            mem_watch.read_host
        ),
        builds: Callable[[], list[mem_pool.Tenant]] | None = None,
    ) -> None:
        self.q = q
        self.packing = packing
        self.watch = mem_watch.Watch(lines, packing)
        self.read = read
        self.builds = builds or (lambda: mem_pool.builds(packing.build_mb))
        # Machine or build name -> when it was paused.
        self.paused: dict[str, float] = {}
        # Frozen builds' cgroups, by name.
        self.scopes: dict[str, str] = {}
        self.evicting: set[str] = set()
        self.build_kills: list[float] = []
        self.changed = threading.Event()
        self.done = threading.Event()
        self.thread: threading.Thread | None = None
        self._level = mem_watch.OK
        self._errors = 0
        # Short with nothing of the queue's to pause or evict: logged
        # once per spell.
        self._stuck = False

    @classmethod
    def for_queue(cls, q: Queue) -> QueueWatch | None:
        packing = mem_packing.settings()
        if packing is None or not packing.pooled:
            return None
        reserve = host_memory.watch_reserve(
            host_memory._read_meminfo_mb("MemTotal")
        )
        lines = mem_watch.Lines.for_host(packing, reserve)
        q.log(
            f"pooled packing: watching host memory (soft {lines.soft} MiB, "
            f"hard {lines.hard}, kill {lines.kill}, resume {lines.resume})"
        )
        return cls(q, packing, lines)

    def admitting(self) -> bool:
        return self.watch.admitting

    def level(self) -> str:
        return f"{self.watch.level}: {self.watch.reason}"

    def protected(self) -> list[str]:
        """The machines (and their nodes) the watcher will not evict:
        their jobs have been evicted packing_evictions times."""
        out: list[str] = []
        with self.q.lock:
            held = [
                str(j["vm"])
                for j in self.q.jobs()
                if j.get("vm") and j.get("no_evict")
            ]
        for vm in held:
            out.append(vm)
            out += self.q.ops.nodes(vm, self._shape(vm))
        return out

    def _watch_dir(self) -> Path:
        """Where admission looks for the queue's watcher: the directory
        its owner id names."""
        return mem_watch.queue_dir(self.q.ops.owner) or self.q.qdir

    def heartbeat(self) -> None:
        mem_watch.write_watching(self._watch_dir(), self.protected())

    def start(self) -> None:
        # Before the first create, so the queue's guests are admitted
        # as evictable.
        self.heartbeat()
        self.thread = threading.Thread(
            target=self.run, name="memory-watch", daemon=True
        )
        self.thread.start()

    def stop(self) -> None:
        self.done.set()
        if self.thread is not None:
            self.thread.join(10)
        self.release_all()
        # The guests left behind are nobody's to evict now.
        mem_watch.stop_watching(self._watch_dir())

    def run(self) -> None:
        while not self.done.wait(mem_watch.POLL_S):
            try:
                self.tick(queue_base.now())
            except Exception as e:  # noqa: BLE001 -- keep watching
                self._errors += 1
                if self._errors <= 3:
                    self.q.log(f"memory watch: error {e!r}")

    def candidates(self, t: float) -> list[mem_watch.Candidate]:
        out = []
        with self.q.lock:
            for job in self.q.jobs():
                vm = job.get("vm")
                if job["state"] != "running" or not vm or not job["attempts"]:
                    continue
                att = job["attempts"][-1]
                if (
                    job.get("no_evict")
                    or att.get("ending")
                    or att.get("verdict")
                    or vm in self.evicting
                ):
                    continue
                work = t - att["started"] - paused_seconds(att, t)
                out.append(
                    mem_watch.Candidate(
                        vm, mem_watch.VM, work, self.paused.get(vm)
                    )
                )
        for b in self.builds():
            # Only a build the queue's own deploy started: another
            # session's is counted at its limit and never touched.
            if not os.access(Path(b.path) / "cgroup.freeze", os.W_OK):
                continue
            if mem_pool.build_owner(b.path) != self.q.ops.owner:
                continue
            self.scopes[b.name] = b.path
            out.append(
                mem_watch.Candidate(
                    b.name,
                    mem_watch.BUILD,
                    mem_pool.build_age(b.path),
                    self.paused.get(b.name),
                )
            )
        return out

    def tick(self, t: float) -> None:
        self.heartbeat()
        r = self.read(t)
        if r is None:
            return
        cands = self.candidates(t)
        acts = self.watch.step(r, cands)
        level = self.watch.level
        short = level in (mem_watch.HARD, mem_watch.KILL)
        if short and not cands and not self._stuck:
            self._stuck = True
            self.q.log(
                f"memory watch: {level} ({self.watch.reason}) and nothing "
                "of this queue's to pause or evict; holding new machines "
                "(other guests are never touched)"
            )
            self.note(
                mem_watch.Action("hold", "host", "host", self.watch.reason), t
            )
        elif not short:
            self._stuck = False
        if level != self._level:
            self.q.log(
                f"memory watch: {self._level} -> {level}"
                + (f" ({self.watch.reason})" if self.watch.reason else "")
            )
            self._level = level
            self.changed.set()
            self.changed.clear()
        for a in acts:
            self.act(a, t)

    def _shape(self, vm: str) -> str:
        return self.q.shape_of(vm)

    def _attempt(self, vm: str) -> dict[str, Any] | None:
        for job in self.q.jobs():
            if job.get("vm") == vm and job["state"] == "running":
                att: dict[str, Any] = job["attempts"][-1]
                return att
        return None

    def act(self, a: mem_watch.Action, t: float) -> None:
        self.note(a, t)
        if a.kind == mem_watch.BUILD:
            self._build(a, t)
            return
        vm = a.name
        if a.what == "pause":
            try:
                if not self.q.ops.pause(vm, self._shape(vm)):
                    self.q.log(f"{vm}: could not pause it")
                    return
            except mem_snapshot_qmp.SnapshotQmpError as e:
                self.q.log(
                    f"{vm}: pause rollback failed, tracking until resumed: {e}"
                )
            with self.q.lock:
                self.paused[vm] = t
                att = self._attempt(vm)
                if att is not None:
                    att["paused_at"] = t
                    att["pauses"] = int(att.get("pauses") or 0) + 1
                self.q.save()
            self.q.log(f"{vm}: paused ({a.reason})")
        elif a.what == "resume":
            if self._resume(vm, t):
                self.q.log(f"{vm}: resumed ({a.reason})")
        elif a.what == "kill":
            with self.q.lock:
                att = self._attempt(vm)
                if att is None or att.get("ending"):
                    return
                if not self.q.ops.kill(vm, self._shape(vm)):
                    self.q.log(f"{vm}: eviction failed")
                    return
                self.evicting.add(vm)
                self.paused.pop(vm, None)
                att["paused_s"] = round(paused_seconds(att, t), 1)
                att.pop("paused_at", None)
                att["killed_at"] = t
                self.q.save()
            self.q.log(f"{vm}: evicting ({a.reason})")

    def _resume(self, vm: str, t: float) -> bool:
        if not self.q.ops.resume(vm, self._shape(vm)):
            self.q.log(f"{vm}: resume failed, still tracked as paused")
            return False
        with self.q.lock:
            self.paused.pop(vm, None)
            att = self._attempt(vm)
            if att is not None and att.get("paused_at"):
                att["paused_s"] = round(paused_seconds(att, t), 1)
                att.pop("paused_at", None)
            self.q.save()
        return True

    def _build(self, a: mem_watch.Action, t: float) -> None:
        scope = self.scopes.get(a.name, "")
        if a.what == "pause":
            if mem_watch.cgroup_write(scope, "cgroup.freeze", "1"):
                self.paused[a.name] = t
                self.q.log(f"{a.name}: frozen ({a.reason})")
        elif a.what == "resume":
            mem_watch.cgroup_write(scope, "cgroup.freeze", "0")
            self.paused.pop(a.name, None)
            self.q.log(f"{a.name}: thawed ({a.reason})")
        elif a.what == "kill":
            if mem_watch.cgroup_write(scope, "cgroup.kill", "1"):
                self.build_kills.append(t)
                self.paused.pop(a.name, None)
                self.q.log(f"{a.name}: killed ({a.reason})")

    def note(self, a: mem_watch.Action, t: float) -> None:
        with self.q.lock:
            self.q.state.setdefault("watch_events", []).append(
                {
                    "t": round(t, 1),
                    "what": a.what,
                    "name": a.name,
                    "kind": a.kind,
                    "reason": a.reason,
                }
            )

    def forget(self, vm: str) -> None:
        """The machine is gone."""
        self.evicting.discard(vm)
        self.paused.pop(vm, None)

    def killed_build(self, since: float) -> bool:
        return any(k >= since for k in self.build_kills)

    def release_all(self) -> None:
        """Resume every paused machine and thaw every frozen build, as
        the runner stops: nothing is left paused behind it."""
        t = queue_base.now()
        for name in list(self.paused):
            if name in self.scopes:
                mem_watch.cgroup_write(self.scopes[name], "cgroup.freeze", "0")
                self.paused.pop(name, None)
            else:
                self._resume(name, t)


def queue_backend(cfg: dict[str, Any], kind: str) -> str:
    from . import whpx_create

    return whpx_create.backend_of_opts(suite_shape.create_opts(cfg, kind))


def queue_disk_paths(cfg: dict[str, Any], kind: str) -> tuple[Path, Path]:
    from . import whpx

    root = (
        whpx.overlays()
        if queue_backend(cfg, kind) == whpx.BACKEND
        else disk_floor.overlays_dir()
    )
    return root, disk_floor.disk_dir_of(
        suite_shape.create_opts(cfg, kind)
    ) or root


def queue_disk_kinds(state: dict[str, Any]) -> set[str]:
    kinds = {
        str(rec.get("kind") or suite_shape.SINGLE)
        for rec in [*state.get("jobs", []), *state.get("vms", [])]
    }
    return kinds or {suite_shape.SINGLE, suite_shape.CLUSTER}


class DiskWatch:
    """Free disk space for the queue's machines (disk_floor), while the
    runner runs.  Creates ask `admit`, which holds a machine until every
    filesystem its disks go on keeps the floor after it and the queue's
    running machines have grown to what they are expected to hold.  A
    thread looks every DISK_POLL_S seconds: it logs once when a
    filesystem falls below the floor and once when it is back, and asks
    each of the queue's guests for QEMU's run state.  A guest QEMU
    paused on a write error (io-error) is logged, counted as paused by
    the job's follow loop, and sent QMP cont once the space is back.
    Only the queue's own guests: another user's are never touched.

    The room is the host's, not the queue's alone: `admit` takes the
    host's admission lock, counts every other queue's and create's
    reservation, and publishes the queue's own machines as its
    reservation (disk_reserve).  If a measured machine outgrows its
    reservation it owes a quarter more than it holds, or, with no
    forecast, the remaining disk capacity.  If real free space
    approaches the floor, discard a measured machine on that filesystem
    so its job can restart when there is room."""

    def __init__(
        self,
        q: Queue,
        floor: int,
        statvfs: Callable[[str], Any] = os.statvfs,
    ) -> None:
        from . import whpx

        self.q = q
        self.floor = floor
        self.statvfs = statvfs
        self.paths = {
            kind: queue_disk_paths(q.cfg, kind)
            for kind in (suite_shape.SINGLE, suite_shape.CLUSTER)
        }
        self.kinds = queue_disk_kinds(q.state)
        self.fork_dir = disk_floor.overlays_dir()
        self.ram_dirs = {
            kind: whpx.file_ram_dir()
            for kind in self.kinds
            if queue_backend(q.cfg, kind) == whpx.BACKEND
        }
        # Machine -> its nodes QEMU paused on a write error.
        self.io_error: dict[str, list[str]] = {}
        self.low = False
        self.last: disk_floor.Room | None = None
        self._admit = threading.Lock()
        self.reserve_dir = disk_reserve.reserve_dir()
        self.reservation: disk_reserve.Reservation | None = None
        self.history = disk_usage.History()
        self.page_reporting = page_reporting.site_default()
        packing = mem_packing.settings()
        self.eviction_limit = (
            packing.evictions if packing else mem_packing.DEFAULT_EVICTIONS
        )
        self._sample_lock = threading.Lock()
        self._cpu_last: dict[
            str, tuple[str, float, tuple[tuple[int, str], ...], float]
        ] = {}
        self.suites: dict[str, set[str]] = {}
        for job in q.jobs():
            self.suites.setdefault(job_shape(job), set()).add(job["suite"])
        self.cond = threading.Condition()
        self.done = threading.Event()
        self.thread: threading.Thread | None = None
        self._errors = 0

    @classmethod
    def for_queue(cls, q: Queue) -> DiskWatch:
        floor = disk_floor.floor_of(q.cfg)
        w = cls(q, floor)
        dirs = sorted({str(path) for kind in w.kinds for path in w.paths[kind]})
        q.log(
            f"disk: keeping {disk_floor.fmt(floor)} free under "
            f"{' and '.join(dirs)}"
        )
        return w

    def root_dir(self, shape: str) -> Path:
        return self.paths[self.q.kind_of(shape)][0]

    def data_dir(self, shape: str) -> Path:
        return self.paths[self.q.kind_of(shape)][1]

    def _counted(self, rec: dict[str, Any]) -> bool:
        """A machine that holds room: up, booted, or let through."""
        return rec["destroyed"] is None and bool(
            rec.get("up") or rec.get("booted") or rec.get("disk_admitted")
        )

    def _key(self, shape: str) -> str:
        return disk_usage.profile(self.q.ops.spec(shape), self.q.cfg)

    @staticmethod
    def job_kind(rec: dict[str, Any]) -> str:
        if rec.get("template"):
            return disk_usage.TEMPLATE
        return (
            disk_usage.FORK
            if disk_reserve.SharedBase.of(rec)
            else disk_usage.ORDINARY
        )

    def forecast(
        self,
        shape: str,
        suites: list[str] | set[str] | None = None,
        *,
        kind: str = disk_usage.ORDINARY,
    ) -> dict[str, resource_estimate.Estimate]:
        key = self._key(shape)
        selected = self.suites.get(shape, ()) if suites is None else suites
        learned = self.history.forecast(
            key,
            selected,
            kind=disk_usage.ORDINARY if kind == disk_usage.TEMPLATE else kind,
        )
        spec = self.q.ops.spec(shape)
        if kind == disk_usage.FORK:
            learned = {**disk_usage.fork_prior(spec), **learned}
        elif not learned and self.history.estimate(key, selected) is None:
            learned = disk_usage.queue_prior(spec, self.q.cfg)
        if self.page_reporting and (
            memory := disk_usage.queue_memory(spec, self.q.cfg, kind)
        ):
            if kind == disk_usage.TEMPLATE:
                learned[resource_estimate.MEMORY] = memory
            else:
                learned.setdefault(resource_estimate.MEMORY, memory)
        return learned

    def forecast_fields(
        self,
        name: str,
        shape: str,
        suites: list[str] | None = None,
        *,
        kind: str = disk_usage.ORDINARY,
    ) -> dict[str, Any]:
        return self._forecast_fields(
            name, shape, self.forecast(shape, suites, kind=kind)
        )

    def _forecast_fields(
        self,
        name: str,
        shape: str,
        forecast: dict[str, resource_estimate.Estimate],
    ) -> dict[str, Any]:
        return {
            "resource_nodes": self._nodes(name, shape),
            "resource_forecast": {
                metric: estimate.row() for metric, estimate in forecast.items()
            },
        }

    def _budget(
        self,
        shape: str,
        kind: str = disk_usage.ORDINARY,
        *,
        suites: list[str] | None = None,
        forecast: dict[str, resource_estimate.Estimate] | None = None,
    ) -> tuple[disk_floor.Growth, disk_floor.Growth] | None:
        spec = self.q.ops.spec(shape)
        if disk_floor.preallocated(spec, self.q.cfg):
            return None
        try:
            limit = disk_floor.Growth.capacity(spec, self.q.cfg)
        except (TypeError, ValueError):
            return None
        if forecast is None:
            forecast = self.forecast(shape, suites, kind=kind)
        thresholds = self._thresholds(forecast, limit)
        if thresholds is not None:
            return thresholds, limit
        if kind != disk_usage.FORK:
            legacy = self.history.estimate(
                self._key(shape),
                self.suites.get(shape, ()) if suites is None else suites,
            )
            if legacy is not None:
                return disk_floor.Growth(
                    min(legacy.root, limit.root), min(legacy.data, limit.data)
                ), limit
        return None

    @staticmethod
    def _thresholds(
        forecast: dict[str, resource_estimate.Estimate],
        limit: disk_floor.Growth,
    ) -> disk_floor.Growth | None:
        root = forecast.get(resource_estimate.ROOT)
        data = forecast.get(resource_estimate.DATA)
        if root is None or data is None:
            return None
        k = disk_floor.packing_k()
        return disk_floor.Growth(
            disk_floor.outlier(root, limit.root, k),
            disk_floor.outlier(data, limit.data, k),
        )

    def _shared_bases(self) -> set[disk_reserve.SharedBase]:
        # A cache lease can exist before the first fork and after the last one.
        with self.q.lock:
            templates = getattr(self.q, "templates", {})
            leases = getattr(self.q, "fork_leases", {})
            return {
                disk_reserve.SharedBase(key, template.path)
                for key, template in templates.items()
                if template.references or key in leases
            }

    def _machine(self, rec: dict[str, Any]) -> disk_reserve.Machine:
        name = str(rec["name"])
        shape = str(rec.get("shape") or "single")
        estimate = rec.get("disk_estimate")
        limit = None
        forecast: dict[str, Any] = {}
        base = disk_reserve.SharedBase.of(rec)
        if estimate:
            growth = disk_floor.Growth(*estimate)
            limit = disk_floor.Growth(*rec["disk_capacity"])
            forecast = rec.get("disk_forecast") or {}
            if rec.get("disk_overrun") and base is None and not forecast:
                growth = limit
        else:
            growth = disk_floor.Growth.of(self.q.ops.spec(shape), self.q.cfg)
        nodes = tuple(self._nodes(name, shape))
        root_estimate = resource_estimate.Estimate.of(
            forecast.get(resource_estimate.ROOT)
        )
        data_estimate = resource_estimate.Estimate.of(
            forecast.get(resource_estimate.DATA)
        )
        if held := rec.get("disk_held"):
            if root_estimate is not None and held[0] > growth.root:
                root_estimate = disk_floor.outgrown(root_estimate, held[0])
            if data_estimate is not None and held[1] > growth.data:
                data_estimate = disk_floor.outgrown(data_estimate, held[1])
        snap_dir: Path | None
        if rec.get("template"):
            snap_dir = Path(
                rec.get("template_path")
                or self.root_dir(shape) / ".unused-fork-build"
            )
            snap = self.q.template_disk_bytes(shape)
        else:
            snap_dir, snap = self.snapshot_room(name, shape)
        return disk_reserve.Machine(
            name,
            nodes,
            self.root_dir(shape),
            growth.root,
            self.data_dir(shape),
            growth.data,
            snap_dir,
            snap,
            limit,
            base,
            root_estimate,
            data_estimate,
            evicted=bool(rec.get("disk_evicted")),
            ram_dir=self.ram_dirs.get(self.q.kind_of(shape)),
            ram=self._ram(nodes, shape),
        )

    def _files(self, name: str, shape: str) -> tuple[list[Path], list[Path]]:
        try:
            return self.q.ops.disk_files(name, shape)
        except (OSError, RuntimeError, ValueError):
            return [], []

    def _sample(
        self, rec: dict[str, Any], att: dict[str, Any] | None
    ) -> disk_floor.Growth | None:
        q = self.q
        name, shape = rec["name"], rec.get("shape") or "single"
        roots, datas = self._files(name, shape)
        try:
            root = sum(p.stat().st_blocks * 512 for p in set(roots))
            data = sum(p.stat().st_blocks * 512 for p in set(datas))
        except OSError:
            return None
        if not root or len(set(roots)) != int(rec.get("nodes") or 1):
            return None
        with q.lock:
            if q.live_record(name) is not rec:
                return None
            rec["disk_held"] = [root, data]
            for row in (rec, att):
                if row is not None:
                    old_root, old_data = row.get("disk_peak", (0, 0))
                    row["disk_peak"] = [
                        max(old_root, root),
                        max(old_data, data),
                    ]
            estimate = rec.get("disk_estimate")
            if (
                estimate
                and not rec.get("disk_overrun")
                and (root > estimate[0] or data > estimate[1])
            ):
                rec["disk_overrun"] = True
                reserve = (
                    "reserving a share of what it holds"
                    if rec.get("disk_forecast")
                    or disk_reserve.SharedBase.of(rec) is not None
                    else "reserving remaining disk capacity"
                )
                q.log(
                    f"{name}: disk allocation exceeded its estimate, {reserve}"
                )
        return disk_floor.Growth(root, data)

    def sample_job(
        self, rec: dict[str, Any], att: dict[str, Any], *, final: bool = False
    ) -> None:
        name, shape = rec["name"], rec.get("shape") or "single"
        with self._sample_lock:
            if "resource_usage" in att:
                return
            used = self._sample(rec, att)
            t = time.monotonic()
            sample = {"t": t}
            if used is not None:
                sample.update(root=used.root, data=used.data)
            try:
                vms = [VMInfo.load(n) for n in self._nodes(name, shape)]
                # A WHPX guest's pid here is only the stub of a Windows
                # process, which says nothing of its memory or CPU.
                native = not any(vm.backend for vm in vms)
                pids = sorted({vm.pid for vm in vms}) if native else []
            except (OSError, VMNotFound, ValueError):
                pids = []
            cpu = None
            if pids and pids[0] > 0:
                pss = [mem_packing.pss_mb(pid) for pid in pids]
                if all(value is not None for value in pss):
                    sample["memory"] = sum(
                        value for value in pss if value is not None
                    )
                cpu = resource_estimate.process_cpu(pids)
                if cpu is not None:
                    identities, seconds = cpu
                    previous = self._cpu_last.get(name)
                    run_id = att["run_id"]
                    self._cpu_last[name] = (run_id, t, identities, seconds)
                    if previous is not None:
                        run, before, old_ids, old_seconds = previous
                        if (
                            run == run_id
                            and old_ids == identities
                            and t > before
                        ):
                            sample["cpu"] = max(0.0, seconds - old_seconds) / (
                                t - before
                            )
            if cpu is None:
                self._cpu_last.pop(name, None)
            with self.q.lock:
                samples = att.setdefault("resource_samples", [])
                samples.append(sample)
                if final:
                    self._cpu_last.pop(name, None)
                    att["resource_kind"] = self.job_kind(rec)
                    if used is not None:
                        att["disk_end"] = [used.root, used.data]
                    att["resource_usage"] = {
                        metric: estimate.row()
                        for metric, estimate in resource_estimate.summarize(
                            samples
                        ).items()
                    }
                    del att["resource_samples"]

    def finish_sample(self, vm: str, att: dict[str, Any]) -> None:
        with self.q.lock:
            rec = self.q.live_record(vm)
        if rec is not None:
            self.sample_job(rec, att, final=True)

    def learn(self, job: dict[str, Any], att: dict[str, Any]) -> None:
        usage = {
            metric: estimate
            for metric, row in att.get("resource_usage", {}).items()
            if (estimate := resource_estimate.Estimate.of(row)) is not None
        }
        kind = att.get("resource_kind", disk_usage.ORDINARY)
        peak = None
        if "disk_peak" in att and (
            "disk_end" in att or att.get("disk_eviction")
        ):
            peak = disk_floor.Growth(*att["disk_peak"])
        if att.get("disk_eviction") and peak is not None:
            # Interrupted jobs contribute their observed peak to the next disk budget.
            usage = {
                resource_estimate.ROOT: resource_estimate.Estimate(
                    peak.root, 0, peak.root
                ),
                resource_estimate.DATA: resource_estimate.Estimate(
                    peak.data, 0, peak.data
                ),
            }
        try:
            self.history.record_job(
                self._key(job_shape(job)),
                job["suite"],
                usage,
                kind=kind,
                legacy_peak=peak if kind == disk_usage.ORDINARY else None,
            )
        except OSError as e:
            self.q.log(f"cannot save job resource usage: {e}")

    def _sample_running(self) -> None:
        q = self.q
        with q.lock:
            recs = [r for r in q.state["vms"] if self._counted(r)]
            attempts = {
                j["vm"]: j["attempts"][-1]
                for j in q.jobs()
                if j["state"] == "running"
            }
        for rec in recs:
            att = attempts.get(rec["name"])
            if att is None:
                self._sample(rec, None)
            else:
                self.sample_job(rec, att)

    def evicted(self, vm: str) -> bool:
        with self.q.lock:
            return bool((self.q.live_record(vm) or {}).get("disk_evicted"))

    def _protect(self, room: disk_floor.Room) -> bool:
        if not self.floor:
            return False
        low_paths = {
            path
            for fs in room.filesystems
            if fs.free < self.floor + DISK_GUARD
            and room.evicting.isdisjoint(fs.paths)
            for path in fs.paths
        }
        if not low_paths:
            return False
        q = self.q
        with q.lock:
            if q.stopping:
                return False
            attempts = {
                j["vm"]: j["attempts"][-1]
                for j in q.jobs()
                if j["state"] == "running" and j["attempts"]
            }
            candidates = [
                r
                for r in q.state["vms"]
                if self._counted(r)
                and r.get("disk_estimate")
                and not r.get("disk_evicted")
                and r["name"] in attempts
                and not attempts[r["name"]].get("ending")
                and (
                    self.root_dir(r["shape"]) in low_paths
                    or self.data_dir(r["shape"]) in low_paths
                )
            ]
            for rec in sorted(
                candidates,
                key=lambda r: self._held_on(r, low_paths),
                reverse=True,
            ):
                name, shape = rec["name"], rec["shape"]
                if not q.ops.owned(name, shape) or not q.ops.kill(name, shape):
                    continue
                rec["disk_evicted"] = True
                attempts[name].update(
                    killed_at=queue_base.now(), disk_eviction=True
                )
                q.log(f"{name}: evicted to free disk space near the floor")
                return True
        return False

    def _held_on(self, rec: dict[str, Any], paths: set[Path]) -> int:
        root, data = rec.get("disk_held", rec.get("disk_peak", (0, 0)))
        shape = rec["shape"]
        return (root if self.root_dir(shape) in paths else 0) + (
            data if self.data_dir(shape) in paths else 0
        )

    def room(self, new: disk_reserve.Machine | None = None) -> disk_floor.Room:
        """The room for one more machine, or the filesystems as they stand."""
        return self._room([new] if new is not None else [])

    def planning_room(
        self, candidates: Iterable[disk_reserve.Machine]
    ) -> disk_floor.Room:
        """Evaluate a cohort against the live host without reserving it."""
        with disk_reserve.host_lock(self.reserve_dir):
            return self._room(list(candidates), planning=True)

    def planning_baseline(
        self, candidates: Iterable[disk_reserve.Machine] = ()
    ) -> disk_floor.Room:
        """Plan from the room this queue would have with its own guests gone."""
        with disk_reserve.host_lock(self.reserve_dir):
            return self._room(
                list(candidates), planning=True, release_ours=True
            )

    def _room(
        self,
        candidates: list[disk_reserve.Machine],
        *,
        planning: bool = False,
        release_ours: bool = False,
    ) -> disk_floor.Room:
        q = self.q
        new_names = {m.name for m in candidates}
        with q.lock:
            recs = [
                r.copy()
                for r in q.state["vms"]
                if self._counted(r)
                and (release_ours or r["name"] not in new_names)
            ]
        running: list[tuple[Path, int, list[Path]]] = []
        freed: list[tuple[Path, list[Path]]] = []
        if release_ours and (cache := getattr(q, "fork_cache", None)):
            freed.append((self.fork_dir, cache.reclaimable()))
        mine: set[str] = set()
        evicting: set[Path] = set()
        claims: list[disk_floor.DiskClaim] = []
        bases = self._shared_bases()
        bases.update(m.base for m in candidates if m.base is not None)
        for rec in recs:
            machine = self._machine(rec)
            roots, datas = self._files(
                machine.name, rec.get("shape") or "single"
            )
            if release_ours:
                freed.extend(
                    [(machine.root_dir, roots), (machine.data_dir, datas)]
                )
                if machine.snap_dir is not None:
                    freed.append(
                        (
                            machine.snap_dir,
                            disk_reserve.snapshot_files(machine.snap_dir),
                        )
                    )
            else:
                running.extend(machine.running(roots, datas, claims=claims))
                active = {
                    n
                    for n in machine.ram
                    if (node := disk_reserve.node_disks(n)) and node.running
                }
                running.extend(
                    (path, size, [])
                    for path, size in machine.pending_ram(active).values()
                )
            mine.update(machine.nodes)
            if machine.evicted:
                evicting.update(machine.paths())
            if machine.base is not None:
                bases.add(machine.base)
        # Every other admitter's on the host; a VM of the queue's own
        # that an older runner of it reserved counts once.
        other = disk_reserve.scan(
            self.reserve_dir,
            skip=self.reservation.path if self.reservation else None,
            seen_nodes=mine,
        )
        # A new machine waits only for the filesystems it uses.
        watch = [] if candidates else self._watched()
        other.running = running + other.running
        other.claims = claims + other.claims
        other.evicting |= evicting
        other.keep_only([*watch, *(p for m in candidates for p in m.paths())])
        running, claims = other.running, other.claims
        evicting = other.evicting
        bases.update(other.bases)
        guard = (
            DISK_GUARD
            if self.floor
            and (
                release_ours
                or candidates
                and (claims or any(m.capacity for m in candidates))
            )
            else 0
        )
        room = disk_floor.room(
            self.floor + guard if planning else self.floor,
            [part for m in candidates for part in m.new(claims)],
            running,
            watch=[*watch, *evicting],
            statvfs=self.statvfs,
            guard=0 if planning else guard,
            claims=claims,
            freed=freed,
        )
        room.evicting = evicting
        room.read_shared_bases = lambda: disk_reserve.shared_space(bases)
        return room

    def _watched(self) -> list[Path]:
        """Every directory the queue's machines can write in."""
        paths = [
            path for kind in sorted(self.kinds) for path in self.paths[kind]
        ]
        paths += [path for path in self.ram_dirs.values() if path is not None]
        if self.q.cfg.get("snapshots"):
            from .mem_snapshot import root as snapshot_root

            paths += [
                snapshot_root(backend=queue_backend(self.q.cfg, kind))
                for kind in self.kinds
            ]
        return paths

    def snapshot_room(self, name: str, shape: str) -> tuple[Path | None, int]:
        """Where machine *name*'s memory snapshot goes and the most it
        holds (each node's RAM and its data disks' expected fill), or
        (None, 0) when the queue takes none of the shape."""
        q = self.q
        spec = q.ops.spec(shape)
        if not q.cfg.get("snapshots") or snapshot_shape_refusal(q.cfg, spec):
            return None, 0
        from . import mem_snapshot

        nodes, _vcpus, mb = suite_shape.size(spec)
        kind = (
            mem_snapshot.CLUSTER
            if spec["kind"] == suite_shape.CLUSTER
            else mem_snapshot.VM
        )
        data = disk_floor.data_growth(
            disk_floor.target_bytes(spec, q.cfg),
            disk_floor.preallocated(spec, q.cfg),
        ) + disk_floor.nvme_bytes(spec, q.cfg)
        return mem_snapshot.scope_dir(
            kind, name, backend=queue_backend(q.cfg, spec["kind"])
        ), mb * disk_floor.MIB + data

    def _nodes(self, name: str, shape: str) -> list[str]:
        nodes = getattr(self.q.ops, "nodes", None)
        if nodes is None:
            return [name]
        try:
            return list(nodes(name, shape))
        except (OSError, RuntimeError, ValueError):
            return [name]

    def _ram(self, nodes: tuple[str, ...], shape: str) -> dict[str, int]:
        """The Windows files that back the nodes' RAM ([whpx] ram_dir)."""
        from . import whpx_create

        kind = self.q.kind_of(shape)
        if self.ram_dirs.get(kind) is None:
            return {}
        opts = suite_shape.create_opts(self.q.cfg, kind)
        return whpx_create.queue_ram(
            nodes, opts, int(self.q.ops.spec(shape)["mem"])
        )

    def publish(self) -> None:
        """Write the queue's counted machines as its host-wide
        reservation.  Call with the host lock held."""
        q = self.q
        with q.lock:
            recs = [r.copy() for r in q.state["vms"] if self._counted(r)]
        machines = [self._machine(rec) for rec in recs]
        try:
            if self.reservation is None:
                self.reservation = disk_reserve.Reservation(
                    self.reserve_dir, str(getattr(q.ops, "owner", ""))
                )
            self.reservation.set(machines, self._shared_bases())
        except OSError as e:
            self._errors += 1
            if self._errors <= 3:
                q.log(f"disk: cannot write the queue's reservation: {e}")

    def candidate(
        self,
        shape: str,
        suite: str | None = None,
        kind: str = disk_usage.ORDINARY,
        name: str | None = None,
    ) -> disk_reserve.Machine:
        """Build one machine's claims with the same history and fallback as admit."""
        name = name or uuid.uuid4().hex
        return self._machine(
            self._candidate_fields(
                name, shape, kind, [suite] if suite else None
            )
        )

    def _candidate_fields(
        self, vm: str, shape: str, kind: str, suites: list[str] | None = None
    ) -> dict[str, Any]:
        forecast = self.forecast(shape, suites, kind=kind)
        budget = self._budget(shape, kind, suites=suites, forecast=forecast)
        fields = {
            "name": vm,
            "shape": shape,
            **self._forecast_fields(vm, shape, forecast),
        }
        if kind == disk_usage.TEMPLATE:
            fields["template"] = True
        if budget is not None:
            growth, limit = budget
            fields.update(
                disk_estimate=[growth.root, growth.data],
                disk_capacity=[limit.root, limit.data],
            )
            if all(
                metric in forecast
                for metric in (resource_estimate.ROOT, resource_estimate.DATA)
            ):
                fields["disk_forecast"] = {
                    metric: forecast[metric].row()
                    for metric in (
                        resource_estimate.ROOT,
                        resource_estimate.DATA,
                    )
                }
        return fields

    def admit(
        self, vm: str, shape: str, suite: str | None = None
    ) -> disk_floor.Room:
        """Room for machine *vm*; when there is, it counts from now,
        for every admitter on the host."""
        with self.q.lock:
            current = self.q.live_record(vm) or {}
            base = disk_reserve.SharedBase.of(current)
        fields = self._candidate_fields(
            vm, shape, self.job_kind(current), [suite] if suite else None
        )
        if base is not None:
            fields.update(base.as_dict())
        if template_path := current.get("template_path"):
            fields["template_path"] = template_path
        with self._admit, disk_reserve.host_lock(self.reserve_dir):
            r = self.room(self._machine(fields))
            cache = getattr(self.q, "fork_cache", None)
            while not r.ok and cache is not None:
                short = max(
                    (
                        r.floor
                        + r.guard
                        + fs.owed
                        + r.need[str(fs.path)]
                        - fs.free
                        for fs in r.filesystems
                        if self.fork_dir in fs.paths
                    ),
                    default=0,
                )
                if short <= 0 or not cache.trim(reclaim=short):
                    break
                r = self.room(self._machine(fields))
            if r.ok:
                with self.q.lock:
                    rec = self.q.live_record(vm)
                    if rec is not None:
                        rec.update(fields)
                        rec["disk_admitted"] = True
                        if fields["resource_forecast"] or base is not None:
                            self.q.save()
                self.publish()
            return r

    def wait(self, seconds: float) -> None:
        with self.cond:
            self.cond.wait(seconds)

    def unreserve(self) -> None:
        """A machine let through was not made: publish the queue's
        reservation without it now, not at the next tick, and wake the
        queue's creates waiting for room."""
        with disk_reserve.host_lock(self.reserve_dir):
            self.publish()
        with self.cond:
            self.cond.notify_all()

    def start(self) -> None:
        self.thread = threading.Thread(
            target=self.run, name="disk-watch", daemon=True
        )
        self.thread.start()

    def stop(self) -> None:
        self.done.set()
        with self.cond:
            self.cond.notify_all()
        if self.thread is not None:
            self.thread.join(10)
        # The file stays while the queue's VMs exist (disk_reserve).
        if self.reservation is not None:
            self.reservation.release()

    def run(self) -> None:
        while not self.done.wait(DISK_POLL_S):
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 -- keep watching
                self._errors += 1
                if self._errors <= 3:
                    self.q.log(f"disk watch: error {e!r}")

    def tick(self) -> None:
        q = self.q
        self._sample_running()
        with disk_reserve.host_lock(self.reserve_dir):
            r = self.room()
            cache = getattr(q, "fork_cache", None)
            if cache is not None and self.floor:
                short = max(
                    (
                        self.floor + DISK_GUARD - fs.free
                        for fs in r.filesystems
                        if self.fork_dir in fs.paths
                    ),
                    default=0,
                )
                if short > 0 and cache.trim(reclaim=short):
                    r = self.room()
            evicted = self._protect(r)
            self.publish()
        if evicted:
            q.save()
        self.last = r
        low = bool(r.low)
        if low and not self.low:
            where = ", ".join(
                f"{f.path} {disk_floor.fmt(f.free)}" for f in r.low
            )
            q.log(
                f"disk: free space below the floor of "
                f"{disk_floor.fmt(self.floor)} ({where}); no new machines "
                "until it is back.  Other users' VMs on that filesystem "
                "may pause too: `ltvm list` shows them"
            )
        elif self.low and not low:
            q.log("disk: free space back above the floor")
        self.low = low
        self.scan(resume=not low)
        with q.lock:
            disk = {
                "floor": self.floor,
                "low": low,
                "io_error": {k: list(v) for k, v in self.io_error.items()},
            }
            if r.shared_bases:
                disk["shared_bases"] = r.shared_bases
            if q.state.get("disk") != disk:
                q.state["disk"] = disk
                q.save()
        with self.cond:
            self.cond.notify_all()

    def scan(self, resume: bool) -> None:
        """Ask the queue's running guests for QEMU's run state; with
        *resume*, cont those paused on a write error."""
        q = self.q
        with q.lock:
            recs = [
                (str(r["name"]), str(r.get("shape") or "single"))
                for r in q.state["vms"]
                if r["destroyed"] is None and r.get("booted")
            ]
        seen: dict[str, list[str]] = {}
        for name, sh in recs:
            states = q.ops.run_states(name, sh)
            bad = sorted(n for n, st in states.items() if st == "io-error")
            if bad:
                seen[name] = bad
        for name, bad in seen.items():
            if name not in self.io_error:
                q.log(
                    f"{name}: QEMU paused {', '.join(bad)} on a disk write "
                    "error (io-error)"
                    + ("" if resume else "; resumed once space is back")
                )
        live = {name for name, _ in recs}
        for name in (set(self.io_error) - set(seen)) & live:
            q.log(f"{name}: running again")
        if resume:
            for name, bad in list(seen.items()):
                # One the memory watcher paused is its to resume.
                if q.watch is not None and name in q.watch.paused:
                    continue
                if all(q.ops.cont_node(n) for n in bad):
                    q.log(f"{name}: sent QMP cont to {', '.join(bad)}")
        self.io_error = seen
