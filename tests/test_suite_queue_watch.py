"""suite_queue under pooled packing: pauses, evictions and their
bookkeeping, with FakeOps for ltvm and the guest and the watcher driven
by hand (no thread, no host reads)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    mem_packing,
    mem_pool,
    mem_watch,
    qemu_run,
    queue_base,
    queue_command,
    queue_ops,
    queue_summary,
    queue_watch,
    vm_power,
)
from ltvm_pkg import suite_queue as sq
from ltvm_pkg.mem_watch import Action, Reading
from ltvm_pkg.queue_job import Job
from ltvm_pkg.suite_run import RunStatus
from ltvm_pkg.vm_state import VMInfo
from tests.test_suite_queue import FakeOps, _job, _pass, _queue

P = mem_packing.Packing(
    0.5, 4.0, 5.0, mode="pooled", stagger=0.0, evictions=2, pause=60.0
)


class WatchOps(FakeOps):
    """FakeOps whose guests can be paused and killed.  A script with
    "evict" has the watcher kill its machine on the first wait; one with
    "pause" has it paused there and resumed after *pause_spins* looks."""

    def __init__(self, scripts: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__(scripts)
        self.watch: queue_watch.QueueWatch | None = None
        self.paused_now: set[str] = set()

    def pause(self, name: str, shape: str = "single") -> bool:
        self._call("pause", name)
        self.paused_now.add(name)
        return True

    def resume(self, name: str, shape: str = "single") -> bool:
        self._call("resume", name)
        self.paused_now.discard(name)
        return True

    def kill(self, name: str, shape: str = "single") -> bool:
        self._call("kill", name)
        return True

    def wait(self, vm: str, run_id: str, seconds: int) -> None:
        _, s = self.runs[run_id]
        assert self.watch is not None
        if s.get("evict") and not s.get("acted"):
            s["acted"] = True
            self.watch.act(Action("kill", vm, "vm", "test"), queue_base.now())
        if s.get("pause") and not s.get("acted"):
            s["acted"] = True
            self.watch.act(Action("pause", vm, "vm", "test"), queue_base.now())

    def status(self, vm: str, run_id: str) -> RunStatus | None:
        assert vm not in self.paused_now, "status of a paused guest"
        _, s = self.runs[run_id]
        if s.get("evict"):
            return RunStatus(run_id, "running", current="")
        return super().status(vm, run_id)

    def collect(
        self,
        vm: str,
        run_id: str,
        dest: Path,
        terminal: RunStatus | None = None,
    ) -> bool:
        _, s = self.runs[run_id]
        assert not s.get("evict"), "collect from an evicted guest"
        return super().collect(vm, run_id, dest, terminal=terminal)


def _watched(
    tmp_path: Path,
    jobs: list[Job],
    ops: WatchOps,
    packing: mem_packing.Packing = P,
    **cfg: Any,
) -> sq.Queue:
    q = _queue(tmp_path, jobs, ops, **cfg)
    # The owner names the queue's directory, as the runner's does.
    ops.qdir = q.qdir
    lines = mem_watch.Lines.for_host(packing, 8192)
    q.watch = queue_watch.QueueWatch(
        q, packing, lines, read=lambda t: None, builds=lambda: []
    )
    ops.watch = q.watch
    return q


def _evict() -> dict[str, Any]:
    return {"verdict": "hang", "evict": True}


class TestEviction:
    def test_requeued_whole_and_not_the_retry(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1", "2", "3"], 60)]
        crash = {
            "verdict": "crash",
            "results": [("1", "PASS", 3)],
            "unfinished": "2",
        }
        ops = WatchOps({"sanity": [_evict(), crash, _pass(["2", "3"])]})
        q = _watched(tmp_path, jobs, ops, max_vms=1)
        q.run()
        job = jobs[0]
        assert job.state == "done"
        assert [a["verdict"] for a in job.attempts] == [
            "evicted",
            "crash",
            "done",
        ]
        # The eviction requeued every subtest; the crash, as before,
        # from the one it stopped in, and it still had its retry.
        assert job.attempts[1]["only"] == ["1", "2", "3"]
        assert job.attempts[2]["only"] == ["2", "3"]
        assert [a.get("dest") for a in job.attempts] == [
            "jobs/sanity",
            "jobs/sanity.retry",
            "jobs/.attempts/sanity/3",
        ]
        assert job.evictions == 1
        assert ("kill", "tt-q1") in ops.calls
        # The killed machine was destroyed and made again.
        assert [w for w, _ in ops.calls].count("create") == 3
        assert ("save_crash", "tt-q1") in ops.calls
        assert q.watch is not None and not q.watch.evicting
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["jobs"][0]["result"] == "pass"
        assert s["jobs"][0]["evictions"] == 1
        assert s["suites"][0]["pass"] == 3
        mw = s["memory_watch"]
        assert mw["evictions"] == 1 and mw["actions"] == {"vm_kill": 1}
        assert s["jobs"][0]["attempts"][0]["lost_s"] >= 0

    def test_an_evicted_job_is_never_failed(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        ops = WatchOps({"sanity": [_evict(), _evict(), _pass(["1"])]})
        q = _watched(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert jobs[0].state == "done"
        assert jobs[0].evictions == 2
        # At the cap (2) it is protected from further evictions.
        assert jobs[0].no_evict is True

    def test_capped_jobs_are_not_candidates(self, tmp_path: Path) -> None:
        jobs = [_job("a", ["1"], 60), _job("b", ["1"], 60)]
        q = _watched(tmp_path, jobs, WatchOps({}))
        t = queue_base.now()
        for j, vm in zip(jobs, ("tt-q1", "tt-q2")):
            j.state, j.vm = "running", vm
            j.attempts = [{"started": t - 100, "verdict": None}]
        jobs[1].no_evict = True
        assert q.watch is not None
        got = q.watch.candidates(t)
        assert [(c.name, round(c.work)) for c in got] == [("tt-q1", 100)]
        # Nor one whose results are being collected.
        jobs[0].attempts[-1]["ending"] = True
        assert q.watch.candidates(t) == []

    def test_summary_counts_the_waste(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        jobs[0].state = "done"
        jobs[0].attempts = [
            {
                "vm": "v",
                "started": 0,
                "ended": 130,
                "verdict": "evicted",
                "lost_s": 100,
                "paused_s": 30,
                "pauses": 1,
                "dest": "jobs/sanity",
            },
            {
                "vm": "v",
                "started": 200,
                "ended": 1200,
                "verdict": "done",
                "dest": "jobs/sanity.retry",
            },
        ]
        state = {"jobs": jobs, "vms": [], "config": {}, "started": 0}
        state["finished"] = 1300
        mw = queue_summary.summarize(tmp_path, state)["memory_watch"]
        assert mw["evictions"] == 1 and mw["pauses"] == 1
        assert mw["evicted_work_s"] == 100 and mw["paused_s"] == 30
        assert mw["test_s"] == 1130
        assert mw["evicted_share"] == round(100 / 1130, 4)

    def test_no_watch_no_summary(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        ops = WatchOps({"sanity": [_pass(["1"])]})
        q = _queue(tmp_path, jobs, ops)
        ops.watch = None
        q.run()
        assert (
            queue_summary.summarize(tmp_path, q.state)["memory_watch"] is None
        )


class TestPause:
    def test_a_paused_job_resumes_and_finishes(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1", "2"], 60)]
        script = {**_pass(["1", "2"]), "pause": True}
        ops = WatchOps({"sanity": [script]})
        q = _watched(tmp_path, jobs, ops, max_vms=1)
        spins = []

        def sleep(s: float) -> None:
            spins.append(s)
            if len(spins) == 3:
                assert q.watch is not None
                time.sleep(0.05)
                q.watch.act(
                    Action("resume", "tt-q1", "vm", "test"), queue_base.now()
                )

        q.sleep = sleep
        q.run()
        att = jobs[0].attempts[0]
        assert att["verdict"] == "done"
        assert att["pauses"] == 1
        assert att["paused_s"] >= 0.05
        assert "paused_at" not in att
        assert [c for c in ops.calls if c[0] in ("pause", "resume")] == [
            ("pause", "tt-q1"),
            ("resume", "tt-q1"),
        ]
        mw = queue_summary.summarize(tmp_path, q.state)["memory_watch"]
        assert mw["pauses"] == 1 and mw["evictions"] == 0

    def test_paused_time_extends_the_limit(self) -> None:
        att = {"started": 100.0, "paused_s": 20.0, "paused_at": 150.0}
        assert queue_base.paused_seconds(att, 160.0) == 30.0
        assert queue_base.paused_seconds({"started": 1}, 5.0) == 0.0

    def test_release_all_resumes(self, tmp_path: Path) -> None:
        jobs = [_job("a", ["1"], 60)]
        ops = WatchOps({})
        q = _watched(tmp_path, jobs, ops)
        jobs[0].state, jobs[0].vm = "running", "tt-q1"
        jobs[0].attempts = [{"started": queue_base.now(), "verdict": None}]
        assert q.watch is not None
        q.watch.act(Action("pause", "tt-q1", "vm", "t"), queue_base.now())
        assert jobs[0].attempts[0]["paused_at"]
        q.watch.release_all()
        assert ("resume", "tt-q1") in ops.calls
        assert "paused_at" not in jobs[0].attempts[0]

    def test_resume_unpauses_what_a_dead_runner_left(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("a", ["1"], 60)]
        ops = WatchOps({"a": [_pass(["1"])]})
        q = _watched(tmp_path, jobs, ops)
        ops.vms.add("tt-q1")
        q.state["vms"].append(
            {
                "name": "tt-q1",
                "index": 1,
                "shape": "single",
                "created": 1,
                "up": 2,
                "destroyed": None,
                "result": "up",
            }
        )
        ops.start("tt-q1", jobs[0], "a.r1")
        jobs[0].state, jobs[0].vm = "running", "tt-q1"
        jobs[0].attempts = [
            {
                "n": 1,
                "vm": "tt-q1",
                "run_id": "a.r1",
                "started": 1,
                "paused_at": 5.0,
                "verdict": None,
                "dest": "jobs/a",
            }
        ]
        queue_command.prepare_resume(q)
        assert ("resume", "tt-q1") in ops.calls
        assert "paused_at" not in jobs[0].attempts[0]


class TestGate:
    def test_creates_wait_while_the_host_is_short(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        ops = WatchOps({"sanity": [_pass(["1"])]})
        q = _watched(tmp_path, jobs, ops, max_vms=1)
        assert q.watch is not None
        answers = [False, False, True]
        q.watch.admitting = lambda: answers.pop(0)  # type: ignore[method-assign]
        q.watch.changed.wait = lambda t=None: False  # type: ignore[method-assign]
        q.run()
        assert answers == []
        assert jobs[0].state == "done"
        log = (tmp_path / queue_base.LOG).read_text()
        assert "waiting, host memory" in log

    def test_creates_are_staggered(self, tmp_path: Path) -> None:
        jobs = [_job("a", ["1"], 60), _job("b", ["1"], 60)]
        ops = WatchOps({"a": [_pass(["1"])], "b": [_pass(["1"])]})
        # Else the first machine may run both jobs before the second starts.
        ops.overlap = {"single": 2}
        packing = mem_packing.Packing(0.5, 4.0, 5.0, mode="pooled", stagger=0.2)
        q = _watched(tmp_path, jobs, ops, packing=packing, max_vms=2)
        # Each gate's release time, read under the gate's lock: when
        # ops.create is called is up to the scheduler.
        released: list[float] = []
        lock = q.machines.stagger

        class Recording:
            def __enter__(self) -> None:
                lock.acquire()

            def __exit__(self, *exc: object) -> None:
                released.append(q.machines.next_create - packing.stagger)
                lock.release()

        q.machines.stagger = Recording()  # type: ignore[assignment]
        q.run()
        assert len(released) == 2
        assert released[1] - released[0] >= 0.199

    @pytest.mark.parametrize("scheduled", [False, True])
    def test_a_fork_is_not_staggered(
        self, tmp_path: Path, scheduled: bool
    ) -> None:
        packing = mem_packing.Packing(
            0.5, 4.0, 5.0, mode="pooled", stagger=100.0
        )
        q = _watched(tmp_path, [], WatchOps({}), packing=packing)
        q.forks.scheduling = scheduled
        t = queue_base.now()
        q.machines.gate("tt-1", "single")
        assert q.machines.next_create - t == pytest.approx(100, abs=5)
        turn = q.machines.next_create
        q.machines.gate("tt-2", "single", [512])
        assert queue_base.now() - t < 5
        assert q.machines.next_create == turn

    @pytest.mark.parametrize("scheduled", [False, True])
    def test_a_fork_waits_while_the_host_is_short(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        scheduled: bool,
    ) -> None:
        q = _watched(tmp_path, [], WatchOps({}))
        q.forks.scheduling = scheduled
        assert q.watch is not None
        answers = iter([False, False, True])
        monkeypatch.setattr(q.watch, "admitting", lambda: next(answers))
        monkeypatch.setattr(mem_watch, "POLL_S", 0.01)
        q.machines.gate("tt-1", "single", [512])
        assert next(answers, None) is None

    def test_a_build_killed_in_setup_is_not_a_failure(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        ops = WatchOps({"sanity": [_pass(["1"])]})
        q = _watched(tmp_path, jobs, ops, max_vms=1)
        deploys = []

        def deploy(vm: str, shape: str = "single") -> bool:
            deploys.append(vm)
            if len(deploys) <= 2:
                assert q.watch is not None
                q.watch.build_kills.append(queue_base.now())
                return False
            return True

        ops.deploy = deploy  # type: ignore[method-assign]
        q.run()
        # Two failed setups would stop the worker; these were the
        # watcher's doing.
        assert jobs[0].state == "done"
        assert len(deploys) == 3


def test_stagger_grants_ready_creates_in_dispatch_order(tmp_path: Path) -> None:
    jobs = [_job("early", ["1"], 120), _job("late", ["1"], 60)]
    q = _queue(tmp_path, jobs, FakeOps({}), fork=True, resource_target=85)
    q.scheduler.allocations = {"tt-1": (jobs[0], 1.0), "tt-2": (jobs[1], 2.0)}
    q.machines.next_create = queue_base.now() + 10
    waiting = {name: threading.Event() for name in q.scheduler.allocations}
    finished = []

    def hold(name: str, reason: str):
        waiting[name].set()
        return q_held(name, reason)

    q_held = q.machines.held
    q.machines.held = hold  # type: ignore[method-assign]

    def start(name: str) -> None:
        q.machines.stagger_scheduled_create(name, 0.05)
        finished.append(name)

    late = threading.Thread(target=start, args=("tt-2",), daemon=True)
    early = threading.Thread(target=start, args=("tt-1",), daemon=True)
    late.start()
    assert waiting["tt-2"].wait(2)
    early.start()
    assert waiting["tt-1"].wait(2)
    with q.machines.stagger:
        q.machines.next_create = 0
        q.machines.stagger.notify_all()
    early.join(2)
    late.join(2)
    assert finished == ["tt-1", "tt-2"]


class TestTick:
    def test_kill_line_evicts_the_newest_job(self, tmp_path: Path) -> None:
        jobs = [_job("a", ["1"], 60), _job("b", ["1"], 60)]
        ops = WatchOps({})
        q = _watched(tmp_path, jobs, ops)
        t = queue_base.now()
        for j, vm, age in zip(jobs, ("tt-q1", "tt-q2"), (500, 20)):
            j.state, j.vm = "running", vm
            j.attempts = [{"started": t - age, "verdict": None}]
        assert q.watch is not None
        q.watch.read = lambda now: Reading(now, 100)
        q.watch.tick(t)
        assert ("kill", "tt-q2") in ops.calls
        assert q.watch.evicting == {"tt-q2"}
        ev = q.state["watch_events"]
        assert [(e["what"], e["name"]) for e in ev] == [("kill", "tt-q2")]
        log = (tmp_path / queue_base.LOG).read_text()
        assert "memory watch: ok -> kill" in log

    def test_builds_freeze_through_their_cgroup(self, tmp_path: Path) -> None:
        scope = tmp_path / "libpod-x.scope"
        scope.mkdir()
        (scope / "cgroup.freeze").write_text("0")
        q = _watched(tmp_path, [], WatchOps({}))
        assert q.watch is not None
        from ltvm_pkg.mem_pool import Tenant

        q.watch.builds = lambda: [Tenant("build x", "build", 1, 1, str(scope))]
        q.watch.read = lambda now: Reading(now, 3000)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(mem_pool, "build_age", lambda path: 42.0)
            mp.setattr(mem_pool, "build_owner", lambda path: q.ops.owner)
            q.watch.tick(queue_base.now())
        assert (scope / "cgroup.freeze").read_text() == "1"
        assert "build x" in q.watch.paused
        q.watch.release_all()
        assert (scope / "cgroup.freeze").read_text() == "0"

    @pytest.mark.parametrize("owner", [None, "claude:abc", "suite-queue:/x"])
    def test_another_sessions_build_is_never_touched(
        self, tmp_path: Path, owner: str | None
    ) -> None:
        scope = tmp_path / "libpod-y.scope"
        scope.mkdir()
        (scope / "cgroup.freeze").write_text("0")
        (scope / "cgroup.kill").write_text("0")
        q = _watched(tmp_path, [], WatchOps({}))
        assert q.watch is not None
        from ltvm_pkg.mem_pool import Tenant

        q.watch.builds = lambda: [Tenant("build y", "build", 1, 1, str(scope))]
        q.watch.read = lambda now: Reading(now, 100)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(mem_pool, "build_age", lambda path: 42.0)
            mp.setattr(mem_pool, "build_owner", lambda path: owner)
            q.watch.tick(queue_base.now())
        assert (scope / "cgroup.freeze").read_text() == "0"
        assert (scope / "cgroup.kill").read_text() == "0"
        assert not q.watch.admitting()

    def test_nothing_to_evict_holds_and_says_so(self, tmp_path: Path) -> None:
        """Short of memory with only a protected job: nothing is paused
        or killed, creates are held, and the log says why."""
        jobs = [_job("a", ["1"], 60)]
        ops = WatchOps({})
        q = _watched(tmp_path, jobs, ops)
        t = queue_base.now()
        jobs[0].state, jobs[0].vm = "running", "tt-q1"
        jobs[0].attempts = [{"started": t - 100, "verdict": None}]
        jobs[0].no_evict = True
        assert q.watch is not None
        q.watch.read = lambda now: Reading(now, 100)
        for i in range(5):
            q.watch.tick(t + 3 * i)
        assert not [c for c in ops.calls if c[0] in ("pause", "kill")]
        assert not q.watch.admitting()
        log = (tmp_path / queue_base.LOG).read_text()
        assert log.count("nothing of this queue's to pause or evict") == 1
        ev = q.state["watch_events"]
        assert [(e["what"], e["kind"]) for e in ev] == [("hold", "host")]
        # Clear again, then short again: said once more.
        q.watch.read = lambda now: Reading(now, 50000)
        q.watch.tick(t + 20)
        q.watch.read = lambda now: Reading(now, 100)
        q.watch.tick(t + 40)
        log = (tmp_path / queue_base.LOG).read_text()
        assert log.count("nothing of this queue's to pause or evict") == 2


class TestWatching:
    """The file that makes the queue's guests evictable to admission."""

    def test_written_while_watching_and_removed_after(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("a", ["1"], 60), _job("b", ["1"], 60)]
        q = _watched(tmp_path, jobs, WatchOps({}))
        assert q.watch is not None
        for j, vm in zip(jobs, ("tt-q1", "tt-q2")):
            j.state, j.vm = "running", vm
            j.attempts = [{"started": queue_base.now(), "verdict": None}]
        jobs[1].no_evict = True
        q.watch.read = lambda now: Reading(now, 50000)
        q.watch.tick(queue_base.now())
        owner = q.ops.owner
        assert mem_watch.queue_dir(owner) == q.qdir
        assert mem_watch.evictable(owner, "tt-q1")
        assert not mem_watch.evictable(owner, "tt-q2")
        assert not mem_watch.evictable("claude:abc", "tt-q1")
        q.watch.stop()
        assert not (q.qdir / mem_watch.WATCH_FILE).exists()
        assert not mem_watch.evictable(owner, "tt-q1")

    def test_written_before_the_first_create(self, tmp_path: Path) -> None:
        q = _watched(tmp_path, [], WatchOps({}))
        assert q.watch is not None
        q.watch.read = lambda now: None
        q.watch.start()
        try:
            assert mem_watch.evictable(q.ops.owner, "tt-q1")
        finally:
            q.watch.stop()


def test_the_pause_clock_stops_at_the_kill(tmp_path: Path) -> None:
    jobs = [_job("a", ["1"], 60)]
    ops = WatchOps({})
    q = _watched(tmp_path, jobs, ops)
    jobs[0].state, jobs[0].vm = "running", "tt-q1"
    att: dict[str, Any] = {
        "n": 1,
        "run_id": "r1",
        "started": 1000.0,
        "verdict": None,
    }
    jobs[0].attempts = [att]
    assert q.watch is not None
    q.watch.act(Action("pause", "tt-q1", "vm", "t"), 1100.0)
    q.watch.act(Action("kill", "tt-q1", "vm", "t"), 1130.0)
    assert "tt-q1" not in q.watch.paused
    # The worker notices the dead guest a while later: neither the
    # paused time nor the work lost grows meanwhile.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(queue_base, "now", lambda: 1180.0)
        q.collector.evict_attempt("tt-q1", jobs[0], att)
    assert att["paused_s"] == 30.0
    assert att["lost_s"] == 100.0
    assert att["verdict"] == "evicted"


def test_eviction_checks_owner_and_process_identity(tmp_path, monkeypatch):
    ops = queue_ops.Ops({}, tmp_path)
    vm = VMInfo("old", "", pid=1024, owner_id=ops.owner)
    monkeypatch.setattr(ops, "_infos", lambda *a: [vm])
    sent = []
    monkeypatch.setattr(
        qemu_run, "_signal_qemu", lambda v, sig: sent.append(v) or True
    )
    monkeypatch.setattr(qemu_run, "is_running", lambda v: False)
    assert not ops.kill("old")
    monkeypatch.setattr(qemu_run, "is_running", lambda v: True)
    vm.owner_id = "somebody-else"
    assert not ops.kill("old")
    assert not sent
    vm.owner_id = ops.owner
    assert ops.kill("old")
    assert sent == [vm]


def test_pause_lost_reply_resumes_every_member(tmp_path, monkeypatch):
    from ltvm_pkg import vm_commands

    ops = queue_ops.Ops({}, tmp_path)
    nodes = [VMInfo(n, "", owner_id=ops.owner) for n in ("a", "b")]
    monkeypatch.setattr(ops, "_infos", lambda *a: nodes)
    monkeypatch.setattr(ops, "nodes", lambda *a: ["a", "b"])
    resumed = set()

    def qmp(sock, cmd, *args):
        if cmd == "stop" and sock == nodes[1].socket_path:
            raise TimeoutError("lost reply")
        if cmd == "cont":
            resumed.add(sock)

    monkeypatch.setattr(vm_commands, "qmp_execute", qmp)
    assert not ops.pause("cl", "cluster")
    assert resumed == {v.socket_path for v in nodes}


def test_a_node_the_suite_powered_off_stays_off(tmp_path, monkeypatch):
    """QMP cont would boot it before the suite's POWER_UP."""
    from ltvm_pkg import vm_commands

    ops = queue_ops.Ops({}, tmp_path)
    nodes = [VMInfo(n, "", owner_id=ops.owner) for n in ("a", "b")]
    monkeypatch.setattr(ops, "_infos", lambda *a: nodes)
    monkeypatch.setattr(ops, "nodes", lambda *a: ["a", "b"])
    monkeypatch.setattr(vm_power, "is_off", lambda vm: vm is nodes[1])
    sent = []
    monkeypatch.setattr(
        vm_commands,
        "qmp_execute",
        lambda sock, cmd, *args: sent.append((sock, cmd)),
    )
    assert ops.pause("cl", "cluster")
    assert ops.resume("cl", "cluster")
    a = nodes[0].socket_path
    assert sent == [(a, "stop"), (a, "cont")]


def test_watch_retries_failed_resume(tmp_path, monkeypatch):
    ops = WatchOps({})
    q = _watched(tmp_path, [], ops)
    watch = q.watch
    watch.paused["vm"] = 1
    results = iter([False, True])
    monkeypatch.setattr(ops, "resume", lambda *a: next(results))
    watch.release_all()
    assert "vm" in watch.paused
    watch.release_all()
    assert not watch.paused
