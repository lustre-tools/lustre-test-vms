"""The end of an attempt at a suite queue's job: its results are copied
back, judged and recorded, and the job is settled or goes on.
"""

from __future__ import annotations

import re
import shutil
import signal
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import (
    log_cuts,
    mem_packing,
    mount_state,
    queue_base,
    random_order,
    run_record,
    suite_plan,
    suite_require,
    suite_run,
    suite_shape,
)
from .queue_base import (
    MAX_ATTEMPTS,
    RETRY_PAUSE,
    Outcome,
    _fmt,
    fills_targets,
    job_setup,
    job_shape,
    paused_seconds,
    run_order,
    scripts_tree,
    sibling_exclusions,
    subname,
)
from .queue_job import Job
from .queue_mounts import Mounts, run_key
from .queue_state import QueueState
from .queue_summary import mandatory_report
from .suite_run import RunStatus, Unreachable
from .suite_shape import keeps_mounted

# The verdicts of runs that something stopped on the way.
CUT_OFF = ("crash", "timeout", "lost", "died", "vanished")


@dataclass
class RunEnd:
    """How an attempt's run ended, once its results were asked for."""

    verdict: str
    status: RunStatus | None
    # Where its results are; None when there are none.  An ordinary run's
    # may be what a failed copy left; a timewarp run's are complete.
    dest: Path | None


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


def remainder(
    qdir: Path,
    cfg: dict[str, Any],
    job: Job,
    att: dict[str, Any],
    rows: list[tuple[str, str | None]],
    current: str | None,
    verdict: str,
) -> tuple[list[str], str | None]:
    """The subtests that an attempt did not start, and the one its run
    was in.  None are left of a run that got to no subtest, or that
    ended by itself: it had its go at all of them."""
    tests = run_order(cfg, job, att.get("only") or job.tests) or []
    cut_off = verdict in CUT_OFF or (verdict == "cleanup-failed" and rows)
    if not cut_off:
        return [], None
    recorded = dict(rows)
    where = att.get("dest") or att.get("diagnostics")
    begun = log_cuts.started_in(qdir / where, job.suite) if where else []
    started = {*recorded, current, *begun}
    last = max((i for i, t in enumerate(tests) if t in started), default=-1)
    if last >= 0:
        inside, rest = tests[last], tests[last + 1 :]
    else:
        # ltvm bisect gives its job ONLY's words, a bare number or a span,
        # and not the subtests that they select.
        omitted = {*(job.except_ or []), *sibling_exclusions(job, tests)}
        seen = dict.fromkeys([*recorded, *begun, current])
        named = suite_plan.framework_only(
            [t for t in seen if t and t not in omitted], " ".join(tests)
        )
        if not named:
            return [], None
        inside, rest = named[-1], []
    # Under ONLY_REPEAT a subtest that passes starts again, and each round
    # has a row.  ONLY_MINUTES can end it earlier.
    env = dict(e.partition("=")[::2] for e in job.env or [])
    asked = "" if env.get("ONLY_MINUTES") else env.get("ONLY_REPEAT", "")
    rounds = int(asked) if asked.isdigit() else 1
    results = [status for name, status in rows if name == inside]
    if results and results[-1]:
        if results[-1] != "PASS" or len(results) >= rounds:
            return rest, None
    return rest, inside


class Collector:
    """finish_attempt() is the way in; the rest are its steps."""

    def __init__(self, q: QueueState, mounts: Mounts) -> None:
        self.q = q
        self.mounts = mounts
        self.timing = suite_plan.TimingStore()

    def finish_attempt(
        self,
        vm: str,
        job: Job,
        verdict: str,
        status: RunStatus | None,
        current: str | None,
        terminal: RunStatus | None = None,
    ) -> Outcome:
        att = job.attempts[-1]
        if self.q.evicted(vm):
            verdict = "evicted"
        if self.q.disk is not None:
            self.q.disk.finish_sample(vm, att)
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
            result_rows(dest, timewarp=requested, nested=bool(job.outer))
            if dest is not None
            else []
        )
        verdict = self.judge(vm, job, att, end, summary, rows)
        crashed = bool(att.get("rebooted"))
        if self.q.disk is not None and verdict == "done" and not crashed:
            self.q.disk.learn(job, att)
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
        stuck = crashed or verdict in ("crash", "lost", "died", "timeout")
        if self.q.cfg.get("full_results") and (stuck or summary["failures"]):
            self.q.ops.save_failure(
                vm,
                att["run_id"],
                self.diagnostics_dest(job, att, dest),
                stuck=stuck,
                rebooted=att.get("rebooted") or [],
            )
        self.save_console(vm, job, att, dest)
        self.record_end(att, verdict, end.status, summary)
        if requested and (tripped := suite_run.guard_tripped(att["timewarp"])):
            self.q.log(f"{vm}: {job.id}: {tripped}")
        took = _fmt(att["ended"] - att["started"])
        if att.get("uncollected_failure"):
            with self.q.lock:
                job.state = "failed"
                job.vm = None
                self.q.save()
            self.q.log(
                f"{vm}: {job.id} {verdict}; run {att['run_id']} "
                f"completed with rc={att['rc']} and no accepted results"
            )
            return Outcome(verdict, rebuild=True)
        if verdict == "skip":
            with self.q.lock:
                job.state = "done"
                job.vm = None
                self.q.save()
            self.q.log(f"{vm}: {job.id} skipped itself after {took}")
            self.log_mandatory(vm, job)
            return Outcome("skip", rebuild=False)
        if verdict == "done":
            return self.settle_done(vm, job, att, summary, dest, took)
        return self.go_on_or_fail(vm, job, att, verdict, rows, current, took)

    def evict_attempt(self, vm: str, job: Job, att: dict[str, Any]) -> Outcome:
        """The watcher killed the machine under the attempt: requeue
        the attempt's subtests whole.  That is no failure of theirs, and
        their results died with the guest."""
        self.save_console(
            vm, job, att, self.q.qdir / att["dest"] if "dest" in att else None
        )
        disk_eviction = bool(att.get("disk_eviction"))
        if disk_eviction and self.q.disk is not None:
            if "disk_end" not in att:
                self.q.disk.finish_sample(vm, att)
            self.q.disk.learn(job, att)
        exhausted = False
        t = queue_base.now()
        with self.q.lock:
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
            job.evictions += 1
            if disk_eviction:
                cap = (
                    self.q.disk.eviction_limit
                    if self.q.disk
                    else mem_packing.DEFAULT_EVICTIONS
                )
                job.disk_evictions += 1
                exhausted = job.disk_evictions >= cap
            else:
                cap = self.q.watch.packing.evictions if self.q.watch else 0
                if job.evictions - job.disk_evictions >= cap:
                    job.no_evict = True
            job.vm = None
            job.state = "failed" if exhausted else "pending"
            job.only = att.get("only")
            self.q.save()
        if exhausted:
            self.q.log(
                f"{vm}: {job.id} failed after reaching its disk eviction limit "
                f"({job.disk_evictions})"
            )
            return Outcome("evicted", rebuild=True)
        protect = "; not evicted again" if job.no_evict else ""
        self.q.log(
            f"{vm}: {job.id} evicted after {_fmt(att['lost_s'])} of "
            f"work; requeued whole (eviction {job.evictions}{protect})"
        )
        return Outcome("evicted", rebuild=True)

    def dest(self, job: Job, attempt: int) -> Path:
        """jobs/<job> for the first attempt, <job>.retry for the
        second, jobs/.attempts/<job>/<n> past that (an eviction does not
        use the retry, so a job may run more than twice)."""
        if attempt == 1:
            return self.q.qdir / "jobs" / str(job.id)
        name = f"{job.id}.retry"
        if attempt == 2 and all(j.id != name for j in self.q.jobs()):
            return self.q.qdir / "jobs" / name
        return self.q.qdir / "jobs" / ".attempts" / str(job.id) / str(attempt)

    def collection_dest(self, job: Job, att: dict[str, Any]) -> Path:
        base = self.dest(job, att["n"])
        if not base.exists():
            return base
        return base.with_name(f"{base.name}.collection-{uuid.uuid4().hex}")

    def stop_timed_out(self, vm: str, att: dict[str, Any]) -> None:
        """Stop the clock of a timewarp run that is over its limit, before
        its results are copied; the record says when the guest did not
        confirm it."""
        with self.q.lock:
            att["clock_stop_requested"] = True
            if not self.q.save():
                self.q.log(
                    f"{vm}: clock stop intent for {att['run_id']} was not saved"
                )
        if not suite_run.stop_clock(vm, att["run_id"]):
            with self.q.lock:
                att["cleanup_unconfirmed"] = True
                self.q.save()
            try:
                fresh = self.q.ops.status(vm, att["run_id"])
            except Unreachable:
                fresh = None
            if fresh is not None and fresh.rebooted:
                with self.q.lock:
                    att["rebooted"] = list(fresh.rebooted)
                    self.q.save()
            if fresh is not None and fresh.clock_stopped:
                with self.q.lock:
                    att.pop("cleanup_unconfirmed", None)
                    self.q.save()

    def collect_timewarp(
        self,
        vm: str,
        job: Job,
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
                    collected = self.q.ops.collect(vm, att["run_id"], candidate)
                else:
                    collected = self.q.ops.collect(
                        vm, att["run_id"], candidate, terminal=terminal
                    )
                if collected:
                    dest = candidate
                    break
                self.q.log(
                    f"{vm}: could not collect {att['run_id']} (try {attempt + 1})"
                )
                if attempt < 2 and self.q.ops.exists(vm, job_shape(job)):
                    self.q.sleep(RETRY_PAUSE)
                else:
                    break
            # Whether the copy completed: what a failed one left
            # behind (kept for a crash's sake) may be cut short.
            att["collected"] = bool(collected)
        if dest is not None:
            att["dest"] = str(dest.relative_to(self.q.qdir))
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
        job: Job,
        att: dict[str, Any],
        verdict: str,
        status: RunStatus | None,
    ) -> RunEnd:
        """Copy the results of a run without timewarp to the directory
        chosen when it started."""
        dest = self.q.qdir / att["dest"]
        if verdict not in ("lost", "launch-failed"):
            try:
                collected = self.q.ops.collect(vm, att["run_id"], dest)
            except suite_run.CollectionRejected:
                self.q.log(
                    f"{vm}: rejected {att['run_id']} results destination"
                )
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
                self.q.log(f"{vm}: could not collect {att['run_id']}")
                if verdict == "done":
                    # What a failed copy left is not the run's result.
                    shutil.rmtree(dest, ignore_errors=True)
                    verdict = "collection-failed"
        return RunEnd(verdict, status, dest)

    def take_copy(
        self,
        vm: str,
        job: Job,
        att: dict[str, Any],
        dest: Path,
        verdict: str,
        status: RunStatus | None,
    ) -> tuple[str, RunStatus | None]:
        """Record the inputs of a run whose copy came back.  A timed out
        run whose copy has its done file ended before the copy: it is
        done, with that rc."""
        rec = self.q.ops.record(
            vm, att["run_id"], dest, probe=verdict != "vanished"
        )
        if rec is not None and att.get("start"):
            rec["start"] = att["start"]
            run_record.note(dest, "start", att["start"])
        self.compare_inputs(vm, job, att, rec)
        ended, rc = collected_done(dest)
        if verdict == "timeout" and ended:
            self.q.log(
                f"{vm}: {att['run_id']} ended rc={rc} before "
                "its results were copied"
            )
            return "done", RunStatus(att["run_id"], "done", rc=rc)
        return verdict, status

    def compare_inputs(
        self,
        vm: str,
        job: Job,
        att: dict[str, Any],
        rec: dict[str, Any] | None,
    ) -> None:
        """Log how a retry's inputs differ from the job's first attempt
        that left a record."""
        if rec is None or att["n"] < 2:
            return
        for first in job.attempts[:-1]:
            if not first.get("dest"):
                continue
            old = run_record.load(self.q.qdir / first["dest"])
            if old is None:
                continue
            lines = run_record.diff(old, rec)
            what = f"{job.id} attempt {att['n']}"
            if not lines:
                self.q.log(f"{vm}: {what} had attempt {first['n']}'s inputs")
            else:
                self.q.log(
                    f"{vm}: {what} inputs differ from attempt "
                    f"{first['n']}: " + "; ".join(lines)
                )
            return

    def judge(
        self,
        vm: str,
        job: Job,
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
        tests = att.get("only") or job.tests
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
        omitted = set(job.except_ or []) | set(
            sibling_exclusions(job, att.get("only"))
        )
        if verdict == "done" and not crashed and not requested and dest:
            self.learn_times(job, dest, omitted)
        ran = sum(
            1
            for name, st in rows
            if st
            and not suite_require.is_framework(name)
            and name not in omitted
        )
        if requested and verdict == "done" and status and status.rc == 125:
            verdict = "cleanup-failed" if ran else "setup-fail"
        if verdict == "done" and dest and (dest / "reformat-error").is_file():
            verdict = "cleanup-failed"
            self.q.log(f"{vm}: {job.id} could not reformat the filled targets")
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

    def learn_times(self, job: Job, dest: Path, omitted: set[str]) -> None:
        """Keep the subtests' times for later plans, less *omitted*."""
        spec = self.q.ops.spec(job_shape(job))
        # The plan looks under the queue's backend; a shape with its
        # own has it in its tag.
        fstype = "ldiskfs" if spec.get("zfs") or spec.get("mdt_fs") else None
        if self.q.cfg.get("zfs"):
            fstype = (
                "zfs" if suite_shape.on_zfs(self.q.cfg, spec) else "ldiskfs"
            )
        suite_run.learn(
            dest,
            fstype,
            shape_tag=suite_shape.tag(spec, self.q.cfg),
            # The outer subtest took only this job's share of its time.
            skip=omitted | ({job.outer["subtest"]} if job.outer else set()),
            timewarp=False,
        )

    def save_diagnostics(
        self,
        vm: str,
        job: Job,
        att: dict[str, Any],
        verdict: str,
        dest: Path | None,
    ) -> None:
        """Keep the dump of a crash or a hang with the attempt's results,
        or on its own when it has none."""
        if att.get("rebooted") or verdict in ("crash", "timeout"):
            where = self.diagnostics_dest(job, att, dest)
            error = self.q.ops.save_crash(vm, where)
            with self.q.lock:
                if (rec := self.q.live_record(vm)) is not None:
                    rec["crash_dest"] = str(where.relative_to(self.q.qdir))
                    if error:
                        rec["crash_error"] = error
                        self.q.log(f"{vm}: crash dump not saved: {error}")
                    self.q.save()

    def diagnostics_dest(
        self, job: Job, att: dict[str, Any], dest: Path | None
    ) -> Path:
        """Where the attempt's consoles and dumps go: with its results,
        or to a directory of their own when it has none."""
        if dest is not None:
            return dest
        if "diagnostics" not in att:
            where = self.collection_dest(job, att)
            att["diagnostics"] = str(where.relative_to(self.q.qdir))
        return self.q.qdir / str(att["diagnostics"])

    def save_console(
        self, vm: str, job: Job, att: dict[str, Any], dest: Path | None
    ) -> None:
        """Keep every node's console of the attempt, however it ended."""
        self.q.ops.save_console(
            vm,
            self.diagnostics_dest(job, att, dest),
            att["run_id"],
            att.get("console"),
        )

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
        with self.q.lock:
            att["ended"] = queue_base.now()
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
            self.q.save()

    def settle_done(
        self,
        vm: str,
        job: Job,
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
            and keeps_mounted(self.q.cfg, self.q.ops.spec(job_shape(job)))
        )
        state = (
            self.mount_state_check(job, att, dest)
            if kept and dest is not None
            else None
        )
        with self.q.lock:
            job.state = "done"
            job.vm = None
            rec = self.q.live_record(vm)
            if state is not None:
                att["mount_state"] = state
            if rec is not None and kept and not (state or {}).get("changed"):
                rec["mounted"] = run_key(job)
                rec["state_base"] = (state or {}).get("base")
            self.q.save()
        if not crashed and requested:
            try:
                self.record_timewarp(job, att)
            except Exception as e:  # noqa: BLE001
                self.q.log(f"{vm}: cannot record timewarp wall time: {e!r}")
        if state and state.get("changed"):
            after = (
                "the next job restores the snapshot"
                if self.mounts.usable_snapshot(rec, job_shape(job))
                else "the next job formats"
            )
            self.q.log(
                f"{vm}: {job.id} left {mount_state.describe(state)}; "
                + after
                + (
                    f" (ltsh says {', '.join(state['suspects'])} change"
                    " settings)"
                    if state.get("suspects")
                    else ""
                )
            )
        self.q.log(
            f"{vm}: {job.id} done in {took}: "
            f"{summary['counts'].get('PASS', 0)} pass, {fails} fail, "
            f"{summary['counts'].get('SKIP', 0)} skip"
            + ("; a node rebooted, so the machine is remade" if crashed else "")
        )
        self.log_mandatory(vm, job)
        if not requested and not crashed and not fails and att["rc"] == 0:
            # Its results are in the queue's directory and its job
            # is settled, so --resume will not look for the run.
            self.q.ops.remove_run(vm, att["run_id"])
        order = summary.get("random_order")
        if order and not order["matches"]:
            self.q.log(f"{vm}: {job.id} {random_order.describe(order)}")
        # Every subtest has its result; a machine a node crashed in
        # is not reused.
        return Outcome("done", rebuild=crashed)

    def mount_state_check(
        self, job: Job, att: dict[str, Any], dest: Path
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
            base = str((dest / mount_state.START).relative_to(self.q.qdir))
        out = mount_state.check(self.q.qdir / base, dest)
        out["base"] = base
        if out.get("changed"):
            out["left_by"] = job.id
            out["suspects"] = mount_state.suspects(
                scripts_tree(self.q.cfg),
                job.suite,
                att.get("only") or job.tests,
            )
        return out

    def record_timewarp(self, j: Job, att: dict[str, Any]) -> None:
        stats = att.get("timewarp") or {}
        if (
            not att.get("collected")
            or not stats.get("enabled")
            or stats.get("overflow")
            or suite_run.guard_tripped(stats)
            or len(j.attempts) != 1
        ):
            return
        elapsed = (
            att["ended"] - att["started"] - paused_seconds(att, att["ended"])
        )
        setup = job_setup(j)
        body = sum((j.weights or {}).values())
        if not j.tests:
            body = j.est - setup
        body /= float(j.wall_factor or 1)
        if (att.get("start") or {}).get("from") == "fork":
            setup = suite_plan.KEPT_MOUNT_JOB_SECONDS
        if body < 60 or elapsed <= setup:
            return
        factor = min(4.0, max(0.05, (elapsed - setup) / body))
        shape = job_shape(j)
        self.timing.record_timewarp_rate(
            self.q.timewarp_key(j.suite, shape, self.q.planned_vcpus(shape)),
            factor,
        )

    def go_on_or_fail(
        self,
        vm: str,
        job: Job,
        att: dict[str, Any],
        verdict: str,
        rows: list[tuple[str, str | None]],
        current: str | None,
        took: str,
    ) -> Outcome:
        """The attempt is no good.  Queue the subtests its run had not
        started, or fail the job when there are none, or when too many of
        its runs crashed or hung.  What is seen to have started never
        runs again."""
        rest, interrupted = remainder(
            self.q.qdir, self.q.cfg, job, att, rows, current, verdict
        )
        # A run that died or was lost is most likely the host's doing.  A
        # guest that crashes or hangs again and again has its Lustre to
        # blame, and each time costs a machine and a dump.
        crashes = sum(
            a.get("verdict") not in ("evicted", "lost", "died")
            for a in job.attempts
        )
        # ltvm bisect: one run is one outcome, not two halves of one.
        single = job.max_attempts == 1
        go_on = bool(rest) and not single and crashes < MAX_ATTEMPTS
        with self.q.lock:
            if interrupted:
                att["interrupted"] = interrupted
            job.vm = None
            if go_on:
                job.state = "pending"
                job.only = rest
                if job.weights:
                    # It runs on a remade machine, so it mounts afresh.
                    job.setup = suite_plan.MOUNT_JOB_SECONDS
                    job.est = round(
                        sum(job.weights.get(t, 0) for t in rest)
                        + suite_plan.MOUNT_JOB_SECONDS
                    )
                note = f"going on with the {len(rest)} subtests left"
            else:
                job.state = "failed"
                note = "failed"
                if verdict == "collection-failed":
                    note += f" (rc={att['rc']}, results not collected)"
            self.q.save()
        where = f" in {interrupted}" if interrupted else ""
        self.q.log(f"{vm}: {job.id} {verdict}{where} after {took}; {note}")
        if job.state == "failed":
            self.log_mandatory(vm, job)
        return Outcome(verdict, rebuild=True)

    def log_mandatory(self, vm: str, job: Job) -> None:
        """Log the outcome of each mandatory subtest *job* ran."""
        try:
            with self.q.lock:
                rep = mandatory_report(self.q.qdir, self.q.state, job=job)
        except (OSError, ValueError) as e:
            self.q.log(f"{vm}: {job.id}: cannot judge mandatory subtests: {e}")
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
            self.q.log(
                f"{vm}: {job.id} mandatory {suite_require.describe(m)}{tail}"
            )
