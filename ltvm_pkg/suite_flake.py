"""ltvm suite flake: run a subtest over and over until it fails.

A flaky subtest is chased by running it many times on many machines and
keeping the one that fails before cleanup destroys the evidence.  The
farm does that with the suite queue's parts: suite_shape for the machine
(a single VM or a cluster), the queue's Ops for create, deploy and
destroy (the checkout's own ltvm, each logged), and suite_run's recipe
for the run in the guest.

- Each worker makes a machine (or takes one given with --on), then runs
  batches: one auster run of the subtests with ONLY_REPEAT (and
  ONLY_MINUTES), so a batch repeats the subtest without a cleanup and
  setup between iterations, and with --stop-on-error, so the suite exits
  at the first failure without cleaning up.  The next batch reuses the
  mount the last one left, as the queue does.
- A batch that fails, or a node that crashed under it, is a
  reproduction: the worker stops at once, copies the run with its debug
  logs, saves `lctl dk`, dmesg and any crash dump from every node, stops
  every node with QMP stop (nothing evicts, timers stop) and, with
  --dump, has QEMU write each node's memory to a vmcore.  The machine is
  kept, frozen, until `--release`.
- A machine that dies, stops answering or cannot be made or deployed is
  infrastructure trouble: counted apart, never a reproduction, and the
  worker makes a new machine (up to --max-remakes times).
- The stop rule (flake_stats.StopRule) is checked over all workers: a
  number of reproductions (default 1), an iteration cap, or a time
  limit.  Until it is met the other workers run on; once it is, their
  runs are stopped and their machines destroyed.

Everything goes in the farm directory: farm.json (the state, rewritten on
every change, which --status reads), farm.log, vms/<name>.log (the ltvm
children), workers/<machine>/<run-id>/ (each batch as `suite collect`
leaves it), frozen/<machine>/ (the evidence: auster/, and <node>/ with
lctl-dk.log, dmesg.txt, crash/ and vmcore) and summary.json.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import (
    flake_capture,
    flake_stats,
    remote_host,
    suite_queue,
    suite_run,
    suite_shape,
)
from .flake_stats import StopRule, Tally
from .qemu_run import die, is_running
from .suite_run import SuiteTarget, Unreachable
from .vm_state import (
    EXIT_ERROR,
    EXIT_OK,
    ClusterInfo,
    ClusterNotFound,
    VMInfo,
    VMNotFound,
)

STATE = "farm.json"
LOG = "farm.log"
SUMMARY = "summary.json"
CONTROL = "control.json"
LOCK = ".runner.lock"
DEFAULT_PREFIX = "ltvmf"
DEFAULT_WORKERS = 2
# ONLY_REPEAT per batch: a batch is one auster run, and the farm counts
# and checks the stop rule between batches.
DEFAULT_BATCH = 20
# ONLY_MINUTES per batch, so a slow subtest still ends its batch.
DEFAULT_BATCH_MINUTES = 10
DEFAULT_MAX_REMAKES = 2
# One blocking wait in the guest; the worker looks at the stop flag and
# the guest's progress in between.
WAIT_WINDOW = 20
# How long a node whose QEMU is alive may not answer before it is lost.
LOST_SECONDS = 600
# Before a batch that follows one infrastructure trouble ended.
RETRY_PAUSE = 10
# auster's exit status when a --stop-on-error subtest failed.
STOP_NOW_RC = 111
# A copy of a run back from the guest (rsync) may take this long.
COLLECT_TIMEOUT = 1800
# No iteration ended for this long: the subtest hangs.
DEFAULT_HANG_MINUTES = 30

# Worker states.
MAKING = "making"
RUNNING = "running"
CAPTURING = "capturing"
FROZEN = "frozen"
LOST = "lost"
DONE = "done"
RELEASED = "released"


def now() -> float:
    return time.time()


def _fmt(seconds: float | None) -> str:
    return suite_queue._fmt(seconds)


# -- what a batch found ----------------------------------------------------


def batch_rows(dest: Path) -> list[dict[str, Any]]:
    """Every subtest entry in a collected batch, framework steps left
    out: with ONLY_REPEAT each iteration is an entry of its own."""
    rows: list[dict[str, Any]] = []
    for path in sorted(dest.rglob("results.yml")):
        for s in suite_run.parse_results(path.read_text(errors="replace")):
            for t in s["subtests"]:
                rows.append(
                    {
                        "suite": s["name"],
                        **t,
                        "name": suite_queue.subname(t["name"]),
                    }
                )
    return rows


def _duration(row: dict[str, Any]) -> float | None:
    try:
        return float(row.get("duration") or "")
    except ValueError:
        return None


def selected(name: str, subtests: list[str]) -> bool:
    """Whether result *name* is one of the farm's subtests: itself, or a
    lettered member of a bare number (ONLY=56 runs 56a, 56b...)."""
    for s in subtests:
        if name == s:
            return True
        if s.isdigit() and re.fullmatch(rf"{s}[a-z]+", name):
            return True
    return False


def stop_list(subtests: list[str]) -> str:
    """auster's --stop-on-error list.  test-framework looks up
    STOP_ON_ERROR_<the subtest that ran>, so a bare number stands for
    every lettered subtest it selects."""
    out: list[str] = []
    letters = [chr(c) for c in range(ord("a"), ord("z") + 1)]
    for s in subtests:
        out.append(s)
        if s.isdigit():
            out += [s + a for a in letters]
            out += [s + a + b for a in letters for b in letters]
    return ",".join(out)


def judge(
    rows: list[dict[str, Any]],
    status: suite_run.RunStatus | None,
    subtests: list[str] | None = None,
) -> dict[str, Any]:
    """What one batch was: its iterations, and whether it reproduced,
    hit infrastructure trouble, only skipped, or passed.

    A node that rebooted under the run crashed (kind "crash"); a subtest
    with a status other than PASS or SKIP failed (kind "failure").  A run
    that ended badly with neither is infrastructure: the suite did not
    get to the subtest (setup failed), or a framework step failed.
    """
    rows = [{**r, "name": suite_queue.subname(r["name"])} for r in rows]
    its = [
        r
        for r in rows
        if r.get("status")
        and r["name"] not in suite_queue.FRAMEWORK_STEPS
        # A subtest that runs another suite (sanity-compr's sanity)
        # logs that suite's subtests too: they are not iterations.
        and (subtests is None or selected(r["name"], subtests))
    ]
    framework = [
        r
        for r in rows
        if r["name"] in suite_queue.FRAMEWORK_STEPS
        and r.get("status") not in (None, "PASS", "SKIP")
    ]
    failed = [r for r in its if r["status"] not in ("PASS", "SKIP")]
    ran = [r for r in its if r["status"] != "SKIP"]
    out: dict[str, Any] = {
        "iterations": its,
        "failed": [
            {
                "subtest": r["name"],
                "status": r["status"],
                "error": r.get("error", ""),
            }
            for r in failed
        ],
    }
    rebooted = list(status.rebooted) if status else []
    if rebooted:
        out.update(kind="crash", nodes=rebooted)
    elif failed:
        out["kind"] = "failure"
    elif status is None or status.state != "done":
        out.update(
            kind="infra",
            reason=f"run {status.state if status else 'lost'}",
        )
    elif framework:
        out.update(
            kind="infra",
            reason="framework step failed: "
            + ", ".join(f"{r['name']} {r['status']}" for r in framework),
        )
    elif status.rc not in (0, None) and not ran:
        out.update(kind="infra", reason=f"suite rc={status.rc}, no subtest ran")
    elif its and not ran:
        out["kind"] = "skipped"
    elif not its:
        out.update(kind="infra", reason="no subtest result")
    else:
        out["kind"] = "pass" if status.rc == 0 else "infra"
        if out["kind"] == "infra":
            out["reason"] = f"suite rc={status.rc}"
    return out


def progress_command(run_id: str) -> str:
    """Shell printing the iterations a running batch has recorded and
    how many of them failed, framework steps left out."""
    d = suite_run.run_dir(run_id)
    pad = " " * 12
    prog = (
        f'/^{pad}name:/ {{ n = $2; sub(/^test_/, "", n) }}\n'
        f"/^{pad}status:/ {{\n"
        '\ts = $2; gsub(/\'/, "", s)\n'
        '\tif (n == "setup" || n == "cleanup" || s == "SKIP") next\n'
        "\ti++\n"
        '\tif (s != "PASS") b++\n'
        "}\n"
        "END { print i + 0, b + 0 }"
    )
    return (
        f"f=$(ls {d}/logs/*/*/results.yml 2>/dev/null | head -1); "
        '[[ -n $f ]] || { echo "0 0"; exit 0; }; '
        f'awk {shlex.quote(prog)} "$f"'
    )


def kill_command(run_id: str) -> str:
    """Shell that stops a batch's run.sh and everything in its session,
    and leaves a done file.  It signals only a live run.sh of this run,
    and nothing once the run wrote its own done."""
    d = suite_run.run_dir(run_id)
    me = shlex.quote(f"/{run_id}/run.sh")
    return (
        f"[[ -s {d}/done ]] && exit 0; "
        f"pid=$(cat {d}/pid 2>/dev/null); sid=; "
        f'[[ -n $pid ]] && grep -aqF {me} "/proc/$pid/cmdline" 2>/dev/null && '
        'sid=$(ps -o sid= -p "$pid" | tr -d " "); '
        'if [[ -n $sid ]]; then pkill -TERM -s "$sid"; sleep 3; '
        'pkill -KILL -s "$sid"; fi; '
        f"[[ -s {d}/done ]] || echo rc=stopped > {d}/done; exit 0"
    )


_CURRENT = re.compile(r"^== \S+ test (\S+?):")


def current_subtest(status: suite_run.RunStatus | None) -> str | None:
    """The subtest a run was in, from its last `== suite test N:` line."""
    m = _CURRENT.match(status.current) if status else None
    return m.group(1) if m else None


# -- the farm ---------------------------------------------------------------


class Farm:
    """The runner: workers in threads, the state in farm.json."""

    def __init__(
        self, fdir: Path, state: dict[str, Any], ops: Any | None = None
    ) -> None:
        self.fdir = fdir
        self.state = state
        self.ops = ops or suite_queue.Ops(self.cfg, fdir)
        self.lock = threading.RLock()
        self.stopping: str | None = state.get("stop_reason")
        self.kill_runs = False
        self.threads: list[threading.Thread] = []
        self.cluster_lock = threading.Lock()
        # One memory dump at a time: each checks the free space for
        # itself alone.
        self.dump_lock = threading.Lock()
        self.token = farm_token(fdir)

    @property
    def cfg(self) -> dict[str, Any]:
        out: dict[str, Any] = self.state["config"]
        return out

    @property
    def rule(self) -> StopRule:
        return StopRule.from_dict(self.cfg["rule"])

    def log(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        print(line, file=sys.stderr if self.cfg.get("json") else sys.stdout)
        sys.stdout.flush()
        try:
            with open(self.fdir / LOG, "a") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def save(self) -> None:
        with self.lock:
            _write(self.fdir, self.state)

    def worker_rec(self, name: str) -> dict[str, Any]:
        out: dict[str, Any] = self.state["workers"][name]
        return out

    def total(self) -> Tally:
        with self.lock:
            t = Tally()
            for w in self.state["workers"].values():
                t = t.merge(Tally.from_dict(w["tally"]))
            return t

    def event(self, name: str, kind: str, **info: Any) -> None:
        with self.lock:
            rec = {"t": now(), "machine": name, "kind": kind, **info}
            self.state.setdefault("events", []).append(rec)
        self.save()

    # -- machines --

    def shape(self) -> str:
        return str(self.cfg["shape"])

    def is_cluster(self) -> bool:
        return bool(self.ops.is_cluster(self.shape()))

    def target(self, name: str) -> SuiteTarget:
        t: SuiteTarget = self.ops._t(name)
        return t

    def make(self, name: str) -> str | None:
        """Create and deploy *name*; None, or what went wrong."""
        shape = self.shape()
        kind = suite_shape.CLUSTER if self.is_cluster() else suite_shape.SINGLE
        self.ops.kinds[name] = kind
        owned = self.ops.owned(name, shape)
        if owned is False:
            return f"{name} exists and is not this farm's"
        if owned and not self.ops.destroy(name, shape):
            return f"could not destroy the old {name}"
        if self.is_cluster():
            with self.cluster_lock:
                if self.stopping:
                    return None
                ok = self.ops.create(name, shape)
        else:
            ok = self.ops.create(name, shape)
        # create on a name that exists converges on that machine, so a
        # machine another farm made at the same moment is not ours.
        if self.ops.owned(name, shape) is not True:
            with self.lock:
                self.worker_rec(name)["not_ours"] = True
            return f"{name} is not this farm's after create"
        if not ok:
            return f"create failed (see vms/{name}.log)"
        if self.stopping:
            return None
        if not self.ops.deploy(name, shape):
            return f"deploy failed (see vms/{name}.log)"
        return None

    def prep(self, name: str) -> str | None:
        script = self.cfg.get("prep")
        if not script:
            return None
        for node in self.target(name).nodes:
            try:
                r = suite_run._ssh(node, "bash -s", stdin=script, timeout=600)
            except Unreachable as e:
                return f"prep on {node}: {e}"
            if r.returncode != 0:
                return (
                    f"prep on {node} failed rc={r.returncode}: "
                    f"{(r.stderr or r.stdout).strip()[-300:]}"
                )
        return None

    def destroy(self, name: str) -> bool:
        """Destroy the farm's own machine *name*; True when it is gone
        (or was never the farm's to destroy)."""
        rec = self.worker_rec(name)
        if rec.get("adopted") or rec.get("not_ours") or rec.get("keep"):
            return True
        owned = self.ops.owned(name, self.shape())
        if owned is None:
            return True
        if owned is False:
            return True
        lost = save_dumps(self.ops, name, self.fdir / "workers" / name)
        ok = not lost and bool(self.ops.destroy(name, self.shape()))
        if not ok:
            self.log(
                f"{name}: kept, crash dump not saved: {lost}"
                if lost
                else f"{name}: destroy failed (see vms/{name}.log)"
            )
            with self.lock:
                rec["destroy_failed"] = True
        return ok

    def nodes_down(self, name: str) -> list[str]:
        """Nodes whose QEMU is gone."""
        try:
            nodes = self.target(name).nodes
        except (Unreachable, RuntimeError, ValueError):
            return [name]
        down = []
        for n in nodes:
            try:
                vm = VMInfo.load(n)
                if remote_host.host_of(vm):
                    gone = remote_host.node_gone(vm)
                else:
                    gone = not is_running(vm)
                if gone:
                    down.append(n)
            except VMNotFound:
                down.append(n)
        return down

    # -- one batch --

    def run_batch(self, name: str, repeat: int, reuse: bool) -> dict[str, Any]:
        rec = self.worker_rec(name)
        cfg = self.cfg
        n = int(rec.get("batches", 0)) + 1
        run_id = f"flake-{self.token}-{n:04d}-{time.strftime('%H%M%S')}"
        with self.lock:
            rec.update(batches=n, run_id=run_id, live=[0, 0])
        self.save()
        t = self.target(name)
        subtests = list(cfg["subtests"])
        spec = self.ops.spec(self.shape())
        env = [
            *suite_shape.env(spec),
            *cfg.get("env", []),
            f"ONLY_REPEAT={repeat}",
            f"ONLY_MINUTES={cfg['batch_minutes']}",
        ]
        try:
            suite_run.start(
                t,
                run_id,
                cfg["suite"],
                only=" ".join(subtests),
                stop_on_error=stop_list(subtests),
                env=env,
                slow=bool(cfg.get("slow") or spec.get("slow")),
                short_timeouts=bool(cfg.get("short_timeouts")),
                real_nids=bool(cfg.get("real_nids")),
                keep_mounted=True,
                reuse=reuse,
            )
        except (Unreachable, RuntimeError, SystemExit) as e:
            return {
                "run_id": run_id,
                "kind": "infra",
                "reason": f"could not start: {e}",
                "iterations": [],
            }
        status, stop_sent, hung = self.follow(name, t, run_id)
        # A stop the farm sent counts only when the run ended by it,
        # not when auster had already ended on its own (rc 111 at a
        # failure, or 0).
        killed = stop_sent and (
            status is None
            or status.state == "died"
            or (status.state == "done" and status.rc is None)
        )
        down = self.nodes_down(name)
        dest = self.fdir / "workers" / name / run_id
        copied = False
        if t.exec_node not in down and (status is not None or down):
            copied = bool(self.ops.collect(name, run_id, dest, COLLECT_TIMEOUT))
        rows = batch_rows(dest)
        if killed and rows and rows[-1].get("status") != "PASS":
            # The subtest the farm interrupted: not an iteration.
            rows = rows[:-1]
        out = judge(rows, status, subtests)
        out.update(run_id=run_id, dest=str(dest), copied=copied)
        if down:
            # A node's QEMU died: what failed after that is its doing.
            out.update(
                kind="infra",
                reason=f"QEMU gone on {', '.join(down)}",
                iterations=[
                    r for r in out["iterations"] if r["status"] == "PASS"
                ],
                failed=[],
            )
        elif status is None:
            out.update(kind="infra", reason="ssh lost", failed=[])
        elif hung:
            out.pop("reason", None)
            out.update(
                kind="hang",
                subtest=current_subtest(status),
                failed=[
                    {
                        "subtest": current_subtest(status) or "?",
                        "status": "HANG",
                        "error": f"no iteration ended in {hung:.0f}s",
                    }
                ],
            )
        elif killed and out["kind"] not in ("failure", "crash"):
            out.update(kind="stopped", reason=f"stopped ({self.stopping})")
        elif status.rc == STOP_NOW_RC and out["kind"] not in (
            "failure",
            "crash",
        ):
            # auster stopped on a failure, but its record of it did not
            # come back: still a reproduction.
            out.pop("reason", None)
            out["iterations"] = out["iterations"] + [
                {
                    "name": current_subtest(status) or "?",
                    "status": "FAIL",
                    "duration": None,
                }
            ]
            out.update(
                kind="failure",
                failed=[
                    {
                        "subtest": current_subtest(status) or "?",
                        "status": "FAIL",
                        "error": "auster stopped on an error (rc 111); "
                        "its results were not copied",
                    }
                ],
            )
        if out["kind"] == "crash":
            out["subtest"] = current_subtest(status)
        return out

    def follow(
        self, name: str, t: SuiteTarget, run_id: str
    ) -> tuple[suite_run.RunStatus | None, bool, float]:
        """Wait for the batch to end.  Returns its status (None when the
        machine is lost: QEMU gone, or no answer for LOST_SECONDS),
        whether the farm sent it a stop, and the seconds without a
        finished iteration when the farm took it as hung (else 0)."""
        rec = self.worker_rec(name)
        cfg = self.cfg
        hang_after = float(cfg.get("hang_minutes") or 0) * 60
        silent_since: float | None = None
        stop_sent = False
        last_its, last_change = -1, now()
        status: suite_run.RunStatus | None = None
        while True:
            if self.stopping and self.kill_runs and not stop_sent:
                self.log(f"{name}: stopping {run_id} ({self.stopping})")
                try:
                    r = suite_run._ssh(
                        t.exec_node, kill_command(run_id), timeout=60
                    )
                    # Sent again at the next look if this one failed.
                    stop_sent = r.returncode == 0
                except Unreachable:
                    pass
            try:
                suite_run.wait_for(t, run_id, WAIT_WINDOW)
                st = suite_run.query(t, run_id, report_done=True)
            except Unreachable:
                if self.nodes_down(name):
                    return None, stop_sent, 0
                silent_since = silent_since or now()
                if now() - silent_since > LOST_SECONDS:
                    return None, stop_sent, 0
                time.sleep(5)
                continue
            status = st[0] if st else None
            if status is None:
                return None, stop_sent, 0
            if status.state != "running" or status.rebooted:
                return status, stop_sent, 0
            # The run goes on on its node while another node of a
            # cluster is gone or silent (a server whose QEMU died).
            if status.unreachable:
                if self.nodes_down(name):
                    return status, stop_sent, 0
                silent_since = silent_since or now()
                if now() - silent_since > LOST_SECONDS:
                    return None, stop_sent, 0
            else:
                silent_since = None
            try:
                r = suite_run._ssh(
                    t.exec_node, progress_command(run_id), timeout=30
                )
                its, bad = (int(x) for x in r.stdout.split()[:2])
                with self.lock:
                    rec["live"] = [its, bad]
                if its != last_its:
                    last_its, last_change = its, now()
            except (Unreachable, ValueError):
                pass
            idle = now() - last_change
            if hang_after and idle > hang_after and not stop_sent:
                return status, stop_sent, idle

    # -- a reproduction --

    def freeze(self, name: str, batch: dict[str, Any]) -> None:
        """Keep the machine and its evidence.  The machine is marked kept
        before anything that can fail, so no error here lets the farm
        destroy it."""
        cfg = self.cfg
        rec = self.worker_rec(name)
        out = self.fdir / "frozen" / name
        info: dict[str, Any] = {
            "kind": batch["kind"],
            "run_id": batch.get("run_id"),
            "failed": batch.get("failed", []),
            "nodes": [],
            "exec_node": name,
            "dir": str(out),
            "at": now(),
            "errors": {},
        }
        with self.lock:
            rec.update(state=CAPTURING, keep=True, frozen=info)
        self.save()
        try:
            t = self.target(name)
            info.update(nodes=list(t.nodes), exec_node=t.exec_node)
            info["qemu"] = qemu_pids(t.nodes)
            out.mkdir(parents=True, exist_ok=True)
        except Exception as e:  # noqa: BLE001
            info["errors"]["target"] = repr(e)
            self._frozen(name, rec, info, batch)
            return
        captures = {}
        for node in t.nodes:
            try:
                captures[node] = flake_capture.capture_node(
                    node, out / node, since=self.state["started"]
                )
            except Exception as e:  # noqa: BLE001
                info["errors"][f"capture {node}"] = repr(e)
        info["captures"] = captures
        if batch.get("run_id"):
            try:
                suite_run.collect(
                    t,
                    batch["run_id"],
                    out / "auster",
                    True,
                    timeout=COLLECT_TIMEOUT,
                )
            except (Exception, SystemExit) as e:  # noqa: BLE001
                info["errors"]["auster"] = f"could not copy the run: {e!r}"
        if cfg.get("pause", True):
            try:
                info["paused"] = flake_capture.freeze(t.nodes)
            except Exception as e:  # noqa: BLE001
                info["errors"]["pause"] = repr(e)
        if cfg.get("dump"):
            dumps = {}
            with self.dump_lock:
                for node in t.nodes:
                    try:
                        dumps[node] = flake_capture.dump_memory(
                            node, out / node / "vmcore", cfg["dump"]
                        )
                    except Exception as e:  # noqa: BLE001
                        dumps[node] = {"errors": {"dump": repr(e)}}
            info["dumps"] = dumps
        self._frozen(name, rec, info, batch)

    def _frozen(
        self,
        name: str,
        rec: dict[str, Any],
        info: dict[str, Any],
        batch: dict[str, Any],
    ) -> None:
        with self.lock:
            rec.update(state=FROZEN, frozen=info, run_id=None, live=None)
        self.save()
        failed = ", ".join(f["subtest"] for f in batch.get("failed") or [])
        self.log(
            f"{name}: FROZEN after a {batch['kind']}"
            + (f" ({failed})" if failed else "")
            + f"; evidence in {info['dir']}"
        )

    # -- a worker --

    def worker(self, name: str) -> None:
        try:
            self._worker(name)
        except Exception as e:  # noqa: BLE001
            self.log(f"{name}: worker failed: {e!r}")
            with self.lock:
                rec = self.worker_rec(name)
                rec.update(
                    state=FROZEN if rec.get("keep") else LOST, error=repr(e)
                )
            self.save()

    def _worker(self, name: str) -> None:
        rec = self.worker_rec(name)
        cfg = self.cfg
        remakes = 0
        while not self.stopping:
            if not rec.get("adopted"):
                with self.lock:
                    rec["state"] = MAKING
                self.save()
                self.log(f"{name}: making ({self.shape()})")
                err = self.make(name)
                if err is None and not self.stopped():
                    err = self.prep(name)
                if self.stopped():
                    break
                if err is not None:
                    self.infra(name, "setup", err)
                    if rec.get("not_ours") or not self.destroy(name):
                        break
                    remakes += 1
                    if remakes > cfg["max_remakes"]:
                        break
                    continue
            elif rec.get("batches", 0) == 0:
                err = self.prep(name)
                if err is not None:
                    self.infra(name, "setup", err)
                    break
            outcome = self.loop(name)
            if outcome == "frozen":
                self.replace(name)
                return
            if outcome != "lost":
                return
            if rec.get("adopted") or not self.destroy(name):
                break
            remakes += 1
            if remakes > cfg["max_remakes"]:
                break
        with self.lock:
            if rec["state"] not in (FROZEN, DONE):
                rec["state"] = LOST if not self.stopping else DONE
        self.save()
        if rec["state"] == LOST:
            self.log(f"{name}: gave up after {remakes} remake(s)")

    def replace(self, frozen: str) -> None:
        """A new machine in the place of one that froze, while the stop
        rule wants more reproductions: the frozen one is kept."""
        if self.stopping or self.worker_rec(frozen).get("adopted"):
            return
        # The runner's check() may not have seen this freeze yet.
        if flake_stats.stop_reason(
            self.rule, self.total(), now() - self.state["started"]
        ):
            return
        with self.lock:
            names = list(self.state["workers"])
            name = machine_names(self.cfg, self.is_cluster(), len(names) + 1)[
                -1
            ]
            while name in self.state["workers"]:
                name += "x"
            self.state["workers"][name] = new_worker(adopted=False)
            th = threading.Thread(
                target=self.worker, args=(name,), name=name, daemon=True
            )
            self.threads.append(th)
        self.save()
        self.log(f"{name}: takes the place of {frozen}")
        th.start()

    def infra(self, name: str, where: str, reason: str) -> None:
        rec = self.worker_rec(name)
        with self.lock:
            t = Tally.from_dict(rec["tally"])
            t.add_infra()
            rec["tally"] = t.to_dict()
        self.event(name, "infra", where=where, reason=reason)
        self.log(f"{name}: infrastructure trouble ({where}): {reason}")

    def loop(self, name: str) -> str:
        """Run batches until the farm stops or this worker reproduces:
        "frozen", "lost" (the machine should be remade) or "done"."""
        rec = self.worker_rec(name)
        cfg = self.cfg
        per_batch = max(1, len(cfg["subtests"]))
        reuse = False
        strikes = 0
        with self.lock:
            rec["state"] = RUNNING
        self.save()
        while not self.stopping:
            with self.lock:
                running = sum(
                    1
                    for w in self.state["workers"].values()
                    if w["state"] in (RUNNING, MAKING)
                )
                # Each subtest of the list runs `repeat` times.
                repeat = flake_stats.batch_repeat(
                    self.rule,
                    self.total(),
                    max(1, running) * per_batch,
                    cfg["batch"],
                )
            if repeat <= 0:
                break
            began = now()
            b = self.run_batch(name, repeat, reuse)
            kind = b["kind"]
            with self.lock:
                rec["busy"] = rec.get("busy", 0.0) + now() - began
                t = Tally.from_dict(rec["tally"])
                for r in b["iterations"]:
                    if kind == "crash" and r["status"] != "PASS":
                        continue
                    t.add_iteration(r["name"], r["status"], _duration(r))
                if kind == "crash":
                    t.add_crash(b.get("subtest"))
                elif kind == "hang":
                    t.add_iteration(b.get("subtest") or "?", "HANG", None)
                rec["tally"] = t.to_dict()
                rec["live"] = None
            self.save()
            its = len(b["iterations"])
            self.log(
                f"{name}: {b['run_id']} {kind}, {its} iteration(s)"
                + (f": {b['reason']}" if b.get("reason") else "")
            )
            if kind == "stopped":
                break
            if kind in ("failure", "crash", "hang"):
                self.event(
                    name,
                    kind,
                    run_id=b["run_id"],
                    failed=b.get("failed", []),
                    nodes=b.get("nodes", []),
                )
                self.freeze(name, b)
                return "frozen"
            if kind == "skipped":
                self.event(name, "skipped", run_id=b["run_id"])
                self.request_stop("skipped", kill=True)
                break
            if kind == "infra":
                self.infra(name, b["run_id"], b.get("reason", "?"))
                if self.nodes_down(name) or b.get("reason") == "ssh lost":
                    return "lost"
                # A run that failed without the machine going: start
                # the next batch from a fresh mount, and remake the
                # machine when that keeps failing.
                reuse = False
                strikes += 1
                if strikes > cfg["max_remakes"]:
                    return "lost"
                time.sleep(RETRY_PAUSE)
                continue
            reuse = True
            strikes = 0
        with self.lock:
            rec["state"] = DONE
            rec["run_id"] = None
        self.save()
        return "done"

    # -- the main loop --

    def request_stop(self, reason: str, kill: bool) -> None:
        with self.lock:
            if self.stopping:
                self.kill_runs = self.kill_runs or kill
                return
            self.stopping = reason
            self.kill_runs = kill
            self.state["stop_reason"] = reason
            self.state["stopped_at"] = now()
        self.save()
        self.log(f"farm: stopping ({reason})")

    def check(self) -> None:
        reason = flake_stats.stop_reason(
            self.rule, self.total(), now() - self.state["started"]
        )
        if reason:
            # An iteration cap lets running batches end, since each asked
            # for no more than its share; the others stop the runs now.
            self.request_stop(reason, kill=reason != "iterations")
        ctl = self.fdir / CONTROL
        if ctl.exists():
            try:
                want = json.loads(ctl.read_text())
            except (OSError, ValueError):
                want = {}
            ctl.unlink(missing_ok=True)
            if want.get("stop"):
                self.request_stop("stopped by --stop", kill=True)
            if want.get("thaw"):
                with self.lock:
                    result = thaw_frozen(self.state)
                self.save()
                self.log(f"farm: thawed on request: {result}")

    def stopped(self) -> bool:
        """Whether the farm is stopping (another thread may set it at
        any moment)."""
        return self.stopping is not None

    def alive(self) -> bool:
        with self.lock:
            return any(th.is_alive() for th in self.threads)

    def run(self) -> int:
        self.state["runner"] = {"pid": os.getpid(), "host": os.uname()[1]}
        self.save()
        self.log(
            f"farm: {self.cfg['suite']} {' '.join(self.cfg['subtests'])}"
            f" on {len(self.state['workers'])} {self.shape()} machine(s),"
            f" {self.rule.describe()}; state in {self.fdir}"
        )
        for name in list(self.state["workers"]):
            th = threading.Thread(
                target=self.worker, args=(name,), name=name, daemon=True
            )
            with self.lock:
                self.threads.append(th)
            th.start()
        interrupted = 0
        while self.alive():
            try:
                self.check()
                time.sleep(1)
            except KeyboardInterrupt:
                interrupted += 1
                if interrupted > 1:
                    self.log("farm: interrupted twice, leaving at once")
                    self.save()
                    return EXIT_ERROR
                self.request_stop("interrupted", kill=True)
        self.check()
        if not self.stopping:
            self.request_stop("every worker ended", kill=False)
        for name, w in list(self.state["workers"].items()):
            if w["state"] == FROZEN or w.get("keep"):
                continue
            if self.destroy(name) and not w.get("adopted"):
                with self.lock:
                    w["destroyed"] = True
        self.state["ended"] = now()
        self.save()
        summary = summarize(self.fdir, self.state)
        (self.fdir / SUMMARY).write_text(json.dumps(summary, indent=1))
        if self.cfg.get("json"):
            print(json.dumps(summary, indent=2))
        else:
            print_summary(summary)
        return EXIT_OK if summary["total"]["iterations"] else EXIT_ERROR


# -- reading a farm ------------------------------------------------------------


def summarize(fdir: Path, state: dict[str, Any]) -> dict[str, Any]:
    cfg = state["config"]
    conf = float(cfg.get("confidence", 0.95))
    total = Tally()
    workers = []
    frozen = []
    for name, w in state["workers"].items():
        t = Tally.from_dict(w["tally"])
        total = total.merge(t)
        row = {
            "machine": name,
            "state": w["state"],
            "adopted": bool(w.get("adopted")),
            "batches": w.get("batches", 0),
            "iterations": t.iterations,
            "reproductions": t.reproductions,
            "infra": t.infra,
            "live": w.get("live"),
            "busy_seconds": w.get("busy", 0.0),
            "destroy_failed": bool(w.get("destroy_failed"))
            and not w.get("destroyed"),
        }
        workers.append(row)
        if w["state"] == FROZEN and w.get("frozen"):
            f = w["frozen"]
            frozen.append(
                {
                    "machine": name,
                    "kind": f.get("kind"),
                    "failed": f.get("failed", []),
                    "nodes": f.get("nodes", []),
                    "exec_node": f.get("exec_node")
                    or (f.get("nodes") or [name])[0],
                    "dir": f.get("dir"),
                    "paused": any(
                        v == "paused" for v in (f.get("paused") or {}).values()
                    ),
                    "dumps": {
                        n: d.get("path")
                        for n, d in (f.get("dumps") or {}).items()
                        if d.get("path") and d.get("bytes")
                    },
                }
            )
    end = state.get("ended") or now()
    events = state.get("events", [])
    tp = throughput(total.iterations, workers, end - state["started"])
    stats = flake_stats.rate(
        total,
        conf,
        stopped_on_failure=state.get("stop_reason") == "failures",
        single_subtest=len(cfg["subtests"]) == 1,
    )
    # results.yml durations are whole seconds and leave out auster's own
    # time, so a worker's real pace comes from its batch time.
    per = tp["batch_seconds_per_iteration"]
    stats["per_hour"] = 3600 / per if per else None
    return {
        "dir": str(fdir),
        "suite": cfg["suite"],
        "subtests": cfg["subtests"],
        "shape": cfg["shape"],
        "rule": StopRule.from_dict(cfg["rule"]).describe(),
        "state": "ended" if state.get("ended") else "running",
        "stop_reason": state.get("stop_reason"),
        "elapsed_seconds": end - state["started"],
        "total": {
            **stats,
            "failures": total.failures,
            "crashes": total.crashes,
            "skips": total.skips,
            "infra": total.infra,
            "by_subtest": total.by_subtest,
        },
        "workers": workers,
        "frozen": frozen,
        "infra_events": [e for e in events if e["kind"] == "infra"],
        "throughput": tp,
    }


def throughput(
    iterations: int, workers: list[dict[str, Any]], elapsed: float
) -> dict[str, Any]:
    """Iterations per hour of the farm's wall time, and batch time per
    iteration: what an iteration really costs, where the subtest's own
    duration leaves out auster's start, the remount and the farm's
    looks."""
    busy = sum(float(w.get("busy_seconds") or 0) for w in workers)
    return {
        "per_hour": 3600 * iterations / elapsed if elapsed > 0 else None,
        "batch_seconds_per_iteration": busy / iterations
        if iterations
        else None,
    }


def print_summary(s: dict[str, Any]) -> None:
    t = s["total"]
    print(
        f"flake farm {s['dir']}: {s['suite']} {' '.join(s['subtests'])}"
        f" on {s['shape']}, {s['state']}"
        + (f" ({s['stop_reason']})" if s.get("stop_reason") else "")
        + f", {_fmt(s['elapsed_seconds'])}"
    )
    print(f"  rule: {s['rule']}")
    for line in flake_stats.format_lines(t):
        print(f"  {line}")
    tp = s.get("throughput") or {}
    if tp.get("per_hour"):
        print(
            f"  {tp['per_hour']:.0f} iterations/h over the farm, "
            f"{tp['batch_seconds_per_iteration']:.1f}s of batch time each"
            " (setup and the farm's own looks included)"
        )
    if t["crashes"]:
        print(f"  {t['failures']} failure(s), {t['crashes']} crash(es)")
    if len(t.get("by_subtest") or {}) > 1:
        for name, c in sorted(t["by_subtest"].items()):
            print(f"    {name}: {c['failures']} of {c['iterations']} failed")
    if t["infra"]:
        print(f"  infrastructure trouble, not counted: {t['infra']} event(s)")
        for e in s["infra_events"][-5:]:
            print(f"    {e['machine']}: {e.get('reason', '')}")
    for w in s["workers"]:
        if w.get("destroy_failed"):
            print(
                f"  {w['machine']}: could not be destroyed; it is still there"
            )
        live = w.get("live")
        now_ = f", batch at {live[0]}" if live else ""
        print(
            f"  {w['machine']}: {w['state']}, {w['iterations']} iterations,"
            f" {w['reproductions']} reproduction(s), {w['infra']} infra{now_}"
        )
    for f in s["frozen"]:
        failed = (
            ", ".join(f"{x['subtest']} {x['status']}" for x in f["failed"])
            or f["kind"]
        )
        print(f"  FROZEN {f['machine']} ({failed}): evidence in {f['dir']}")
        nodes = " ".join(f["nodes"])
        if f["paused"]:
            print(
                f"    paused; to log in: ltvm suite flake --thaw {s['dir']},"
                f" then ssh {f['exec_node']}"
            )
        else:
            print(f"    running; ssh {f['exec_node']}  (nodes: {nodes})")
        for node, path in f["dumps"].items():
            print(f"    vmcore of {node}: {path}")
    if s["frozen"]:
        print(f"  release: ltvm suite flake --release {s['dir']}")


def load(fdir: Path) -> dict[str, Any]:
    try:
        out: dict[str, Any] = json.loads((fdir / STATE).read_text())
        return out
    except (OSError, ValueError) as e:
        die(f"{fdir}: no flake farm state ({e})")
        raise


def _fdir(where: str) -> Path:
    return Path(os.path.abspath(os.path.expanduser(where)))


def farm_token(fdir: Path) -> str:
    """A short id of the farm, in its run ids: two farms on one guest
    never share a run directory."""
    return hashlib.sha1(str(fdir).encode()).hexdigest()[:6]


def new_worker(adopted: bool) -> dict[str, Any]:
    return {
        "state": "pending",
        "adopted": adopted,
        "tally": Tally().to_dict(),
        "batches": 0,
    }


def qemu_pids(nodes: list[str]) -> dict[str, int]:
    """Each node's QEMU pid, so a later thaw can tell the frozen guest
    from a VM made since under its name."""
    out = {}
    for n in nodes:
        try:
            out[n] = int(VMInfo.load(n).pid)
        except (VMNotFound, ValueError, TypeError):
            continue
    return out


def _lock(fdir: Path) -> Any:
    """The runner's lock on the farm directory, or None when another
    runner holds it."""
    f = open(fdir / LOCK, "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


def runner_alive(state: dict[str, Any], fdir: Path | None = None) -> bool:
    """Whether a runner holds the farm: its lock is held, else its
    recorded pid is alive on this host."""
    if fdir is not None and (fdir / LOCK).exists():
        held = _lock(fdir)
        if held is None:
            return True
        held.close()
        return False
    r = state.get("runner") or {}
    if r.get("host") != os.uname()[1] or not r.get("pid"):
        return False
    try:
        os.kill(int(r["pid"]), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return not state.get("ended")


def cmd_status(where: str, use_json: bool) -> int:
    fdir = _fdir(where)
    state = load(fdir)
    s = summarize(fdir, state)
    s["runner_alive"] = runner_alive(state, fdir)
    if not s["runner_alive"] and s["state"] == "running":
        s["state"] = "runner gone"
    if use_json:
        print(json.dumps(s, indent=2))
    else:
        print_summary(s)
    return EXIT_OK


def cmd_collect(where: str, use_json: bool) -> int:
    """Write summary.json again from the saved state, and print it: for
    a farm whose runner died before it wrote one.  A batch copied back
    after the last save of the state is not in it."""
    fdir = _fdir(where)
    state = load(fdir)
    s = summarize(fdir, state)
    s["runner_alive"] = runner_alive(state, fdir)
    if not s["runner_alive"] and s["state"] == "running":
        s["state"] = "runner gone"
    (fdir / SUMMARY).write_text(json.dumps(s, indent=1))
    if use_json:
        print(json.dumps(s, indent=2))
    else:
        print_summary(s)
        print(f"  summary: {fdir / SUMMARY}")
    return EXIT_OK


def cmd_stop(where: str) -> int:
    fdir = _fdir(where)
    state = load(fdir)
    if not runner_alive(state, fdir):
        die(f"{fdir}: no runner is going on this host")
    (fdir / CONTROL).write_text(json.dumps({"stop": True}))
    print(f"asked the farm in {fdir} to stop")
    return EXIT_OK


def _same_guest(node: str, pid: int | None) -> bool:
    """Whether *node* is still the QEMU the farm froze."""
    if pid is None:
        return True
    try:
        return int(VMInfo.load(node).pid) == pid
    except (VMNotFound, ValueError, TypeError):
        return False


def thaw_frozen(state: dict[str, Any]) -> dict[str, dict[str, str]]:
    """QMP cont to every frozen node that is still the guest the farm
    froze; the paused record keeps the nodes that did not resume."""
    out: dict[str, dict[str, str]] = {}
    for name, w in state["workers"].items():
        f = w.get("frozen")
        if w["state"] != FROZEN or not f:
            continue
        pids = f.get("qemu") or {}
        paused = dict(f.get("paused") or {})
        res: dict[str, str] = {}
        same = [n for n in f.get("nodes", []) if _same_guest(n, pids.get(n))]
        for n in f.get("nodes", []):
            if n not in same:
                res[n] = "error: not the VM the farm froze, left alone"
        if same:
            res.update(flake_capture.thaw(same))
        for n, st in res.items():
            if st == "running":
                paused.pop(n, None)
        f["paused"] = paused
        out[name] = res
    return out


def _failed(result: dict[str, dict[str, str]]) -> bool:
    return any(
        str(v).startswith("error") for r in result.values() for v in r.values()
    )


def cmd_thaw(where: str, use_json: bool) -> int:
    fdir = _fdir(where)
    state = load(fdir)
    if runner_alive(state, fdir):
        # The runner owns the state while it runs: it thaws them.
        (fdir / CONTROL).write_text(json.dumps({"thaw": True}))
        print(f"asked the farm in {fdir} to thaw its frozen machines")
        return EXIT_OK
    out = thaw_frozen(state)
    _write(fdir, state)
    if use_json:
        print(json.dumps(out, indent=2))
    else:
        for name, states in out.items():
            print(
                f"{name}: " + ", ".join(f"{n} {s}" for n, s in states.items())
            )
    return EXIT_ERROR if _failed(out) else EXIT_OK


def save_dumps(ops: suite_queue.Ops, name: str, dest: Path) -> str | None:
    """Copy the host's crash dumps of machine *name*'s nodes to
    dest/<node>/crash/ before it is destroyed with them; None, or why
    one was not saved."""
    for node, _ in ops._per_node(name, dest):
        err = flake_capture.save_host_dumps(node, dest / node)
        if err:
            return err
    return None


def cmd_release(where: str, use_json: bool) -> int:
    """Destroy the farm's frozen machines (a machine given with --on is
    thawed and left), and any other machine of the farm still there.  A
    machine whose crash dump cannot be saved is kept."""
    fdir = _fdir(where)
    state = load(fdir)
    if runner_alive(state, fdir):
        die(f"{fdir}: the farm is still running; --stop it first")
    ops = suite_queue.Ops(state["config"], fdir)
    shape = state["config"]["shape"]
    kind = suite_shape.CLUSTER if ops.is_cluster(shape) else suite_shape.SINGLE
    out: dict[str, str] = {}
    failed = False
    for name, w in state["workers"].items():
        if w["state"] == RELEASED:
            continue
        ops.kinds[name] = kind
        if w.get("adopted") or w.get("not_ours"):
            if w["state"] == FROZEN:
                res = thaw_frozen({"workers": {name: w}}).get(name, {})
                if _failed({name: res}):
                    out[name] = f"thaw failed: {res}"
                    failed = True
                    continue
                out[name] = "thawed (not this farm's to destroy)"
            w["state"] = RELEASED
            continue
        owned = ops.owned(name, shape)
        if owned is None:
            out[name] = "gone"
        elif owned is False:
            out[name] = "not this farm's, left alone"
            continue
        elif lost := save_dumps(ops, name, fdir / "frozen" / name):
            out[name] = f"crash dump not saved, left alone: {lost}"
            failed = True
            continue
        elif ops.destroy(name, shape):
            out[name] = "destroyed"
        else:
            out[name] = "destroy failed"
            failed = True
            continue
        w["state"] = RELEASED
    _write(fdir, state)
    if use_json:
        print(json.dumps(out, indent=2))
    else:
        for name, what in out.items():
            print(f"{name}: {what}")
    return EXIT_ERROR if failed else EXIT_OK


def _write(fdir: Path, state: dict[str, Any]) -> None:
    tmp = fdir / f".{STATE}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    tmp.replace(fdir / STATE)


# -- starting a farm ---------------------------------------------------------


_SUBTEST_RE = re.compile(r"^[A-Za-z0-9_]+$")


def parse_subtests(items: list[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        for s in re.split(r"[,\s]+", item.strip()):
            if not s:
                continue
            s = s.removeprefix("test_")
            if not _SUBTEST_RE.match(s):
                die(f"bad subtest name {s!r}")
            if s not in out:
                out.append(s)
    return out


def _queue_args(args: argparse.Namespace) -> argparse.Namespace:
    """The namespace suite_queue.config_from_args reads, from the flake
    farm's options, so shapes and create options mean the same."""
    shape = args.shape or suite_shape.SINGLE
    defs: list[str] = []
    default = shape
    if shape in suite_shape.KINDS or shape in suite_shape.PRESETS:
        pass
    elif shape.split(":", 1)[0] in suite_shape.KINDS:
        defs, default = [f"farm={shape}"], "farm"
    else:
        die(
            f"--shape {shape}: give single, cluster, a preset "
            f"({', '.join(sorted(suite_shape.PRESETS))}) or a SPEC "
            "such as cluster:clients=1,servers=combined"
        )
    ns = argparse.Namespace(
        lustre_tree=args.lustre_tree or ".",
        prefix=args.prefix or DEFAULT_PREFIX,
        max_vms=1,
        max_clusters=1,
        os_target=args.os_target,
        kernel=args.kernel,
        vcpus=args.vcpus,
        mem=args.mem,
        mdt_disks=args.mdt_disks,
        ost_disks=args.ost_disks,
        disk_size=args.disk_size,
        root_size=None,
        disk_cache=None,
        no_ksm=args.no_ksm,
        create_opt=args.create_opt,
        deploy_opt=args.deploy_opt,
        zfs=args.zfs,
        chunk_minutes=None,
        target_minutes=None,
        slow=args.slow,
        debug_logs=False,
        job_timeout=None,
        create_wait=args.create_wait,
        shape=defs,
        default_shape=default,
        cluster_create_opt=args.cluster_create_opt,
        cluster_deploy_opt=args.cluster_deploy_opt,
        disk_floor=None,
        short_timeouts=args.short_timeouts,
        real_nids=args.real_nids,
    )
    return ns


def config_from_args(args: argparse.Namespace, fdir: Path) -> dict[str, Any]:
    if not args.on and not args.lustre_tree:
        die("give --lustre-tree to make machines, or --on with deployed ones")
    subtests = parse_subtests(args.subtests)
    if not subtests:
        die("name at least one subtest (sanity 56x, or sanity 56x,56y)")
    try:
        rule = StopRule(
            failures=None if args.failures == 0 else args.failures,
            iterations=args.iterations,
            seconds=None if args.time is None else args.time * 60,
        )
    except ValueError as e:
        die(f"stop rule: {e}")
    if args.batch < 1:
        die("--batch must be at least 1")
    try:
        flake_stats.z_for(args.confidence)
    except ValueError:
        die("--confidence must be between 0 and 1, such as 0.95")
    if args.time is not None and not math.isfinite(args.time):
        die("--time must be a number of minutes")
    if args.hang_minutes < 0:
        die("--hang-minutes must be 0 (off) or more")
    cfg = suite_queue.config_from_args(_queue_args(args))
    cfg["shape"] = cfg.pop("default_shape")
    prep = None
    if args.prep:
        try:
            prep = Path(os.path.expanduser(args.prep)).read_text()
        except OSError as e:
            die(f"--prep {args.prep}: {e}")
    env = list(args.env or [])
    for assign in env:
        k = assign.partition("=")[0]
        if k in ("ONLY", "ONLY_REPEAT", "ONLY_MINUTES", "EXCEPT"):
            die(f"--env {k}: the farm sets it (use --batch, --batch-minutes)")
    if not args.lustre_tree:
        cfg.pop("lustre_tree", None)
    cfg.update(
        suite=args.suite,
        subtests=subtests,
        env=env,
        rule=rule.to_dict(),
        batch=args.batch,
        batch_minutes=args.batch_minutes,
        workers=args.workers,
        max_remakes=args.max_remakes,
        pause=not args.no_pause,
        dump=args.dump,
        prep=prep,
        prep_file=args.prep,
        confidence=args.confidence,
        hang_minutes=args.hang_minutes,
        json=bool(args.json),
        owner=f"suite-flake:{fdir}",
    )
    return cfg


def default_fdir(suite: str) -> Path:
    return suite_run.results_root() / time.strftime(
        f"flake-{suite}-%Y%m%d-%H%M%S"
    )


def machine_names(cfg: dict[str, Any], cluster: bool, n: int) -> list[str]:
    p = cfg["prefix"]
    return [f"{p}-cl{i}" if cluster else f"{p}{i}" for i in range(1, n + 1)]


def _check_on(names: list[str]) -> dict[str, str]:
    """Each --on name's kind; dies on a name that is neither a VM nor a
    cluster, and on two that share a node."""
    kinds: dict[str, str] = {}
    seen: dict[str, str] = {}
    for name in names:
        try:
            nodes = [n.name for n in ClusterInfo.load(name).get_nodes()]
            kinds[name] = suite_shape.CLUSTER
        except ClusterNotFound:
            try:
                VMInfo.load(name)
            except VMNotFound:
                die(f"--on {name}: no such VM or cluster")
            nodes = [name]
            kinds[name] = suite_shape.SINGLE
        for n in nodes:
            if n in seen:
                die(f"--on {name} and --on {seen[n]} share the VM {n}")
            seen[n] = name
    return kinds


def cmd_suite_flake(args: argparse.Namespace) -> int:
    if args.status:
        return cmd_status(args.status, args.json)
    if args.collect:
        return cmd_collect(args.collect, args.json)
    if args.stop:
        return cmd_stop(args.stop)
    if args.thaw:
        return cmd_thaw(args.thaw, args.json)
    if args.release:
        return cmd_release(args.release, args.json)
    if not args.suite:
        die("name a suite and subtests: ltvm suite flake sanity 56x")
    fdir = _fdir(args.dir) if args.dir else default_fdir(args.suite)
    fdir.mkdir(parents=True, exist_ok=True)
    held = _lock(fdir)
    if held is None:
        die(f"{fdir}: another runner holds this farm")
    if (fdir / STATE).exists():
        die(f"{fdir} already holds a farm; give another --dir")
    cfg = config_from_args(args, fdir)
    ops = suite_queue.Ops(cfg, fdir)
    if args.on:
        names = list(dict.fromkeys(args.on))
        ops.kinds.update(_check_on(names))
    else:
        if args.workers < 1:
            die("--workers must be at least 1")
        names = machine_names(cfg, ops.is_cluster(cfg["shape"]), args.workers)
    state = {
        "version": 1,
        "config": cfg,
        "started": now(),
        "workers": {n: new_worker(bool(args.on)) for n in names},
        "events": [],
    }
    farm = Farm(fdir, state, ops)
    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        return farm.run()
    finally:
        held.close()


def _on_sigterm(signum: int, frame: Any) -> None:
    raise KeyboardInterrupt
