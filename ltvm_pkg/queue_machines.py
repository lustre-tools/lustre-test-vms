"""The life of a suite queue's machines: the gates before one is made, the
create and deploy or the fork, the template builds, and the destroy.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import (
    admission,
    launch_waits,
    mem_pool,
    mem_watch,
    qemu_run,
    queue_base,
    queue_share,
    suite_fork,
    suite_run,
    suite_shape,
    vm_fork,
)
from .queue_base import _fmt, fork_group, job_shape, wait_label
from .queue_forks import Forks
from .queue_job import Job, to_json
from .queue_mounts import run_key
from .queue_ops import NotOurs, unmerged
from .queue_scheduler import Scheduler
from .queue_state import QueueState
from .queue_watch import DISK_POLL_S
from .vm_state import ClusterInfo, VMInfo


class Retire(Exception):
    """A worker slot over its kind's limit, lowered by --set, while it
    waited to make a machine: the slot stops rather than make it."""


class Machines:
    """Makes and destroys machines, and keeps their records.  Its methods
    run in the worker or template thread of the machine they are about,
    and wait there."""

    def __init__(
        self, q: QueueState, scheduler: Scheduler, forks: Forks
    ) -> None:
        self.q = q
        self.scheduler = scheduler
        self.forks = forks
        # One cluster create at a time: two that each got some of their
        # nodes would wait on each other for memory.  A fork starts all of
        # its nodes or none (vm_launch.launch_together) and needs no turn.
        self.cluster_create = threading.Lock()
        # When the next machine may be made (packing_stagger apart), and
        # who waits for a turn; the condition guards both.
        self.stagger = threading.Condition()
        self.create_order: dict[str, float] = {}
        self.next_create = 0.0

    def bring_up(self, vm: str, idx: int, shape: str = "single") -> bool:
        rec = self.q.vm_record(vm, idx, shape)
        kind = self.q.kind_of(shape)
        self.q.ops.kinds[vm] = kind
        what = "" if shape == "single" else f" ({shape})"
        try:
            self.gate(vm, shape)
        except Retire:
            self.q.not_made(rec)
            raise
        try:
            with contextlib.ExitStack() as stack:
                if kind == suite_shape.CLUSTER:
                    if not self.cluster_create.acquire(blocking=False):
                        with self.held(vm, "cluster_lock"):
                            self.cluster_create.acquire()
                    stack.callback(self.cluster_create.release)
                self.q.log(f"{vm}: creating{what}")
                with self.held(vm, "create"):
                    ok = self.q.ops.create_owned(vm, shape)
        except NotOurs:
            with self.q.lock:
                rec["destroyed"] = queue_base.now()
                rec["result"] = "not ours"
                self.q.save()
            raise
        if ok:
            got, _ = launch_waits.read(self.q.ops.waits_path(vm))
            with self.q.lock:
                for reason, secs in got.items():
                    self._add_wait(rec, reason, secs)
                self.q.save()
        if ok:
            vcpus, mem, booted, nodes = self.q.ops.resources(vm, shape)
            with self.q.lock:
                rec["vcpus"], rec["mem"], rec["nodes"] = vcpus, mem, nodes
                rec["booted"] = booted or queue_base.now()
                self.q.save()
            self.q.log(f"{vm}: deploying")
            ok = self.q.ops.deploy(vm, shape)
        if not ok:
            with self.q.lock:
                rec["result"] = "setup failed"
            self.q.log(
                f"{vm}: create or deploy failed; see "
                f"{self.q.qdir / 'vms' / (vm + '.log')}"
            )
            if not self.tear_down(vm, shape):
                raise NotOurs(vm)
            return False
        with self.q.lock:
            rec["up"] = queue_base.now()
            rec["result"] = "up"
            self.q.save()
        waits = {r: s for r, s in rec["waits"].items() if s >= 1}
        waited = sum(waits.values())
        why = ", ".join(
            f"{_fmt(s)} {wait_label(r)}"
            for r, s in sorted(waits.items(), key=lambda w: -w[1])
        )
        self.q.log(
            f"{vm}: up after {_fmt(rec['up'] - rec['created'])}"
            + (f" (held {_fmt(waited)}: {why})" if waited >= 5 else "")
        )
        return True

    def bring_up_fork(self, vm: str, idx: int, job: Job) -> bool | None:
        shape = job_shape(job)
        group = job.fork_group
        if not group:
            return False
        with self.q.lock:
            digest = self.forks.ready.get(group)
            if digest is None:
                if group in self.forks.pending or group in self.forks.building:
                    return None
                self.q.log(
                    f"{vm}: fork template unavailable; requeueing on an ordinary VM"
                )
                return False
            template = self.forks.templates[digest]
            if digest not in self.forks.leases:
                borrowed = self.forks.cache.borrow(digest)
                if borrowed is None:
                    self.forks.ready.pop(group, None)
                    self.forks.pending[group] = (
                        self.q.jobs().index(job) + 1,
                        job,
                        template.key,
                    )
                    self.scheduler.resource_dirty = True
                    return None
                # Another queue may have rebuilt it since this one last held
                # it: same key, but files named after other machines.
                template, self.forks.leases[digest] = borrowed
                self.forks.templates[digest] = template
            template.references += 1
            rec = self.q.vm_record(vm, idx, shape)
            rec["fork_key"] = digest
            rec["fork_path"] = str(template.path)
            self.q.save()
        self.q.ops.kinds[vm] = self.q.kind_of(shape)
        try:
            self.gate(vm, shape, template.budgets)
            if self.q.stopping:
                self.forks.release(digest)
                self.q.not_made(rec)
                return False
            with self.held(vm, "inputs"):
                fresh_key = self.forks.template_inputs(job)
            if suite_fork.stale(fresh_key):
                raise RuntimeError(suite_fork.STALE)
            if fresh_key != template.key:
                raise RuntimeError("template inputs changed during the queue")
            started = time.monotonic()
            spec = self.q.ops.spec(shape)
            based = bool(job.fork_base)
            waits: dict[str, float] = {}
            stages: dict[str, float] = {}
            workers = template.launch(
                vm,
                self.q.ops.owner,
                int(self.q.cfg.get("create_wait", 1800)),
                layout=suite_fork.layout(spec) if based else None,
                waits=waits,
                stages=stages,
            )
            launched = time.monotonic()
            mounted = {}
            if not based:
                env = suite_fork.mount_env(spec, job)
                if self.q.cfg.get("short_timeouts"):
                    env = suite_run.short_timeouts_env(env)
                mounted = {
                    "fork_mount": self.check_fork_mount(
                        vm, shape, workers, env
                    ),
                    "mounted": run_key(job),
                }
                stages["mount"] = time.monotonic() - launched
            took = time.monotonic() - started - sum(waits.values())
            with self.q.lock:
                for reason, secs in waits.items():
                    self._add_wait(rec, reason, secs)
                if not based and not template.measured:
                    template.measure_workers(workers)
                    self.q.log(
                        f"{vm}: measured worker memory budgets "
                        f"{template.budgets} MiB for admission"
                    )
        except Retire:
            self.forks.release(digest)
            self.q.not_made(rec)
            raise
        except (
            OSError,
            RuntimeError,
            ValueError,
            SystemExit,
            subprocess.SubprocessError,
        ) as e:
            self.q.log(
                f"{vm}: fork setup failed ({e}); requeueing on an ordinary VM"
            )
            if not self.tear_down(vm, shape):
                raise NotOurs(vm) from e
            return False
        with self.q.lock:
            rec.update(
                up=queue_base.now(),
                booted=min(w.last_boot for w in workers),
                result="up",
                vcpus=sum(w.vcpus for w in workers),
                mem=sum(w.mem for w in workers),
                nodes=len(workers),
                fork_startup_s=round(took, 3),
                fork_stages={k: round(s, 3) for k, s in stages.items()},
                fork_working_mb=template.working_mb,
                **mounted,
            )
            self.q.save()
        waited = sum(waits.values())
        self.q.log(
            f"{vm}: fork ready in {took:.2f}s"
            + (f" after waiting {waited:.2f}s" if waited >= 0.01 else "")
        )
        return True

    def check_fork_mount(
        self, vm: str, shape: str, nodes: list[VMInfo], env: list[str]
    ) -> str:
        exec_node = self.q.ops._t(vm).exec_node
        clients = {exec_node}
        if self.q.ops.is_cluster(shape):
            clients.update(n.name for n in ClusterInfo.load(vm).client_nodes())
        return vm_fork.check_mounts(
            [node for node in nodes if node.name in clients], env
        )[exec_node]

    def prepare_fork(
        self,
        group: str,
        task: tuple[int, Job, dict[str, Any]],
        name: str,
    ) -> None:
        index, job, key = task
        shape = job_shape(job)
        rec = None
        made = False
        reason = "template preparation did not finish"
        try:
            with self.q.lock:
                if self.q.stopping or not self.forks.needed(group):
                    return
            # The tree may have been edited since the queue planned this.
            key = self.forks.template_inputs(job)
            if self.forks.borrow(group, key):
                return
            with self.q.lock:
                rec = self.q.vm_record(name, 0, shape)
                rec["template"] = True
                digest = vm_fork.template_id(key)
                rec["template_path"] = str(
                    self.forks.cache.root / f".new-{digest}-{name}"
                )
                self.q.save()
            self.gate(name, shape)
            with self.q.lock:
                needed = not self.q.stopping and self.forks.needed(group)
            if needed:
                self.q.log(f"{name}: preparing the fork template for {job.id}")
                made = self._prepare_fork(name, job, key)
            if needed:
                fresh_key = self.forks.template_inputs(job)
                if suite_fork.stale(fresh_key):
                    raise RuntimeError(suite_fork.STALE)
            if made:
                if not self.forks.borrow(group, fresh_key):
                    final = self.forks.cache.root / vm_fork.template_id(
                        fresh_key
                    )
                    if (final / vm_fork.MANIFEST).exists():
                        raise RuntimeError("prepared template is unavailable")
                    with self.q.lock:
                        self.forks.pending[group] = (index, job, fresh_key)
        except Retire:
            with self.q.lock:
                self.forks.pending[group] = task
            raise
        except (
            OSError,
            RuntimeError,
            ValueError,
            subprocess.SubprocessError,
        ) as e:
            reason = f"template preparation failed ({e})"
        finally:
            with self.q.lock:
                self.forks.building.discard(group)
                if (
                    not self.q.stopping
                    and group not in self.forks.ready
                    and group not in self.forks.pending
                ):
                    self.forks.give_up(group, reason)
            if rec is not None:
                if self.q.ops.exists(name, shape):
                    with self.q.lock:
                        rec["result"] = (
                            "template cancelled"
                            if self.q.stopping
                            else "template cleanup pending"
                        )
                        self.q.save()
                else:
                    self.q.not_made(
                        rec, result="template ready" if made else "not made"
                    )

    def _prepare_fork(self, name: str, job: Job, key: dict[str, Any]) -> bool:
        with self.q.lock:
            if self.q.stopping or not self.forks.needed(fork_group(job)):
                return False
        request = {
            "name": name,
            "job": job,
            "key": key,
            "config": self.q.cfg.copy(),
            "queue": str(self.q.qdir),
            "cache": str(self.forks.cache.root),
        }
        # It owns its cleanup even after the queue closes the lease and exits.
        pythonpath = [str(Path(__file__).resolve().parent.parent)]
        if extra := os.environ.get("PYTHONPATH"):
            pythonpath.append(extra)
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(pythonpath))
        spec = self.q.ops.spec(job_shape(job))
        starting_cluster = spec["kind"] == suite_shape.CLUSTER
        nodes = suite_shape.size(spec)[0]
        with contextlib.ExitStack() as starting:
            if starting_cluster:
                # Give every node a chance to launch before another cluster
                # takes the remaining room.
                starting.enter_context(self.cluster_create)
            reader, writer = os.pipe()
            try:
                with tempfile.TemporaryFile(mode="w+") as data:
                    json.dump(request, data, default=to_json)
                    data.seek(0)
                    proc = subprocess.Popen(
                        [
                            sys.executable,
                            "-m",
                            "ltvm_pkg.suite_queue",
                            str(reader),
                        ],
                        env=env,
                        stdin=data,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        pass_fds=(reader,),
                        start_new_session=True,
                    )
                while not self.q.stopping:
                    with self.q.lock:
                        if not self.forks.needed(fork_group(job)):
                            break
                    try:
                        return proc.wait(timeout=0.25) == 0
                    except subprocess.TimeoutExpired:
                        if starting_cluster:
                            infos = self.q.ops._infos(name, job_shape(job))
                            if len(infos) == nodes and all(
                                qemu_run.is_running(info) for info in infos
                            ):
                                starting.close()
                                starting_cluster = False
                return False
            finally:
                os.close(writer)
                os.close(reader)

    def tear_down(self, vm: str, shape: str | None = None) -> bool:
        """Destroy machine *vm* if it is the queue's.  False when one is
        left: not ours, or destroy failed (its record stays live, and its
        worker stops rather than make it again), or the runner is
        stopping (--resume finds it)."""
        if self.q.stopping:
            return False
        shape = shape or self.q.shape_of(vm)
        owned = self.q.ops.owned(vm, shape)
        gone = owned is None
        if owned:
            rec = self.q.live_record(vm)
            dest = self.q.qdir / ((rec or {}).get("crash_dest") or f"vms/{vm}")
            if error := (rec or {}).get("crash_error"):
                self.q.log(f"{vm}: kept, crash dump not saved: {error}")
                return False
            error = self.q.ops.retire(vm, shape, dest, per_node=False)
            if error:
                self.q.log(f"{vm}: {error}")
            gone = not error
        with self.q.lock:
            rec = self.q.live_record(vm)
            if rec is not None:
                if gone:
                    rec["destroyed"] = queue_base.now()
                    if rec["result"] in ("up", "creating"):
                        rec["result"] = "done"
                elif owned is False:
                    rec["destroyed"] = queue_base.now()
                    rec["result"] = "not ours"
                else:
                    rec["result"] = "destroy failed"
            self.q.save()
        if gone and self.q.watch is not None:
            self.q.watch.forget(vm)
        if (gone or owned is False) and rec and rec.get("fork_key"):
            self.forks.release(rec["fork_key"])
        if gone:
            self.q.log(f"{vm}: destroyed")
        elif owned is False:
            self.q.log(f"{vm}: belongs to someone else; left alone")
        return gone

    def gate(
        self, vm: str, shape: str = "single", budgets: list[int] | None = None
    ) -> None:
        """Under pooled packing, hold a machine's create while the
        watcher says the host is short, or while another queue is
        further below its fair share of the host, and start creates
        packing_stagger seconds apart, so a batch of guests does not
        boot, deploy and format at once.  A fork (it has *budgets*) does
        none of that, so it neither waits its turn nor takes one."""
        kind = self.q.kind_of(shape)
        self.disk_hold(vm, shape)
        w = self.q.watch
        if w is None:
            return
        if not self.q.stopping and not w.admitting():
            self.q.log(f"{vm}: waiting, host memory {w.level()}")
            with self.held(vm, "memory"):
                while not self.q.stopping and not w.admitting():
                    if self.scheduler.over_limit(kind):
                        raise Retire(vm)
                    w.changed.wait(mem_watch.POLL_S)
        self.share_hold(vm, shape, budgets)
        if budgets:
            return
        interval = w.packing.stagger
        if self.forks.scheduling:
            self.stagger_scheduled_create(vm, interval)
            return
        with self.stagger:
            pause = self.next_create - queue_base.now()
            if pause > 0:
                with self.held(vm, "stagger"):
                    time.sleep(pause)
            self.next_create = queue_base.now() + interval

    def stagger_scheduled_create(self, vm: str, interval: float) -> None:
        with self.q.lock:
            allocation = self.scheduler.allocations.get(vm)
            order = (
                allocation[1] if allocation is not None else queue_base.now()
            )
        with self.stagger:
            self.create_order[vm] = order
            try:

                def first() -> bool:
                    return vm == min(
                        self.create_order, key=self.create_order.__getitem__
                    )

                if self.next_create > queue_base.now() or not first():
                    with self.held(vm, "stagger"):
                        while not self.q.stopping:
                            if first():
                                pause = self.next_create - queue_base.now()
                                if pause <= 0:
                                    break
                                self.stagger.wait(pause)
                            else:
                                self.stagger.wait()
                if not self.q.stopping:
                    self.next_create = queue_base.now() + interval
            finally:
                self.create_order.pop(vm)
                self.stagger.notify_all()

    def disk_hold(self, vm: str, shape: str) -> None:
        """Hold a machine's create while a filesystem its disks go on
        would keep less than the floor free once it and the queue's
        running machines have grown to what they are expected to hold
        (disk_floor).  A machine let through counts as running for the
        next one's check, so two creates never take the same room."""
        d = self.q.disk
        if d is None:
            return
        kind = self.q.kind_of(shape)
        with self.q.lock:
            job = self.scheduler.allocated(vm)
            suite = job.suite if job is not None else None
        since: float | None = None
        with contextlib.ExitStack() as hold:
            while not self.q.stopping:
                r = d.admit(vm, shape, suite)
                if r.ok:
                    break
                if self.scheduler.over_limit(kind):
                    raise Retire(vm)
                if since is None:
                    since = queue_base.now()
                    hold.enter_context(self.held(vm, "disk"))
                    self.q.log(f"{vm}: waiting for disk space: {r.reason}")
                d.wait(DISK_POLL_S)
        if since is not None:
            self.q.log(
                f"{vm}: held {_fmt(queue_base.now() - since)} for disk space"
            )

    def share_hold(
        self, vm: str, shape: str, budgets: list[int] | None = None
    ) -> None:
        """Hold the create of *vm* while another queue waiting for room
        is further below its share and the room would not take both
        (queue_share), saying meanwhile that this queue waits too.
        launch_qemu checks the same as the guest starts; holding here
        keeps that wait from running out create's --wait."""
        if self.q.registration is None:
            return
        held: queue_share.Held | None = None
        since = queue_base.now()
        hold = contextlib.ExitStack()
        try:
            while not self.q.stopping:
                other = (
                    self.q.ops.share_yield(shape, budgets)
                    if budgets
                    else self.q.ops.share_yield(shape)
                )
                if other is None:
                    break
                if held is None:
                    spec = self.q.ops.spec(shape)
                    nodes = suite_shape.size(spec)[0]
                    kind = (
                        mem_pool.NODE
                        if self.q.ops.is_cluster(shape)
                        else mem_pool.SINGLE
                    )
                    mb, cpus = admission.queue_want(
                        int(spec["mem"]), kind, unmerged(self.q.cfg, spec)
                    )
                    held = queue_share.wait_marker(
                        self.q.ops.owner,
                        sum(budgets) if budgets else nodes * mb,
                        nodes * cpus,
                    )
                    hold.enter_context(self.held(vm, "share"))
                    self.q.log(
                        f"{vm}: waiting for "
                        f"{other.info.get('queue_dir') or other.owner}, "
                        "further below its share of the host"
                    )
                self.q.sleep(mem_watch.POLL_S)
        finally:
            hold.close()
            if held is not None:
                held.close()
                self.q.log(
                    f"{vm}: held {_fmt(queue_base.now() - since)} for fair share"
                )

    def machine_yields(self, vm: str, shape: str) -> bool:
        """Whether the machine *vm*, whose job just ended, should be
        destroyed rather than run the next: another queue waiting for
        room is further below its share than this one would be without
        it (queue_share.release_to).  Its worker then makes a machine
        again when share_hold lets it."""
        if self.q.registration is None or not self.scheduler.pending_of(shape):
            return False
        other = self.q.ops.share_release(shape)
        if other is None:
            return False
        self.q.log(
            f"{vm}: giving its room to "
            f"{other.info.get('queue_dir') or other.owner}, further "
            "below its share of the host"
        )
        return True

    @contextlib.contextmanager
    def held(self, vm: str, reason: str) -> Iterator[None]:
        """Say, in the machine's record, that its create is held for
        *reason* (WAIT_LABELS) while the block runs, and add the time
        to its waits; "create" is ltvm create itself, whose own holds
        launch_waits records."""
        rec = self.q.live_record(vm)
        if rec is None:
            yield
            return
        t0 = queue_base.now()
        with self.q.lock:
            rec["waiting"] = {"reason": reason, "since": t0}
            self.q.save()
        try:
            yield
        finally:
            with self.q.lock:
                rec["waiting"] = None
                if reason != "create":
                    self._add_wait(rec, reason, queue_base.now() - t0)
                self.q.save()

    @staticmethod
    def _add_wait(rec: dict[str, Any], reason: str, secs: float) -> None:
        w = rec.setdefault("waits", {})
        w[reason] = round(w.get(reason, 0.0) + secs, 1)
