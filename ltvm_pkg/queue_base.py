"""What the parts of `ltvm suite queue` share: the names of the queue
directory's files, the clock, a job's shape and label, the limits a
running queue can be given, the runner's lock and files, and stopping an
ltvm child.  It imports nothing of the queue's own.

Read the clock as queue_base.now(), not by importing the name: a test
that sets it here then sets it for the whole queue.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from . import disk_floor, random_order, suite_plan, suite_shape
from .lockfiles import is_locked
from .qemu_run import die
from .queue_job import Job

STATE = "queue.json"
LOG = "queue.log"
SUMMARY = "summary.json"
LOCK = ".runner.lock"
# `--set` writes the runner's new limits here; the runner applies them
# within a second and removes it.
CONTROL = "control.json"
RETRY_PAUSE = 10
# A job gives up when this many of its runs crashed or hung.
MAX_ATTEMPTS = 2


# One blocking wait in the guest lasts this long, so the runner looks at
# the job's time limit in between.
WAIT_WINDOW = 120
# A worker whose VM cannot be made this many times in a row stops.
MAX_SETUP_FAILURES = 2


@dataclass
class Outcome:
    verdict: str
    rebuild: bool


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


def suite_label(job: Job) -> str:
    """The job's suite as reports name it (SuiteSpec.label)."""
    if outer := job.outer:
        return f"{outer['suite']}/{outer['subtest']}"
    return str(job.suite)


def job_shape(job: Job) -> str:
    """The shape a job runs on; a state from before shapes has only
    its kind."""
    return str(job.shape or job.kind or "single")


def job_setup(job: Job) -> float:
    """The setup that the job's estimate counts; one that does not say, as
    from ltvm bisect, counts a mount of its own."""
    return suite_plan.MOUNT_JOB_SECONDS if job.setup is None else job.setup


def fork_group(job: Job) -> str:
    """The fork template *job* starts from, or "" for an ordinary
    machine."""
    return "" if job.fork_fallback else job.fork_group


def machine_name(prefix: str, cluster: bool, idx: int) -> str:
    separator = "-cl" if cluster else "-" if prefix[-1:].isdigit() else ""
    return f"{prefix}{separator}{idx}"


def fills_targets(job: Job) -> bool:
    return bool(job.fills or job.reformat)


def paused_seconds(att: dict[str, Any], t: float) -> float:
    """How long the watcher has held the attempt's machine paused."""
    held = float(att.get("paused_s") or 0)
    if att.get("paused_at"):
        held += max(0.0, t - float(att["paused_at"]))
    return held


def subname(name: str) -> str:
    return suite_plan.subtest_name(name)


def random_seed(cfg: dict[str, Any]) -> int | None:
    """The queue's --random-order seed, or None for file order."""
    ro = cfg.get("random_order")
    return int(ro["seed"]) if ro else None


def run_order(
    cfg: dict[str, Any], job: Job, tests: list[str] | None
) -> list[str] | None:
    """*tests* in the order the job's run takes them: file order, or the
    queue's random order (the same for the fewer subtests of a rest)."""
    seed = random_seed(cfg)
    if seed is None or tests is None:
        return tests
    if planned := job.order:
        chosen = set(tests)
        return [t for t in planned if t in chosen]
    return random_order.order(seed, job.suite, tests)


def sibling_exclusions(job: Job, only: list[str] | None) -> list[str]:
    """The job's other subtests that a bare number of *only* would also
    run."""
    selected = set(only or [])
    bare = {
        t for t in selected if t[:1].isdigit() and t == suite_plan.basetest(t)
    }
    return [
        t
        for t in job.tests or []
        if t not in selected and suite_plan.basetest(t) in bare
    ]


def scripts_tree(cfg: dict[str, Any]) -> str | None:
    """The tree whose lustre/tests the queue plans from: --lustre-tree,
    or with --image-lustre the copy of the image's test scripts."""
    image = cfg.get("image_lustre")
    if image:
        return str(image["scripts"])
    return cfg.get("lustre_tree")


def _named_roles(interop: dict[str, Any]) -> list[str]:
    """The server roles an interop queue gives a build of their own."""
    return [
        r
        for r in suite_shape.SERVER_ROLES
        if any(interop.get(f"{r}_{w}") for w in ("tree", "target", "kernel"))
    ]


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


def machine_caps(cfg: dict[str, Any]) -> dict[str, int]:
    return {
        kind: int(cfg[key])
        for kind, key in (
            (suite_shape.SINGLE, "max_vms"),
            (suite_shape.CLUSTER, "max_clusters"),
        )
        if cfg.get(key) is not None
    }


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


def runner_alive(qdir: Path) -> bool:
    """Whether a runner holds the queue's lock now."""
    return is_locked(qdir / LOCK)


class RunnerFiles:
    """What a runner writes in its directory: a log, which it prints too,
    and its state.  A full filesystem does not end the runner.  It goes
    on with what it has in memory, says once what it could not write, and
    the next write has it all."""

    def __init__(
        self, directory: Path, log_name: str = LOG, use_json: bool = False
    ) -> None:
        self.directory = directory
        self.log_name = log_name
        self.use_json = use_json
        self.lock = threading.RLock()
        # The files whose last write failed.
        self.unwritten: set[str] = set()

    def log(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        path = self.directory / self.log_name
        with self.lock:
            self._say(line, sys.stderr if self.use_json else sys.stdout)
            try:
                with open(path, "a") as f:
                    f.write(line + "\n")
                self.unwritten.discard(self.log_name)
            except OSError as e:
                if self.log_name not in self.unwritten:
                    self.unwritten.add(self.log_name)
                    self._say(
                        f"{time.strftime('%H:%M:%S')} cannot write "
                        f"{path}: {e.strerror}",
                        sys.stderr,
                    )

    @staticmethod
    def _say(line: str, stream: TextIO) -> None:
        """Print *line*.  The output can go to a file on the filesystem
        that is full, as the runner.out of a bisect's queue does."""
        try:
            print(line, file=stream, flush=True)
        except OSError as e:
            if e.errno != errno.ENOSPC:
                raise

    def write(self, name: str, text: str) -> bool:
        """Put *text* in the file *name*, all of it or none."""
        # Two commands can write one file, each with its own lock here.
        me = f"{os.getpid()}.{threading.get_ident()}"
        tmp = self.directory / f".{name}.{me}.tmp"
        with self.lock:
            try:
                with open(tmp, "w") as f:
                    f.write(text)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.directory / name)
            except OSError as e:
                # A half-written file must not hold the space that the
                # next write needs.
                with contextlib.suppress(OSError):
                    tmp.unlink()
                if e.errno != errno.ENOSPC:
                    raise
                if name not in self.unwritten:
                    self.unwritten.add(name)
                    self.log(
                        f"cannot write {self.directory / name}: {e.strerror}"
                    )
                return False
            if name in self.unwritten:
                self.unwritten.discard(name)
                self.log(f"{name} written again")
            return True
