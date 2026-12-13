"""ltvm suite queue: run many suites over short-lived single VMs.

A static split (one VM per suite, or per fixed START_AT/STOP_AT range,
all made up front and kept to the end) left a December run 47% busy:
every VM waited for the slowest suite.  The older burndown queue packed
by CI estimates, which are 0.2x to 0.9x off locally, polled every 60 s
and kept every VM to the end of the queue.  Making and deploying a VM
now takes about half a minute, so this runner makes VMs only when there
is work for them and destroys each as soon as there is none:

- suite_plan cuts each suite into jobs of about --chunk-minutes by local
  timings;
- up to --max-vms workers (never more than there are jobs) each make a
  VM (`ltvm create` + `deploy-lustre`, the checkout's own ltvm as
  `cluster create` runs it, so each step has its own process and log),
  take the longest job left, run it through suite_run's recipe, wait on
  the guest's run.sh rather than polling, collect, and take the next;
- a worker with no job left destroys its VM at once;
- a VM that crashes, stops answering or hangs past the job's limit is
  destroyed and made again; its job is failed once and what was left of
  it requeued once.  A job that ran no subtest at all (a wedged VM) is
  requeued whole, once.

Everything goes in the queue directory: queue.json (the state, rewritten
on every change, which --resume reads), queue.log, vms/<vm>.log (create,
deploy and destroy output), jobs/<job>/ (what `suite collect` makes; a
retry in jobs/<job>.retry/) and summary.json.

Single VMs only: clusters are not queued in this version.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import suite_plan, suite_run
from .qemu_run import die
from .suite_run import RunStatus, SuiteTarget, Unreachable
from .vm_state import EXIT_ERROR, EXIT_OK, VMInfo, VMNotFound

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
_CURRENT = re.compile(r"^== \S+ test (\S+?):")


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
    """What a worker does to VMs and guests.  The tests replace it."""

    def __init__(self, cfg: dict[str, Any], qdir: Path) -> None:
        self.cfg = cfg
        self.qdir = qdir

    @property
    def owner(self) -> str:
        return str(self.cfg.get("owner") or f"suite-queue:{self.qdir}")

    # VM lifecycle, through the checkout's own ltvm.
    def _ltvm(self, vm: str, args: list[str], timeout: float) -> bool:
        from .vm_cluster import _ltvm

        # The queue's own owner, whatever the caller's: it is how a
        # worker tells its VMs from another queue's of the same names.
        env = dict(os.environ, LTVM_NO_UPDATE="1", LTVM_OWNER_ID=self.owner)
        log = self.qdir / "vms" / f"{vm}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a") as f:
            f.write(f"\n$ ltvm {' '.join(args)}\n")
            f.flush()
            try:
                r = subprocess.run(
                    [*_ltvm(), *args],
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env=env,
                    timeout=timeout,
                    # Out of the runner's process group: a Ctrl-C there
                    # must not kill a create, deploy or destroy midway.
                    start_new_session=True,
                )
            except subprocess.TimeoutExpired:
                f.write(f"(timed out after {timeout:.0f}s)\n")
                return False
            f.write(f"(rc={r.returncode})\n")
        return r.returncode == 0

    def create_argv(self, vm: str) -> list[str]:
        c = self.cfg
        argv = ["create", vm]
        if c.get("target"):
            argv.append(c["target"])
        for flag, key in (
            ("--vcpus", "vcpus"),
            ("--mem", "mem"),
            ("--mdt-disks", "mdt_disks"),
            ("--ost-disks", "ost_disks"),
            ("--disk-size", "disk_size"),
            ("--root-size", "root_size"),
            ("--disk-cache", "disk_cache"),
            ("--kernel", "kernel"),
        ):
            if c.get(key) is not None:
                argv += [flag, str(c[key])]
        if c.get("no_ksm"):
            argv.append("--no-ksm")
        argv += list(c.get("create_opts") or [])
        argv += ["--wait", str(c.get("create_wait", 1800))]
        return argv

    def deploy_argv(self, vm: str) -> list[str]:
        c = self.cfg
        argv = ["deploy-lustre", vm, "--lustre-tree", c["lustre_tree"]]
        if c.get("zfs"):
            argv.append("--zfs")
        return argv + list(c.get("deploy_opts") or [])

    def create(self, vm: str) -> bool:
        return self._ltvm(
            vm, self.create_argv(vm), self.cfg.get("create_wait", 1800) + 900
        )

    def deploy(self, vm: str) -> bool:
        return self._ltvm(vm, self.deploy_argv(vm), 3600)

    def destroy(self, vm: str) -> bool:
        return self._ltvm(vm, ["destroy", vm], 300)

    def exists(self, vm: str) -> bool:
        try:
            VMInfo.load(vm)
        except VMNotFound:
            return False
        return True

    def owned(self, vm: str) -> bool | None:
        """Whether *vm* is this queue's (None: there is no such VM).
        create on a name that exists converges on that VM, so a VM is
        deployed to and destroyed only when its owner is the queue."""
        try:
            return VMInfo.load(vm).owner_id == self.owner
        except VMNotFound:
            return None

    def shape(self, vm: str) -> tuple[int, int, float | None]:
        """(vCPUs, MB, when QEMU started) for the VM just made.  create
        waits for host memory before it starts QEMU, and that wait costs
        no VM time."""
        try:
            info = VMInfo.load(vm)
        except VMNotFound:
            return (
                int(self.cfg.get("vcpus") or 2),
                int(self.cfg.get("mem") or 2048),
                None,
            )
        return info.vcpus, info.mem, float(info.last_boot) or None

    # The guest, through suite_run.
    @staticmethod
    def _t(vm: str) -> SuiteTarget:
        return SuiteTarget(vm, "vm", vm, [vm])

    def start(self, vm: str, job: dict[str, Any], run_id: str) -> None:
        # auster unsets ONLY, EXCEPT, START_AT and STOP_AT from the
        # environment, so they go as its options.
        env, sel = suite_run.split_selection(list(job.get("env") or []))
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
                slow=bool(self.cfg.get("slow")),
            )
        except SystemExit as e:
            raise RuntimeError(f"could not start {run_id} on {vm}") from e

    def wait(self, vm: str, run_id: str, seconds: int) -> None:
        suite_run.wait_for(self._t(vm), run_id, seconds)

    def status(self, vm: str, run_id: str) -> RunStatus | None:
        found = suite_run.query(self._t(vm), run_id)
        return found[0] if found else None

    def collect(self, vm: str, run_id: str, dest: Path) -> bool:
        try:
            suite_run.collect(
                self._t(vm), run_id, dest, bool(self.cfg.get("debug_logs"))
            )
        except (SystemExit, OSError, Unreachable, subprocess.SubprocessError):
            return False
        return True

    def save_crash(self, vm: str, dest: Path) -> None:
        """The newest vmcore-dmesg's tail, and /var/crash itself, before
        the VM is destroyed with them."""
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
        """The last 256 KiB of the VM's serial console."""
        dest.mkdir(parents=True, exist_ok=True)
        try:
            path = VMInfo.load(vm).log_path
            with open(path, "rb") as f:
                f.seek(max(0, path.stat().st_size - (256 << 10)))
                (dest / "console-tail.log").write_bytes(f.read())
        except (OSError, VMNotFound):
            pass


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
        self.creating = 0
        # Set when the runner stops: workers change nothing after it, so
        # the state the runner saved last is what --resume reads.
        self.stopping = False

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

    # -- jobs

    def take(self, vm: str, kind: str = "single") -> dict[str, Any] | None:
        """Reserve the longest pending job of *kind* for *vm*'s worker.

        Only single-VM workers exist; a cluster worker would take the
        "cluster" jobs, with an Ops that makes and deploys a cluster.
        """
        with self.lock:
            pending = [
                j
                for j in self.jobs()
                if j["state"] == "pending" and j.get("kind", "single") == kind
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

    def vm_record(self, vm: str, idx: int) -> dict[str, Any]:
        with self.lock:
            rec: dict[str, Any] = {
                "name": vm,
                "index": idx,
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

    def live_record(self, vm: str) -> dict[str, Any] | None:
        for rec in reversed(self.state["vms"]):
            if rec["name"] == vm and rec["destroyed"] is None:
                r: dict[str, Any] = rec
                return r
        return None

    def bring_up(self, vm: str, idx: int) -> bool:
        rec = self.vm_record(vm, idx)
        self.log(f"{vm}: creating")
        ok = self.ops.create(vm)
        if ok and self.ops.owned(vm) is False:
            # create found a VM of that name, someone else's, and
            # converged on it.  Leave it alone.
            with self.lock:
                rec["destroyed"] = now()
                rec["result"] = "not ours"
                self.save()
            raise NotOurs(vm)
        if ok:
            vcpus, mem, booted = self.ops.shape(vm)
            with self.lock:
                rec["vcpus"], rec["mem"] = vcpus, mem
                rec["booted"] = booted or now()
                self.save()
            self.log(f"{vm}: deploying")
            ok = self.ops.deploy(vm)
        if not ok:
            with self.lock:
                rec["result"] = "setup failed"
            self.log(
                f"{vm}: create or deploy failed; see "
                f"{self.qdir / 'vms' / (vm + '.log')}"
            )
            if not self.tear_down(vm):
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

    def tear_down(self, vm: str) -> bool:
        """Destroy *vm* if it is the queue's.  False when a VM is left:
        not ours, or destroy failed (its record stays live, and its
        worker stops rather than make it again), or the runner is
        stopping (--resume finds the VM)."""
        if self.stopping:
            return False
        owned = self.ops.owned(vm)
        gone = owned is None
        if owned:
            gone = self.ops.destroy(vm) or self.ops.owned(vm) is None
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
        if gone:
            self.log(f"{vm}: destroyed")
        elif owned is False:
            self.log(f"{vm}: belongs to someone else; left alone")
        else:
            self.log(f"{vm}: destroy failed; left for: ltvm destroy {vm}")
        return gone

    # -- running a job

    def dest(self, job: dict[str, Any], attempt: int) -> Path:
        name = job["id"] if attempt == 1 else f"{job['id']}.retry"
        return self.qdir / "jobs" / name

    def launch(self, vm: str, job: dict[str, Any]) -> Outcome | None:
        """Start the job's next attempt on *vm*; an Outcome when it could
        not start."""
        n = len(job["attempts"]) + 1
        run_id = f"{job['id']}.{time.strftime('%Y%m%d-%H%M%S')}"
        att: dict[str, Any] = {
            "n": n,
            "vm": vm,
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
        """Wait for the running attempt to end, collect it, and decide."""
        att = job["attempts"][-1]
        rid = att["run_id"]
        deadline = att["started"] + self.job_timeout(job)
        lost_since: float | None = None
        current = ""
        status: RunStatus | None = None
        verdict = ""
        while True:
            left = max(1, int(deadline - now()))
            try:
                self.ops.wait(vm, rid, min(WAIT_WINDOW, left))
            except Unreachable:
                pass
            try:
                status = self.ops.status(vm, rid)
            except Unreachable as e:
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
            if status.state == "done":
                verdict = "done"
                break
            if status.state == "died":
                verdict = "crash" if status.rebooted else "died"
                break
            if now() > deadline:
                verdict = "timeout"
                break
        return self.finish_attempt(vm, job, verdict, status, current)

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
        if verdict not in ("lost", "launch-failed"):
            if not self.ops.collect(vm, att["run_id"], dest):
                self.log(f"{vm}: could not collect {att['run_id']}")
        summary = (
            suite_run.summarize(dest)
            if dest.is_dir()
            else {"counts": {}, "failures": [], "unfinished": []}
        )
        if verdict == "done":
            suite_run.learn(dest, "zfs" if self.cfg.get("zfs") else None)
        ran = sum(summary["counts"].values())
        if verdict == "done" and ran == 0:
            # A suite that skips itself (lnet-selftest without lst)
            # records only its own SKIP; anything else ran nothing.
            skipped = summary.get("suites") and all(
                x.get("status") == "SKIP" for x in summary["suites"]
            )
            verdict = "skip" if skipped else "setup-fail"
        if verdict in ("crash", "lost", "died", "timeout", "vanished"):
            if verdict == "crash":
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
            )
            return Outcome("done", rebuild=False)
        rest = self.remainder(job, att, summary, current, verdict)
        with self.lock:
            job["vm"] = None
            if len(job["attempts"]) < MAX_ATTEMPTS and rest != []:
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

    def claim_vm(self) -> bool:
        """Whether a VM is worth making: only while pending jobs
        outnumber the VMs already being made for them."""
        with self.lock:
            pending = sum(
                1
                for j in self.jobs()
                if j["state"] == "pending"
                and j.get("kind", "single") == "single"
            )
            if pending <= self.creating:
                return False
            self.creating += 1
            return True

    def worker(
        self,
        idx: int,
        adopt: dict[str, Any] | None = None,
    ) -> None:
        vm = self.vm_name(idx)
        up = adopt is not None
        job = adopt
        failures = errors = 0
        while not self.stopping:
            try:
                if job is not None:
                    outcome = self.follow(vm, job)
                    job = None
                    if outcome.rebuild:
                        if not self.tear_down(vm):
                            return
                        up = False
                if not up:
                    if not self.claim_vm():
                        break
                    try:
                        up = self.bring_up(vm, idx)
                    finally:
                        with self.lock:
                            self.creating -= 1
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
                # Taken only now the VM is up, so the longest job goes to
                # the first VM ready, not to one still waiting for memory.
                job = self.take(vm)
                if job is None:
                    break
                outcome = self.launch(vm, job) or self.follow(vm, job)
                job = None
                if outcome.rebuild:
                    if not self.tear_down(vm):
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
                # The VM's state is unknown: make a fresh one.
                if up or self.live_record(vm) is not None:
                    if not self.tear_down(vm):
                        return
                up = False
                if errors >= MAX_SETUP_FAILURES:
                    self.log(f"{vm}: {errors} errors; this worker stops")
                    break
        if self.stopping:
            return
        if up or self.live_record(vm) is not None:
            self.tear_down(vm)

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
        """Run the workers until no job is left or none can run."""
        threads: list[threading.Thread] = []
        used: set[int] = set()
        for job in self.jobs():
            if job["state"] == "running" and job.get("vm"):
                idx = self.index_of(job["vm"])
                used.add(idx)
                self.log(f"{job['vm']}: following {job['id']}")
                threads.append(
                    threading.Thread(
                        target=self.worker,
                        args=(idx, job),
                        name=job["vm"],
                        daemon=True,
                    )
                )
        pending = sum(1 for j in self.jobs() if j["state"] == "pending")
        want = max(0, min(int(self.cfg["max_vms"]) - len(threads), pending))
        idx = 0
        while want > 0:
            idx += 1
            if idx in used:
                continue
            threads.append(
                threading.Thread(
                    target=self.worker,
                    args=(idx,),
                    name=self.vm_name(idx),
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


class NotOurs(RuntimeError):
    """The VM name belongs to a VM this queue did not make, or one it
    could not destroy."""


def subname(name: str) -> str:
    return suite_plan.subtest_name(name)


# -- resume --------------------------------------------------------------


def prepare_resume(q: Queue) -> None:
    """Put the state of a dead runner right: an assigned job back to
    pending; a running job followed if its VM is still the queue's and
    the run is there, or the VM does not answer (it may be in kdump, and
    following it saves the crash); else pending again (not counted as an
    attempt); and every other VM of the queue it left destroyed."""
    keep: set[str] = set()
    for job in q.jobs():
        if job["state"] == "assigned":
            job["state"], job["vm"] = "pending", None
        elif job["state"] == "running":
            vm = job.get("vm")
            att = job["attempts"][-1] if job["attempts"] else None
            alive = False
            if vm and att and q.ops.owned(vm):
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
            if q.ops.owned(rec["name"]):
                q.log(f"{rec['name']}: left by the last runner; destroying")
                q.tear_down(rec["name"])
            elif q.ops.exists(rec["name"]):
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
    for att in job["attempts"]:
        dest = qdir / att["dest"]
        if not dest.is_dir():
            continue
        for p in suite_run._results_files(dest):
            for s in suite_run.parse_results(p.read_text(errors="replace")):
                for t in s["subtests"]:
                    name = subname(t["name"])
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
    busy = 0.0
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
        for r in res.values():
            st = r.get("status")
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
                wall += att["ended"] - att["started"]
        busy += wall
        jobs_out.append(
            {
                "id": job["id"],
                "suite": job["suite"],
                "result": label,
                "state": job["state"],
                "est_s": job["est"],
                "wall_s": round(wall),
                "attempts": [
                    {
                        "vm": a["vm"],
                        "verdict": a["verdict"],
                        "wall_s": (
                            round(a["ended"] - a["started"])
                            if a.get("ended")
                            else None
                        ),
                        "dir": a["dest"],
                    }
                    for a in job["attempts"]
                ],
            }
        )
    t_end = state.get("finished") or now()
    vm_s = setup_s = vcpu_s = mb_s = wait_s = 0.0
    for rec in state["vms"]:
        end = rec["destroyed"] or t_end
        # A VM costs from QEMU's start; before it, create waited for
        # host memory, or failed.
        born = rec.get("booted") or (rec["up"] and rec["created"])
        if not born:
            continue
        wait_s += max(0.0, born - rec["created"])
        life = max(0.0, end - born)
        vm_s += life
        setup_s += max(0.0, (rec["up"] or end) - born)
        vcpu_s += life * float(
            rec["vcpus"] or state["config"].get("vcpus") or 2
        )
        mb_s += life * float(rec["mem"] or state["config"].get("mem") or 2048)
    cost = {
        "vms_made": len(state["vms"]),
        "vm_hours": round(vm_s / 3600, 3),
        "vcpu_hours": round(vcpu_s / 3600, 3),
        "gb_hours": round(mb_s / 1024 / 3600, 3),
        "busy_hours": round(busy / 3600, 3),
        "setup_hours": round(setup_s / 3600, 3),
        "idle_hours": round(max(0.0, vm_s - busy - setup_s) / 3600, 3),
        "busy_share": round(busy / vm_s, 3) if vm_s else None,
        "memory_wait_hours": round(wait_s / 3600, 3),
    }
    started = state.get("started")
    return {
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
    print(f"  {'job':<32} {'result':<12} {'est':>7} {'wall':>7}  VMs")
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
    share = (
        f"{c['busy_share'] * 100:.0f}%" if c["busy_share"] is not None else "-"
    )
    print(
        f"  VM time {c['vm_hours']:.2f} h over {c['vms_made']} VMs: "
        f"{c['vcpu_hours']:.2f} vCPU-h, {c['gb_hours']:.2f} GB-h; "
        f"busy {share} (create+deploy {c['setup_hours']:.2f} h, "
        f"idle {c['idle_hours']:.2f} h)"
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
    if args.chunk_minutes <= 0:
        die("--chunk-minutes must be more than 0")
    return {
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
    }


def selections_from_args(
    args: argparse.Namespace,
) -> tuple[list[suite_plan.SuiteSpec], dict[str, list[suite_plan.Selection]]]:
    """The suites to queue and what to run of each.

    --subtests and --except-subtests apply to suites on the command line
    and refuse a suite that is not queued or a subtest it lacks.  A
    --subtests-file covers many suites: entries for suites not queued are
    ignored, unknown subtests dropped, and with no suites given every
    suite in the file with a non-empty list is queued.
    """
    sel: dict[str, suite_plan.Selection] = {}
    from_file: dict[str, suite_plan.Selection] = {}
    if args.subtests_file:
        from_file = suite_plan.load_selection_file(
            Path(os.path.expanduser(args.subtests_file)),
            args.subtests_key,
            args.subtests_except,
        )
    elif args.subtests_key or args.subtests_except:
        raise suite_plan.PlanError(
            "--subtests-key and --subtests-except go with --subtests-file"
        )
    specs = [suite_plan.parse_spec(x) for x in args.suites or []]
    if not specs:
        if not from_file:
            raise suite_plan.PlanError(
                "give the suites to run, a --subtests-file, or --resume DIR"
            )
        specs = [
            suite_plan.SuiteSpec(name)
            for name, v in from_file.items()
            if v.only or (v.only is None and args.subtests_except)
        ]
    queued = {x.suite for x in specs}
    for name, v in from_file.items():
        if name in queued:
            sel[name] = v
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
    out: dict[str, list[suite_plan.Selection]] = {
        n: [v] for n, v in sel.items()
    }
    for name in queued:
        if name in only or name in exclude:
            # Strict, apart from the file's: a typo here is refused.
            out.setdefault(name, []).append(
                suite_plan.Selection(only.get(name), exclude.get(name, []))
            )
    return specs, out


def print_plan(jobs: list[dict[str, Any]], max_vms: int) -> None:
    for j in suite_plan.deal_order(jobs):
        tests = j["tests"]
        span = (
            f"{len(tests)} subtests {tests[0]}..{tests[-1]}"
            if tests
            else "whole suite"
        )
        src = " ".join(f"{k}={v}" for k, v in sorted(j["sources"].items()))
        print(f"  {j['id']:<32} est {_fmt(j['est']):>7}  {span}  [{src}]")
    total = sum(j["est"] for j in jobs)
    vms = min(max_vms, len(jobs))
    print(
        f"{len(jobs)} jobs, {_fmt(total)} by estimate; about "
        f"{_fmt(total / vms if vms else 0)} on {vms} VMs"
    )


def cmd_suite_queue(args: argparse.Namespace) -> int:
    use_json = args.json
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
        held = _lock(qdir)
        q = Queue(qdir, saved, Ops(saved["config"], qdir), use_json)
        q.log(f"resuming {qdir}")
        prepare_resume(q)
        return _run(q, held)

    if not args.lustre_tree:
        die("--lustre-tree is required")
    cfg = config_from_args(args)
    try:
        specs, selections = selections_from_args(args)
        jobs = suite_plan.plan(
            specs,
            Path(cfg["lustre_tree"]),
            cfg["chunk_minutes"] * 60,
            fstype="zfs" if cfg["zfs"] else "ldiskfs",
            selections=selections,
            ci=None if args.no_ci else suite_plan.ci_means,
        )
    except suite_plan.PlanError as e:
        die(str(e))
    if not jobs:
        die("the selections leave no subtest to run")
    if args.dry_run:
        if use_json:
            print(json.dumps({"config": cfg, "jobs": jobs}, indent=2))
        else:
            print_plan(jobs, cfg["max_vms"])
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
    taken = [
        q.vm_name(i)
        for i in range(1, cfg["max_vms"] + 1)
        if ops.exists(q.vm_name(i))
    ]
    if taken:
        die(
            f"VM {taken[0]} exists already; give another --prefix, or "
            f"destroy it (ltvm destroy {' '.join(taken)})"
        )
    held = _lock(qdir)
    q.save()
    if not use_json:
        print_plan(jobs, cfg["max_vms"])
    q.log(f"queue in {qdir}")
    return _run(q, held)


def _run(q: Queue, held: Any) -> int:
    try:
        q.run()
    except KeyboardInterrupt:
        q.stop()
        live = [r["name"] for r in q.state["vms"] if r["destroyed"] is None]
        print(
            f"\nstopped.  Runs in the guests go on; continue with: "
            f"ltvm suite queue --resume {q.qdir}"
            + (
                f"\n  or give up: ltvm destroy {' '.join(live)}" if live else ""
            ),
            file=sys.stderr,
        )
        return EXIT_ERROR
    finally:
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
    fstype = args.fs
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
