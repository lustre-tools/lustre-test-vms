"""Which job a suite queue runs next, and on which machine: the room the
host has, what each machine takes of it, and the limits.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections import Counter
from dataclasses import replace

from . import (
    disk_floor,
    disk_reserve,
    disk_usage,
    queue_base,
    resource_estimate,
    suite_plan,
    suite_schedule,
    suite_shape,
)
from .queue_base import (
    CONTROL,
    MAX_SETUP_FAILURES,
    _fmt,
    control_values,
    fork_group,
    job_setup,
    job_shape,
    machine_caps,
)
from .queue_forks import Forks
from .queue_job import Job
from .queue_mounts import Mounts, run_key, snapshot_key
from .queue_ops import unmerged
from .queue_state import QueueState
from .queue_watch import DiskWatch
from .suite_shape import keeps_mounted

SHAPE_RETRY_SECONDS = 15.0
# How long the scheduler finds no disk for a machine before it says so.
SHORT_LOG_SECONDS = 60.0


class Scheduler:
    """The machines that hold room (allocations), the shapes that cannot
    be made, and the choice of the next job.  suite_schedule has the
    arithmetic.  The caller of allocate, let_go, select_job, dead_end and
    reserve_job has the queue's lock; the others take it, and
    refresh_resources measures the host outside it."""

    def __init__(self, q: QueueState, forks: Forks, mounts: Mounts) -> None:
        self.q = q
        self.forks = forks
        self.mounts = mounts
        # The worker slots running, per kind of machine, by index: a
        # slot over the kind's limit (lowered by --set) retires when its
        # job ends.
        self.slots: dict[str, set[int]] = {}
        self.allocations: dict[str, tuple[Job, float]] = {}
        # Those of them no worker has any more, whose machine could not
        # be destroyed: it is still up, so it keeps its room and its place
        # under the limit.
        self.left_over: set[str] = set()
        self.unavailable: dict[str, tuple[float, str]] = {}
        # Worker errors per shape since one of its jobs last ended.
        self.worker_errors: Counter[str] = Counter()
        self.capacity: suite_schedule.Host | None = None
        self.short: dict[str, str] = {}
        self.resource_jobs: dict[
            tuple[str, str, str],
            tuple[disk_reserve.Machine, dict[str, resource_estimate.Estimate]],
        ] = {}
        self.resource_dirty = True

    def allocate(self, name: str, job: Job) -> None:
        """Set aside the room of machine *name*, planned for *job*."""
        self.allocations[name] = (job, queue_base.now())

    def allocated(self, name: str) -> Job | None:
        """The job *name* has its room for."""
        allocation = self.allocations.get(name)
        return allocation[0] if allocation is not None else None

    def let_go(self, name: str, *, gone: bool) -> None:
        """No thread has *name* any more: its room is free if it is gone."""
        if gone:
            self.allocations.pop(name, None)
        else:
            self.left_over.add(name)

    def unused_index(self, kind: str, shape: str) -> int | None:
        for idx in range(1, len(self.q.jobs()) + 1):
            vm = self.q.machine_name(kind, idx)
            if (
                vm not in self.allocations
                and self.q.live_record(vm) is None
                and not self.q.ops.exists(vm, shape)
            ):
                return idx
        return None

    def over_limit(self, kind: str) -> bool:
        """More slots of *kind* run than its limit allows (--set)."""
        with self.q.lock:
            return len(self.slots.get(kind, ())) > self.q.max_of(kind)

    def retire(self, kind: str, idx: int) -> bool:
        """Retire slot *idx* if its kind has more slots than its limit:
        True when the slot should destroy its machine and stop."""
        with self.q.lock:
            slots = self.slots.get(kind, set())
            if idx in slots and len(slots) > self.q.max_of(kind):
                slots.discard(idx)
                return True
            return False

    def pending_for(self, vm: str, shape: str = "single") -> list[Job]:
        """The pending jobs of *shape* that *vm* may take: not one that
        gets a fork of its own, nor a fresh one (mark_fresh) once it has
        run a job."""
        rec = self.q.live_record(vm) or {}
        ran = bool(rec.get("ran"))
        snap = self.mounts.usable_snapshot(rec, shape)
        return [
            j
            for j in self.q.jobs()
            if j.state == "pending"
            and job_shape(j) == shape
            and not fork_group(j)
            and not (
                ran
                and j.fresh
                # A restore brings back the guest as it was before any
                # job ran.
                and not (snap and snap["key"] == snapshot_key(j))
            )
        ]

    def pending_of(self, shape: str) -> int:
        return sum(
            1
            for j in self.q.jobs()
            if j.state == "pending" and job_shape(j) == shape
        )

    def block_shape(self, shape: str, reason: str) -> None:
        with self.q.lock:
            t = time.monotonic()
            if previous := self.unavailable.get(shape):
                if previous[0] <= t:
                    self.unavailable[shape] = (math.inf, reason)
                return
            self.unavailable[shape] = (t + SHAPE_RETRY_SECONDS, reason)
            self.q.log(
                f"{shape}: {reason}, retrying in {_fmt(SHAPE_RETRY_SECONDS)}"
            )

    def unblock(self, shape: str) -> None:
        with self.q.lock:
            self.unavailable.pop(shape, None)

    def count_error(self, shape: str) -> None:
        """Give *shape* up after as many worker errors in a row as failed
        setups: its next job would only meet the same one, all night."""
        with self.q.lock:
            self.worker_errors[shape] += 1
            if self.worker_errors[shape] >= 2 * MAX_SETUP_FAILURES:
                self.unavailable[shape] = (math.inf, "worker errors")

    def clear_errors(self, shape: str) -> None:
        self.worker_errors.pop(shape, None)

    def resource_key(
        self, job: Job, vm: str | None = None
    ) -> tuple[str, str, str]:
        name = vm or job.vm
        rec = self.q.live_record(name) if name else None
        if name in self.forks.sources:
            mode = disk_usage.TEMPLATE
        elif rec is not None:
            mode = DiskWatch.job_kind(rec)
        else:
            group = fork_group(job)
            if group in self.forks.pending:
                mode = disk_usage.TEMPLATE
            else:
                mode = (
                    disk_usage.FORK
                    if group in self.forks.ready
                    else disk_usage.ORDINARY
                )
        return job_shape(job), job.suite, mode

    def refresh_resources(self) -> None:
        assert self.q.disk is not None
        with self.q.lock:
            for name in list(self.forks.sources):
                rec = self.q.live_record(name)
                if (
                    rec
                    and rec["result"]
                    in ("template cancelled", "template cleanup pending")
                    and not self.q.ops.exists(name, self.q.shape_of(name))
                ):
                    self.q.not_made(rec)
                    self.allocations.pop(name, None)
                    self.forks.sources.remove(name)
            keys = {self.resource_key(j) for j in self.q.jobs()}
            caps = machine_caps(self.q.cfg)
            target = self.q.cfg["resource_target"]
            # Before the measuring: a change made while it runs is for
            # the next one.
            self.resource_dirty = False
        resources = {
            (shape, suite, mode): (
                self.q.disk.candidate(shape, suite, kind=mode),
                self.q.disk.forecast(shape, [suite], kind=mode),
            )
            for shape, suite, mode in keys
        }
        room = (
            self.q.disk.planning_baseline(m for m, _ in resources.values())
            if self.q.disk.floor
            else None
        )
        capacity = suite_schedule.host(
            target,
            self.q.ops.owner,
            {
                str(f.path): max(0, f.free - f.owed - room.floor)
                for f in room.filesystems
            }
            if room is not None
            else {},
            caps,
        )
        if room is not None:
            capacity = replace(
                capacity,
                disk_paths={
                    path: str(f.path)
                    for f in room.filesystems
                    for path in f.paths
                },
                disk_k=disk_floor.packing_k(),
            )
        with self.q.lock:
            self.capacity = capacity
            self.resource_jobs = resources

    def scheduled_job(
        self,
        j: Job,
        vm: str | None = None,
        *,
        active: str | None = None,
    ) -> suite_schedule.Job:
        assert self.capacity is not None
        shape = job_shape(j)
        spec = self.q.ops.spec(shape)
        nodes, _, mem = suite_shape.size(spec)
        vcpus = self.q.planned_vcpus(shape)
        kind = self.q.kind_of(shape)
        resource_key = self.resource_key(j, vm or active)
        rec = self.q.live_record(active or vm or "")
        machine, forecast = self.resource_jobs.get(resource_key, (None, {}))
        if self.q.disk is not None:
            if machine is None:
                _, suite, mode = resource_key
                machine = self.q.disk.candidate(shape, suite, kind=mode)
                forecast = self.q.disk.forecast(shape, [suite], kind=mode)
            if active and rec and self.q.disk._counted(rec):
                machine = self.q.disk._machine(rec)
            if resource_key[2] == disk_usage.TEMPLATE and machine is not None:
                machine = replace(machine, snap_dir=machine.root_dir)
        forked = resource_key[2] == disk_usage.FORK
        source = resource_key[2] == disk_usage.TEMPLATE
        pooled_working_set = bool(
            (forked or source)
            and self.capacity.pool is not None
            and resource_estimate.MEMORY in forecast
        )
        template = (
            self.forks.templates.get(self.forks.ready.get(fork_group(j), ""))
            if forked and not pooled_working_set
            else None
        )
        if template is not None:
            mem = template.working_mb
        elif forked and rec is not None and not pooled_working_set:
            mem = int(rec.get("fork_working_mb") or mem)
        demand = self.capacity.demand(
            kind,
            nodes,
            math.ceil(mem / nodes),
            vcpus,
            forked or source or unmerged(self.q.cfg, spec),
            machine,
            forecast,
            pool_unmerged=pooled_working_set,
        )
        if active and self.capacity.held:
            names = (rec or {}).get("resource_nodes") or suite_shape.node_names(
                active, spec
            )
            held = sum(self.capacity.held.get(name, 0) for name in names)
            demand = replace(demand, mem=max(demand.mem, held))
        mount = suite_plan.MOUNT_JOB_SECONDS
        reuse = mount - job_setup(j)
        if vm and rec and rec.get("mounted") == run_key(j):
            reuse -= mount - suite_plan.KEPT_MOUNT_JOB_SECONDS
        setup = reuse if vm else suite_schedule.BRING_UP[kind] + reuse
        if forked:
            startup = 8.0 if kind == suite_shape.CLUSTER else 3.0
            setup += startup
            if not j.fork_base:
                setup += suite_plan.KEPT_MOUNT_JOB_SECONDS - mount
            if not vm:
                setup -= suite_schedule.BRING_UP[kind]
        suite, env = run_key(j)
        key = (suite, *env)
        return suite_schedule.Job(
            j,
            shape,
            demand,
            setup,
            reuse,
            key if not forked and keeps_mounted(self.q.cfg, spec) else (),
            reusable=not forked,
        )

    def select_job(self, vm: str | None = None) -> suite_schedule.Job | None:
        if self.capacity is None or self.q.stopping:
            return None
        t = queue_base.now()
        active = []
        for name, (entry, since) in self.allocations.items():
            if name == vm:
                continue
            j = self.scheduled_job(entry, active=name)
            att = (entry.attempts or [{}])[-1]
            if entry.state == "running" and att.get("vm") == name:
                since = att["started"]
                j.setup = 0.0
            reserve = (
                suite_schedule.BRING_UP[j.demand.kind]
                + suite_plan.MOUNT_JOB_SECONDS
                if name in self.forks.sources
                else j.reserve
            )
            left = reserve - (t - since)
            if name in self.left_over:
                left = math.inf
            # An overrun is still holding its entire machine.
            active.append(
                suite_schedule.Allocation(
                    j.demand, left if left > 0 else reserve
                )
            )
        usable = (
            {id(j) for j in self.pending_for(vm, self.q.shape_of(vm))}
            if vm
            else set()
        )
        retry_at = time.monotonic()
        pending = [
            self.scheduled_job(j, vm if id(j) in usable else None)
            for j in self.q.jobs()
            if j.state == "pending"
            and fork_group(j) not in self.forks.building
            and (
                id(j) in usable
                or self.unavailable.get(job_shape(j), (0.0, ""))[0] <= retry_at
            )
            and self.q.max_of(self.q.kind_of(job_shape(j))) > 0
            and not self.over_limit(self.q.kind_of(job_shape(j)))
        ]
        capacity = self.capacity
        if (
            vm
            and (kind := self.q.kind_of(self.q.shape_of(vm))) in capacity.caps
        ):
            # The limit is on machines made, and *vm* is up already.  One
            # that retire() gave up counts until it is destroyed, and *vm*
            # is not to leave for it: both would be gone, and one made
            # again.
            up = 1 + sum(a.demand.kind == kind for a in active)
            capacity = replace(
                capacity,
                caps=capacity.caps | {kind: max(up, capacity.caps[kind])},
            )
        chosen = suite_schedule.choose(
            pending, active, capacity, reusable=usable
        )
        if vm is None:
            self.short = {}
            if chosen is None and pending:
                head = max(pending, key=lambda j: float(j.entry.est))
                self.short = self.capacity.lacks(
                    [*(a.demand for a in active), head.demand]
                )
        return chosen

    def note_short(self) -> None:
        """Record what keeps the next machine from being made, for
        --status.  A lack of disk is logged too, once it has lasted: the
        queue may then sit with few machines, or none."""
        was = self.q.state.get("short")
        if not self.short:
            if was:
                self.q.state["short"] = None
                self.q.save()
            return
        if was and was["reasons"].keys() == self.short.keys():
            since, logged = was["since"], was["logged"]
        else:
            since, logged = queue_base.now(), False
        if (
            "disk" in self.short
            and not logged
            and queue_base.now() - since >= SHORT_LOG_SECONDS
        ):
            self.q.log(f"no room for another machine: {self.short['disk']}")
            logged = True
        entry = {"reasons": self.short, "since": since, "logged": logged}
        if entry != was:
            self.q.state["short"] = entry
            self.q.save()

    def dead_end(self) -> list[str] | None:
        """No worker is left and select_job() found nothing: why the
        pending jobs will not run, or None when one's shape is to be
        tried again."""
        pending = Counter(
            job_shape(j) for j in self.q.jobs() if j.state == "pending"
        )
        blocked = {
            s: self.unavailable[s] for s in pending if s in self.unavailable
        }
        if any(
            retry < math.inf and self.q.max_of(self.q.kind_of(shape)) > 0
            for shape, (retry, _) in blocked.items()
        ):
            return None
        return [
            *(
                f"{shape}: {pending[shape]} pending jobs left after {reason}"
                for shape, (_, reason) in blocked.items()
            ),
            *(f"pending jobs left: {r}" for r in self.short.values()),
        ]

    def reserve_job(self, vm: str, job: Job) -> None:
        job.state = "assigned"
        job.vm = vm
        self.allocate(vm, job)
        self.q.save()

    def take_ready(self, vm: str, shape: str) -> Job | None:
        """Reserve the job the scheduler has for *vm*, which is up, or one
        of the suite *vm* has mounted from its last run when that is at
        least half as long: it saves the cleanup, format and mount, and
        the half keeps the long jobs going first."""
        with self.q.lock:
            selected = self.select_job(vm)
            mine = self.pending_for(vm, shape)
            if selected is None or selected.entry not in mine:
                return None
            job = selected.entry
            last = (self.q.live_record(vm) or {}).get("mounted")
            same = [j for j in mine if last and run_key(j) == last]
            if same:
                longest = max(same, key=lambda j: float(j.est))
                if 2 * longest.est >= job.est:
                    job = longest
            self.reserve_job(vm, job)
            return job

    def apply_control(self) -> None:
        """Take the limits `--set` left in CONTROL: under a raised limit
        more machines start as there is room; a lowered one lets the
        running jobs finish, and each slot over it then destroys its
        machine and stops."""
        path = self.q.qdir / CONTROL
        if self.q.stopping or not path.exists():
            return
        taking = self.q.qdir / f".{CONTROL}.applying"
        try:
            os.replace(path, taking)
            want = json.loads(taking.read_text())
            if not isinstance(want, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError) as e:
            self.q.log(f"ignoring {path}: {e}")
            return
        finally:
            taking.unlink(missing_ok=True)
        try:
            new = control_values(want)
        except ValueError as e:
            self.q.log(f"ignoring {path}: {e}")
            return
        changes = []
        with self.q.lock:
            for key, value in new.items():
                old = self.q.cfg.get(key)
                if value != old:
                    self.resource_dirty = True
                    changes.append(f"{key} {old} -> {value}")
                    self.q.cfg[key] = value
            if changes:
                self.q.save()
        if not changes:
            return
        self.q.log(f"--set: {', '.join(changes)}")
        if "disk_floor" in new and self.q.disk is not None:
            self.q.disk.floor = disk_floor.floor_of(self.q.cfg)
        for kind in suite_shape.KINDS:
            surplus = len(self.slots.get(kind, ())) - self.q.max_of(kind)
            if surplus > 0:
                self.q.log(
                    f"{surplus} {kind} machine(s) over the limit: each is "
                    "destroyed when its job ends"
                )
