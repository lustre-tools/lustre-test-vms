"""suite_queue: workers, VMs and jobs, with ltvm and the guest replaced
by a scripted FakeOps.  No VM, ssh or subprocess is touched."""

from __future__ import annotations

import argparse
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    disk_usage,
    mem_packing,
    mem_pool,
    queue_base,
    queue_command,
    queue_ops,
    queue_plan,
    queue_scheduler,
    queue_summary,
    queue_watch,
    resource_estimate,
    suite_dial,
    suite_schedule,
    suite_shape,
    suite_watch,
)
from ltvm_pkg import suite_plan as sp
from ltvm_pkg import suite_queue as sq
from ltvm_pkg.queue_job import Job
from ltvm_pkg.suite_run import RunStatus, SuiteTarget, Unreachable
from tests.results_fixture import agrees
from tests.test_suite_plan import results_yml


def _job(jid: str, tests: list[str], est: int, only: bool = True) -> Job:
    """As in the queue.json of an ltvm from before some of the keys."""
    return Job.from_dict(
        {
            "id": jid,
            "tag": jid.split(".")[0],
            "kind": "single",
            "suite": jid.split(".")[0],
            "env": [],
            "tests": tests,
            "only": list(tests) if only else None,
            "weights": {t: 10.0 for t in tests},
            "est": est,
            "sources": {"default": len(tests)},
            "state": "pending",
            "attempts": [],
        }
    )


class FakeOps(queue_ops.Ops):
    """Each run plays the next script for its job: a list of what the
    guest does, consumed attempt by attempt.  A script is a dict:
    verdict (done/crash/died/hang/lost), results (rows ran), rc."""

    def __init__(self, scripts: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__({"vcpus": 2, "mem": 3072}, Path("/nonexistent"))
        self.scripts = scripts
        self.calls: list[tuple[str, str]] = []
        self.lock = threading.Lock()
        self.vms: set[str] = set()
        self.runs: dict[str, tuple[str, dict[str, Any]]] = {}
        self.failures: list[tuple[Path, dict[str, Any]]] = []
        self.fail_create: set[str] = set()
        self.existing: set[str] = set()
        self.foreign: set[str] = set()
        self.fail_destroy: set[str] = set()
        self.unreachable: set[str] = set()
        # Nodes whose QEMU ended.
        self.gone: set[str] = set()
        self.gates: dict[str, threading.Event] = {}
        self.started = threading.Event()
        self.made: list[tuple[str, str]] = []
        self.in_create: dict[str, int] = {}
        self.most_in_create: dict[str, int] = {}
        self.create_seconds = 0.0
        self.cond = threading.Condition(self.lock)
        # A create of a shape waits until this many of it are in create.
        self.overlap: dict[str, int] = {}
        # The first hold_starts job starts wait until that many began.
        self.hold_starts = 0
        self.n_started = 0

    def _call(self, what: str, vm: str) -> None:
        with self.lock:
            self.calls.append((what, vm))

    def create(self, vm: str, shape: str = "single") -> bool:
        self._call("create", vm)
        self.made.append((vm, shape))
        with self.cond:
            self.in_create[shape] = self.in_create.get(shape, 0) + 1
            self.most_in_create[shape] = max(
                self.most_in_create.get(shape, 0), self.in_create[shape]
            )
            self.cond.notify_all()
            assert self.cond.wait_for(
                lambda: (
                    self.most_in_create[shape] >= self.overlap.get(shape, 0)
                ),
                10,
            )
        time.sleep(self.create_seconds)
        with self.lock:
            self.in_create[shape] -= 1
        gate = self.gates.get(vm)
        if gate is not None:
            assert gate.wait(10)
        if vm in self.fail_create:
            return False
        self.vms.add(vm)
        return True

    def deploy(self, vm: str, shape: str = "single") -> bool:
        self._call("deploy", vm)
        return True

    def destroy(self, vm: str, shape: str = "single") -> bool:
        self._call("destroy", vm)
        if vm in self.fail_destroy:
            return False
        self.vms.discard(vm)
        self.existing.discard(vm)
        return True

    def exists(self, vm: str, shape: str = "single") -> bool:
        return vm in self.vms or vm in self.existing or vm in self.foreign

    def owned(self, vm: str, shape: str = "single") -> bool | None:
        """self.existing: VMs a dead runner of this queue left;
        self.foreign: another owner's VMs of the queue's names."""
        if vm in self.foreign:
            return False
        if vm in self.vms or vm in self.existing:
            return True
        return None

    def resources(
        self, vm: str, shape: str = "single"
    ) -> tuple[int, int, float | None, int]:
        if self.is_cluster(shape):
            return 8, 8192, None, 4
        return 2, 3072, None, 1

    def start(
        self,
        vm: str,
        job: Job,
        run_id: str,
        reuse: bool = False,
        fork_mount: str | None = None,
    ) -> None:
        self._call(f"start {job.id}", vm)
        if reuse:
            self._call(f"reuse {job.id}", vm)
        if fork_mount is not None:
            self._call(f"fork {job.id}", vm)
        self.started.set()
        with self.cond:
            self.n_started += 1
            self.cond.notify_all()
            assert self.cond.wait_for(
                lambda: self.n_started >= self.hold_starts, 10
            )
        script = self.scripts[job.id].pop(0)
        if script.get("raise"):
            raise ValueError("a bug in the worker")
        script["only"] = job.only
        script.setdefault("suite", job.suite)
        self.runs[run_id] = (vm, script)

    def wait(self, vm: str, run_id: str, seconds: int) -> str | None:
        _, s = self.runs[run_id]
        if s["verdict"] == "lost" and "current" in s:
            raise Unreachable("ssh disconnected", stdout=s["current"] + "\n")
        return None

    def status(self, vm: str, run_id: str) -> RunStatus | None:
        if vm in self.unreachable:
            raise Unreachable(f"{vm}: no answer")
        if run_id not in self.runs:
            return None
        _, s = self.runs[run_id]
        v = s["verdict"]
        if v == "lost":
            raise Unreachable(f"{vm}: no answer")
        if v == "done":
            return RunStatus(
                run_id,
                "done",
                rc=s.get("rc", 0),
                clock_stopped=bool(
                    sq.suite_run.is_timewarp_run_id(run_id)
                    and s.get("clock_stopped", True)
                ),
            )
        if v == "crash":
            return RunStatus(run_id, "died", rebooted=[vm])
        if v == "server-crash":
            # A cluster's server crashed; the run on the client goes on.
            return RunStatus(run_id, "running", rebooted=[f"{vm}-oss1"])
        if v == "done-crash":
            return RunStatus(run_id, "done", rc=0, rebooted=[f"{vm}-oss1"])
        if v == "died":
            return RunStatus(run_id, "died")
        return RunStatus(run_id, "running", current=s.get("current", ""))

    def collect(
        self,
        vm: str,
        run_id: str,
        dest: Path,
        terminal: RunStatus | None = None,
    ) -> bool:
        """A script's collect_fails fails the copy, after a partial one
        if it also has partial; done_rc is the done file the copy
        brings back (the run ended between the last poll and it)."""
        _, s = self.runs[run_id]
        if vm in self.unreachable or (
            s.get("collect_fails") and not s.get("partial")
        ):
            return False
        (dest / "logs").mkdir(parents=True, exist_ok=True)
        if s.get("done_rc") is not None:
            (dest / "done").write_text(f"rc={s['done_rc']}\n")
        rows = s.get("results", [])
        text = results_yml(s.get("suite", "sanity"), rows, run_id)
        if s.get("suite_status"):
            text += (
                f"        duration: 1\n        status: {s['suite_status']}\n"
            )
        if s.get("unfinished"):
            text += f"        -\n            name: test_{s['unfinished']}\n"
        (dest / "logs" / "results.yml").write_text(text)
        return not s.get("collect_fails")

    def nodes_down(self, name: str) -> list[str]:
        return sorted(self.gone)

    def record(
        self, vm: str, run_id: str, dest: Path, probe: bool = True
    ) -> dict[str, Any] | None:
        _, s = self.runs[run_id]
        rec = s.get("record")
        if rec is not None:
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "inputs.json").write_text(json.dumps(rec))
        return rec

    def remove_run(self, vm: str, run_id: str) -> None:
        self._call(f"remove {run_id}", vm)

    def save_crash(self, vm: str, dest: Path) -> None:
        self._call("save_crash", vm)

    def save_failure(
        self, vm: str, run_id: str, dest: Path, **how: Any
    ) -> None:
        self._call("save_failure", vm)
        self.failures.append((dest, how))

    def save_console(self, vm: str, dest: Path, *a: Any) -> None:
        self._call("save_console", vm)


def _queue(
    tmp_path: Path,
    jobs: list[Job],
    ops: FakeOps,
    max_vms: int = 2,
    **cfg: Any,
) -> sq.Queue:
    state = {
        "version": 1,
        "config": {
            **ops.cfg,
            "prefix": "tt-q",
            "resource_target": 85,
            "max_vms": max_vms,
            **cfg,
        },
        "jobs": jobs,
        "vms": [],
        "started": queue_base.now(),
        "finished": None,
    }
    # One config, as the runner has it.
    ops.cfg = state["config"]
    q = sq.Queue(tmp_path, state, ops)
    q.disk = queue_watch.DiskWatch(q, 0)
    q.sleep = lambda s: None
    return q


def _pass(tests: list[str]) -> dict[str, Any]:
    return {"verdict": "done", "results": [(t, "PASS", 3) for t in tests]}


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))


class TestKeepMounted:
    """The next job of a suite runs on the Lustre its last one left."""

    def _run(
        self, tmp_path: Path, jobs: list[Job], **cfg: Any
    ) -> tuple[list[str], list[str]]:
        ops = FakeOps({j.id: [_pass(j.tests)] for j in jobs})
        for j in jobs:
            if j.id.endswith("fail"):
                ops.scripts[j.id] = [
                    {"verdict": "done", "results": [("1", "FAIL", 3)]}
                ]
        _queue(tmp_path, jobs, ops, max_vms=1, **cfg).run()
        starts = [w.split()[1] for w, _ in ops.calls if w.startswith("start")]
        reused = [w.split()[1] for w, _ in ops.calls if w.startswith("reuse")]
        return starts, reused

    def test_the_suites_next_job_reuses_it(self, tmp_path: Path) -> None:
        jobs = [
            _job("sanity.1of2", ["1"], 600),
            _job("sanity.2of2", ["2"], 500),
            _job("sanityn.1of1", ["1"], 550),
        ]
        starts, reused = self._run(tmp_path, jobs)
        # sanity.2of2 goes before the longer sanityn: half as long is
        # enough to keep the mount.
        assert starts == ["sanity.1of2", "sanity.2of2", "sanityn.1of1"]
        assert reused == ["sanity.2of2"]
        att = jobs[1].attempts[0]
        assert att["reuse"] is True

    def test_a_far_shorter_job_waits(self, tmp_path: Path) -> None:
        jobs = [
            _job("sanity.1of2", ["1"], 600),
            _job("sanity.2of2", ["2"], 100),
            _job("sanityn.1of1", ["1"], 550),
        ]
        starts, reused = self._run(tmp_path, jobs)
        assert starts == ["sanity.1of2", "sanityn.1of1", "sanity.2of2"]
        assert reused == []

    def test_a_filling_group_reuses_the_vm_without_keeping_either_mount(
        self, tmp_path: Path
    ) -> None:
        jobs = [
            _job("sanity.before", ["1"], 600),
            _job("sanity.fills", ["2", "3"], 500),
            _job("sanity.after", ["4"], 400),
        ]
        jobs[1].fills = {"2": ["ost"], "3": ["ost"]}
        jobs[1].reformat = True
        ops = FakeOps({j.id: [_pass(j.tests)] for j in jobs})
        queue = _queue(tmp_path, jobs, ops, max_vms=1)
        queue.run()
        assert len(ops.made) == 1
        assert not [call for call, _ in ops.calls if call.startswith("reuse")]
        assert [job.attempts[0]["start"]["from"] for job in jobs] == [
            "format"
        ] * 3

    def test_not_after_a_failure(self, tmp_path: Path) -> None:
        jobs = [
            _job("sanity.fail", ["1"], 600),
            _job("sanity.2of2", ["2"], 500),
        ]
        starts, reused = self._run(tmp_path, jobs)
        assert starts == ["sanity.fail", "sanity.2of2"]
        assert reused == []

    def test_not_with_another_environment(self, tmp_path: Path) -> None:
        jobs = [
            _job("sanity.1of2", ["1"], 600),
            _job("sanity.2of2", ["2"], 500),
        ]
        jobs[1].env = ["SHARED_KEY=true"]
        assert self._run(tmp_path, jobs)[1] == []

    def test_off(self, tmp_path: Path) -> None:
        jobs = [
            _job("sanity.1of2", ["1"], 600),
            _job("sanity.2of2", ["2"], 500),
        ]
        assert self._run(tmp_path, jobs, keep_mounted=False)[1] == []


class TestRemoveRun:
    """A passed job's run directory goes from the guest once its results
    are in; a failed one stays for whoever looks into it."""

    def test_only_passed_runs(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1"], 600), _job("sanityn", ["1"], 500)]
        ops = FakeOps(
            {
                "sanity": [_pass(["1"])],
                "sanityn": [{"verdict": "done", "results": [("1", "FAIL", 3)]}]
                * 3,
            }
        )
        _queue(tmp_path, jobs, ops, max_vms=1).run()
        removed = [w.split()[1] for w, _ in ops.calls if w.startswith("remove")]
        assert removed == [jobs[0].attempts[0]["run_id"]]
        assert jobs[0].state == "done"

    def test_the_guest_command(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        got: list[tuple[str, str]] = []
        monkeypatch.setattr(
            sq.suite_run,
            "_ssh",
            lambda node, cmd, **kw: got.append((node, cmd)),
        )
        ops = queue_ops.Ops({}, tmp_path)
        monkeypatch.setattr(
            ops, "_t", lambda vm: SuiteTarget(vm, "cluster", "c1", ["c1", "s1"])
        )
        ops.remove_run("tt-q1", "sanity.1")
        assert got == [("c1", "rm -rf /root/ltvm-suite/sanity.1")]

        def unreachable(*a: Any, **kw: Any) -> None:
            raise Unreachable("no answer")

        monkeypatch.setattr(sq.suite_run, "_ssh", unreachable)
        ops.remove_run("tt-q1", "sanity.1")


class TestFreshJobs:
    """A job SUBTEST_NEEDS isolated for a memory floor runs on a VM that
    has run no other job."""

    @staticmethod
    def _fresh(jid: str, tests: list[str], est: int) -> Job:
        j = _job(jid, tests, est)
        j.placed = j.fresh = True
        return j

    @staticmethod
    def _firsts(calls: list[tuple[str, str]]) -> dict[str, bool]:
        """Each job started: whether it was its VM's first start."""
        out, used = {}, set()
        for what, vm in calls:
            if what == "create":
                used.discard(vm)
            elif what.startswith("start "):
                out[what.split()[1]] = vm not in used
                used.add(vm)
        return out

    def test_zfs_floor_job_on_the_default_shape_gets_a_fresh_vm(
        self, tmp_path: Path
    ) -> None:
        """On ZFS the floor job is a sanity job on single, the main
        jobs' shape, with their run_key: it must not follow them on a
        VM, mount kept or not."""
        jobs = [
            _job("sanity.1of2", ["1"], 600),
            _job("sanity.2of2", ["2"], 500),
            self._fresh("sanity.3of3", ["51f", "398c"], 450),
        ]
        jobs[2].tag = "sanity"
        ops = FakeOps({j.id: [_pass(j.tests)] for j in jobs})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert all(j.state == "done" for j in jobs)
        assert self._firsts(ops.calls)["sanity.3of3"]
        assert not jobs[2].attempts[0].get("reuse")

    def test_a_vm_that_ran_a_job_leaves_fresh_ones_to_a_new_vm(
        self, tmp_path: Path
    ) -> None:
        jobs = [
            self._fresh("sanity+m3.1of1", ["51f"], 300),
            self._fresh("sanityn+m3.1of1", ["16k"], 200),
            _job("sanity.1of1", ["1"], 100),
        ]
        ops = FakeOps({j.id: [_pass(j.tests)] for j in jobs})
        q = _queue(tmp_path, jobs, ops, max_vms=2)
        q.scheduler.refresh_resources()
        q.vm_record("tt-q1", 1)
        assert q.scheduler.take_ready("tt-q1", "single") is jobs[0]
        q.release(jobs[0])
        q.live_record("tt-q1")["ran"] = True  # type: ignore[index]
        assert q.scheduler.take_ready("tt-q1", "single") is jobs[2]
        assert q.scheduler.take_ready("tt-q1", "single") is None
        q.release(jobs[2])
        q.scheduler.allocations.clear()
        q.live_record("tt-q1")["destroyed"] = queue_base.now()  # type: ignore[index]

        q.run()
        assert all(j.state == "done" for j in jobs)
        firsts = self._firsts(ops.calls)
        assert firsts["sanity+m3.1of1"] and firsts["sanityn+m3.1of1"]
        assert [w for w, _ in ops.calls].count("create") == 2


@pytest.mark.parametrize(
    "target, finish, selected",
    [
        (None, [5000, 4900, 4880, 4890], 2),
        (80.0, [5000, 4700, 4300, 4500], 1),
        (70.0, [5000, 4700, 4300, 4500], 2),
    ],
)
def test_target_prefers_first_meeting_it_and_untargeted_picks_fastest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: float | None,
    finish: list[int],
    selected: int,
) -> None:
    q = _queue(
        tmp_path,
        [],
        FakeOps({}),
        resource_target=85,
        chunk_minutes=40,
        target_minutes=target,
    )
    q.scheduler.capacity = suite_schedule.Host(32, 4, 10, {}, {})
    indices: dict[tuple[tuple[str, float], ...], int] = {}

    def cut(limits: dict[str, float]) -> list[Job]:
        i = indices.setdefault(tuple(sorted(limits.items())), len(indices))
        return [_job(str(i), ["1"], 60)]

    monkeypatch.setattr(
        queue_plan,
        "project_queue",
        lambda q, jobs: {"finish_s": finish[int(jobs[0].id)]},
    )
    chosen = queue_plan.cut_for_resources(cut, cut({}), q)
    assert int(chosen[0].id) == selected


def test_cut_shortens_the_tail_behind_an_indivisible_job(tmp_path):
    q = _queue(tmp_path, [], FakeOps({}), resource_target=85, chunk_minutes=40)
    q.scheduler.capacity = suite_schedule.Host(60000, 90, 256, {}, {})
    fixed = _job("large-scale", ["1"], 2500)
    fixed.kind = "cluster"
    coarse = _job("sanity", ["1", "2"], 2000)
    halves = [_job("sanity.1", ["1"], 1000), _job("sanity.2", ["2"], 1000)]

    def cut(limits):
        if limits == {"single": 1200.0}:
            return [fixed, *halves]
        if len(limits) == 2:
            return [
                fixed,
                *[_job(f"tiny.{i}", [str(i)], 500) for i in range(4)],
            ]
        return [fixed, coarse]

    assert queue_plan.cut_for_resources(cut, cut({}), q) == [fixed, *halves]
    assert q.cfg["chunk_by_kind"] == {"single": 20.0}


class TestWorkers:
    def test_fork_demand_uses_pss_forecast_and_respects_live_growth(
        self, tmp_path
    ):
        job = _job("sanity", ["1"], 100)
        job.fork_group = "group"
        q = _queue(tmp_path, [job], FakeOps({}), resource_target=85, mem=1792)
        q.disk = queue_watch.DiskWatch(q, 0)
        q.disk.page_reporting = True
        q.forks.ready["group"] = "digest"
        packing = mem_packing.Packing(0.5, 4, 5, mode="pooled")
        pool = mem_pool.plan(10000, 2000, [], [], [], packing, True)
        q.scheduler.capacity = suite_schedule.Host(
            8000, 4, 10, {}, {}, packing, pool, held={"tt-q1": 940}
        )

        demand = q.scheduler.scheduled_job(job).demand
        assert demand.mem == 680
        assert demand.spreads == (260.0,)

        rec = q.vm_record("tt-q1", 1)
        rec.update(fork_key="digest", fork_path=str(tmp_path / "digest"))
        assert q.scheduler.scheduled_job(job, active="tt-q1").demand.mem == 940

    def test_resource_forecast_follows_the_ready_fork_kind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        job = _job("sanity", ["1"], 100)
        job.fork_group = "group"
        q = _queue(tmp_path, [job], FakeOps({}), resource_target=85)
        q.disk = queue_watch.DiskWatch(q, 0)
        key = disk_usage.profile(q.ops.spec("single"), q.cfg)
        estimate = resource_estimate.Estimate
        for mode, cpu in (("ordinary", 0.9), ("fork", 0.3)):
            q.disk.history.record_job(
                key, "sanity", {"cpu": estimate(cpu, 0, cpu)}, kind=mode
            )
        monkeypatch.setattr(
            suite_schedule,
            "host",
            lambda *a: suite_schedule.Host(6500, 4, 10, {}, {}),
        )
        q.scheduler.refresh_resources()
        assert q.scheduler.scheduled_job(job).demand.cpu == 0.9

        monkeypatch.setattr(
            q.forks, "ready", {"group": "digest"}, raising=False
        )
        assert q.scheduler.scheduled_job(job).demand.cpu == 0.3

        vm = q.vm_record("tt-q1", 1)
        vm.update(fork_key="digest", fork_path=str(tmp_path / "digest"))
        monkeypatch.setattr(q.forks, "ready", {}, raising=False)
        assert q.scheduler.scheduled_job(job, active="tt-q1").demand.cpu == 0.3

    def test_resource_room_moves_from_singles_to_clusters(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs = [_job("single", ["1"], 800), _job("cluster", ["2"], 400)]
        jobs[1].kind = "cluster"
        jobs[1].shape = "cluster"
        ops = FakeOps({j.id: [_pass(j.tests)] for j in jobs})
        q = _queue(tmp_path, jobs, ops, resource_target=85)
        q.disk = queue_watch.DiskWatch(q, 0)
        monkeypatch.setattr(
            suite_schedule,
            "host",
            lambda *a: suite_schedule.Host(6500, 4, 10, {}, {}),
        )
        q.run()
        assert [j.state for j in jobs] == ["done", "done"]
        assert ops.made == [("tt-q1", "single"), ("tt-q-cl1", "cluster")]
        assert ops.vms == set()
        assert q.scheduler.allocations == {}

    @pytest.mark.parametrize("recovers", [True, False])
    def test_resource_queue_retries_a_shape_after_setup_failures(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovers: bool
    ) -> None:
        jobs = [_job("sanity", ["1"], 800)]
        ops = FakeOps({"sanity": [_pass(["1"])]})
        ops.fail_create.add("tt-q1")
        create = ops.create

        def recover(vm: str, shape: str) -> bool:
            if recovers and len(ops.made) == queue_base.MAX_SETUP_FAILURES:
                ops.fail_create.clear()
            return create(vm, shape)

        monkeypatch.setattr(ops, "create", recover)
        monkeypatch.setattr(queue_scheduler, "SHAPE_RETRY_SECONDS", 0)
        q = _queue(tmp_path, jobs, ops, resource_target=85)
        q.disk = queue_watch.DiskWatch(q, 0)
        monkeypatch.setattr(
            suite_schedule,
            "host",
            lambda *a: suite_schedule.Host(6500, 4, 10, {}, {}),
        )
        q.run()
        attempts = queue_base.MAX_SETUP_FAILURES
        assert len(ops.made) == (attempts + 1 if recovers else 2 * attempts)
        assert jobs[0].state == ("done" if recovers else "pending")
        log = (tmp_path / queue_base.LOG).read_text()
        assert "retrying in" in log
        assert (
            "1 pending jobs left after create or deploy failed" in log
        ) is not recovers
        assert not q.scheduler.allocations

    def test_generic_worker_errors_do_not_block_the_shape(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        job = _job("sanity", ["1"], 60)
        ops = FakeOps({"sanity": [_pass(["1"])]})
        create = ops.create
        remaining = queue_base.MAX_SETUP_FAILURES

        def transient_error(vm: str, shape: str) -> bool:
            nonlocal remaining
            if remaining:
                remaining -= 1
                raise ValueError("worker bookkeeping error")
            return create(vm, shape)

        monkeypatch.setattr(ops, "create", transient_error)
        q = _queue(tmp_path, [job], ops, resource_target=85)
        q.disk = queue_watch.DiskWatch(q, 0)
        monkeypatch.setattr(
            suite_schedule,
            "host",
            lambda *a: suite_schedule.Host(6500, 4, 10, {}, {}),
        )
        q.run()
        assert job.state == "done"
        assert not q.scheduler.unavailable
        assert "retrying in" not in (tmp_path / queue_base.LOG).read_text()

    def test_a_worker_error_every_time_ends_the_queue(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bad = _job("bad", ["1"], 90)
        good = _job("good", ["1"], 60)
        good.shape = "other"
        ops = FakeOps({"good": [_pass(["1"])]})
        real, tries = ops.create, []

        def broken(vm: str, shape: str) -> bool:
            if shape == "single":
                tries.append(vm)
                raise ValueError("a bug in the worker")
            return real(vm, shape)

        monkeypatch.setattr(ops, "create", broken)
        single = suite_shape.single_default({})
        ops.cfg["shapes"] = {"single": single, "other": dict(single)}
        q = _queue(tmp_path, [bad, good], ops, max_vms=1)
        q.run()
        assert (bad.state, good.state) == ("pending", "done")
        assert len(tries) == 4
        assert (
            "1 pending jobs left after worker errors"
            in (tmp_path / queue_base.LOG).read_text()
        )

    @pytest.mark.parametrize("memory, keeps", [(16000, True), (8000, False)])
    def test_idle_worker_reuses_its_shape_if_the_head_can_still_start(
        self, tmp_path: Path, memory: int, keeps: bool
    ) -> None:
        ended, next_job, head = [
            _job(name, ["1"], est)
            for name, est in (("ended", 60), ("next", 300), ("head", 900))
        ]
        ended.state = "done"
        head.kind = "cluster"
        head.shape = "cluster"
        q = _queue(
            tmp_path, [ended, next_job, head], FakeOps({}), resource_target=85
        )
        q.scheduler.capacity = suite_schedule.Host(memory, 12, 24, {}, {})
        vm = "tt-q1"
        q.vm_record(vm, 1)
        q.scheduler.allocations[vm] = (ended, queue_base.now())
        assert q.scheduler.take_ready(vm, "single") is (
            next_job if keeps else None
        )
        if keeps:
            selected = q.scheduler.select_job()
            assert selected is not None and selected.entry is head

    def test_a_queue_with_no_disk_for_another_machine_says_so(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        running, waiting = _job("a", ["1"], 60), _job("b", ["1"], 60)
        q = _queue(
            tmp_path, [running, waiting], FakeOps({}), resource_target=85
        )
        q.scheduler.capacity = suite_schedule.Host(
            64000, 64, 64, {"/d": -1}, {}
        )
        q.vm_record("tt-q1", 1)
        q.scheduler.reserve_job("tt-q1", running)
        t = 1000.0
        monkeypatch.setattr(queue_base, "now", lambda: t)
        log = tmp_path / queue_base.LOG

        def look() -> str:
            assert q.scheduler.select_job() is None
            q.scheduler.note_short()
            return log.read_text() if log.exists() else ""

        assert "no room" not in look()
        t += queue_scheduler.SHORT_LOG_SECONDS
        look()
        assert look().count("no room for another machine: ") == 1
        assert q.state["short"]["since"] == 1000.0
        assert list(q.state["short"]["reasons"]) == ["disk"]
        q.scheduler.capacity = suite_schedule.Host(64000, 64, 64, {}, {})
        assert q.scheduler.select_job() is not None
        q.scheduler.note_short()
        assert q.state["short"] is None

    @pytest.mark.parametrize("state", ["done", "failed"])
    def test_launch_leaves_terminal_job_untouched(
        self, tmp_path: Path, state: str
    ) -> None:
        job = _job("sanity", ["1"], 60)
        job.state = state
        ops = FakeOps({})
        q = _queue(tmp_path, [job], ops)
        dest = q.collector.dest(job, 1)
        dest.mkdir(parents=True)
        marker = dest / "saved"
        marker.touch()
        assert q.attempts.launch("tt-q1", job) == queue_base.Outcome(
            state, rebuild=False
        )
        assert marker.exists()
        assert job.state == state and not job.attempts and not ops.calls

    def test_all_pass_and_every_vm_is_destroyed(self, tmp_path: Path) -> None:
        jobs = [
            _job("sanity.1of3", ["1", "2"], 300),
            _job("sanity.2of3", ["3"], 900),
            _job("sanity.3of3", ["4"], 600),
        ]
        ops = FakeOps(
            {j.id: [_pass(j.tests)] for j in jobs},
        )
        # Neither job ends before both VMs have taken one, as when each
        # runs for minutes; FakeOps jobs end at once.
        ops.hold_starts = 2
        q = _queue(tmp_path, jobs, ops)
        q.run()
        assert all(j.state == "done" for j in jobs)
        assert ops.vms == set()
        made = [vm for what, vm in ops.calls if what == "create"]
        assert sorted(made) == ["tt-q1", "tt-q2"]
        # Longest first: the 900 s and 600 s jobs, then the 300 s one.
        starts = [w.split()[1] for w, _ in ops.calls if w.startswith("start")]
        assert set(starts[:2]) == {"sanity.2of3", "sanity.3of3"}
        assert starts[2:] == ["sanity.1of3"]
        assert all(r["destroyed"] for r in q.state["vms"])
        # Each run's durations went into the timing store.
        assert sp.TimingStore().durations("ldiskfs", "sanity") == {
            t: [3] for t in ["1", "2", "3", "4"]
        }

    def test_never_more_workers_than_jobs(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        ops = FakeOps({"sanity": [_pass(["1"])]})
        _queue(tmp_path, jobs, ops, max_vms=4).run()
        assert [vm for w, vm in ops.calls if w == "create"] == ["tt-q1"]

    def test_a_crash_goes_on_after_the_crashed_subtest(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("sanity", ["1", "2", "3", "4"], 60)]
        ops = FakeOps(
            {
                "sanity": [
                    {
                        "verdict": "crash",
                        "results": [("1", "PASS", 3)],
                        "unfinished": "2",
                    },
                    _pass(["3", "4"]),
                ]
            }
        )
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        job = jobs[0]
        assert job.state == "done"
        assert [a["verdict"] for a in job.attempts] == ["crash", "done"]
        assert job.attempts[0]["interrupted"] == "2"
        assert job.attempts[1]["only"] == ["3", "4"]
        assert job.attempts[1]["dest"] == "jobs/sanity.retry"
        assert ("save_crash", "tt-q1") in ops.calls
        assert [w for w, _ in ops.calls].count("create") == 2
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["suites"][0]["pass"] == 3
        assert s["suites"][0]["unfinished"] == 1
        assert [(f["name"], f["status"]) for f in s["failures"]] == [
            ("test_2", "unfinished")
        ]
        assert s["jobs"][0]["result"] == "fail"

    def test_the_next_run_logs_how_its_inputs_differ(
        self, tmp_path: Path
    ) -> None:
        def rec(image: str, lustre: str) -> dict[str, Any]:
            return {
                "nodes": {"tt-q1": {"modules": {"lustre": {"loaded": lustre}}}},
                "random_inputs": {
                    "T32IMAGE": {
                        "tests": {"conf-sanity 32d": {"images": [image]}}
                    }
                },
            }

        jobs = [_job("conf-sanity", ["32c", "32d"], 60)]
        ops = FakeOps(
            {
                "conf-sanity": [
                    {
                        "verdict": "crash",
                        "results": [],
                        "unfinished": "32c",
                        "record": rec("disk2_12.tar.bz2", "aa"),
                    },
                    {**_pass(["32d"]), "record": rec("disk2_7.tar.bz2", "bb")},
                ]
            }
        )
        _queue(tmp_path, jobs, ops, max_vms=1).run()
        log = (tmp_path / "queue.log").read_text()
        assert "conf-sanity attempt 2 inputs differ from attempt 1" in log
        assert (
            "T32IMAGE.conf-sanity 32d: disk2_12.tar.bz2 -> disk2_7.tar.bz2"
            in log
        )
        assert "module build ids differ: 1 (lustre)" in log

    def test_second_crash_fails_the_job(self, tmp_path: Path) -> None:
        crash = {"verdict": "crash", "results": [("1", "PASS", 1)]}
        jobs = [_job("sanity", ["1", "2", "3", "4"], 60)]
        ops = FakeOps(
            {
                "sanity": [
                    {**crash, "unfinished": "2"},
                    {**crash, "results": [], "unfinished": "3"},
                ]
            }
        )
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert jobs[0].state == "failed"
        assert len(jobs[0].attempts) == 2
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["jobs"][0]["result"] == "crash"
        assert [(f["name"], f["status"]) for f in s["failures"]] == [
            ("test_2", "unfinished"),
            ("test_3", "unfinished"),
            ("test_4", "not run"),
        ]
        assert ops.vms == set()

    def test_a_hang_goes_on_after_the_hung_subtest(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("sanity", ["1", "2", "3"], 60)]
        ops = FakeOps(
            {
                "sanity": [
                    {
                        "verdict": "hang",
                        "results": [("1", "PASS", 3)],
                        "current": "== sanity test 2: hangs == 10:00:00",
                    },
                    _pass(["3"]),
                ]
            }
        )
        q = _queue(tmp_path, jobs, ops, max_vms=1, job_timeout=0.0001)
        q.run()
        assert [a["verdict"] for a in jobs[0].attempts] == [
            "timeout",
            "done",
        ]
        assert jobs[0].attempts[1]["only"] == ["3"]

    def test_a_vm_lost_before_any_subtest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs = [_job("sanity", ["1", "2"], 60)]
        ops = FakeOps({"sanity": [{"verdict": "lost"}]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        monkeypatch.setattr(suite_watch, "LOST_SECONDS", -1)
        q.run()
        assert [a["verdict"] for a in jobs[0].attempts] == ["lost"]
        assert jobs[0].state == "failed"
        assert ("save_console", "tt-q1") in ops.calls
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["jobs"][0]["result"] == "lost"
        assert s["suites"][0]["not_run"] == 2

    def test_two_losses_requeue_the_suffix_and_keep_both_failures(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs = [_job("sanity", ["1", "2", "3", "4"], 60)]
        ops = FakeOps(
            {
                "sanity": [
                    {
                        "verdict": "lost",
                        "current": "== sanity test 2: started\n== nested test 3: started",
                    },
                    {"verdict": "lost", "current": "== sanity test 3: started"},
                    _pass(["4"]),
                ]
            }
        )
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        monkeypatch.setattr(suite_watch, "LOST_SECONDS", -1)
        q.run()
        atts = jobs[0].attempts
        assert [a["only"] for a in atts] == [
            ["1", "2", "3", "4"],
            ["3", "4"],
            ["4"],
        ]
        assert [a["verdict"] for a in atts] == ["lost", "lost", "done"]
        assert atts[2]["dest"] == "jobs/.attempts/sanity/3"
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["suites"][0]["pass"] == 1
        assert s["jobs"][0]["result"] == "fail"
        assert {f["name"]: f["status"] for f in s["failures"]} == {
            "test_1": "not run",
            "test_2": "unfinished",
            "test_3": "unfinished",
        }

    @pytest.mark.parametrize("killed", [False, True])
    def test_died_run_requeues_after_the_unfinished_subtest(
        self, tmp_path: Path, killed: bool
    ) -> None:
        jobs = [_job("sanity", ["1", "2", "3"], 60)]
        dead = {
            "verdict": "done" if killed else "died",
            "rc": 137 if killed else None,
            "results": [("1", "PASS", 3)],
            "unfinished": "2",
        }
        ops = FakeOps({"sanity": [dead, _pass(["3"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        atts = jobs[0].attempts
        assert [a["verdict"] for a in atts] == ["died", "done"]
        assert atts[1]["only"] == ["3"]
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["suites"][0]["pass"] == 2
        assert s["jobs"][0]["result"] == "fail"
        assert [(f["name"], f["status"]) for f in s["failures"]] == [
            ("test_2", "unfinished")
        ]

    def test_a_loss_without_progress_ends_the_job(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs = [_job("sanity", ["1", "2"], 60)]
        ops = FakeOps(
            {
                "sanity": [
                    {"verdict": "lost", "current": "== sanity test 1: started"},
                    {"verdict": "lost"},
                ]
            }
        )
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        monkeypatch.setattr(suite_watch, "LOST_SECONDS", -1)
        q.run()
        assert [a["only"] for a in jobs[0].attempts] == [
            ["1", "2"],
            ["2"],
        ]
        assert jobs[0].state == "failed"

    def test_a_passed_iteration_cannot_hide_a_later_interruption(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("sanity", ["1", "2"], 60)]
        ops = FakeOps(
            {
                "sanity": [
                    {
                        "verdict": "died",
                        "results": [("1", "PASS", 1)],
                        "unfinished": "1",
                    },
                    _pass(["2"]),
                ]
            }
        )
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert jobs[0].only == ["2"]
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["jobs"][0]["result"] == "fail"
        assert [(f["name"], f["status"]) for f in s["failures"]] == [
            ("test_1", "unfinished")
        ]

    def test_killed_after_all_results_keeps_completed_result(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        ops = FakeOps({"sanity": [{**_pass(["1"]), "rc": 137}]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert (
            queue_summary.summarize(tmp_path, q.state)["jobs"][0]["result"]
            == "pass"
        )

    def test_skipped_suffix_keeps_the_interruption_as_a_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs = [_job("sanity", ["1", "2", "3"], 60)]
        ops = FakeOps(
            {
                "sanity": [
                    {"verdict": "lost", "current": "== sanity test 2: started"},
                    {"verdict": "done", "suite_status": "SKIP"},
                ]
            }
        )
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        monkeypatch.setattr(suite_watch, "LOST_SECONDS", -1)
        q.run()
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["jobs"][0]["result"] == "fail"
        assert {f["name"]: f["status"] for f in s["failures"]} == {
            "test_1": "not run",
            "test_2": "unfinished",
        }

    def test_a_bare_number_left_does_not_run_the_interrupted_sibling(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        job = _job("sanity", ["2a", "2"], 60)
        ops = FakeOps(
            {
                "sanity": [
                    {"verdict": "died", "unfinished": "2a"},
                    {
                        "verdict": "done",
                        "results": [("2", "PASS", 1), ("2a", "SKIP", 0)],
                    },
                ]
            }
        )
        q = _queue(tmp_path, [job], ops, max_vms=1)
        q.run()
        assert job.only == ["2"]
        assert (
            queue_summary.job_results(tmp_path, job)["2a"].get("status") is None
        )

        actual = queue_ops.Ops(q.cfg, tmp_path)
        monkeypatch.setattr(actual, "_t", lambda vm: vm)
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            sq.suite_run,
            "start",
            lambda t, rid, suite, options: calls.append(vars(options)),
        )
        actual.start("tt-q1", job, "sanity.2")
        assert calls[0]["only"] == "2"
        assert calls[0]["except_"] == "2a"

    def test_no_subtest_ran(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1"], 60, only=False)]
        ops = FakeOps({"sanity": [{"verdict": "done", "rc": 1, "results": []}]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert [a["verdict"] for a in jobs[0].attempts] == ["setup-fail"]
        assert jobs[0].state == "failed"

    def test_subtest_failure_is_done_not_retried(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1", "2"], 60)]
        ops = FakeOps(
            {
                "sanity": [
                    {
                        "verdict": "done",
                        "rc": 1,
                        "results": [("1", "PASS", 1), ("2", "FAIL", 1)],
                    }
                ]
            }
        )
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert jobs[0].state == "done"
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["jobs"][0]["result"] == "fail"
        assert s["suites"][0]["fail"] == 1
        assert [w for w, _ in ops.calls].count("create") == 1

    def test_a_queue_that_cannot_make_its_vm_ends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        ops = FakeOps({"sanity": [_pass(["1"])]})
        ops.fail_create = {"tt-q1"}
        monkeypatch.setattr(queue_scheduler, "SHAPE_RETRY_SECONDS", 0)
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert jobs[0].state == "pending"
        assert [w for w, _ in ops.calls].count("create") == (
            2 * queue_base.MAX_SETUP_FAILURES
        )
        assert (
            queue_summary.summarize(tmp_path, q.state)["jobs"][0]["result"]
            == "pending"
        )

    def test_state_file_is_written(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        q = _queue(tmp_path, jobs, FakeOps({"sanity": [_pass(["1"])]}))
        q.run()
        saved = json.loads((tmp_path / queue_base.STATE).read_text())
        assert saved["jobs"][0]["state"] == "done"
        assert "tt-q1: destroyed" in (tmp_path / queue_base.LOG).read_text()

    def test_take_only_its_kind(self, tmp_path: Path) -> None:
        jobs = [_job("a", ["1"], 60), _job("b", ["1"], 90)]
        jobs[1].kind = "cluster"
        q = _queue(tmp_path, jobs, FakeOps({}))
        q.scheduler.refresh_resources()
        assert q.scheduler.take_ready("tt-q1", "single") is jobs[0]
        assert q.scheduler.take_ready("tt-q1", "single") is None


class TestResume:
    def test_running_job_is_followed_and_strays_destroyed(
        self, tmp_path: Path
    ) -> None:
        jobs = [
            _job("a", ["1"], 60),
            _job("b", ["1"], 60),
            _job("c", ["1"], 60),
        ]
        ops = FakeOps({"b": [_pass(["1"])], "c": [_pass(["1"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=2)
        t0 = queue_base.now()
        q.state["vms"] = [
            {
                "name": "tt-q1",
                "index": 1,
                "created": t0,
                "up": t0,
                "destroyed": None,
                "vcpus": 2,
                "mem": 3072,
                "result": "up",
            },
            {
                "name": "tt-q2",
                "index": 2,
                "created": t0,
                "up": None,
                "destroyed": None,
                "vcpus": 2,
                "mem": 3072,
                "result": "creating",
            },
        ]
        ops.vms = {"tt-q1", "tt-q2"}
        jobs[0].state = "running"
        jobs[0].vm = "tt-q1"
        jobs[0].attempts = [
            {
                "n": 1,
                "vm": "tt-q1",
                "run_id": "a.1",
                "only": ["1"],
                "started": t0,
                "ended": None,
                "verdict": None,
                "dest": "jobs/a",
            }
        ]
        ops.runs["a.1"] = ("tt-q1", _pass(["1"]))
        jobs[1].state = "assigned"
        jobs[1].vm = "tt-q2"
        queue_command.prepare_resume(q)
        assert jobs[1].state == "pending"
        assert ("destroy", "tt-q2") in ops.calls
        assert ("destroy", "tt-q1") not in ops.calls
        q.run()
        assert [j.state for j in jobs] == ["done", "done", "done"]
        assert ops.vms == set()

    def test_resource_queue_cli_resume_does_not_relaunch_adopted_job(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.test_parser_coverage import ltvm

        job = _job("sanity", ["1"], 60)
        ops = FakeOps({"sanity": [_pass(["1"])]})
        q = _queue(tmp_path, [job], ops, resource_target=85)
        vm = "tt-q1"
        rec = q.vm_record(vm, 1)
        rec.update(up=queue_base.now(), result="up")
        ops.vms.add(vm)
        job.state = "running"
        job.vm = vm
        job.attempts = [
            {
                "n": 1,
                "vm": vm,
                "run_id": "sanity.original",
                "only": ["1"],
                "started": queue_base.now(),
                "ended": None,
                "verdict": None,
                "dest": "jobs/sanity",
            }
        ]
        ops.runs["sanity.original"] = (vm, _pass(["1"]))
        q.save()
        monkeypatch.setattr(queue_command, "Ops", lambda cfg, qdir: ops)
        monkeypatch.setattr(queue_watch.QueueWatch, "for_queue", lambda q: None)
        monkeypatch.setattr(
            queue_watch.DiskWatch,
            "for_queue",
            lambda q: queue_watch.DiskWatch(q, 0),
        )
        monkeypatch.setattr(
            suite_schedule,
            "host",
            lambda *a: suite_schedule.Host(6500, 4, 10, {}, {}),
        )
        args = ltvm.build_parser().parse_args(
            ["suite", "queue", "--resume", str(tmp_path)]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        saved = json.loads((tmp_path / queue_base.STATE).read_text())["jobs"][0]
        assert saved["state"] == "done"
        assert [a["run_id"] for a in saved["attempts"]] == ["sanity.original"]
        assert not any(w.startswith("start") for w, _ in ops.calls)
        assert not ops.vms

    def test_running_job_on_a_gone_vm_goes_back(self, tmp_path: Path) -> None:
        jobs = [_job("a", ["1"], 60)]
        ops = FakeOps({})
        q = _queue(tmp_path, jobs, ops)
        jobs[0].state = "running"
        jobs[0].vm = "tt-q1"
        jobs[0].attempts = [{"run_id": "a.1", "vm": "tt-q1"}]
        queue_command.prepare_resume(q)
        assert jobs[0].state == "pending"
        assert jobs[0].attempts == []


class TestCollection:
    """A result counts only if this attempt's copy brought it back."""

    def test_a_failed_copy_does_not_score_an_old_result(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        # Left by an attempt a dead runner dropped.
        stale = tmp_path / "jobs" / "sanity" / "logs"
        stale.mkdir(parents=True)
        (stale / "results.yml").write_text(
            results_yml("sanity", [("1", "PASS", 3)], "old")
        )
        failed = {"verdict": "done", "collect_fails": True, "record": {}}
        ops = FakeOps({"sanity": [failed]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert [a["verdict"] for a in jobs[0].attempts] == ["collection-failed"]
        assert jobs[0].state == "failed"
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["jobs"][0]["result"] == "collection-failed"
        assert s["suites"][0]["pass"] == 0
        assert not (tmp_path / "jobs" / "sanity" / "inputs.json").exists()
        assert not sp.TimingStore().durations("ldiskfs", "sanity")

    def test_a_partial_copy_is_not_scored(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1", "2"], 60)]
        partial = {
            "verdict": "done",
            "collect_fails": True,
            "partial": True,
            "results": [("1", "PASS", 3)],
        }
        ops = FakeOps({"sanity": [partial]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert [a["verdict"] for a in jobs[0].attempts] == ["collection-failed"]
        assert jobs[0].state == "failed"
        assert not (tmp_path / "jobs" / "sanity").exists()
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["jobs"][0]["result"] == "collection-failed"
        assert s["suites"][0]["pass"] == 0
        assert s["suites"][0]["not_run"] == 2
        assert sp.TimingStore().durations("ldiskfs", "sanity") == {}

    def test_an_uncollected_failed_run_is_not_retried(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        failed = {"verdict": "done", "rc": 1, "collect_fails": True}
        ops = FakeOps({"sanity": [failed, _pass(["1"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert [a["verdict"] for a in jobs[0].attempts] == ["collection-failed"]
        assert jobs[0].attempts[0]["rc"] == 1
        assert jobs[0].state == "failed"
        assert len(ops.scripts["sanity"]) == 1

    def test_a_run_that_ends_after_the_timeout_poll_is_done(
        self, tmp_path: Path
    ) -> None:
        job = _job("sanity", [], 60, only=False)
        job.tests = None
        ops = FakeOps(
            {
                "sanity": [
                    {
                        "verdict": "hang",
                        "results": [("1", "FAIL", 3)],
                        "done_rc": 1,
                    },
                    _pass(["1"]),
                ]
            }
        )
        q = _queue(tmp_path, [job], ops, max_vms=1, job_timeout=0.0001)
        q.run()
        assert [a["verdict"] for a in job.attempts] == ["done"]
        assert job.attempts[0]["rc"] == 1
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["jobs"][0]["result"] == "fail"
        assert ("save_crash", "tt-q1") not in ops.calls

    def test_a_subtest_that_hangs_is_cut_off_before_the_jobs_limit(
        self, tmp_path: Path
    ) -> None:
        """The job's own limit is hours away; it goes on after the hung
        subtest."""
        job = _job("sanity", ["1", "2", "3"], 60)
        ops = FakeOps(
            {
                "sanity": [
                    {
                        "verdict": "hang",
                        "results": [("1", "PASS", 3)],
                        "current": "== sanity test 2: hangs == 10:00:00",
                    },
                    _pass(["3"]),
                ]
            }
        )
        q = _queue(tmp_path, [job], ops, max_vms=1, hang_minutes=0.0001)
        q.run()
        assert [a["verdict"] for a in job.attempts] == ["timeout", "done"]
        why = job.attempts[0]["hung"]
        assert why.startswith("sanity test 2 has run for")
        s = queue_summary.summarize(tmp_path, q.state)
        assert why in json.dumps(s)
        assert "hung" not in job.attempts[1]

    def test_an_adopted_run_keeps_its_rc_after_contact_is_lost(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs = [_job("a", ["1"], 60)]
        ops = FakeOps({"a": [_pass(["1"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        monkeypatch.setattr(suite_watch, "LOST_SECONDS", -1)
        t0 = queue_base.now()
        q.state["vms"] = [
            {
                "name": "tt-q1",
                "index": 1,
                "created": t0,
                "up": t0,
                "destroyed": None,
                "vcpus": 2,
                "mem": 3072,
                "result": "up",
            }
        ]
        ops.vms = {"tt-q1"}
        jobs[0].state = "running"
        jobs[0].vm = "tt-q1"
        jobs[0].attempts = [
            {
                "n": 1,
                "vm": "tt-q1",
                "run_id": "a.1",
                "only": ["1"],
                "started": t0 - 7200,
                "ended": None,
                "verdict": None,
                "dest": "jobs/a",
            }
        ]
        ops.runs["a.1"] = (
            "tt-q1",
            {"verdict": "done", "rc": 1, "results": [("1", "FAIL", 1)]},
        )
        queue_command.prepare_resume(q)
        ops.unreachable = {"tt-q1"}
        destroy = ops.destroy

        def remade(vm: str, shape: str = "single") -> bool:
            # The retry's machine answers.
            ops.unreachable.discard(vm)
            return destroy(vm, shape)

        ops.destroy = remade  # type: ignore[method-assign]
        q.run()
        att = jobs[0].attempts
        assert [a["verdict"] for a in att] == ["collection-failed"]
        assert att[0]["rc"] == 1
        assert jobs[0].state == "failed"
        assert len(ops.scripts["a"]) == 1


class TestSummary:
    def test_cost_counts_setup_busy_and_idle(self, tmp_path: Path) -> None:
        job = _job("a", ["1"], 60)
        job.state = "done"
        job.attempts = [
            {
                "vm": "v1",
                "started": 1100.0,
                "ended": 1700.0,
                "verdict": "done",
                "dest": "jobs/a",
            }
        ]
        state = {
            "config": {},
            "jobs": [job],
            "vms": [
                {
                    "name": "v1",
                    "created": 900.0,
                    "booted": 1000.0,
                    "up": 1100.0,
                    "destroyed": 1900.0,
                    "vcpus": 2,
                    "mem": 3072,
                }
            ],
            "started": 1000.0,
            "finished": 2000.0,
        }
        c = queue_summary.summarize(tmp_path, state)["cost"]
        assert c["vm_hours"] == round(900 / 3600, 3)
        assert c["vcpu_hours"] == round(2 * 900 / 3600, 3)
        assert c["gb_hours"] == round(3 * 900 / 3600, 3)
        assert c["busy_share"] == round(600 / 900, 3)
        assert c["setup_hours"] == round(100 / 3600, 3)
        assert c["idle_hours"] == round(200 / 3600, 3)
        assert c["memory_wait_hours"] == round(100 / 3600, 3)

    def test_a_vm_that_never_booted_costs_nothing(self, tmp_path: Path) -> None:
        state = {
            "config": {},
            "jobs": [],
            "vms": [
                {
                    "name": "v1",
                    "created": 1000.0,
                    "booted": None,
                    "up": None,
                    "destroyed": 1900.0,
                    "vcpus": 2,
                    "mem": 3072,
                }
            ],
            "started": 1000.0,
            "finished": 2000.0,
        }
        assert queue_summary.summarize(tmp_path, state)["cost"]["vm_hours"] == 0

    def test_print(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        q = _queue(tmp_path, jobs, FakeOps({"sanity": [_pass(["1"])]}))
        q.run()
        queue_summary.print_summary(queue_summary.summarize(tmp_path, q.state))
        out = capsys.readouterr().out
        assert "sanity" in out and "vCPU-h" in out and "busy" in out


def _args(**kw: Any) -> argparse.Namespace:
    base: dict[str, Any] = dict(
        suites=[],
        subtests=None,
        except_subtests=None,
        subtests_file=None,
        subtests_key=None,
        subtests_except=False,
    )
    base.update(kw)
    return argparse.Namespace(**base)


class TestSelectionsFromArgs:
    def test_file_queues_its_suites_and_ignores_others(
        self, tmp_path: Path
    ) -> None:
        f = tmp_path / "sel.json"
        f.write_text(
            json.dumps(
                {
                    "sanity": {"cluster": ["1"]},
                    "sanityn": {"cluster": []},
                    "recovery-small": {"cluster": ["2"]},
                }
            )
        )
        specs, sel = queue_plan.selections_from_args(
            _args(subtests_file=str(f), subtests_key="cluster")
        )
        assert [s.suite for s in specs] == ["sanity", "recovery-small"]
        specs, sel = queue_plan.selections_from_args(
            _args(
                suites=["sanity"],
                subtests_file=str(f),
                subtests_key="cluster",
                except_subtests=["sanity=3"],
            )
        )
        assert set(sel) == {"sanity"}
        (file_sel,) = specs[0].extra
        (cli,) = sel["sanity"]
        assert file_sel.only == ["1"] and not file_sel.strict
        assert cli.only is None and cli.exclude == ["3"] and cli.strict

    def test_command_line_for_a_suite_not_queued(self) -> None:
        with pytest.raises(sp.PlanError, match="not queued"):
            queue_plan.selections_from_args(
                _args(suites=["sanity"], subtests=["x=1"])
            )

    def test_nothing_to_queue(self) -> None:
        with pytest.raises(sp.PlanError):
            queue_plan.selections_from_args(_args())


class TestFull:
    def _groups(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        f = tmp_path / "full.json"
        f.write_text(
            json.dumps(
                {
                    "groups": {
                        "full-part-1": ["sanity-lsnapshot", "sanity-sec"],
                        "full-part-2": ["sanity", "sanity-sec"],
                        "full-zfs-part-1": ["sanity-lsnapshot"],
                        "full-dne-part-1": ["sanity-ec"],
                    }
                }
            )
        )
        monkeypatch.setattr(sp, "FULL_SUITES", f)

    def test_suites_by_backend(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._groups(tmp_path, monkeypatch)
        assert sp.full_suites() == ["sanity-lsnapshot", "sanity-sec", "sanity"]
        assert sp.full_suites(zfs=True) == ["sanity-lsnapshot"]

    def test_given_suites_come_first_and_count_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._groups(tmp_path, monkeypatch)
        given = ["sanity@cluster", "sanity-sec:SHARED_KEY=true"]
        assert queue_plan.with_full(given, False) == given + [
            "sanity-lsnapshot",
            "sanity-sec",
        ]

    def test_review_list_by_backend(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        f = tmp_path / "full.json"
        f.write_text(
            json.dumps(
                {
                    "review": {
                        "ldiskfs": ["sanity", "sanityn"],
                        "zfs": ["sanity"],
                    }
                }
            )
        )
        monkeypatch.setattr(sp, "FULL_SUITES", f)
        assert sp.review_suites() == ["sanity", "sanityn"]
        assert sp.review_suites(zfs=True) == ["sanity"]
        assert queue_plan.with_full(
            ["sanityn@cluster"], False, review=True
        ) == [
            "sanityn@cluster",
            "sanity",
        ]

    def test_bundled_review_list_leaves_out_part_9(self) -> None:
        for zfs in (False, True):
            names = set(sp.review_suites(zfs))
            assert {"sanity", "conf-sanity", "sanity-ec"} <= names
            assert not names & {
                "performance-sanity",
                "sanity-benchmark",
                "parallel-scale",
                "racer",
                "obdfilter-survey",
            }
            assert names <= set(sp.full_suites(zfs)) | {"sanity-selinux"}

    def test_bundled_list_has_both_backends(self) -> None:
        for zfs in (False, True):
            names = sp.full_suites(zfs)
            assert {"sanity", "conf-sanity", "sanity-lsnapshot"} <= set(names)
            assert "node-provisioning" not in names


class TestCommand:
    def test_dry_run_json(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from tests.test_suite_plan import _script, _tree

        tree = _tree(tmp_path, {"sanity.sh": _script(["1", "2", "3"])})
        from tests.test_parser_coverage import ltvm

        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "sanity",
                "--lustre-tree",
                str(tree),
                "--subtests",
                "sanity=2..3",
                "--dry-run",
                "--no-ci",
                "--json",
            ]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["jobs"][0]["only"] == ["2", "3"]
        assert out["config"]["max_vms"] is None
        assert out["config"]["max_clusters"] is None
        assert out["config"]["resource_target"] == 85
        assert out["schedule"]["finish_s"] > 0
        assert out["schedule"]["timeline"][0]["shapes"] == {"single": 1}

    def test_refuses_an_existing_vm_name(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from tests.test_suite_plan import _script, _tree

        tree = _tree(tmp_path, {"sanity.sh": _script(["1"])})
        monkeypatch.setattr(
            queue_ops.Ops,
            "exists",
            lambda self, vm, shape="single": vm == "tt-q1",
        )

        def unexpected_run(*args):
            pytest.fail("Queue started despite a conflicting initial VM")

        monkeypatch.setattr(queue_command, "_run", unexpected_run)
        from tests.test_parser_coverage import ltvm

        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "sanity",
                "--lustre-tree",
                str(tree),
                "--prefix",
                "tt-q",
                "--max-vms",
                "2",
                "--no-ci",
                "--queue-dir",
                str(tmp_path / "q"),
            ]
        )
        with pytest.raises(SystemExit) as exc:
            queue_command.cmd_suite_queue(args)
        assert exc.value.code == 1
        assert "VM or cluster tt-q1 exists already" in capsys.readouterr().err
        assert not (tmp_path / "q" / queue_base.STATE).exists()

    @pytest.mark.parametrize(
        "argv, error",
        [
            (["/missing/ltvm", "create", "unused"], "ltvm guest launch"),
            (["/missing/qemu-system-x86_64", "-nographic"], "QEMU launch"),
        ],
    )
    def test_unit_guest_launch_guard(self, argv: list[str], error: str) -> None:
        with pytest.raises(AssertionError, match=error):
            subprocess.run(argv, check=True)

    def test_create_argv_passes_the_shape_through(self) -> None:
        ops = queue_ops.Ops(
            {
                "target": "rocky9",
                "vcpus": 2,
                "mem": 3072,
                "mdt_disks": 1,
                "ost_disks": 2,
                "disk_size": None,
                "disk_cache": "none",
                "no_ksm": True,
                "create_opts": ["--numa-nodes=2"],
                "create_wait": 60,
                "lustre_tree": "/t",
                "zfs": True,
                "deploy_opts": [],
            },
            Path("/q"),
        )
        assert ops.create_argv("v") == [
            "create",
            "v",
            "rocky9",
            "--vcpus",
            "2",
            "--mem",
            "3072",
            "--mdt-disks",
            "1",
            "--ost-disks",
            "2",
            "--disk-cache",
            "none",
            "--no-ksm",
            "--numa-nodes=2",
            "--wait",
            "60",
        ]
        assert ops.deploy_argv("v") == [
            "deploy-lustre",
            "v",
            "--lustre-tree",
            "/t",
            "--zfs",
        ]


class TestReviewFixes:
    def test_a_suite_that_skips_itself_is_done(self, tmp_path: Path) -> None:
        jobs = [_job("lnet-selftest", ["smoke", "brw"], 60, only=False)]
        ops = FakeOps(
            {
                "lnet-selftest": [
                    {
                        "verdict": "done",
                        "suite": "lnet-selftest",
                        "suite_status": "SKIP",
                    }
                ]
            }
        )
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert jobs[0].state == "done"
        assert [a["verdict"] for a in jobs[0].attempts] == ["skip"]
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["jobs"][0]["result"] == "skip"
        assert s["suites"][0]["not_run"] == 0

    def test_nothing_run_without_a_suite_skip_is_setup_fail(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        ops = FakeOps({"sanity": [{"verdict": "done"}]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert [a["verdict"] for a in jobs[0].attempts] == ["setup-fail"]

    def test_planned_subtests_with_no_result_are_reported(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("sanity", ["1", "2", "3"], 60)]
        ops = FakeOps({"sanity": [_pass(["1"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["suites"][0]["not_run"] == 2
        assert s["jobs"][0]["result"] == "fail"
        assert [f["name"] for f in s["failures"]] == ["test_2", "test_3"]
        assert {f["status"] for f in s["failures"]} == {"not run"}

    def test_someone_elses_vm_is_neither_deployed_nor_destroyed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        ops = FakeOps({"sanity": [_pass(["1"])]})
        create = ops.create

        def taken_since(vm: str, shape: str = "single") -> bool:
            """Another queue makes it as this one is about to."""
            ops.foreign.add(vm)
            return create(vm, shape)

        monkeypatch.setattr(ops, "create", taken_since)
        monkeypatch.setattr(queue_scheduler, "SHAPE_RETRY_SECONDS", 0)
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert [w for w, _ in ops.calls].count("create") == 1
        assert ("deploy", "tt-q1") not in ops.calls
        assert ("destroy", "tt-q1") not in ops.calls
        assert jobs[0].state == "pending"
        assert q.state["vms"][0]["result"] == "not ours"

    def test_a_failed_destroy_keeps_the_vm_and_its_place(
        self, tmp_path: Path
    ) -> None:
        """--max-vms counts it, so no other is made beside it."""
        crash = {"verdict": "crash", "results": [], "unfinished": "1"}
        jobs = [_job("sanity", ["1", "2"], 60), _job("sanityn", ["1"], 50)]
        ops = FakeOps({"sanity": [crash]})
        ops.fail_destroy = {"tt-q1"}
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert [w for w, _ in ops.calls].count("create") == 1
        rec = q.state["vms"][0]
        assert rec["destroyed"] is None and rec["result"] == "destroy failed"
        assert [j.state for j in jobs] == ["pending", "pending"]
        assert (
            "pending jobs left: 2 single machines, limit 1"
            in (tmp_path / queue_base.LOG).read_text()
        )

    def test_a_vm_left_over_does_not_end_the_queue(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no room for the next job beside it, and nothing running
        whose end would make some, admission decides."""
        monkeypatch.setattr(
            suite_schedule,
            "host",
            lambda target, owner, disk, caps: suite_schedule.Host(
                2000, 10, 24, disk, caps
            ),
        )
        crash = {"verdict": "crash", "results": [], "unfinished": "1"}
        jobs = [_job("sanity", ["1", "2"], 60), _job("sanityn", ["1"], 50)]
        ops = FakeOps(
            {"sanity": [crash, _pass(["2"])], "sanityn": [_pass(["1"])]}
        )
        ops.fail_destroy = {"tt-q1"}
        q = _queue(tmp_path, jobs, ops, max_vms=2)
        q.run()
        assert [j.state for j in jobs] == ["done", "done"]
        assert {vm for w, vm in ops.calls if w == "create"} == {
            "tt-q1",
            "tt-q2",
        }

    def test_the_queue_sets_its_own_owner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, Any] = {}

        class Popen:
            pid = 999999

            def __init__(self, argv: list[str], **kw: Any) -> None:
                seen.update(kw)

            def wait(self, timeout: float | None = None) -> int:
                return 0

        monkeypatch.setenv("LTVM_OWNER_ID", "claude:someone")
        monkeypatch.setattr(subprocess, "Popen", Popen)
        ops = queue_ops.Ops({"owner": "suite-queue:/q"}, tmp_path)
        assert ops.destroy("tt-q1")
        assert seen["env"]["LTVM_OWNER_ID"] == "suite-queue:/q"
        assert seen["start_new_session"] is True

    def test_selection_variables_go_to_auster_as_options(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        got: list[dict[str, Any]] = []
        monkeypatch.setattr(
            sq.suite_run,
            "start",
            lambda t, rid, suite, options: got.append(vars(options)),
        )
        ops = queue_ops.Ops({}, tmp_path)
        job = _job("pjd", ["1"], 60, only=False)
        job.tests = None
        job.env = ["A=1", "EXCEPT=7", "START_AT=3"]
        ops.start("tt-q1", job, "pjd.1")
        assert got[0]["env"] == ["A=1"]
        assert got[0]["except_"] == "7" and got[0]["start_at"] == "3"
        assert got[0]["only"] is None
        job = _job("sanity", ["185", "186"], 60)
        job.except_ = ["185a"]
        ops.start("tt-q1", job, "sanity.1")
        assert got[1]["only"] == "185 186" and got[1]["except_"] == "185a"
        assert got[1]["start_at"] is None

    def test_collect_does_not_count_debug_logs(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The queue drops the count, so it costs no ssh to make."""
        got: list[dict[str, Any]] = []
        monkeypatch.setattr(
            sq.suite_run, "collect", lambda *a, **kw: got.append(kw)
        )
        ops = queue_ops.Ops({}, tmp_path)
        monkeypatch.setattr(ops, "_t", lambda vm: vm)
        assert ops.collect("tt-q1", "sanity.1", tmp_path)
        assert ops.collect("tt-q1", "sanity.2-timewarp", tmp_path)
        assert [kw["count"] for kw in got] == [False, False]

    def test_a_worker_error_fails_the_job_it_was_running(
        self, tmp_path: Path
    ) -> None:
        """How far its run got, and how that went, nobody knows."""
        jobs = [_job("sanity", ["1"], 60), _job("sanityn", ["1"], 50)]
        ops = FakeOps(
            {
                "sanity": [{"raise": True}, _pass(["1"])],
                "sanityn": [_pass(["1"])],
            }
        )
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert [j.state for j in jobs] == ["failed", "done"]
        assert [a["verdict"] for a in jobs[0].attempts] == ["worker-error"]
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["jobs"][0]["result"] == "worker-error"
        assert s["result"] == "fail" and s["suites"][0]["not_run"] == 1
        agrees(tmp_path)
        assert [w for w, _ in ops.calls].count("create") == 2
        assert not ops.vms

    def test_after_stop_workers_change_nothing(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        q = _queue(tmp_path, jobs, FakeOps({}), max_vms=1)
        q.scheduler.refresh_resources()
        q.stop()
        before = (tmp_path / queue_base.STATE).read_text()
        assert q.scheduler.take_ready("tt-q1", "single") is None
        jobs[0].state = "failed"
        q.save()
        assert (tmp_path / queue_base.STATE).read_text() == before

    def test_resume_follows_a_vm_that_does_not_answer(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("a", ["1"], 60)]
        ops = FakeOps({})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        t0 = queue_base.now()
        q.state["vms"] = [
            {
                "name": "tt-q1",
                "index": 1,
                "created": t0,
                "up": t0,
                "destroyed": None,
                "result": "up",
            },
            {
                "name": "tt-q2",
                "index": 2,
                "created": t0,
                "up": t0,
                "destroyed": None,
                "result": "up",
            },
        ]
        ops.existing = {"tt-q1"}
        ops.foreign = {"tt-q2"}
        ops.unreachable = {"tt-q1"}
        jobs[0].state = "running"
        jobs[0].vm = "tt-q1"
        jobs[0].attempts = [
            {
                "n": 1,
                "vm": "tt-q1",
                "run_id": "a.1",
                "started": t0,
                "ended": None,
                "verdict": None,
                "dest": "jobs/a",
            }
        ]
        queue_command.prepare_resume(q)
        assert jobs[0].state == "running"
        assert ops.calls == []
        assert q.state["vms"][1]["result"] == "not ours"


class TestDial:
    """--dial on the command: off unless given, its record in the
    state, and the same selection on --resume."""

    VALUES = {"sanity": {"1": 10.0, "2": 0.01, "3": 5.0, "4": 0.02}}

    def _setup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Path, Any]:
        from tests.test_parser_coverage import ltvm
        from tests.test_suite_plan import _script, _tree

        tree = _tree(tmp_path, {"sanity.sh": _script(["1", "2", "3", "4"])})
        monkeypatch.setattr(
            sp, "dial_values", lambda fs: (self.VALUES, "2026-12-13")
        )
        return tree, ltvm

    def _args(self, ltvm: Any, tree: Path, *extra: str) -> argparse.Namespace:
        return ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "sanity",
                "--lustre-tree",
                str(tree),
                "--no-ci",
                *extra,
            ]
        )

    def _dry(
        self,
        ltvm: Any,
        tree: Path,
        capsys: pytest.CaptureFixture[str],
        *extra: str,
    ) -> dict[str, Any]:
        args = self._args(ltvm, tree, "--dry-run", "--json", *extra)
        assert queue_command.cmd_suite_queue(args) == 0
        out: dict[str, Any] = json.loads(capsys.readouterr().out)
        return out

    def test_off_unless_given(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        tree, ltvm = self._setup(tmp_path, monkeypatch)
        off = self._dry(ltvm, tree, capsys)
        assert "dial" not in off
        direct = sp.plan(
            [sp.SuiteSpec("sanity", [], "single", "single")],
            tree,
            20 * 60,
            ci=None,
            shape_keys={"cluster": "ldiskfs@cluster"},
        )
        assert off["jobs"] == [j.as_dict() for j in direct]
        full = self._dry(ltvm, tree, capsys, "--dial", "100")
        assert full["jobs"] == off["jobs"]
        assert full["dial"]["left_out"] == 0

    def test_dry_run_prints_the_dial(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        tree, ltvm = self._setup(tmp_path, monkeypatch)
        got = self._dry(ltvm, tree, capsys, "--dial", "50")
        assert got["jobs"][0]["only"] == ["1", "3"]
        assert got["dial"]["left_out_by"] == {"sanity": ["2", "4"]}
        args = self._args(ltvm, tree, "--dry-run", "--dial", "50")
        assert queue_command.cmd_suite_queue(args) == 0
        out = capsys.readouterr().out
        assert "dial 50%: keeps 50% of the GB-hours" in out
        assert "2 of 4 subtests left out: sanity 2" in out

    def test_cost_takes_each_shapes_nodes_and_memory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tree, ltvm = self._setup(tmp_path, monkeypatch)
        args = self._args(
            ltvm,
            tree,
            "--dial",
            "50",
            "--mem",
            "3072",
            "--shape",
            "c3=cluster:clients=3",
        )
        cfg = queue_command.config_from_args(args)
        dial = suite_dial.dial_from_args(args, cfg)
        assert dial is not None
        # A 3072 MB VM; 4 and 5 nodes of 1536 MB.
        assert dial.shape_gb == {"single": 3.0, "cluster": 6.0, "c3": 7.5}

    def test_rotation_key_and_refusals(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tree, ltvm = self._setup(tmp_path, monkeypatch)
        ran: list[list[str]] = []

        def run(argv: list[str], **kw: Any) -> Any:
            ran.append(argv)
            return argparse.Namespace(stdout="abc123\n")

        monkeypatch.setattr(subprocess, "run", run)

        def dial(*extra: str) -> Any:
            args = self._args(ltvm, tree, *extra)
            return suite_dial.dial_from_args(
                args, queue_command.config_from_args(args)
            )

        d = dial("--dial", "40", "--dial-rotate", "3")
        assert (d.rotate, d.key) == (3, "abc123")
        assert ran == [["git", "-C", str(tree), "rev-parse", "HEAD"]]
        d = dial("--dial", "40", "--dial-rotate", "3", "--dial-key", "x")
        assert d.key == "x" and len(ran) == 1
        assert dial("--dial", "40").rotate == 0
        assert dial() is None
        for bad in (
            ["--dial-rotate", "3"],
            ["--dial-key", "x"],
            ["--dial", "0"],
            ["--dial", "101"],
            ["--dial", "40", "--dial-rotate", "1"],
            ["--dial", "40", "--dial-key", "x"],
        ):
            with pytest.raises(SystemExit):
                dial(*bad)

    def test_the_record_is_kept_and_survives_resume(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        tree, ltvm = self._setup(tmp_path, monkeypatch)
        monkeypatch.setattr(queue_ops.Ops, "exists", lambda *a, **kw: False)
        monkeypatch.setattr(queue_command, "prepare_resume", lambda q: None)
        seen: list[sq.Queue] = []

        def run(q: sq.Queue, held: Any) -> int:
            seen.append(q)
            held.close()
            return 0

        monkeypatch.setattr(queue_command, "_run", run)
        qdir = tmp_path / "q"
        args = self._args(ltvm, tree, "--dial", "50", "--queue-dir", str(qdir))
        assert queue_command.cmd_suite_queue(args) == 0
        assert "dial 50%" in capsys.readouterr().out
        saved = json.loads((qdir / queue_base.STATE).read_text())
        assert saved["dial"]["left_out_by"] == {"sanity": ["2", "4"]}
        assert saved["jobs"][0]["only"] == ["1", "3"]

        resume = ltvm.build_parser().parse_args(
            ["suite", "queue", "--resume", str(qdir)]
        )
        assert queue_command.cmd_suite_queue(resume) == 0
        q = seen[-1]
        assert q.state["dial"] == saved["dial"]
        assert [j.as_dict() for j in q.state["jobs"]] == saved["jobs"]
        summary = queue_summary.summarize(qdir, q.state)
        assert summary["dial"] == saved["dial"]
        queue_summary.print_summary(summary)
        assert "dial 50%: 2 subtests left out" in capsys.readouterr().out

        again = ltvm.build_parser().parse_args(
            ["suite", "queue", "--resume", str(qdir), "--dial", "20"]
        )
        with pytest.raises(SystemExit):
            queue_command.cmd_suite_queue(again)

    def test_no_dial_no_summary_line(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        q = _queue(tmp_path, jobs, FakeOps({"sanity": [_pass(["1"])]}))
        q.run()
        summary = queue_summary.summarize(tmp_path, q.state)
        assert "dial" not in summary


class TestDialOutputs:
    """The per-subtest table, the curve in the plan, and suite dial."""

    def test_dry_run_table_file_and_json(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        t = TestDial()
        tree, ltvm = t._setup(tmp_path, monkeypatch)
        tsv = tmp_path / "out" / "sel.tsv"
        args = t._args(
            ltvm, tree, "--dry-run", "--dial", "50", "--dial-table", str(tsv)
        )
        assert queue_command.cmd_suite_queue(args) == 0
        out = capsys.readouterr().out
        assert f"per subtest: {tsv} (and .json)" in out
        assert "--dial        10   20" in out
        assert "catches" in out
        lines = tsv.read_text().splitlines()
        assert lines[0].split("\t") == list(sp.DIAL_TABLE_COLUMNS)
        assert [ln.split("\t")[2] for ln in lines[1:]] == ["1", "3", "4", "2"]
        assert lines[1].split("\t")[-1] == "kept"
        assert lines[-1].split("\t")[-1] == "left out"
        data = json.loads(tsv.with_suffix(".json").read_text())
        assert data["columns"] == list(sp.DIAL_TABLE_COLUMNS)
        assert [r["subtest"] for r in data["rows"]] == ["1", "3", "4", "2"]
        got = t._dry(ltvm, tree, capsys, "--dial", "50")
        assert [r["rank"] for r in got["dial_table"]] == [1, 2, 3, 4]
        assert len(got["dial"]["curve"]) == 10

    def test_table_options_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        t = TestDial()
        tree, ltvm = t._setup(tmp_path, monkeypatch)
        for bad in (
            ["--dial-table", "x.tsv"],
            ["--dial", "50", "--dial-table", "x.json"],
        ):
            args = t._args(ltvm, tree, *bad)
            with pytest.raises(SystemExit):
                suite_dial.dial_from_args(
                    args, queue_command.config_from_args(args)
                )

    def test_a_queue_writes_its_table_and_points_to_it(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        t = TestDial()
        tree, ltvm = t._setup(tmp_path, monkeypatch)
        monkeypatch.setattr(queue_ops.Ops, "exists", lambda *a, **kw: False)
        seen: list[sq.Queue] = []

        def run(q: sq.Queue, held: Any) -> int:
            seen.append(q)
            held.close()
            return 0

        monkeypatch.setattr(queue_command, "_run", run)
        qdir = tmp_path / "q"
        args = t._args(ltvm, tree, "--dial", "50", "--queue-dir", str(qdir))
        assert queue_command.cmd_suite_queue(args) == 0
        table = qdir / suite_dial.DIAL_TABLE
        assert table.is_file() and table.with_suffix(".json").is_file()
        assert str(table) in capsys.readouterr().out
        saved = json.loads((qdir / queue_base.STATE).read_text())
        assert saved["dial"]["table"] == str(table)
        # The rows stay out of queue.json, which is rewritten often.
        assert "rows" not in saved["dial"]
        summary = queue_summary.summarize(qdir, seen[0].state)
        assert summary["dial"]["table"] == str(table)
        queue_summary.print_summary(summary)
        assert f"listed in {table}" in capsys.readouterr().out

    def test_explanation(self, capsys: pytest.CaptureFixture[str]) -> None:
        from tests.test_parser_coverage import ltvm

        args = ltvm.build_parser().parse_args(["suite", "dial"])
        assert suite_dial.cmd_suite_dial(args) == 0
        out = capsys.readouterr().out
        meta = sp.dial_meta()
        for want in (
            "(catches + alpha x suite rate) / (runs + alpha)",
            f"from {meta['bugs_from']} to {meta['bugs_to']}",
            "alpha is 10,000 runs",
            f"made {meta['generated']}",
            "(local)",
            "(default)",
            "--dial-rotate N",
            "not a guarantee",
            "Autotest still runs every subtest",
        ):
            assert want in " ".join(out.split()), want
        assert out.isascii()
        assert " - " not in out and " -- " not in out
        args = ltvm.build_parser().parse_args(
            ["suite", "dial", "--zfs", "--json"]
        )
        assert suite_dial.cmd_suite_dial(args) == 0
        got = json.loads(capsys.readouterr().out)
        assert got["fstype"] == "zfs" and got["alpha"] == meta["alpha"]
        assert "(zfs)" in " ".join(got["explanation"])


def test_unsaved_crash_prevents_destroy_and_reuse(tmp_path, monkeypatch):
    job = _job("sanity", ["1"], 10)
    ops = FakeOps(
        {"sanity": [{"verdict": "crash", "unfinished": "1", "results": []}]}
    )
    q = _queue(tmp_path, [job], ops, max_vms=1)
    monkeypatch.setattr(ops, "save_crash", lambda *a: "disk full")
    q.scheduler.reserve_job("tt-q1", job)
    q.worker(1)
    assert ("destroy", "tt-q1") not in ops.calls
    assert q.live_record("tt-q1")["crash_error"] == "disk full"
    assert "tt-q1" in ops.vms
