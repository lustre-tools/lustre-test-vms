"""An attempt at a suite queue's job: its start on a machine, and the wait
for the guest's run to end.  queue_collect has what follows.
"""

from __future__ import annotations

import shutil
import time
from typing import Any

from . import queue_base, suite_run, suite_watch, vm_claim
from .queue_base import (
    RETRY_PAUSE,
    WAIT_WINDOW,
    Outcome,
    _fmt,
    fills_targets,
    job_shape,
    paused_seconds,
    run_order,
)
from .queue_collect import Collector
from .queue_job import Job
from .queue_mounts import Mounts, RestoreLost, run_key
from .queue_state import QueueState
from .suite_run import RunStatus, Unreachable

# How long a node may not answer before its job is lost.  A crash,
# dumped and rebooted, is back well inside it.
LOST_SECONDS = 600
TERMINAL_RECOVERY_SECONDS = 60


class Attempts:
    """Starts and follows the runs, each in its machine's worker."""

    def __init__(
        self, q: QueueState, mounts: Mounts, collector: Collector
    ) -> None:
        self.q = q
        self.mounts = mounts
        self.collector = collector
        self.lost_seconds = LOST_SECONDS

    def launch(self, vm: str, job: Job) -> Outcome | None:
        """Start the job's next attempt on *vm*; an Outcome when it could
        not start."""
        with self.q.lock:
            if job.state in ("done", "failed"):
                self.q.log(f"{vm}: {job.id} is already {job.state}")
                return Outcome(job.state, rebuild=False)
        n = len(job.attempts) + 1
        run_id = f"{job.id}.{time.strftime('%Y%m%d-%H%M%S')}"
        shape = job_shape(job)
        timewarp = self.q.ops.timewarp_for(shape)
        # An attempt a dead runner or failed worker dropped may have
        # left results here.
        shutil.rmtree(self.collector.dest(job, n), ignore_errors=True)
        if timewarp:
            run_id += suite_run.TIMEWARP_RUN_SUFFIX
        att: dict[str, Any] = {
            "n": n,
            "vm": vm,
            "shape": shape,
            **({"timewarp_requested": True} if timewarp else {}),
            "run_id": run_id,
            "only": job.only,
            "started": queue_base.now(),
            "ended": None,
            "verdict": None,
            **(
                {}
                if timewarp
                else {
                    "dest": str(
                        self.collector.dest(job, n).relative_to(self.q.qdir)
                    )
                }
            ),
        }
        # Before the attempt counts as running, so the memory watcher
        # leaves a restore or a snapshot alone.
        try:
            start = (
                None
                if fills_targets(job)
                else self.mounts.snapshot_start(vm, job, att)
            )
        except RestoreLost as e:
            return self.mounts.restore_lost(vm, job, str(e))
        with self.q.lock:
            if self.q.stopping and timewarp:
                return Outcome("stopped", rebuild=False)
            job.attempts.append(att)
            job.state = "running"
            job.vm = vm
            self.q.save()
        with self.q.lock:
            rec = self.q.live_record(vm)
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
                if self.q.disk is not None:
                    rec.update(
                        self.q.disk.forecast_fields(
                            vm,
                            job_shape(job),
                            [job.suite],
                            kind=self.q.disk.job_kind(rec),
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
            att["console"] = self.q.ops.mark_console(vm)
            self.q.save()
        est = _fmt(job.est)
        again = {
            "mounted": ", on the mounted Lustre",
            "restore": ", from its restored snapshot",
            "snapshot": ", on the mount its snapshot holds",
            "fork": ", from a mounted fork template",
            "base": ", mounting on a fork of the base template",
        }.get(att["start"]["from"], "")
        self.q.log(f"{vm}: start {job.id} (est {est}, attempt {n}{again})")
        if rec is not None and self.q.disk is not None:
            self.q.disk.sample_job(rec, att)
        try:
            if rec is not None and "fork_mount" in rec:
                self.q.ops.start(
                    vm, job, run_id, reuse=reuse, fork_mount=rec["fork_mount"]
                )
            else:
                self.q.ops.start(vm, job, run_id, reuse=reuse)
        except (Unreachable, RuntimeError, OSError) as e:
            self.q.log(f"{vm}: {job.id} did not start: {e}")
            return self.collector.finish_attempt(
                vm, job, "launch-failed", None, None
            )
        return None

    def follow(self, vm: str, job: Job) -> Outcome:
        """Wait for the running attempt to end, collect it, and decide.
        Time the watcher holds the machine paused counts toward neither
        the job's limit nor the wait for a node that does not answer."""
        att = job.attempts[-1]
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
            if self.q.evicted(vm):
                verdict = "evicted"
                break
            if self.q.paused(vm):
                run.lost_since = None
                self.q.sleep(1)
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
            left = max(1, int(run.deadline() - queue_base.now()))
            try:
                progress = self.q.ops.wait(vm, rid, min(WAIT_WINDOW, left))
            except Unreachable as e:
                progress = e.stdout
            run.remember_progress(progress or "")
            if self.q.evicted(vm) or self.q.paused(vm):
                continue
            try:
                status = run.status = self.q.ops.status(vm, rid)
            except Unreachable as e:
                run.needs_stop = att.get("clock_stop_requested", False)
                if self.q.evicted(vm) or self.q.paused(vm):
                    continue
                run.lost_since = run.lost_since or queue_base.now()
                if queue_base.now() - run.lost_since > self.lost_seconds:
                    self.q.log(f"{vm}: lost ({e})")
                    verdict = "lost"
                    break
                self.q.sleep(RETRY_PAUSE)
                continue
            run.lost_since = None
            run.remember_reboot(status)
            run.remember_ack(status)
            if status is None:
                if att.get("clock_stop_requested"):
                    self.q.drop_attempt(job)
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
            if ended := run.watched(status):
                verdict = ended
                break
            if run.over_limit():
                verdict = "timeout"
                break
        with self.q.lock:
            # The watcher leaves an attempt that is ending alone: its
            # results are about to be collected.
            if verdict != "evicted" and self.q.evicted(vm):
                verdict = "evicted"
            att["ending"] = True
        return self.collector.finish_attempt(
            vm, job, verdict, run.status, run.current
        )

    def job_timeout(self, job: Job) -> float:
        """The limit on one attempt: --job-timeout, else four times the
        estimate and at least an hour more than it, or than the DURATION
        its environment sets (recovery-*-scale)."""
        if self.q.cfg.get("job_timeout"):
            return float(self.q.cfg["job_timeout"]) * 60
        est = float(job.est)
        env = dict(e.split("=", 1) for e in job.env or [] if "=" in e)
        duration = env.get("DURATION", "")
        asked = float(duration) if duration.isdigit() else 0.0
        return max(4 * est, max(est, asked) + 3600)


class FollowedRun:
    """What Attempts.follow knows of the attempt it watches, and the steps
    that change it.  Only the thread in follow uses it; what the watcher
    threads and a later --resume read is in the attempt's record,
    written under the queue's lock.

    A step that can end the wait returns the attempt's verdict, or ""
    for follow to look again."""

    def __init__(self, attempts: Attempts, vm: str, job: Job) -> None:
        self.attempts = attempts
        self.q = q = attempts.q
        self.vm = vm
        self.job = job
        self.att: dict[str, Any] = job.attempts[-1]
        self.rid: str = self.att["run_id"]
        # A memory restore can undo even an acknowledged stop.
        self.needs_stop: bool = self.att.get("clock_stop_requested", False)
        self.stop_attempted = False
        self.limit = attempts.job_timeout(job)
        self.order = {
            t: i
            for i, t in enumerate(
                run_order(q.cfg, job, self.att.get("only") or job.tests) or []
            )
        }
        # When the node stopped answering; None while it does.
        self.lost_since: float | None = None
        self.status: RunStatus | None = None
        # The furthest subtest seen starting, and its place in the order.
        self.current: str | None = None
        self.furthest = -1
        marks: dict[str, dict[str, Any]] = self.att.get("console") or {}
        self.watch = suite_watch.Watch(
            list(marks),
            job.suite,
            env=job.env or (),
            marks=marks,
            minutes=q.cfg.get("hang_minutes"),
            clock=queue_base.now,
        )
        # Set when a timewarp run is first seen done.
        self.terminal_deadline: float | None = None

    def remember_progress(self, progress: str) -> None:
        for line in reversed(progress.splitlines()):
            marker = suite_run.CURRENT_TEST.match(line)
            if marker and marker[1] == self.job.suite:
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
            q.log(f"{vm}: {', '.join(status.rebooted)} rebooted under {job.id}")
        if status.crashed_off and "crashed_off" not in att:
            with q.lock:
                att["crashed_off"] = list(status.crashed_off)
            q.log(
                f"{vm}: {job.id} crashed "
                f"{', '.join(status.crashed_off)} instead of cutting its "
                f"power: no host power service in reach"
            )

    def deadline(self) -> float:
        """When the job is over its limit, by the time paused so far."""
        paused = paused_seconds(self.att, queue_base.now())
        return float(self.att["started"] + self.limit + paused)

    def over_limit(self) -> bool:
        return queue_base.now() > self.deadline()

    def watched(self, status: RunStatus) -> str:
        """The verdict on a run that goes on with a node of its cluster
        crashed, or in a subtest that has gone on for too long; else ""."""
        why = self.watch.look(
            status.current,
            status.test_started,
            paused_seconds(self.att, queue_base.now()),
        )
        if self.watch.panicked:
            down = sorted(self.watch.panicked)
            with self.q.lock:
                self.att["rebooted"] = down
            self.q.log(
                f"{self.vm}: {', '.join(down)} crashed under {self.job.id}"
            )
            return "crash"
        if not why:
            return ""
        with self.q.lock:
            self.att["hung"] = why
        self.q.log(f"{self.vm}: {self.job.id} hung: {why}")
        return "timeout"

    def verification_expired(self) -> bool:
        """Is the time up to have a timewarp run's end, or its stopped
        clock, confirmed?  Then the record says it was not."""
        deadline = (
            self.terminal_deadline
            if self.terminal_deadline is not None
            else self.deadline()
        )
        if queue_base.now() <= deadline:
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
        self.lost_since = self.lost_since or queue_base.now()
        if self.verification_expired():
            return "verification-failed"
        if queue_base.now() - self.lost_since > self.attempts.lost_seconds:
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
            self.terminal_deadline = (
                queue_base.now() + TERMINAL_RECOVERY_SECONDS
            )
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
                    return self.attempts.collector.finish_attempt(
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
