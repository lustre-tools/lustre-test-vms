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
  node counts.  Up to --max-vms single-VM workers and --max-clusters
  cluster workers (never more of a kind than it has jobs) each make a
  machine of the shape the longest pending job wants (`ltvm create` +
  `deploy-lustre`, or `cluster create` + `cluster deploy`, the
  checkout's own ltvm, so each step has its own process and log), take
  the longest job of that shape, run it through suite_run's recipe,
  wait on the guest's run.sh rather than polling, collect, and take the
  next of the same shape;
- a worker with no job left of its machine's shape destroys it at once,
  and makes one of another shape of its kind if that has jobs;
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

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import select
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from . import (
    deploy,
    disk_floor,
    disk_reserve,
    disk_usage,
    fork_cache,
    fork_net,
    launch_waits,
    ltsh_placement,
    ltsh_preflight,
    ltsh_queue,
    mem_packing,
    mem_pool,
    mem_snapshot_qmp,
    mem_watch,
    mount_state,
    page_reporting,
    qemu_run,
    queue_share,
    random_order,
    remote_host,
    resource_estimate,
    run_record,
    suite_capture,
    suite_changes,
    suite_fork,
    suite_needs,
    suite_nested,
    suite_plan,
    suite_require,
    suite_run,
    suite_schedule,
    suite_shape,
    suite_slow,
    vm_claim,
    vm_fork,
    vm_power,
)
from .host_setup import is_macos
from .qemu_run import die
from .suite_run import RunOptions, RunStatus, SuiteTarget, Unreachable
from .suite_shape import keeps_mounted
from .suite_shape import snapshot_shape_refusal as snapshot_shape_refusal
from .vm_state import (
    DISK_CACHE_MODES,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_UNMET,
    ClusterInfo,
    ClusterNotFound,
    VMInfo,
    VMNotFound,
)

if TYPE_CHECKING:
    from . import queue_hosts

DEFAULT_CHUNK_MINUTES = 40.0
STATE = "queue.json"
LOG = "queue.log"
LOCK = ".runner.lock"
# `--set` writes the runner's new limits here; the runner applies them
# within a second and removes it.
CONTROL = "control.json"
# How often the disk watch measures free space and asks the queue's
# guests whether QEMU paused them on a write error.
DISK_POLL_S = 10
DISK_GUARD = disk_floor.GUARD
# One blocking wait in the guest lasts this long, so the runner looks at
# the job's time limit in between.
WAIT_WINDOW = 120
# How long a node may not answer before its job is lost.  A crash,
# dumped and rebooted, is back well inside it.
LOST_SECONDS = 600
RETRY_PAUSE = 10
TERMINAL_RECOVERY_SECONDS = 60
MAX_ATTEMPTS = 2
# A worker whose VM cannot be made this many times in a row stops.
MAX_SETUP_FAILURES = 2
SHAPE_RETRY_SECONDS = 15.0
DEFAULT_PREFIX = "ltvmq"
DEFAULT_MAX_VMS = 4
DEFAULT_MAX_CLUSTERS = 1
# What auster records beside the subtests: counted only when they fail.
FRAMEWORK_STEPS = frozenset({"setup", "cleanup"})
# Skips the run's own exclusions make (EXCEPT, ALWAYS_EXCEPT, SLOW,
# whose message replaces the other two): not the shape's doing, so not
# a placed subtest's error.
_EXCLUDED_SKIP = re.compile(r"^skipping ((ALWAYS )?excluded|SLOW) test ")


def now() -> float:
    return time.time()


# Why a machine's create was held before its VM booted: the queue's own
# gates, and the holds launch_qemu records inside create (launch_waits).
WAIT_LABELS = {
    "disk": "disk space",
    "memory": "host memory",
    "cpu": "host CPUs",
    "share": "fair share",
    "stagger": "create stagger",
    "cluster_lock": "another cluster's create",
    "launch_lock": "another machine's start",
    "inputs": "the template check",
    "create": "making the VM",
    "unknown": "not broken down",
    "limit": "the machine limit",
}
# How long the scheduler finds no disk for a machine before it says so.
SHORT_LOG_SECONDS = 60.0


def wait_label(reason: str) -> str:
    return WAIT_LABELS.get(reason, reason)


def _fmt(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


# -- talking to ltvm and the guest ----------------------------------------


def _note(f: Any, text: str) -> None:
    """Write a line to an ltvm child's log; a full filesystem loses the
    line, not the command."""
    try:
        f.write(text)
        f.flush()
    except OSError as e:
        if e.errno != errno.ENOSPC:
            raise


def machine_name(prefix: str, cluster: bool, idx: int) -> str:
    separator = "-cl" if cluster else "-" if prefix[-1:].isdigit() else ""
    return f"{prefix}{separator}{idx}"


class Ops:
    """What a worker does to machines and guests.  The tests replace it.

    A machine is a single VM or a cluster, named by the queue and made
    to one of its shapes (suite_shape): the lifecycle methods take the
    shape's name, which the config resolves.  The guest methods take
    only the machine's name: a cluster is run from its local node, as
    `suite run` runs it."""

    def __init__(self, cfg: dict[str, Any], qdir: Path) -> None:
        self.cfg = cfg
        self.qdir = qdir
        # The kind of each machine the queue made, by name, so a name is
        # never looked up as the other kind.
        self.kinds: dict[str, str] = {}
        self.cancel: threading.Event | None = None
        # Told of each ltvm child as it starts (its process group) and
        # ends (None), so the state can name it for --resume.
        self.on_child: Callable[[str, dict[str, Any] | None], None] | None = (
            None
        )

    @property
    def owner(self) -> str:
        return str(self.cfg.get("owner") or f"suite-queue:{self.qdir}")

    def spec(self, shape: str) -> dict[str, Any]:
        """The settings of shape *shape*.  A state from before shapes
        knows only single VMs."""
        if shape.startswith(BASE_OF):
            return suite_shape.base_spec(self.spec(shape[len(BASE_OF) :]))
        shapes = self.cfg.get("shapes") or {}
        if shape in shapes:
            out: dict[str, Any] = shapes[shape]
            return out
        if shape == suite_shape.CLUSTER:
            return suite_shape.cluster_default(self.cfg)
        return suite_shape.single_default(self.cfg)

    def is_cluster(self, shape: str) -> bool:
        return bool(self.spec(shape)["kind"] == suite_shape.CLUSTER)

    def timewarp_for(self, shape: str) -> bool:
        if "timewarp_shapes" in self.cfg:
            return shape in self.cfg["timewarp_shapes"]
        # Older queues with --timewarp admitted only eligible single VMs.
        return bool(self.cfg.get("timewarp")) and not self.is_cluster(shape)

    def vcpus_for(self, shape: str, s: dict[str, Any]) -> int:
        """A single VM's vCPUs: --timewarp-vcpus for a time warp job."""
        tw = self.cfg.get("timewarp_vcpus")
        if tw and self.timewarp_for(shape):
            return int(tw)
        return int(s["vcpus"])

    # Lifecycle, through the checkout's own ltvm.
    def _ltvm(
        self,
        name: str,
        args: list[str],
        timeout: float,
        extra_env: dict[str, str] | None = None,
        out: list[str] | None = None,
    ) -> bool:
        """Run `ltvm ARGS` for machine *name*, its output in the
        machine's log.  With *out*, stdout is kept apart and appended
        to *out* (a --json result), stderr still to the log."""
        from .vm_cluster import _ltvm

        if self.cancel is not None and self.cancel.is_set():
            return False

        # The queue's own owner, whatever the caller's: it is how a
        # worker tells its VMs from another queue's of the same names.
        env = dict(os.environ, LTVM_NO_UPDATE="1", LTVM_OWNER_ID=self.owner)
        env.update(extra_env or {})
        env[queue_share.MACHINE_ENV] = name
        log = self.qdir / "vms" / f"{name}.log"
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            f = open(log, "a")
        except OSError as e:
            if e.errno != errno.ENOSPC:
                raise
            # A full filesystem must not stop a destroy, which is what
            # frees it: run without the log.
            f = open(os.devnull, "w")
        with f, contextlib.ExitStack() as stack:
            _note(f, f"\n$ ltvm {' '.join(args)}\n")
            stdout: Any = f
            if out is not None:
                stdout = stack.enter_context(tempfile.TemporaryFile("w+"))
            p = subprocess.Popen(
                [*_ltvm(), *args],
                stdout=stdout,
                stderr=f if out is not None else subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=env,
                # Out of the runner's process group: a Ctrl-C there
                # must not kill a create, deploy or destroy midway.
                start_new_session=True,
            )
            if self.on_child:
                self.on_child(name, {"pid": p.pid, "start": proc_start(p.pid)})
            try:
                rc = self._wait_child(p, timeout)
                if rc is None:
                    _note(f, "(cancelled)\n")
                    return False
            except subprocess.TimeoutExpired:
                # The whole group: a cluster create's per-node creates
                # outlive their parent otherwise.
                kill_group(p.pid, child=p)
                p.wait()
                _note(f, f"(timed out after {timeout:.0f}s)\n")
                return False
            finally:
                if self.on_child:
                    self.on_child(name, None)
                if out is not None:
                    stdout.seek(0)
                    text = stdout.read()
                    out.append(text)
                    _note(f, text)
            _note(f, f"(rc={rc})\n")
        return rc == 0

    def _wait_child(
        self, p: subprocess.Popen[Any], timeout: float
    ) -> int | None:
        if self.cancel is None:
            return p.wait(timeout=timeout)
        deadline = time.monotonic() + timeout
        while not self.cancel.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(p.args, timeout)
            try:
                return p.wait(timeout=min(0.25, left))
            except subprocess.TimeoutExpired:
                continue
        kill_group(p.pid, child=p)
        p.wait()
        return None

    def _common_create(self, s: dict[str, Any]) -> list[str]:
        argv: list[str] = []
        _, kernel, _ = suite_shape.guest_build(self.cfg, s)
        for key in ("root_size", "disk_cache", "disk_floor", "kernel"):
            value = kernel if key == "kernel" else s.get(key, self.cfg.get(key))
            if value is not None:
                argv += ["--" + key.replace("_", "-"), str(value)]
        return argv

    def target_of(self, s: dict[str, Any]) -> str | None:
        return suite_shape.guest_build(self.cfg, s)[0]

    def create_argv(self, name: str, shape: str = "single") -> list[str]:
        c = self.cfg
        s = self.spec(shape)
        cluster = s["kind"] == suite_shape.CLUSTER
        argv = ["cluster", "create", name] if cluster else ["create", name]
        if target := self.target_of(s):
            argv += ["--target", target] if cluster else [target]
        cpus = s["vcpus"] if cluster else self.vcpus_for(shape, s)
        argv += ["--vcpus", str(cpus), "--mem", str(s["mem"])]
        if not cluster:
            mdts, osts = suite_shape.single_disks(s)
            argv += ["--mdt-disks", str(mdts), "--ost-disks", str(osts)]
        if disk := s.get("disk") or c.get("disk_size"):
            argv += ["--disk-size", str(disk)]
        argv += self._common_create(s) + suite_shape.nic_args(s)
        if s.get("ost_pi"):
            argv += ["--ost-pi", str(s["ost_pi"])]
        argv += suite_shape.device_args(s)
        argv += suite_shape.build_args(name, s, c.get("interop"))
        if c.get("no_ksm"):
            argv.append("--no-ksm")
        if not cluster and self.timewarp_for(shape):
            argv.append("--timewarp")
        argv += suite_shape.create_opts(c, s["kind"])
        argv += ["--wait", str(c.get("create_wait", 1800))]
        if cluster:
            argv += suite_shape.layout_args(s)
            argv += suite_shape.node_specs(name, s)
            for pair in suite_shape.failover_pairs(name, s):
                argv += ["--failover", pair]
        return argv

    def deploy_argv(self, name: str, shape: str = "single") -> list[str]:
        return self.deploy_argvs(name, shape)[0]

    def deploy_argvs(self, name: str, shape: str = "single") -> list[list[str]]:
        commands = self._lustre_deploys(name, shape)
        if self.spec(shape).get("krb5"):
            commands.append(["cluster", "krb5", name])
        return commands

    def _lustre_deploys(self, name: str, shape: str) -> list[list[str]]:
        """The deploys that put Lustre on a machine, in order.  An
        interop cluster takes one for each tree: its servers' first
        (which records the backend in the cluster), and last the
        clients' --lustre-tree, whose test scripts run the suite."""
        c = self.cfg
        io = c.get("interop")
        if c.get("image_lustre"):
            # The image's Lustre: a VM needs nothing, a cluster only
            # its configuration.
            if not self.is_cluster(shape):
                return []
            return [
                ["cluster", "deploy", name, "--image-lustre"]
                + suite_shape.deploy_args(self.spec(shape))
                + list(c.get("cluster_deploy_opts") or [])
            ]
        # A shape may carry its own tree (ltvm bisect: one per commit).
        tree = str(self.spec(shape).get("lustre_tree") or c["lustre_tree"])
        if self.is_cluster(shape):
            layout = suite_shape.deploy_args(self.spec(shape))
            opts = list(c.get("cluster_deploy_opts") or [])
            fs = suite_shape.backend_args(c, self.spec(shape))

            def argv(tree: str) -> list[str]:
                return ["cluster", "deploy", name, "--lustre-tree", tree]

            if io and _named_roles(io):
                return [
                    argv(t)
                    + [f"--node={n}" for n in nodes]
                    # --zfs is refused where no server is deployed to.
                    + [*layout, *(fs if serves else []), *opts]
                    for t, nodes, serves in suite_shape.tree_nodes(
                        name, self.spec(shape), io, tree
                    )
                ]
            if io:
                return [
                    argv(io["server_tree"])
                    + ["--server-only", *layout, *fs, *opts],
                    argv(tree) + ["--client-only", *layout, *opts],
                ]
            return [argv(tree) + layout + fs + opts]
        single = ["deploy-lustre", name, "--lustre-tree", tree]
        if suite_shape.on_zfs(c, self.spec(shape)):
            single.append("--zfs")
        return [single + list(c.get("deploy_opts") or [])]

    def create_owned(
        self, name: str, shape: str, source: Path | None = None
    ) -> bool:
        """Check ownership before any deploy, including a template build."""
        self.kinds[name] = self.spec(shape)["kind"]
        ok = (
            self.create(name, shape)
            if source is None
            else self.create(name, shape, source)
        )
        if ok and self.owned(name, shape) is not True:
            raise NotOurs(name)
        return ok

    def create(
        self, name: str, shape: str = "single", fork_source: Path | None = None
    ) -> bool:
        waits = self.waits_path(name)
        with contextlib.suppress(OSError):
            waits.unlink()
        argv = self.create_argv(name, shape)
        if not self.is_cluster(shape):
            argv.append("--require-new")
        env = {launch_waits.ENV: str(waits), **self._snapshot_env(shape)}
        if fork_source is not None:
            # Neither exists on macOS, where create says so each time.
            if not is_macos():
                argv += ["--no-ksm", "--page-reporting"]
            env[vm_fork.SOURCE_NODES] = str(fork_source)
        elif self.is_cluster(shape) and (
            not self.cfg.get("fork") or self.cfg.get("snapshots")
        ):
            argv.append("--no-fork")
        return self._ltvm(name, argv, self.create_timeout(shape), env)

    def waits_path(self, name: str) -> Path:
        """Where create's launch_qemu records why it held the
        machine's nodes back (launch_waits)."""
        return self.qdir / "vms" / f"{name}.waits"

    def create_timeout(self, shape: str) -> float:
        """create's own --wait for memory, and the boot.  A cluster with
        failover partners makes them after their primaries, two waits."""
        wait = float(self.cfg.get("create_wait", 1800))
        if not self.is_cluster(shape):
            return wait + 900
        if self.spec(shape).get("failover"):
            return 2 * wait + 1800
        return wait + 1800

    def deploy(
        self, name: str, shape: str = "single", fork_stamp: Path | None = None
    ) -> bool:
        env = {deploy.STRIP_MODULES: "1", **self._snapshot_env(shape)}
        if fork_stamp:
            env[vm_fork.DEPLOY_STAMP] = str(fork_stamp)
        return all(
            self._ltvm(name, argv, 3600, env)
            for argv in self.deploy_argvs(name, shape)
        )

    def nodes(self, name: str, shape: str) -> list[str]:
        """The VMs the machine is made of: a cluster's record, and the
        names its shape gives (a create that failed may leave some)."""
        if not self.is_cluster(shape):
            return [name]
        out = suite_shape.node_names(name, self.spec(shape))
        try:
            for n in ClusterInfo.load(name).get_nodes():
                if n.name not in out:
                    out.append(n.name)
        except (ClusterNotFound, RuntimeError, ValueError):
            pass
        return out

    def destroy(self, name: str, shape: str = "single") -> bool:
        """Destroy a machine the caller found to be the queue's: a
        cluster through `cluster destroy`, then any node of its names
        that is left and is the queue's."""
        if not self.is_cluster(shape):
            return self._ltvm(name, ["destroy", name], 300)
        nodes = self.nodes(name, shape)
        ok = True
        if self._cluster_exists(name):
            ok = self._ltvm(name, ["cluster", "destroy", name], 600)
        for n in nodes:
            if self._vm_owner(n) == self.owner:
                ok = self._ltvm(name, ["destroy", n], 300) and ok
        return ok

    @staticmethod
    def _cluster_exists(name: str) -> bool:
        try:
            ClusterInfo.load(name)
        except ClusterNotFound:
            return False
        except (RuntimeError, ValueError):
            return True
        return True

    @staticmethod
    def _vm_owner(vm: str) -> str | None | bool:
        """The VM's owner id; False when there is no such VM."""
        try:
            return VMInfo.load(vm).owner_id
        except VMNotFound:
            return False

    def exists(self, name: str, shape: str = "single") -> bool:
        if self.is_cluster(shape) and self._cluster_exists(name):
            return True
        return any(
            self._vm_owner(n) is not False for n in self.nodes(name, shape)
        )

    def owned(self, name: str, shape: str = "single") -> bool | None:
        """Whether the machine is this queue's (None: nothing of it
        exists).  create on a VM name that exists converges on that VM,
        so a machine is deployed to and destroyed only when its owner,
        and every node's, is the queue."""
        found = False
        if self.is_cluster(shape):
            try:
                if ClusterInfo.load(name).owner_id != self.owner:
                    return False
                found = True
            except ClusterNotFound:
                pass
            except (RuntimeError, ValueError):
                return False
        for n in self.nodes(name, shape):
            o = self._vm_owner(n)
            if o is False:
                continue
            if o != self.owner:
                return False
            found = True
        return True if found else None

    def resources(
        self, name: str, shape: str = "single"
    ) -> tuple[int, int, float | None, int]:
        """(vCPUs, MB, when QEMU started, nodes) for the machine just
        made, summed over a cluster's nodes.  create waits for host
        memory before it starts QEMU, and that wait costs no VM time."""
        s = self.spec(shape)
        n, vcpus, mem = suite_shape.size(s)
        if s["kind"] != suite_shape.CLUSTER:
            vcpus = self.vcpus_for(shape, s)
        got_v = got_m = 0
        boots: list[float] = []
        for node in self.nodes(name, shape):
            try:
                info = VMInfo.load(node)
            except VMNotFound:
                continue
            got_v += info.vcpus
            got_m += info.mem
            if float(info.last_boot or 0):
                boots.append(float(info.last_boot))
        if not got_v:
            return vcpus, mem, None, n
        return got_v, got_m, min(boots) if boots else None, n

    def share_yield(
        self, shape: str, budgets: list[int] | None = None
    ) -> queue_share.QueueUse | None:
        """The queue this one's next machine of *shape* should wait
        for, to share the host fairly (queue_share), or None."""
        from . import qemu_run

        queues = queue_share.running()
        me = next((q for q in queues if q.owner == self.owner), None)
        if me is None or not any(
            q.waiting and q.owner != self.owner for q in queues
        ):
            return None
        spec = self.spec(shape)
        nodes = suite_shape.size(spec)[0]
        kind = mem_pool.NODE if self.is_cluster(shape) else mem_pool.SINGLE
        view = qemu_run.share_view(
            budgets or [int(spec["mem"])] * nodes,
            kind,
            self.owner,
            busy=mem_packing.cpu_busy(),
            queues=queues,
            unmerged=bool(budgets) or unmerged(self.cfg, spec),
        )
        if view is None:
            return None
        return queue_share.yield_to(
            view.cap,
            me,
            view.pool.need,
            nodes * mem_pool.CPU_PRIORS[kind],
            view.pool.room,
            view.room_cpus,
            queues,
        )

    def share_release(self, shape: str) -> queue_share.QueueUse | None:
        """The queue a running machine of *shape* should be given up
        for when its job ends, to share the host fairly, or None."""
        from . import qemu_run

        queues = queue_share.running()
        me = next((q for q in queues if q.owner == self.owner), None)
        if me is None or not any(
            q.waiting and q.owner != self.owner for q in queues
        ):
            return None
        spec = self.spec(shape)
        nodes = suite_shape.size(spec)[0]
        kind = mem_pool.NODE if self.is_cluster(shape) else mem_pool.SINGLE
        view = qemu_run.share_view(
            [],
            kind,
            self.owner,
            busy=mem_packing.cpu_busy(),
            queues=queues,
        )
        if view is None:
            return None
        mb, cpus = qemu_run.queue_want(
            int(spec["mem"]), kind, unmerged(self.cfg, spec)
        )
        return queue_share.release_to(
            view.cap,
            me,
            nodes * mb,
            nodes * cpus,
            view.pool.room,
            view.room_cpus,
            queues,
        )

    # The watcher's hands (pooled packing).
    def _infos(self, name: str, shape: str) -> list[VMInfo]:
        out = []
        for n in self.nodes(name, shape):
            try:
                out.append(VMInfo.load(n))
            except VMNotFound:
                continue
        return out

    @staticmethod
    def _powered(nodes: list[VMInfo]) -> list[VMInfo]:
        """*nodes* less those the suite has powered off, which burn
        nothing: a resume would boot them before the suite says so."""
        return [v for v in nodes if not vm_power.is_off(v)]

    def pause(self, name: str, shape: str = "single") -> bool:
        nodes = self._infos(name, shape)
        if (
            not nodes
            or len(nodes) != len(self.nodes(name, shape))
            or any(v.owner_id != self.owner or v.remote_host for v in nodes)
        ):
            return False
        nodes = self._powered(nodes)
        try:
            mem_snapshot_qmp.pause_all(nodes)
        except mem_snapshot_qmp.SnapshotQmpError as e:
            if e.resume_failed:
                raise
            return False
        return True

    def resume(self, name: str, shape: str = "single") -> bool:
        nodes = self._infos(name, shape)
        if any(v.owner_id != self.owner or v.remote_host for v in nodes):
            return False
        nodes = self._powered(nodes)
        try:
            mem_snapshot_qmp.resume_all(nodes)
        except mem_snapshot_qmp.SnapshotQmpError as e:
            return not any(
                v.name in e.failures and qemu_run.is_running(v) for v in nodes
            )
        return True

    def kill(self, name: str, shape: str = "single") -> bool:
        nodes = self._infos(name, shape)
        if any(v.owner_id != self.owner for v in nodes):
            return False
        # Attempt every member even when one is already gone.
        return any([qemu_run.evict_qemu(v) for v in nodes])

    # Memory snapshots (--snapshots; mem_snapshot).
    def _snapshot_env(self, shape: str) -> dict[str, str]:
        if self.cfg.get("snapshots") and not snapshot_shape_refusal(
            self.cfg, self.spec(shape)
        ):
            from .whpx import SNAPSHOT_QUEUE_ENV

            return {SNAPSHOT_QUEUE_ENV: "1"}
        return {}

    def snapshot_refusal(self, name: str, shape: str) -> str | None:
        """Why machine *name* cannot run from a memory snapshot of its
        mount, or None."""
        from . import mem_snapshot

        why = snapshot_shape_refusal(self.cfg, self.spec(shape))
        if why:
            return why
        for info in self._infos(name, shape):
            found = mem_snapshot.unsupported(info)
            if found:
                return f"{info.name} has {found[0]}"
        return None

    def mount(
        self, vm: str, job: dict[str, Any], run_id: str, *, fresh: bool = False
    ) -> None:
        """Start the run that formats and mounts Lustre as *job* would,
        and stops there (RunOptions.mount_only)."""
        spec = self.spec(job_shape(job))
        env, _sel = suite_run.split_selection(
            suite_shape.env(spec) + list(job.get("env") or [])
        )
        try:
            suite_run.start(
                self._t(vm),
                run_id,
                job["suite"],
                RunOptions(
                    env=env,
                    # Jobs of any suite and either SLOW start from a template.
                    slow=not fresh
                    and bool(self.cfg.get("slow") or spec.get("slow")),
                    short_timeouts=bool(self.cfg.get("short_timeouts")),
                    real_nids=bool(self.cfg.get("real_nids")),
                    keep_mounted=True,
                    mount_only=True,
                    fresh_mount=fresh,
                ),
            )
        except SystemExit as e:
            raise RuntimeError(f"could not start {run_id} on {vm}") from e

    def _snapshot_argv(self, name: str, shape: str, what: str) -> list[str]:
        if self.is_cluster(shape):
            return ["cluster", what, name, SNAPSHOT_TAG, "--json"]
        return ["vm", what, name, SNAPSHOT_TAG, "--memory", "--json"]

    def _json_of(
        self, name: str, shape: str, argv: list[str], timeout: float
    ) -> Any:
        out: list[str] = []
        if not self._ltvm(
            name, argv, timeout, self._snapshot_env(shape), out=out
        ):
            return None
        try:
            return json.loads("".join(out) or "{}")
        except ValueError:
            return {}

    def snapshot(self, name: str, shape: str) -> dict[str, Any] | None:
        """Save the machine as SNAPSHOT_TAG: what `snapshot --json`
        prints, or None when it failed.  The queue reserved the room
        with the machine (DiskWatch), so the command checks no floor of
        its own."""
        argv = self._snapshot_argv(name, shape, "snapshot")
        got = self._json_of(name, shape, [*argv, "--disk-floor", "0"], 1800)
        return got if isinstance(got, dict) else None

    def restore(self, name: str, shape: str) -> dict[str, Any] | None:
        """Restore the machine to SNAPSHOT_TAG: what `restore --json`
        prints, or None when it failed."""
        wait = int(self.cfg.get("create_wait", 1800))
        argv = self._snapshot_argv(name, shape, "restore")
        got = self._json_of(
            name, shape, [*argv, "--wait", str(wait)], wait + 1800
        )
        return got if isinstance(got, dict) else None

    # The disk watch's view (disk_floor).
    def disk_files(
        self, name: str, shape: str
    ) -> tuple[list[Path], list[Path]]:
        """The machine's root overlays and its data disks."""
        roots: list[Path] = []
        datas: list[Path] = []
        for info in self._infos(name, shape):
            roots.append(info.overlay_path)
            datas += info.disk_paths() + info.nvme_paths()
        return roots, datas

    def run_states(self, name: str, shape: str) -> dict[str, str]:
        """QEMU's run state of each node that answers ("running",
        "io-error", ...)."""
        from .vm_commands import run_state

        out: dict[str, str] = {}
        for info in self._infos(name, shape):
            if info.pid <= 0:
                continue
            state = run_state(info)
            if state is not None:
                out[info.name] = state
        return out

    def cont_node(self, node: str) -> bool:
        """QMP cont to one node."""
        try:
            info = VMInfo.load(node)
            if info.remote_host or info.owner_id != self.owner:
                return False
            mem_snapshot_qmp.resume_all([info])
            return True
        except (VMNotFound, mem_snapshot_qmp.SnapshotQmpError):
            return False

    # The guest, through suite_run.
    def _t(self, name: str) -> SuiteTarget:
        kind = self.kinds.get(name)
        return suite_run.resolve_target(
            name,
            kind="vm" if kind == suite_shape.SINGLE else kind,
            check_vm=False,
        )

    def start(
        self,
        vm: str,
        job: dict[str, Any],
        run_id: str,
        reuse: bool = False,
        *,
        fork_mount: str | None = None,
    ) -> None:
        # auster unsets ONLY, EXCEPT, START_AT and STOP_AT from the
        # environment, so they go as its options.
        spec = self.spec(job_shape(job))
        env, sel = suite_run.split_selection(
            suite_shape.env(spec) + list(job.get("env") or [])
        )
        only = job.get("only")
        omitted = (job.get("except") or []) + retry_exclusions(job, only)
        excl = " ".join(x for x in [sel.get("except_"), " ".join(omitted)] if x)
        seed = random_seed(self.cfg)
        order_rec = (
            job_order_record(self.cfg, job, only or job.get("tests"))
            if seed is not None
            else None
        )
        timewarp = suite_run.is_timewarp_run_id(run_id)
        options: dict[str, Any] = {}
        if stop := job.get("stop_on_error"):
            options["stop_on_error"] = stop
        if checks := job.get("header_checks"):
            options["header_checks"] = {
                t: req for t, req in checks.items() if not only or t in only
            }
        if fills_targets(job):
            options["reformat_after"] = True
            reuse = False
            fork_mount = None
        if outer := job.get("outer"):
            options["outer"] = (outer["suite"], outer["subtest"])
        elif job.get("nested") == "whole" and only:
            # auster's --only would also reach the suite the subtest runs.
            env.append(
                f"{suite_nested.only_var(job['suite'])}={' '.join(only)}"
            )
            only = None
        try:
            suite_run.start(
                self._t(vm),
                run_id,
                job["suite"],
                RunOptions(
                    only=" ".join(only) if only else sel.get("only"),
                    except_=excl or None,
                    start_at=None if only else sel.get("start_at"),
                    stop_at=None if only else sel.get("stop_at"),
                    env=env,
                    slow=bool(self.cfg.get("slow") or spec.get("slow")),
                    short_timeouts=bool(self.cfg.get("short_timeouts")),
                    real_nids=bool(self.cfg.get("real_nids")),
                    timewarp=timewarp,
                    timewarp_budget=self.cfg.get("timewarp_budget")
                    if timewarp
                    else None,
                    keep_mounted=not fills_targets(job)
                    and keeps_mounted(self.cfg, spec),
                    reuse=reuse,
                    fork_mount=fork_mount,
                    random_seed=seed,
                    random_record=order_rec,
                    census=bool(self.cfg.get("wait_census")),
                    **options,
                ),
            )
        except SystemExit as e:
            raise RuntimeError(f"could not start {run_id} on {vm}") from e

    # The run id also distinguishes ordinary jobs and snapshot mounts.
    def wait(self, vm: str, run_id: str, seconds: int) -> str | None:
        if suite_run.is_timewarp_run_id(run_id):
            time.sleep(min(seconds, 10))
            return None
        return suite_run.wait_for(self._t(vm), run_id, seconds, progress=True)

    def status(self, vm: str, run_id: str) -> RunStatus | None:
        if suite_run.is_timewarp_run_id(run_id):
            found = suite_run.query(
                self._t(vm),
                run_id,
                report_done=True,
                timewarp=True,
            )
        else:
            found = suite_run.query(self._t(vm), run_id, report_done=True)
        return found[0] if found else None

    def collect(
        self,
        vm: str,
        run_id: str,
        dest: Path,
        timeout: float | None = None,
        terminal: RunStatus | None = None,
    ) -> bool:
        try:
            if suite_run.is_timewarp_run_id(run_id):
                suite_run.collect(
                    self._t(vm),
                    run_id,
                    dest,
                    bool(self.cfg.get("debug_logs")),
                    timeout=timeout,
                    terminal=terminal,
                    timewarp=True,
                    count=False,
                )
            else:
                suite_run.collect(
                    self._t(vm),
                    run_id,
                    dest,
                    bool(self.cfg.get("debug_logs")),
                    timeout=timeout,
                    count=False,
                )
        except suite_run.CollectionRejected:
            raise
        except (SystemExit, OSError, Unreachable, subprocess.SubprocessError):
            return False
        return True

    def remove_run(self, vm: str, run_id: str) -> None:
        """Delete a run's directory in the guest; one that stays only
        takes space."""
        try:
            node = self._t(vm).exec_node
            suite_run._ssh(
                node, f"rm -rf {shlex.quote(suite_run.run_dir(run_id))}"
            )
        except (
            Unreachable,
            VMNotFound,
            OSError,
            subprocess.SubprocessError,
        ):
            pass

    def record(
        self, vm: str, run_id: str, dest: Path, probe: bool = True
    ) -> dict[str, Any] | None:
        """Write the run's inputs.json, before the machine goes."""
        try:
            t = self._t(vm)
        except (RuntimeError, ValueError, OSError):
            return None
        return run_record.write(t, run_id, dest, probe_nodes=probe)

    def _per_node(self, name: str, dest: Path) -> list[tuple[str, Path]]:
        """Each VM of the machine, with where its files go: *dest* for
        a single VM, dest/<node> for a cluster's."""
        try:
            t = self._t(name)
        except (RuntimeError, ValueError):
            return [(name, dest)]
        if t.kind == "vm":
            return [(name, dest)]
        return [(n, dest / n) for n in t.nodes]

    def save_crash(self, vm: str, dest: Path) -> str | None:
        failures = []
        for node, directory in self._per_node(vm, dest):
            try:
                why = suite_capture.capture_crash(
                    node, directory, time.monotonic() + 1200
                )
            except OSError as e:
                why = str(e)
            if why:
                failures.append(f"{node}: {why}")
        return ", ".join(failures) or None

    def retire(
        self, name: str, shape: str, dest: Path, *, per_node: bool = True
    ) -> str | None:
        """Check for late dumps before destroying an owned machine."""
        for node in self.nodes(name, shape):
            directory = dest / node if per_node or node != name else dest
            if error := suite_capture.save_host_dumps(node, directory):
                return f"crash dump not saved, left alone: {error}"
        if (
            not self.destroy(name, shape)
            and self.owned(name, shape) is not None
        ):
            command = (
                "ltvm cluster destroy"
                if self.is_cluster(shape)
                else "ltvm destroy"
            )
            return f"destroy failed. Retry with {command} {name}"
        return None

    def save_console(self, vm: str, dest: Path) -> None:
        """The last 256 KiB of each VM's serial console."""
        for node, d in self._per_node(vm, dest):
            try:
                d.mkdir(parents=True, exist_ok=True)
                info = VMInfo.load(node)
                if info.remote_host:
                    (d / "console-tail.log").write_bytes(
                        remote_host.console_tail(info)
                    )
                    continue
                path = info.log_path
                with open(path, "rb") as f:
                    f.seek(max(0, path.stat().st_size - (256 << 10)))
                    (d / "console-tail.log").write_bytes(f.read())
            except (OSError, VMNotFound):
                pass


def proc_start(pid: int) -> str | None:
    """When process *pid* started, as the kernel counts it, so a pid
    reused by another process is not taken for it."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        pass
    try:
        r = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() or None


# An ltvm stopping its build container (podman_run) takes up to 41 s.
KILL_GRACE = 60.0


def kill_group(
    pgid: int,
    grace: float = KILL_GRACE,
    child: subprocess.Popen[Any] | None = None,
) -> None:
    """SIGTERM process group *pgid*, then SIGKILL what is left of it
    after *grace* seconds.  *child* is its leader when that is this
    process's child: until it is reaped the group still exists."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    end = time.monotonic() + grace
    while time.monotonic() < end:
        if child is not None:
            child.poll()
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.2)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def stop_child(child: dict[str, Any]) -> bool:
    """Stop an ltvm child a dead runner left, if it is still that
    process; True when one was stopped."""
    pid = int(child.get("pid") or 0)
    if pid <= 0 or child.get("start") is None:
        return False
    if proc_start(pid) != child["start"]:
        return False
    try:
        if os.getpgid(pid) != pid:
            return False
    except (ProcessLookupError, PermissionError):
        return False
    kill_group(pid)
    return True


def suite_label(job: dict[str, Any]) -> str:
    """The job's suite as reports name it (SuiteSpec.label)."""
    if outer := job.get("outer"):
        return f"{outer['suite']}/{outer['subtest']}"
    return str(job["suite"])


def run_key(job: dict[str, Any]) -> list[Any]:
    """What two jobs share when one may run on the Lustre the other left
    mounted: the suite auster runs and its environment (the machine fixes
    the shape)."""
    suite = (job.get("outer") or job)["suite"]
    return [suite, sorted(job.get("env") or [])]


def fills_targets(job: dict[str, Any]) -> bool:
    return bool(job.get("fills") or job.get("reformat"))


def mark_fresh(
    jobs: list[dict[str, Any]],
    headers: dict[str, dict[str, suite_needs.Needs]] | None = None,
    cfg: dict[str, Any] | None = None,
) -> None:
    """Mark the single-VM jobs SUBTEST_NEEDS moved subtests with a
    memory floor to: they run on a VM that has run no other job, since
    sanity 51f ran out of memory on ZFS after 470 other subtests on the
    same VM and passed on a fresh one."""
    config = cfg or {}
    default = config.get("shapes", {}).get(
        config.get("default_shape", "single"), {}
    )
    for j in jobs:
        needs = (headers or {}).get(j["suite"], {})
        tests = j.get("tests") or []
        fills = {
            t: needs[t].fills for t in tests if t in needs and needs[t].fills
        }
        if fills:
            j["fills"] = fills
        if (
            j.get("placed")
            and j["kind"] == suite_shape.SINGLE
            and any(
                needs[t].vm_memory > default.get("mem", 0)
                if t in needs and "memory" in needs[t].fields
                else suite_shape.memory_floor(j["suite"], t)
                for t in tests
            )
        ):
            j["fresh"] = True


def paused_seconds(att: dict[str, Any], t: float) -> float:
    """How long the watcher has held the attempt's machine paused."""
    held = float(att.get("paused_s") or 0)
    if att.get("paused_at"):
        held += max(0.0, t - float(att["paused_at"]))
    return held


# Before a shape's name: the machine its base template is made on.
BASE_OF = "base of "


def job_shape(job: dict[str, Any]) -> str:
    """The shape a job runs on; a state from before shapes has only
    its kind."""
    return str(job.get("shape") or job.get("kind") or "single")


# The tag of the memory snapshot each machine of a --snapshots queue
# takes of its first mount.
SNAPSHOT_TAG = "queue-mounted"
# The longest a mount for a snapshot may take: a format and mount, as
# at the start of a job.
MOUNT_TIMEOUT = 1800


def snapshot_key(job: dict[str, Any]) -> list[str]:
    """What a mount depends on beyond the machine: the job's
    environment.  Jobs of any suite with the same one start from the
    same snapshot."""
    return sorted(job.get("env") or [])


class RestoreLost(Exception):
    """A restore failed and left the machine stopped or unknown."""


# -- the queue -----------------------------------------------------------


@dataclass
class Outcome:
    verdict: str
    rebuild: bool


@dataclass
class RunEnd:
    """How an attempt's run ended, once its results were asked for."""

    verdict: str
    status: RunStatus | None
    # Where its results are; None when there are none.  An ordinary run's
    # may be what a failed copy left; a timewarp run's are complete.
    dest: Path | None


class Queue:
    """The state, the workers and their VMs.  One lock guards the state;
    every change is saved before it is acted on."""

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
        self.lost_seconds = LOST_SECONDS
        # Machines being made, per shape.
        self.creating: dict[str, int] = {}
        # One cluster create at a time: two that each got some of their
        # nodes would wait on each other for memory.  A fork starts all of
        # its nodes or none (qemu_run.launch_together) and needs no turn.
        self.cluster_create = threading.Lock()
        ops.on_child = self.note_child
        for rec in state.get("vms") or []:
            ops.kinds[rec["name"]] = self.kind_of(
                str(rec.get("shape") or "single")
            )
        # Set when the runner stops: workers change nothing after it, so
        # the state the runner saved last is what --resume reads.
        self.stopping = False
        # [memory] packing = pooled: the watcher (QueueWatch), and when
        # the next machine may be made (packing_stagger apart).
        self.watch: QueueWatch | None = None
        self.stagger = threading.Condition()
        self.create_order: dict[str, float] = {}
        self.next_create = 0.0
        # The queue's entry in the host's queue registry (queue_share),
        # while the runner runs under pooled packing.
        self.registration: queue_share.Held | None = None
        # Free disk space (DiskWatch), while the runner runs.
        self.disk: DiskWatch | None = None
        # The worker slots running, per kind of machine, by index: a
        # slot over the kind's limit (lowered by --set) retires when its
        # job ends.
        self.slots: dict[str, set[int]] = {}
        self.threads: list[threading.Thread] = []
        self.allocations: dict[str, tuple[dict[str, Any], float]] = {}
        self.unavailable: dict[str, tuple[float, str]] = {}
        self.resource_scheduling = "resource_target" in self.cfg
        self.fork_scheduling = (
            self.resource_scheduling
            and bool(self.cfg.get("fork"))
            and any(self.fork_group(job) for job in self.jobs())
        )
        self.capacity: suite_schedule.Host | None = None
        self.short: dict[str, str] = {}
        self.resource_jobs: dict[
            tuple[str, str, str],
            tuple[disk_reserve.Machine, dict[str, resource_estimate.Estimate]],
        ] = {}
        self.changed = threading.Event()
        self.resource_dirty = True
        self.timing = suite_plan.TimingStore()
        # --snapshots: restores that left a machine stopped, per shape,
        # and the shapes that run without snapshots after too many.
        self.snap_failures: dict[str, int] = {}
        self.snap_off: dict[str, str] = {}
        self.fork_cache = fork_cache.Cache()
        self.templates: dict[str, vm_fork.Template] = {}
        self.fork_ready: dict[str, str] = {}
        self.fork_leases: dict[str, IO[str]] = {}
        self.fork_pending: dict[
            str, tuple[int, dict[str, Any], dict[str, Any]]
        ] = {}
        self.fork_building: set[str] = set()
        self.fork_sources: set[str] = set()
        self.fork_changed = threading.Condition(self.lock)
        # Set while the state could not be written (a full filesystem):
        # the next save tries again.
        self.unsaved = False
        self._log_failed = False

    @property
    def cfg(self) -> dict[str, Any]:
        cfg: dict[str, Any] = self.state["config"]
        return cfg

    def jobs(self) -> list[dict[str, Any]]:
        jobs: list[dict[str, Any]] = self.state["jobs"]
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
            text = json.dumps(self.state, indent=1)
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
        if not self.dynamic() and "resource_target" in self.cfg:
            return slots_of(
                kind,
                {k: v for k, v in self.cfg.items() if k != "resource_target"},
            )
        return slots_of(kind, self.cfg, len(self.jobs()))

    def dynamic(self) -> bool:
        return self.resource_scheduling

    def over_limit(self, kind: str) -> bool:
        """More slots of *kind* run than its limit allows (--set)."""
        with self.lock:
            return len(self.slots.get(kind, ())) > self.max_of(kind)

    def retire(self, kind: str, idx: int) -> bool:
        """Retire slot *idx* if its kind has more slots than its limit:
        True when the slot should destroy its machine and stop."""
        with self.lock:
            slots = self.slots.get(kind, set())
            if idx in slots and len(slots) > self.max_of(kind):
                slots.discard(idx)
                return True
            return False

    # -- jobs

    def pending_for(
        self, vm: str, shape: str = "single", *, ordinary: bool = False
    ) -> list[dict[str, Any]]:
        """The pending jobs of *shape* that *vm* may take: not a fresh
        one (mark_fresh) once it has run a job."""
        rec = self.live_record(vm) or {}
        ran = bool(rec.get("ran"))
        snap = self.usable_snapshot(rec, shape)
        return [
            j
            for j in self.jobs()
            if j["state"] == "pending"
            and job_shape(j) == shape
            and not (ordinary and self.fork_group(j))
            and not (
                ran
                and j.get("fresh")
                # A restore brings back the guest as it was before any
                # job ran.
                and not (snap and snap["key"] == snapshot_key(j))
            )
        ]

    def usable_snapshot(
        self, rec: dict[str, Any] | None, shape: str
    ) -> dict[str, Any] | None:
        """The machine's snapshot, when its jobs start from it."""
        if (
            not rec
            or not self.cfg.get("snapshots")
            or rec.get("snapshot_off")
            or shape in self.snap_off
        ):
            return None
        snap: dict[str, Any] | None = rec.get("snapshot")
        return snap

    def take(
        self, vm: str, shape: str = "single", *, fork: bool = False
    ) -> dict[str, Any] | None:
        """Reserve the longest pending job of *shape* for *vm*'s worker,
        or one of the suite *vm* has mounted from its last run when that
        is at least half as long: it saves the cleanup, format and
        mount, and the half keeps the long jobs going first.  A VM that
        has run nothing takes a fresh job first, as only it may."""
        with self.lock:
            pending = self.pending_for(vm, shape, ordinary=not fork)
            if fork:
                pending = [
                    j for j in pending if self.fork_group(j) in self.fork_ready
                ]
            if not pending or self.stopping:
                return None
            order = suite_plan.deal_order(pending)
            job = next((j for j in order if j.get("fresh")), order[0])
            rec = self.live_record(vm)
            last = rec.get("mounted") if rec else None
            if last:
                same = [j for j in order if run_key(j) == last]
                if same and 2 * same[0]["est"] >= job["est"]:
                    job = same[0]
            job["state"] = "assigned"
            job["vm"] = vm
            self.save()
            return job

    def release(self, job: dict[str, Any]) -> None:
        with self.lock:
            job["state"] = "pending"
            job["vm"] = None
            self.save()

    def job_timeout(self, job: dict[str, Any]) -> float:
        """The limit on one attempt: --job-timeout, else four times the
        estimate and at least an hour more than it, or than the DURATION
        its environment sets (recovery-*-scale)."""
        if self.cfg.get("job_timeout"):
            return float(self.cfg["job_timeout"]) * 60
        est = float(job["est"])
        env = dict(e.split("=", 1) for e in job.get("env") or [] if "=" in e)
        duration = env.get("DURATION", "")
        asked = float(duration) if duration.isdigit() else 0.0
        return max(4 * est, max(est, asked) + 3600)

    # -- VMs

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
                "created": now(),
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

    def bring_up(self, vm: str, idx: int, shape: str = "single") -> bool:
        rec = self.vm_record(vm, idx, shape)
        kind = self.kind_of(shape)
        self.ops.kinds[vm] = kind
        what = "" if shape == "single" else f" ({shape})"
        try:
            self.gate(vm, shape)
            self.still_wanted(vm, shape)
        except (Retire, NoWork):
            self.not_made(rec)
            raise
        try:
            with contextlib.ExitStack() as stack:
                if kind == suite_shape.CLUSTER:
                    if not self.cluster_create.acquire(blocking=False):
                        with self.held(vm, "cluster_lock"):
                            self.cluster_create.acquire()
                    stack.callback(self.cluster_create.release)
                    self.still_wanted(vm, shape)
                self.log(f"{vm}: creating{what}")
                with self.held(vm, "create"):
                    ok = self.ops.create_owned(vm, shape)
        except NoWork:
            self.not_made(rec)
            raise
        except NotOurs:
            with self.lock:
                rec["destroyed"] = now()
                rec["result"] = "not ours"
                self.save()
            raise
        if ok:
            got, _ = launch_waits.read(self.ops.waits_path(vm))
            with self.lock:
                for reason, secs in got.items():
                    self._add_wait(rec, reason, secs)
                self.save()
        if ok:
            vcpus, mem, booted, nodes = self.ops.resources(vm, shape)
            with self.lock:
                rec["vcpus"], rec["mem"], rec["nodes"] = vcpus, mem, nodes
                rec["booted"] = booted or now()
                self.save()
            self.log(f"{vm}: deploying")
            ok = self.ops.deploy(vm, shape)
        if not ok:
            with self.lock:
                rec["result"] = "setup failed"
            self.log(
                f"{vm}: create or deploy failed; see "
                f"{self.qdir / 'vms' / (vm + '.log')}"
            )
            if not self.tear_down(vm, shape):
                raise NotOurs(vm)
            return False
        with self.lock:
            rec["up"] = now()
            rec["result"] = "up"
            self.save()
        waits = {r: s for r, s in rec["waits"].items() if s >= 1}
        waited = sum(waits.values())
        why = ", ".join(
            f"{_fmt(s)} {wait_label(r)}"
            for r, s in sorted(waits.items(), key=lambda w: -w[1])
        )
        self.log(
            f"{vm}: up after {_fmt(rec['up'] - rec['created'])}"
            + (f" (held {_fmt(waited)}: {why})" if waited >= 5 else "")
        )
        return True

    def _template_inputs(
        self,
        job: dict[str, Any],
        checked: dict[Any, list[Any]] | None = None,
    ) -> dict[str, Any]:
        shape = template_shape(job)
        return suite_fork.inputs(
            self.cfg,
            self.ops.spec(shape),
            job,
            self.ops.create_argv("template", shape),
            self.ops.deploy_argvs("template", shape),
            checked,
        )

    def template_disk_bytes(self, shape: str) -> int:
        """The disk saving a template of *shape* takes."""
        spec = self.ops.spec(shape)
        copy = 0
        # With no image to look at, the build fails before it saves one.
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            _, _, arts = suite_fork.artifacts(self.cfg, spec)
            copy = vm_fork.base_copy_bytes(
                Path(arts.image), self.fork_cache.root
            )
        return template_disk_bytes(spec) + copy

    def _build_template(
        self,
        vm: str,
        job: dict[str, Any],
        key: dict[str, Any],
    ) -> dict[str, Any]:
        shape = template_shape(job)
        started = time.monotonic()
        cache = self.fork_cache
        cache.trim(extra=self.template_disk_bytes(shape))
        digest = vm_fork.template_id(key)
        partial = cache.root / f".new-{digest}-{vm}"
        partial.mkdir(mode=0o700)
        cluster_job = self.ops.is_cluster(shape)
        try:
            with contextlib.ExitStack() as stack:
                link = (
                    stack.enter_context(
                        fork_net.network(
                            shared=suite_fork.shared_ram(
                                self.ops.create_argv("template", shape)
                            )
                        )
                    )
                    if cluster_job
                    else None
                )
                nodes = self.ops.nodes(vm, shape)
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
                self.log(f"{vm}: creating and deploying the fork template")
                if self.stopping or not self.ops.create_owned(
                    vm, shape, source
                ):
                    raise RuntimeError("template create failed")
                source.unlink()
                if not cluster_job:
                    vm_fork.seed_source_name(VMInfo.load(vm))
                elif self.ops.spec(shape).get("failover"):
                    for name in nodes:
                        vm_fork.hide_management_address(VMInfo.load(name))
                stamp = partial / "deployment.json"
                if self.stopping or not self.ops.deploy(vm, shape, stamp):
                    raise RuntimeError("template deploy did not complete")
                if job.get("fork_base"):
                    base = ""
                    suite_run.trim_root(VMInfo.load(vm))
                else:
                    run_id = f"{job['id']}.fork-mount.{time.time_ns()}"
                    mounted = self.mount_for_snapshot(
                        vm, job, run_id, preparing=True
                    )
                    if mounted is None:
                        raise RuntimeError(
                            f"template mount failed; see mounts/{vm}/{run_id}"
                        )
                    base = mounted
                vms = self.ops._infos(vm, shape)
                cluster = ClusterInfo.load(vm) if cluster_job else None
                if len(vms) != len(nodes):
                    raise RuntimeError("template lost a node")
                after = self._template_inputs(job)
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
                    cancelled=lambda: self.stopping,
                )
                cache.trim()
                self.log(
                    f"{vm}: fork template ready in {_fmt(template.seconds)} "
                    f"({template.working_mb} MiB for the first launch)"
                )
                return after
        finally:
            self.ops.cancel = None
            try:
                if self.ops.owned(vm, shape):
                    try:
                        self.ops.save_console(vm, self.qdir / "mounts" / vm)
                    finally:
                        if error := self.ops.retire(
                            vm, shape, self.qdir / "mounts" / vm
                        ):
                            raise RuntimeError(
                                f"{vm}: could not destroy the template machine: {error}"
                            )
            finally:
                if partial.exists():
                    shutil.rmtree(partial)

    def borrow_template(self, group: str, key: dict[str, Any]) -> bool:
        digest = vm_fork.template_id(key)
        with self.lock:
            if self.stopping:
                return False
            if digest not in self.fork_leases:
                borrowed = self.fork_cache.borrow(digest)
                if borrowed is None:
                    return False
                template, lease = borrowed
                self.templates[digest] = template
                lease.close()
            self.fork_ready[group] = digest
        return True

    @staticmethod
    def fork_group(job: dict[str, Any]) -> str:
        return (
            "" if job.get("fork_fallback") else str(job.get("fork_group") or "")
        )

    def fork_plan(
        self, *, expire: bool = True
    ) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        pending = [
            job
            for job in self.jobs()
            if job["state"] == "pending" and self.fork_group(job)
        ]
        if not self.cfg.get("fork") or not pending:
            return []
        if expire:
            try:
                self.fork_cache.expire()
            except OSError as e:
                self.log(f"fork cache cleanup: {e}")
        groups: dict[str, dict[str, Any]] = {}
        for job in pending:
            groups.setdefault(job["fork_group"], job)
        missing = []
        checked: dict[Any, list[Any]] = {}
        for group, job in groups.items():
            try:
                key = self._template_inputs(job, checked)
                if not self.borrow_template(group, key):
                    missing.append((group, job, key))
            except (OSError, RuntimeError, ValueError) as e:
                if expire:
                    self.fork_unavailable(
                        group, f"template inputs unavailable ({e})"
                    )
        return missing

    def fork_unavailable(self, group: str, reason: str) -> None:
        affected = []
        for job in self.jobs():
            if job["state"] == "pending" and self.fork_group(job) == group:
                job.pop("fork_group", None)
                job["fork_fallback"] = True
                affected.append(job["id"])
        if affected:
            self.log(
                f"{affected[0]}: using ordinary VMs for this template group ({reason})"
            )
            self.save()

    def fork_needed(self, group: str) -> bool:
        return any(
            job["state"] == "pending" and self.fork_group(job) == group
            for job in self.jobs()
        )

    def source_name(self, index: int) -> str:
        return f"{self.cfg['prefix']}-t{index}-{uuid.uuid4().hex[:6]}"

    def claim_template(
        self, kind: str
    ) -> tuple[str, tuple[int, dict[str, Any], dict[str, Any]]] | None:
        # The source occupies this worker slot until it is destroyed.
        for group, task in list(self.fork_pending.items()):
            if not self.fork_needed(group):
                self.fork_pending.pop(group)
                continue
            if self.kind_of(job_shape(task[1])) == kind:
                self.fork_building.add(group)
                return group, self.fork_pending.pop(group)
        return None

    def prepare_fork(
        self,
        group: str,
        task: tuple[int, dict[str, Any], dict[str, Any]],
        name: str | None = None,
    ) -> None:
        index, job, key = task
        shape = job_shape(job)
        name = name or self.source_name(index)
        rec = None
        made = False
        reason = "template preparation did not finish"
        try:
            with self.lock:
                if self.stopping or not self.fork_needed(group):
                    return
            # The tree may have been edited since the queue planned this.
            key = self._template_inputs(job)
            if self.borrow_template(group, key):
                return
            with self.lock:
                rec = self.vm_record(name, 0, shape)
                rec["template"] = True
                digest = vm_fork.template_id(key)
                rec["template_path"] = str(
                    self.fork_cache.root / f".new-{digest}-{name}"
                )
                self.save()
            self.gate(name, shape)
            with self.lock:
                needed = not self.stopping and self.fork_needed(group)
            if needed:
                self.log(f"{name}: preparing the fork template for {job['id']}")
                made = self._prepare_fork(name, job, key)
            if needed:
                fresh_key = self._template_inputs(job)
                if suite_fork.stale(fresh_key):
                    raise RuntimeError(suite_fork.STALE)
            if made:
                if not self.borrow_template(group, fresh_key):
                    final = self.fork_cache.root / vm_fork.template_id(
                        fresh_key
                    )
                    if (final / vm_fork.MANIFEST).exists():
                        raise RuntimeError("prepared template is unavailable")
                    with self.lock:
                        self.fork_pending[group] = (index, job, fresh_key)
        except Retire:
            with self.lock:
                self.fork_pending[group] = task
            raise
        except (
            OSError,
            RuntimeError,
            ValueError,
            subprocess.SubprocessError,
        ) as e:
            reason = f"template preparation failed ({e})"
        finally:
            with self.fork_changed:
                self.fork_building.discard(group)
                self.fork_changed.notify_all()
                if (
                    not self.stopping
                    and group not in self.fork_ready
                    and group not in self.fork_pending
                ):
                    self.fork_unavailable(group, reason)
            if rec is not None:
                if self.ops.exists(name, shape):
                    with self.lock:
                        rec["result"] = (
                            "template cancelled"
                            if self.stopping
                            else "template cleanup pending"
                        )
                        self.save()
                else:
                    self.not_made(
                        rec, result="template ready" if made else "not made"
                    )

    def _prepare_fork(
        self, name: str, job: dict[str, Any], key: dict[str, Any]
    ) -> bool:
        with self.lock:
            if self.stopping or not self.fork_needed(self.fork_group(job)):
                return False
        request = {
            "name": name,
            "job": job,
            "key": key,
            "config": self.cfg.copy(),
            "queue": str(self.qdir),
            "cache": str(self.fork_cache.root),
        }
        # It owns its cleanup even after the queue closes the lease and exits.
        pythonpath = [str(Path(__file__).resolve().parent.parent)]
        if extra := os.environ.get("PYTHONPATH"):
            pythonpath.append(extra)
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(pythonpath))
        spec = self.ops.spec(job_shape(job))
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
                    json.dump(request, data)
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
                while not self.stopping:
                    with self.lock:
                        if not self.fork_needed(self.fork_group(job)):
                            break
                    try:
                        return proc.wait(timeout=0.25) == 0
                    except subprocess.TimeoutExpired:
                        if starting_cluster:
                            infos = self.ops._infos(name, job_shape(job))
                            if len(infos) == nodes and all(
                                qemu_run.is_running(info) for info in infos
                            ):
                                starting.close()
                                starting_cluster = False
                return False
            finally:
                os.close(writer)
                os.close(reader)

    def bring_up_fork(
        self, vm: str, idx: int, job: dict[str, Any]
    ) -> bool | None:
        shape = job_shape(job)
        group = job.get("fork_group")
        if not isinstance(group, str):
            return False
        with self.lock:
            digest = self.fork_ready.get(group)
            if digest is None:
                if group in self.fork_pending or group in self.fork_building:
                    return None
                self.log(
                    f"{vm}: fork template unavailable; requeueing on an ordinary VM"
                )
                return False
            template = self.templates[digest]
            if digest not in self.fork_leases:
                borrowed = self.fork_cache.borrow(digest)
                if borrowed is None:
                    self.fork_ready.pop(group, None)
                    self.fork_pending[group] = (
                        self.jobs().index(job) + 1,
                        job,
                        template.key,
                    )
                    self.resource_dirty = True
                    return None
                self.fork_leases[digest] = borrowed[1]
            template.references += 1
            rec = self.vm_record(vm, idx, shape)
            rec["fork_key"] = digest
            rec["fork_path"] = str(template.path)
            self.save()
        self.ops.kinds[vm] = self.kind_of(shape)
        try:
            self.gate(vm, shape, template.budgets)
            if self.stopping:
                self.release_fork(digest)
                self.not_made(rec)
                return False
            with self.held(vm, "inputs"):
                fresh_key = self._template_inputs(job)
            if suite_fork.stale(fresh_key):
                raise RuntimeError(suite_fork.STALE)
            if fresh_key != template.key:
                raise RuntimeError("template inputs changed during the queue")
            started = time.monotonic()
            spec = self.ops.spec(shape)
            based = bool(job.get("fork_base"))
            waits: dict[str, float] = {}
            stages: dict[str, float] = {}
            workers = template.launch(
                vm,
                self.ops.owner,
                int(self.cfg.get("create_wait", 1800)),
                layout=suite_fork.layout(spec) if based else None,
                waits=waits,
                stages=stages,
            )
            launched = time.monotonic()
            mounted = {}
            if not based:
                env = suite_fork.mount_env(spec, job)
                if self.cfg.get("short_timeouts"):
                    env = suite_run.short_timeouts_env(env)
                mounted = {
                    "fork_mount": self.check_fork_mount(
                        vm, shape, workers, env
                    ),
                    "mounted": run_key(job),
                }
                stages["mount"] = time.monotonic() - launched
            took = time.monotonic() - started - sum(waits.values())
            with self.lock:
                for reason, secs in waits.items():
                    self._add_wait(rec, reason, secs)
                if not based and not template.measured:
                    template.measure_workers(workers)
                    self.log(
                        f"{vm}: measured worker memory budgets "
                        f"{template.budgets} MiB for admission"
                    )
        except Retire:
            self.release_fork(digest)
            self.not_made(rec)
            raise
        except (
            OSError,
            RuntimeError,
            ValueError,
            SystemExit,
            subprocess.SubprocessError,
        ) as e:
            self.log(
                f"{vm}: fork setup failed ({e}); requeueing on an ordinary VM"
            )
            if not self.tear_down(vm, shape):
                raise NotOurs(vm) from e
            return False
        with self.lock:
            rec.update(
                up=now(),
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
            self.save()
        waited = sum(waits.values())
        self.log(
            f"{vm}: fork ready in {took:.2f}s"
            + (f" after waiting {waited:.2f}s" if waited >= 0.01 else "")
        )
        return True

    def check_fork_mount(
        self, vm: str, shape: str, nodes: list[VMInfo], env: list[str]
    ) -> str:
        exec_node = self.ops._t(vm).exec_node
        clients = {exec_node}
        if self.ops.is_cluster(shape):
            clients.update(n.name for n in ClusterInfo.load(vm).client_nodes())
        return vm_fork.check_mounts(
            [node for node in nodes if node.name in clients], env
        )[exec_node]

    def release_fork(self, key: str) -> None:
        with self.lock:
            template = self.templates.get(key)
            if template is not None and template.references:
                template.references -= 1
                if not template.references and (
                    lease := self.fork_leases.pop(key, None)
                ):
                    lease.close()

    def close_forks(self) -> None:
        with self.lock:
            for lease in self.fork_leases.values():
                lease.close()
            self.fork_leases.clear()

    def still_wanted(self, vm: str, shape: str) -> None:
        """Raise NoWork when pending jobs of *shape* no longer outnumber
        the other machines being made for them (machines already up took
        them while *vm* waited).  The claim is given back at once, so of
        two creates waiting for one job, one is still made."""
        with self.lock:
            if self.dynamic() or len(
                self.pending_for(vm, shape, ordinary=True)
            ) >= self.creating.get(shape, 0):
                return
            self.creating[shape] -= 1
        self.log(f"{vm}: no job left for it; not made")
        raise NoWork(vm)

    def not_made(
        self, rec: dict[str, Any], *, result: str = "not made"
    ) -> None:
        """Close the record of a machine whose create was given up
        before it began, and give back the disk room it was let
        through for."""
        with self.lock:
            rec["destroyed"] = now()
            rec["result"] = result
            rec["waiting"] = None
            self.save()
        if self.disk is not None and rec.get("disk_admitted"):
            self.disk.unreserve()

    @staticmethod
    def _add_wait(rec: dict[str, Any], reason: str, secs: float) -> None:
        w = rec.setdefault("waits", {})
        w[reason] = round(w.get(reason, 0.0) + secs, 1)

    @contextlib.contextmanager
    def held(self, vm: str, reason: str) -> Iterator[None]:
        """Say, in the machine's record, that its create is held for
        *reason* (WAIT_LABELS) while the block runs, and add the time
        to its waits; "create" is ltvm create itself, whose own holds
        launch_waits records."""
        rec = self.live_record(vm)
        if rec is None:
            yield
            return
        t0 = now()
        with self.lock:
            rec["waiting"] = {"reason": reason, "since": t0}
            self.save()
        try:
            yield
        finally:
            with self.lock:
                rec["waiting"] = None
                if reason != "create":
                    self._add_wait(rec, reason, now() - t0)
                self.save()

    def gate(
        self, vm: str, shape: str = "single", budgets: list[int] | None = None
    ) -> None:
        """Under pooled packing, hold a machine's create while the
        watcher says the host is short, or while another queue is
        further below its fair share of the host, and start creates
        packing_stagger seconds apart, so a batch of guests does not
        boot, deploy and format at once.  A fork (it has *budgets*) does
        none of that, so it neither waits its turn nor takes one."""
        kind = self.kind_of(shape)
        self.disk_hold(vm, shape)
        w = self.watch
        if w is None:
            return
        if not self.stopping and not w.admitting():
            self.log(f"{vm}: waiting, host memory {w.level()}")
            with self.held(vm, "memory"):
                while not self.stopping and not w.admitting():
                    if self.over_limit(kind):
                        raise Retire(vm)
                    w.changed.wait(mem_watch.POLL_S)
        self.share_hold(vm, shape, budgets)
        if budgets:
            return
        interval = w.packing.stagger
        if self.fork_scheduling:
            self.stagger_scheduled_create(vm, interval)
            return
        with self.stagger:
            pause = self.next_create - now()
            if pause > 0:
                with self.held(vm, "stagger"):
                    time.sleep(pause)
            self.next_create = now() + interval

    def stagger_scheduled_create(self, vm: str, interval: float) -> None:
        with self.lock:
            allocation = self.allocations.get(vm)
            order = allocation[1] if allocation is not None else now()
        with self.stagger:
            self.create_order[vm] = order
            try:

                def first() -> bool:
                    return vm == min(
                        self.create_order, key=self.create_order.__getitem__
                    )

                if self.next_create > now() or not first():
                    with self.held(vm, "stagger"):
                        while not self.stopping:
                            if first():
                                pause = self.next_create - now()
                                if pause <= 0:
                                    break
                                self.stagger.wait(pause)
                            else:
                                self.stagger.wait()
                if not self.stopping:
                    self.next_create = now() + interval
            finally:
                self.create_order.pop(vm)
                self.stagger.notify_all()

    def disk_hold(self, vm: str, shape: str) -> None:
        """Hold a machine's create while a filesystem its disks go on
        would keep less than the floor free once it and the queue's
        running machines have grown to what they are expected to hold
        (disk_floor).  A machine let through counts as running for the
        next one's check, so two creates never take the same room."""
        d = self.disk
        if d is None:
            return
        kind = self.kind_of(shape)
        with self.lock:
            allocation = self.allocations.get(vm)
            suite = allocation[0]["suite"] if allocation is not None else None
        since: float | None = None
        with contextlib.ExitStack() as hold:
            while not self.stopping:
                r = d.admit(vm, shape, suite)
                if r.ok:
                    break
                if self.over_limit(kind):
                    raise Retire(vm)
                if since is None:
                    since = now()
                    hold.enter_context(self.held(vm, "disk"))
                    self.log(f"{vm}: waiting for disk space: {r.reason}")
                d.wait(DISK_POLL_S)
        if since is not None:
            self.log(f"{vm}: held {_fmt(now() - since)} for disk space")

    def machine_yields(self, vm: str, shape: str) -> bool:
        """Whether the machine *vm*, whose job just ended, should be
        destroyed rather than run the next: another queue waiting for
        room is further below its share than this one would be without
        it (queue_share.release_to).  Its worker then makes a machine
        again when share_hold lets it."""
        if self.registration is None or not self.pending_of(shape):
            return False
        other = self.ops.share_release(shape)
        if other is None:
            return False
        self.log(
            f"{vm}: giving its room to "
            f"{other.info.get('queue_dir') or other.owner}, further "
            "below its share of the host"
        )
        return True

    def share_hold(
        self, vm: str, shape: str, budgets: list[int] | None = None
    ) -> None:
        """Hold the create of *vm* while another queue waiting for room
        is further below its share and the room would not take both
        (queue_share), saying meanwhile that this queue waits too.
        launch_qemu checks the same as the guest starts; holding here
        keeps that wait from running out create's --wait."""
        if self.registration is None:
            return
        held: queue_share.Held | None = None
        since = now()
        hold = contextlib.ExitStack()
        try:
            while not self.stopping:
                other = (
                    self.ops.share_yield(shape, budgets)
                    if budgets
                    else self.ops.share_yield(shape)
                )
                if other is None:
                    break
                if held is None:
                    from .qemu_run import queue_want

                    spec = self.ops.spec(shape)
                    nodes = suite_shape.size(spec)[0]
                    kind = (
                        mem_pool.NODE
                        if self.ops.is_cluster(shape)
                        else mem_pool.SINGLE
                    )
                    mb, cpus = queue_want(
                        int(spec["mem"]), kind, unmerged(self.cfg, spec)
                    )
                    held = queue_share.wait_marker(
                        self.ops.owner,
                        sum(budgets) if budgets else nodes * mb,
                        nodes * cpus,
                    )
                    hold.enter_context(self.held(vm, "share"))
                    self.log(
                        f"{vm}: waiting for "
                        f"{other.info.get('queue_dir') or other.owner}, "
                        "further below its share of the host"
                    )
                self.sleep(mem_watch.POLL_S)
        finally:
            hold.close()
            if held is not None:
                held.close()
                self.log(f"{vm}: held {_fmt(now() - since)} for fair share")

    def tear_down(self, vm: str, shape: str | None = None) -> bool:
        """Destroy machine *vm* if it is the queue's.  False when one is
        left: not ours, or destroy failed (its record stays live, and its
        worker stops rather than make it again), or the runner is
        stopping (--resume finds it)."""
        if self.stopping:
            return False
        shape = shape or self.shape_of(vm)
        owned = self.ops.owned(vm, shape)
        gone = owned is None
        if owned:
            rec = self.live_record(vm)
            dest = self.qdir / ((rec or {}).get("crash_dest") or f"vms/{vm}")
            if error := (rec or {}).get("crash_error"):
                self.log(f"{vm}: kept, crash dump not saved: {error}")
                return False
            error = self.ops.retire(vm, shape, dest, per_node=False)
            if error:
                self.log(f"{vm}: {error}")
            gone = not error
        with self.lock:
            rec = self.live_record(vm)
            if rec is not None:
                if gone:
                    rec["destroyed"] = now()
                    if rec["result"] in ("up", "creating"):
                        rec["result"] = "done"
                elif owned is False:
                    rec["destroyed"] = now()
                    rec["result"] = "not ours"
                else:
                    rec["result"] = "destroy failed"
            self.save()
        if gone and self.watch is not None:
            self.watch.forget(vm)
        if (gone or owned is False) and rec and rec.get("fork_key"):
            self.release_fork(rec["fork_key"])
        if gone:
            self.log(f"{vm}: destroyed")
        elif owned is False:
            self.log(f"{vm}: belongs to someone else; left alone")
        return gone

    # -- running a job

    def dest(self, job: dict[str, Any], attempt: int) -> Path:
        """jobs/<job> for the first attempt, <job>.retry for the
        second, jobs/.attempts/<job>/<n> past that (an eviction does not
        use the retry, so a job may run more than twice)."""
        if attempt == 1:
            return self.qdir / "jobs" / str(job["id"])
        name = f"{job['id']}.retry"
        if attempt == 2 and all(j["id"] != name for j in self.jobs()):
            return self.qdir / "jobs" / name
        return self.qdir / "jobs" / ".attempts" / str(job["id"]) / str(attempt)

    def collection_dest(self, job: dict[str, Any], att: dict[str, Any]) -> Path:
        base = self.dest(job, att["n"])
        if not base.exists():
            return base
        return base.with_name(f"{base.name}.collection-{uuid.uuid4().hex}")

    def launch(self, vm: str, job: dict[str, Any]) -> Outcome | None:
        """Start the job's next attempt on *vm*; an Outcome when it could
        not start."""
        with self.lock:
            if job["state"] in ("done", "failed"):
                self.log(f"{vm}: {job['id']} is already {job['state']}")
                return Outcome(job["state"], rebuild=False)
        n = len(job["attempts"]) + 1
        run_id = f"{job['id']}.{time.strftime('%Y%m%d-%H%M%S')}"
        shape = job_shape(job)
        timewarp = self.ops.timewarp_for(shape)
        # An attempt a dead runner or failed worker dropped may have
        # left results here.
        shutil.rmtree(self.dest(job, n), ignore_errors=True)
        if timewarp:
            run_id += suite_run.TIMEWARP_RUN_SUFFIX
        att: dict[str, Any] = {
            "n": n,
            "vm": vm,
            "shape": shape,
            **({"timewarp_requested": True} if timewarp else {}),
            "run_id": run_id,
            "only": job.get("only"),
            "started": now(),
            "ended": None,
            "verdict": None,
            **(
                {}
                if timewarp
                else {"dest": str(self.dest(job, n).relative_to(self.qdir))}
            ),
        }
        # Before the attempt counts as running, so the memory watcher
        # leaves a restore or a snapshot alone.
        try:
            start = (
                None
                if fills_targets(job)
                else self.snapshot_start(vm, job, att)
            )
        except RestoreLost as e:
            return self.restore_lost(vm, job, str(e))
        with self.lock:
            if self.stopping and timewarp:
                return Outcome("stopped", rebuild=False)
            job["attempts"].append(att)
            job["state"] = "running"
            job["vm"] = vm
            self.save()
        with self.lock:
            rec = self.live_record(vm)
            if start is None:
                reuse = bool(
                    not fills_targets(job)
                    and rec
                    and rec.get("mounted") == run_key(job)
                )
            else:
                reuse = start
            if rec is not None:
                # whatever this run leaves, until it ends clean
                rec["mounted"] = None
                rec["ran"] = True
                rec["at_snapshot"] = False
                if self.disk is not None:
                    rec.update(
                        self.disk.forecast_fields(
                            vm,
                            job_shape(job),
                            [job["suite"]],
                            kind=self.disk.job_kind(rec),
                        )
                    )
            if reuse:
                att["reuse"] = True
                if start is None and rec and rec.get("state_base"):
                    att["state_base"] = rec["state_base"]
            if rec and rec.get("fork_key"):
                att["start"] = {
                    "from": "fork" if "fork_mount" in rec else "base",
                    "seconds": rec["fork_startup_s"],
                }
            att.setdefault("start", {"from": "mounted" if reuse else "format"})
            self.save()
        est = _fmt(job["est"])
        again = {
            "mounted": ", on the mounted Lustre",
            "restore": ", from its restored snapshot",
            "snapshot": ", on the mount its snapshot holds",
            "fork": ", from a mounted fork template",
            "base": ", mounting on a fork of the base template",
        }.get(att["start"]["from"], "")
        self.log(f"{vm}: start {job['id']} (est {est}, attempt {n}{again})")
        if rec is not None and self.disk is not None:
            self.disk.sample_job(rec, att)
        try:
            if rec is not None and "fork_mount" in rec:
                self.ops.start(
                    vm, job, run_id, reuse=reuse, fork_mount=rec["fork_mount"]
                )
            else:
                self.ops.start(vm, job, run_id, reuse=reuse)
        except (Unreachable, RuntimeError, OSError) as e:
            self.log(f"{vm}: {job['id']} did not start: {e}")
            return self.finish_attempt(vm, job, "launch-failed", None, None)
        return None

    # -- memory snapshots (--snapshots)

    def snapshot_start(
        self, vm: str, job: dict[str, Any], att: dict[str, Any]
    ) -> bool | None:
        """Bring *vm* to its snapshot for *job*, taking the snapshot on
        the machine's first job.  True: the job runs on the mount it
        holds; False: it cleans up and formats; None: no snapshot
        applies, and the job starts as without --snapshots.  Raises
        RestoreLost when the machine must be remade."""
        if not self.cfg.get("snapshots"):
            return None
        shape = job_shape(job)
        with self.lock:
            rec = self.live_record(vm)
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
        if (
            not dirty
            and not job.get("fresh")
            and rec.get("mounted") == run_key(job)
        ):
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
        job: dict[str, Any],
        att: dict[str, Any],
        rec: dict[str, Any],
    ) -> bool | None:
        """Format and mount Lustre as *job* would, and save the machine
        as its snapshot.  A machine that cannot be saved runs its jobs
        as without --snapshots."""
        shape = job_shape(job)
        why = self.ops.snapshot_refusal(vm, shape)
        if why:
            with self.lock:
                rec["snapshot_off"] = why
                self.save()
            self.log(
                f"{vm}: no memory snapshot ({why}); its jobs clean up "
                "and format"
            )
            return None
        run_id = f"{job['id']}.mount.{time.strftime('%Y%m%d-%H%M%S')}"
        self.log(f"{vm}: formatting and mounting Lustre for its snapshot")
        t0 = now()
        base = self.mount_for_snapshot(vm, job, run_id)
        mount_s = round(now() - t0, 1)
        if base is None:
            with self.lock:
                rec["snapshot_off"] = "the mount for it failed"
                self.save()
            self.log(
                f"{vm}: the mount for its snapshot failed (see "
                f"{self.qdir / 'mounts' / vm / run_id}); its jobs clean up "
                "and format"
            )
            att["start"] = {"from": "format", "mount_failed": True}
            return False
        t1 = now()
        got = self.ops.snapshot(vm, shape)
        save_s = round(now() - t1, 1)
        if got is None:
            if not self.all_running(vm, shape):
                raise RestoreLost("the snapshot failed and left it stopped")
            with self.lock:
                rec["snapshot_off"] = "the snapshot failed"
                self.save()
            self.log(
                f"{vm}: the snapshot failed (see "
                f"{self.qdir / 'vms' / (vm + '.log')}); this job runs on "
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
            "taken": now(),
            "mount_s": mount_s,
            "save_s": save_s,
            "paused_s": timings.get("paused_s"),
            "bytes": got.get("bytes"),
        }
        with self.lock:
            rec["snapshot"] = snap
            rec["at_snapshot"] = True
            self.save()
        size = (
            f", {disk_floor.fmt(float(got['bytes']))}"
            if got.get("bytes")
            else ""
        )
        self.log(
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
        job: dict[str, Any],
        run_id: str,
        *,
        preparing: bool = False,
    ) -> str | None:
        """Run the mount (Ops.mount) and collect it to
        mounts/<vm>/<run_id>.  The settings sample it took, relative to
        the queue directory ("" without one), or None when it failed."""
        dest = self.qdir / "mounts" / vm / run_id
        try:
            if preparing:
                self.ops.mount(vm, job, run_id, fresh=True)
            else:
                self.ops.mount(vm, job, run_id)
        except (Unreachable, RuntimeError, OSError) as e:
            self.log(f"{vm}: the mount did not start: {e}")
            return None
        deadline = now() + MOUNT_TIMEOUT
        status: RunStatus | None = None
        while not self.stopping and now() < deadline:
            left = max(1, int(deadline - now()))
            try:
                self.ops.wait(
                    vm, run_id, min(5 if preparing else WAIT_WINDOW, left)
                )
                status = self.ops.status(vm, run_id)
            except Unreachable:
                status = None
                if preparing and self.ops.cancel is not None:
                    if self.ops.cancel.wait(RETRY_PAUSE):
                        return None
                else:
                    self.sleep(RETRY_PAUSE)
                continue
            if status is None or status.state != "running":
                break
        if preparing and self.stopping:
            return None
        ok = status is not None and status.state == "done" and status.rc == 0
        if not self.ops.collect(vm, run_id, dest):
            self.log(f"{vm}: could not collect {run_id}")
        if not ok:
            return None
        start = dest / mount_state.START
        return str(start.relative_to(self.qdir)) if start.is_file() else ""

    def all_running(self, vm: str, shape: str) -> bool:
        nodes = self.ops.nodes(vm, shape)
        states = self.ops.run_states(vm, shape)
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
        t0 = now()
        got = self.ops.restore(vm, shape)
        took = round(now() - t0, 1)
        if got is not None:
            with self.lock:
                rec["at_snapshot"] = True
                rec["dirty"] = False
                rec["restores"] = int(rec.get("restores") or 0) + 1
                self.save()
            att["start"] = {
                "from": "restore",
                "tag": rec["snapshot"]["tag"],
                "restore_s": took,
            }
            timings = got.get("timings")
            if timings:
                att["start"]["timings"] = timings
            self.log(f"{vm}: restored its snapshot in {_fmt(took)}")
            return True
        log = self.qdir / "vms" / f"{vm}.log"
        with self.lock:
            rec["snapshot_off"] = "a restore failed"
            dirty = bool(rec.get("dirty"))
            self.save()
        if not dirty and self.all_running(vm, shape):
            self.log(
                f"{vm}: the restore failed before it stopped anything "
                f"(see {log}); its jobs clean up and format from now"
            )
            att["start"] = {"from": "format", "restore_failed": True}
            return False
        raise RestoreLost(f"the restore failed (see {log})")

    def restore_lost(self, vm: str, job: dict[str, Any], why: str) -> Outcome:
        """The machine has to be remade: the job goes back to pending,
        not counted.  Past MAX_SETUP_FAILURES of these, the shape's
        machines run without snapshots."""
        shape = job_shape(job)
        with self.lock:
            n = self.snap_failures[shape] = self.snap_failures.get(shape, 0) + 1
            off = n >= MAX_SETUP_FAILURES and shape not in self.snap_off
            if off:
                self.snap_off[shape] = f"{n} snapshots or restores failed"
            job["state"] = "pending"
            job["vm"] = None
            self.save()
        self.log(
            f"{vm}: {why}; {job['id']} back to pending, not counted, and "
            "the machine is remade"
        )
        if off:
            self.log(
                f"{shape}: {n} snapshots or restores failed; its machines "
                "clean up and format from now"
            )
        return Outcome("restore-failed", rebuild=True)

    def keep_for_restore(self, vm: str, shape: str, outcome: Outcome) -> bool:
        """With a snapshot, a machine a job left crashed, hung or lost
        is restored before its next job rather than remade."""
        if outcome.verdict in ("evicted", "restore-failed"):
            return False
        with self.lock:
            rec = self.live_record(vm)
            if (
                rec is None
                or rec.get("crash_error")
                or not self.usable_snapshot(rec, shape)
            ):
                return False
            rec["dirty"] = True
            rec["at_snapshot"] = False
            self.save()
        self.log(f"{vm}: kept, to restore its snapshot before the next job")
        return True

    def follow(self, vm: str, job: dict[str, Any]) -> Outcome:
        """Wait for the running attempt to end, collect it, and decide.
        Time the watcher holds the machine paused counts toward neither
        the job's limit nor the wait for a node that does not answer."""
        att = job["attempts"][-1]
        rid = att["run_id"]
        run = FollowedRun(self, vm, job)
        verdict = ""
        if (seen := att.get("seen_done")) is not None and not att.get(
            "timewarp_requested"
        ):
            # prepare_resume saw the run end; contact may be gone now.
            run.status = RunStatus(rid, "done", rc=seen.get("rc"))
            verdict = "done"
        while not verdict:
            if self.evicted(vm):
                verdict = "evicted"
                break
            if self.paused(vm):
                run.lost_since = None
                self.sleep(1)
                continue
            if run.needs_stop:
                if (
                    att.get("timewarp_requested")
                    and run.stop_attempted
                    and run.verification_expired()
                ):
                    verdict = "verification-failed"
                    break
                run.stop_attempted = True
                if not suite_run.stop_clock(vm, rid):
                    verdict = run.stop_unanswered()
                    continue
                run.needs_stop = False
            left = max(1, int(run.deadline() - now()))
            try:
                progress = self.ops.wait(vm, rid, min(WAIT_WINDOW, left))
            except Unreachable as e:
                progress = e.stdout
            run.remember_progress(progress or "")
            if self.evicted(vm) or self.paused(vm):
                continue
            try:
                status = run.status = self.ops.status(vm, rid)
            except Unreachable as e:
                run.needs_stop = att.get("clock_stop_requested", False)
                if self.evicted(vm) or self.paused(vm):
                    continue
                run.lost_since = run.lost_since or now()
                if now() - run.lost_since > self.lost_seconds:
                    self.log(f"{vm}: lost ({e})")
                    verdict = "lost"
                    break
                self.sleep(RETRY_PAUSE)
                continue
            run.lost_since = None
            run.remember_reboot(status)
            run.remember_ack(status)
            if status is None:
                if att.get("clock_stop_requested"):
                    self.drop_attempt(job)
                    return Outcome("unstarted", rebuild=True)
                verdict = "vanished"
                break
            if att.get("clock_stop_requested") and not status.clock_stopped:
                if status.state != "running":
                    verdict = run.ended_unconfirmed()
                    break
                run.needs_stop = True
                continue
            run.remember_progress(status.current)
            run.log_crashes(status)
            if status.state == "done":
                if att.get("timewarp_requested"):
                    ended = run.settle()
                    if isinstance(ended, Outcome):
                        return ended
                    verdict = ended
                    continue
                verdict = "done"
                break
            if status.state == "died" or status.rebooted:
                verdict = "crash" if status.rebooted else "died"
                break
            if run.over_limit():
                verdict = "timeout"
                break
        with self.lock:
            # The watcher leaves an attempt that is ending alone: its
            # results are about to be collected.
            if verdict != "evicted" and self.evicted(vm):
                verdict = "evicted"
            att["ending"] = True
        return self.finish_attempt(vm, job, verdict, run.status, run.current)

    def mount_state_check(
        self, job: dict[str, Any], att: dict[str, Any], dest: Path
    ) -> dict[str, Any]:
        """Compare the settings a passed job left with those sampled
        after the mount was made (mount_state): its own start sample,
        or the one carried from the job that mounted it."""
        try:
            reused = (dest / "reused").read_text().strip() == "yes"
        except OSError:
            reused = False
        if reused and att.get("state_base"):
            base = str(att["state_base"])
        else:
            base = str((dest / mount_state.START).relative_to(self.qdir))
        out = mount_state.check(self.qdir / base, dest)
        out["base"] = base
        if out.get("changed"):
            out["left_by"] = job["id"]
            out["suspects"] = mount_state.suspects(
                scripts_tree(self.cfg),
                job["suite"],
                att.get("only") or job.get("tests"),
            )
        return out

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

    def take_copy(
        self,
        vm: str,
        job: dict[str, Any],
        att: dict[str, Any],
        dest: Path,
        verdict: str,
        status: RunStatus | None,
    ) -> tuple[str, RunStatus | None]:
        """Record the inputs of a run whose copy came back.  A timed out
        run whose copy has its done file ended before the copy: it is
        done, with that rc."""
        rec = self.ops.record(
            vm, att["run_id"], dest, probe=verdict != "vanished"
        )
        if rec is not None and att.get("start"):
            rec["start"] = att["start"]
            run_record.note(dest, "start", att["start"])
        self.compare_inputs(vm, job, att, rec)
        ended, rc = collected_done(dest)
        if verdict == "timeout" and ended:
            self.log(
                f"{vm}: {att['run_id']} ended rc={rc} before "
                "its results were copied"
            )
            return "done", RunStatus(att["run_id"], "done", rc=rc)
        return verdict, status

    def finish_attempt(
        self,
        vm: str,
        job: dict[str, Any],
        verdict: str,
        status: RunStatus | None,
        current: str | None,
        terminal: RunStatus | None = None,
    ) -> Outcome:
        att = job["attempts"][-1]
        if self.evicted(vm):
            verdict = "evicted"
        if self.disk is not None:
            self.disk.finish_sample(vm, att)
        if verdict == "evicted":
            return self.evict_attempt(vm, job, att)
        requested = bool(att.get("timewarp_requested"))
        if requested and verdict == "timeout":
            self.stop_timed_out(vm, att)
        end = (
            self.collect_timewarp(vm, job, att, verdict, status, terminal)
            if requested
            else self.collect_ordinary(vm, job, att, verdict, status)
        )
        dest = end.dest
        summary = (
            suite_run.summarize(dest, timewarp=requested)
            if dest is not None and dest.is_dir()
            else {"counts": {}, "failures": [], "unfinished": []}
        )
        rows = (
            result_rows(dest, timewarp=requested, nested="outer" in job)
            if dest is not None
            else []
        )
        verdict = self.judge(vm, job, att, end, summary, rows)
        crashed = bool(att.get("rebooted"))
        if self.disk is not None and verdict == "done" and not crashed:
            self.disk.learn(job, att)
        if crashed or verdict in (
            "crash",
            "lost",
            "died",
            "timeout",
            "vanished",
            "cleanup-failed",
            "verification-failed",
            "collection-failed",
        ):
            self.save_diagnostics(vm, job, att, verdict, dest)
        self.record_end(att, verdict, end.status, summary)
        if requested and (tripped := suite_run.guard_tripped(att["timewarp"])):
            self.log(f"{vm}: {job['id']}: {tripped}")
        took = _fmt(att["ended"] - att["started"])
        if att.get("uncollected_failure"):
            with self.lock:
                job["state"] = "failed"
                job["vm"] = None
                self.save()
            self.log(
                f"{vm}: {job['id']} {verdict}; run {att['run_id']} "
                f"completed with rc={att['rc']} and no accepted results"
            )
            return Outcome(verdict, rebuild=True)
        if verdict == "skip":
            with self.lock:
                job["state"] = "done"
                job["vm"] = None
                self.save()
            self.log(f"{vm}: {job['id']} skipped itself after {took}")
            self.log_mandatory(vm, job)
            return Outcome("skip", rebuild=False)
        if verdict == "done":
            return self.settle_done(vm, job, att, summary, dest, took)
        if (
            requested
            and dest is None
            and verdict not in ("lost", "died", "crash", "timeout")
        ):
            current = None
        return self.requeue_or_fail(vm, job, att, verdict, rows, current, took)

    def stop_timed_out(self, vm: str, att: dict[str, Any]) -> None:
        """Stop the clock of a timewarp run that is over its limit, before
        its results are copied; the record says when the guest did not
        confirm it."""
        with self.lock:
            att["clock_stop_requested"] = True
            if not self.save():
                self.log(
                    f"{vm}: clock stop intent for {att['run_id']} was not saved"
                )
        if not suite_run.stop_clock(vm, att["run_id"]):
            with self.lock:
                att["cleanup_unconfirmed"] = True
                self.save()
            try:
                fresh = self.ops.status(vm, att["run_id"])
            except Unreachable:
                fresh = None
            if fresh is not None and fresh.rebooted:
                with self.lock:
                    att["rebooted"] = list(fresh.rebooted)
                    self.save()
            if fresh is not None and fresh.clock_stopped:
                with self.lock:
                    att.pop("cleanup_unconfirmed", None)
                    self.save()

    def collect_timewarp(
        self,
        vm: str,
        job: dict[str, Any],
        att: dict[str, Any],
        verdict: str,
        status: RunStatus | None,
        terminal: RunStatus | None,
    ) -> RunEnd:
        """Copy a timewarp run's results, each try to a directory of its
        own, so that only a complete copy counts as the attempt's."""
        dest: Path | None = None
        if verdict not in ("lost", "launch-failed", "verification-failed"):
            collected = False
            for attempt in range(3):
                candidate = self.collection_dest(job, att)
                if terminal is None:
                    collected = self.ops.collect(vm, att["run_id"], candidate)
                else:
                    collected = self.ops.collect(
                        vm, att["run_id"], candidate, terminal=terminal
                    )
                if collected:
                    dest = candidate
                    break
                self.log(
                    f"{vm}: could not collect {att['run_id']} (try {attempt + 1})"
                )
                if attempt < 2 and self.ops.exists(vm, job_shape(job)):
                    self.sleep(RETRY_PAUSE)
                else:
                    break
            # Whether the copy completed: what a failed one left
            # behind (kept for a crash's sake) may be cut short.
            att["collected"] = bool(collected)
        if dest is not None:
            att["dest"] = str(dest.relative_to(self.qdir))
            att.pop("collection_error", None)
            verdict, status = self.take_copy(
                vm, job, att, dest, verdict, status
            )
        elif verdict != "launch-failed":
            att["collection_error"] = (
                "guest unavailable"
                if verdict == "lost"
                else "terminal verification failed"
                if verdict == "verification-failed"
                else "collection failed or was rejected"
            )
        return RunEnd(verdict, status, dest)

    def collect_ordinary(
        self,
        vm: str,
        job: dict[str, Any],
        att: dict[str, Any],
        verdict: str,
        status: RunStatus | None,
    ) -> RunEnd:
        """Copy the results of a run without timewarp to the directory
        chosen when it started."""
        dest = self.qdir / att["dest"]
        if verdict not in ("lost", "launch-failed"):
            try:
                collected = self.ops.collect(vm, att["run_id"], dest)
            except suite_run.CollectionRejected:
                self.log(f"{vm}: rejected {att['run_id']} results destination")
                att.pop("dest", None)
                att["collection_error"] = (
                    "destination contains timewarp results"
                )
                return RunEnd("collection-rejected", status, None)
            att["collected"] = bool(collected)
            if collected:
                verdict, status = self.take_copy(
                    vm, job, att, dest, verdict, status
                )
            else:
                self.log(f"{vm}: could not collect {att['run_id']}")
                if verdict == "done":
                    # What a failed copy left is not the run's result.
                    shutil.rmtree(dest, ignore_errors=True)
                    verdict = "collection-failed"
        return RunEnd(verdict, status, dest)

    def judge(
        self,
        vm: str,
        job: dict[str, Any],
        att: dict[str, Any],
        end: RunEnd,
        summary: dict[str, Any],
        rows: list[tuple[str, str | None]],
    ) -> str:
        """The attempt's verdict, now that its results are read.  A run
        that ended well teaches the planner its subtests' times."""
        verdict, status, dest = end.verdict, end.status, end.dest
        requested = bool(att.get("timewarp_requested"))
        crashed = bool(att.get("rebooted"))
        recorded = dict(rows)
        tests = att.get("only") or job.get("tests")
        if verdict == "done" and status and status.rc == 128 + signal.SIGKILL:
            complete = (
                all(recorded.get(t) for t in tests)
                if tests
                else summary.get("suites")
                and all(s.get("status") for s in summary["suites"])
                and not summary["unfinished"]
            )
            if not complete:
                verdict = "crash" if crashed else "died"
        omitted = set(job.get("except") or []) | set(
            retry_exclusions(job, att.get("only"))
        )
        if verdict == "done" and not crashed and not requested and dest:
            self.learn_times(job, dest, omitted)
        ran = sum(
            1
            for name, st in rows
            if st and name not in FRAMEWORK_STEPS and name not in omitted
        )
        if requested and verdict == "done" and status and status.rc == 125:
            verdict = "cleanup-failed" if ran else "setup-fail"
        if verdict == "done" and dest and (dest / "reformat-error").is_file():
            verdict = "cleanup-failed"
            self.log(f"{vm}: {job['id']} could not reformat the filled targets")
        if requested and dest is None and verdict == "done":
            verdict = "collection-failed"
        if (
            verdict == "collection-rejected"
            or requested
            and dest is None
            and (
                status is not None
                and status.state == "done"
                and status.rc not in (None, 0)
                or (att.get("seen_done") or {}).get("rc") not in (None, 0)
            )
        ):
            att["uncollected_failure"] = True
        if verdict == "done" and ran == 0:
            # A suite that skips itself (lnet-selftest without lst)
            # records only its own SKIP; anything else ran nothing.
            skipped = summary.get("suites") and all(
                x.get("status") == "SKIP" for x in summary["suites"]
            )
            verdict = "skip" if skipped else "setup-fail"
        return verdict

    def learn_times(
        self, job: dict[str, Any], dest: Path, omitted: set[str]
    ) -> None:
        """Keep the subtests' times for later plans, less *omitted*."""
        spec = self.ops.spec(job_shape(job))
        # The plan looks under the queue's backend; a shape with its
        # own has it in its tag.
        fstype = "ldiskfs" if spec.get("zfs") or spec.get("mdt_fs") else None
        if self.cfg.get("zfs"):
            fstype = "zfs" if suite_shape.on_zfs(self.cfg, spec) else "ldiskfs"
        suite_run.learn(
            dest,
            fstype,
            suite_shape.tag(spec, self.cfg),
            # The outer subtest took only this job's share of its time.
            skip=omitted
            | ({job["outer"]["subtest"]} if "outer" in job else set()),
            timewarp=False,
        )

    def save_diagnostics(
        self,
        vm: str,
        job: dict[str, Any],
        att: dict[str, Any],
        verdict: str,
        dest: Path | None,
    ) -> None:
        """Keep the console, and the dump of a crash or a hang, with the
        attempt's results, or on their own when it has none."""
        where = dest if dest is not None else self.collection_dest(job, att)
        if att.get("rebooted") or verdict in ("crash", "timeout"):
            error = self.ops.save_crash(vm, where)
            with self.lock:
                if (rec := self.live_record(vm)) is not None:
                    rec["crash_dest"] = str(where.relative_to(self.qdir))
                    if error:
                        rec["crash_error"] = error
                        self.log(f"{vm}: crash dump not saved: {error}")
                    self.save()
        self.ops.save_console(vm, where)
        if dest is None:
            att["diagnostics"] = str(where.relative_to(self.qdir))

    def record_end(
        self,
        att: dict[str, Any],
        verdict: str,
        status: RunStatus | None,
        summary: dict[str, Any],
    ) -> None:
        """Save the attempt's result.  Its job is settled after this: a
        runner that dies in between leaves the job running, and --resume
        follows it again."""
        with self.lock:
            att["ended"] = now()
            att["verdict"] = verdict
            att["rc"] = status.rc if status else None
            att["counts"] = summary["counts"]
            if att.get("timewarp_requested"):
                stats = summary.get("timewarp", {})
                # A map of every subtest; timewarp.json keeps it.
                if isinstance(stats.get("guard"), dict):
                    stats["guard"].pop("tests", None)
                att["timewarp"] = (
                    stats
                    if stats.get("run_id") == att["run_id"]
                    else {"incomplete": True}
                )
            self.save()

    def settle_done(
        self,
        vm: str,
        job: dict[str, Any],
        att: dict[str, Any],
        summary: dict[str, Any],
        dest: Path | None,
        took: str,
    ) -> Outcome:
        """End a done job, and record what of its mount the next job can
        use."""
        requested = bool(att.get("timewarp_requested"))
        crashed = bool(att.get("rebooted"))
        fails = len(summary["failures"]) + len(summary["unfinished"])
        kept = (
            not crashed
            and not fails
            and att["rc"] == 0
            and not fills_targets(job)
            and keeps_mounted(self.cfg, self.ops.spec(job_shape(job)))
        )
        state = (
            self.mount_state_check(job, att, dest)
            if kept and dest is not None
            else None
        )
        with self.lock:
            job["state"] = "done"
            job["vm"] = None
            rec = self.live_record(vm)
            if state is not None:
                att["mount_state"] = state
            if rec is not None and kept and not (state or {}).get("changed"):
                rec["mounted"] = run_key(job)
                rec["state_base"] = (state or {}).get("base")
            self.save()
        if self.dynamic() and not crashed and requested:
            try:
                self.record_timewarp(job, att)
            except Exception as e:  # noqa: BLE001
                self.log(f"{vm}: cannot record timewarp wall time: {e!r}")
        if state and state.get("changed"):
            after = (
                "the next job restores the snapshot"
                if self.usable_snapshot(rec, job_shape(job))
                else "the next job formats"
            )
            self.log(
                f"{vm}: {job['id']} left {mount_state.describe(state)}; "
                + after
                + (
                    f" (ltsh says {', '.join(state['suspects'])} change"
                    " settings)"
                    if state.get("suspects")
                    else ""
                )
            )
        self.log(
            f"{vm}: {job['id']} done in {took}: "
            f"{summary['counts'].get('PASS', 0)} pass, {fails} fail, "
            f"{summary['counts'].get('SKIP', 0)} skip"
            + ("; a node rebooted, so the machine is remade" if crashed else "")
        )
        self.log_mandatory(vm, job)
        if not requested and not crashed and not fails and att["rc"] == 0:
            # Its results are in the queue's directory and its job
            # is settled, so --resume will not look for the run.
            self.ops.remove_run(vm, att["run_id"])
        order = summary.get("random_order")
        if order and not order["matches"]:
            self.log(f"{vm}: {job['id']} {random_order.describe(order)}")
        # Every subtest has its result; a machine a node crashed in
        # is not reused.
        return Outcome("done", rebuild=crashed)

    def requeue_or_fail(
        self,
        vm: str,
        job: dict[str, Any],
        att: dict[str, Any],
        verdict: str,
        rows: list[tuple[str, str | None]],
        current: str | None,
        took: str,
    ) -> Outcome:
        """The attempt left subtests without a result: queue them again,
        or fail the job when its attempts are used up."""
        tests = att.get("only") or job.get("tests")
        rest, interrupted = self.remainder(job, att, rows, current, verdict)
        dead = verdict in ("lost", "died")
        advanced = (
            dead
            and rest is not None
            and tests is not None
            and len(rest) < len(tests)
        )
        # A job may cap its attempts (ltvm bisect: a retry would mix a
        # second run into the first's outcome).
        cap = int(job.get("max_attempts") or MAX_ATTEMPTS)
        if cap < MAX_ATTEMPTS:
            advanced = False
        counted = sum(
            a.get("verdict") != "evicted"
            and (
                (a.get("only") or job.get("tests")) == tests
                or (not dead and a.get("verdict") not in ("lost", "died"))
            )
            for a in job["attempts"]
        )
        # A retry that passes would hide the failure.
        uncollected_failure = verdict == "collection-failed" and bool(att["rc"])
        with self.lock:
            if advanced and interrupted:
                att["interrupted"] = interrupted
            job["vm"] = None
            if uncollected_failure:
                job["state"] = "failed"
                note = f"failed (rc={att['rc']}, results not collected)"
            elif rest != [] and (advanced or counted < cap):
                job["state"] = "pending"
                job["only"] = rest
                if rest is not None and job.get("weights"):
                    # It runs on a remade machine, so it mounts afresh.
                    job["setup"] = suite_plan.MOUNT_JOB_SECONDS
                    job["est"] = round(
                        sum(job["weights"].get(t, 0) for t in rest)
                        + suite_plan.MOUNT_JOB_SECONDS
                    )
                again = (
                    "whole" if rest is None else f"{len(rest)} subtests left"
                )
                note = f"requeued ({again})"
            else:
                job["state"] = "failed"
                note = "failed"
            self.save()
        self.log(f"{vm}: {job['id']} {verdict} after {took}; {note}")
        if job["state"] == "failed":
            self.log_mandatory(vm, job)
        return Outcome(verdict, rebuild=True)

    def log_mandatory(self, vm: str, job: dict[str, Any]) -> None:
        """Log the outcome of each mandatory subtest *job* ran."""
        try:
            with self.lock:
                rep = mandatory_report(self.qdir, self.state, job=job)
        except (OSError, ValueError) as e:
            self.log(f"{vm}: {job['id']}: cannot judge mandatory subtests: {e}")
            return
        if rep is None:
            return
        for m in rep["tests"]:
            if m in rep["unmet"]:
                tail = "; the queue fails"
            elif m["result"] != suite_require.PASSED:
                tail = f"; allowed by --require {rep['require']}"
            else:
                tail = ""
            self.log(
                f"{vm}: {job['id']} mandatory {suite_require.describe(m)}{tail}"
            )

    def compare_inputs(
        self,
        vm: str,
        job: dict[str, Any],
        att: dict[str, Any],
        rec: dict[str, Any] | None,
    ) -> None:
        """Log how a retry's inputs differ from the job's first attempt
        that left a record."""
        if rec is None or att["n"] < 2:
            return
        for first in job["attempts"][:-1]:
            if not first.get("dest"):
                continue
            old = run_record.load(self.qdir / first["dest"])
            if old is None:
                continue
            lines = run_record.diff(old, rec)
            what = f"{job['id']} attempt {att['n']}"
            if not lines:
                self.log(f"{vm}: {what} had attempt {first['n']}'s inputs")
            else:
                self.log(
                    f"{vm}: {what} inputs differ from attempt "
                    f"{first['n']}: " + "; ".join(lines)
                )
            return

    def evict_attempt(
        self, vm: str, job: dict[str, Any], att: dict[str, Any]
    ) -> Outcome:
        """The watcher killed the machine under the attempt: requeue
        the attempt's subtests whole (its results died with the guest),
        neither as a failure nor as the job's one retry."""
        disk_eviction = bool(att.get("disk_eviction"))
        if disk_eviction and self.disk is not None:
            if "disk_end" not in att:
                self.disk.finish_sample(vm, att)
            self.disk.learn(job, att)
        exhausted = False
        t = now()
        with self.lock:
            killed = float(att.get("killed_at") or t)
            paused = paused_seconds(att, killed)
            att.pop("paused_at", None)
            att["paused_s"] = round(paused, 1)
            att["ended"] = t
            att["verdict"] = "evicted"
            if att.get("timewarp_requested"):
                att["timewarp"] = {"incomplete": True}
            att["lost_s"] = round(max(0.0, killed - att["started"] - paused), 1)
            att["counts"] = {}
            job["evictions"] = int(job.get("evictions") or 0) + 1
            if disk_eviction:
                cap = (
                    self.disk.eviction_limit
                    if self.disk
                    else mem_packing.DEFAULT_EVICTIONS
                )
                job["disk_evictions"] = int(job.get("disk_evictions") or 0) + 1
                exhausted = job["disk_evictions"] >= cap
            else:
                cap = self.watch.packing.evictions if self.watch else 0
                if job["evictions"] - job.get("disk_evictions", 0) >= cap:
                    job["no_evict"] = True
            job["vm"] = None
            job["state"] = "failed" if exhausted else "pending"
            job["only"] = att.get("only")
            self.save()
        if exhausted:
            self.log(
                f"{vm}: {job['id']} failed after reaching its disk eviction limit "
                f"({job['disk_evictions']})"
            )
            return Outcome("evicted", rebuild=True)
        protect = "; not evicted again" if job.get("no_evict") else ""
        self.log(
            f"{vm}: {job['id']} evicted after {_fmt(att['lost_s'])} of "
            f"work; requeued whole (eviction {job['evictions']}{protect})"
        )
        return Outcome("evicted", rebuild=True)

    def remainder(
        self,
        job: dict[str, Any],
        att: dict[str, Any],
        rows: list[tuple[str, str | None]],
        current: str | None,
        verdict: str,
    ) -> tuple[list[str] | None, str | None]:
        """The retry's selection and the interrupted subtest.
        Resume after an interruption for a hang or dead run. Retry the
        interrupted subtest after a reboot. None selects the whole job."""
        only: list[str] | None = att.get("only")
        tests = run_order(self.cfg, job, only or job.get("tests"))
        if (
            verdict in ("setup-fail", "launch-failed", "collection-failed")
            or not tests
        ):
            return only, None
        recorded = dict(rows)
        if verdict == "cleanup-failed" and att.get("timewarp_requested"):
            return [t for t in tests if not recorded.get(t)], None
        stopped = next(
            (
                n
                for n, st in reversed(rows)
                if not st and n in tests and not recorded[n]
            ),
            None,
        )
        stopped = stopped or current
        done = {name for name, st in recorded.items() if st}
        last = max((i for i, t in enumerate(tests) if t in done), default=-1)
        if stopped in tests:
            i = tests.index(stopped)
            if verdict in ("timeout", "lost", "died"):
                return tests[max(i, last) + 1 :], stopped if i > last else None
            return tests[i:], stopped
        return tests[last + 1 :], None

    # -- workers

    def pending_of(self, shape: str) -> int:
        return sum(
            1
            for j in self.jobs()
            if j["state"] == "pending" and job_shape(j) == shape
        )

    def claim_machine(self, kind: str) -> str | None:
        """The shape to make a machine of *kind* to, or None when none is
        worth making: a shape qualifies while its pending jobs outnumber
        the machines being made for them, the one with the longest
        pending job first."""
        with self.lock:
            if self.stopping:
                return None
            pending = [
                j
                for j in self.jobs()
                if j["state"] == "pending"
                and self.kind_of(job_shape(j)) == kind
                and (
                    not self.fork_group(j)
                    or self.fork_group(j) in self.fork_ready
                )
            ]
            counts = Counter(job_shape(j) for j in pending)
            for j in suite_plan.deal_order(pending):
                shape = job_shape(j)
                if counts[shape] > self.creating.get(shape, 0):
                    self.creating[shape] = self.creating.get(shape, 0) + 1
                    return shape
            return None

    def unclaim(self, shape: str) -> None:
        with self.lock:
            self.creating[shape] -= 1

    def retire_after_job(self, vm: str, shape: str, outcome: Outcome) -> bool:
        rec = self.live_record(vm) or {}
        return bool(
            rec.get("fork_key")
            or rec.get("crash_error")
            or (
                outcome.rebuild
                and not self.keep_for_restore(vm, shape, outcome)
            )
        )

    def worker(
        self,
        idx: int,
        adopt: dict[str, Any] | None = None,
        kind: str = "single",
    ) -> None:
        """Make machines of *kind* in slot *idx*, run jobs on them, and
        destroy them.  A machine runs the jobs of its shape one after
        another; when none is left of it, it is destroyed, and the slot
        makes one of another shape of its kind if that has jobs."""
        vm = self.machine_name(kind, idx)
        up = adopt is not None
        allocation = self.allocations.get(vm)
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
                    outcome = self.follow(vm, job)
                    job = None
                    if self.retire_after_job(vm, shape, outcome):
                        if not self.tear_down(vm, shape):
                            return
                        up = False
                    else:
                        ended = True
                if up and ended and self.machine_yields(vm, shape):
                    if not self.tear_down(vm, shape):
                        return
                    up = False
                ended = False
                if self.retire(kind, idx):
                    if up or self.live_record(vm) is not None:
                        self.log(
                            f"{vm}: more {kind} machines than the limit of "
                            f"{self.max_of(kind)} now; destroying it"
                        )
                        self.tear_down(vm, shape or None)
                    return
                if up and not self.pending_for(vm, shape, ordinary=True):
                    # Nothing left of this shape that this machine may
                    # run; another of the kind may have jobs, and a
                    # fresh job of this shape gets a new machine.
                    if not self.tear_down(vm, shape):
                        return
                    up = False
                if not up:
                    if self.dynamic():
                        if planned is None:
                            break
                        fork_job = planned if self.fork_group(planned) else None
                    else:
                        with self.fork_changed:
                            build = self.claim_template(kind)
                            claimed = (
                                None if build else self.claim_machine(kind)
                            )
                            if not build and claimed is None:
                                if any(
                                    j["state"] == "pending"
                                    and self.kind_of(job_shape(j)) == kind
                                    and j.get("fork_group")
                                    in self.fork_building
                                    for j in self.jobs()
                                ):
                                    self.fork_changed.wait(1)
                                    continue
                                break
                            fork_job = (
                                self.take(vm, claimed, fork=True)
                                if claimed is not None and self.cfg.get("fork")
                                else None
                            )
                        if build:
                            self.prepare_fork(*build)
                            continue
                        assert claimed is not None
                        shape = claimed
                    t0 = now()
                    if fork_job is not None:
                        if not self.dynamic():
                            self.unclaim(shape)
                        job = fork_job
                        restored = self.bring_up_fork(vm, idx, job)
                        if not restored:
                            with self.lock:
                                if not self.stopping:
                                    if restored is False:
                                        job.pop("fork_group", None)
                                        job["fork_fallback"] = True
                                    self.release(job)
                            job = None
                            if self.dynamic():
                                return
                            continue
                        up = True
                    else:
                        try:
                            up = self.bring_up(vm, idx, shape)
                        except NoWork:
                            # still_wanted gave the claim back.
                            continue
                        except BaseException:
                            if not self.dynamic():
                                self.unclaim(shape)
                            raise
                        if not self.dynamic():
                            self.unclaim(shape)
                    if not up and self.watch and self.watch.killed_build(t0):
                        self.log(
                            f"{vm}: the watcher killed a build during its "
                            "setup; not counted as a failure"
                        )
                        continue
                    if not up:
                        failures += 1
                        if failures >= MAX_SETUP_FAILURES:
                            self.block_shape(shape, "create or deploy failed")
                            self.log(
                                f"{vm}: could not make the VM "
                                f"{failures} times; this worker stops"
                            )
                            break
                        continue
                    failures = 0
                    if self.dynamic():
                        with self.lock:
                            self.unavailable.pop(shape, None)
                # Taken only now the machine is up, so the longest job
                # goes to the first one ready, not to one still waiting
                # for memory.
                if self.dynamic():
                    job = job or planned or self.take_ready(vm, shape)
                    planned = None
                    if job is None:
                        break
                else:
                    job = job or self.take(vm, shape)
                    if job is None:
                        continue
                outcome = self.launch(vm, job) or self.follow(vm, job)
                job = None
                if self.retire_after_job(vm, shape, outcome):
                    if not self.tear_down(vm, shape):
                        return
                    up = False
                else:
                    ended = True
            except NotOurs:
                if job is not None and job["state"] == "assigned":
                    if self.fork_group(job):
                        job.pop("fork_group", None)
                        job["fork_fallback"] = True
                    self.release(job)
                self.log(f"{vm}: the name is someone else's VM; worker stops")
                return
            except Retire:
                if job is not None and job["state"] == "assigned":
                    self.release(job)
                    job = None
                if self.dynamic() or self.retire(kind, idx):
                    self.log(
                        f"{vm}: not made: more {kind} machines than the "
                        f"limit of {self.max_of(kind)} now"
                    )
                    return
                continue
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
                if job is not None:
                    self.drop_attempt(job)
                    job = None
                # The machine's state is unknown: make a fresh one.
                if up or self.live_record(vm) is not None:
                    if not self.tear_down(vm, shape or None):
                        return
                up = False
                if errors >= MAX_SETUP_FAILURES:
                    self.log(f"{vm}: {errors} errors; this worker stops")
                    break
        if self.stopping:
            return
        if up or self.live_record(vm) is not None:
            self.tear_down(vm, shape or None)

    def drop_attempt(self, job: dict[str, Any]) -> None:
        """Put a job a worker failed on back to pending, without the
        attempt it had not finished."""
        with self.lock:
            if job["state"] in ("assigned", "running"):
                if (
                    job["attempts"]
                    and job["attempts"][-1].get("verdict") is None
                ):
                    job["attempts"].pop()
                job["state"] = "pending"
                job["vm"] = None
            self.save()

    def run(self) -> None:
        self.plan_pending_forks()
        if self.dynamic():
            self.run_scheduled()
            return
        self.run_fixed()

    def plan_pending_forks(self, *, expire: bool = True) -> None:
        self.fork_pending = {
            group: (index, job, key)
            for index, (group, job, key) in enumerate(
                self.fork_plan(expire=expire), 1
            )
        }

    def run_fixed(self) -> None:
        """Run the workers until no job is left or none can run: up to
        --max-vms single-VM slots and --max-clusters cluster slots,
        never more of a kind than it has jobs.  `--set` changes the
        limits meanwhile (apply_control)."""
        with self.lock:
            for job in self.jobs():
                if job["state"] == "running" and job.get("vm"):
                    kind = self.kind_of(job_shape(job))
                    self.log(f"{job['vm']}: following {job['id']}")
                    self.spawn(kind, self.index_of(job["vm"]), job)
            for kind in suite_shape.KINDS:
                self.fill_slots(kind)
        while True:
            with self.lock:
                alive = [t for t in self.threads if t.is_alive()]
            if not alive:
                break
            alive[0].join(1)
            self.apply_control()

    def spawn(self, kind: str, idx: int, adopt: dict[str, Any] | None) -> None:
        """Start worker slot *idx* of *kind* (under self.lock)."""
        self.slots.setdefault(kind, set()).add(idx)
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
                self.slots.get(kind, set()).discard(idx)
                vm = self.machine_name(kind, idx)
                allocation = self.allocations.pop(vm, None)
                if allocation is not None and not self.stopping:
                    j = allocation[0]
                    if j["state"] == "assigned" and j.get("vm") == vm:
                        self.release(j)
                self.changed.set()

    def fill_slots(self, kind: str) -> int:
        """Start slots of *kind* up to its limit and its pending jobs;
        how many were started."""
        with self.lock:
            if self.stopping:
                return 0
            slots = self.slots.setdefault(kind, set())
            pending = sum(
                1
                for j in self.jobs()
                if j["state"] == "pending"
                and self.kind_of(job_shape(j)) == kind
            )
            want = max(0, min(self.max_of(kind) - len(slots), pending))
            started = 0
            idx = 0
            while started < want:
                idx += 1
                name = self.machine_name(kind, idx)
                if idx in slots or self.live_record(name) is not None:
                    continue
                self.spawn(kind, idx, None)
                started += 1
            return started

    def timewarp_key(self, job: dict[str, Any], vcpus: int) -> str:
        spec = self.ops.spec(job_shape(job))
        fs = "zfs" if suite_shape.on_zfs(self.cfg, spec) else "ldiskfs"
        warp = job_shape(job) in self.cfg.get("timewarp_shapes", ()) or (
            self.cfg.get("timewarp") and "timewarp_shapes" not in self.cfg
        )
        return "|".join(
            (
                fs,
                self.ops.target_of(spec) or "",
                suite_shape.tag(spec, self.cfg),
                str(vcpus),
                str(bool(warp)),
                job["suite"],
            )
        )

    def record_timewarp(self, j: dict[str, Any], att: dict[str, Any]) -> None:
        stats = att.get("timewarp") or {}
        if (
            not att.get("collected")
            or not stats.get("enabled")
            or stats.get("overflow")
            or suite_run.guard_tripped(stats)
            or len(j["attempts"]) != 1
        ):
            return
        elapsed = (
            att["ended"] - att["started"] - paused_seconds(att, att["ended"])
        )
        setup = float(j.get("setup", suite_plan.MOUNT_JOB_SECONDS))
        body = sum((j.get("weights") or {}).values())
        if not j.get("tests"):
            body = j["est"] - setup
        body /= float(j.get("wall_factor") or 1)
        if (att.get("start") or {}).get("from") == "fork":
            setup = suite_plan.KEPT_MOUNT_JOB_SECONDS
        if body < 60 or elapsed <= setup:
            return
        factor = min(4.0, max(0.05, (elapsed - setup) / body))
        self.timing.record_timewarp_rate(
            self.timewarp_key(j, self.planned_vcpus(job_shape(j))), factor
        )

    def planned_vcpus(self, shape: str) -> int:
        _, vcpus, _ = suite_shape.size(self.ops.spec(shape))
        if shape in self.cfg.get("timewarp_shapes", ()):
            return int(self.cfg.get("timewarp_vcpus") or vcpus)
        return vcpus

    def block_shape(self, shape: str, reason: str) -> None:
        if not self.dynamic():
            return
        with self.lock:
            t = time.monotonic()
            if previous := self.unavailable.get(shape):
                if previous[0] <= t:
                    self.unavailable[shape] = (math.inf, reason)
                return
            self.unavailable[shape] = (t + SHAPE_RETRY_SECONDS, reason)
            self.log(
                f"{shape}: {reason}, retrying in {_fmt(SHAPE_RETRY_SECONDS)}"
            )

    def resource_key(
        self, job: dict[str, Any], vm: str | None = None
    ) -> tuple[str, str, str]:
        name = vm or job.get("vm")
        rec = self.live_record(name) if name else None
        if name in self.fork_sources:
            mode = disk_usage.TEMPLATE
        elif rec is not None:
            mode = DiskWatch.job_kind(rec)
        else:
            group = self.fork_group(job)
            if group in self.fork_pending:
                mode = disk_usage.TEMPLATE
            else:
                mode = (
                    disk_usage.FORK
                    if group in self.fork_ready
                    else disk_usage.ORDINARY
                )
        return job_shape(job), job["suite"], mode

    def refresh_resources(self) -> None:
        assert self.disk is not None
        with self.lock:
            for name in list(self.fork_sources):
                rec = self.live_record(name)
                if (
                    rec
                    and rec["result"]
                    in ("template cancelled", "template cleanup pending")
                    and not self.ops.exists(name, self.shape_of(name))
                ):
                    self.not_made(rec)
                    self.allocations.pop(name, None)
                    self.fork_sources.remove(name)
            keys = {self.resource_key(j) for j in self.jobs()}
            caps = machine_caps(self.cfg)
            target = self.cfg["resource_target"]
        resources = {
            (shape, suite, mode): (
                self.disk.candidate(shape, suite, kind=mode),
                self.disk.forecast(shape, [suite], kind=mode),
            )
            for shape, suite, mode in keys
        }
        room = (
            self.disk.planning_baseline(m for m, _ in resources.values())
            if self.disk.floor
            else None
        )
        capacity = suite_schedule.host(
            target,
            self.ops.owner,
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
        with self.lock:
            self.capacity = capacity
            self.resource_jobs = resources
            self.resource_dirty = False

    def scheduled_job(
        self,
        j: dict[str, Any],
        vm: str | None = None,
        *,
        active: str | None = None,
    ) -> suite_schedule.Job:
        assert self.capacity is not None
        shape = job_shape(j)
        spec = self.ops.spec(shape)
        nodes, _, mem = suite_shape.size(spec)
        vcpus = self.planned_vcpus(shape)
        kind = self.kind_of(shape)
        resource_key = self.resource_key(j, vm or active)
        rec = self.live_record(active or vm or "")
        machine, forecast = self.resource_jobs.get(resource_key, (None, {}))
        if self.disk is not None:
            if machine is None:
                _, suite, mode = resource_key
                machine = self.disk.candidate(shape, suite, kind=mode)
                forecast = self.disk.forecast(shape, [suite], kind=mode)
            if active and rec and self.disk._counted(rec):
                machine = self.disk._machine(rec)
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
            self.templates.get(self.fork_ready.get(self.fork_group(j), ""))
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
            forked or source or unmerged(self.cfg, spec),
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
        reuse = mount - float(j.get("setup", mount))
        if vm and rec and rec.get("mounted") == run_key(j):
            reuse -= mount - suite_plan.KEPT_MOUNT_JOB_SECONDS
        setup = reuse if vm else suite_schedule.BRING_UP[kind] + reuse
        if forked:
            startup = 8.0 if kind == suite_shape.CLUSTER else 3.0
            setup += startup
            if not j.get("fork_base"):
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
            key if not forked and keeps_mounted(self.cfg, spec) else (),
            reusable=not forked,
        )

    def select_job(self, vm: str | None = None) -> suite_schedule.Job | None:
        if self.capacity is None or self.stopping:
            return None
        t = now()
        active = []
        for name, (entry, since) in self.allocations.items():
            if name == vm:
                continue
            j = self.scheduled_job(entry, active=name)
            att = (entry.get("attempts") or [{}])[-1]
            if entry["state"] == "running" and att.get("vm") == name:
                since = att["started"]
                j.setup = 0.0
            reserve = (
                suite_schedule.BRING_UP[j.demand.kind]
                + suite_plan.MOUNT_JOB_SECONDS
                if name in self.fork_sources
                else j.reserve
            )
            left = reserve - (t - since)
            # An overrun is still holding its entire machine.
            active.append(
                suite_schedule.Allocation(
                    j.demand, left if left > 0 else reserve
                )
            )
        usable = (
            {
                id(j)
                for j in self.pending_for(vm, self.shape_of(vm), ordinary=True)
            }
            if vm
            else set()
        )
        retry_at = time.monotonic()
        pending = [
            self.scheduled_job(j, vm if id(j) in usable else None)
            for j in self.jobs()
            if j["state"] == "pending"
            and self.fork_group(j) not in self.fork_building
            and (
                id(j) in usable
                or self.unavailable.get(job_shape(j), (0.0, ""))[0] <= retry_at
            )
            and self.max_of(self.kind_of(job_shape(j))) > 0
            and not self.over_limit(self.kind_of(job_shape(j)))
        ]
        chosen = suite_schedule.choose(
            pending, active, self.capacity, reusable=usable
        )
        if vm is None:
            self.short = {}
            if chosen is None and pending:
                head = max(pending, key=lambda j: float(j.entry["est"]))
                self.short = self.capacity.lacks(
                    [*(a.demand for a in active), head.demand]
                )
        return chosen

    def note_short(self) -> None:
        """Record what keeps the next machine from being made, for
        --status.  A lack of disk is logged too, once it has lasted: the
        queue may then sit with few machines, or none."""
        was = self.state.get("short")
        if not self.short:
            if was:
                self.state["short"] = None
                self.save()
            return
        if was and was["reasons"].keys() == self.short.keys():
            since, logged = was["since"], was["logged"]
        else:
            since, logged = now(), False
        if (
            "disk" in self.short
            and not logged
            and now() - since >= SHORT_LOG_SECONDS
        ):
            self.log(f"no room for another machine: {self.short['disk']}")
            logged = True
        entry = {"reasons": self.short, "since": since, "logged": logged}
        if entry != was:
            self.state["short"] = entry
            self.save()

    def reserve_job(self, vm: str, job: dict[str, Any]) -> None:
        job["state"] = "assigned"
        job["vm"] = vm
        self.allocations[vm] = (job, now())
        self.save()

    def take_ready(self, vm: str, shape: str) -> dict[str, Any] | None:
        with self.lock:
            selected = self.select_job(vm)
            if selected is None or selected.entry not in self.pending_for(
                vm, shape, ordinary=True
            ):
                return None
            self.reserve_job(vm, selected.entry)
            return selected.entry

    def schedule_template(self, group: str) -> None:
        task = self.fork_pending.pop(group)
        index, job, _ = task
        name = self.source_name(index)
        self.fork_building.add(group)
        self.fork_sources.add(name)
        self.allocations[name] = (job, now())

        def build() -> None:
            try:
                self.prepare_fork(group, task, name)
            except Retire:
                pass
            finally:
                with self.lock:
                    if not self.ops.exists(name, job_shape(job)):
                        self.allocations.pop(name, None)
                        self.fork_sources.discard(name)
                    self.resource_dirty = True
                    self.changed.set()

        thread = threading.Thread(target=build, name=name, daemon=True)
        self.threads.append(thread)
        thread.start()

    def run_scheduled(self) -> None:
        with self.lock:
            for j in self.jobs():
                if j["state"] == "running" and (vm := j.get("vm")):
                    self.log(f"{vm}: following {j['id']}")
                    self.allocations[vm] = (j, now())
                    self.spawn(self.kind_of(job_shape(j)), self.index_of(vm), j)
        refresh = 0.0
        while not self.stopping:
            self.apply_control()
            if now() >= refresh or self.resource_dirty:
                self.refresh_resources()
                refresh = now() + 5.0
            with self.lock:
                while (selected := self.select_job()) is not None:
                    group = self.fork_group(selected.entry)
                    if group in self.fork_pending:
                        self.schedule_template(group)
                        continue
                    kind = selected.demand.kind
                    for idx in range(1, len(self.jobs()) + 1):
                        vm = self.machine_name(kind, idx)
                        if (
                            vm not in self.allocations
                            and self.live_record(vm) is None
                            and not self.ops.exists(vm, selected.shape)
                        ):
                            break
                    else:
                        self.block_shape(
                            selected.shape, "no unused machine name"
                        )
                        continue
                    self.reserve_job(vm, selected.entry)
                    self.spawn(kind, idx, None)
                self.note_short()
                self.threads = [t for t in self.threads if t.is_alive()]
                if not self.threads:
                    pending = Counter(
                        job_shape(j)
                        for j in self.jobs()
                        if j["state"] == "pending"
                    )
                    blocked = {
                        s: self.unavailable[s]
                        for s in pending
                        if s in self.unavailable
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
                        break
            self.changed.wait(1)
            self.changed.clear()

    def apply_control(self) -> None:
        """Take the limits `--set` left in CONTROL: a raised limit starts
        slots at once; a lowered one lets the running jobs finish, and
        each slot over it then destroys its machine and stops."""
        path = self.qdir / CONTROL
        if self.stopping or not path.exists():
            return
        taking = self.qdir / f".{CONTROL}.applying"
        try:
            os.replace(path, taking)
            want = json.loads(taking.read_text())
            if not isinstance(want, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError) as e:
            self.log(f"ignoring {path}: {e}")
            return
        finally:
            taking.unlink(missing_ok=True)
        try:
            new = control_values(want)
        except ValueError as e:
            self.log(f"ignoring {path}: {e}")
            return
        changes = []
        with self.lock:
            for key, value in new.items():
                old = self.cfg.get(key)
                if key == "max_clusters" and old is None and not self.dynamic():
                    old = DEFAULT_MAX_CLUSTERS
                if value != old:
                    self.resource_dirty = True
                    changes.append(f"{key} {old} -> {value}")
                    self.cfg[key] = value
            if changes:
                self.save()
        if not changes:
            return
        self.log(f"--set: {', '.join(changes)}")
        if "disk_floor" in new and self.disk is not None:
            self.disk.floor = disk_floor.floor_of(self.cfg)
        for kind in suite_shape.KINDS:
            surplus = len(self.slots.get(kind, ())) - self.max_of(kind)
            if surplus > 0:
                self.log(
                    f"{surplus} {kind} machine(s) over the limit: each is "
                    "destroyed when its job ends"
                )
            n = 0 if self.dynamic() else self.fill_slots(kind)
            if n:
                self.log(f"starting {n} more {kind} slot(s)")

    def index_of(self, vm: str) -> int:
        for rec in reversed(self.state["vms"]):
            if rec["name"] == vm:
                return int(rec["index"])
        raise KeyError(vm)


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
        paused = paused_seconds(self.att, now())
        return float(self.att["started"] + self.limit + paused)

    def over_limit(self) -> bool:
        return now() > self.deadline()

    def verification_expired(self) -> bool:
        """Is the time up to have a timewarp run's end, or its stopped
        clock, confirmed?  Then the record says it was not."""
        deadline = (
            self.terminal_deadline
            if self.terminal_deadline is not None
            else self.deadline()
        )
        if now() <= deadline:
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
        self.lost_since = self.lost_since or now()
        if self.verification_expired():
            return "verification-failed"
        if now() - self.lost_since > q.lost_seconds:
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
            self.terminal_deadline = now() + TERMINAL_RECOVERY_SECONDS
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
        from .qemu_run import _read_meminfo_mb, watch_reserve

        reserve = watch_reserve(_read_meminfo_mb("MemTotal"))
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
                self.tick(now())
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
        t = now()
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


def template_shape(job: dict[str, Any]) -> str:
    """The shape of the machine *job*'s fork template is made on."""
    return (BASE_OF if job.get("fork_base") else "") + job_shape(job)


def template_disk_bytes(spec: dict[str, Any]) -> int:
    nodes, _, memory = suite_shape.size(spec)
    ram = memory if nodes == 1 else math.ceil(memory * 0.75)
    return (ram + 576 * nodes) * disk_floor.MIB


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
                attempts[name].update(killed_at=now(), disk_eviction=True)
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


def control_values(want: dict[str, Any]) -> dict[str, Any]:
    """The settings a CONTROL file (or `--set`) may change, checked:
    max_vms (1 or more), max_clusters (0 or more), disk_floor (a
    size)."""
    out: dict[str, Any] = {}
    for key in ("max_vms", "max_clusters"):
        if want.get(key) is None:
            continue
        v = want[key]
        if not isinstance(v, int) or isinstance(v, bool):
            raise ValueError(f"{key} must be a whole number")
        low = 1 if key == "max_vms" else 0
        if v < low:
            raise ValueError(f"{key} must be {low} or more")
        out[key] = v
    if want.get("resource_target") is not None:
        v = want["resource_target"]
        if (
            isinstance(v, bool)
            or not isinstance(v, (float, int))
            or not 0 < v <= 100
        ):
            raise ValueError(
                "resource_target must be greater than 0 and at most 100"
            )
        out["resource_target"] = float(v)
    if want.get("disk_floor") is not None:
        try:
            disk_floor.parse_size(want["disk_floor"])
        except disk_floor.SizeError as e:
            raise ValueError(f"disk_floor: {e}") from None
        out["disk_floor"] = str(want["disk_floor"])
    return out


class Retire(Exception):
    """A worker slot over its kind's limit, lowered by --set, while it
    waited to make a machine: the slot stops rather than make it."""


class NoWork(Exception):
    """A machine whose create waited has no job left to run: it is not
    made (Queue.still_wanted)."""


class NotOurs(RuntimeError):
    """The VM name belongs to a VM this queue did not make, or one it
    could not destroy."""


def subname(name: str) -> str:
    return suite_plan.subtest_name(name)


def result_entries(
    dest: Path, *, timewarp: bool = False
) -> Iterator[dict[str, Any]]:
    paths = (
        suite_run._discover_results(dest)[0]
        if timewarp
        else suite_run._results_files(dest)
    )
    for path in paths:
        for suite in suite_run.read_results(path):
            for row in suite["subtests"]:
                yield {
                    "suite": suite["name"],
                    **row,
                    "name": subname(row["name"]),
                }


def result_rows(
    dest: Path, *, timewarp: bool = False, nested: bool = False
) -> list[tuple[str, str | None]]:
    """(subtest, status) for every row of the results under *dest*, with
    *nested* those of the inner suite alone."""
    return [
        (t["name"], t.get("status"))
        for t in result_entries(dest, timewarp=timewarp)
        if not nested or t.get("within")
    ]


def collected_done(dest: Path) -> tuple[bool, int | None]:
    """Whether the copy holds the run's done file, and its rc.  The
    file is written after the suite ends, so a copy that has it has
    every result."""
    try:
        text = (dest / "done").read_text(errors="replace")
    except OSError:
        return False, None
    m = re.match(r"rc=(-?\d+)", text.strip())
    return True, int(m[1]) if m else None


def random_seed(cfg: dict[str, Any]) -> int | None:
    """The queue's --random-order seed, or None for file order."""
    ro = cfg.get("random_order")
    return int(ro["seed"]) if ro else None


def run_order(
    cfg: dict[str, Any], job: dict[str, Any], tests: list[str] | None
) -> list[str] | None:
    """*tests* in the order the job's run takes them: file order, or the
    queue's random order (the same for a retry's fewer subtests)."""
    seed = random_seed(cfg)
    if seed is None or tests is None:
        return tests
    if planned := job.get("order"):
        chosen = set(tests)
        return [t for t in planned if t in chosen]
    return random_order.order(seed, job["suite"], tests)


def job_order_record(
    cfg: dict[str, Any], job: dict[str, Any], tests: list[str] | None
) -> dict[str, Any]:
    """What a job's run keeps as random_order.RECORD_FILE.  Its replay
    is one `suite run` of the job's subtests, which gives them the same
    order."""
    seed = random_seed(cfg)
    assert seed is not None
    planned = run_order(cfg, job, tests)
    replay = None
    # `suite run` cannot order the subtests of an inner suite.
    if tests and "outer" not in job:
        replay = shlex.join(
            [
                "ltvm",
                "suite",
                "run",
                "VM",
                job["suite"],
                "--only",
                " ".join(tests),
                "--random-seed",
                str(seed),
            ]
        )
    return random_order.record(seed, job["suite"], planned, replay)


def retry_exclusions(job: dict[str, Any], only: list[str] | None) -> list[str]:
    """Siblings a retry's bare number would include from the original job."""
    selected = set(only or [])
    bare = {
        t for t in selected if t[:1].isdigit() and t == suite_plan.basetest(t)
    }
    return [
        t
        for t in job.get("tests") or []
        if t not in selected and suite_plan.basetest(t) in bare
    ]


# -- resume --------------------------------------------------------------


def prepare_resume(q: Queue) -> None:
    """Put the state of a dead runner right: an assigned job back to
    pending; a running job followed if its VM is still the queue's and
    the run is there, or the VM does not answer (it may be in kdump, and
    following it saves the crash); else pending again (not counted as an
    attempt); and every other VM of the queue it left destroyed."""
    for rec in q.state["vms"]:
        child = rec.pop("child", None)
        if child and stop_child(child):
            q.log(
                f"{rec['name']}: stopped the last runner's ltvm "
                f"(process group {child['pid']})"
            )
    keep: set[str] = set()
    adopted_clock = False
    for job in q.jobs():
        if job["state"] == "assigned":
            job["state"], job["vm"] = "pending", None
        elif job["state"] == "running":
            vm = job.get("vm")
            att = job["attempts"][-1] if job["attempts"] else None
            cap = int(job.get("max_attempts") or MAX_ATTEMPTS)
            if att and att.get("verdict") and cap < MAX_ATTEMPTS:
                # The last runner judged this attempt and died before
                # it settled the job.  Its one attempt stands.
                ok = att["verdict"] in ("done", "skip")
                job["state"], job["vm"] = ("done" if ok else "failed"), None
                q.log(f"{job['id']}: its attempt ended {att['verdict']}")
                continue
            alive = False
            if vm and att and q.ops.owned(vm, q.shape_of(vm)):
                if att.get("paused_at") is not None:
                    # The last runner's watcher paused it and died.
                    if not q.ops.resume(vm, q.shape_of(vm)):
                        die(
                            f"{vm}: could not resume the previous runner's paused guest"
                        )
                    att.pop("paused_at", None)
                    q.log(f"{vm}: resumed after the last runner")
                try:
                    st = q.ops.status(vm, att["run_id"])
                except Unreachable:
                    alive = True
                else:
                    alive = st is not None
                    if st is not None and st.state == "done":
                        att["seen_done"] = {"rc": st.rc}
                        if st.rebooted:
                            att["rebooted"] = list(st.rebooted)
            if alive and vm:
                if att is not None and att.get("timewarp_requested"):
                    att["clock_stop_requested"] = True
                    adopted_clock = True
                    q.log(
                        f"{vm}: stopping adopted timewarp run {att['run_id']}"
                    )
                keep.add(vm)
                continue
            if att:
                job["attempts"].pop()
            job["state"], job["vm"] = "pending", None
            q.log(f"{job['id']}: its VM or run is gone; pending again")
    if not q.save() and adopted_clock:
        print(
            "warning: adopted timewarp stop intent was not saved; "
            "the resumed queue will stop the run",
            file=sys.stderr,
            flush=True,
        )
    for rec in list(q.state["vms"]):
        if rec["destroyed"] is None and rec["name"] not in keep:
            shape = str(rec.get("shape") or "single")
            if q.ops.owned(rec["name"], shape):
                if rec.get("crash_error"):
                    die(
                        f"{rec['name']}: save the dump and destroy the VM before resuming"
                    )
                q.log(f"{rec['name']}: left by the last runner; destroying")
                q.tear_down(rec["name"], shape)
            elif q.ops.exists(rec["name"], shape):
                rec["destroyed"] = rec.get("up") or rec["created"]
                rec["result"] = "not ours"
            else:
                rec["destroyed"] = rec.get("up") or rec["created"]
                rec["result"] = "gone"
    q.save()


# -- summary -------------------------------------------------------------


def job_results(qdir: Path, job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each subtest's last word over the job's attempts.  In a job of an
    inner suite, the outer suite's rows are keyed SUITE/NAME."""
    out: dict[str, dict[str, Any]] = {}
    nested = "outer" in job
    # Siblings a job excluded (--only 75 --except 75a) are recorded as
    # skipped; they are another job's.
    others = set(job.get("except") or []) - set(job.get("tests") or [])
    protected: set[str] = set()
    for att in job["attempts"]:
        excluded = others | set(retry_exclusions(job, att.get("only")))
        if att.get("dest") and (
            not att.get("timewarp_requested") or not att.get("collection_error")
        ):
            dest = qdir / att["dest"]
            files = (
                suite_run._discover_results(dest)[0]
                if att.get("timewarp_requested")
                else suite_run._results_files(dest)
            )
            for p in files:
                for s in suite_run.read_results(p):
                    for t in s["subtests"]:
                        name = subname(t["name"])
                        label = s["name"]
                        if nested and t.get("within"):
                            label = suite_label(job)
                        elif nested:
                            name = f"{label}/{name}"
                        if name in excluded:
                            continue
                        if name in protected and t.get("status") in (
                            "PASS",
                            "SKIP",
                        ):
                            continue
                        if t.get("status") or name not in out:
                            out[name] = {
                                "suite": label,
                                **t,
                                "job": job["id"],
                            }
                        if (
                            att.get("timewarp_requested")
                            and att.get("verdict") == "cleanup-failed"
                            and t.get("status") not in (None, "PASS", "SKIP")
                        ):
                            protected.add(name)
        if (stopped := att.get("interrupted")) and out.get(stopped, {}).get(
            "status", True
        ):
            out[stopped] = {
                "suite": suite_label(job),
                "name": f"test_{stopped}",
                "status": None,
                "error": f"guest run {att['verdict']} after this subtest started",
                "job": job["id"],
            }
    return out


def not_run(
    job: dict[str, Any], results: dict[str, dict[str, Any]]
) -> list[str]:
    """Planned subtests with no result at all: the suite stopped early,
    or a retry began past them.  A finished run leaves every planned
    subtest a result, a skip included."""
    if job["state"] not in ("done", "failed") or job.get("tests") is None:
        return []
    skipped: set[str] = set()
    if job["attempts"] and job["attempts"][-1].get("verdict") == "skip":
        skipped.update(job["attempts"][-1].get("only") or job["tests"])
    return [t for t in job["tests"] if t not in results and t not in skipped]


def outer_result(
    job: dict[str, Any], results: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """What a job of an inner suite says of the outer subtest: its own
    row, but FAIL when anything inside failed, since sanity-compr's
    sanityn returns 0 whatever happened.  None before the job has run."""
    missing = not_run(job, results)
    label = job_label(job, results, missing)
    if label in ("pending", "running", "not run"):
        return None
    test = job["outer"]["subtest"]
    row = {
        "suite": job["outer"]["suite"],
        "name": f"test_{test}",
        "job": job["id"],
        "status": "PASS",
        **results.get(suite_label(job), {}),
    }
    bad = [
        n
        for n, r in results.items()
        if "/" not in n and r.get("status") not in ("PASS", "SKIP")
    ] + missing
    if bad:
        row.update(status="FAIL", error=f"failed inside: {' '.join(bad)}")
    elif label == "skip":
        row["status"] = "SKIP"
    elif label != "pass" and row["status"] in ("PASS", "SKIP"):
        row.update(status="FAIL", error=f"its job ended with {label}")
    return row


def outer_results(
    jobs: list[dict[str, Any]],
    results: dict[str, dict[str, dict[str, Any]]],
    excluded: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Each outer subtest over the jobs its inner suite was cut into (one
    entry per suite, environment and subtest)."""
    parts: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for job in jobs:
        if "outer" in job:
            key = (suite_label(job), *sorted(job.get("env") or []))
            parts.setdefault(key, []).append(job)
    out = []
    for mine in parts.values():
        rows = [outer_result(j, results[j["id"]]) for j in mine]
        ran = [r for r in rows if r]
        bad = [r for r in ran if r["status"] not in ("PASS", "SKIP")]
        tags = {j.get("tag") for j in mine}
        broken = [
            f"failed before the run: {x['subtest']}"
            for x in excluded
            if x["status"] == "FAIL" and x["tag"] in tags
        ]
        if bad or broken:
            status = "FAIL"
        elif len(ran) < len(rows):
            status = "not run"
        elif all(r["status"] == "SKIP" for r in ran):
            status = "SKIP"
        else:
            status = "PASS"
        out.append(
            {
                **mine[0]["outer"],
                "env": mine[0].get("env") or [],
                "shape": job_shape(mine[0]),
                "inner_suite": mine[0]["suite"],
                "status": status,
                "duration": sum(
                    int(r["duration"])
                    for r in ran
                    if str(r.get("duration", "")).isdigit()
                ),
                "error": "; ".join(
                    dict.fromkeys(
                        [
                            str(r.get("error") or r["status"] or "unfinished")
                            for r in bad
                        ]
                        + broken
                    )
                ),
                "jobs": [j["id"] for j in mine],
                "failed_jobs": [r["job"] for r in bad],
            }
        )
    return out


def job_label(
    job: dict[str, Any],
    results: dict[str, dict[str, Any]],
    missing: list[str] | None = None,
) -> str:
    if not job["attempts"]:
        return "not run" if job["state"] != "pending" else "pending"
    last = job["attempts"][-1]["verdict"]
    if job["state"] == "running":
        return "running"
    if any(a.get("uncollected_failure") for a in job["attempts"]):
        return "fail"
    if last in ("done", "skip"):
        bad = missing or any(
            not r.get("status") or r["status"] not in ("PASS", "SKIP")
            for r in results.values()
        )
        if bad:
            return "fail"
        return "skip" if last == "skip" else "pass"
    return str(last)


def _default_size(cfg: dict[str, Any], shape: str) -> tuple[int, int, int]:
    """Nodes, vCPUs and MB of *shape* as the queue's config defines it,
    for a VM whose own size was not recorded."""
    spec = (cfg.get("shapes") or {}).get(shape)
    if not spec:
        spec = (
            suite_shape.cluster_default(cfg)
            if shape == suite_shape.CLUSTER
            else suite_shape.single_default(cfg)
        )
    return suite_shape.size(spec)


def placed_skip(job: dict[str, Any], r: dict[str, Any]) -> bool:
    """A skip of a subtest the split file put on this job's shape, for
    a reason other than the run's own exclusions: the shape may be too
    small for it."""
    return (
        bool(job.get("placed"))
        and r.get("status") == "SKIP"
        and not _EXCLUDED_SKIP.match(str(r.get("error") or ""))
    )


# Why a queue failed (summary.json's fail_reasons).
JOB_FAILED = "a job failed"
PLACED_SKIPPED = "a subtest skipped on the shape it was placed on"
MANDATORY_UNMET = "mandatory subtest not passed"


def mandatory_report(
    qdir: Path,
    state: dict[str, Any],
    results: dict[str, dict[str, dict[str, Any]]] | None = None,
    job: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Each mandatory subtest's outcome (suite_require's report) in
    every queued selection that runs it, only *job*'s with *job*, and
    those that do not meet the queue's --require; None for a queue
    without mandatory subtests.  *results* is job_results by job id."""
    rec = must_run_record(state)
    if not rec:
        return None
    mode = (state.get("config") or {}).get(
        "require"
    ) or suite_require.DEFAULT_MODE
    cache = dict(results or {})
    tests: list[dict[str, Any]] = []
    for m in rec.get("subtests", ()):
        name = m["subtest"]
        for tag in m.get("jobs") or []:
            runs = [
                j
                for j in state["jobs"]
                if j.get("tag", j["suite"]) == tag
                and (
                    j.get("tests") is None
                    or name in j["tests"]
                    or runs_outer(j, m["suite"], name)
                )
            ]
            if job is not None and all(j is not job for j in runs):
                continue
            rows = []
            for j in runs:
                if j["id"] not in cache:
                    cache[j["id"]] = job_results(qdir, j)
                if runs_outer(j, m["suite"], name):
                    if row := outer_result(j, cache[j["id"]]):
                        rows.append(row)
                elif name in cache[j["id"]]:
                    rows.append(cache[j["id"]][name])
            entry = suite_require.outcome(name, rows)
            if not rows and any(
                j["attempts"] and j["attempts"][-1].get("verdict") == "skip"
                for j in runs
            ):
                entry.update(
                    result=suite_require.SKIPPED,
                    reason="the suite skipped itself",
                )
            elif not rows:
                entry["reason"] = "no result: its job did not reach it"
            tests.append(
                {
                    "suite": m["suite"],
                    "tag": tag,
                    **entry,
                    "jobs": [j["id"] for j in runs],
                    "why": m.get("reasons") or [],
                }
            )
    if job is None:
        excluded = (state.get("config") or {}).get("header_exclusions", ())
        for wanted in rec.get("not_planned", ()):
            for row in excluded:
                if (
                    row["suite"] != wanted["suite"]
                    or row["subtest"] != wanted["name"]
                ):
                    continue
                entry = suite_require.outcome(
                    row["subtest"],
                    [{"status": row["status"], "error": row["reason"]}],
                )
                tests.append(
                    {
                        "suite": row["suite"],
                        "tag": row["tag"],
                        **entry,
                        "jobs": [],
                        "why": wanted.get("reasons") or [],
                    }
                )
    if not tests:
        return None
    report = {"require": mode, **suite_require.tally(tests)}
    report["unmet"] = suite_require.unmet(report, mode)
    return report


def runs_outer(job: dict[str, Any], suite: str, test: str) -> bool:
    """Is the job a share of *suite*'s *test*, which runs a suite?"""
    return job.get("outer") == {"suite": suite, "subtest": test}


def mandatory_line(m: dict[str, Any]) -> str:
    return f"{m['tag']} {suite_require.describe(m)}"


def _order_check(qdir: Path, att: dict[str, Any]) -> dict[str, Any]:
    """A random-order attempt's check of its order, for the summary."""
    if not att.get("dest"):
        return {}
    rep = random_order.report(qdir / att["dest"])
    if rep is None:
        return {}
    keep = ("applied", "matches", "planned", "started", "hook")
    return {"random_order": {k: rep[k] for k in keep if k in rep}}


def summarize(qdir: Path, state: dict[str, Any]) -> dict[str, Any]:
    suites: dict[str, dict[str, Any]] = {}
    jobs_out: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    placed_skips: list[dict[str, Any]] = []
    check_placed = bool((state.get("config") or {}).get("placed_skips_fail"))
    busy: dict[str, float] = {}
    results: dict[str, dict[str, dict[str, Any]]] = {}

    def bucket(
        tag: str, suite: str, shape: str, env: list[str]
    ) -> dict[str, Any]:
        return suites.setdefault(
            tag,
            {
                "suite": suite,
                "env": env,
                "shape": shape,
                "pass": 0,
                "fail": 0,
                "skip": 0,
                "unfinished": 0,
                "not_run": 0,
                "jobs": 0,
                "jobs_failed": 0,
            },
        )

    for job in state["jobs"]:
        res = results[job["id"]] = job_results(qdir, job)
        missing = not_run(job, res)
        label = job_label(job, res, missing)
        tag = job.get("tag", job["suite"])
        s = bucket(tag, suite_label(job), job_shape(job), job["env"])
        s["jobs"] += 1
        if label not in ("pass", "fail", "skip"):
            s["jobs_failed"] += 1
        for name, r in res.items():
            st = r.get("status")
            if "outer" in job and name == suite_label(job):
                continue  # outer_results
            if name.rpartition("/")[2] in FRAMEWORK_STEPS and st in (
                "PASS",
                "SKIP",
            ):
                continue
            if not st:
                s["unfinished"] += 1
                failures.append({**r, "status": "unfinished"})
            elif st == "PASS":
                s["pass"] += 1
            elif st == "SKIP":
                s["skip"] += 1
                if check_placed and placed_skip(job, r):
                    placed_skips.append(
                        {
                            "suite": suite_label(job),
                            "name": name,
                            "shape": job_shape(job),
                            "error": r.get("error", ""),
                            "job": job["id"],
                        }
                    )
            else:
                s["fail"] += 1
                failures.append(r)
        for att in job["attempts"]:
            if att.get("uncollected_failure"):
                s["fail"] += 1
                failures.append(
                    {
                        "suite": suite_label(job),
                        "name": f"run {att['run_id']}",
                        "status": "results unavailable",
                        "error": f"completed with rc={att.get('rc')}",
                        "job": job["id"],
                    }
                )
        if check_placed and job.get("placed") and label == "skip":
            # The suite skipped itself before any subtest (too few
            # clients for it, say): every placed subtest went unrun.
            placed_skips.append(
                {
                    "suite": suite_label(job),
                    "name": " ".join(job.get("tests") or []) or "(suite)",
                    "shape": job_shape(job),
                    "error": "the suite skipped itself",
                    "job": job["id"],
                }
            )
        s["not_run"] += len(missing)
        for t in missing:
            failures.append(
                {
                    "suite": suite_label(job),
                    "name": f"test_{t}",
                    "status": "not run",
                    "job": job["id"],
                }
            )
        wall = 0.0
        for att in job["attempts"]:
            if att.get("ended"):
                took = att["ended"] - att["started"]
                wall += took
                sh = str(att.get("shape") or job_shape(job))
                busy[sh] = busy.get(sh, 0.0) + took
        jobs_out.append(
            {
                "id": job["id"],
                "suite": suite_label(job),
                "shape": job_shape(job),
                "result": label,
                "state": job["state"],
                "est_s": job["est"],
                "wall_s": round(wall),
                "evictions": int(job.get("evictions") or 0),
                "attempts": [
                    {
                        "vm": a["vm"],
                        "verdict": a["verdict"],
                        "wall_s": (
                            round(a["ended"] - a["started"])
                            if a.get("ended")
                            else None
                        ),
                        "paused_s": a.get("paused_s") or 0,
                        "dir": a.get("dest") or a.get("diagnostics"),
                        **(
                            {"run_id": a["run_id"], "rc": a.get("rc")}
                            if a.get("uncollected_failure")
                            else {}
                        ),
                        **(
                            {"collection_error": a["collection_error"]}
                            if a.get("collection_error")
                            else {}
                        ),
                        **(
                            {"cleanup_unconfirmed": True}
                            if a.get("cleanup_unconfirmed")
                            else {}
                        ),
                        **(
                            {"timewarp_requested": True}
                            if a.get("timewarp_requested")
                            else {}
                        ),
                        **(
                            {"timewarp": a["timewarp"]}
                            if "timewarp" in a
                            else {}
                        ),
                        **(
                            {"lost_s": a["lost_s"]}
                            if a.get("verdict") == "evicted"
                            else {}
                        ),
                        **(
                            {"mount_state": a["mount_state"]}
                            if a.get("mount_state")
                            else {}
                        ),
                        **({"start": a["start"]} if a.get("start") else {}),
                        **_order_check(qdir, a),
                    }
                    for a in job["attempts"]
                ],
            }
        )
    cfg = state.get("config") or {}
    excluded = cfg.get("header_exclusions") or []
    for row in excluded:
        outcome = row["status"].lower()
        info = bucket(row["tag"], row["suite"], row["shape"], [])
        info[outcome] += 1
        if outcome == "fail":
            failures.append(
                {
                    "suite": row["suite"],
                    "name": f"test_{row['subtest']}"
                    if row["subtest"] != "(suite)"
                    else "(suite)",
                    "status": "FAIL",
                    "error": row["reason"],
                    "job": "pre-run",
                }
            )
    outers = outer_results(state["jobs"], results, excluded)
    for o in outers:
        # Beside the outer suite's other subtests, if any ran.
        tag = next(
            (
                j.get("tag", j["suite"])
                for j in state["jobs"]
                if j["suite"] == o["suite"]
                and "outer" not in j
                and j["env"] == o["env"]
            ),
            suite_plan.SuiteSpec(o["suite"], o["env"]).tag,
        )
        info = bucket(tag, o["suite"], o["shape"], o["env"])
        kind = {"not run": "not_run"}.get(o["status"], o["status"].lower())
        info[kind] += 1
        if o["status"] == "FAIL":
            failures.append(
                {
                    **o,
                    "name": f"test_{o['subtest']}",
                    "job": ", ".join(o["failed_jobs"]) or "pre-run",
                }
            )
    mandatory = mandatory_report(qdir, state, results)
    for j in jobs_out:
        mine = [
            m
            for m in (mandatory or {}).get("tests", [])
            if j["id"] in m["jobs"]
        ]
        if mine:
            j["mandatory"] = mine
    t_end = state.get("finished") or now()
    cost = _cost(state, busy, t_end)
    started = state.get("started")
    out: dict[str, Any] = {
        "memory_watch": _watch_summary(state, busy),
        "queue_dir": str(qdir),
        "wall_s": round(t_end - started) if started else None,
        "suites": list(suites.values()),
        "slow_left_out": [
            f"{suite_label(job)} {name.removeprefix('test_')}"
            for job in state["jobs"]
            for name, r in results[job["id"]].items()
            if r.get("status") == "SKIP"
            and str(r.get("error") or "").startswith("skipping SLOW test ")
        ],
        "suite_tags": list(suites),
        "jobs": jobs_out,
        "failures": [
            {
                "suite": f["suite"],
                "name": f["name"],
                "status": f["status"],
                "duration": f.get("duration"),
                "error": f.get("error", ""),
                "job": f["job"],
            }
            for f in failures
        ],
        "placed_skips": placed_skips,
        "mount_state_changes": [
            {
                "job": j["id"],
                "vm": a["vm"],
                "changed": a["mount_state"]["changed"],
                "suspects": a["mount_state"].get("suspects") or [],
            }
            for j in state["jobs"]
            for a in j["attempts"]
            if (a.get("mount_state") or {}).get("changed")
        ],
        "cost": cost,
    }
    if outers:
        out["nested"] = outers
    snaps = _snapshot_summary(state)
    if snaps:
        out["snapshots"] = snaps
    ro = (state.get("config") or {}).get("random_order")
    if ro:
        checks = [
            (j["id"], a["random_order"])
            for j in jobs_out
            for a in j["attempts"]
            if "random_order" in a
        ]
        out["random_order"] = {
            **ro,
            "attempts_checked": len(checks),
            "not_as_planned": sorted(
                {jid for jid, c in checks if not c["matches"]}
            ),
        }
    if state.get("dial"):
        out["dial"] = state["dial"]
    must_run = must_run_record(state)
    if must_run:
        out["must_run"] = must_run
    if mandatory:
        out["mandatory"] = mandatory
    reasons = []
    if any(row["status"] == "FAIL" for row in excluded) or not all(
        j["result"] in ("pass", "skip") for j in jobs_out
    ):
        reasons.append(JOB_FAILED)
    if placed_skips:
        reasons.append(PLACED_SKIPPED)
    if mandatory and mandatory["unmet"]:
        reasons.append(MANDATORY_UNMET)
    out["result"] = "fail" if reasons else "pass"
    out["fail_reasons"] = reasons
    preflight = []
    for job in state["jobs"]:
        for attempt in job["attempts"]:
            if not attempt.get("dest"):
                continue
            report = qdir / attempt["dest"] / ltsh_preflight.REPORT
            if report.is_file():
                for line in report.read_text(errors="replace").splitlines():
                    parts = line.split("\t", 2)
                    if len(parts) == 3:
                        test, key, message = parts
                        preflight.append(
                            {
                                "job": job["id"],
                                "suite": suite_label(job),
                                "subtest": test,
                                "field": key,
                                "message": message,
                            }
                        )
    if preflight:
        out["header_preflight"] = preflight
        if cfg.get("verbose_exclusions"):
            out["verbose_exclusions"] = True
    if excluded:
        out["excluded"] = excluded
        if cfg.get("verbose_exclusions"):
            out["verbose_exclusions"] = True
    if cfg.get("image_lustre"):
        out["image_lustre"] = cfg["image_lustre"]
    if cfg.get("interop"):
        out["interop"] = {
            **cfg["interop"],
            "client_tree": cfg.get("lustre_tree"),
            "client_target": cfg.get("target"),
            "client_kernel": cfg.get("kernel"),
        }
    return out


def _snapshot_summary(state: dict[str, Any]) -> dict[str, Any] | None:
    """How the attempts of a --snapshots queue started, and what the
    snapshots and restores took."""
    if not (state.get("config") or {}).get("snapshots"):
        return None
    starts: dict[str, int] = {}
    restore_s: list[float] = []
    for j in state["jobs"]:
        for a in j["attempts"]:
            st = a.get("start") or {}
            how = str(st.get("from") or "unknown")
            starts[how] = starts.get(how, 0) + 1
            if st.get("restore_s") is not None:
                restore_s.append(float(st["restore_s"]))
    taken = [r["snapshot"] for r in state["vms"] if r.get("snapshot")]
    off = {
        r["name"]: r["snapshot_off"]
        for r in state["vms"]
        if r.get("snapshot_off")
    }

    def mean(xs: list[float]) -> float | None:
        return round(sum(xs) / len(xs), 1) if xs else None

    return {
        "starts": starts,
        "taken": len(taken),
        "mount_s": mean([float(t.get("mount_s") or 0) for t in taken]),
        "save_s": mean([float(t.get("save_s") or 0) for t in taken]),
        "bytes": mean([float(t.get("bytes") or 0) for t in taken]),
        "restores": len(restore_s),
        "restore_s": mean(restore_s),
        "restore_max_s": max(restore_s) if restore_s else None,
        "without": off,
    }


def _watch_summary(
    state: dict[str, Any], busy: dict[str, float]
) -> dict[str, Any] | None:
    """Evictions and pauses, and the test work they cost: an evicted
    attempt's run, less its time paused, is run again; a pause holds
    the machine with its job stopped."""
    atts = [a for j in state["jobs"] for a in j["attempts"]]
    events = state.get("watch_events") or []
    if not events and not any(
        a.get("verdict") == "evicted" or a.get("pauses") for a in atts
    ):
        return None
    test_s = sum(busy.values())
    lost = sum(
        float(a.get("lost_s") or 0)
        for a in atts
        if a.get("verdict") == "evicted"
    )
    paused = sum(float(a.get("paused_s") or 0) for a in atts)
    kinds: dict[str, int] = {}
    for e in events:
        key = f"{e['kind']}_{e['what']}"
        kinds[key] = kinds.get(key, 0) + 1
    return {
        "evictions": sum(1 for a in atts if a.get("verdict") == "evicted"),
        "pauses": sum(int(a.get("pauses") or 0) for a in atts),
        "evicted_work_s": round(lost),
        "paused_s": round(paused),
        "test_s": round(test_s),
        "evicted_share": round(lost / test_s, 4) if test_s else None,
        "actions": kinds,
    }


def _cost(
    state: dict[str, Any], busy: dict[str, float], t_end: float
) -> dict[str, Any]:
    """Machine time per shape and in all.  A machine costs from QEMU's
    start (the first node's, on a cluster) to its destroy; before it,
    create waited for host memory, or failed.  vm_hours counts each
    node (a 4-node cluster's hour is 4 VM-hours), vcpu_hours and
    gb_hours the guests' vCPUs and RAM summed over its nodes; busy,
    setup and idle are shares of the machine's own time."""
    cfg = state.get("config") or {}
    keys = (
        "machine",
        "vm",
        "vcpu",
        "mb",
        "setup",
        "wait",
        "busy",
    )
    per: dict[str, dict[str, float]] = {}
    made: dict[str, list[int]] = {}

    def acc(shape: str) -> dict[str, float]:
        return per.setdefault(shape, {k: 0.0 for k in keys})

    by_reason: dict[str, dict[str, float]] = {}
    for rec in state["vms"]:
        shape = str(rec.get("shape") or "single")
        nodes = int(rec.get("nodes") or 1)
        m = made.setdefault(shape, [0, 0])
        m[0] += 1
        m[1] += nodes
        a = acc(shape)
        end = rec["destroyed"] or t_end
        born = rec.get("booted") or (rec["up"] and rec["created"])
        if not born:
            continue
        waited = max(0.0, born - rec["created"])
        a["wait"] += waited
        r = by_reason.setdefault(shape, {})
        waits = rec.get("waits")
        if waits is None:
            r["unknown"] = r.get("unknown", 0.0) + waited
        else:
            for reason, secs in waits.items():
                r[reason] = r.get(reason, 0.0) + float(secs)
            rest = waited - sum(float(v) for v in waits.values())
            if rest > 0:
                r["create"] = r.get("create", 0.0) + rest
        life = max(0.0, end - born)
        a["machine"] += life
        a["vm"] += life * nodes
        a["setup"] += max(0.0, (rec["up"] or end) - born)
        _, vcpus, mb = _default_size(cfg, shape)
        a["vcpu"] += life * float(rec["vcpus"] or vcpus)
        a["mb"] += life * float(rec["mem"] or mb)
    for shape, b in busy.items():
        acc(shape)["busy"] += b

    def out(
        a: dict[str, float], m: list[int], why: dict[str, float]
    ) -> dict[str, Any]:
        return {
            "machines_made": m[0],
            "vms_made": m[1],
            "machine_hours": round(a["machine"] / 3600, 3),
            "vm_hours": round(a["vm"] / 3600, 3),
            "vcpu_hours": round(a["vcpu"] / 3600, 3),
            "gb_hours": round(a["mb"] / 1024 / 3600, 3),
            "busy_hours": round(a["busy"] / 3600, 3),
            "setup_hours": round(a["setup"] / 3600, 3),
            "idle_hours": round(
                max(0.0, a["machine"] - a["busy"] - a["setup"]) / 3600, 3
            ),
            "busy_share": (
                round(a["busy"] / a["machine"], 3) if a["machine"] else None
            ),
            # All of the wait before boot, whatever held it, as
            # wait_hours_by_reason splits it.
            "memory_wait_hours": round(a["wait"] / 3600, 3),
            "wait_hours_by_reason": {
                k: round(v / 3600, 3) for k, v in why.items() if v > 0
            },
        }

    total = {k: sum(a[k] for a in per.values()) for k in keys}
    m_total = [
        sum(m[0] for m in made.values()),
        sum(m[1] for m in made.values()),
    ]
    why_total: dict[str, float] = {}
    for r in by_reason.values():
        for k, v in r.items():
            why_total[k] = why_total.get(k, 0.0) + v
    cost = out(total, m_total, why_total)
    cost["shapes"] = {
        shape: out(a, made.get(shape, [0, 0]), by_reason.get(shape, {}))
        for shape, a in per.items()
    }
    return cost


def _cost_line(label: str, c: dict[str, Any]) -> str:
    share = (
        f"{c['busy_share'] * 100:.0f}%" if c["busy_share"] is not None else "-"
    )
    over = (
        f"{c['vms_made']} VMs"
        if c["vms_made"] == c["machines_made"]
        else f"{c['machines_made']} machine"
        f"{'' if c['machines_made'] == 1 else 's'}, {c['vms_made']} VMs"
    )
    return (
        f"  {label:<10} {c['vm_hours']:.2f} VM-h over {over}: "
        f"{c['vcpu_hours']:.2f} vCPU-h, {c['gb_hours']:.2f} GB-h; "
        f"busy {share} (create+deploy {c['setup_hours']:.2f} h, "
        f"idle {c['idle_hours']:.2f} h of {c['machine_hours']:.2f} h)"
    )


def print_summary(summary: dict[str, Any]) -> None:
    print_exclusions(
        summary.get("excluded", []),
        {j["suite"] for j in summary["jobs"]},
        verbose=bool(summary.get("verbose_exclusions")),
    )
    print(
        f"queue {summary['queue_dir']}: {len(summary['jobs'])} jobs, "
        f"wall {_fmt(summary['wall_s'])}"
    )
    if preflight := summary.get("header_preflight"):
        print(f"  {len(preflight)} deployed-header preflight warnings")
        if summary.get("verbose_exclusions"):
            for row in preflight:
                print(
                    f"  {row['suite']} {row['subtest']} {row['field']}: {row['message']}"
                )
    io = summary.get("interop")
    if io:
        sides = [
            f"{what} {io[key] or '?'}"
            for what, key in (
                ("servers", "server_version"),
                ("MDS", "mds_version"),
                ("OSS", "oss_version"),
                ("MGS", "mgs_version"),
                ("clients", "client_version"),
            )
            if key in io
        ]
        print(f"  interop: {', '.join(sides)}")
    print(
        f"  {'suite':<32} {'pass':>5} {'fail':>5} {'skip':>5} "
        f"{'unfin':>5} {'norun':>5}  jobs"
    )
    for tag, s in zip(summary["suite_tags"], summary["suites"]):
        bad = (
            f" ({s['jobs_failed']} did not finish)" if s["jobs_failed"] else ""
        )
        print(
            f"  {tag:<32} {s['pass']:>5} {s['fail']:>5} {s['skip']:>5} "
            f"{s['unfinished']:>5} {s['not_run']:>5}  {s['jobs']}{bad}"
        )
    if slow := summary.get("slow_left_out"):
        print(f"  left out without --slow: {', '.join(slow)}")
    print(f"  {'job':<32} {'result':<12} {'est':>7} {'wall':>7}  machine")
    for j in summary["jobs"]:
        vms = ",".join(a["vm"] for a in j["attempts"]) or "-"
        print(
            f"  {j['id']:<32} {j['result']:<12} {_fmt(j['est_s']):>7} "
            f"{_fmt(j['wall_s']):>7}  {vms}"
        )
    for f in summary["failures"]:
        print(
            f"  {f['status']} {f['suite']} {f['name']} "
            f"({f.get('duration') or '?'}s, {f['job']}): {f['error']}"
        )
    placed = summary.get("placed_skips") or []
    if placed:
        print(
            f"  {len(placed)} subtests skipped on the shape the subtests "
            f"file put them on (an error: the shape may be too small)"
        )
    for f in placed:
        print(
            f"  SKIP@{f['shape']} {f['suite']} {f['name']} ({f['job']}): "
            f"{f['error']}"
        )
    mand = summary.get("mandatory")
    if mand:
        c = mand["counts"]
        print(
            f"  mandatory: {c['passed']} of {len(mand['tests'])} passed "
            f"(--require {mand['require']})"
        )
        unmet = mand["unmet"]
        for m in mand["not_passed"]:
            loud = (
                "MANDATORY NOT PASSED"
                if m in unmet
                else "warning: mandatory subtest not passed"
            )
            print(f"  {loud}: {mandatory_line(m)}; {'; '.join(m['why'])}")
    sn = summary.get("snapshots")
    for m in summary.get("mount_state_changes") or []:
        left = "; ".join(
            f"{c['name']} {c['was']} to {c['now']}" for c in m["changed"]
        )
        hint = f" (ltsh: {', '.join(m['suspects'])})" if m["suspects"] else ""
        after = (
            "the next job restored the snapshot"
            if sn and m["vm"] not in sn["without"]
            else "mount not reused"
        )
        print(f"  {m['job']} passed but left {left}{hint}; {after}")
    if sn:
        how = ", ".join(f"{n} {k}" for k, n in sorted(sn["starts"].items()))
        print(
            f"  snapshots: {sn['taken']} taken (mount {_fmt(sn['mount_s'])}, "
            f"save {_fmt(sn['save_s'])} each), {sn['restores']} restores "
            f"({_fmt(sn['restore_s'])} each); jobs started by {how}"
        )
        for name, why in sorted(sn["without"].items()):
            print(f"  {name} ran without a snapshot: {why}")
    c = summary["cost"]
    shapes = c.get("shapes") or {}
    if len(shapes) > 1:
        for name, sc in shapes.items():
            print(_cost_line(name, sc))
    print(_cost_line("total", c))
    w = summary.get("memory_watch")
    if w:
        share = (
            f", {w['evicted_share'] * 100:.1f}% of test time"
            if w["evicted_share"] is not None
            else ""
        )
        builds = w["actions"].get("build_kill", 0)
        print(
            f"  memory watch: {w['evictions']} evictions lost "
            f"{_fmt(w['evicted_work_s'])} of test work{share}; "
            f"{w['pauses']} pauses held jobs {_fmt(w['paused_s'])}"
            + (f"; {builds} builds killed" if builds else "")
        )
    if c["memory_wait_hours"]:
        why = c.get("wait_hours_by_reason") or {}
        parts = ", ".join(
            f"{h:.2f} h {wait_label(r)}"
            for r, h in sorted(why.items(), key=lambda w: -w[1])
        )
        print(
            f"  machines waited {c['memory_wait_hours']:.2f} h before "
            "boot (not counted)" + (f": {parts}" if parts else "")
        )
    d = summary.get("dial")
    if d:
        where = d.get("table") or (
            f"{Path(summary['queue_dir']) / 'summary.json'}, under "
            "dial.left_out_by"
        )
        print(
            f"  dial {d['pct']}%: {d['left_out']} subtests left out of this "
            f"run, listed in {where}"
        )
    ro = summary.get("random_order")
    if ro:
        off = ro["not_as_planned"]
        print(
            f"  random order: seed {ro['seed']}; "
            + (
                f"warning: {len(off)} job(s) did not run in the planned "
                f"order ({', '.join(off)})"
                if off
                else f"{ro['attempts_checked']} attempts ran in the planned order"
            )
        )
        print(f"  replay: {ro['replay']}")
    if summary.get("fail_reasons"):
        print(f"  result: fail ({'; '.join(summary['fail_reasons'])})")


# -- the command ---------------------------------------------------------


def try_runner_lock(directory: Path) -> Any:
    f = open(directory / LOCK, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


def _lock(qdir: Path) -> Any:
    """Record the runner identity for --stop while holding the lock."""
    f = try_runner_lock(qdir)
    if f is None:
        die(f"another runner is working on {qdir}")
    pid = os.getpid()
    f.seek(0)
    f.truncate()
    f.write(
        json.dumps(
            {"pid": pid, "start": proc_start(pid), "host": os.uname().nodename}
        )
        + "\n"
    )
    f.flush()
    return f


def runner_info(qdir: Path) -> dict[str, Any] | None:
    """Who holds the runner lock, as _lock wrote it."""
    try:
        info = json.loads((qdir / LOCK).read_text() or "null")
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) else None


class _Stopped(KeyboardInterrupt):
    """SIGTERM to the runner (`--stop`): handled as a Ctrl-C is."""


def _on_sigterm(signum: int, frame: Any) -> None:
    raise _Stopped()


def _weight_arg(value: float | None) -> float:
    if value is None:
        return 1.0
    if not (queue_share.MIN_WEIGHT <= value <= queue_share.MAX_WEIGHT):
        die(
            f"--weight must be from {queue_share.MIN_WEIGHT:g} to "
            f"{queue_share.MAX_WEIGHT:g}"
        )
    return float(value)


def _disk_floor_arg(value: str) -> str:
    try:
        disk_floor.parse_size(value)
    except disk_floor.SizeError as e:
        die(f"--disk-floor: {e}")
    return str(value)


def default_qdir() -> Path:
    return suite_run.results_root() / time.strftime("queue-%Y%m%d-%H%M%S")


def scripts_tree(cfg: dict[str, Any]) -> str | None:
    """The tree whose lustre/tests the queue plans from: --lustre-tree,
    or with --image-lustre the copy of the image's test scripts."""
    image = cfg.get("image_lustre")
    if image:
        return str(image["scripts"])
    return cfg.get("lustre_tree")


# What --image-lustre cannot go with: each needs a tree or ships
# something into the machines.
_IMAGE_LUSTRE_EXCLUDES = (
    ("--lustre-tree", "lustre_tree"),
    ("--server-tree", "server_tree"),
    ("--zfs", "zfs"),
    ("--deploy-opt", "deploy_opt"),
    ("--changed-since", "changed_since"),
)


def image_lustre_from_args(args: argparse.Namespace) -> dict[str, Any]:
    """The Lustre in the image the queue's machines boot, with a copy
    of its test scripts to plan from (read from the image, no VM).
    Dies when that image has no Lustre."""
    from .cli.util import arch_for
    from .image_store import current_image
    from .target_config import TargetConfig
    from .vm_state import DEFAULT_TARGET, lustre_libdir

    for flag, dest in _IMAGE_LUSTRE_EXCLUDES:
        if getattr(args, dest, None):
            die(f"--image-lustre runs the image's Lustre; drop {flag}")
    target = args.os_target or DEFAULT_TARGET
    try:
        tc = TargetConfig(target, arch=arch_for(target))
        image_dir = tc.image_output_dir(args.kernel)
    except ValueError as e:
        die(f"--image-lustre: {e}")
    image = current_image(image_dir)
    meta = {}
    with contextlib.suppress(OSError, ValueError):
        meta = json.loads((image_dir / "meta.json").read_text())
    version = meta.get("lustre_version") if isinstance(meta, dict) else None
    if image is None or not version:
        die(
            f"--image-lustre: the {target} image in {image_dir} has no "
            f"Lustre; fetch one that does: ltvm target fetch {target}"
        )
    real = image.resolve()
    key = hashlib.sha256(str(real).encode()).hexdigest()[:16]
    root = suite_run.state_root() / "image-scripts" / key
    tests = root / "lustre" / "tests"
    if not (tests / "test-framework.sh").is_file():
        debugfs = ltsh_placement.debugfs()
        if debugfs is None:
            die(
                "--image-lustre reads the image's test scripts with debugfs "
                "(e2fsprogs), which is not installed"
            )
        tmp = root.with_name(f".{key}.{os.getpid()}")
        shutil.rmtree(tmp, ignore_errors=True)
        (tmp / "lustre").mkdir(parents=True)
        # rdump keeps the directory's name, tests.  It cannot chown as a
        # user and says so on stderr, which is harmless here.
        src = f"{lustre_libdir(tc.os_family)}/tests"
        subprocess.run(
            [debugfs, "-R", f"rdump {src} {tmp / 'lustre'}", str(real)],
            capture_output=True,
            timeout=300,
        )
        if not (tmp / "lustre" / "tests" / "test-framework.sh").is_file():
            shutil.rmtree(tmp, ignore_errors=True)
            die(f"--image-lustre: {real} has no {src}/test-framework.sh")
        shutil.rmtree(root, ignore_errors=True)
        tmp.rename(root)
    return {
        "version": version,
        "target": target,
        "kernel": image_dir.name,
        "image": str(real),
        "scripts": str(root),
    }


def random_order_config(args: argparse.Namespace) -> dict[str, Any]:
    """The config's random_order (seed, and the command that replays the
    queue), or nothing for file order."""
    seed = random_order.from_args(args)
    if seed is None:
        return {}
    replay = random_order.replay_command(
        sys.argv[1:],
        seed,
        drop=("--queue-dir",),
        drop_flags=("--dry-run", "-n"),
    )
    return {"random_order": {"seed": seed, "replay": replay}}


def random_order_lines(cfg: dict[str, Any]) -> list[str]:
    """The queue's random order, for the plan."""
    ro = cfg.get("random_order")
    if not ro:
        return []
    return [
        f"random order: seed {ro['seed']}, each job's subtests shuffled "
        "within the job",
        f"  replay: {ro['replay']}",
    ]


def _resolve_create_options(cfg: dict[str, Any]) -> None:
    """Apply resource overrides before sizing, partitioning and fork selection."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--mem", "--me", type=int)
    parser.add_argument("--vcpus", "--vcpu", "--vcp", "--vc", type=int)
    parser.add_argument("--disk-size", "--disk-s", "--disk-si", "--disk-siz")
    parser.add_argument("--root-size")
    parser.add_argument("--disk-cache", choices=DISK_CACHE_MODES)
    for kind, key in (
        (suite_shape.SINGLE, "create_opts"),
        (suite_shape.CLUSTER, "cluster_create_opts"),
    ):
        options = cfg.get(key) or []
        if not options:
            continue
        for word in options:
            flag = word.partition("=")[0]
            if flag.startswith("--ow") and "--owner-id".startswith(flag):
                die(f"{flag}: the queue sets its own VM owner")
        overrides, rest = parser.parse_known_args(options)
        cfg[key] = rest
        if overrides.disk_size is not None:
            overrides.disk_size = overrides.disk_size.strip().upper()
            try:
                suite_shape.check_disk(kind, overrides.disk_size)
            except suite_shape.ShapeError as e:
                die(str(e))
        if not cfg.get("shapes"):
            cfg["shapes"] = {
                suite_shape.SINGLE: suite_shape.single_default(cfg)
            }
        for shape in cfg["shapes"].values():
            if shape["kind"] != kind:
                continue
            for field in ("mem", "vcpus"):
                value = getattr(overrides, field)
                if value is not None:
                    if value < 1:
                        die(f"--{field} must be positive")
                    shape[field] = value
            if overrides.disk_size is not None:
                shape["disk"] = overrides.disk_size
            for key in ("root_size", "disk_cache"):
                if (value := getattr(overrides, key)) is not None:
                    shape[key] = value
    if cfg.get("image_lustre"):
        for name, shape in (cfg.get("shapes") or {}).items():
            if set(suite_shape.backends(cfg, shape).values()) != {"ldiskfs"}:
                die(f"--image-lustre requires ldiskfs targets (shape {name})")


def config_from_args(args: argparse.Namespace) -> dict[str, Any]:
    image_lustre = (
        image_lustre_from_args(args)
        if getattr(args, "image_lustre", False)
        else None
    )
    tree = (
        None
        if image_lustre
        else Path(os.path.abspath(os.path.expanduser(args.lustre_tree)))
    )
    prefix = args.prefix or DEFAULT_PREFIX
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", prefix):
        die(f"bad --prefix {prefix!r}: use letters, digits and ._-")
    max_vms = args.max_vms
    if max_vms is not None and max_vms < 1:
        die("--max-vms must be at least 1")
    interop = interop_from_args(args, tree) if tree else None
    max_clusters = getattr(args, "max_clusters", None)
    if max_clusters is None:
        # An interop queue runs on clusters alone, so it takes the
        # machines --max-vms would have had.
        max_clusters = max_vms if interop else None
    if max_clusters is not None and max_clusters < 0:
        die("--max-clusters must be 0 or more")
    target = getattr(args, "target_minutes", None)
    if target is not None and (not math.isfinite(target) or target <= 0):
        die("--target-minutes must be more than 0")
    resource = resource_target_arg(getattr(args, "resource_target", None))
    explicit_chunk = args.chunk_minutes is not None
    if args.chunk_minutes is None:
        args.chunk_minutes = DEFAULT_CHUNK_MINUTES
    elif target is not None:
        die("give --chunk-minutes or --target-minutes, not both")
    if not math.isfinite(args.chunk_minutes) or args.chunk_minutes <= 0:
        die("--chunk-minutes must be more than 0")
    placed = getattr(args, "placed_skips_fail", None)
    if placed is None:
        placed = getattr(args, "subtests_key", None) == "split"
    cfg = {
        "lustre_tree": str(tree) if tree else None,
        "image_lustre": image_lustre,
        "target": args.os_target,
        "kernel": args.kernel,
        "vcpus": args.vcpus,
        "mem": args.mem,
        "mdt_disks": args.mdt_disks,
        "ost_disks": args.ost_disks,
        "disk_size": args.disk_size,
        "root_size": args.root_size,
        "disk_cache": args.disk_cache,
        "no_ksm": args.no_ksm,
        "create_opts": list(args.create_opt or []),
        "deploy_opts": list(args.deploy_opt or []),
        "zfs": args.zfs,
        "max_vms": max_vms,
        "resource_target": resource
        if resource is not None
        else suite_schedule.DEFAULT_TARGET,
        "explicit_chunk": explicit_chunk,
        "chunk_minutes": args.chunk_minutes,
        "target_minutes": target,
        "prefix": prefix,
        "slow": args.slow,
        "keep_mounted": not getattr(args, "no_keep_mounted", False),
        "debug_logs": args.debug_logs,
        "short_timeouts": bool(getattr(args, "short_timeouts", False)),
        "real_nids": bool(getattr(args, "real_nids", False)),
        "snapshots": bool(getattr(args, "snapshots", False)),
        "fork": not getattr(args, "no_fork", False),
        **({"timewarp": True} if getattr(args, "timewarp", False) else {}),
        **(
            {"timewarp_budget": args.timewarp_budget}
            if getattr(args, "timewarp_budget", None) is not None
            else {}
        ),
        **(
            {"timewarp_vcpus": args.timewarp_vcpus}
            if getattr(args, "timewarp_vcpus", None)
            else {}
        ),
        **random_order_config(args),
        "wait_census": bool(getattr(args, "wait_census", False)),
        "job_timeout": args.job_timeout,
        "create_wait": args.create_wait,
        "max_clusters": max_clusters,
        "placed_skips_fail": bool(placed),
        "require": getattr(args, "require", None) or suite_require.DEFAULT_MODE,
        "weight": _weight_arg(getattr(args, "weight", None)),
        "disk_floor": (
            None
            if getattr(args, "disk_floor", None) is None
            else _disk_floor_arg(args.disk_floor)
        ),
        "cluster_create_opts": list(
            getattr(args, "cluster_create_opt", None) or []
        ),
        "cluster_deploy_opts": list(
            getattr(args, "cluster_deploy_opt", None) or []
        ),
    }
    if interop:
        cfg["interop"] = interop
    default = getattr(args, "default_shape", None)
    if not default:
        default = suite_shape.INTEROP if interop else suite_shape.SINGLE
        if interop and _named_roles(interop):
            default = suite_shape.CLUSTER
    flags = list(getattr(args, "shape", None) or [])
    defs: list[str] = []
    if getattr(args, "subtests_key", None) == "split" and getattr(
        args, "subtests_file", None
    ):
        # The file's shapes, less those a --shape redefines.
        given = {d.partition("=")[0] for d in flags}
        try:
            defs = [
                f"{k}={v}"
                for k, v in suite_plan.load_file_shapes(
                    Path(os.path.expanduser(args.subtests_file))
                ).items()
                if k not in given
            ]
        except suite_plan.PlanError as e:
            die(str(e))
    try:
        cfg["shapes"] = suite_shape.shapes_from_args(
            defs + flags, cfg, _named_shapes(args) | {default}
        )
    except suite_shape.ShapeError as e:
        die(str(e))
    _resolve_create_options(cfg)
    if default not in cfg["shapes"]:
        die(f"--default-shape {default}: no such shape")
    if interop and cfg["shapes"][default]["kind"] != suite_shape.CLUSTER:
        die(
            f"--server-tree runs on clusters; --default-shape {default} is not one"
        )
    cfg["default_shape"] = default
    return cfg


def _by_role(args: argparse.Namespace, what: str) -> dict[str, str]:
    """`--server-WHAT [ROLE=]VALUE` as {"server_WHAT": VALUE} and, for a
    role's own, {"mds_WHAT": VALUE}."""
    out: dict[str, str] = {}
    for text in getattr(args, f"server_{what}", None) or []:
        role, eq, value = text.partition("=")
        if not eq or role not in suite_shape.SERVER_ROLES:
            role, value = "server", text
        if not value or f"{role}_{what}" in out:
            die(f"--server-{what} {text}: one value for each role")
        out[f"{role}_{what}"] = value
    return out


def interop_from_args(
    args: argparse.Namespace, client_tree: Path
) -> dict[str, Any] | None:
    """An interop queue's servers, from --server-tree, --server-target
    and --server-kernel, with every tree's version; None without
    --server-tree.  The clients are the queue's own (--lustre-tree,
    --target, --kernel): their test scripts run every suite, as in
    Autotest's interop testing."""
    from .lustre_version import release_of, tree_version

    trees = _by_role(args, "tree")
    builds = {**_by_role(args, "target"), **_by_role(args, "kernel")}
    if not trees:
        if builds:
            die("--server-target and --server-kernel go with --server-tree")
        return None
    for key, given in trees.items():
        tree = Path(os.path.abspath(os.path.expanduser(given)))
        if not tree.is_dir():
            die(f"--server-tree {tree}: no such directory")
        trees[key] = str(tree)
    if set(trees.values()) == {str(client_tree)}:
        die("--server-tree is --lustre-tree; an interop run wants two trees")
    out: dict[str, Any] = {
        "server_target": None,
        "server_kernel": None,
        **trees,
        **builds,
        "client_version": tree_version(client_tree),
    }
    own = [r for r in suite_shape.SERVER_ROLES if f"{r}_tree" in trees]
    if own:
        # Every role is named, so the label says what each one runs.
        own = [r for r in suite_shape.SERVER_ROLES if r != "mgs" or r in own]
    for role in own or ["server"]:
        out[f"{role}_version"] = tree_version(
            suite_shape.role_tree(out, role, client_tree)
        )
    # What keys the timings: releases, not builds, so the next commit on
    # any side still finds them.
    names = [(r, f"{r}_version") for r in own] or [("s", "server_version")]
    out["label"] = "-".join(
        f"{name}{release_of(out[key]) or 'unknown'}"
        for name, key in [*names, ("c", "client_version")]
    )
    return out


def _named_roles(interop: dict[str, Any]) -> list[str]:
    """The server roles an interop queue gives a build of their own."""
    return [
        r
        for r in suite_shape.SERVER_ROLES
        if any(interop.get(f"{r}_{w}") for w in ("tree", "target", "kernel"))
    ]


def _named_shapes(args: argparse.Namespace) -> set[str]:
    """The shapes the suites on the command line name (`SUITE@NAME`)."""
    out = set()
    for text in getattr(args, "suites", None) or []:
        try:
            shape = suite_plan.parse_spec(text).shape
        except suite_plan.PlanError:
            continue
        if shape:
            out.add(shape)
    return out


def variant_problem(cfg: dict[str, Any], shape: dict[str, Any]) -> str | None:
    """Why the machines of *shape* cannot boot: an image variant, or a
    server's own target or kernel, that is not declared or not built."""
    from .cli.util import arch_for
    from .target_config import TargetConfig
    from .vm_state import DEFAULT_TARGET, resolve_os_artifacts

    guests = suite_shape.guests(cfg, shape)
    plain = guests["client"][:2]
    for target, kernel, variant in sorted(set(guests.values()), key=str):
        if variant == "base" and (target, kernel) == plain:
            continue
        target = target or DEFAULT_TARGET
        try:
            TargetConfig(target).variant(variant)
        except (ValueError, FileNotFoundError) as e:
            return str(e)
        try:
            resolve_os_artifacts(
                target,
                arch=arch_for(target, None),
                kernel=kernel,
                variant=variant,
            )
        except FileNotFoundError:
            option = f" --variant {variant}" if variant != "base" else ""
            which = f" for {kernel}" if kernel else ""
            if kernel:
                option += f" --kernel {kernel}"
            return (
                f"{target} has no {variant} image{which}; "
                f"build it with `ltvm build image {target}{option}`"
            )
    return None


def check_variants(cfg: dict[str, Any], jobs: list[dict[str, Any]]) -> None:
    """Refuse, before any machine is made, a queue whose shapes cannot
    boot."""
    for name in sorted({job_shape(j) for j in jobs}):
        if problem := variant_problem(cfg, cfg["shapes"][name]):
            die(f"shape {name}: {problem}")


def own_shape(
    suite: str, shapes: dict[str, Any], cfg: dict[str, Any]
) -> str | None:
    """The shape SUITE_SHAPE gives *suite*, or None when its machines
    cannot boot: the suite then skips on the default shape, as a review
    on a host without the image should let it."""
    name = suite_shape.suite_shape(suite, shapes, cfg)
    if name is None:
        return None
    if problem := variant_problem(cfg, shapes[name]):
        print(f"note: {suite} will skip: {problem}", file=sys.stderr)
        return None
    return name


def check_rdma(cfg: dict[str, Any], jobs: list[dict[str, Any]]) -> None:
    """Refuse, before any machine is made, a queue with a job on an rdma
    shape this host cannot make."""
    for name in sorted({job_shape(j) for j in jobs}):
        s = cfg["shapes"][name]
        if not s.get(suite_shape.RDMA):
            continue
        guests = {g[:2] for g in suite_shape.guests(cfg, s).values()}
        for target, kernel in sorted(guests, key=str):
            if problem := rdma_shape_problem(
                {"target": target, "kernel": kernel}
            ):
                die(f"shape {name}: {problem}")


def plan_timewarp(cfg: dict[str, Any], jobs: list[dict[str, Any]]) -> None:
    if not cfg.get("timewarp"):
        if cfg.get("timewarp_budget") is not None:
            die("--timewarp-budget needs --timewarp")
        if cfg.get("timewarp_vcpus"):
            die("--timewarp-vcpus needs --timewarp")
        return
    if cfg.get("timewarp_vcpus") is not None and cfg["timewarp_vcpus"] < 1:
        die("--timewarp-vcpus must be at least 1")

    from .cli.util import arch_for
    from .timewarp import check_platform, tickless_args
    from .vm_state import DEFAULT_TARGET

    create = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    create.add_argument("--arch")
    create.add_argument("--target")
    create.add_argument("--ost-pi")
    create.add_argument("--share-disks", action="store_true")
    create.add_argument("--disks-from")
    create.add_argument("--kernel-args", default="")
    opts, _ = create.parse_known_args(cfg.get("create_opts") or [])
    eligible = []
    if not (opts.ost_pi or opts.share_disks or opts.disks_from):
        ops = Ops(cfg, Path("."))
        for name in sorted({job_shape(j) for j in jobs}):
            spec = ops.spec(name)
            if (
                spec["kind"] != suite_shape.SINGLE
                or spec.get("ost_pi")
                or suite_shape.device_args(spec)
            ):
                continue
            target = opts.target or ops.target_of(spec) or DEFAULT_TARGET
            try:
                check_platform(target, arch_for(target, opts.arch))
                tickless_args(opts.kernel_args)
            except (RuntimeError, ValueError):
                continue
            eligible.append(name)
    if eligible and cfg.get("wait_census"):
        die("--wait-census cannot be used on jobs running with --timewarp")
    cfg["timewarp_shapes"] = eligible


def _own_staging(cfg: dict[str, Any], spec: dict[str, Any]) -> Path | str:
    """The staged build a machine like *spec* gets, or why there is none."""
    from .lustre_build import staging_path

    if cfg.get("interop") or cfg.get("image_lustre"):
        return "the queue does not deploy one build of its own"
    try:
        target, variant, arts = suite_fork.artifacts(cfg, spec)
        return staging_path(
            Path(cfg["lustre_tree"]),
            target,
            arch=arts.arch,
            kernel=arts.kernel.parent.name,
            variant=variant,
        )
    except (OSError, RuntimeError, ValueError) as e:
        return str(e)


def ssk_shape_problem(cfg: dict[str, Any], spec: dict[str, Any]) -> str | None:
    """Why this queue cannot run shared keys on a machine like *spec*.
    Lustre's configure turns GSS and SSK on by itself when it finds their
    libraries, which every build container has, so a build still to be
    made counts as having them."""
    staging = _own_staging(cfg, spec)
    if isinstance(staging, str):
        return staging
    if staging.is_dir() and not (staging / "usr/sbin/lgss_sk").exists():
        return "the Lustre build has no shared key support (lgss_sk)"
    return None


def zfs_shape_problem(cfg: dict[str, Any], spec: dict[str, Any]) -> str | None:
    """Why this queue cannot give a machine like *spec* ZFS targets.  The
    build must have ZFS already, or a deploy would rebuild it mid-queue."""
    from .lustre_build import read_staging_meta

    staging = _own_staging(cfg, spec)
    if isinstance(staging, str):
        return staging
    meta = read_staging_meta(staging)
    if not isinstance(meta, dict) or not meta.get("zfs_version"):
        return "the Lustre build has no ZFS (ltvm build lustre --zfs)"
    return None


def rdma_shape_problem(cfg: dict[str, Any]) -> str | None:
    """Why this queue cannot give a machine a shmrdma device."""
    from . import shmrdma, shmrdma_req
    from .vm_state import DEFAULT_TARGET

    if cfg.get("interop"):
        return "an interop queue runs on tcp"
    target = shmrdma_req.resolve_target(
        cfg.get("target") or DEFAULT_TARGET, cfg.get("kernel")
    )
    if target.problem:
        return target.problem.splitlines()[0]
    why = shmrdma_req.refusal(
        {shmrdma_req.SHMRDMA, shmrdma_req.OWN_DAEMON}, target
    )
    if why:
        return " ".join(why.split())
    # qemu_run refuses a socket another user could replace.
    uid = os.geteuid()
    return shmrdma.replaceable(
        str(shmrdma.run_dir(uid, create=False)), {0, uid}
    )


def _legacy_subtest_shape(
    suite: str,
    test: str,
    name: str,
    cfg: dict[str, Any],
    needs: suite_needs.Needs | None,
) -> str | None:
    shapes = cfg["shapes"]
    if shapes[name].get("ost_pi"):
        return None
    if (
        not (cfg.get("zfs") or cfg.get("interop"))
        and test in suite_shape.PI_SUBTESTS.get(suite, ())
        and (needs is None or "devices" not in needs.fields)
    ):
        if suite_shape.PI not in shapes:
            shapes[suite_shape.PI] = suite_shape.parse(
                suite_shape.PRESETS[suite_shape.PI], cfg
            )
        if not shapes[suite_shape.PI].get("ost_pi"):
            raise suite_plan.PlanError("the automatic pi shape requires ost_pi")
        if shapes[name].get(suite_shape.RDMA):
            return suite_shape.register_shape(
                shapes,
                f"{suite_shape.PI}-{suite_shape.RDMA}",
                {**shapes[suite_shape.PI], suite_shape.RDMA: 1},
            )
        return suite_shape.PI
    mdts = 0
    if needs is None or "mdtcount" not in needs.fields:
        from .suite_mdts import mdt_needs

        tree = scripts_tree(cfg)
        mdts = mdt_needs(Path(tree), suite).get(test, 0) if tree else 0
    items = (
        suite_needs.legacy_items(suite, test, needs)
        if needs
        else suite_shape.parse_need(
            suite_shape.SUBTEST_NEEDS.get(suite, {}).get(test, "")
        )
    )
    if any(k == suite_shape.ZFS for k, _, _ in items) and (
        cfg.get("zfs") or cfg.get("zfs_problem")
    ):
        items = [i for i in items if i[0] != suite_shape.ZFS]
    if any(k == suite_shape.RDMA for k, _, _ in items) and cfg.get(
        "rdma_problem"
    ):
        return None
    if cfg.get("ssk_problem"):
        items = [i for i in items if i != suite_needs.SSK_ITEM]
    return suite_shape.subtest_shape(
        suite, test, name, shapes, items=items, mdts=mdts
    )


def subtest_shape(
    spec: suite_plan.SuiteSpec,
    test: str,
    cfg: dict[str, Any],
    *,
    needs: suite_needs.Needs | None = None,
    original_shape: str | None = None,
) -> str | None:
    shapes = cfg["shapes"]
    name = spec.shape or suite_shape.SINGLE
    if needs is None or not needs.fields:
        return _legacy_subtest_shape(spec.suite, test, name, cfg, None)
    fstype = next(
        (
            v.partition("=")[2]
            for v in reversed(spec.env)
            if v.startswith("FSTYPE=")
        ),
        "zfs" if cfg.get("zfs") else "ldiskfs",
    )
    # Let the framework report the skip when no machine of this queue
    # can have the backend a header asks for.
    if needs.wants_rdma and cfg.get("rdma_problem"):
        return None
    if (
        needs.fstype
        and fstype not in needs.fstype
        and (
            cfg.get("image_lustre")
            or ("zfs" in needs.fstype and cfg.get("zfs_problem"))
            or any(v.startswith("FSTYPE=") for v in spec.env)
        )
    ):
        return None
    if needs.ssk and cfg.get("ssk_problem"):
        return None

    base = suite_shape.fit(
        spec.suite,
        original_shape or name,
        shapes,
        suite_osts="ostcount" not in needs.fields,
        suite_mem="memory" not in needs.fields,
    )
    suite_memory = 0
    if (
        "memory" not in needs.fields
        and spec.suite in suite_shape.SUITE_MEM
        and shapes[base]["kind"] == suite_shape.SINGLE
    ):
        suite_memory = (
            suite_shape.SUITE_MEM[spec.suite] + suite_shape.kdump_mem()
        )
    legacy = _legacy_subtest_shape(spec.suite, test, base, cfg, needs)
    base = legacy or base
    if target := suite_needs.fit(
        spec.suite, base, needs, cfg, suite_memory=suite_memory
    ):
        return target
    if (
        legacy
        or base != name
        or (
            needs.memory
            and shapes[base]["kind"] == suite_shape.SINGLE
            and needs.memory + 128 + suite_shape.kdump_mem()
            >= shapes[base]["mem"]
        )
    ):
        return base
    return None


def fit_shapes(
    specs: list[suite_plan.SuiteSpec], cfg: dict[str, Any]
) -> list[suite_plan.SuiteSpec]:
    """Each spec on a shape with the OSTs its suite needs
    (suite_shape.fit), any new shape added to the config's."""
    out = []
    for s in specs:
        try:
            name = suite_shape.fit(
                s.suite,
                s.shape or cfg["default_shape"],
                cfg["shapes"],
                # The memory is for the suites it runs, cut out here.
                suite_mem=s.nested != "cut",
            )
        except suite_shape.ShapeError as e:
            raise suite_plan.PlanError(str(e)) from None
        out.append(s if name == s.shape else replace(s, shape=name))
    return out


def selections_from_args(
    args: argparse.Namespace, cfg: dict[str, Any] | None = None
) -> tuple[list[suite_plan.SuiteSpec], dict[str, list[suite_plan.Selection]]]:
    """The suites to queue, each with its shape and its file selection,
    and the command line's selections by suite.

    --subtests and --except-subtests apply to suites on the command line
    and refuse a suite that is not queued or a subtest it lacks.  A
    --subtests-file covers many suites: entries for suites not queued are
    ignored, unknown subtests dropped, and with no suites given every
    suite in the file with a non-empty list is queued.  A file key may
    carry the suite's environment (`sanity-sec:SHARED_KEY=true`); an
    entry for the bare suite covers its specs that have none of their
    own.

    With --subtests-key split, each suite with an entry becomes a spec
    per shape: its `single` list on the single shape, each list of its
    `shapes` ({NAME: [...]}) on that shape, and everything else of it
    (its `cluster` and `unsure` lists, and subtests in no list) on the
    cluster shape; `whole_suite_on_cluster` runs that rest, the single
    list included, whole on the cluster.  A suite with no entry, or one
    given a shape (`SUITE@NAME`), runs on that shape or the default.
    The `shapes` lists' specs are marked placed, for the summary's
    check of their skips.

    A subtest that runs another suite becomes a spec of that suite
    (cut_nested).  A split places its subtests by the inner suite's
    entry; other files select the outer subtest, not its parts.
    """
    cfg = cfg or {}
    shapes: dict[str, Any] = cfg.get("shapes") or {
        suite_shape.SINGLE: {"kind": suite_shape.SINGLE},
        suite_shape.CLUSTER: {"kind": suite_shape.CLUSTER},
    }
    default = str(cfg.get("default_shape") or suite_shape.SINGLE)
    own_shapes = not (
        cfg.get("interop") or getattr(args, "default_shape", None)
    )
    # An interop queue has no single VMs: a split's single list runs on
    # its default cluster.
    single = default if cfg.get("interop") else suite_shape.SINGLE
    split = args.subtests_key == "split"
    planned = scripts_tree(cfg)
    tree = Path(planned) if planned else None
    from_file: dict[str, suite_plan.Selection] = {}
    splits: dict[str, suite_plan.Split] = {}
    if args.subtests_file:
        path = Path(os.path.expanduser(args.subtests_file))
        if split:
            if args.subtests_except:
                raise suite_plan.PlanError(
                    "--subtests-except does not go with --subtests-key split"
                )
            splits = suite_plan.load_split_file(path, tree)
        else:
            from_file = suite_plan.load_selection_file(
                path, args.subtests_key, args.subtests_except
            )
    elif args.subtests_key or args.subtests_except:
        raise suite_plan.PlanError(
            "--subtests-key and --subtests-except go with --subtests-file"
        )
    files = {
        suite_plan.parse_spec(k).base_tag: (suite_plan.parse_spec(k), v)
        for k, v in from_file.items()
    }
    split_by = {e.spec.base_tag: e for e in splits.values()}
    given = [suite_plan.parse_spec(x) for x in args.suites or []]
    if not given:
        if not files and not split_by:
            raise suite_plan.PlanError(
                "give the suites to run, a --subtests-file, or --resume DIR"
            )
        given = [
            spec
            for spec, v in files.values()
            if v.only or (v.only is None and args.subtests_except)
        ] + [
            e.spec
            for e in split_by.values()
            if e.single or e.cluster or e.unsure or e.whole or e.shapes
        ]

    def with_shape(
        spec: suite_plan.SuiteSpec,
        shape: str,
        extra: list[suite_plan.Selection],
        placed: bool = False,
    ) -> suite_plan.SuiteSpec:
        if shape not in shapes:
            raise suite_plan.PlanError(
                f"{spec.suite}@{shape}: no such shape (give --shape "
                f"{shape}=SPEC)"
            )
        return replace(
            spec,
            shape=shape,
            kind=str(shapes[shape]["kind"]),
            extra=list(spec.extra) + extra,
            placed=placed,
        )

    only = suite_plan.parse_limits(list(args.subtests or []))
    exclude = suite_plan.parse_limits(
        list(args.except_subtests or []), "--except-subtests"
    )

    def file_entry(spec: suite_plan.SuiteSpec) -> list[suite_plan.Selection]:
        found = files.get(spec.base_tag) or files.get(spec.suite)
        return [found[1]] if found and not spec.outer else []

    def asked(suite: str) -> list[suite_plan.Selection]:
        # Strict, apart from the file's: a typo here is refused.
        if suite not in only and suite not in exclude:
            return []
        return [suite_plan.Selection(only.get(suite), exclude.get(suite, []))]

    if tree:
        given = [
            part
            for spec in given
            for part in cut_nested(
                spec, tree, asked(spec.suite) + file_entry(spec), cfg
            )
        ]
    specs: list[suite_plan.SuiteSpec] = []
    for spec in given:
        extra = file_entry(spec)
        entry = split_by.get(spec.base_tag) or split_by.get(spec.suite)
        if spec.shape is not None or entry is None:
            shape = spec.shape
            if shape is None and own_shapes:
                shape = own_shape(spec.suite, shapes, cfg)
            specs.append(with_shape(spec, shape or default, extra))
            continue
        named = [t for names in entry.shapes.values() for t in names]
        if entry.single and not entry.whole:
            specs.append(
                with_shape(
                    spec,
                    single,
                    extra
                    + [suite_plan.Selection(entry.single, [], strict=False)],
                )
            )
        for name, names in entry.shapes.items():
            specs.append(
                with_shape(
                    spec,
                    name,
                    extra + [suite_plan.Selection(names, [], strict=False)],
                    placed=True,
                )
            )
        # The rest: the complement of every other spec's list, so no
        # subtest is dropped or run twice.
        rest = named + ([] if entry.whole else entry.single)
        specs.append(
            with_shape(
                spec,
                suite_shape.CLUSTER,
                extra
                + (
                    [suite_plan.Selection(None, rest, strict=False)]
                    if rest
                    else []
                ),
            )
        )
    queued = {x.label for x in specs}
    stray = (set(only) | set(exclude)) - queued
    if stray:
        raise suite_plan.PlanError(
            f"--subtests or --except-subtests names a suite not queued: "
            f"{', '.join(sorted(stray))}"
        )
    out: dict[str, list[suite_plan.Selection]] = {}
    for name in queued:
        if sels := asked(name):
            out[name] = sels
    return specs, out


def cut_nested(
    spec: suite_plan.SuiteSpec,
    tree: Path,
    sels: list[suite_plan.Selection],
    cfg: dict[str, Any],
) -> list[suite_plan.SuiteSpec]:
    """*spec*, less its selected subtests that run another suite, then a
    spec for each suite they run (suite_nested).  A subtest that cannot
    be cut stays, and cfg["nested_whole"] says why."""
    found = suite_nested.find(tree, spec.suite)
    if not found:
        return [spec]
    listed = suite_plan.list_subtests(tree, spec.suite)
    env, tests, _ = suite_plan.narrow(spec, listed, sels)
    cut = []
    whole = False
    for n in found:
        if n.subtest not in (tests or []):
            continue
        problem = n.problem
        if n.versioned and cfg.get("interop"):
            problem = "what it runs depends on the servers' version"
        if problem:
            whole = True
            cfg.setdefault("nested_whole", {})[f"{spec.suite} {n.subtest}"] = (
                f"runs {n.suite} whole: {problem}"
            )
        else:
            cut.append(n)

    def selects(item: str, inner: str) -> bool:
        """An inner suite's own ONLY, which the user may give the outer."""
        return item.partition("=")[0] in (
            suite_nested.only_var(inner),
            suite_nested.only_var(inner, lower=True),
        )

    def without(items: list[str]) -> list[str]:
        return [e for e in items if not any(selects(e, n.suite) for n in cut)]

    out = [
        replace(
            spec,
            env=without(spec.env),
            extra=(
                [suite_plan.Selection(None, [n.subtest for n in cut])]
                if cut
                else []
            ),
            nested="whole" if whole else "cut",
        )
    ]
    for n in cut:
        given = [e for e in env if selects(e, n.suite)]
        extra = []
        if n.words is not None and not given:
            inner = suite_plan.list_subtests(tree, n.suite) or []
            extra = [
                suite_plan.Selection(suite_plan.framework_only(inner, n.words))
            ]
        out.append(
            replace(
                spec,
                suite=n.suite,
                env=without(env) + given,
                extra=extra,
                outer=(spec.suite, n.subtest),
            )
        )
    return out


def with_full(suites: list[str], zfs: bool, review: bool = False) -> list[str]:
    """*suites*, then each suite of Autotest's full groups (or, with
    *review*, of its per-patch review testing) for the backend that none
    of them runs plainly (one given with a shape counts; one given only
    with its own environment does not)."""
    have = {suite_plan.parse_spec(x).base_tag for x in suites}
    names = (
        suite_plan.review_suites(zfs) if review else suite_plan.full_suites(zfs)
    )
    return list(suites) + [s for s in names if s not in have]


def unclassified(
    args: argparse.Namespace,
    specs: list[suite_plan.SuiteSpec],
    tree: Path,
) -> dict[str, list[str]]:
    """With --subtests-key split: per suite, the subtests its entry
    lists nowhere.  They run on the cluster, the safe side, and the
    file wants them added."""
    if args.subtests_key != "split" or not args.subtests_file:
        return {}
    splits = suite_plan.load_split_file(
        Path(os.path.expanduser(args.subtests_file)), tree
    )
    by = {e.spec.base_tag: e for e in splits.values()}
    out: dict[str, list[str]] = {}
    for spec in specs:
        if (
            spec.shape != suite_shape.CLUSTER
            or spec.base_tag in out
            or spec.outer
        ):
            continue
        e = by.get(spec.base_tag) or by.get(spec.suite)
        tests = suite_plan.list_subtests(tree, spec.suite)
        if e is None or e.whole or tests is None:
            continue
        known = set(e.single) | set(e.cluster) | set(e.unsure)
        known |= {t for names in e.shapes.values() for t in names}
        left = [t for t in tests if t not in known]
        if left:
            out[spec.base_tag] = left
    return out


def must_run_record(state: dict[str, Any]) -> dict[str, Any] | None:
    """The queue's mandatory subtests; queues written before --must-run
    was named keep them as `required`."""
    return state.get("must_run") or state.get("required")


def must_run_from_args(
    args: argparse.Namespace, cfg: dict[str, Any]
) -> suite_plan.MustRun | None:
    """The subtests that run whatever --dial does: what the tree changed
    since --changed-since REV, with its commits' Test-Parameters ONLY
    words (suite_changes), and the --must-run lists."""
    rev = getattr(args, "changed_since", None)
    asked = getattr(args, "must_run", None) or []
    if not rev and not asked:
        return None
    wants: dict[str, dict[str, list[str]]] = {}
    req = suite_plan.MustRun(wants)
    if rev:
        try:
            ch = suite_changes.since(Path(cfg["lustre_tree"]), rev)
        except suite_changes.ChangeError as e:
            die(str(e))
        wants.update(ch.wants)
        req.helpers, req.notes = ch.helpers, ch.notes
        req.since = {"rev": rev, "base": ch.base, "head": ch.head}
    try:
        for suite, words in suite_plan.parse_limits(
            asked, "--must-run"
        ).items():
            for w in words:
                got = wants.setdefault(suite, {}).setdefault(
                    suite_plan.subtest_name(w), []
                )
                if suite_plan.ASKED not in got:
                    got.append(suite_plan.ASKED)
    except suite_plan.PlanError as e:
        die(str(e))
    return req


# Mandatory subtests the plan lists one by one before "...".
MUST_RUN_SHOWN = 40


def must_run_lines(rec: dict[str, Any]) -> list[str]:
    """The mandatory subtests and why, what of them is not in the plan,
    and the changed helpers whose callers were not made mandatory."""
    out: list[str] = []
    since = rec.get("since") or {}
    found = rec.get("subtests") or []
    head = f"mandatory: {len(found)} subtests run whatever --dial does"
    if since:
        head += f" (changes since {since['rev']}, {since['base'][:10]})"
    out.append(head)
    for f in found[:MUST_RUN_SHOWN]:
        out.append(f"  {f['suite']} {f['subtest']}: {'; '.join(f['reasons'])}")
    if len(found) > MUST_RUN_SHOWN:
        out.append(f"  ... {len(found) - MUST_RUN_SHOWN} more")
    for m in rec.get("not_planned") or []:
        out.append(
            f"  not in this plan, {m['why']}: {m['suite']} {m['name']} "
            f"({'; '.join(m['reasons'])})"
        )
    helpers = rec.get("helpers") or []
    if helpers:
        out.append(
            "changed code that is no subtest; its callers are not made "
            "mandatory:"
        )
    for h in helpers:
        users = h.get("users") or []
        shown = " ".join(users[: suite_changes.USERS_SHOWN])
        if len(users) > suite_changes.USERS_SHOWN:
            shown += " ..."
        what = h["name"] or "the script"
        out.append(
            f"  {h['file']} {what}: {h['change']}"
            + (f", used by {len(users)} subtests: {shown}" if users else "")
        )
    for n in rec.get("notes") or []:
        out.append(f"  note: {n}")
    return out


def dial_from_args(
    args: argparse.Namespace, cfg: dict[str, Any]
) -> suite_plan.Dial | None:
    """The --dial, with each queue shape's GB of RAM and, for
    --dial-rotate, the key: --dial-key, else the tree's HEAD commit."""
    pct = getattr(args, "dial", None)
    rotate = getattr(args, "dial_rotate", None)
    key = getattr(args, "dial_key", None)
    table = getattr(args, "dial_table", None)
    if pct is None:
        if rotate is not None or key is not None or table is not None:
            die("--dial-rotate, --dial-key and --dial-table go with --dial")
        return None
    if table is not None and table.endswith(".json"):
        die("--dial-table names the TSV file; the JSON goes beside it")
    if not 1 <= pct <= 100:
        die("--dial wants a percentage from 1 to 100")
    if rotate is not None and rotate < 2:
        die("--dial-rotate wants 2 or more")
    if key is not None and rotate is None:
        die("--dial-key goes with --dial-rotate")
    if rotate and key is None and cfg.get("image_lustre"):
        key = str(cfg["image_lustre"]["version"])
    if rotate and key is None:
        tree = cfg["lustre_tree"]
        try:
            key = subprocess.run(
                ["git", "-C", tree, "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            die(
                f"--dial-rotate: cannot read the HEAD commit of {tree}; "
                "give --dial-key"
            )
    fstype = "zfs" if cfg["zfs"] else "ldiskfs"
    try:
        values, generated = suite_plan.dial_values(fstype)
    except suite_plan.PlanError as e:
        die(str(e))
    return suite_plan.Dial(
        pct,
        values,
        {
            name: suite_shape.size(shape)[2] / 1024
            for name, shape in cfg["shapes"].items()
        },
        rotate or 0,
        key or "",
        generated,
    )


DIAL_TABLE = "dial-table.tsv"


def write_dial_table(rows: list[dict[str, Any]], tsv: Path) -> Path:
    """The dial's rows as TSV in *tsv* and as JSON beside it; returns
    the TSV's absolute path."""
    tsv = Path(os.path.abspath(os.path.expanduser(str(tsv))))
    tsv.parent.mkdir(parents=True, exist_ok=True)
    cols = suite_plan.DIAL_TABLE_COLUMNS

    def cell(v: Any) -> str:
        if v is None:
            return ""
        if isinstance(v, float):
            return f"{v:.6g}"
        return str(v)

    lines = ["\t".join(cols)]
    lines += ["\t".join(cell(r[c]) for c in cols) for r in rows]
    tsv.write_text("\n".join(lines) + "\n")
    tsv.with_suffix(".json").write_text(
        json.dumps({"columns": list(cols), "rows": rows}, indent=1)
    )
    return tsv


def dial_lines(d: dict[str, Any]) -> list[str]:
    """The dial's record in a few lines."""

    def pct(x: float | None) -> str:
        return "-" if x is None else f"{x * 100:.0f}%"

    by = sorted(d["left_out_by"].items(), key=lambda kv: -len(kv[1]))
    shown = ", ".join(f"{tag} {len(names)}" for tag, names in by[:6])
    if len(by) > 6:
        shown += ", ..."
    out = [
        f"dial {d['pct']}%: keeps {pct(d['gb_share_kept'])} of the GB-hours "
        f"({d['gb_hours_kept']:.1f} of {d['gb_hours']:.1f} by ltvm's "
        f"estimate) and an estimated {pct(d['catch_share_kept'])} of their "
        f"catches (Autotest data of {d['values_generated'] or '?'})",
        f"  {d['left_out']} of {d['subtests']} subtests left out"
        + (f": {shown}" if shown else ""),
    ]
    if d["rotate"]:
        out.append(
            f"  {d['rotated_in']} more run by rotation (1 in {d['rotate']}, "
            f"key {d['key']})"
        )
    m = d.get("mandatory") or {}
    if m.get("subtests"):
        out.append(
            f"  mandatory, outside the budget and not ranked: "
            f"{m['subtests']} subtests, {m['gb_hours']:.1f} GB-hours"
        )
    a = d["always_run"]
    always = a["no_value"] + a["no_suite"]
    if always or a["whole_suite_jobs"]:
        whole = a["whole_suite_jobs"]
        out.append(
            f"  always run, with no catch data: {always} subtests"
            + (
                f" and {whole} whole-suite job{'' if whole == 1 else 's'}"
                if whole
                else ""
            )
        )
    curve = d.get("curve") or []
    if curve:
        out.append("  other settings for this selection, without rotation:")
        out.append("    --dial     " + "".join(f"{c['pct']:>5}" for c in curve))
        out.append(
            "    GB-hours   "
            + "".join(f"{pct(c['gb_share']):>5}" for c in curve)
        )
        out.append(
            "    catches    "
            + "".join(f"{pct(c['catch_share']):>5}" for c in curve)
        )
    if d.get("table"):
        out.append(
            f"  per subtest: {d['table']} (and .json); "
            "ltvm suite dial explains it"
        )
    return out


# What a machine takes to be ready for its first job, create and deploy,
# on a busy host; and the shortest job --target-minutes cuts.
MIN_CHUNK_SECONDS = 300.0


def slots_of(kind: str, cfg: dict[str, Any], available: int = 0) -> int:
    if kind == suite_shape.CLUSTER:
        key, old = "max_clusters", DEFAULT_MAX_CLUSTERS
    else:
        key, old = "max_vms", DEFAULT_MAX_VMS
    cap = cfg.get(key)
    return (
        int(cap)
        if cap is not None
        else available
        if "resource_target" in cfg
        else old
    )


def machine_caps(cfg: dict[str, Any]) -> dict[str, int]:
    return {
        kind: slots_of(kind, cfg)
        for kind, key in (
            (suite_shape.SINGLE, "max_vms"),
            (suite_shape.CLUSTER, "max_clusters"),
        )
        if cfg.get(key) is not None
    }


def unmerged(cfg: dict[str, Any], spec: dict[str, Any]) -> bool:
    opts = suite_shape.create_opts(cfg, spec["kind"])
    return bool(
        cfg.get("no_ksm")
        or "--no-ksm" in opts
        or spec.get("rdma")
        or suite_fork.shared_ram(opts)
    )


def resource_target_arg(value: float | None) -> float | None:
    try:
        return control_values({"resource_target": value}).get("resource_target")
    except ValueError as e:
        die(f"--resource-target: {e}")


def plan_cost(
    jobs: list[dict[str, Any]],
    cfg: dict[str, Any],
    dial_rows: list[dict[str, Any]] | None = None,
    must_run: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The plan's estimated cost in GB-hours of guest RAM (each job's
    estimate times its shape's memory over all nodes), split into the
    subtests the dial ranked and kept, the mandatory ones, the ones
    that always run (no catch data, whole suites; all the rest without
    a dial), and each job's fixed setup (its "setup": MOUNT_JOB_SECONDS
    for a plan made before jobs carried it); in all and per shape."""
    shapes = cfg.get("shapes") or {}
    need = {
        (x["suite"], x["subtest"]) for x in (must_run or {}).get("subtests", [])
    }
    per: dict[str, dict[str, Any]] = {}
    mandatory = 0.0
    for j in jobs:
        over = float(j.get("setup", suite_plan.MOUNT_JOB_SECONDS))
        shape = job_shape(j)
        spec = shapes.get(shape) or suite_shape.single_default(cfg)
        gb = suite_shape.size(spec)[2] / 1024
        p = per.setdefault(
            shape, {"jobs": 0, "subtests": 0.0, "fixed": 0.0, "total": 0.0}
        )
        p["jobs"] += 1
        p["subtests"] += max(0.0, j["est"] - over) * gb / 3600
        p["fixed"] += min(over, j["est"]) * gb / 3600
        p["total"] += j["est"] * gb / 3600
        mandatory += math.fsum(
            w * gb / 3600
            for t, w in (j.get("weights") or {}).items()
            if (suite_label(j), t) in need
            or tuple((j.get("outer") or {}).values()) in need
        )
    subtests = math.fsum(p["subtests"] for p in per.values())
    ranked = (
        math.fsum(
            r["cost_gb_h"] or 0.0
            for r in dial_rows
            if r["decision"] in (suite_plan.KEPT, suite_plan.ROTATED_IN)
        )
        if dial_rows is not None
        else None
    )
    return {
        "unit": "GB-hours of guest RAM",
        "jobs": len(jobs),
        "total": round(math.fsum(p["total"] for p in per.values()), 3),
        "ranked": round(ranked, 3) if ranked is not None else None,
        "mandatory": round(mandatory, 3),
        "always": round(max(0.0, subtests - mandatory - (ranked or 0.0)), 3),
        "fixed": round(math.fsum(p["fixed"] for p in per.values()), 3),
        "shapes": {
            k: {
                x: round(v, 3) if isinstance(v, float) else v
                for x, v in p.items()
            }
            for k, p in per.items()
        },
    }


def cost_lines(c: dict[str, Any]) -> list[str]:
    """The plan's cost in a line or two."""
    parts = []
    if c["ranked"] is not None:
        parts.append(f"{c['ranked']:.1f} ranked and kept by the dial")
    if c["mandatory"]:
        parts.append(f"{c['mandatory']:.1f} mandatory")
    parts.append(
        f"{c['always']:.1f} "
        + ("always run" if c["ranked"] is not None else "subtests")
    )
    parts.append(f"{c['fixed']:.1f} fixed setup ({c['jobs']} jobs)")
    return [
        f"cost by ltvm's estimate: {c['total']:.1f} GB-hours of guest RAM: "
        + ", ".join(parts)
    ]


def plan_forks(
    jobs: list[dict[str, Any]],
    cfg: dict[str, Any],
    *,
    check: Callable[[], str | None] | None = None,
) -> str | None:
    pending = [job for job in jobs if job["state"] in ("pending", "assigned")]
    for job in pending:
        job.pop("fork_group", None)
        job.pop("fork_base", None)
        job.pop("fork_reason", None)
        job.pop("fork_fallback", None)
    if not cfg.get("fork") or not pending:
        return None
    if host := (check or suite_fork.host_problem)():
        return f"Skipping mounted templates for this queue because {host}."

    specs = cfg.get("shapes") or {}
    ordinary = []
    forked = []
    for job in pending:
        shape = job_shape(job)
        spec = specs.get(shape) or suite_shape.single_default(cfg)
        # A template is saved with each target on its primary, and a fork
        # runs one job.
        reason = snapshot_shape_refusal(cfg, {**spec, "failover": ""}) or (
            "reformats targets"
            if fills_targets(job)
            else suite_fork.job_problem(cfg, spec, job)
        )
        if reason:
            job["fork_reason"] = reason
            ordinary.append(reason)
        else:
            job["fork_group"] = suite_fork.group(spec, job)
            forked.append((job, suite_fork.base_group(cfg, spec)))
    suite_fork.use_bases(forked)
    if ordinary:
        reasons = ", ".join(sorted(set(ordinary)))
        return (
            f"Skipping mounted templates for {len(ordinary)} of {len(pending)} "
            f"jobs ({reasons})."
        )
    return None


def print_exclusions(
    rows: list[dict[str, str]], suites: set[str], *, verbose: bool = False
) -> None:
    for status, label in (("SKIP", "skips"), ("FAIL", "failures")):
        found = [row for row in rows if row["status"] == status]
        if found:
            print(f"{len(found)} pre-run {label}")
            if verbose:
                for row in found:
                    print(
                        f"  {status} {row['tag']} {row['subtest']}: {row['reason']}"
                    )
    for suite in dict.fromkeys(row["suite"] for row in rows):
        if suite not in suites:
            print(f"{suite}: all selected subtests left out before the run")


def print_plan(
    jobs: list[dict[str, Any]],
    cfg: dict[str, Any],
    dial: dict[str, Any] | None = None,
    must_run: dict[str, Any] | None = None,
    cost: dict[str, Any] | None = None,
    projection: dict[str, Any] | None = None,
) -> None:
    print_exclusions(
        cfg.get("header_exclusions", []),
        {suite_label(j) for j in jobs},
        verbose=bool(cfg.get("verbose_exclusions")),
    )
    ops = Ops(cfg, Path("."))
    show_start = any(job.get("fork_group") for job in jobs)
    for j in suite_plan.deal_order(jobs):
        tests = j["tests"]
        span = (
            f"{len(tests)} subtests {tests[0]}..{tests[-1]}"
            if tests
            else "whole suite"
        )
        src = " ".join(f"{k}={v}" for k, v in sorted(j["sources"].items()))
        shape = job_shape(j)
        clock = ""
        if cfg.get("timewarp"):
            tw_vcpus = cfg.get("timewarp_vcpus")
            clock = (
                (
                    f"  [timewarp, {tw_vcpus} vCPU]"
                    if tw_vcpus
                    else "  [timewarp]"
                )
                if ops.timewarp_for(shape)
                else "  [ordinary time]"
            )
        startup = ""
        if show_start:
            startup = (
                "  fork when ready" if j.get("fork_group") else "  ordinary"
            )
        print(
            f"  {j['id']:<32} est {_fmt(j['est']):>7}  {span}  "
            f"{shape}  [{src}]{clock}{startup}"
        )
    shapes = cfg.get("shapes") or {}
    by: dict[str, list[dict[str, Any]]] = {}
    for j in jobs:
        by.setdefault(job_shape(j), []).append(j)
    for shape, js in by.items():
        spec = shapes.get(shape) or suite_shape.single_default(cfg)
        total = sum(j["est"] for j in js)
        gbh = ((cost or {}).get("shapes") or {}).get(shape)
        print(
            f"{shape} ({suite_shape.describe(spec)}): {len(js)} jobs, "
            f"{_fmt(total)} by estimate"
            + (f", {gbh['total']:.1f} GB-hours" if gbh else "")
        )
    if projection is not None:
        print(
            f"resource target {cfg['resource_target']:g}%: "
            f"{projection['mem_mb']} MiB, {projection['cpu']:.1f} host CPUs"
            f"; expected finish {_fmt(projection['finish_s'])}"
        )
        if not projection["mem_mb"]:
            print(
                "  no memory room sampled; the estimate assumes serial admission"
            )
        if projection.get("disk"):
            print(
                "  disk room: "
                + ", ".join(
                    f"{path} {disk_floor.fmt(size)}"
                    for path, size in projection["disk"].items()
                )
            )
        chunks = cfg.get("chunk_by_kind") or {}
        if chunks:
            print(
                "slice lengths: "
                + ", ".join(f"{k} {v:g}m" for k, v in chunks.items())
            )
        timeline = projection["timeline"]
        step = max(1, math.ceil(projection["finish_s"] / 600)) * 60
        i = 0
        for at in (
            range(0, max(1, projection["finish_s"]), step) if timeline else ()
        ):
            while i + 1 < len(timeline) and timeline[i + 1]["at_s"] <= at:
                i += 1
            print(
                f"  +{_fmt(at):>7}  "
                + ", ".join(
                    f"{shape} {n}" for shape, n in timeline[i]["shapes"].items()
                )
            )
    for line in interop_lines(cfg) + image_lustre_lines(cfg):
        print(line)
    for line in random_order_lines(cfg):
        print(line)
    for line in snapshot_lines(cfg, sorted(by)):
        print(line)
    for line in must_run_lines(must_run) if must_run else []:
        print(line)
    for line in dial_lines(dial) if dial else []:
        print(line)
    for line in cost_lines(cost) if cost else []:
        print(line)


def image_lustre_lines(cfg: dict[str, Any]) -> list[str]:
    """Which Lustre an --image-lustre queue runs, for the plan."""
    img = cfg.get("image_lustre")
    if not img:
        return []
    return [
        f"lustre: {img['version']}, the image's ({img['target']} "
        f"{img['kernel']}); no tree is deployed"
    ]


def snapshot_lines(cfg: dict[str, Any], shapes: list[str]) -> list[str]:
    """With --snapshots, which shapes start their jobs from a memory
    snapshot and which clean up and format, for the plan."""
    if not cfg.get("snapshots"):
        return []
    specs = cfg.get("shapes") or {}
    on: list[str] = []
    off: list[str] = []
    for name in shapes:
        spec = specs.get(name) or suite_shape.single_default(cfg)
        why = snapshot_shape_refusal(cfg, spec)
        if why:
            off.append(f"{name} ({why})")
        else:
            on.append(name)
    out = []
    if on:
        out.append(
            f"snapshots: {', '.join(on)} mount once per machine, save it, "
            "and restore it before each later job"
        )
    if off:
        out.append(
            f"snapshots: not for {', '.join(off)}; these clean up and "
            "format as without --snapshots"
        )
    return out


def interop_lines(cfg: dict[str, Any]) -> list[str]:
    """What an interop queue runs where, for the plan and summary."""
    io = cfg.get("interop")
    if not io:
        return []
    client = cfg.get("target") or "create's target"
    out = []
    for role, what in (
        ("server", "servers"),
        ("mds", "MDS"),
        ("oss", "OSS"),
        ("mgs", "MGS"),
    ):
        if f"{role}_version" in io:
            on = suite_shape.own_build(io, role).get("target") or client
            tree = suite_shape.role_tree(io, role, cfg["lustre_tree"])
            out.append(
                f"{what} {io[f'{role}_version'] or '?'} from {tree} on {on}"
            )
    out.append(
        f"clients {io.get('client_version') or '?'} from "
        f"{cfg['lustre_tree']} on {client}, running the suites"
    )
    return [
        ("interop: " if i == 0 else "         ") + line
        for i, line in enumerate(out)
    ]


def project_queue(q: Queue, jobs: list[dict[str, Any]]) -> dict[str, Any]:
    capacity = q.capacity
    assert capacity is not None
    result = suite_schedule.project(
        [q.scheduled_job(j) for j in jobs],
        capacity,
        capacity.packing.stagger
        if capacity.packing and capacity.packing.pooled
        else 0,
    )
    return {
        **result,
        "mem_mb": capacity.mem,
        "cpu": capacity.cpu,
        "disk": capacity.disk,
    }


def cut_for_resources(
    cut: Callable[[dict[str, float]], list[dict[str, Any]]],
    jobs: list[dict[str, Any]],
    q: Queue,
) -> list[dict[str, Any]]:
    """Try coarser and finer legal cuts, using one host snapshot for all."""
    cfg = q.cfg
    if cfg.get("explicit_chunk") or not jobs:
        return jobs
    projection = project_queue(q, jobs)
    capacity = q.capacity
    assert capacity is not None
    work = [q.scheduled_job(j) for j in jobs]
    dimensions = [
        sum(j.demand.mem * j.entry["est"] for j in work) / max(1, capacity.mem),
        sum(j.demand.cpu * j.entry["est"] for j in work) / max(1, capacity.cpu),
    ]
    dimensions.extend(
        sum(j.demand.disk_mean(path) * j.entry["est"] for j in work)
        / max(1, room)
        for path, room in capacity.disk.items()
        if room > 0
    )
    dimensions.extend(
        sum(j.entry["est"] for j in work if j.demand.kind == kind) / cap
        for kind, cap in capacity.caps.items()
        if cap > 0
    )
    lower = max(dimensions)
    whole = float(cfg["chunk_minutes"]) * 60
    target = float(cfg.get("target_minutes") or 0) * 60
    base = min(whole, max(MIN_CHUNK_SECONDS, (target or lower) / 2))
    proposals: list[dict[str, float]] = [{}]
    for single, cluster in (
        (base, base * 2 / 3),
        (base * 2 / 3, base / 2),
        (base / 2, base / 3),
    ):
        proposals.append(
            {
                suite_shape.SINGLE: max(MIN_CHUNK_SECONDS, single),
                suite_shape.CLUSTER: max(MIN_CHUNK_SECONDS, cluster),
            }
        )
    if not target:
        half = max(MIN_CHUNK_SECONDS, whole / 2)
        long_kinds = {j.demand.kind for j in work if j.entry["est"] > half}
        proposals.extend({kind: half} for kind in sorted(long_kinds))

    def cut_risk(candidate: list[dict[str, Any]], finish: float) -> float:
        longest = max(
            (
                float(j["est"])
                for j in candidate
                if len(suite_plan.groups(j.get("tests") or [])) > 1
            ),
            default=0.0,
        )
        return max(0.0, longest - 2 * finish / 3)

    finish = projection["finish_s"]
    trials = [(finish, cut_risk(jobs, finish), len(jobs), 0)]
    for i, limits in enumerate(proposals[1:], 1):
        candidate = cut(limits)
        finish = project_queue(q, candidate)["finish_s"]
        trials.append((finish, cut_risk(candidate, finish), len(candidate), i))
    best = min(
        trials, key=(lambda trial: (trial[0], trial[3])) if target else None
    )
    _, _, _, i = next((trial for trial in trials if trial[0] <= target), best)
    limits = proposals[i]
    if limits:
        cfg["chunk_by_kind"] = {k: round(v / 60, 1) for k, v in limits.items()}
    return cut(limits)


def refuse_new_plan(args: argparse.Namespace) -> None:
    """--resume takes nothing that would plan the queue anew."""
    if (
        args.suites
        or getattr(args, "full", False)
        or getattr(args, "review", False)
    ):
        die("--resume continues a queue; give no suites with it")
    if getattr(args, "dial", None) is not None:
        die("--resume keeps the queue's own dial; give no --dial with it")
    if getattr(args, "random_order", False) or (
        getattr(args, "random_seed", None) is not None
    ):
        die(
            "--resume keeps the queue's own order; give no "
            "--random-order or --random-seed with it"
        )
    if getattr(args, "changed_since", None) or getattr(args, "must_run", None):
        die(
            "--resume keeps the queue's own plan; give no "
            "--changed-since or --must-run with it"
        )


def change_resumed(args: argparse.Namespace, cfg: dict[str, Any]) -> None:
    """Put what --resume may change into the queue's config, and refuse
    the other settings unless they are the queue's own."""
    if getattr(args, "snapshots", False) and not cfg.get("snapshots"):
        die("--resume keeps the queue's own --snapshots setting")
    if getattr(args, "no_fork", False):
        cfg["fork"] = False
    if getattr(args, "timewarp", False) and not cfg.get("timewarp"):
        die("--resume keeps the queue's own --timewarp setting")
    budget = getattr(args, "timewarp_budget", None)
    if budget is not None and budget != cfg.get(
        "timewarp_budget", suite_run.TIMEWARP_BUDGET
    ):
        die("--resume keeps the queue's own --timewarp-budget setting")
    tw_vcpus = getattr(args, "timewarp_vcpus", None)
    if tw_vcpus and tw_vcpus != cfg.get("timewarp_vcpus"):
        die("--resume keeps the queue's own --timewarp-vcpus setting")
    if args.max_vms is not None:
        cfg["max_vms"] = args.max_vms
    if getattr(args, "max_clusters", None) is not None:
        cfg["max_clusters"] = args.max_clusters
    if (
        resource := resource_target_arg(getattr(args, "resource_target", None))
    ) is not None:
        cfg["resource_target"] = resource
    if getattr(args, "placed_skips_fail", None) is not None:
        cfg["placed_skips_fail"] = args.placed_skips_fail
    if getattr(args, "require", None) is not None:
        cfg["require"] = args.require
    if getattr(args, "weight", None) is not None:
        cfg["weight"] = _weight_arg(args.weight)
    if getattr(args, "disk_floor", None) is not None:
        cfg["disk_floor"] = _disk_floor_arg(args.disk_floor)


def resume_queue(args: argparse.Namespace) -> int:
    from . import queue_hosts

    refuse_new_plan(args)
    if queue_hosts.is_spread(args.resume):
        for flag, dest in _RESUME_CHANGES:
            if getattr(args, dest, None) not in (None, False):
                die(
                    f"{flag}: this queue runs on several hosts; change "
                    f"its limits with --set {args.resume}, and give "
                    "--resume alone"
                )
        return queue_hosts.resume(args.resume, args.json)
    qdir = Path(os.path.abspath(os.path.expanduser(args.resume)))
    try:
        saved: dict[str, Any] = json.loads((qdir / STATE).read_text())
    except (OSError, ValueError) as e:
        die(f"cannot read {qdir / STATE}: {e}")
    _resolve_create_options(saved["config"])
    shapes = saved["config"].get("shapes") or {}
    for name in sorted({job_shape(j) for j in saved["jobs"]}):
        if disk := shapes.get(name, {}).get("disk"):
            try:
                suite_shape.check_disk(name, disk)
            except suite_shape.ShapeError as e:
                die(f"cannot resume {qdir}: {e}")
    change_resumed(args, saved["config"])
    held = _lock(qdir)
    q = Queue(qdir, saved, Ops(saved["config"], qdir), args.json)
    q.log(f"resuming {qdir}")
    if saved["config"].get("snapshots"):
        from .mem_snapshot import host_problems

        problems = host_problems()
        if problems:
            # A queue another tool wrote (ltvm bisect on a remote
            # host) asks for snapshots without knowing the host.
            saved["config"]["snapshots"] = False
            q.log(
                f"snapshots: off ({problems[0]}); machines clean up and format"
            )
    prepare_resume(q)
    if note := plan_forks(saved["jobs"], saved["config"]):
        q.log(note)
    return _run(q, held)


class QueuePlanner:
    """Cuts the jobs of a new queue.  They are cut more than once, as what
    they would run on becomes known; this holds what each cut asks about
    a suite, a subtest or a shape, and what the last one left out.

    Raises suite_plan.PlanError for what cannot be planned."""

    def __init__(self, args: argparse.Namespace, cfg: dict[str, Any]) -> None:
        self.args = args
        self.cfg = cfg
        self.tree = tree = Path(str(scripts_tree(cfg)))
        self.headers = headers = ltsh_queue.QueueHeaders(tree, cfg)
        # Subtests that will skip or are left out, for the notes.
        self.no_zfs: dict[str, None] = {}
        self.no_rdma: dict[str, None] = {}
        self.no_ssk: dict[str, None] = {}
        self.slow_out: dict[str, None] = {}
        self.stray: dict[str, list[str]] = {}
        self._slow: dict[str, list[str]] = {}
        self.specs, self.selections = selections_from_args(args, cfg)
        headers.load(self.specs)
        if not cfg.get("zfs"):
            cfg["zfs_problem"] = zfs_shape_problem(
                cfg, cfg["shapes"][suite_shape.SINGLE]
            )
        self.fitted = fitted = fit_shapes(self.specs, cfg)
        headers.original = {
            fit.tag: spec.shape or cfg["default_shape"]
            for spec, fit in zip(self.specs, fitted, strict=True)
        }
        for spec in fitted[:]:
            if (
                spec.suite in headers.problems
                and suite_plan.list_subtests(tree, spec.suite) is None
            ):
                headers.exclude(
                    spec,
                    "(suite)",
                    "\n".join(headers.problems[spec.suite]),
                    "FAIL",
                )
                fitted.remove(spec)
        self.dial = dial_from_args(args, cfg)
        self.must_run = must_run_from_args(args, cfg)

        self.store = suite_plan.TimingStore()
        # Never run: it says which machines the jobs get, and what room
        # the host has for them.
        self.planning = Queue(
            Path("."),
            {"config": cfg, "jobs": [], "vms": []},
            Ops(cfg, Path(".")),
        )
        self.rates = self.store.timewarp_rates()
        self.fork_note: str | None = None
        self.fork_problem = (
            suite_fork.host_problem() if cfg.get("fork") else None
        )

    def omit(self, spec: suite_plan.SuiteSpec, test: str) -> bool:
        cfg, headers = self.cfg, self.headers
        needs = headers.needs(spec.suite, test)
        if suite_needs.wants_rdma(spec.suite, test, needs):
            if "rdma_problem" not in cfg:
                cfg["rdma_problem"] = rdma_shape_problem(cfg)
            if cfg["rdma_problem"]:
                self.no_rdma.setdefault(f"{spec.label} {test}")
        if suite_needs.wants_ssk(spec.suite, test, needs):
            if "ssk_problem" not in cfg:
                cfg["ssk_problem"] = ssk_shape_problem(
                    cfg, cfg["shapes"][suite_shape.SINGLE]
                )
            own = cfg["shapes"][spec.shape or suite_shape.SINGLE]
            if cfg["ssk_problem"] and not own.get("ssk"):
                self.no_ssk.setdefault(f"{spec.label} {test}")
        shape = cfg["shapes"][spec.shape or cfg["default_shape"]]
        slow = not (
            cfg.get("slow") or shape.get("slow") or "SLOW=yes" in spec.env
        ) and bool(
            needs and needs.fills and test in self.slow_subtests(spec.suite)
        )
        return headers.check(spec, test, slow=slow)

    def place_subtest(
        self, spec: suite_plan.SuiteSpec, test: str
    ) -> tuple[str, str] | None:
        cfg, headers = self.cfg, self.headers
        needs = headers.needs(spec.suite, test)
        if cfg.get("zfs_problem") and suite_needs.wants_zfs(
            spec.suite, test, needs
        ):
            self.no_zfs.setdefault(f"{spec.label} {test}")
        if needs and needs.header:
            name = headers.placed[(spec.tag, test)]
            if name == spec.shape:
                return None
        else:
            name = subtest_shape(spec, test, cfg)
        if name is None:
            return None
        shapes = cfg["shapes"]
        if self.dial is not None:
            self.dial.shape_gb[name] = suite_shape.size(shapes[name])[2] / 1024
        return name, str(shapes[name]["kind"])

    def wall_factor(self, suite: str, shape: str) -> float:
        cfg, planning = self.cfg, self.planning
        if not cfg.get("timewarp") or planning.ops.is_cluster(shape):
            return 1.0
        if "timewarp_shapes" in cfg and shape not in cfg["timewarp_shapes"]:
            return 1.0
        key = planning.timewarp_key(
            {"suite": suite, "shape": shape}, planning.planned_vcpus(shape)
        )
        profile = key.rsplit("|", 1)[0]
        values = self.rates.get(key) or [
            v
            for other, samples in self.rates.items()
            if other.rsplit("|", 1)[0] == profile
            for v in samples
        ]
        return float(statistics.median(values)) if values else 1.0

    def known_seconds(self, suite: str) -> dict[str, float]:
        """CI's times, and a header's for a subtest CI's lack."""
        ci = {} if self.args.no_ci else suite_plan.ci_means(suite)
        slow = dict.fromkeys(
            self.slow_subtests(suite), suite_slow.DEFAULT_SECONDS
        )
        return {**slow, **self.headers.durations(suite), **ci}

    def slow_subtests(self, suite: str) -> list[str]:
        if suite not in self._slow:
            needs = self.headers.suites.get(suite, {})
            self._slow[suite] = suite_slow.slow_subtests(
                self.tree,
                suite,
                "zfs" if self.cfg["zfs"] else "ldiskfs",
                [t for t, n in needs.items() if n.slow],
            )
        return self._slow[suite]

    def left_out(self, spec: suite_plan.SuiteSpec, shape: str) -> list[str]:
        """What the framework skips there for want of SLOW=yes."""
        if self.cfg["shapes"][shape].get("slow") or "SLOW=yes" in spec.env:
            return []
        return self.slow_subtests(spec.suite)

    def cut(self, limits: dict[str, float]) -> list[dict[str, Any]]:
        cfg, headers = self.cfg, self.headers
        result = suite_plan.plan(
            self.fitted,
            self.tree,
            cfg["chunk_minutes"] * 60,
            chunk_by_kind=limits,
            wall_factor=self.wall_factor,
            store=self.store,
            fstype="zfs" if cfg["zfs"] else "ldiskfs",
            selections=self.selections,
            ci=self.known_seconds,
            shape_tags={
                n: suite_shape.tag(v, cfg) for n, v in cfg["shapes"].items()
            },
            dial=self.dial,
            subtest_shape=self.place_subtest,
            left_out=self.left_out,
            omit=self.omit,
            fills=headers.fills,
            must_run=self.must_run,
            keeps_mount=lambda shape: keeps_mounted(cfg, cfg["shapes"][shape]),
        )
        self.slow_out.clear()
        for j in result:
            for t in j.get("left_out") or []:
                self.slow_out.setdefault(f"{suite_label(j)} {t}")
        mark_fresh(result, headers.suites, cfg)
        self.fork_note = plan_forks(
            result, cfg, check=lambda: self.fork_problem
        )
        return result

    def plan(self) -> list[dict[str, Any]]:
        """The queue's jobs."""
        cfg, headers, planning = self.cfg, self.headers, self.planning
        jobs = self.cut({})
        plan_timewarp(cfg, jobs)
        if self.rates and cfg.get("timewarp_shapes"):
            jobs = self.cut({})
        planning.state["jobs"] = jobs
        planning.disk = DiskWatch(planning, disk_floor.floor_of(cfg))
        planning.plan_pending_forks(expire=False)
        planning.refresh_resources()
        jobs = cut_for_resources(self.cut, jobs, planning)
        headers.job_checks(jobs)
        if (seed := random_seed(cfg)) is not None:
            headers.order_jobs(seed, jobs)
        self.stray = unclassified(self.args, self.specs, self.tree)
        if self.dial:
            left_by = self.dial.record.get("left_out_by", {})
            for spec in self.fitted:
                for test in left_by.get(spec.tag, ()):
                    headers.exclude(spec, test, "left out by the dial")
        if headers.exclusions:
            cfg["header_exclusions"] = headers.exclusions
        return jobs

    def print_notes(self, verbose: bool) -> None:
        """Say on stderr which subtests will not run, or run where their
        list does not say."""
        cfg = self.cfg
        for tag, left in self.stray.items():
            print(
                f"note: {tag}: {len(left)} subtests in no list of {self.args.subtests_file}, "
                f"run on the cluster"
                + (f": {' '.join(left)}" if verbose else ""),
                file=sys.stderr,
            )
        for skipped, kind, problem in (
            (self.no_zfs, "ZFS-only", cfg.get("zfs_problem")),
            (self.no_rdma, "InfiniBand", cfg.get("rdma_problem")),
            (self.no_ssk, "shared key", cfg.get("ssk_problem")),
        ):
            if skipped:
                reason = str(problem).splitlines()[0]
                print(
                    f"note: {len(skipped)} {kind} subtests will skip, {reason}"
                    + (f": {', '.join(skipped)}" if verbose else ""),
                    file=sys.stderr,
                )
        for test, why in cfg.get("nested_whole", {}).items():
            print(f"note: {test} {why}", file=sys.stderr)
        if self.slow_out:
            print(
                f"note: {len(self.slow_out)} slow subtests are left out (--slow runs them)"
                + (f": {', '.join(self.slow_out)}" if verbose else ""),
                file=sys.stderr,
            )


def check_plan(cfg: dict[str, Any], jobs: list[dict[str, Any]]) -> None:
    """Refuse a job on a shape that cannot run it."""
    from . import nvme_pi

    for j in jobs:
        shape = job_shape(j)
        if cfg["shapes"][shape].get("ost_pi"):
            if problem := nvme_pi.suite_problem(j["suite"]):
                die(problem)
            if suite_shape.on_zfs(
                cfg, cfg["shapes"][shape]
            ) or "FSTYPE=zfs" in j.get("env", []):
                die(f"shape {shape}: NVMe PI requires ldiskfs")
    if cfg.get("interop"):
        lone = sorted({job_shape(j) for j in jobs if j["kind"] != "cluster"})
        if lone:
            die(
                f"--server-tree runs on clusters; shape {lone[0]} is a single "
                f"VM (put its suites on a cluster shape)"
            )
        for shape in sorted({job_shape(j) for j in jobs}):
            for role in _named_roles(cfg["interop"]):
                problem = suite_shape.role_problem(cfg["shapes"][shape], role)
                if problem:
                    die(f"shape {shape} has no {role} of its own: {problem}")
    if cfg["max_clusters"] == 0 and any(
        j["kind"] == suite_shape.CLUSTER for j in jobs
    ):
        die("cluster jobs are planned but --max-clusters is 0")


def check_must_run(
    needed: dict[str, Any] | None, exclusions: list[dict[str, str]]
) -> None:
    """Refuse a --must-run that no job runs, unless the exclusions
    already say why."""
    for m in (needed or {}).get("not_planned", []):
        if suite_plan.ASKED in m["reasons"] and not any(
            e["suite"] == m["suite"] and e["subtest"] in {m["name"], "(suite)"}
            for e in exclusions
        ):
            die(
                f"--must-run {m['suite']}={m['name']}: {m['why']}; queue the "
                "suite, or widen its selection"
            )


@dataclass
class QueuePlan:
    """A new queue as planned: what --dry-run reports, and what it starts
    from."""

    cfg: dict[str, Any]
    jobs: list[dict[str, Any]]
    exclusions: list[dict[str, str]]
    dial: suite_plan.Dial | None
    # The mandatory subtests (suite_plan.MustRun.record).
    needed: dict[str, Any] | None
    cost: dict[str, Any]
    projection: dict[str, Any]
    fork_note: str | None
    # By suite, the subtests a split --subtests-file does not list.
    stray: dict[str, list[str]]
    # With --host, each host's part of the jobs.
    shares: list[queue_hosts.Share] | None

    def show(self) -> None:
        from . import queue_hosts

        print_plan(
            self.jobs,
            self.cfg,
            self.dial.record if self.dial else None,
            self.needed,
            self.cost,
            None if self.shares else self.projection,
        )
        for line in queue_hosts.share_lines(self.shares or []):
            print(line)


def report_dry_run(plan: QueuePlan, use_json: bool) -> int:
    if plan.fork_note:
        print(plan.fork_note, file=sys.stderr)
    if use_json:
        out: dict[str, Any] = {
            "config": plan.cfg,
            "jobs": plan.jobs,
            "unclassified": plan.stray,
        }
        out["plan_cost"] = plan.cost
        if plan.shares is None:
            out["schedule"] = plan.projection
        else:
            out["hosts"] = {
                s.host.name: {
                    "jobs": [j["id"] for j in s.jobs],
                    "estimate_s": round(s.finish),
                }
                for s in plan.shares
            }
        if plan.exclusions:
            out["excluded"] = plan.exclusions
        if plan.needed:
            out["must_run"] = plan.needed
        if plan.dial:
            out["dial"] = plan.dial.record
            out["dial_table"] = plan.dial.rows
        print(json.dumps(out, indent=2))
    else:
        plan.show()
    return (
        EXIT_ERROR
        if any(e["status"] == "FAIL" for e in plan.exclusions)
        else EXIT_OK
    )


def start_queue(
    args: argparse.Namespace, plan: QueuePlan, found: dict[str, dict[str, Any]]
) -> int:
    """Make the planned queue's directory and run it, on this host or, as
    *found* describes them, on others."""
    from . import queue_hosts

    cfg, jobs, dial, shares = plan.cfg, plan.jobs, plan.dial, plan.shares
    if shares is None:
        check_variants(cfg, jobs)
        check_rdma(cfg, jobs)
    if shares is None and jobs and cfg.get("snapshots"):
        from .mem_snapshot import host_problems

        problems = host_problems()
        if problems:
            die(f"--snapshots: {problems[0]}")

    qdir = (
        Path(os.path.abspath(os.path.expanduser(args.queue_dir)))
        if args.queue_dir
        else default_qdir()
    )
    if (qdir / STATE).exists():
        die(f"{qdir} already holds a queue; continue it with --resume {qdir}")
    qdir.mkdir(parents=True, exist_ok=True)
    if dial:
        dial.record["table"] = str(
            write_dial_table(dial.rows, qdir / DIAL_TABLE)
        )
    cfg["owner"] = f"suite-queue:{qdir}"
    state: dict[str, Any] = {
        "version": 1,
        "config": cfg,
        "jobs": jobs,
        "vms": [],
        "schedule": plan.projection,
        "started": now(),
        "finished": None,
    }
    if dial and dial.record:
        state["dial"] = dial.record
    if plan.needed:
        state["must_run"] = plan.needed
    if shares is not None:
        del state["schedule"]
        write_exclusions(qdir, plan.exclusions)
        if not args.json:
            plan.show()
        return queue_hosts.start(shares, found, state, qdir, args.json)
    ops = Ops(cfg, qdir)
    q = Queue(qdir, state, ops, args.json)
    taken = machines_in_the_way(q)
    if taken:
        die(
            f"VM or cluster {taken[0]} exists already; give another "
            f"--prefix, or destroy it ({' '.join(taken)})"
        )
    held = _lock(qdir)
    q.save()
    write_exclusions(qdir, plan.exclusions)
    if not args.json:
        plan.show()
    q.log(f"queue in {qdir}")
    if plan.fork_note:
        q.log(plan.fork_note)
    return _run(q, held)


def cmd_suite_queue(args: argparse.Namespace) -> int:
    from . import queue_hosts

    use_json = args.json
    if getattr(args, "probe_host", None):
        return queue_hosts.answer_probe(args.probe_host)
    if getattr(args, "status", None) is not None:
        return cmd_queue_status(args.status, use_json)
    if getattr(args, "host", None) and (
        args.resume
        or getattr(args, "stop", None)
        or getattr(args, "set_dir", None)
    ):
        die("a queue keeps the hosts it was started with; drop --host")
    for flag, value in (
        ("--stop", getattr(args, "stop", None)),
        ("--set", getattr(args, "set_dir", None)),
    ):
        if value and (args.suites or args.resume):
            die(
                f"{flag} acts on a queue that exists; give no suites or --resume"
            )
    if getattr(args, "stop", None):
        return cmd_queue_stop(args.stop, getattr(args, "stop_wait", 60))
    if getattr(args, "set_dir", None):
        return cmd_queue_set(args)
    if getattr(args, "subtests_key", None) and not args.subtests_file:
        args.subtests_file = str(suite_plan.SUITE_DATA / "cluster-subsets.json")
    if args.resume:
        return resume_queue(args)

    if not args.lustre_tree and not getattr(args, "image_lustre", False):
        die("--lustre-tree is required, or --image-lustre to run the image's")
    if getattr(args, "full", False) and getattr(args, "review", False):
        die("--full and --review are two suite lists; give one")
    if getattr(args, "full", False) or getattr(args, "review", False):
        try:
            args.suites = with_full(
                args.suites or [],
                bool(args.zfs),
                review=bool(getattr(args, "review", False)),
            )
        except suite_plan.PlanError as e:
            die(str(e))
    cfg = config_from_args(args)
    try:
        planner = QueuePlanner(args, cfg)
        jobs = planner.plan()
    except suite_plan.PlanError as e:
        die(str(e))
    headers, dial = planner.headers, planner.dial
    if not jobs and not headers.exclusions:
        die("the selections leave no subtest to run")
    verbose = bool(getattr(args, "verbose", False))
    if verbose:
        cfg["verbose_exclusions"] = True
    headers.report(verbose=verbose)
    check_plan(cfg, jobs)
    planner.print_notes(verbose)
    needed = planner.must_run.record if planner.must_run else None
    check_must_run(needed, headers.exclusions)
    cost = plan_cost(jobs, cfg, dial.rows if dial else None, needed)
    projection = project_queue(planner.planning, jobs)
    shares, found = (
        queue_hosts.plan(args.host, cfg, jobs, planner.planning)
        if getattr(args, "host", None)
        else (None, {})
    )
    planner.planning.close_forks()
    table = getattr(args, "dial_table", None)
    if dial and table:
        dial.record["table"] = str(write_dial_table(dial.rows, Path(table)))
    plan = QueuePlan(
        cfg=cfg,
        jobs=jobs,
        exclusions=headers.exclusions,
        dial=dial,
        needed=needed,
        cost=cost,
        projection=projection,
        fork_note=planner.fork_note,
        stray=planner.stray,
        shares=shares,
    )
    if args.dry_run:
        return report_dry_run(plan, use_json)
    return start_queue(args, plan, found)


# What --resume may change of a queue of this host.
_RESUME_CHANGES = (
    ("--max-vms", "max_vms"),
    ("--max-clusters", "max_clusters"),
    ("--resource-target", "resource_target"),
    ("--disk-floor", "disk_floor"),
    ("--weight", "weight"),
    ("--no-fork", "no_fork"),
    ("--require", "require"),
    ("--placed-skips-fail", "placed_skips_fail"),
    ("--snapshots", "snapshots"),
    ("--timewarp", "timewarp"),
    ("--timewarp-budget", "timewarp_budget"),
    ("--timewarp-vcpus", "timewarp_vcpus"),
)


def write_exclusions(qdir: Path, rows: list[dict[str, Any]]) -> None:
    if rows:
        (qdir / "pre-run-results.json").write_text(
            json.dumps(rows, indent=2) + "\n"
        )


def machines_in_the_way(q: Queue) -> list[str]:
    """The names the queue would give its machines that are taken."""
    used = {job_shape(j) for j in q.jobs()}
    taken = []
    for kind in suite_shape.KINDS:
        kinds = [x for x in used if q.kind_of(x) == kind]
        for i in range(1, q.max_of(kind) + 1 if kinds else 1):
            name = q.machine_name(kind, i)
            if any(q.ops.exists(name, x) for x in kinds):
                taken.append(name)
    return taken


def _run(q: Queue, held: Any) -> int:
    old_term = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        return _run_held(q, held)
    finally:
        signal.signal(signal.SIGTERM, old_term)


def _run_held(q: Queue, held: Any) -> int:
    q.disk = DiskWatch.for_queue(q)
    q.disk.start()
    q.watch = QueueWatch.for_queue(q)
    if q.watch is not None:
        q.watch.start()
        # Other queues on the host share it with this one from now.
        q.registration = queue_share.register(
            q.ops.owner,
            q.qdir,
            float(q.cfg.get("weight") or 1.0),
            q.cfg.get("target_minutes"),
        )
    try:
        if q.jobs():
            q.run()
    except KeyboardInterrupt as e:
        if isinstance(e, _Stopped):
            q.log("stopped by `ltvm suite queue --stop`")
        if q.watch is not None:
            q.watch.stop()
        q.disk.stop()
        q.stop()
        live = [r for r in q.state["vms"] if r["destroyed"] is None]
        vms = [
            r["name"]
            for r in live
            if q.kind_of(str(r.get("shape") or "single")) != "cluster"
        ]
        clusters = [r["name"] for r in live if r["name"] not in vms]
        children = [str(r["child"]["pid"]) for r in live if r.get("child")]
        give_up = []
        if children:
            give_up.append(f"kill -- -{' -'.join(children)}")
        if vms:
            give_up.append(f"ltvm destroy {' '.join(vms)}")
        if clusters:
            give_up.append(f"ltvm cluster destroy {' '.join(clusters)}")
        msg = (
            "stopped.  Runs in the guests go on, and ltvm children "
            "making or removing machines; --resume stops those.  "
            f"Continue with: ltvm suite queue --resume {q.qdir}"
            + (f"\n  or give up: {'; '.join(give_up)}" if give_up else "")
        )
        print(f"\n{msg}", file=sys.stderr)
        try:
            with open(q.qdir / LOG, "a") as f:
                f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
        except OSError:
            pass
        return EXIT_ERROR
    finally:
        if q.registration is not None:
            q.registration.close()
        if q.watch is not None:
            q.watch.stop()
        q.disk.stop()
        q.close_forks()
        held.close()
    with q.lock:
        q.state["finished"] = now()
        q.save()
    summary = summarize(q.qdir, q.state)
    (q.qdir / "summary.json").write_text(json.dumps(summary, indent=1))
    if q.use_json:
        print(json.dumps(summary, indent=2))
    else:
        print_summary(summary)
    return queue_exit(summary)


def queue_exit(summary: dict[str, Any]) -> int:
    """EXIT_UNMET when nothing failed but a mandatory subtest did not
    meet --require; a failed job or placed skip is EXIT_ERROR."""
    reasons = summary.get("fail_reasons") or []
    if not reasons:
        return EXIT_OK
    return EXIT_UNMET if reasons == [MANDATORY_UNMET] else EXIT_ERROR


# -- ltvm suite dial --------------------------------------------------------


def dial_explanation(meta: dict[str, Any], fstype: str) -> list[str]:
    """How --dial works, in paragraphs, with the bundled file's figures
    for *fstype*."""
    n = meta["backends"].get(fstype) or {"suites": 0, "subtests": 0}
    alpha = meta.get("alpha")
    alpha_s = f"{alpha:,.0f}" if isinstance(alpha, (int, float)) else "?"
    pair = "zfs and zfs DNE" if fstype == "zfs" else "ldiskfs and ldiskfs DNE"
    return [
        "ltvm suite queue --dial PCT runs the subtests with the most "
        "estimated bugs caught per GB-hour of VM RAM, until PCT% of the "
        "GB-hours of the subtests it has data for is spent.",
        f"Value.  Each subtest has a value: the estimated bugs it catches "
        f"per run on this backend ({fstype}).  It is a shrunk catch rate, "
        f"(catches + alpha x suite rate) / (runs + alpha), where catches "
        f"and runs are the subtest's own record in Autotest review testing "
        f"from {meta.get('bugs_from')} to {meta.get('bugs_to')}, the suite "
        f"rate is its suite's average, and alpha is {alpha_s} runs.  A "
        f"catch is a failure Rainshadow traced to a fault in the patch "
        f"under test.  The two configurations of the backend ({pair}) "
        f"are summed.  A subtest with few runs is pulled toward its "
        f"suite's rate; one with many keeps its own.",
        f"The values ship with ltvm in {meta['path']}, made "
        f"{meta.get('generated')}: {n['subtests']} subtests of "
        f"{n['suites']} suites for {fstype}.  ltvm asks no service for "
        f"them.",
        "Cost.  A subtest costs GB-hours: ltvm's estimated seconds for it "
        "times the RAM of the shape it runs on, summed over all the "
        "shape's nodes, so a subtest on a 4-node cluster pays for every "
        "node.  The seconds come from Autotest's mean times scaled to "
        "this host (ci), else this host's recent runs (local), else a "
        "single VM's times for a cluster shape with none of its own "
        "(single), else 10 seconds (default).",
        "Budget.  The subtests with a value are ranked by value per "
        "GB-hour, best first.  The dial takes them in that order while "
        "they fit in PCT% of their total GB-hours.  One that does not fit "
        "is left out and the next one tried, so a cheaper one further "
        "down can still fit.  At 100 nothing is left out.  A subtest "
        "estimated at 0 seconds costs nothing and ranks first.",
        "Always run.  These run outside the budget: subtests the data "
        "has no value for (added since, or not run in review testing), "
        "suites the data lacks, and suites ltvm runs whole because it "
        "cannot list their subtests.  Having no data says nothing about "
        "their worth.",
        "Rotation.  With --dial-rotate N, a left-out subtest still runs "
        "when the SHA-1 of the key, suite and subtest is 0 mod N.  The key "
        "is the Lustre tree's HEAD commit, or --dial-key.  The same commit "
        "always gets the same extra slice and an amended one another.  "
        "The slice does not count against the budget.",
        "Share of catches.  The plan reports the share of the summed "
        "value of the subtests with data that the kept ones hold.  If "
        "last year's review testing predicts this run, that is the share "
        "of this run's catches on those subtests, on this backend, that "
        "the dial keeps.  It is an estimate, not a guarantee: a new bug "
        "can fail a low-ranked subtest, and subtests with no data are not "
        "in it.  Autotest still runs every subtest on the pushed patch.",
        "Output.  With --dial the plan prints the shares kept, the "
        "subtests left out, and what --dial 10, 20 ... 100 would keep of "
        "the same selection.  The queue writes one row per subtest of the "
        f"plan to {DIAL_TABLE} and dial-table.json in its directory: the "
        "estimate and its source, the cost, the value (also per 10,000 "
        "runs), value per GB-hour, rank, the GB-hour and catch shares of "
        "every subtest up to that rank, and the decision.  A dry run "
        "writes them with --dial-table FILE, or prints them with --json.",
    ]


def cmd_suite_dial(args: argparse.Namespace) -> int:
    fstype = "zfs" if args.zfs else "ldiskfs"
    try:
        meta = suite_plan.dial_meta()
    except suite_plan.PlanError as e:
        die(str(e))
    paras = dial_explanation(meta, fstype)
    if args.json:
        print(
            json.dumps(
                {"fstype": fstype, **meta, "explanation": paras}, indent=2
            )
        )
        return EXIT_OK
    print(
        "\n\n".join(
            textwrap.fill(p, 72, break_on_hyphens=False, break_long_words=False)
            for p in paras
        )
    )
    return EXIT_OK


# -- ltvm suite queue --status -------------------------------------------


def runner_alive(qdir: Path) -> bool:
    """Whether a runner holds the queue's lock now."""
    try:
        fd = os.open(qdir / LOCK, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(fd)
    return False


def queue_status(
    qdir: Path, state: dict[str, Any], t: float | None = None
) -> dict[str, Any]:
    """Where a queue stands, for a scheduler above ltvm: its jobs, its
    machines, the test work left in VM-minutes by the jobs' estimates,
    and when it would finish at the machines it has now."""
    t = now() if t is None else t
    cfg = state["config"]
    ops = Ops(cfg, qdir)
    counts = {"total": 0, "done": 0, "running": 0, "waiting": 0, "failed": 0}
    subtests = {"pass": 0, "fail": 0, "skip": 0}
    # Per kind of machine: seconds of work left, and the longest job.
    left: dict[str, float] = {}
    longest: dict[str, float] = {}
    vm_s = 0.0
    for job in state["jobs"]:
        counts["total"] += 1
        st = job["state"]
        if st == "done":
            counts["done"] += 1
        elif st == "failed":
            counts["failed"] += 1
        elif st in ("running", "assigned"):
            counts["running"] += 1
        else:
            counts["waiting"] += 1
        atts = job.get("attempts") or []
        if st in ("done", "failed") and atts:
            c = atts[-1].get("counts") or {}
            subtests["pass"] += int(c.get("PASS", 0))
            subtests["skip"] += int(c.get("SKIP", 0))
            subtests["fail"] += sum(
                int(v) for k, v in c.items() if k not in ("PASS", "SKIP")
            )
        if st in ("done", "failed"):
            continue
        est = float(job.get("est") or 0)
        if st == "running" and atts and not atts[-1].get("ended"):
            att = atts[-1]
            ran = t - float(att["started"]) - paused_seconds(att, t)
            est = max(0.0, est - ran)
        shape = job_shape(job)
        try:
            spec = ops.spec(shape)
        except (KeyError, ValueError):
            spec = {"kind": suite_shape.SINGLE}
        kind = str(spec.get("kind") or suite_shape.SINGLE)
        try:
            nodes = suite_shape.size(spec)[0]
        except (KeyError, ValueError, TypeError):
            nodes = 1
        left[kind] = left.get(kind, 0.0) + est
        longest[kind] = max(longest.get(kind, 0.0), est)
        vm_s += est * nodes
    machines: dict[str, int] = {}
    vms = 0
    for rec in state.get("vms") or []:
        if rec.get("destroyed") is None and rec.get("booted"):
            kind = str(rec.get("kind") or suite_shape.SINGLE)
            machines[kind] = machines.get(kind, 0) + 1
            vms += int(rec.get("nodes") or 1)
    alive = runner_alive(qdir) and not state.get("finished")
    held: list[dict[str, Any]] = []
    for rec in state.get("vms") or [] if alive else []:
        w = rec.get("waiting")
        if not w or rec.get("destroyed") is not None or rec.get("booted"):
            continue
        reason = str(w["reason"])
        if reason == "create":
            _, inside = launch_waits.read(qdir / "vms" / f"{rec['name']}.waits")
            reason = inside or reason
        held.append(
            {
                "machine": rec["name"],
                "reason": reason,
                "label": wait_label(reason),
                "since": w["since"],
                "held_s": round(t - float(w["since"])),
            }
        )
    eta_s: float | None = 0.0
    for kind, work in left.items():
        have = machines.get(kind, 0)
        if have == 0:
            eta_s = None
            break
        assert eta_s is not None
        eta_s = max(eta_s, longest[kind], work / have)
    target = cfg.get("target_minutes")
    started = state.get("started")
    out: dict[str, Any] = {
        "queue_dir": str(qdir),
        "owner": ops.owner,
        "running": alive,
        "weight": float(cfg.get("weight") or 1.0),
        "target_minutes": target,
        "started": started,
        "finished": state.get("finished"),
        "elapsed_s": round(t - started) if started else None,
        "jobs": counts,
        "subtests": subtests,
        "machines": {
            "single": machines.get(suite_shape.SINGLE, 0),
            "cluster": machines.get(suite_shape.CLUSTER, 0),
            "vms": vms,
        },
        "work_left": {
            "vm_minutes": round(vm_s / 60, 1),
            "single_minutes": round(left.get(suite_shape.SINGLE, 0) / 60, 1),
            "cluster_minutes": round(left.get(suite_shape.CLUSTER, 0) / 60, 1),
        },
        "eta_s": None if eta_s is None or not alive else round(eta_s),
        "eta": None if eta_s is None or not alive else round(t + eta_s),
        "limits": {
            "max_vms": cfg.get("max_vms"),
            "max_clusters": (
                cfg.get("max_clusters")
                if "resource_target" in cfg
                else slots_of(suite_shape.CLUSTER, cfg)
            ),
            **(
                {"resource_target": cfg["resource_target"]}
                if "resource_target" in cfg
                else {}
            ),
        },
        "pending_set": pending_control(qdir) if alive else None,
        "held": held,
        "short": (
            {
                "reasons": short["reasons"],
                "since": short["since"],
                "held_s": round(t - float(short["since"])),
            }
            if alive and (short := state.get("short"))
            else None
        ),
        "disk": disk_status(cfg, state),
    }
    if target and started and alive:
        rest = started + float(target) * 60 - t
        out["machines_for_target"] = {
            kind: (
                None if rest <= longest.get(kind, 0) else math.ceil(work / rest)
            )
            for kind, work in left.items()
        }
    return out


def disk_status(cfg: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Free space on the filesystems the queue's disks go on, now, and
    the guests QEMU paused on a write error at the runner's last look."""
    dirs = [
        path
        for kind in sorted(queue_disk_kinds(state))
        for path in queue_disk_paths(cfg, kind)
    ]
    try:
        floor = disk_floor.floor_of(cfg)
    except disk_floor.SizeError:
        floor = disk_floor.DEFAULT_FLOOR
    r = disk_floor.room(floor, [], [], watch=dirs)
    out = r.as_dict()
    del out["ok"], out["reason"]
    out["io_error"] = (state.get("disk") or {}).get("io_error") or {}
    return out


def print_status(st: dict[str, Any]) -> None:
    j = st["jobs"]
    m = st["machines"]
    w = st["work_left"]
    state = (
        "running"
        if st["running"]
        else ("finished" if st["finished"] else "stopped")
    )
    eta = (
        f", done in about {_fmt(st['eta_s'])} at this many machines"
        if st["eta_s"] is not None
        else ""
    )
    print(
        f"{st['queue_dir']}: {state}, weight {st['weight']:g}"
        + (
            f", target {st['target_minutes']:g} min"
            if st["target_minutes"]
            else ""
        )
    )
    print(
        f"  jobs: {j['done']} done, {j['running']} running, "
        f"{j['waiting']} waiting, {j['failed']} failed (of {j['total']})"
    )
    print(
        f"  machines: {m['single']} VMs, {m['cluster']} clusters "
        f"({m['vms']} VMs in all)"
    )
    print(f"  work left: {w['vm_minutes']:g} VM-minutes{eta}")
    for h in st.get("held") or []:
        print(
            f"  {h['machine']} held {_fmt(h['held_s'])} for {h['label']}"
            + (", not yet booted" if h["reason"] == "create" else "")
        )
    if short := st.get("short"):
        print(f"  no room for another machine for {_fmt(short['held_s'])}:")
        for reason, detail in short["reasons"].items():
            print(f"    {wait_label(reason)}: {detail}")
    lim = st.get("limits") or {}
    if lim:
        single = lim["max_vms"] if lim["max_vms"] is not None else "uncapped"
        cluster = (
            lim["max_clusters"]
            if lim["max_clusters"] is not None
            else "uncapped"
        )
        line = f"  limits: --max-vms {single}, --max-clusters {cluster}"
        if lim.get("resource_target") is not None:
            line += f", --resource-target {lim['resource_target']:g}%"
        pend = st.get("pending_set")
        if pend:
            asked = ", ".join(f"{k} {v}" for k, v in pend.items() if k != "at")
            line += f" (asked, not yet taken: {asked})"
        print(line)
    disk = st.get("disk") or {}
    for f in disk.get("filesystems") or []:
        print(
            f"  disk: {f['path']} {disk_floor.fmt(f['free'])} free, floor "
            f"{disk_floor.fmt(disk['floor'])}"
            + ("  BELOW THE FLOOR: no new machines" if f["low"] else "")
        )
    for vm, nodes in (disk.get("io_error") or {}).items():
        print(
            f"  {vm}: QEMU paused {', '.join(nodes)} on a disk write error "
            "(io-error)"
        )
    need = st.get("machines_for_target")
    if need:
        parts = [f"{k} {'cannot' if v is None else v}" for k, v in need.items()]
        print(f"  machines for the target: {', '.join(parts)}")


def cmd_queue_status(where: str, use_json: bool) -> int:
    """``--status DIR``: one queue; ``--status`` alone: every queue in
    the host's registry."""
    from . import queue_hosts

    if queue_hosts.is_spread(where):
        return queue_hosts.status(where, use_json)
    if where:
        dirs = [Path(os.path.abspath(os.path.expanduser(where)))]
    else:
        dirs = [
            Path(str(q.info["queue_dir"]))
            for q in queue_share.running()
            if q.info.get("queue_dir")
        ]
    out = []
    for qdir in dirs:
        try:
            state = json.loads((qdir / STATE).read_text())
        except (OSError, ValueError) as e:
            if where:
                die(f"cannot read {qdir / STATE}: {e}")
            continue
        out.append(queue_status(qdir, state))
    if use_json:
        print(json.dumps(out[0] if where else out, indent=2))
    else:
        if not out:
            print("no suite queue is running on this host")
        for st in out:
            print_status(st)
    return EXIT_OK


def _qdir_of(where: str) -> Path:
    qdir = Path(os.path.abspath(os.path.expanduser(where)))
    if not (qdir / STATE).is_file():
        die(f"{qdir}: no {STATE} there; not a suite queue directory")
    return qdir


def pending_control(qdir: Path) -> dict[str, Any] | None:
    """What `--set` asked that the runner has not applied yet."""
    try:
        want = json.loads((qdir / CONTROL).read_text())
    except (OSError, ValueError):
        return None
    return want if isinstance(want, dict) else None


def cmd_queue_set(args: argparse.Namespace) -> int:
    """``--set DIR``: change the limits of a queue.  With a runner, ask
    it through CONTROL (it applies them within a second); without one,
    write them into queue.json under the runner lock, for --resume."""
    from . import queue_hosts

    qdir = _qdir_of(args.set_dir)
    want = {
        "max_vms": args.max_vms,
        "max_clusters": getattr(args, "max_clusters", None),
        "disk_floor": getattr(args, "disk_floor", None),
        "resource_target": getattr(args, "resource_target", None),
    }
    try:
        new = control_values(want)
    except ValueError as e:
        die(f"--set: {e}")
    if new and queue_hosts.is_spread(args.set_dir):
        return queue_hosts.set_limits(
            args.set_dir,
            [
                w
                for k, v in want.items()
                if v is not None
                for w in (f"--{k.replace('_', '-')}", str(v))
            ],
        )
    if not new:
        die(
            "--set: give --max-vms, --max-clusters, --resource-target or --disk-floor"
        )
    said = ", ".join(f"{k} {v}" for k, v in new.items())
    if runner_alive(qdir):
        merged = {**(pending_control(qdir) or {}), **new, "at": now()}
        tmp = qdir / f".{CONTROL}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(merged) + "\n")
        os.replace(tmp, qdir / CONTROL)
        info = runner_info(qdir) or {}
        print(
            f"asked the runner{' (pid ' + str(info['pid']) + ')' if info.get('pid') else ''} "
            f"for {said}; queue.log says when it took them"
        )
        return EXIT_OK
    held = _lock(qdir)
    try:
        state = json.loads((qdir / STATE).read_text())
        state["config"].update(new)
        tmp = qdir / f".{STATE}.tmp"
        tmp.write_text(json.dumps(state, indent=1))
        os.replace(tmp, qdir / STATE)
        (qdir / CONTROL).unlink(missing_ok=True)
    except (OSError, ValueError, KeyError) as e:
        die(f"cannot update {qdir / STATE}: {e}")
    finally:
        held.close()
    print(f"no runner on {qdir}; set {said} for --resume")
    return EXIT_OK


def cmd_queue_stop(where: str, wait: float = 60) -> int:
    """``--stop DIR``: SIGTERM the queue's runner, found by the pid it
    wrote into its lock (checked against the process's start time and
    the host), and wait for it to let the lock go.  The runner stops as
    on Ctrl-C: runs in the guests go on and --resume follows them."""
    from . import queue_hosts

    if queue_hosts.is_spread(where):
        return queue_hosts.stop(where, wait)
    return stop_runner(_qdir_of(where), wait)


def stop_runner(qdir: Path, wait: float) -> int:
    if not runner_alive(qdir):
        print(f"no runner is working on {qdir}")
        return EXIT_OK
    info = runner_info(qdir) or {}
    pid = info.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        die(
            f"the runner of {qdir} did not record its pid (an older ltvm); "
            "stop it with Ctrl-C or kill it by its pid"
        )
    host = os.uname().nodename
    if info.get("host") and info["host"] != host:
        die(f"the runner of {qdir} runs on {info['host']}, not here")
    if info.get("start") is None or proc_start(pid) != info["start"]:
        die(
            f"pid {pid} is no longer the runner of {qdir} (or its start "
            "time cannot be read); not signalling it"
        )
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        print(f"the runner of {qdir} has just ended")
        return EXIT_OK
    except PermissionError:
        die(f"not allowed to signal the runner of {qdir} (pid {pid})")
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if not runner_alive(qdir):
            print(
                f"stopped the runner of {qdir} (pid {pid}).  Runs in the "
                f"guests go on; continue with: ltvm suite queue --resume "
                f"{qdir}"
            )
            return EXIT_OK
        time.sleep(0.2)
    print(
        f"sent SIGTERM to the runner of {qdir} (pid {pid}); it still holds "
        f"its lock after {wait:.0f}s",
        file=sys.stderr,
    )
    return EXIT_ERROR


# -- ltvm suite timings ----------------------------------------------------


def _import_results(root: Path) -> tuple[list[Path], int]:
    if suite_run.inside_stage(root):
        return [], 0
    files: list[Path] = []
    skipped = 0
    for directory, dirs, names in os.walk(root):
        suite_run.prune_stages(directory, dirs)
        dirs.sort()
        if "results.yml" in names:
            if suite_run.RESULT_CLOCK_MARKER in names:
                skipped += 1
            else:
                files.append(Path(directory) / "results.yml")
    return sorted(files), skipped


def cmd_suite_timings(args: argparse.Namespace) -> int:
    store = suite_plan.TimingStore()
    shape = getattr(args, "shape", None) or ""
    fstype = suite_shape.store_key(args.fs, "" if shape == "single" else shape)
    added = 0
    skipped_timewarp = 0
    for d in args.import_dirs or []:
        root = Path(os.path.expanduser(d))
        if not root.is_dir():
            die(f"{root} is not a directory")
        paths, skipped = _import_results(root)
        skipped_timewarp += skipped
        for p in paths:
            suites = suite_run.read_results(p)
            added += store.record(fstype, suites)
    data = store.load()["fstypes"].get(fstype, {})
    names = args.suites or sorted(data)
    out = []
    for name in names:
        subs = data.get(name, {})
        med = {t: float(sorted(v)[len(v) // 2]) for t, v in subs.items() if v}
        out.append(
            {
                "suite": name,
                "subtests": len(med),
                "total_s": round(sum(med.values())),
                "median_s": dict(
                    sorted(med.items(), key=lambda kv: kv[1], reverse=True)
                ),
            }
        )
    if args.json:
        print(
            json.dumps(
                {
                    "store": str(store.path),
                    "fstype": fstype,
                    "added": added,
                    **(
                        {"skipped_timewarp": skipped_timewarp}
                        if skipped_timewarp
                        else {}
                    ),
                    "suites": out,
                },
                indent=2,
            )
        )
        return EXIT_OK
    if args.import_dirs:
        print(f"added {added} durations to {store.path}")
        if skipped_timewarp:
            print(f"skipped {skipped_timewarp} timewarp results files")
    if not out:
        print(f"no {fstype} timings in {store.path}")
    for s in out:
        print(
            f"{s['suite']:<28} {s['subtests']:>5} subtests, "
            f"{_fmt(s['total_s'])} by local medians"
        )
        if args.suites:
            for t, v in list(s["median_s"].items())[:10]:
                print(f"    {t:<12} {_fmt(v):>7}")
    return EXIT_OK


def _fork_builder(lease: int) -> int:
    control = select.poll()
    control.register(lease)
    if control.poll(0):
        os.close(lease)
        return EXIT_ERROR
    request = json.load(sys.stdin)
    qdir = Path(request["queue"])
    cfg = request["config"]
    ops = Ops(cfg, qdir)
    q = Queue(qdir, {"config": cfg, "jobs": [], "vms": []}, ops)
    q.fork_cache = fork_cache.Cache(Path(request["cache"]))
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
            with q.fork_cache.build(digest) as locked:
                if locked and not cancel.is_set():
                    if suite_fork.stale(key):
                        # Another queue may have built it meanwhile.
                        now_key = q._template_inputs(job)
                        if (
                            q.fork_cache.root
                            / vm_fork.template_id(now_key)
                            / vm_fork.MANIFEST
                        ).is_file():
                            return EXIT_OK
                    if not (
                        q.fork_cache.root / digest / vm_fork.MANIFEST
                    ).is_file():
                        q._build_template(name, job, key)
                    return EXIT_OK
            if borrowed := q.fork_cache.borrow(digest):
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


if __name__ == "__main__":
    sys.exit(_fork_builder(int(sys.argv[1])))
