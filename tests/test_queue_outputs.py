"""The suite queue's side of fair share (its hold, --weight, the
registry entry) and the two outputs a scheduler reads: ``ltvm suite
queue --status`` and ``ltvm host capacity``."""

from __future__ import annotations

import argparse
import dataclasses
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ltvm_pkg import (
    admission,
    guest_reclaim,
    host_capacity,
    host_memory,
    mem_packing,
    mem_pool,
    mem_watch,
    queue_base,
    queue_command,
    queue_control,
    queue_ops,
    queue_share,
    suite_shape,
)
from tests.test_suite_queue import FakeOps, _job, _pass, _queue

P = mem_packing.Packing(
    0.5, 4.0, 5.0, mode="pooled", cpu_target=0.85, vcpu_ratio=8.0
)


class ShareOps(FakeOps):
    """FakeOps whose share_yield names another queue for the first
    *holds* asks."""

    def __init__(self, scripts: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__(scripts)
        self.holds = 0
        self.asked = 0
        self.releases = 0
        self.released = 0
        self.waiting_seen: list[bool] = []

    def share_yield(self, shape: str) -> queue_share.QueueUse | None:
        self.asked += 1
        self.waiting_seen.append(
            any(
                q.waiting
                for q in queue_share.running()
                if q.owner == self.owner
            )
        )
        if self.asked <= self.holds:
            return queue_share.QueueUse("x", info={"queue_dir": "/q/other"})
        return None

    def share_release(self, shape: str) -> queue_share.QueueUse | None:
        self.released += 1
        if self.released <= self.releases:
            return queue_share.QueueUse("x", info={"queue_dir": "/q/other"})
        return None


class TestHold:
    def test_held_then_made(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        ops = ShareOps({"sanity": [_pass(["1"])]})
        ops.holds = 2
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        ops.qdir = q.qdir
        q.registration = queue_share.register(ops.owner, q.qdir, 1.0)
        try:
            q.machines.share_hold("tt-q1", "single")
        finally:
            assert q.registration is not None
            q.registration.close()
        assert ops.asked == 3
        # It said it waits while held, and stopped saying so after.
        assert ops.waiting_seen == [False, True, True]
        assert not queue_share.running()
        log = (q.qdir / queue_base.LOG).read_text()
        assert "waiting for /q/other, further below its share" in log
        assert "for fair share" in log

    def test_a_machine_is_given_up_after_its_job(self, tmp_path: Path) -> None:
        jobs = [_job("a", ["1"], 60), _job("b", ["2"], 50)]
        ops = ShareOps({"a": [_pass(["1"])], "b": [_pass(["2"])]})
        ops.releases = 1
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        ops.qdir = q.qdir
        q.registration = queue_share.register(ops.owner, q.qdir, 1.0)
        try:
            q.run()
        finally:
            assert q.registration is not None
            q.registration.close()
        assert all(j["state"] == "done" for j in jobs)
        # The first job's machine was destroyed and made again for the
        # second; with no job left the last ask is not made.
        assert [c for c in ops.calls if c[0] in ("create", "destroy")] == [
            ("create", "tt-q1"),
            ("destroy", "tt-q1"),
            ("create", "tt-q1"),
            ("destroy", "tt-q1"),
        ]
        assert ops.released == 1
        assert (
            "giving its room to /q/other"
            in (q.qdir / queue_base.LOG).read_text()
        )

    def test_no_registration_no_hold(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1"], 60)]
        ops = ShareOps({"sanity": [_pass(["1"])]})
        ops.holds = 5
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.machines.share_hold("tt-q1", "single")
        assert not q.machines.machine_yields("tt-q1", "single")
        assert ops.asked == 0 and ops.released == 0

    def test_children_name_their_machine(self) -> None:
        ops = queue_ops.Ops({"vcpus": 2, "mem": 2048}, Path("/q"))
        seen: dict[str, str] = {}

        class P:
            pid = 1

            def wait(self, timeout: float) -> int:
                return 0

        def popen(argv: list[str], **kw: Any) -> P:
            seen.update(kw["env"])
            return P()

        with (
            patch("subprocess.Popen", side_effect=popen),
            patch.object(queue_ops, "proc_start", return_value="1"),
            patch.object(Path, "mkdir"),
            patch("builtins.open"),
        ):
            ops._ltvm("tt-cl1", ["cluster", "create", "tt-cl1"], 10)
        assert seen[queue_share.MACHINE_ENV] == "tt-cl1"
        assert seen["LTVM_OWNER_ID"] == "suite-queue:/q"


class TestWeight:
    def test_weight_goes_in_the_config(self) -> None:
        assert queue_command._weight_arg(None) == 1.0
        assert queue_command._weight_arg(2.5) == 2.5
        with pytest.raises(SystemExit):
            queue_command._weight_arg(0)


def _state(t: float) -> dict[str, Any]:
    """A queue 10 minutes in: one job done (a failure in it), one
    running half way, two waiting (one on a cluster), one given up."""
    single = suite_shape.single_default({"vcpus": 4, "mem": 2048})
    cluster = suite_shape.cluster_default({"vcpus": 4, "mem": 2048})
    jobs = [
        _job("a.1", ["1"], 600),
        _job("a.2", ["2"], 1200),
        _job("a.3", ["3"], 900),
        _job("b.1", ["1"], 1800),
        _job("c.1", ["1"], 600),
    ]
    jobs[0]["state"] = "done"
    jobs[0]["attempts"] = [
        {"started": t - 600, "ended": t - 1, "counts": {"PASS": 4, "FAIL": 1}}
    ]
    jobs[1]["state"] = "running"
    jobs[1]["attempts"] = [{"started": t - 600, "ended": None}]
    jobs[3]["shape"] = "cl"
    jobs[3]["kind"] = "cluster"
    jobs[4]["state"] = "failed"
    return {
        "config": {
            "prefix": "q",
            "max_vms": 4,
            "vcpus": 4,
            "mem": 2048,
            "weight": 2.0,
            "target_minutes": 40,
            "shapes": {"single": single, "cl": cluster},
            "owner": "suite-queue:/q",
        },
        "jobs": jobs,
        "vms": [
            {
                "name": "q1",
                "kind": "single",
                "nodes": 1,
                "booted": 1,
                "destroyed": None,
            },
            {
                "name": "q2",
                "kind": "single",
                "nodes": 1,
                "booted": 1,
                "destroyed": None,
            },
            {
                "name": "q3",
                "kind": "single",
                "nodes": 1,
                "booted": None,
                "destroyed": None,
            },
            {
                "name": "q-cl1",
                "kind": "cluster",
                "nodes": 4,
                "booted": 1,
                "destroyed": None,
            },
            {
                "name": "q4",
                "kind": "single",
                "nodes": 1,
                "booted": 1,
                "destroyed": 5,
            },
        ],
        "started": t - 600,
        "finished": None,
    }


class TestStatus:
    def test_counts_work_and_finish(self, tmp_path: Path) -> None:
        t = 10000.0
        with patch.object(queue_control, "runner_alive", return_value=True):
            st = queue_control.queue_status(tmp_path, _state(t), t)
        assert st["jobs"] == {
            "total": 5,
            "done": 1,
            "running": 1,
            "waiting": 2,
            "failed": 1,
        }
        assert st["subtests"] == {"pass": 4, "fail": 1, "skip": 0}
        assert st["machines"] == {"single": 2, "cluster": 1, "vms": 6}
        # Single: 600 s left of a.2 and 900 of a.3; cluster: 1800 s on
        # four nodes.
        assert st["work_left"] == {
            "vm_minutes": round((1500 + 4 * 1800) / 60, 1),
            "single_minutes": 25.0,
            "cluster_minutes": 30.0,
        }
        # Two VMs share 1500 s, but a.3 alone is 900; the cluster's job
        # is 1800.
        assert st["eta_s"] == 1800
        assert st["eta"] == t + 1800
        assert st["weight"] == 2.0
        assert st["target_minutes"] == 40
        # 30 minutes left of the target: the cluster job fits only just.
        assert st["machines_for_target"] == {"single": 1, "cluster": None}
        assert st["owner"] == "suite-queue:/q"

    def test_paused_time_is_not_progress(self, tmp_path: Path) -> None:
        t = 10000.0
        state = _state(t)
        state["jobs"][1]["attempts"][0]["paused_s"] = 300
        with patch.object(queue_control, "runner_alive", return_value=True):
            st = queue_control.queue_status(tmp_path, state, t)
        assert st["work_left"]["single_minutes"] == 30.0

    def test_no_machine_of_a_kind_no_eta(self, tmp_path: Path) -> None:
        t = 10000.0
        state = _state(t)
        state["vms"] = [v for v in state["vms"] if v["kind"] == "single"]
        with patch.object(queue_control, "runner_alive", return_value=True):
            st = queue_control.queue_status(tmp_path, state, t)
        assert st["eta_s"] is None

    def test_a_stopped_queue(self, tmp_path: Path) -> None:
        st = queue_control.queue_status(tmp_path, _state(10000.0), 10000.0)
        assert st["running"] is False
        assert st["eta_s"] is None
        assert "machines_for_target" not in st

    def test_runner_alive(self, tmp_path: Path) -> None:
        assert not queue_base.runner_alive(tmp_path)
        held = queue_base._lock(tmp_path)
        try:
            assert queue_base.runner_alive(tmp_path)
        finally:
            held.close()
        assert not queue_base.runner_alive(tmp_path)

    def test_the_command(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        qdir = tmp_path / "q"
        qdir.mkdir()
        (qdir / queue_base.STATE).write_text(
            json.dumps(_state(queue_base.now()))
        )
        assert queue_control.cmd_queue_status(str(qdir), True) == 0
        one = json.loads(capsys.readouterr().out)
        assert one["queue_dir"] == str(qdir)
        # With no DIR: every queue in the registry.
        held = queue_share.register("suite-queue:/q", qdir, 2.0)
        try:
            assert queue_control.cmd_queue_status("", True) == 0
            many = json.loads(capsys.readouterr().out)
            assert [m["queue_dir"] for m in many] == [str(qdir)]
            assert queue_control.cmd_queue_status("", False) == 0
            text = capsys.readouterr().out
            assert "1 done, 1 running, 2 waiting, 1 failed" in text
        finally:
            assert held is not None
            held.close()
        assert queue_control.cmd_queue_status("", False) == 0
        assert "no suite queue" in capsys.readouterr().out

    def test_status_goes_through_the_queue_command(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        qdir = tmp_path / "q"
        qdir.mkdir()
        (qdir / queue_base.STATE).write_text(
            json.dumps(_state(queue_base.now()))
        )
        args = argparse.Namespace(json=True, status=str(qdir))
        assert queue_command.cmd_suite_queue(args) == 0
        assert json.loads(capsys.readouterr().out)["jobs"]["total"] == 5


def _guest(name: str, owner: str = "", evict: bool = False) -> mem_pool.Guest:
    return mem_pool.Guest(name, 2048, 900, evictable=evict, owner=owner)


class TestCapacity:
    def test_admit_counts(self) -> None:
        room = mem_pool.plan(20000, 2048, [], [], [], P, True)
        got = host_capacity.admit_counts(room, [], [], P, 2048, 4, 32, None, 0)
        # 17952 MiB of room: an evictable guest counts at 0.46 of 2048
        # and shares the margin, an ordinary one at its 0.86 peak.
        assert got["single"] == 17952 // 1762
        assert got["node"] == 17952 // 1618
        assert got["queue_single"] > got["single"]
        assert got["queue_node"] > got["queue_single"]

    def test_admit_counts_by_cpu(self) -> None:
        room = mem_pool.plan(10**6, 2048, [], [], [], P, True)
        got = host_capacity.admit_counts(room, [], [], P, 2048, 4, 32, 0.5, 100)
        # 0.85 of 32 CPUs less 16 busy leaves 11.2: 15 guests at 0.72.
        assert got["queue_single"] == 15
        assert got["queue_node"] == 18
        # Ordinary guests only meet the vCPU ceiling: 8 x 32 less 100.
        assert got["single"] == (256 - 100) // 4

    def test_report(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        guests = [
            _guest("a1", "suite-queue:/a", True),
            _guest("a2", "suite-queue:/a", True),
            dataclasses.replace(_guest("dev", "me"), age=600, swapped=70),
        ]
        tenants = [mem_pool.Tenant("build x", "build", 1000, 3000)]
        held = queue_share.register("suite-queue:/a", Path("/a"), 1.0)
        held_b = queue_share.register("suite-queue:/b", Path("/b"), 3.0)
        try:
            with (
                patch.object(mem_packing, "settings", return_value=P),
                patch(
                    "ltvm_pkg.host_memory.live_memory",
                    return_value=host_memory.LiveMemory(40000),
                ),
                patch.object(mem_packing, "psi_some_avg10", return_value=0.0),
                patch.object(mem_packing, "cpu_busy", return_value=0.25),
                patch.object(mem_packing, "host_cpus", return_value=32),
                patch(
                    "ltvm_pkg.admission.pooled_inputs",
                    return_value=(guests, tenants, True),
                ),
                patch(
                    "ltvm_pkg.host_memory._read_meminfo_mb", return_value=65536
                ),
                patch("ltvm_pkg.admission._running_vms", return_value=[]),
                patch.object(mem_pool, "ksm_counters", return_value={"run": 1}),
            ):
                r = host_capacity.report()
        finally:
            for h in (held, held_b):
                assert h is not None
                h.close()
        assert r["version"] == 1 and r["packing"] == "pooled"
        m = r["memory"]
        assert m["available_mb"] == 40000
        assert m["reserve_mb"] == 4096
        assert m["evictable"]["count"] == 2
        assert (m["fixed"]["count"], m["fixed"]["settled"]) == (1, 1)
        assert m["fixed"]["swapped_mb"] == 70
        assert 0 < m["swing_mb"] <= m["margin_mb"]
        assert m["swing_of"] == "vm dev"
        # The line adds up.
        assert m["free_to_admit_mb"] == (
            40000 - 4096 - m["growth_mb"] - m["margin_mb"]
        )
        assert m["builds"] == {"count": 1, "held_mb": 1000, "counted_mb": 4000}
        assert m["admittable_mb"] == m["free_to_admit_mb"] + sum(
            m[k]["counted_mb"]
            for k in ("evictable", "fixed", "builds", "other_qemus")
        )
        assert r["ksm"]["merging"] is True
        assert r["cpu"]["busy"] == 0.25
        assert r["cpu"]["free_cpus"] == round(0.85 * 32 - 8, 1)
        assert set(r["admit_now"]) == {
            "mem_mb",
            "vcpus",
            "queue_single",
            "queue_node",
            "single",
            "node",
        }
        qs = {q["owner"]: q for q in r["queues"]}
        assert qs["suite-queue:/a"]["guests"] == 2
        assert qs["suite-queue:/a"]["share"] == 0.25
        assert qs["suite-queue:/b"]["share"] == 0.75
        assert qs["suite-queue:/b"]["guests"] == 0
        # The CPU the queues share: the target, less what the host
        # burns beyond the queues' two guests.
        assert r["queue_capacity"]["cpus"] == round(
            0.85 * 32 - (8 - 2 * 0.72), 1
        )
        host_capacity.print_report(r)
        text = capsys.readouterr().out
        assert f"{m['growth_mb']} MiB for what runs to grow" in text
        assert f"room for vm dev to take {m['swing_mb']} MiB more" in text
        assert "and 70 MiB in swap, counted at" in text

    @pytest.mark.parametrize("reclaim", [True, False])
    def test_report_counts_a_new_guest_as_admission_does(
        self, reclaim: bool
    ) -> None:
        live = host_memory.LiveMemory(40000)
        with (
            patch.object(mem_packing, "settings", return_value=P),
            patch.object(host_memory, "live_memory", return_value=live),
            patch.object(mem_packing, "psi_some_avg10", return_value=0.0),
            patch.object(mem_packing, "cpu_busy", return_value=None),
            patch.object(mem_packing, "host_cpus", return_value=1000),
            patch.object(
                admission, "pooled_inputs", return_value=([], [], True)
            ),
            patch.object(host_memory, "_read_meminfo_mb", return_value=65536),
            patch.object(admission, "_running_vms", return_value=[]),
            patch.object(mem_pool, "ksm_counters", return_value={"run": 1}),
            patch.object(mem_watch, "evictable", return_value=True),
            patch.object(guest_reclaim, "expected", return_value=reclaim),
        ):
            n = host_capacity.report(mem=2048)["admit_now"]["queue_single"]

            def admits(count: int) -> bool:
                pool, _ = admission.pooled_room(
                    [2048] * count, False, "", P, live, reclaim=reclaim
                )
                return pool.fits

            assert admits(n) and not admits(n + 1)

    def test_not_pooled(self) -> None:
        with patch.object(mem_packing, "settings", return_value=None):
            r = host_capacity.report()
        assert r["error"] and r["packing"] == "reserved"
