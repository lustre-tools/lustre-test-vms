"""Every ltvm command a suite queue runs, and all it asks of a machine or a
guest: Ops.  The queue's own state is not here, nor any decision of when.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shlex
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import (
    admission,
    deploy,
    failure_capture,
    launch_waits,
    mem_packing,
    mem_pool,
    mem_snapshot_qmp,
    qemu_run,
    queue_share,
    random_order,
    run_console,
    run_record,
    suite_capture,
    suite_fork,
    suite_nested,
    suite_run,
    suite_shape,
    timewarp,
    vm_fork,
    vm_power,
)
from .host_setup import is_macos
from .queue_base import (
    _named_roles,
    fills_targets,
    job_shape,
    kill_group,
    proc_start,
    random_seed,
    run_order,
    sibling_exclusions,
)
from .queue_job import Job
from .suite_run import RunOptions, RunStatus, SuiteTarget, Unreachable
from .suite_shape import keeps_mounted, snapshot_shape_refusal
from .vm_state import ClusterInfo, ClusterNotFound, VMInfo, VMNotFound

# Before a shape's name: the machine its base template is made on.
BASE_OF = "base of "


# The tag of the memory snapshot each machine of a --snapshots queue
# takes of its first mount.
SNAPSHOT_TAG = "queue-mounted"


class NotOurs(RuntimeError):
    """The VM name belongs to a VM this queue did not make, or one it
    could not destroy."""


def _note(f: Any, text: str) -> None:
    """Write a line to an ltvm child's log; a full filesystem loses the
    line, not the command."""
    try:
        f.write(text)
        f.flush()
    except OSError as e:
        if e.errno != errno.ENOSPC:
            raise


def job_order_record(
    cfg: dict[str, Any], job: Job, tests: list[str] | None
) -> dict[str, Any]:
    """What a job's run keeps as random_order.RECORD_FILE.  Its replay
    is one `suite run` of the job's subtests, which gives them the same
    order."""
    seed = random_seed(cfg)
    assert seed is not None
    planned = run_order(cfg, job, tests)
    replay = None
    # `suite run` cannot order the subtests of an inner suite.
    if tests and not job.outer:
        replay = shlex.join(
            [
                "ltvm",
                "suite",
                "run",
                "VM",
                job.suite,
                "--only",
                " ".join(tests),
                "--random-seed",
                str(seed),
            ]
        )
    return random_order.record(seed, job.suite, planned, replay)


def unmerged(cfg: dict[str, Any], spec: dict[str, Any]) -> bool:
    opts = suite_shape.create_opts(cfg, spec["kind"])
    return bool(
        cfg.get("no_ksm")
        or "--no-ksm" in opts
        or spec.get("rdma")
        or suite_fork.shared_ram(opts)
    )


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
        # Said only where it changes the VM, so that ordinary jobs and those
        # with timewarp share a fork template.
        if (
            not cluster
            and self.timewarp_for(shape)
            and not timewarp.by_default()
        ):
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
        queues = queue_share.running()
        me = next((q for q in queues if q.owner == self.owner), None)
        if me is None or not any(
            q.waiting and q.owner != self.owner for q in queues
        ):
            return None
        spec = self.spec(shape)
        nodes = suite_shape.size(spec)[0]
        kind = mem_pool.NODE if self.is_cluster(shape) else mem_pool.SINGLE
        view = admission.share_view(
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
        queues = queue_share.running()
        me = next((q for q in queues if q.owner == self.owner), None)
        if me is None or not any(
            q.waiting and q.owner != self.owner for q in queues
        ):
            return None
        spec = self.spec(shape)
        nodes = suite_shape.size(spec)[0]
        kind = mem_pool.NODE if self.is_cluster(shape) else mem_pool.SINGLE
        view = admission.share_view(
            [],
            kind,
            self.owner,
            busy=mem_packing.cpu_busy(),
            queues=queues,
        )
        if view is None:
            return None
        mb, cpus = admission.queue_want(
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
        self, vm: str, job: Job, run_id: str, *, fresh: bool = False
    ) -> None:
        """Start the run that formats and mounts Lustre as *job* would,
        and stops there (RunOptions.mount_only)."""
        spec = self.spec(job_shape(job))
        env, _sel = suite_run.split_selection(
            suite_shape.env(spec) + list(job.env or [])
        )
        try:
            suite_run.start(
                self._t(vm),
                run_id,
                job.suite,
                RunOptions(
                    env=env,
                    # Jobs of any suite and either SLOW start from a template.
                    slow=not fresh
                    and bool(self.cfg.get("slow") or spec.get("slow")),
                    short_timeouts=bool(self.cfg.get("short_timeouts")),
                    real_nids=self.cfg.get("real_nids"),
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
        job: Job,
        run_id: str,
        reuse: bool = False,
        *,
        fork_mount: str | None = None,
    ) -> None:
        # auster unsets ONLY, EXCEPT, START_AT and STOP_AT from the
        # environment, so they go as its options.
        spec = self.spec(job_shape(job))
        env, sel = suite_run.split_selection(
            suite_shape.env(spec) + list(job.env or [])
        )
        only = job.only
        omitted = (job.except_ or []) + sibling_exclusions(job, only)
        excl = " ".join(x for x in [sel.get("except_"), " ".join(omitted)] if x)
        seed = random_seed(self.cfg)
        order_rec = (
            job_order_record(self.cfg, job, only or job.tests)
            if seed is not None
            else None
        )
        timewarp = suite_run.is_timewarp_run_id(run_id)
        options: dict[str, Any] = {}
        if stop := job.stop_on_error:
            options["stop_on_error"] = stop
        if checks := job.header_checks:
            options["header_checks"] = {
                t: req for t, req in checks.items() if not only or t in only
            }
        if fills_targets(job):
            options["reformat_after"] = True
            reuse = False
            fork_mount = None
        if outer := job.outer:
            options["outer"] = (outer["suite"], outer["subtest"])
        elif job.nested == "whole" and only:
            # auster's --only would also reach the suite the subtest runs.
            env.append(f"{suite_nested.only_var(job.suite)}={' '.join(only)}")
            only = None
        try:
            suite_run.start(
                self._t(vm),
                run_id,
                job.suite,
                RunOptions(
                    only=" ".join(only) if only else sel.get("only"),
                    except_=excl or None,
                    start_at=None if only else sel.get("start_at"),
                    stop_at=None if only else sel.get("stop_at"),
                    env=env,
                    slow=bool(self.cfg.get("slow") or spec.get("slow")),
                    short_timeouts=bool(self.cfg.get("short_timeouts")),
                    real_nids=self.cfg.get("real_nids"),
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

    def nodes_down(self, name: str) -> list[str]:
        """The machine's nodes whose QEMU is known to have ended."""
        try:
            nodes = self._t(name).nodes
        except (Unreachable, RuntimeError, ValueError):
            return [name]
        return suite_run.nodes_down(nodes)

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

    def save_failure(
        self,
        vm: str,
        run_id: str,
        dest: Path,
        *,
        stuck: bool,
        rebooted: list[str],
    ) -> None:
        """What --full-results keeps of a failed run."""
        try:
            t = self._t(vm)
        except (RuntimeError, ValueError):
            return
        failure_capture.capture(
            t, run_id, dest, stuck=stuck, rebooted=rebooted, cfg=self.cfg
        )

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

    def mark_console(self, vm: str) -> dict[str, dict[str, Any]]:
        """Where each VM's serial console ends as an attempt starts."""
        return run_console.mark([n for n, _ in self._per_node(vm, Path())])

    def save_console(
        self,
        vm: str,
        dest: Path,
        run_id: str = "",
        marks: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Each VM's serial console since *marks*, or all of it."""
        nodes = [n for n, _ in self._per_node(vm, dest)]
        run_console.save(nodes, dest, run_id, marks)
