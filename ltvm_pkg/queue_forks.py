"""The fork templates of a suite queue: which its jobs need, which the
cache has, and how one is built.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import select
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import IO, Any

from . import (
    disk_floor,
    fork_cache,
    fork_net,
    suite_fork,
    suite_run,
    suite_shape,
    vm_fork,
)
from .queue_base import _fmt, fork_group, job_shape
from .queue_mounts import Mounts
from .queue_ops import BASE_OF, Ops
from .queue_state import QueueState
from .vm_state import EXIT_ERROR, EXIT_OK, ClusterInfo, VMInfo


def template_shape(job: dict[str, Any]) -> str:
    """The shape of the machine *job*'s fork template is made on."""
    return (BASE_OF if job.get("fork_base") else "") + job_shape(job)


def template_disk_bytes(spec: dict[str, Any]) -> int:
    nodes, _, memory = suite_shape.size(spec)
    ram = memory if nodes == 1 else math.ceil(memory * 0.75)
    return (ram + 576 * nodes) * disk_floor.MIB


class Forks:
    """The templates this queue's jobs start from, by template group
    (fork_group) and by digest (vm_fork.template_id).  The dispatcher and
    the workers share these, under the queue's lock."""

    def __init__(self, q: QueueState, mounts: Mounts) -> None:
        self.q = q
        self.mounts = mounts
        self.scheduling = bool(self.q.cfg.get("fork")) and any(
            fork_group(job) for job in self.q.jobs()
        )
        self.cache = fork_cache.Cache()
        self.templates: dict[str, vm_fork.Template] = {}
        self.ready: dict[str, str] = {}
        self.leases: dict[str, IO[str]] = {}
        self.pending: dict[str, tuple[int, dict[str, Any], dict[str, Any]]] = {}
        self.building: set[str] = set()
        self.sources: set[str] = set()

    def template_inputs(
        self,
        job: dict[str, Any],
        checked: dict[Any, list[Any]] | None = None,
    ) -> dict[str, Any]:
        shape = template_shape(job)
        return suite_fork.inputs(
            self.q.cfg,
            self.q.ops.spec(shape),
            job,
            self.q.ops.create_argv("template", shape),
            self.q.ops.deploy_argvs("template", shape),
            checked,
        )

    def disk_bytes(self, shape: str) -> int:
        """The disk saving a template of *shape* takes."""
        spec = self.q.ops.spec(shape)
        copy = 0
        # With no image to look at, the build fails before it saves one.
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            _, _, arts = suite_fork.artifacts(self.q.cfg, spec)
            copy = vm_fork.base_copy_bytes(Path(arts.image), self.cache.root)
        return template_disk_bytes(spec) + copy

    def build_template(
        self,
        vm: str,
        job: dict[str, Any],
        key: dict[str, Any],
    ) -> dict[str, Any]:
        shape = template_shape(job)
        started = time.monotonic()
        cache = self.cache
        cache.trim(extra=self.disk_bytes(shape))
        digest = vm_fork.template_id(key)
        partial = cache.root / f".new-{digest}-{vm}"
        partial.mkdir(mode=0o700)
        cluster_job = self.q.ops.is_cluster(shape)
        try:
            with contextlib.ExitStack() as stack:
                link = (
                    stack.enter_context(
                        fork_net.network(
                            shared=suite_fork.shared_ram(
                                self.q.ops.create_argv("template", shape)
                            ),
                            vnet_hdr=key.get("vnet_hdr", False),
                        )
                    )
                    if cluster_job
                    else None
                )
                nodes = self.q.ops.nodes(vm, shape)
                config = {}
                for i, name in enumerate(nodes, 100):
                    (partial / name).mkdir()
                    config[name] = {
                        "ram": str(partial / name / vm_fork.RAM),
                        "ip": f"10.77.0.{i if link else 15}",
                    }
                source = partial / "source.json"
                source.write_text(
                    json.dumps({"network": str(link or ""), "nodes": config})
                )
                self.q.log(f"{vm}: creating and deploying the fork template")
                if self.q.stopping or not self.q.ops.create_owned(
                    vm, shape, source
                ):
                    raise RuntimeError("template create failed")
                source.unlink()
                if not cluster_job:
                    vm_fork.seed_source_name(VMInfo.load(vm))
                elif self.q.ops.spec(shape).get("failover"):
                    for name in nodes:
                        vm_fork.hide_management_address(VMInfo.load(name))
                stamp = partial / "deployment.json"
                if self.q.stopping or not self.q.ops.deploy(vm, shape, stamp):
                    raise RuntimeError("template deploy did not complete")
                if job.get("fork_base"):
                    base = ""
                    suite_run.trim_root(VMInfo.load(vm))
                else:
                    run_id = f"{job['id']}.fork-mount.{time.time_ns()}"
                    mounted = self.mounts.mount_for_snapshot(
                        vm, job, run_id, preparing=True
                    )
                    if mounted is None:
                        raise RuntimeError(
                            f"template mount failed; see mounts/{vm}/{run_id}"
                        )
                    base = mounted
                vms = self.q.ops._infos(vm, shape)
                cluster = ClusterInfo.load(vm) if cluster_job else None
                if len(vms) != len(nodes):
                    raise RuntimeError("template lost a node")
                after = self.template_inputs(job)
                # Deploy can build or refresh the staging tree.
                if any(after[k] != v for k, v in key.items() if k != "staging"):
                    raise RuntimeError(
                        "VM compatibility inputs changed during template setup"
                    )
                if suite_fork.stale(after):
                    raise RuntimeError(f"after its deploy, {suite_fork.STALE}")
                if (
                    after["staging"]
                    and json.loads(stamp.read_text()) != after["staging"]
                ):
                    raise RuntimeError(
                        "Lustre staging changed after template deploy"
                    )
                after_id = vm_fork.template_id(after)
                if after_id != digest and not stack.enter_context(
                    cache.build(after_id)
                ):
                    return after
                final = cache.root / after_id
                if final.exists():
                    return after
                template = vm_fork.freeze(
                    vms,
                    partial,
                    final,
                    after,
                    base,
                    started,
                    cluster,
                    {},
                    cancelled=lambda: self.q.stopping,
                )
                cache.trim()
                self.q.log(
                    f"{vm}: fork template ready in {_fmt(template.seconds)} "
                    f"({template.working_mb} MiB for the first launch)"
                )
                return after
        finally:
            self.q.ops.cancel = None
            try:
                if self.q.ops.owned(vm, shape):
                    try:
                        self.q.ops.save_console(vm, self.q.qdir / "mounts" / vm)
                    finally:
                        if error := self.q.ops.retire(
                            vm, shape, self.q.qdir / "mounts" / vm
                        ):
                            raise RuntimeError(
                                f"{vm}: could not destroy the template machine: {error}"
                            )
            finally:
                if partial.exists():
                    shutil.rmtree(partial)

    def borrow(self, group: str, key: dict[str, Any]) -> bool:
        digest = vm_fork.template_id(key)
        with self.q.lock:
            if self.q.stopping:
                return False
            if digest not in self.leases:
                borrowed = self.cache.borrow(digest)
                if borrowed is None:
                    return False
                template, lease = borrowed
                self.templates[digest] = template
                lease.close()
            self.ready[group] = digest
        return True

    def plan(
        self, *, expire: bool = True
    ) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        pending = [
            job
            for job in self.q.jobs()
            if job["state"] == "pending" and fork_group(job)
        ]
        if not self.q.cfg.get("fork") or not pending:
            return []
        if expire:
            try:
                self.cache.expire()
            except OSError as e:
                self.q.log(f"fork cache cleanup: {e}")
        groups: dict[str, dict[str, Any]] = {}
        for job in pending:
            groups.setdefault(job["fork_group"], job)
        missing = []
        checked: dict[Any, list[Any]] = {}
        for group, job in groups.items():
            try:
                key = self.template_inputs(job, checked)
                if not self.borrow(group, key):
                    missing.append((group, job, key))
            except (OSError, RuntimeError, ValueError) as e:
                if expire:
                    self.give_up(group, f"template inputs unavailable ({e})")
        return missing

    def plan_pending(self, *, expire: bool = True) -> None:
        self.pending = {
            group: (index, job, key)
            for index, (group, job, key) in enumerate(
                self.plan(expire=expire), 1
            )
        }

    def give_up(self, group: str, reason: str) -> None:
        affected = []
        for job in self.q.jobs():
            if job["state"] == "pending" and fork_group(job) == group:
                job.pop("fork_group", None)
                job["fork_fallback"] = True
                affected.append(job["id"])
        if affected:
            self.q.log(
                f"{affected[0]}: using ordinary VMs for this template group ({reason})"
            )
            self.q.save()

    def needed(self, group: str) -> bool:
        return any(
            job["state"] == "pending" and fork_group(job) == group
            for job in self.q.jobs()
        )

    def source_name(self, index: int) -> str:
        return f"{self.q.cfg['prefix']}-t{index}-{uuid.uuid4().hex[:6]}"

    def release(self, key: str) -> None:
        with self.q.lock:
            template = self.templates.get(key)
            if template is not None and template.references:
                template.references -= 1
                if not template.references and (
                    lease := self.leases.pop(key, None)
                ):
                    lease.close()

    def close(self) -> None:
        with self.q.lock:
            for lease in self.leases.values():
                lease.close()
            self.leases.clear()


def fork_builder(lease: int) -> int:
    """The process that Machines._prepare_fork starts to build one
    template.  It gives up when the queue closes its end of *lease*."""
    control = select.poll()
    control.register(lease)
    if control.poll(0):
        os.close(lease)
        return EXIT_ERROR
    request = json.load(sys.stdin)
    qdir = Path(request["queue"])
    cfg = request["config"]
    ops = Ops(cfg, qdir)
    q = QueueState(qdir, {"config": cfg, "jobs": [], "vms": []}, ops)
    forks = Forks(q, Mounts(q))
    forks.cache = fork_cache.Cache(Path(request["cache"]))
    name, job, key = request["name"], request["job"], request["key"]
    cancel = threading.Event()
    ops.cancel = cancel

    def watch_lease() -> None:
        with os.fdopen(lease, "rb") as f:
            f.read(1)
        q.stopping = True
        cancel.set()
        # Disconnect in-flight guest SSH and migration calls. The
        # build thread still owns disk and VM cleanup.
        from .vm_commands import qmp_execute

        for node in ops._infos(name, job_shape(job)):
            if node.owner_id == ops.owner:
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    qmp_execute(node.socket_path, "quit", timeout=1)

    threading.Thread(target=watch_lease, daemon=True).start()
    try:
        digest = vm_fork.template_id(key)
        while not cancel.is_set():
            with forks.cache.build(digest) as locked:
                if locked and not cancel.is_set():
                    if suite_fork.stale(key):
                        # Another queue may have built it meanwhile.
                        now_key = forks.template_inputs(job)
                        if (
                            forks.cache.root
                            / vm_fork.template_id(now_key)
                            / vm_fork.MANIFEST
                        ).is_file():
                            return EXIT_OK
                    if not (
                        forks.cache.root / digest / vm_fork.MANIFEST
                    ).is_file():
                        forks.build_template(name, job, key)
                    return EXIT_OK
            if borrowed := forks.cache.borrow(digest):
                borrowed[1].close()
                return EXIT_OK
            cancel.wait(0.25)
    except (
        OSError,
        RuntimeError,
        ValueError,
        SystemExit,
        subprocess.SubprocessError,
    ) as e:
        if cancel.is_set() and not ops.exists(name, job_shape(job)):
            q.log(f"{name}: discarded cancelled fork preparation")
        else:
            q.log(f"{name}: template preparation failed ({e})")
    return EXIT_ERROR
