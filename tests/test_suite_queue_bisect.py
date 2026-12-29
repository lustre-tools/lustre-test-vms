"""suite_queue's two hooks for ltvm bisect: a shape's own Lustre tree,
and a job's cap on its attempts."""

from __future__ import annotations

from pathlib import Path

import pytest

from ltvm_pkg import queue_command, suite_shape
from ltvm_pkg import suite_queue as sq
from tests.test_suite_queue import FakeOps, _job, _queue


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))


def _ops(shapes: dict) -> sq.Ops:
    cfg = {"lustre_tree": "/queue/tree", "shapes": shapes}
    return sq.Ops(cfg, Path("/nonexistent"))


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
