"""suite_queue's two hooks for ltvm bisect, a shape's own Lustre tree and
a job's cap on its attempts, and the queue a bisect's round runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    bisect,
    bisect_hosts,
    mem_snapshot,
    queue_base,
    queue_command,
    queue_ops,
    queue_scheduler,
    queue_watch,
    suite_shape,
)
from ltvm_pkg import suite_queue as sq
from tests.test_suite_queue import FakeOps, _job, _pass, _queue
from tests.test_suite_queue_snapshots import SnapOps, _starts


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))


def _ops(shapes: dict) -> queue_ops.Ops:
    cfg = {"lustre_tree": "/queue/tree", "shapes": shapes}
    return queue_ops.Ops(cfg, Path("/nonexistent"))


class TestShapeTree:
    def test_a_shape_deploys_its_own_tree(self) -> None:
        single = suite_shape.single_default({})
        ops = _ops({"c1": {**single, "lustre_tree": "/wt/1"}, "single": single})
        assert ops.deploy_argv("vm1", "c1")[:4] == [
            "deploy-lustre",
            "vm1",
            "--lustre-tree",
            "/wt/1",
        ]
        assert ops.deploy_argv("vm1", "single")[3] == "/queue/tree"

    def test_a_cluster_shape_too(self) -> None:
        cl = suite_shape.cluster_default({})
        ops = _ops({"c2": {**cl, "lustre_tree": "/wt/2"}})
        argv = ops.deploy_argv("cl1", "c2")
        assert argv[:5] == [
            "cluster",
            "deploy",
            "cl1",
            "--lustre-tree",
            "/wt/2",
        ]


class TestAttemptCap:
    def _crash(self) -> dict:
        return {"verdict": "crash", "results": [], "unfinished": "1"}

    def test_a_capped_job_is_not_retried_after_a_crash(
        self, tmp_path: Path
    ) -> None:
        job = _job("sanity", ["1"], 60)
        job["max_attempts"] = 1
        ops = FakeOps({"sanity": [self._crash()]})
        _queue(tmp_path, [job], ops, max_vms=1).run()
        assert job["state"] == "failed"
        assert [a["verdict"] for a in job["attempts"]] == ["crash"]

    def test_an_uncapped_job_is(self, tmp_path: Path) -> None:
        job = _job("sanity", ["1"], 60)
        ops = FakeOps(
            {
                "sanity": [
                    self._crash(),
                    {"verdict": "done", "results": [("1", "PASS", 3)]},
                ]
            }
        )
        _queue(tmp_path, [job], ops, max_vms=1).run()
        assert [a["verdict"] for a in job["attempts"]] == ["crash", "done"]

    def test_a_capped_dead_run_with_progress_is_not_requeued(
        self, tmp_path: Path
    ) -> None:
        job = _job("sanity", ["1", "2"], 60)
        job["max_attempts"] = 1
        ops = FakeOps(
            {
                "sanity": [
                    {
                        "verdict": "died",
                        "results": [("1", "PASS", 3)],
                        "unfinished": "2",
                    }
                ]
            }
        )
        _queue(tmp_path, [job], ops, max_vms=1).run()
        assert job["state"] == "failed"
        assert len(job["attempts"]) == 1


class TestResumeKeepsAJudgedAttempt:
    def test_a_capped_attempt_with_a_verdict_stands(
        self, tmp_path: Path
    ) -> None:
        # The runner judged the attempt and died before settling the
        # job: resume must not throw the failure away and run it again.
        job = _job("sanity", ["1"], 60)
        job["max_attempts"] = 1
        job["state"] = "running"
        job["vm"] = "vm1"
        job["attempts"] = [
            {"run_id": "r1", "dest": "jobs/x", "verdict": "done", "rc": 1}
        ]
        q = _queue(tmp_path, [job], FakeOps({}), max_vms=1)
        queue_command.prepare_resume(q)
        assert job["state"] == "done"
        assert [a["verdict"] for a in job["attempts"]] == ["done"]


class RoundOps(SnapOps):
    """Notes how many machines were up at once, and does not deploy the
    shapes in *broken*."""

    broken: frozenset[str] = frozenset()
    most_up = 0

    def create(self, vm: str, shape: str = "single") -> bool:
        ok = super().create(vm, shape)
        self.most_up = max(self.most_up, len(self.vms))
        return ok

    def deploy(self, vm: str, shape: str = "single") -> bool:
        return super().deploy(vm, shape) and shape not in self.broken


class TestARoundsQueue:
    """The queue.json a bisect writes, run as `--resume` runs it."""

    @pytest.fixture(autouse=True)
    def _host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mem_snapshot, "host_problems", lambda: [])
        monkeypatch.setattr(queue_scheduler, "SHAPE_RETRY_SECONDS", 0)

    def _round(
        self,
        tmp_path: Path,
        runs: dict[str, int],
        host: str = "local:vms=2",
        shape: dict[str, Any] | None = None,
        crash: str = "",
    ) -> tuple[sq.Queue, RoundOps]:
        """*runs* of each commit, all passing but the one in *crash*."""
        b = bisect.Bisect(
            tmp_path / "bisect",
            {
                "id": "x",
                "hosts": [],
                "config": {
                    "suite": "sanity",
                    "only": ["1"],
                    "fresh_vm": True,
                    "snapshots": True,
                    "shape": shape or suite_shape.single_default({}),
                },
            },
            True,
        )
        h = bisect_hosts.parse_host(host, 2, "tt-q")
        trees = {sha: f"/wt/{sha}" for sha in runs}
        state, _ = b.make_queue(h, {"n": 1, "runs": runs}, trees)
        ops = RoundOps({j["id"]: [_pass(["1"])] for j in state["jobs"]})
        if crash:
            ops.scripts[crash] = [
                {"verdict": "crash", "results": [], "unfinished": "1"}
            ]
        ops.cfg = state["config"]
        q = sq.Queue(tmp_path, state, ops)
        q.disk = queue_watch.DiskWatch(q, 0)
        q.sleep = lambda s: None
        return q, ops

    def test_every_run_once_on_a_machine_of_its_commit(
        self, tmp_path: Path
    ) -> None:
        q, ops = self._round(
            tmp_path, {"aaaa": 4, "bbbb": 4, "cccc": 4}, crash="bbbb-r1-2"
        )
        q.run()
        assert [len(j["attempts"]) for j in q.jobs()] == [1] * 12
        states = {j["id"]: j["state"] for j in q.jobs()}
        assert states.pop("bbbb-r1-2") == "failed"
        assert set(states.values()) == {"done"}
        for j in q.jobs():
            rec = next(
                r
                for r in q.state["vms"]
                if r["name"] == j["attempts"][0]["vm"]
                and r["created"] <= j["attempts"][0]["started"]
                and j["attempts"][0]["ended"] <= r["destroyed"]
            )
            assert rec["shape"] == j["shape"]
        assert ops.most_up <= 2 and ops.vms == set()
        # Fresh runs: a machine's first mount, or a restore of it.
        assert set(_starts(q.jobs())) == {"snapshot", "restore"}
        assert _starts(q.jobs()).count("snapshot") == len(ops.made)

    def test_a_commit_that_does_not_deploy_stops_no_other(
        self, tmp_path: Path
    ) -> None:
        q, ops = self._round(tmp_path, {"aaaa": 3, "bbbb": 3, "cccc": 3})
        ops.broken = frozenset({"caaaa"})
        q.run()
        done = [j["id"][:4] for j in q.jobs() if j["state"] == "done"]
        assert done == ["bbbb"] * 3 + ["cccc"] * 3
        left = [j for j in q.jobs() if j["state"] == "pending"]
        assert len(left) == 3 and not any(j["attempts"] for j in left)
        log = (tmp_path / queue_base.LOG).read_text()
        assert "caaaa: 3 pending jobs left after create or deploy failed" in log

    def test_clusters_caps_a_cluster_bisect(self, tmp_path: Path) -> None:
        q, ops = self._round(
            tmp_path,
            {"aaaa": 2, "bbbb": 2},
            host="local:vms=4,clusters=1",
            shape=suite_shape.cluster_default({}),
        )
        q.run()
        assert all(j["state"] == "done" for j in q.jobs())
        assert ops.most_up == 1

    def test_an_older_ltvms_round_goes_on(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Its queue.json has no resource target.  What has run stands,
        a run in a guest is followed, and the rest run within vms=."""
        q, ops = self._round(tmp_path, {"aaaa": 3, "bbbb": 3})
        del q.cfg["resource_target"]
        done, going = q.jobs()[:2]
        t = queue_base.now()
        for job, vm in ((done, "tt-q2"), (going, "tt-q1")):
            job["attempts"] = [
                {
                    "n": 1,
                    "vm": vm,
                    "run_id": f"{job['id']}.old",
                    "only": ["1"],
                    "started": t,
                    "ended": None,
                    "verdict": None,
                    "dest": f"jobs/{job['id']}",
                }
            ]
        done["attempts"][0].update(ended=t, verdict="done")
        done["state"] = "done"
        going.update(state="running", vm="tt-q1")
        q.vm_record("tt-q1", 1, "caaaa").update(up=t, result="up")
        ops.vms.add("tt-q1")
        for job in (done, going):
            ops.runs[f"{job['id']}.old"] = ("tt-q1", _pass(["1"]))
        ops.collect("tt-q2", f"{done['id']}.old", q.collector.dest(done, 1))
        q.save()
        monkeypatch.setattr(queue_command, "Ops", lambda cfg, qdir: ops)
        monkeypatch.setattr(queue_watch.QueueWatch, "for_queue", lambda q: None)
        from tests.test_parser_coverage import ltvm

        args = ltvm.build_parser().parse_args(
            ["suite", "queue", "--resume", str(tmp_path)]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        saved = json.loads((tmp_path / queue_base.STATE).read_text())
        assert saved["config"]["resource_target"] == 85
        assert saved["config"]["max_vms"] == 2
        assert [j["state"] for j in saved["jobs"]] == ["done"] * 6
        assert [len(j["attempts"]) for j in saved["jobs"]] == [1] * 6
        started = {w.split()[1] for w, _ in ops.calls if w.startswith("start")}
        assert started == {j["id"] for j in saved["jobs"][2:]}
        assert ops.most_up <= 2
        assert "an older ltvm's queue" in capsys.readouterr().out
