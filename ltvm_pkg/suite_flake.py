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
import contextlib
import hashlib
import json
import math
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from . import (
    flake_stats,
    queue_base,
    queue_collect,
    queue_command,
    queue_ops,
    run_end,
    suite_capture,
    suite_plan,
    suite_require,
    suite_run,
    suite_shape,
    suite_watch,
    timewarp,
    timewarp_nodes,
)
from .flake_stats import StopRule, Tally
from .processes import die
from .queue_job import Job
from .queue_plan import plan_timewarp_only
from .suite_run import SuiteTarget, Unreachable
from .vm_state import (
    EXIT_ERROR,
    EXIT_OK,
    VMInfo,
)

STATE = "farm.json"
LOG = "farm.log"
SUMMARY = "summary.json"
CONTROL = "control.json"
LOCK = queue_base.LOCK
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
# Before a batch that follows one infrastructure trouble ended.
RETRY_PAUSE = 10
# auster's exit status when a --stop-on-error subtest failed.
STOP_NOW_RC = 111
# A copy of a run back from the guest (rsync) may take this long.
COLLECT_TIMEOUT = 1800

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
    return queue_base._fmt(seconds)


# -- what a batch found ----------------------------------------------------


def batch_rows(dest: Path) -> list[dict[str, Any]]:
    """Every subtest entry in a collected batch, framework steps left
    out: with ONLY_REPEAT each iteration is an entry of its own."""
    return list(queue_collect.result_entries(dest))


def _duration(row: dict[str, Any]) -> float | None:
    try:
        return float(row.get("duration") or "")
    except ValueError:
        return None


def selected(name: str, subtests: list[str]) -> bool:
    """Whether the framework runs *name* for the farm's ONLY: a bare
    number also takes its lettered subtests."""
    return bool(suite_plan.framework_only([name], " ".join(subtests)))


def number_of(subtests: list[str], known: Iterable[str]) -> int:
    """How many subtests the farm's *subtests* stand for: a bare number is
    each of the *known* ones that it selects, those of the suite or those
    that have run, and one where none is known."""
    names = {n for n in known if selected(n, subtests)}
    return len(names) + sum(
        not any(selected(n, [s]) for n in names) for s in subtests
    )


def stop_list(subtests: list[str], listed: list[str]) -> str:
    """auster's --stop-on-error list.  test-framework looks up
    STOP_ON_ERROR_<the subtest that ran>, so a bare number stands for
    itself with one or two lower case letters, and for every other
    subtest that it selects among *listed*, those found in the suite's
    script.  The script can run some that no reader finds."""
    letters = [chr(c) for c in range(ord("a"), ord("z") + 1)]
    two = [a + b for a in letters for b in letters]
    guessed = [s + x for s in subtests if s.isdigit() for x in letters + two]
    found = [t for t in listed if selected(t, subtests)]
    return ",".join(dict.fromkeys(subtests + guessed + found))


def judge(
    rows: list[dict[str, Any]],
    status: suite_run.RunStatus | None,
    subtests: list[str] | None = None,
    crashed: Sequence[str] = (),
) -> dict[str, Any]:
    """What one batch was: its iterations, and whether it reproduced,
    hit infrastructure trouble, only skipped, or passed.

    With a node *crashed* it is a "crash", if the run passed too: the
    farm hunts crashes as it does failures.  A subtest with a status
    other than PASS or SKIP failed (kind "failure").  A run
    that ended badly with neither is infrastructure: the suite did not
    get to the subtest (setup failed), or a framework step failed.
    """
    rows = [{**r, "name": queue_base.subname(r["name"])} for r in rows]
    its = [
        r
        for r in rows
        if r.get("status")
        and r["name"] not in suite_require.FRAMEWORK_ROWS
        # A subtest that runs another suite (sanity-compr's sanity)
        # logs that suite's subtests too: they are not iterations.
        and (subtests is None or selected(r["name"], subtests))
    ]
    framework = [
        r
        for r in rows
        if r["name"] in suite_require.FRAMEWORK_ROWS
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
    if crashed:
        out.update(kind="crash", nodes=list(crashed))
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


# -- the farm ---------------------------------------------------------------


class Farm:
    """The runner: workers in threads, the state in farm.json."""

    def __init__(
        self, fdir: Path, state: dict[str, Any], ops: Any | None = None
    ) -> None:
        self.fdir = fdir
        self.state = state
        self.ops = ops or queue_ops.Ops(self.cfg, fdir)
        self.files = queue_base.RunnerFiles(
            fdir, LOG, bool(self.cfg.get("json"))
        )
        self.lock = self.files.lock
        self.stopping: str | None = state.get("stop_reason")
        self.kill_runs = False
        self.threads: list[threading.Thread] = []
        self.cluster_lock = threading.Lock()
        # One memory dump at a time: each checks the free space for
        # itself alone.
        self.dump_lock = threading.Lock()
        self.token = farm_token(fdir)
        # By machine, as long as it has the same deployment.
        self.lists: dict[str, list[str]] = {}

    @property
    def cfg(self) -> dict[str, Any]:
        out: dict[str, Any] = self.state["config"]
        return out

    @property
    def rule(self) -> StopRule:
        return StopRule.from_dict(self.cfg["rule"])

    def log(self, msg: str) -> None:
        self.files.log(msg)

    def save(self) -> bool:
        with self.lock:
            return _write(self.files, self.state)

    def recorded(self) -> bool:
        """Save the state where an error must not end the worker: a
        machine that failed would go with it."""
        try:
            return self.save()
        except OSError as e:
            self.log(f"cannot write {self.fdir / STATE}: {e!r}")
            return False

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
        self.lists.pop(name, None)
        owned = self.ops.owned(name, shape)
        if owned is False:
            return f"{name} exists and is not this farm's"
        if owned and not self.destroy(name):
            return f"could not destroy the old {name}"
        try:
            with (
                self.cluster_lock
                if self.is_cluster()
                else contextlib.nullcontext()
            ):
                if self.stopped():
                    return None
                ok = self.ops.create_owned(name, shape)
        except queue_ops.NotOurs:
            with self.lock:
                self.worker_rec(name)["not_ours"] = True
            return f"{name} is not this farm's after create"
        if not ok:
            return f"create failed (see vms/{name}.log)"
        if self.stopped():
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
        if not self.ops.owned(name, self.shape()):
            return True
        error = self.ops.retire(
            name, self.shape(), self.fdir / "workers" / name
        )
        if error:
            self.log(f"{name}: {error}")
            with self.lock:
                rec["destroy_failed"] = True
        return not error

    # -- one batch --

    def listed(self, t: SuiteTarget) -> list[str]:
        """The subtests of the suite that is deployed on the machine, for
        the bare numbers among the farm's.  They are read once; when that
        fails there are none, and the next batch tries again."""
        subtests = self.cfg["subtests"]
        if t.name in self.lists or not any(s.isdigit() for s in subtests):
            return self.lists.get(t.name, [])
        why = "its script gave none"
        try:
            listed = suite_run.deployed_subtests(t, self.cfg["suite"])
        except Exception as e:  # noqa: BLE001
            listed, why = None, repr(e)
        if listed:
            self.lists[t.name] = listed
        else:
            self.log(
                f"{t.name}: could not list {self.cfg['suite']}'s subtests"
                f" ({why}): a batch may run on after one fails whose name has"
                " more than one or two lower case letters after its number"
            )
        return listed or []

    def watch(
        self, name: str, t: SuiteTarget, suite: str, env: list[str]
    ) -> suite_watch.Watch:
        return suite_watch.Watch(
            t.nodes,
            suite,
            env=env,
            minutes=self.cfg.get("hang_minutes"),
            clock=now,
            gone=lambda: self.ops.nodes_down(name),
            dumped=True,
        )

    def run_batch(
        self, name: str, repeat: int, reuse: bool, listed: list[str]
    ) -> dict[str, Any]:
        rec = self.worker_rec(name)
        cfg = self.cfg
        n = int(rec.get("batches", 0)) + 1
        run_id = f"flake-{self.token}-{n:04d}-{time.strftime('%H%M%S')}"
        if self.ops.timewarp_for(self.shape()):
            run_id += suite_run.TIMEWARP_RUN_SUFFIX
        with self.lock:
            rec.update(batches=n, run_id=run_id, live=[0, 0])
        self.save()
        t = self.target(name)
        subtests = list(cfg["subtests"])
        job = Job(
            id=run_id,
            shape=self.shape(),
            suite=cfg["suite"],
            only=subtests,
            stop_on_error=stop_list(subtests, listed),
            env=[
                *cfg.get("env", []),
                f"ONLY_REPEAT={repeat}",
                f"ONLY_MINUTES={cfg['batch_minutes']}",
            ],
        )
        watch = self.watch(name, t, job.suite, job.env or [])
        try:
            self.ops.start(name, job, run_id, reuse=reuse)
        except (Unreachable, RuntimeError, SystemExit) as e:
            return {
                "run_id": run_id,
                "kind": "infra",
                "reason": f"could not start: {e}",
                "iterations": [],
            }
        status, stop_sent, end = self.follow(name, t, run_id, watch)
        # A stop the farm sent counts only when the run ended by it,
        # not when auster had already ended on its own (rc 111 at a
        # failure, or 0).
        killed = stop_sent and (
            status is None
            or status.state == "died"
            or (status.state == "done" and status.rc is None)
        )
        down = self.ops.nodes_down(name)
        dest = self.fdir / "workers" / name / run_id
        copied = False
        if t.exec_node not in down and (status is not None or down):
            copied = bool(self.ops.collect(name, run_id, dest, COLLECT_TIMEOUT))
        rows = batch_rows(dest)
        if killed and rows and rows[-1].get("status") != "PASS":
            # The subtest the farm interrupted: not an iteration.
            rows = rows[:-1]
        out = judge(rows, status, subtests, end.nodes)
        out.update(run_id=run_id, dest=str(dest), copied=copied)
        inside = self.last_subtest(job, dest, status)
        if down or end.verdict in ("lost", "vanished"):
            # What failed after the machine went is its doing.
            out.update(
                kind="infra",
                reason=f"QEMU gone on {', '.join(down)}"
                if down
                else f"{end.verdict}: {end.why}",
                iterations=[
                    r for r in out["iterations"] if r["status"] == "PASS"
                ],
                failed=[],
                lost=True,
            )
        elif end.verdict == "timeout":
            out.pop("reason", None)
            out.update(
                kind="hang",
                subtest=inside,
                failed=[
                    {
                        "subtest": inside or "?",
                        "status": "HANG",
                        "error": end.why,
                    }
                ],
            )
        elif killed and out["kind"] not in ("failure", "crash"):
            out.update(kind="stopped", reason=f"stopped ({self.stopping})")
        elif (
            status is not None
            and status.rc == STOP_NOW_RC
            and out["kind"] not in ("failure", "crash")
        ):
            # auster stopped on a failure, but its record of it did not
            # come back: still a reproduction.
            out.pop("reason", None)
            out["iterations"] = out["iterations"] + [
                {
                    "name": inside or "?",
                    "status": "FAIL",
                    "duration": None,
                }
            ]
            out.update(
                kind="failure",
                failed=[
                    {
                        "subtest": inside or "?",
                        "status": "FAIL",
                        "error": "auster stopped on an error (rc 111); "
                        "its results were not copied",
                    }
                ],
            )
        if out["kind"] == "crash":
            out["subtest"] = inside
        return out

    def last_subtest(
        self, job: Job, dest: Path, status: suite_run.RunStatus | None
    ) -> str | None:
        """The one of the farm's subtests that a batch was last seen in,
        None when it was in another: the suite's cleanup, or one that
        SANITY_ONLY adds.  Of a suite that one of them runs (sanity-compr's
        sanity) it is that one."""
        live = (
            run_end.heard(status.current, status.test_started)
            if status
            else None
        )
        att = {"dest": str(dest), "run_id": job.id}
        last = queue_collect.what_ran(self.fdir, job, att, live).last
        ours = last and selected(last.test, self.cfg["subtests"])
        return last.test if last and ours else None

    def follow(
        self, name: str, t: SuiteTarget, run_id: str, watch: suite_watch.Watch
    ) -> tuple[suite_run.RunStatus | None, bool, suite_watch.End]:
        """Wait for the batch to end.  Returns its status (None when the
        run's node no longer answers, or has no record of it), whether
        the farm sent it a stop, and how it ended.  A batch that the farm
        has stopped is not taken as hung."""
        rec = self.worker_rec(name)
        stop_sent = False
        while True:
            if self.stopping and self.kill_runs and not stop_sent:
                self.log(f"{name}: stopping {run_id} ({self.stopping})")
                try:
                    stop_sent = suite_run.stop_run(t, run_id)
                except Unreachable:
                    pass
            try:
                self.ops.wait(name, run_id, WAIT_WINDOW)
                status = self.ops.status(name, run_id)
            except Unreachable as e:
                if end := watch.unanswered(str(e)):
                    return None, stop_sent, end
                time.sleep(5)
                continue
            if status is not None:
                failed = len(status.failed)
                with self.lock:
                    rec["live"] = [status.passed + failed, failed]
            end = watch.see(status)
            if end and not (end.verdict == "timeout" and stop_sent):
                return status, stop_sent, end

    # -- a reproduction --

    def freeze(self, name: str, batch: dict[str, Any]) -> None:
        """Keep the machine and its evidence.  The machine is marked kept
        before anything that can fail, so no error here lets the farm
        destroy it.  It is paused only when farm.json has its nodes: a
        --thaw after this runner has gone finds them there."""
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
        pause = cfg.get("pause", True)
        try:
            t = self.target(name)
            qemu = suite_capture.qemu_pids(t.nodes)
            out.mkdir(parents=True, exist_ok=True)
            with self.lock:
                info.update(
                    nodes=list(t.nodes), exec_node=t.exec_node, qemu=qemu
                )
                if pause:
                    info["paused"] = dict.fromkeys(t.nodes, "paused")
        except Exception as e:  # noqa: BLE001
            info["errors"]["target"] = repr(e)
            self._frozen(name, rec, info, batch)
            return
        if not self.recorded() and pause:
            pause = False
            info["paused"] = {}
            info["errors"]["pause"] = (
                f"not paused: {STATE} could not be written, and --thaw"
                " would not know of it"
            )
        suite_capture.capture_failure(
            t,
            info,
            out,
            since=self.state["started"],
            pause=pause,
            dump=cfg.get("dump"),
            dump_lock=self.dump_lock,
            timeout=COLLECT_TIMEOUT,
        )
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
        self.recorded()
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
            with self.lock:
                rec = self.worker_rec(name)
                rec.update(
                    state=FROZEN if rec.get("keep") else LOST, error=repr(e)
                )
            self.recorded()
            self.log(f"{name}: worker failed: {e!r}")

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
        reuse = False
        strikes = 0
        with self.lock:
            rec["state"] = RUNNING
        self.save()
        while not self.stopping:
            listed = self.listed(self.target(name))
            with self.lock:
                total = self.total()
                running = sum(
                    1
                    for w in self.state["workers"].values()
                    if w["state"] in (RUNNING, MAKING)
                )
                # Each subtest runs `repeat` times.
                each = number_of(cfg["subtests"], [*listed, *total.by_subtest])
                repeat = flake_stats.batch_repeat(
                    self.rule,
                    total,
                    max(1, running) * each,
                    cfg["batch"],
                )
            if repeat <= 0:
                break
            began = now()
            b = self.run_batch(name, repeat, reuse, listed)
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
            reproduced = kind in ("failure", "crash", "hang")
            if reproduced:
                # Before all that can fail, a line in the log too.
                self.freeze(name, b)
            self.save()
            its = len(b["iterations"])
            self.log(
                f"{name}: {b['run_id']} {kind}, {its} iteration(s)"
                + (f": {b['reason']}" if b.get("reason") else "")
            )
            if kind == "stopped":
                break
            if reproduced:
                self.event(
                    name,
                    kind,
                    run_id=b["run_id"],
                    failed=b.get("failed", []),
                    nodes=b.get("nodes", []),
                )
                return "frozen"
            if kind == "skipped":
                self.event(name, "skipped", run_id=b["run_id"])
                self.request_stop("skipped", kill=True)
                break
            if kind == "infra":
                self.infra(name, b["run_id"], b.get("reason", "?"))
                if self.ops.nodes_down(name) or b.get("lost"):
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
            reuse = suite_shape.keeps_mounted(cfg, self.ops.spec(self.shape()))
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
        if not self.save():
            self.log("farm: not started")
            return EXIT_ERROR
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
        saved = self.recorded()
        summary = summarize(self.fdir, self.state)
        self.files.write(SUMMARY, json.dumps(summary, indent=1))
        if self.cfg.get("json"):
            print(json.dumps(summary, indent=2))
        else:
            print_summary(summary)
        if not saved:
            left = [
                f"{name} ({w['state']})"
                for name, w in self.state["workers"].items()
                if not w.get("destroyed") and not w.get("not_ours")
            ]
            print(
                f"error: {self.fdir / STATE} could not be written and"
                " does not have the end of this farm.  Machines still there: "
                + (", ".join(left) or "none"),
                file=sys.stderr,
            )
            return EXIT_ERROR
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
        single_subtest=number_of(cfg["subtests"], total.by_subtest) == 1,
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


def runner_alive(state: dict[str, Any], fdir: Path | None = None) -> bool:
    """Whether a runner holds the farm: its lock is held, else its
    recorded pid is alive on this host."""
    if fdir is not None and (fdir / LOCK).exists():
        return queue_base.runner_alive(fdir)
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


def _open(where: str) -> tuple[Path, dict[str, Any], bool]:
    """A farm's directory, its state, and whether its runner goes on.  One
    that has gone wrote of a machine that it was capturing before it
    paused it, and may not have got to write the rest: it is frozen."""
    fdir = _fdir(where)
    state = load(fdir)
    alive = runner_alive(state, fdir)
    for w in state["workers"].values():
        if not alive and w["state"] == CAPTURING:
            w["state"] = FROZEN
    return fdir, state, alive


def _summary(where: str) -> tuple[Path, dict[str, Any]]:
    fdir, state, alive = _open(where)
    s = summarize(fdir, state)
    s["runner_alive"] = alive
    if not alive and s["state"] == "running":
        s["state"] = "runner gone"
    return fdir, s


def cmd_status(where: str, use_json: bool) -> int:
    _, s = _summary(where)
    if use_json:
        print(json.dumps(s, indent=2))
    else:
        print_summary(s)
    return EXIT_OK


def cmd_collect(where: str, use_json: bool) -> int:
    """Write summary.json again from the saved state, and print it: for
    a farm whose runner died before it wrote one.  A batch copied back
    after the last save of the state is not in it."""
    fdir, s = _summary(where)
    files = queue_base.RunnerFiles(fdir, LOG, use_json)
    written = files.write(SUMMARY, json.dumps(s, indent=1))
    if use_json:
        print(json.dumps(s, indent=2))
    else:
        print_summary(s)
        if written:
            print(f"  summary: {fdir / SUMMARY}")
    return EXIT_OK if written else EXIT_ERROR


def cmd_stop(where: str) -> int:
    fdir = _fdir(where)
    state = load(fdir)
    if not runner_alive(state, fdir):
        die(f"{fdir}: no runner is going on this host")
    (fdir / CONTROL).write_text(json.dumps({"stop": True}))
    print(f"asked the farm in {fdir} to stop")
    return EXIT_OK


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
        current = suite_capture.qemu_pids(f.get("nodes", []))
        same = [
            n
            for n in f.get("nodes", [])
            if n not in pids or current.get(n) == pids[n]
        ]
        for n in f.get("nodes", []):
            if n not in same:
                res[n] = "error: not the VM the farm froze, left alone"
        if same:
            res.update(suite_capture.thaw(same))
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
    fdir, state, alive = _open(where)
    if alive:
        # The runner owns the state while it runs: it thaws them.
        (fdir / CONTROL).write_text(json.dumps({"thaw": True}))
        print(f"asked the farm in {fdir} to thaw its frozen machines")
        return EXIT_OK
    out = thaw_frozen(state)
    saved = _write(queue_base.RunnerFiles(fdir, LOG, use_json), state)
    if use_json:
        print(json.dumps(out, indent=2))
    else:
        for name, states in out.items():
            print(
                f"{name}: " + ", ".join(f"{n} {s}" for n, s in states.items())
            )
    return EXIT_ERROR if _failed(out) or not saved else EXIT_OK


def cmd_release(where: str, use_json: bool) -> int:
    """Destroy the farm's frozen machines (a machine given with --on is
    thawed and left), and any other machine of the farm still there.  A
    machine whose crash dump cannot be saved is kept."""
    fdir, state, alive = _open(where)
    if alive:
        die(f"{fdir}: the farm is still running; --stop it first")
    ops = queue_ops.Ops(state["config"], fdir)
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
        elif error := ops.retire(name, shape, fdir / "frozen" / name):
            out[name] = error
            failed = True
            continue
        else:
            out[name] = "destroyed"
        w["state"] = RELEASED
    saved = _write(queue_base.RunnerFiles(fdir, LOG, use_json), state)
    if use_json:
        print(json.dumps(out, indent=2))
    else:
        for name, what in out.items():
            print(f"{name}: {what}")
    return EXIT_ERROR if failed or not saved else EXIT_OK


def _write(files: queue_base.RunnerFiles, state: dict[str, Any]) -> bool:
    return files.write(STATE, json.dumps(state, indent=1, sort_keys=True))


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
    """The namespace queue_command.config_from_args reads, from the flake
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
    ns = argparse.Namespace(**vars(args))
    ns.lustre_tree = args.lustre_tree or "."
    ns.prefix = args.prefix or DEFAULT_PREFIX
    ns.max_vms = ns.max_clusters = 1
    ns.root_size = ns.disk_cache = ns.chunk_minutes = ns.job_timeout = None
    ns.debug_logs = False
    ns.shape, ns.default_shape = defs, default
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
    cfg = queue_command.config_from_args(_queue_args(args))
    cfg["shape"] = cfg.pop("default_shape")
    plan_timewarp_only(cfg, [Job(id="", suite=args.suite, shape=cfg["shape"])])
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
    return [
        queue_base.machine_name(cfg["prefix"], cluster, i)
        for i in range(1, n + 1)
    ]


def _check_on(
    names: list[str], suite: str, env: list[str], warp: bool = False
) -> dict[str, str]:
    """Each --on name's kind; dies on a name that is neither a VM nor a
    cluster, on two that share a node, and on a machine that ltvm suite
    run would not run *suite* on, or not with --timewarp if *warp*."""
    kinds: dict[str, str] = {}
    targets: list[SuiteTarget] = []
    seen: dict[str, str] = {}
    for name in names:
        try:
            target = suite_run.resolve_target(name)
        except suite_run.TargetNotFound:
            die(f"--on {name}: no such VM or cluster")
        kinds[name] = (
            suite_shape.CLUSTER
            if target.kind == "cluster"
            else suite_shape.SINGLE
        )
        nodes = target.nodes
        for n in nodes:
            if n in seen:
                die(f"--on {name} and --on {seen[n]} share the VM {n}")
            seen[n] = name
        targets.append(target)
    for target in targets:
        if warp:
            try:
                if target.kind == "cluster":
                    raise RuntimeError(timewarp_nodes.refusal("a cluster"))
                timewarp.check_guest(VMInfo.load(target.exec_node))
            except RuntimeError as e:
                die(f"--on {target.name}: {e}")
        suite_run.require_free(target, suite, env)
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
    held = queue_base.try_runner_lock(fdir)
    if held is None:
        die(f"{fdir}: another runner holds this farm")
    if (fdir / STATE).exists():
        die(f"{fdir} already holds a farm; give another --dir")
    cfg = config_from_args(args, fdir)
    ops = queue_ops.Ops(cfg, fdir)
    if args.on:
        names = list(dict.fromkeys(args.on))
        ops.kinds.update(
            _check_on(
                names, cfg["suite"], cfg["env"], bool(cfg.get("timewarp"))
            )
        )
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
