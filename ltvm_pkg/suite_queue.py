"""ltvm suite queue: run many suites over short-lived VMs and clusters.

A static split (one VM per suite, or per fixed START_AT/STOP_AT range,
all made up front and kept to the end) left a December run 47% busy:
every VM waited for the slowest suite.  The older burndown queue packed
by CI estimates, which are 0.2x to 0.9x off locally, polled every 60 s
and kept every VM to the end of the queue.  Making and deploying a VM
now takes about half a minute, so this runner makes VMs only when there
is work for them and destroys each as soon as there is none:

- suite_plan cuts each suite into jobs of about --chunk-minutes by local
  timings;
- each job has a shape (suite_shape): a single VM, or a cluster with its
  node counts.  The longest pending job whose machine fits in the host's
  room (suite_schedule), and under --max-vms and --max-clusters, gets a
  worker.  It makes the machine (`ltvm create` + `deploy-lustre`, or
  `cluster create` + `cluster deploy`, the checkout's own ltvm, so each
  step has its own process and log), runs the job through suite_run's
  recipe, waits on the guest's run.sh rather than polling, collects, and
  takes the next job of the same shape;
- a worker with no job left of its machine's shape, or whose room a
  longer job is to have, destroys it at once and ends;
- a VM that crashes, stops answering or hangs past the job's limit is
  destroyed and made again.  The queue requeues the remaining subtests
  of a dead run after the last subtest seen starting.  Without progress,
  it retries the same selection once.

Everything goes in the queue directory: queue.json (the state, rewritten
on every change, which --resume reads), queue.log, vms/<name>.log
(create, deploy and destroy output, a cluster's under its name),
jobs/<job>/ (what `suite collect` makes, with the run's inputs.json;
retries may use jobs/.attempts/, and the log says how a retry's inputs
differ from the first attempt's) and summary.json.
"""

from __future__ import annotations

import errno
import math
import sys
import threading
from collections import Counter
from pathlib import Path
from typing import Any

from . import (
    queue_base,
    suite_run,
)
from .queue_attempts import Attempts
from .queue_base import (
    MAX_SETUP_FAILURES,
    Outcome,
    fork_group,
    job_shape,
)
from .queue_collect import Collector
from .queue_forks import Forks, fork_builder
from .queue_machines import Machines, Retire
from .queue_mounts import Mounts
from .queue_ops import NotOurs, Ops
from .queue_scheduler import Scheduler
from .queue_state import QueueState


class Queue(QueueState):
    """The dispatcher and the workers.  Each part below has one side of the
    queue: its state, and what it does to the QueueState it is given."""

    def __init__(
        self,
        qdir: Path,
        state: dict[str, Any],
        ops: Ops,
        use_json: bool = False,
    ) -> None:
        super().__init__(qdir, state, ops, use_json)
        self.mounts = Mounts(self)
        self.forks = Forks(self, self.mounts)
        self.scheduler = Scheduler(self, self.forks, self.mounts)
        self.machines = Machines(self, self.scheduler, self.forks)
        self.collector = Collector(self, self.mounts)
        self.attempts = Attempts(self, self.mounts, self.collector)
        self.threads: list[threading.Thread] = []
        self.changed = threading.Event()

    def stop(self) -> None:
        with self.lock:
            running = []
            for job in self.jobs():
                if job.get("vm") and job["state"] == "running":
                    att = job["attempts"][-1]
                    if att.get("timewarp_requested"):
                        att["clock_stop_requested"] = True
                        running.append((job["vm"], att["run_id"]))
            if not self.save(force=True) and running:
                print(
                    "warning: timewarp stop intent was not saved; "
                    "a resumed queue will stop adopted runs",
                    file=sys.stderr,
                    flush=True,
                )
            self.stopping = True
        # One unreachable guest must not delay the stop on every other VM.
        if running:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor() as pool:
                stops = [
                    pool.submit(suite_run.stop_clock, vm, run_id)
                    for vm, run_id in running
                ]
                for task in stops:
                    task.result()

    def retire_after_job(self, vm: str, shape: str, outcome: Outcome) -> bool:
        rec = self.live_record(vm) or {}
        return bool(
            rec.get("fork_key")
            or rec.get("crash_error")
            or (
                outcome.rebuild
                and not self.mounts.keep_for_restore(vm, shape, outcome)
            )
        )

    def worker(
        self,
        idx: int,
        adopt: dict[str, Any] | None = None,
        kind: str = "single",
    ) -> None:
        """Make the machine of slot *idx* of *kind* for the job reserved
        for it, run that job and then others of its shape, one after
        another, and destroy it when it is to run no more."""
        vm = self.machine_name(kind, idx)
        up = adopt is not None
        allocation = self.scheduler.allocations.get(vm)
        planned = allocation[0] if not up and allocation is not None else None
        starting = adopt if adopt is not None else planned
        shape = job_shape(starting) if starting is not None else ""
        job = adopt
        failures = errors = 0
        # A job just ended on the machine, which is still up.
        ended = False
        while not self.stopping:
            try:
                if job is not None:
                    outcome = self.attempts.follow(vm, job)
                    job = None
                    if self.retire_after_job(vm, shape, outcome):
                        if not self.machines.tear_down(vm, shape):
                            return
                        up = False
                    else:
                        ended = True
                if up and ended and self.machines.machine_yields(vm, shape):
                    if not self.machines.tear_down(vm, shape):
                        return
                    up = False
                ended = False
                if self.scheduler.retire(kind, idx):
                    if up or self.live_record(vm) is not None:
                        self.log(
                            f"{vm}: more {kind} machines than the limit of "
                            f"{self.max_of(kind)} now; destroying it"
                        )
                        self.machines.tear_down(vm, shape or None)
                    return
                if up and not self.scheduler.pending_for(vm, shape):
                    # Nothing left of this shape that this machine may
                    # run; a fresh job of it gets a new machine.
                    if not self.machines.tear_down(vm, shape):
                        return
                    up = False
                if not up:
                    if planned is None:
                        break
                    t0 = queue_base.now()
                    if fork_group(planned):
                        job = planned
                        restored = self.machines.bring_up_fork(vm, idx, job)
                        if not restored:
                            with self.lock:
                                if not self.stopping:
                                    if restored is False:
                                        job.pop("fork_group", None)
                                        job["fork_fallback"] = True
                                    self.release(job)
                            return
                        up = True
                    else:
                        up = self.machines.bring_up(vm, idx, shape)
                    if not up and self.watch and self.watch.killed_build(t0):
                        self.log(
                            f"{vm}: the watcher killed a build during its "
                            "setup; not counted as a failure"
                        )
                        continue
                    if not up:
                        failures += 1
                        if failures >= MAX_SETUP_FAILURES:
                            self.scheduler.block_shape(
                                shape, "create or deploy failed"
                            )
                            self.log(
                                f"{vm}: could not make the VM "
                                f"{failures} times; this worker stops"
                            )
                            break
                        continue
                    with self.lock:
                        self.scheduler.unavailable.pop(shape, None)
                job = job or planned or self.scheduler.take_ready(vm, shape)
                planned = None
                if job is None:
                    break
                outcome = self.attempts.launch(vm, job) or self.attempts.follow(
                    vm, job
                )
                job = None
                self.scheduler.worker_errors.pop(shape, None)
                if self.retire_after_job(vm, shape, outcome):
                    if not self.machines.tear_down(vm, shape):
                        return
                    up = False
                else:
                    ended = True
            except NotOurs:
                if job is not None and job["state"] == "assigned":
                    if fork_group(job):
                        job.pop("fork_group", None)
                        job["fork_fallback"] = True
                    self.release(job)
                self.log(f"{vm}: the name is someone else's VM; worker stops")
                return
            except Retire:
                if job is not None and job["state"] == "assigned":
                    self.release(job)
                self.log(
                    f"{vm}: not made: more {kind} machines than the "
                    f"limit of {self.max_of(kind)} now"
                )
                return
            except Exception as e:  # noqa: BLE001 -- the worker must clean up
                if isinstance(e, OSError) and e.errno == errno.ENOSPC:
                    # The host's disk, not the job or the machine: the
                    # job goes back whole, uncounted, as after an
                    # eviction, and the machine is remade once the disk
                    # watch sees room.
                    self.log(
                        f"{vm}: no space left on device"
                        + (f" ({e.filename})" if e.filename else "")
                        + (
                            f"; {job['id']} back to pending, not counted"
                            if job is not None
                            else ""
                        )
                    )
                else:
                    errors += 1
                    self.log(f"{vm}: worker error: {e!r}")
                    self.scheduler.count_error(shape)
                if job is not None:
                    self.drop_attempt(job)
                    job = None
                # The machine's state is unknown: make a fresh one.
                if up or self.live_record(vm) is not None:
                    if not self.machines.tear_down(vm, shape or None):
                        return
                up = False
                if errors >= MAX_SETUP_FAILURES:
                    self.log(f"{vm}: {errors} errors; this worker stops")
                    break
        if self.stopping:
            return
        if up or self.live_record(vm) is not None:
            self.machines.tear_down(vm, shape or None)

    def spawn(self, kind: str, idx: int, adopt: dict[str, Any] | None) -> None:
        """Start worker slot *idx* of *kind* (under self.lock)."""
        self.scheduler.slots.setdefault(kind, set()).add(idx)
        t = threading.Thread(
            target=self._slot,
            args=(idx, adopt, kind),
            name=self.machine_name(kind, idx),
            daemon=True,
        )
        self.threads.append(t)
        t.start()

    def _slot(self, idx: int, adopt: dict[str, Any] | None, kind: str) -> None:
        try:
            self.worker(idx, adopt, kind)
        finally:
            with self.lock:
                self.scheduler.slots.get(kind, set()).discard(idx)
                vm = self.machine_name(kind, idx)
                allocation = self.scheduler.allocations.get(vm)
                if allocation is not None and not self.stopping:
                    j = allocation[0]
                    if j["state"] == "assigned" and j.get("vm") == vm:
                        self.release(j)
                if self.live_record(vm) is None:
                    self.scheduler.allocations.pop(vm, None)
                else:
                    self.scheduler.left_over.add(vm)
                self.changed.set()

    def schedule_template(self, group: str) -> None:
        task = self.forks.pending.pop(group)
        index, job, _ = task
        name = self.forks.source_name(index)
        self.forks.building.add(group)
        self.forks.sources.add(name)
        self.scheduler.allocations[name] = (job, queue_base.now())

        def build() -> None:
            try:
                self.machines.prepare_fork(group, task, name)
            except Retire:
                pass
            finally:
                with self.lock:
                    if not self.ops.exists(name, job_shape(job)):
                        self.scheduler.allocations.pop(name, None)
                        self.forks.sources.discard(name)
                    else:
                        self.scheduler.left_over.add(name)
                    self.scheduler.resource_dirty = True
                    self.changed.set()

        thread = threading.Thread(target=build, name=name, daemon=True)
        self.threads.append(thread)
        thread.start()

    def run(self) -> None:
        self.forks.plan_pending()
        with self.lock:
            for j in self.jobs():
                if j["state"] == "running" and (vm := j.get("vm")):
                    self.log(f"{vm}: following {j['id']}")
                    self.scheduler.allocations[vm] = (j, queue_base.now())
                    self.spawn(self.kind_of(job_shape(j)), self.index_of(vm), j)
        refresh = 0.0
        while not self.stopping:
            self.scheduler.apply_control()
            if queue_base.now() >= refresh or self.scheduler.resource_dirty:
                self.scheduler.refresh_resources()
                refresh = queue_base.now() + 5.0
            with self.lock:
                while (selected := self.scheduler.select_job()) is not None:
                    group = fork_group(selected.entry)
                    if group in self.forks.pending:
                        self.schedule_template(group)
                        continue
                    kind = selected.demand.kind
                    for idx in range(1, len(self.jobs()) + 1):
                        vm = self.machine_name(kind, idx)
                        if (
                            vm not in self.scheduler.allocations
                            and self.live_record(vm) is None
                            and not self.ops.exists(vm, selected.shape)
                        ):
                            break
                    else:
                        self.scheduler.block_shape(
                            selected.shape, "no unused machine name"
                        )
                        continue
                    self.scheduler.reserve_job(vm, selected.entry)
                    self.spawn(kind, idx, None)
                self.scheduler.note_short()
                self.threads = [t for t in self.threads if t.is_alive()]
                if not self.threads:
                    pending = Counter(
                        job_shape(j)
                        for j in self.jobs()
                        if j["state"] == "pending"
                    )
                    blocked = {
                        s: self.scheduler.unavailable[s]
                        for s in pending
                        if s in self.scheduler.unavailable
                    }
                    if not any(
                        retry < math.inf
                        and self.max_of(self.kind_of(shape)) > 0
                        for shape, (retry, _) in blocked.items()
                    ):
                        for shape, (_, reason) in blocked.items():
                            self.log(
                                f"{shape}: {pending[shape]} pending jobs left after {reason}"
                            )
                        for reason in self.scheduler.short.values():
                            self.log(f"pending jobs left: {reason}")
                        break
            self.changed.wait(1)
            self.changed.clear()


# A runner that was going when ltvm was updated starts its template
# builds by this module's name, and takes exit status 0 for a build.
if __name__ == "__main__":
    sys.exit(fork_builder(int(sys.argv[1])))
