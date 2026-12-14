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
  destroyed and made again; its job is failed once and what was left of
  it requeued once.  A job that ran no subtest at all (a wedged VM) is
  requeued whole, once.

Everything goes in the queue directory: queue.json (the state, rewritten
on every change, which --resume reads), queue.log, vms/<name>.log
(create, deploy and destroy output, a cluster's under its name),
jobs/<job>/ (what `suite collect` makes; a retry in jobs/<job>.retry/)
and summary.json.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import (
    mem_packing,
    mem_pool,
    mem_watch,
    suite_plan,
    suite_run,
    suite_shape,
)
from .qemu_run import die
from .suite_run import RunStatus, SuiteTarget, Unreachable
from .vm_state import (
    EXIT_ERROR,
    EXIT_OK,
    ClusterInfo,
    ClusterNotFound,
    VMInfo,
    VMNotFound,
)

STATE = "queue.json"
LOG = "queue.log"
LOCK = ".runner.lock"
# One blocking wait in the guest lasts this long, so the runner looks at
# the job's time limit in between.
WAIT_WINDOW = 120
# How long a node may not answer before its job is lost.  A crash with
# kdump is back well inside it.
LOST_SECONDS = 600
RETRY_PAUSE = 10
MAX_ATTEMPTS = 2
# A worker whose VM cannot be made this many times in a row stops.
MAX_SETUP_FAILURES = 2
DEFAULT_PREFIX = "ltvmq"
DEFAULT_MAX_VMS = 4
DEFAULT_MAX_CLUSTERS = 1
_CURRENT = re.compile(r"^== \S+ test (\S+?):")
# What auster records beside the subtests: counted only when they fail.
FRAMEWORK_STEPS = frozenset({"setup", "cleanup"})


def now() -> float:
    return time.time()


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
        shapes = self.cfg.get("shapes") or {}
        if shape in shapes:
            out: dict[str, Any] = shapes[shape]
            return out
        if shape == suite_shape.CLUSTER:
            return suite_shape.cluster_default(self.cfg)
        return suite_shape.single_default(self.cfg)

    def is_cluster(self, shape: str) -> bool:
        return bool(self.spec(shape)["kind"] == suite_shape.CLUSTER)

    # Lifecycle, through the checkout's own ltvm.
    def _ltvm(self, name: str, args: list[str], timeout: float) -> bool:
        from .vm_cluster import _ltvm

        # The queue's own owner, whatever the caller's: it is how a
        # worker tells its VMs from another queue's of the same names.
        env = dict(os.environ, LTVM_NO_UPDATE="1", LTVM_OWNER_ID=self.owner)
        log = self.qdir / "vms" / f"{name}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a") as f:
            f.write(f"\n$ ltvm {' '.join(args)}\n")
            f.flush()
            p = subprocess.Popen(
                [*_ltvm(), *args],
                stdout=f,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=env,
                # Out of the runner's process group: a Ctrl-C there
                # must not kill a create, deploy or destroy midway.
                start_new_session=True,
            )
            if self.on_child:
                self.on_child(name, {"pid": p.pid, "start": proc_start(p.pid)})
            try:
                rc = p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                # The whole group: a cluster create's per-node creates
                # outlive their parent otherwise.
                kill_group(p.pid)
                p.wait()
                f.write(f"(timed out after {timeout:.0f}s)\n")
                return False
            finally:
                if self.on_child:
                    self.on_child(name, None)
            f.write(f"(rc={rc})\n")
        return rc == 0

    def _common_create(self) -> list[str]:
        c = self.cfg
        argv: list[str] = []
        for flag, key in (
            ("--root-size", "root_size"),
            ("--disk-cache", "disk_cache"),
            ("--kernel", "kernel"),
        ):
            if c.get(key) is not None:
                argv += [flag, str(c[key])]
        return argv

    def create_argv(self, name: str, shape: str = "single") -> list[str]:
        c = self.cfg
        s = self.spec(shape)
        nics = suite_shape.nic_args(s)
        if s["kind"] == suite_shape.CLUSTER:
            argv = ["cluster", "create", name]
            if c.get("target"):
                argv += ["--target", c["target"]]
            argv += [
                "--vcpus",
                str(s["vcpus"]),
                "--mem",
                str(s["mem"]),
                "--disk-size",
                str(s["disk"]),
            ]
            argv += self._common_create() + nics
            if c.get("no_ksm"):
                argv.append("--no-ksm")
            argv += list(c.get("cluster_create_opts") or [])
            argv += ["--wait", str(c.get("create_wait", 1800))]
            argv += suite_shape.node_specs(name, s)
            for pair in suite_shape.failover_pairs(name, s):
                argv += ["--failover", pair]
            return argv
        argv = ["create", name]
        if c.get("target"):
            argv.append(c["target"])
        mdt_disks, ost_disks = suite_shape.single_disks(s)
        argv += [
            "--vcpus",
            str(s["vcpus"]),
            "--mem",
            str(s["mem"]),
            "--mdt-disks",
            str(mdt_disks),
            "--ost-disks",
            str(ost_disks),
        ]
        disk = s.get("disk") or c.get("disk_size")
        if disk:
            argv += ["--disk-size", str(disk)]
        argv += self._common_create() + nics
        if c.get("no_ksm"):
            argv.append("--no-ksm")
        argv += list(c.get("create_opts") or [])
        argv += ["--wait", str(c.get("create_wait", 1800))]
        return argv

    def deploy_argv(self, name: str, shape: str = "single") -> list[str]:
        c = self.cfg
        if self.is_cluster(shape):
            argv = [
                "cluster",
                "deploy",
                name,
                "--lustre-tree",
                c["lustre_tree"],
            ]
            opts = c.get("cluster_deploy_opts")
        else:
            argv = ["deploy-lustre", name, "--lustre-tree", c["lustre_tree"]]
            opts = c.get("deploy_opts")
        if c.get("zfs"):
            argv.append("--zfs")
        return argv + list(opts or [])

    def create(self, name: str, shape: str = "single") -> bool:
        return self._ltvm(
            name, self.create_argv(name, shape), self.create_timeout(shape)
        )

    def create_timeout(self, shape: str) -> float:
        """create's own --wait for memory, and the boot.  A cluster with
        failover partners makes them after their primaries, two waits."""
        wait = float(self.cfg.get("create_wait", 1800))
        if not self.is_cluster(shape):
            return wait + 900
        if self.spec(shape).get("failover"):
            return 2 * wait + 1800
        return wait + 1800

    def deploy(self, name: str, shape: str = "single") -> bool:
        return self._ltvm(name, self.deploy_argv(name, shape), 3600)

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

    # The watcher's hands (pooled packing).
    def _infos(self, name: str, shape: str) -> list[VMInfo]:
        out = []
        for n in self.nodes(name, shape):
            try:
                out.append(VMInfo.load(n))
            except VMNotFound:
                continue
        return out

    def pause(self, name: str, shape: str = "single") -> bool:
        """QMP stop on every node, so a cluster stops whole.  QMP stop
        pauses the guest's clock too, where SIGSTOP would leave it
        running and the guest would see the gap as a hang."""
        from .vm_commands import qmp_execute

        done: list[VMInfo] = []
        for info in self._infos(name, shape):
            try:
                qmp_execute(info.socket_path, "stop")
            except (OSError, RuntimeError, ValueError):
                for d in done:
                    self._cont(d)
                return False
            done.append(info)
        return bool(done)

    @staticmethod
    def _cont(info: VMInfo) -> bool:
        from .vm_commands import qmp_execute

        try:
            qmp_execute(info.socket_path, "cont")
        except (OSError, RuntimeError, ValueError):
            return False
        return True

    def resume(self, name: str, shape: str = "single") -> bool:
        ok = True
        for info in self._infos(name, shape):
            ok = self._cont(info) and ok
        return ok

    def kill(self, name: str, shape: str = "single") -> bool:
        """SIGKILL every node's QEMU, which frees its memory at once;
        the worker destroys what is left."""
        ok = False
        for info in self._infos(name, shape):
            if info.pid > 0:
                try:
                    os.kill(info.pid, signal.SIGKILL)
                    ok = True
                except ProcessLookupError:
                    ok = True
                except OSError:
                    pass
        return ok

    # The guest, through suite_run.
    def _t(self, name: str) -> SuiteTarget:
        kind = self.kinds.get(name)
        if kind == suite_shape.SINGLE:
            return SuiteTarget(name, "vm", name, [name])
        try:
            c = ClusterInfo.load(name)
        except ClusterNotFound:
            if kind == suite_shape.CLUSTER:
                raise Unreachable(f"cluster {name} is gone") from None
            return SuiteTarget(name, "vm", name, [name])
        return SuiteTarget(
            name,
            "cluster",
            c.local_node().name,
            [n.name for n in c.get_nodes()],
        )

    def start(self, vm: str, job: dict[str, Any], run_id: str) -> None:
        # auster unsets ONLY, EXCEPT, START_AT and STOP_AT from the
        # environment, so they go as its options.
        spec = self.spec(job_shape(job))
        env, sel = suite_run.split_selection(
            suite_shape.single_env(spec) + list(job.get("env") or [])
        )
        only = job.get("only")
        excl = " ".join(
            x
            for x in [sel.get("except_"), " ".join(job.get("except") or [])]
            if x
        )
        try:
            suite_run.start(
                self._t(vm),
                run_id,
                job["suite"],
                only=" ".join(only) if only else sel.get("only"),
                except_=excl or None,
                start_at=None if only else sel.get("start_at"),
                stop_at=None if only else sel.get("stop_at"),
                env=env,
                slow=bool(self.cfg.get("slow") or spec.get("slow")),
            )
        except SystemExit as e:
            raise RuntimeError(f"could not start {run_id} on {vm}") from e

    def wait(self, vm: str, run_id: str, seconds: int) -> None:
        suite_run.wait_for(self._t(vm), run_id, seconds)

    def status(self, vm: str, run_id: str) -> RunStatus | None:
        found = suite_run.query(self._t(vm), run_id, report_done=True)
        return found[0] if found else None

    def collect(self, vm: str, run_id: str, dest: Path) -> bool:
        try:
            suite_run.collect(
                self._t(vm), run_id, dest, bool(self.cfg.get("debug_logs"))
            )
        except (SystemExit, OSError, Unreachable, subprocess.SubprocessError):
            return False
        return True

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

    def save_crash(self, vm: str, dest: Path) -> None:
        """The newest vmcore-dmesg's tail, and /var/crash itself, before
        the machine is destroyed with them: every node's, on a cluster."""
        for node, d in self._per_node(vm, dest):
            self._save_crash_node(node, d)

    @staticmethod
    def _save_crash_node(vm: str, dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        try:
            r = suite_run._ssh(
                vm,
                "d=$(ls -td /var/crash/*/ 2>/dev/null | head -1); "
                '[[ -n "$d" ]] && tail -200 "$d/vmcore-dmesg.txt"',
                timeout=60,
            )
            (dest / "crash-dmesg.txt").write_text(
                r.stdout or "(no vmcore-dmesg)\n"
            )
            ip = VMInfo.load(vm).ip
            ssh = " ".join(
                [
                    *suite_run.sshpass_argv(),
                    "ssh",
                    *suite_run.SSH_OPTS,
                    *suite_run._SSH_EXTRA,
                ]
            )
            subprocess.run(
                [
                    "rsync",
                    "-a",
                    "--timeout=600",
                    "-e",
                    ssh,
                    f"root@{ip}:/var/crash/",
                    f"{dest / 'crash'}/",
                ],
                capture_output=True,
                timeout=1200,
                start_new_session=True,
            )
        except (OSError, Unreachable, VMNotFound, subprocess.SubprocessError):
            pass

    def save_console(self, vm: str, dest: Path) -> None:
        """The last 256 KiB of each VM's serial console."""
        for node, d in self._per_node(vm, dest):
            d.mkdir(parents=True, exist_ok=True)
            try:
                path = VMInfo.load(node).log_path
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


def kill_group(pgid: int, grace: float = 30.0) -> None:
    """SIGTERM process group *pgid*, then SIGKILL what is left of it
    after *grace* seconds."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    end = time.monotonic() + grace
    while time.monotonic() < end:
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


def tries(job: dict[str, Any]) -> int:
    """The attempts that count against MAX_ATTEMPTS: an eviction is
    the host's doing, not the job's."""
    return sum(1 for a in job["attempts"] if a.get("verdict") != "evicted")


def paused_seconds(att: dict[str, Any], t: float) -> float:
    """How long the watcher has held the attempt's machine paused."""
    held = float(att.get("paused_s") or 0)
    if att.get("paused_at"):
        held += max(0.0, t - float(att["paused_at"]))
    return held


def job_shape(job: dict[str, Any]) -> str:
    """The shape a job runs on; a state from before shapes has only
    its kind."""
    return str(job.get("shape") or job.get("kind") or "single")


# -- the queue -----------------------------------------------------------


@dataclass
class Outcome:
    verdict: str
    rebuild: bool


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
        # nodes would wait on each other for memory.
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
        self.stagger = threading.Lock()
        self.next_create = 0.0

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
            with open(self.qdir / LOG, "a") as f:
                f.write(line + "\n")

    def save(self, force: bool = False) -> None:
        """Write the state.  Every change to it is made under self.lock,
        which this holds while it serializes."""
        with self.lock:
            if self.stopping and not force:
                return
            text = json.dumps(self.state, indent=1)
            tmp = self.qdir / f".{STATE}.tmp"
            with open(tmp, "w") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.qdir / STATE)

    def stop(self) -> None:
        with self.lock:
            self.save(force=True)
            self.stopping = True

    def vm_name(self, idx: int) -> str:
        p = self.cfg["prefix"]
        return f"{p}{idx}" if not p[-1:].isdigit() else f"{p}-{idx}"

    def cluster_name(self, idx: int) -> str:
        return f"{self.cfg['prefix']}-cl{idx}"

    def machine_name(self, kind: str, idx: int) -> str:
        if kind == suite_shape.CLUSTER:
            return self.cluster_name(idx)
        return self.vm_name(idx)

    def kind_of(self, shape: str) -> str:
        return str(self.ops.spec(shape)["kind"])

    def max_of(self, kind: str) -> int:
        if kind == suite_shape.CLUSTER:
            return int(self.cfg.get("max_clusters") or DEFAULT_MAX_CLUSTERS)
        return int(self.cfg["max_vms"])

    # -- jobs

    def take(self, vm: str, shape: str = "single") -> dict[str, Any] | None:
        """Reserve the longest pending job of *shape* for *vm*'s worker."""
        with self.lock:
            pending = [
                j
                for j in self.jobs()
                if j["state"] == "pending" and job_shape(j) == shape
            ]
            if not pending or self.stopping:
                return None
            job = suite_plan.deal_order(pending)[0]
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
        estimate and at least an hour more than it."""
        if self.cfg.get("job_timeout"):
            return float(self.cfg["job_timeout"]) * 60
        est = float(job["est"])
        return max(4 * est, est + 3600)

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
        self.gate(vm)
        self.log(f"{vm}: creating{what}")
        if kind == suite_shape.CLUSTER:
            with self.cluster_create:
                ok = self.ops.create(vm, shape)
        else:
            ok = self.ops.create(vm, shape)
        if ok and self.ops.owned(vm, shape) is False:
            # create found a VM of that name, someone else's, and
            # converged on it.  Leave it alone.
            with self.lock:
                rec["destroyed"] = now()
                rec["result"] = "not ours"
                self.save()
            raise NotOurs(vm)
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
        waited = (rec["booted"] or rec["created"]) - rec["created"]
        self.log(
            f"{vm}: up after {_fmt(rec['up'] - rec['created'])}"
            + (f" ({_fmt(waited)} waiting for memory)" if waited >= 5 else "")
        )
        return True

    def gate(self, vm: str) -> None:
        """Under pooled packing, hold a machine's create while the
        watcher says the host is short, and start creates
        packing_stagger seconds apart, so a batch of guests does not
        boot, deploy and format at once."""
        w = self.watch
        if w is None:
            return
        waited = False
        while not self.stopping and not w.admitting():
            if not waited:
                self.log(f"{vm}: waiting, host memory {w.level()}")
                waited = True
            w.changed.wait(mem_watch.POLL_S)
        with self.stagger:
            pause = self.next_create - now()
            if pause > 0:
                time.sleep(pause)
            self.next_create = now() + w.packing.stagger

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
            gone = (
                self.ops.destroy(vm, shape) or self.ops.owned(vm, shape) is None
            )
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
        if gone:
            self.log(f"{vm}: destroyed")
        elif owned is False:
            self.log(f"{vm}: belongs to someone else; left alone")
        else:
            how = (
                "ltvm cluster destroy"
                if self.kind_of(shape) == suite_shape.CLUSTER
                else "ltvm destroy"
            )
            self.log(f"{vm}: destroy failed; left for: {how} {vm}")
        return gone

    # -- running a job

    def dest(self, job: dict[str, Any], attempt: int) -> Path:
        """jobs/<job> for the first attempt, <job>.retry for the
        second, <job>.<n> past that (an eviction does not use the
        retry, so a job may run more than twice)."""
        if attempt == 1:
            name = str(job["id"])
        elif attempt == 2:
            name = f"{job['id']}.retry"
        else:
            name = f"{job['id']}.{attempt}"
        return self.qdir / "jobs" / name

    def launch(self, vm: str, job: dict[str, Any]) -> Outcome | None:
        """Start the job's next attempt on *vm*; an Outcome when it could
        not start."""
        n = len(job["attempts"]) + 1
        run_id = f"{job['id']}.{time.strftime('%Y%m%d-%H%M%S')}"
        att: dict[str, Any] = {
            "n": n,
            "vm": vm,
            "shape": job_shape(job),
            "run_id": run_id,
            "only": job.get("only"),
            "started": now(),
            "ended": None,
            "verdict": None,
            "dest": str(self.dest(job, n).relative_to(self.qdir)),
        }
        with self.lock:
            job["attempts"].append(att)
            job["state"] = "running"
            job["vm"] = vm
            self.save()
        est = _fmt(job["est"])
        self.log(f"{vm}: start {job['id']} (est {est}, attempt {n})")
        try:
            self.ops.start(vm, job, run_id)
        except (Unreachable, RuntimeError, OSError) as e:
            self.log(f"{vm}: {job['id']} did not start: {e}")
            return self.finish_attempt(vm, job, "launch-failed", None, None)
        return None

    def follow(self, vm: str, job: dict[str, Any]) -> Outcome:
        """Wait for the running attempt to end, collect it, and decide.
        Time the watcher holds the machine paused counts toward neither
        the job's limit nor the wait for a node that does not answer."""
        att = job["attempts"][-1]
        rid = att["run_id"]
        limit = self.job_timeout(job)
        lost_since: float | None = None
        current = ""
        status: RunStatus | None = None
        verdict = ""
        while True:
            if self.evicted(vm):
                verdict = "evicted"
                break
            if self.paused(vm):
                lost_since = None
                self.sleep(1)
                continue
            deadline = att["started"] + limit + paused_seconds(att, now())
            left = max(1, int(deadline - now()))
            try:
                self.ops.wait(vm, rid, min(WAIT_WINDOW, left))
            except Unreachable:
                pass
            if self.evicted(vm) or self.paused(vm):
                continue
            try:
                status = self.ops.status(vm, rid)
            except Unreachable as e:
                if self.evicted(vm) or self.paused(vm):
                    continue
                lost_since = lost_since or now()
                if now() - lost_since > self.lost_seconds:
                    self.log(f"{vm}: lost ({e})")
                    verdict = "lost"
                    break
                self.sleep(RETRY_PAUSE)
                continue
            lost_since = None
            if status is None:
                verdict = "vanished"
                break
            current = status.current or current
            if status.rebooted:
                # On a cluster the run lives on a client: a server that
                # crashed and came back leaves it going, or ends it.
                with self.lock:
                    att["rebooted"] = list(status.rebooted)
                self.log(
                    f"{vm}: {', '.join(status.rebooted)} rebooted under "
                    f"{job['id']}"
                )
            if status.state == "done":
                verdict = "done"
                break
            if status.state == "died" or status.rebooted:
                verdict = "crash" if status.rebooted else "died"
                break
            if now() > att["started"] + limit + paused_seconds(att, now()):
                verdict = "timeout"
                break
        with self.lock:
            # The watcher leaves an attempt that is ending alone: its
            # results are about to be collected.
            if verdict != "evicted" and self.evicted(vm):
                verdict = "evicted"
            att["ending"] = True
        return self.finish_attempt(vm, job, verdict, status, current)

    def paused(self, vm: str) -> bool:
        return self.watch is not None and vm in self.watch.paused

    def evicted(self, vm: str) -> bool:
        return self.watch is not None and vm in self.watch.evicting

    def finish_attempt(
        self,
        vm: str,
        job: dict[str, Any],
        verdict: str,
        status: RunStatus | None,
        current: str | None,
    ) -> Outcome:
        att = job["attempts"][-1]
        dest = self.qdir / att["dest"]
        if self.evicted(vm):
            verdict = "evicted"
        if verdict == "evicted":
            return self.evict_attempt(vm, job, att)
        if verdict not in ("lost", "launch-failed"):
            if not self.ops.collect(vm, att["run_id"], dest):
                self.log(f"{vm}: could not collect {att['run_id']}")
        summary = (
            suite_run.summarize(dest)
            if dest.is_dir()
            else {"counts": {}, "failures": [], "unfinished": []}
        )
        crashed = bool(att.get("rebooted"))
        if verdict == "done" and not crashed:
            suite_run.learn(
                dest,
                "zfs" if self.cfg.get("zfs") else None,
                suite_shape.tag(self.ops.spec(job_shape(job)), self.cfg),
                skip=set(job.get("except") or []),
            )
        ran = sum(
            1
            for name, st in result_rows(dest)
            if st
            and name not in FRAMEWORK_STEPS
            and name not in (job.get("except") or [])
        )
        if verdict == "done" and ran == 0:
            # A suite that skips itself (lnet-selftest without lst)
            # records only its own SKIP; anything else ran nothing.
            skipped = summary.get("suites") and all(
                x.get("status") == "SKIP" for x in summary["suites"]
            )
            verdict = "skip" if skipped else "setup-fail"
        if crashed or verdict in (
            "crash",
            "lost",
            "died",
            "timeout",
            "vanished",
        ):
            if crashed or verdict in ("crash", "timeout"):
                self.ops.save_crash(vm, dest)
            self.ops.save_console(vm, dest)
        with self.lock:
            att["ended"] = now()
            att["verdict"] = verdict
            att["rc"] = status.rc if status else None
            att["counts"] = summary["counts"]
            self.save()
        took = _fmt(att["ended"] - att["started"])
        if verdict == "skip":
            with self.lock:
                job["state"] = "done"
                job["vm"] = None
                self.save()
            self.log(f"{vm}: {job['id']} skipped itself after {took}")
            return Outcome("skip", rebuild=False)
        if verdict == "done":
            fails = len(summary["failures"]) + len(summary["unfinished"])
            with self.lock:
                job["state"] = "done"
                job["vm"] = None
                self.save()
            self.log(
                f"{vm}: {job['id']} done in {took}: "
                f"{summary['counts'].get('PASS', 0)} pass, {fails} fail, "
                f"{summary['counts'].get('SKIP', 0)} skip"
                + (
                    "; a node rebooted, so the machine is remade"
                    if crashed
                    else ""
                )
            )
            # Every subtest has its result; a machine a node crashed in
            # is not reused.
            return Outcome("done", rebuild=crashed)
        rest = self.remainder(job, att, summary, current, verdict)
        with self.lock:
            job["vm"] = None
            if tries(job) < MAX_ATTEMPTS and rest != []:
                job["state"] = "pending"
                job["only"] = rest
                if rest is not None and job.get("weights"):
                    job["est"] = round(
                        sum(job["weights"].get(t, 0) for t in rest)
                        + suite_plan.JOB_OVERHEAD_SECONDS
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
        return Outcome(verdict, rebuild=True)

    def evict_attempt(
        self, vm: str, job: dict[str, Any], att: dict[str, Any]
    ) -> Outcome:
        """The watcher killed the machine under the attempt: requeue
        the attempt's subtests whole (its results died with the guest),
        neither as a failure nor as the job's one retry."""
        t = now()
        with self.lock:
            killed = float(att.get("killed_at") or t)
            paused = paused_seconds(att, killed)
            att.pop("paused_at", None)
            att["paused_s"] = round(paused, 1)
            att["ended"] = t
            att["verdict"] = "evicted"
            att["lost_s"] = round(max(0.0, killed - att["started"] - paused), 1)
            att["counts"] = {}
            job["evictions"] = int(job.get("evictions") or 0) + 1
            cap = self.watch.packing.evictions if self.watch else 0
            if job["evictions"] >= cap:
                job["no_evict"] = True
            job["vm"] = None
            job["state"] = "pending"
            job["only"] = att.get("only")
            self.save()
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
        summary: dict[str, Any],
        current: str | None,
        verdict: str,
    ) -> list[str] | None:
        """What a retry runs: from the subtest the attempt stopped in (a
        crash may not be repeatable, so it gets a second run), or after
        it for a hang, which would only hang again.  None runs the job's
        subtests whole; [] means nothing is left."""
        only: list[str] | None = att.get("only")
        tests: list[str] | None = only or job.get("tests")
        if verdict in ("setup-fail", "launch-failed") or not tests:
            return only
        stopped = None
        if summary["unfinished"]:
            stopped = subname(summary["unfinished"][-1]["name"])
        elif current:
            m = _CURRENT.match(current)
            stopped = m.group(1) if m else None
        if stopped in tests:
            i = tests.index(stopped)
            return tests[i + 1 :] if verdict == "timeout" else tests[i:]
        dest = self.qdir / att["dest"]
        done = {
            subname(t["name"])
            for p in suite_run._results_files(dest)
            for s in suite_run.parse_results(p.read_text(errors="replace"))
            for t in s["subtests"]
            if t.get("status")
        }
        last = max((i for i, t in enumerate(tests) if t in done), default=-1)
        return list(tests[last + 1 :])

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
            ]
            for j in suite_plan.deal_order(pending):
                shape = job_shape(j)
                if self.pending_of(shape) > self.creating.get(shape, 0):
                    self.creating[shape] = self.creating.get(shape, 0) + 1
                    return shape
            return None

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
        shape = job_shape(adopt) if adopt is not None else ""
        job = adopt
        failures = errors = 0
        while not self.stopping:
            try:
                if job is not None:
                    outcome = self.follow(vm, job)
                    job = None
                    if outcome.rebuild:
                        if not self.tear_down(vm, shape):
                            return
                        up = False
                if up and not self.pending_of(shape):
                    # Nothing left of this shape; another of the kind
                    # may have jobs.
                    if not self.tear_down(vm, shape):
                        return
                    up = False
                if not up:
                    claimed = self.claim_machine(kind)
                    if claimed is None:
                        break
                    shape = claimed
                    t0 = now()
                    try:
                        up = self.bring_up(vm, idx, shape)
                    finally:
                        with self.lock:
                            self.creating[shape] -= 1
                    if not up and self.watch and self.watch.killed_build(t0):
                        self.log(
                            f"{vm}: the watcher killed a build during its "
                            "setup; not counted as a failure"
                        )
                        continue
                    if not up:
                        failures += 1
                        if failures >= MAX_SETUP_FAILURES:
                            self.log(
                                f"{vm}: could not make the VM "
                                f"{failures} times; this worker stops"
                            )
                            break
                        continue
                    failures = 0
                # Taken only now the machine is up, so the longest job
                # goes to the first one ready, not to one still waiting
                # for memory.
                job = self.take(vm, shape)
                if job is None:
                    continue
                outcome = self.launch(vm, job) or self.follow(vm, job)
                job = None
                if outcome.rebuild:
                    if not self.tear_down(vm, shape):
                        return
                    up = False
            except NotOurs:
                self.log(f"{vm}: the name is someone else's VM; worker stops")
                return
            except Exception as e:  # noqa: BLE001 -- the worker must clean up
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
        """Run the workers until no job is left or none can run: up to
        --max-vms single-VM slots and --max-clusters cluster slots,
        never more of a kind than it has jobs."""
        threads: list[threading.Thread] = []
        used: dict[str, set[int]] = {}
        for job in self.jobs():
            if job["state"] == "running" and job.get("vm"):
                kind = self.kind_of(job_shape(job))
                idx = self.index_of(job["vm"])
                used.setdefault(kind, set()).add(idx)
                self.log(f"{job['vm']}: following {job['id']}")
                threads.append(
                    threading.Thread(
                        target=self.worker,
                        args=(idx, job, kind),
                        name=job["vm"],
                        daemon=True,
                    )
                )
        for kind in suite_shape.KINDS:
            taken = used.get(kind, set())
            pending = sum(
                1
                for j in self.jobs()
                if j["state"] == "pending"
                and self.kind_of(job_shape(j)) == kind
            )
            want = max(0, min(self.max_of(kind) - len(taken), pending))
            idx = 0
            while want > 0:
                idx += 1
                if idx in taken:
                    continue
                threads.append(
                    threading.Thread(
                        target=self.worker,
                        args=(idx, None, kind),
                        name=self.machine_name(kind, idx),
                        daemon=True,
                    )
                )
                want -= 1
        for t in threads:
            t.start()
        for t in threads:
            while t.is_alive():
                t.join(1)

    def index_of(self, vm: str) -> int:
        for rec in reversed(self.state["vms"]):
            if rec["name"] == vm:
                return int(rec["index"])
        raise KeyError(vm)


class QueueWatch:
    """The watcher thread of a queue under ``[memory] packing =
    pooled``: it reads the host every mem_watch.POLL_S seconds, steps
    mem_watch.Watch, and pauses, resumes or kills the queue's machines
    (and build containers) as that says.  A kill marks the machine
    evicting; its worker sees that, finishes the attempt as evicted,
    and destroys the machine."""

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

    @classmethod
    def for_queue(cls, q: Queue) -> QueueWatch | None:
        packing = mem_packing.settings()
        if packing is None or not packing.pooled:
            return None
        from .qemu_run import _memory_reserve, _read_meminfo_mb

        reserve = _memory_reserve(_read_meminfo_mb("MemTotal"))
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

    def start(self) -> None:
        self.thread = threading.Thread(
            target=self.run, name="memory-watch", daemon=True
        )
        self.thread.start()

    def stop(self) -> None:
        self.done.set()
        if self.thread is not None:
            self.thread.join(10)
        self.release_all()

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
            if not os.access(Path(b.path) / "cgroup.freeze", os.W_OK):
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
        r = self.read(t)
        if r is None:
            return
        acts = self.watch.step(r, self.candidates(t))
        level = self.watch.level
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
            if not self.q.ops.pause(vm, self._shape(vm)):
                self.q.log(f"{vm}: could not pause it")
                return
            with self.q.lock:
                self.paused[vm] = t
                att = self._attempt(vm)
                if att is not None:
                    att["paused_at"] = t
                    att["pauses"] = int(att.get("pauses") or 0) + 1
                self.q.save()
            self.q.log(f"{vm}: paused ({a.reason})")
        elif a.what == "resume":
            self._resume(vm, t)
            self.q.log(f"{vm}: resumed ({a.reason})")
        elif a.what == "kill":
            with self.q.lock:
                att = self._attempt(vm)
                if att is None or att.get("ending"):
                    return
                self.evicting.add(vm)
                self.paused.pop(vm, None)
                att["paused_s"] = round(paused_seconds(att, t), 1)
                att.pop("paused_at", None)
                att["killed_at"] = t
                self.q.save()
            self.q.ops.kill(vm, self._shape(vm))
            self.q.log(f"{vm}: evicting ({a.reason})")

    def _resume(self, vm: str, t: float) -> None:
        self.q.ops.resume(vm, self._shape(vm))
        with self.q.lock:
            self.paused.pop(vm, None)
            att = self._attempt(vm)
            if att is not None and att.get("paused_at"):
                att["paused_s"] = round(paused_seconds(att, t), 1)
                att.pop("paused_at", None)
            self.q.save()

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


class NotOurs(RuntimeError):
    """The VM name belongs to a VM this queue did not make, or one it
    could not destroy."""


def subname(name: str) -> str:
    return suite_plan.subtest_name(name)


def result_rows(dest: Path) -> list[tuple[str, str | None]]:
    """(subtest, status) for every row of the results under *dest*."""
    if not dest.is_dir():
        return []
    return [
        (subname(t["name"]), t.get("status"))
        for p in suite_run._results_files(dest)
        for s in suite_run.parse_results(p.read_text(errors="replace"))
        for t in s["subtests"]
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
    for job in q.jobs():
        if job["state"] == "assigned":
            job["state"], job["vm"] = "pending", None
        elif job["state"] == "running":
            vm = job.get("vm")
            att = job["attempts"][-1] if job["attempts"] else None
            alive = False
            if vm and att and q.ops.owned(vm, q.shape_of(vm)):
                if att.pop("paused_at", None) is not None:
                    # The last runner's watcher paused it and died.
                    q.ops.resume(vm, q.shape_of(vm))
                    q.log(f"{vm}: resumed after the last runner")
                try:
                    alive = q.ops.status(vm, att["run_id"]) is not None
                except Unreachable:
                    alive = True
            if alive and vm:
                keep.add(vm)
                continue
            if att:
                job["attempts"].pop()
            job["state"], job["vm"] = "pending", None
            q.log(f"{job['id']}: its VM or run is gone; pending again")
    q.save()
    for rec in list(q.state["vms"]):
        if rec["destroyed"] is None and rec["name"] not in keep:
            shape = str(rec.get("shape") or "single")
            if q.ops.owned(rec["name"], shape):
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
    """Each subtest's last word over the job's attempts."""
    out: dict[str, dict[str, Any]] = {}
    # Siblings a job excluded (--only 75 --except 75a) are recorded as
    # skipped; they are another job's.
    others = set(job.get("except") or []) - set(job.get("tests") or [])
    for att in job["attempts"]:
        dest = qdir / att["dest"]
        if not dest.is_dir():
            continue
        for p in suite_run._results_files(dest):
            for s in suite_run.parse_results(p.read_text(errors="replace")):
                for t in s["subtests"]:
                    name = subname(t["name"])
                    if name in others:
                        continue
                    if t.get("status") or name not in out:
                        out[name] = {"suite": s["name"], **t, "job": job["id"]}
    return out


def not_run(
    job: dict[str, Any], results: dict[str, dict[str, Any]]
) -> list[str]:
    """Planned subtests with no result at all: the suite stopped early,
    or a retry began past them.  A finished run leaves every planned
    subtest a result, a skip included."""
    if job["state"] not in ("done", "failed") or job.get("tests") is None:
        return []
    if job["attempts"] and job["attempts"][-1].get("verdict") == "skip":
        return []
    return [t for t in job["tests"] if t not in results]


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
    if last == "done":
        bad = missing or any(
            not r.get("status") or r["status"] not in ("PASS", "SKIP")
            for r in results.values()
        )
        return "fail" if bad else "pass"
    return str(last)


def summarize(qdir: Path, state: dict[str, Any]) -> dict[str, Any]:
    suites: dict[str, dict[str, Any]] = {}
    jobs_out: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    busy: dict[str, float] = {}
    for job in state["jobs"]:
        res = job_results(qdir, job)
        missing = not_run(job, res)
        label = job_label(job, res, missing)
        tag = job.get("tag", job["suite"])
        s = suites.setdefault(
            tag,
            {
                "suite": job["suite"],
                "env": job["env"],
                "shape": job_shape(job),
                "pass": 0,
                "fail": 0,
                "skip": 0,
                "unfinished": 0,
                "not_run": 0,
                "jobs": 0,
                "jobs_failed": 0,
            },
        )
        s["jobs"] += 1
        if label not in ("pass", "fail", "skip"):
            s["jobs_failed"] += 1
        for name, r in res.items():
            st = r.get("status")
            if name in FRAMEWORK_STEPS and st in ("PASS", "SKIP"):
                continue
            if not st:
                s["unfinished"] += 1
                failures.append({**r, "status": "unfinished"})
            elif st == "PASS":
                s["pass"] += 1
            elif st == "SKIP":
                s["skip"] += 1
            else:
                s["fail"] += 1
                failures.append(r)
        s["not_run"] += len(missing)
        for t in missing:
            failures.append(
                {
                    "suite": job["suite"],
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
                "suite": job["suite"],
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
                        "dir": a["dest"],
                        **(
                            {"lost_s": a["lost_s"]}
                            if a.get("verdict") == "evicted"
                            else {}
                        ),
                    }
                    for a in job["attempts"]
                ],
            }
        )
    t_end = state.get("finished") or now()
    cost = _cost(state, busy, t_end)
    started = state.get("started")
    out_watch = _watch_summary(state, busy)
    return {
        "memory_watch": out_watch,
        "queue_dir": str(qdir),
        "wall_s": round(t_end - started) if started else None,
        "suites": list(suites.values()),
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
        "cost": cost,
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
        a["wait"] += max(0.0, born - rec["created"])
        life = max(0.0, end - born)
        a["machine"] += life
        a["vm"] += life * nodes
        a["setup"] += max(0.0, (rec["up"] or end) - born)
        a["vcpu"] += life * float(rec["vcpus"] or cfg.get("vcpus") or 2)
        a["mb"] += life * float(rec["mem"] or cfg.get("mem") or 2048)
    for shape, b in busy.items():
        acc(shape)["busy"] += b

    def out(a: dict[str, float], m: list[int]) -> dict[str, Any]:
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
            "memory_wait_hours": round(a["wait"] / 3600, 3),
        }

    total = {k: sum(a[k] for a in per.values()) for k in keys}
    m_total = [
        sum(m[0] for m in made.values()),
        sum(m[1] for m in made.values()),
    ]
    cost = out(total, m_total)
    cost["shapes"] = {
        shape: out(a, made.get(shape, [0, 0])) for shape, a in per.items()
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
    print(
        f"queue {summary['queue_dir']}: {len(summary['jobs'])} jobs, "
        f"wall {_fmt(summary['wall_s'])}"
    )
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
        print(
            f"  create waited {c['memory_wait_hours']:.2f} h for host "
            "memory (not counted)"
        )


# -- the command ---------------------------------------------------------


def _lock(qdir: Path) -> Any:
    f = open(qdir / LOCK, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        die(f"another runner is working on {qdir}")
    return f


def default_qdir() -> Path:
    return suite_run.results_root() / time.strftime("queue-%Y%m%d-%H%M%S")


def config_from_args(args: argparse.Namespace) -> dict[str, Any]:
    tree = Path(os.path.abspath(os.path.expanduser(args.lustre_tree)))
    prefix = args.prefix or DEFAULT_PREFIX
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", prefix):
        die(f"bad --prefix {prefix!r}: use letters, digits and ._-")
    max_vms = DEFAULT_MAX_VMS if args.max_vms is None else args.max_vms
    if max_vms < 1:
        die("--max-vms must be at least 1")
    max_clusters = getattr(args, "max_clusters", None)
    max_clusters = (
        DEFAULT_MAX_CLUSTERS if max_clusters is None else max_clusters
    )
    if max_clusters < 0:
        die("--max-clusters must be 0 or more")
    if args.chunk_minutes <= 0:
        die("--chunk-minutes must be more than 0")
    cfg = {
        "lustre_tree": str(tree),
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
        "chunk_minutes": args.chunk_minutes,
        "prefix": prefix,
        "slow": args.slow,
        "debug_logs": args.debug_logs,
        "job_timeout": args.job_timeout,
        "create_wait": args.create_wait,
        "max_clusters": max_clusters,
        "cluster_create_opts": list(
            getattr(args, "cluster_create_opt", None) or []
        ),
        "cluster_deploy_opts": list(
            getattr(args, "cluster_deploy_opt", None) or []
        ),
    }
    try:
        cfg["shapes"] = suite_shape.shapes_from_args(
            list(getattr(args, "shape", None) or []), cfg
        )
    except suite_shape.ShapeError as e:
        die(str(e))
    default = getattr(args, "default_shape", None) or suite_shape.SINGLE
    if default not in cfg["shapes"]:
        die(f"--default-shape {default}: no such shape")
    cfg["default_shape"] = default
    return cfg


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
    """
    cfg = cfg or {}
    shapes: dict[str, Any] = cfg.get("shapes") or {
        suite_shape.SINGLE: {"kind": suite_shape.SINGLE},
        suite_shape.CLUSTER: {"kind": suite_shape.CLUSTER},
    }
    default = str(cfg.get("default_shape") or suite_shape.SINGLE)
    split = args.subtests_key == "split"
    from_file: dict[str, suite_plan.Selection] = {}
    splits: dict[str, suite_plan.Split] = {}
    if args.subtests_file:
        path = Path(os.path.expanduser(args.subtests_file))
        if split:
            if args.subtests_except:
                raise suite_plan.PlanError(
                    "--subtests-except does not go with --subtests-key split"
                )
            splits = suite_plan.load_split_file(
                path,
                Path(cfg["lustre_tree"]) if cfg.get("lustre_tree") else None,
            )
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
    ) -> suite_plan.SuiteSpec:
        if shape not in shapes:
            raise suite_plan.PlanError(
                f"{spec.suite}@{shape}: no such shape (give --shape "
                f"{shape}=SPEC)"
            )
        return suite_plan.SuiteSpec(
            spec.suite,
            list(spec.env),
            shape,
            str(shapes[shape]["kind"]),
            list(spec.extra) + extra,
        )

    specs: list[suite_plan.SuiteSpec] = []
    for spec in given:
        found = files.get(spec.base_tag) or files.get(spec.suite)
        extra = [found[1]] if found else []
        entry = split_by.get(spec.base_tag) or split_by.get(spec.suite)
        if spec.shape is not None or entry is None:
            specs.append(with_shape(spec, spec.shape or default, extra))
            continue
        named = [t for names in entry.shapes.values() for t in names]
        if entry.single and not entry.whole:
            specs.append(
                with_shape(
                    spec,
                    suite_shape.SINGLE,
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
    queued = {x.suite for x in specs}
    only = suite_plan.parse_limits(list(args.subtests or []))
    exclude = suite_plan.parse_limits(
        list(args.except_subtests or []), "--except-subtests"
    )
    stray = (set(only) | set(exclude)) - queued
    if stray:
        raise suite_plan.PlanError(
            f"--subtests or --except-subtests names a suite not queued: "
            f"{', '.join(sorted(stray))}"
        )
    out: dict[str, list[suite_plan.Selection]] = {}
    for name in queued:
        if name in only or name in exclude:
            # Strict, apart from the file's: a typo here is refused.
            out.setdefault(name, []).append(
                suite_plan.Selection(only.get(name), exclude.get(name, []))
            )
    return specs, out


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
        if spec.shape != suite_shape.CLUSTER or spec.base_tag in out:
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


def print_plan(jobs: list[dict[str, Any]], cfg: dict[str, Any]) -> None:
    for j in suite_plan.deal_order(jobs):
        tests = j["tests"]
        span = (
            f"{len(tests)} subtests {tests[0]}..{tests[-1]}"
            if tests
            else "whole suite"
        )
        src = " ".join(f"{k}={v}" for k, v in sorted(j["sources"].items()))
        print(f"  {j['id']:<32} est {_fmt(j['est']):>7}  {span}  [{src}]")
    shapes = cfg.get("shapes") or {}
    by: dict[str, list[dict[str, Any]]] = {}
    for j in jobs:
        by.setdefault(job_shape(j), []).append(j)
    for shape, js in by.items():
        spec = shapes.get(shape) or suite_shape.single_default(cfg)
        kind = spec["kind"]
        cap = (
            int(cfg.get("max_clusters") or DEFAULT_MAX_CLUSTERS)
            if kind == suite_shape.CLUSTER
            else int(cfg.get("max_vms") or DEFAULT_MAX_VMS)
        )
        total = sum(j["est"] for j in js)
        n = min(cap, len(js))
        what = ("cluster" if kind == suite_shape.CLUSTER else "VM") + (
            "" if n == 1 else "s"
        )
        print(
            f"{shape} ({suite_shape.describe(spec)}): {len(js)} jobs, "
            f"{_fmt(total)} by estimate; about {_fmt(total / n if n else 0)} "
            f"on {n} {what}"
        )


def cmd_suite_queue(args: argparse.Namespace) -> int:
    use_json = args.json
    if getattr(args, "subtests_key", None) and not args.subtests_file:
        args.subtests_file = str(suite_plan.SUITE_DATA / "cluster-subsets.json")
    if args.resume:
        if args.suites:
            die("--resume continues a queue; give no suites with it")
        qdir = Path(os.path.abspath(os.path.expanduser(args.resume)))
        try:
            saved: dict[str, Any] = json.loads((qdir / STATE).read_text())
        except (OSError, ValueError) as e:
            die(f"cannot read {qdir / STATE}: {e}")
        if args.max_vms is not None:
            saved["config"]["max_vms"] = args.max_vms
        if getattr(args, "max_clusters", None) is not None:
            saved["config"]["max_clusters"] = args.max_clusters
        held = _lock(qdir)
        q = Queue(qdir, saved, Ops(saved["config"], qdir), use_json)
        q.log(f"resuming {qdir}")
        prepare_resume(q)
        return _run(q, held)

    if not args.lustre_tree:
        die("--lustre-tree is required")
    cfg = config_from_args(args)
    try:
        specs, selections = selections_from_args(args, cfg)
        jobs = suite_plan.plan(
            specs,
            Path(cfg["lustre_tree"]),
            cfg["chunk_minutes"] * 60,
            fstype="zfs" if cfg["zfs"] else "ldiskfs",
            selections=selections,
            ci=None if args.no_ci else suite_plan.ci_means,
            shape_tags={
                n: suite_shape.tag(v, cfg) for n, v in cfg["shapes"].items()
            },
        )
        stray = unclassified(args, specs, Path(cfg["lustre_tree"]))
    except suite_plan.PlanError as e:
        die(str(e))
    if not jobs:
        die("the selections leave no subtest to run")
    if cfg["max_clusters"] < 1 and any(
        j["kind"] == suite_shape.CLUSTER for j in jobs
    ):
        die("cluster jobs are planned but --max-clusters is 0")
    for tag, left in stray.items():
        print(
            f"note: {tag}: {len(left)} subtests in no list of "
            f"{args.subtests_file}, run on the cluster: {' '.join(left)}",
            file=sys.stderr,
        )
    if args.dry_run:
        if use_json:
            print(
                json.dumps(
                    {"config": cfg, "jobs": jobs, "unclassified": stray},
                    indent=2,
                )
            )
        else:
            print_plan(jobs, cfg)
        return EXIT_OK

    qdir = (
        Path(os.path.abspath(os.path.expanduser(args.queue_dir)))
        if args.queue_dir
        else default_qdir()
    )
    if (qdir / STATE).exists():
        die(f"{qdir} already holds a queue; continue it with --resume {qdir}")
    qdir.mkdir(parents=True, exist_ok=True)
    cfg["owner"] = f"suite-queue:{qdir}"
    state: dict[str, Any] = {
        "version": 1,
        "config": cfg,
        "jobs": jobs,
        "vms": [],
        "started": now(),
        "finished": None,
    }
    ops = Ops(cfg, qdir)
    q = Queue(qdir, state, ops, use_json)
    used = {job_shape(j) for j in jobs}
    taken = []
    for kind in suite_shape.KINDS:
        kinds = [x for x in used if q.kind_of(x) == kind]
        for i in range(1, q.max_of(kind) + 1 if kinds else 1):
            name = q.machine_name(kind, i)
            if any(ops.exists(name, x) for x in kinds):
                taken.append(name)
    if taken:
        die(
            f"VM or cluster {taken[0]} exists already; give another "
            f"--prefix, or destroy it ({' '.join(taken)})"
        )
    held = _lock(qdir)
    q.save()
    if not use_json:
        print_plan(jobs, cfg)
    q.log(f"queue in {qdir}")
    return _run(q, held)


def _run(q: Queue, held: Any) -> int:
    q.watch = QueueWatch.for_queue(q)
    if q.watch is not None:
        q.watch.start()
    try:
        q.run()
    except KeyboardInterrupt:
        if q.watch is not None:
            q.watch.stop()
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
        print(
            f"\nstopped.  Runs in the guests go on, and ltvm children "
            f"making or removing machines; --resume stops those.  "
            f"Continue with: ltvm suite queue --resume {q.qdir}"
            + (f"\n  or give up: {'; '.join(give_up)}" if give_up else ""),
            file=sys.stderr,
        )
        return EXIT_ERROR
    finally:
        if q.watch is not None:
            q.watch.stop()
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
    ok = all(j["result"] in ("pass", "skip") for j in summary["jobs"])
    return EXIT_OK if ok else EXIT_ERROR


# -- ltvm suite timings ----------------------------------------------------


def cmd_suite_timings(args: argparse.Namespace) -> int:
    store = suite_plan.TimingStore()
    shape = getattr(args, "shape", None) or ""
    fstype = suite_shape.store_key(args.fs, "" if shape == "single" else shape)
    added = 0
    for d in args.import_dirs or []:
        root = Path(os.path.expanduser(d))
        if not root.is_dir():
            die(f"{root} is not a directory")
        for p in suite_run._results_files(root):
            suites = suite_run.parse_results(p.read_text(errors="replace"))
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
                    "suites": out,
                },
                indent=2,
            )
        )
        return EXIT_OK
    if args.import_dirs:
        print(f"added {added} durations to {store.path}")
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
