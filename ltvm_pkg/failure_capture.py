"""What `--full-results` keeps of a run that failed.

- A failed subtest: the Lustre debug logs that the test framework took
  of every node, compressed.  They are several MB per node, so a run
  leaves them in the guest otherwise.
- A run that hung, died or was given up on: from every node that still
  answers, its debug buffer, its kernel log, the stacks of its tasks
  (sysrq w and t, which are in its console too) and the state of its
  memory, in failure/ beside the results.

A node gets NODE_SECONDS in all and an attempt CAP bytes, and where the
results share a filesystem with the VMs' disks, none of it goes below
the disk floor.  What was not got, and why, is in
failure.json, which the results document (suite_results) repeats.
Nothing here raises: a run's verdict and results never depend on it.
"""

from __future__ import annotations

import json
import shlex
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import disk_floor, suite_capture, suite_run
from .vm_state import VMNotFound

OPTION = "--full-results"
RECORD = "failure.json"
DIR = "failure"
CAP = 256 << 20
NODE_SECONDS = 120
STEP_SECONDS = 60
# The debug logs of the failed subtests, all of them.
COPY_SECONDS = 600

_TASKS = "ltvm: task dump"
# Kind, and the guest command whose output it is.  The debug buffer goes
# first: what follows takes time and prints.  The kernel log is taken
# before the task dump, which can push its start out of the buffer.
_STEPS = (
    ("debug_log", "lctl dk"),
    ("dmesg", "dmesg"),
    (
        "tasks",
        f"echo '<4>{_TASKS}' > /dev/kmsg; "
        "for k in w t; do echo $k > /proc/sysrq-trigger; done; "
        f"dmesg | sed -n '/{_TASKS}/,$p'",
    ),
    (
        "memory",
        "for f in meminfo buddyinfo vmstat slabinfo; do "
        'echo "== /proc/$f"; cat /proc/$f; done',
    ),
    # Some of these are on servers alone, some on clients.
    (
        "lustre",
        "lctl dl -t; lctl get_param debug subsystem_debug debug_mb memused "
        "'*.*.import' '*.*.recovery_status' 2>/dev/null; :",
    ),
)
KINDS = tuple(kind for kind, _ in _STEPS)
_ERRORS = (OSError, ValueError, RuntimeError, VMNotFound)


class _Capture:
    """One attempt's capture, and the room it may still use."""

    def __init__(self, dest: Path, cfg: dict[str, Any], cap: int) -> None:
        self.dest, self.left = dest, cap
        self.lock = threading.Lock()
        self.files: list[str] = []
        self.missing: list[dict[str, str]] = []
        disks = [disk_floor.overlays_dir()]
        for key in ("create_opts", "cluster_create_opts"):
            if d := disk_floor.disk_dir_of(cfg.get(key) or ()):
                disks.append(d)
        ours = disk_floor.device_of(dest)
        shared = any(disk_floor.device_of(d) == ours for d in disks)
        self.floor = disk_floor.floor_of(cfg) if shared else 0

    def miss(self, kind: str, node: str, why: str) -> None:
        self.missing.append({"kind": kind, "node": node, "why": why})

    def room(self) -> int:
        free = disk_floor.free_bytes(self.dest) - self.floor
        with self.lock:
            return max(0, min(self.left, free))

    def take(
        self,
        node: str,
        command: str,
        path: Path,
        timeout: float,
        share: int = 1,
    ) -> str:
        """Save *command*'s output on *node*, compressed, to *path*,
        within one of *share* parts of the room.  Returns why not, or
        "".  What came before a node stopped answering is kept."""
        room = self.room() // share
        if room <= 0:
            return "no disk space left for this run's logs"
        path.parent.mkdir(parents=True, exist_ok=True)
        err = suite_capture._step_file(
            node,
            f"set -o pipefail; {{ {command}; }} | gzip -1 | head -c {room + 1}",
            path,
            timeout,
        )
        size = path.stat().st_size if path.exists() else 0
        if size > room:
            err, size = f"over the {disk_floor.fmt(room)} left for it", 0
        # An empty gzip file, all there is when the command failed.
        if not size or (err and size <= 20):
            path.unlink(missing_ok=True)
            return err or "nothing came back"
        with self.lock:
            self.left -= size
        self.files.append(path.relative_to(self.dest).as_posix())
        return f"cut short: {err}" if err else ""

    def debug_logs(self, node: str, run_id: str) -> None:
        """The debug logs of the run's failed subtests, which are all on
        the node that ran it, from the first failure on."""
        run_dir = suite_run.run_dir(run_id)
        r = suite_run._ssh(
            node,
            f"cd {shlex.quote(run_dir)} && find . -type f -name "
            f"'{suite_run.DEBUG_LOG_GLOB}' -printf '%T@ %P\\n' | sort -n",
        )
        if r.returncode != 0:
            self.miss("debug_log", node, r.stderr.strip() or "no answer")
            return
        deadline = time.monotonic() + COPY_SECONDS
        left_out, why = 0, ""
        for line in r.stdout.splitlines():
            name = line.partition(" ")[2]
            path = self.dest / f"{name}.gz"
            if (self.dest / name).exists() or path.exists():
                continue
            command = f"cat {shlex.quote(f'{run_dir}/{name}')}"
            left = deadline - time.monotonic()
            error = (
                self.take(node, command, path, left)
                if left > 1 and not why.startswith("ssh failed")
                else why or f"over {COPY_SECONDS}s"
            )
            if error:
                left_out, why = left_out + 1, error
        if left_out:
            self.miss(
                "debug_log",
                node,
                f"{left_out} of the failed subtests' logs not copied: {why}",
            )

    def node_state(self, node: str, share: int) -> None:
        deadline = time.monotonic() + NODE_SECONDS
        gone = ""
        for kind, command in _STEPS:
            left = min(deadline - time.monotonic(), STEP_SECONDS)
            path = self.dest / DIR / f"{kind}.{node}.log.gz"
            why = gone or (
                self.take(node, command, path, left, share)
                if left > 1
                else f"the node took over {NODE_SECONDS}s"
            )
            if why.startswith("ssh failed"):
                gone = why
            if why:
                self.miss(kind, node, why)


def capture(
    t: suite_run.SuiteTarget,
    run_id: str,
    dest: Path,
    *,
    stuck: bool,
    rebooted: Iterable[str] = (),
    cfg: dict[str, Any] | None = None,
    cap: int = CAP,
) -> dict[str, Any]:
    """Save what `--full-results` promises of the run into *dest*.
    *stuck* says that the run did not end by itself, so its nodes are
    worth a look as they are, but for those that *rebooted* under it."""
    t0 = time.monotonic()
    missing: list[dict[str, str]] = []
    files: list[str] = []
    try:
        dest.mkdir(parents=True, exist_ok=True)
        c = _Capture(dest, cfg or {}, cap)
        files, missing = c.files, c.missing
        if stuck:
            _nodes(c, t.nodes, set(rebooted))
        c.debug_logs(t.exec_node, run_id)
    except _ERRORS as e:
        missing.append(
            {"kind": "debug_log", "node": t.exec_node, "why": str(e)}
        )
    record = {
        "files": files,
        "missing": missing,
        "seconds": round(time.monotonic() - t0, 1),
    }
    if files or missing:
        try:
            (dest / RECORD).write_text(json.dumps(record, indent=1) + "\n")
        except OSError:
            pass
    return record


def _nodes(c: _Capture, nodes: list[str], rebooted: set[str]) -> None:
    up = [n for n in nodes if n not in rebooted]
    for node in rebooted.intersection(nodes):
        c.miss("debug_log", node, "it crashed, and its debug buffer with it")

    def one(node: str) -> None:
        try:
            c.node_state(node, len(up))
        except _ERRORS as e:
            c.miss("debug_log", node, str(e))

    if up:
        with ThreadPoolExecutor(len(up)) as pool:
            list(pool.map(one, up))
