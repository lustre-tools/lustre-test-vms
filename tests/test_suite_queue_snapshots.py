"""suite_queue --snapshots: each machine mounts once, saves a memory
snapshot of the mount, and restores it before every later job.  ltvm and
the guest are replaced by SnapOps (FakeOps with snapshot, restore and
mount); nothing real is touched."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ltvm_pkg import (
    disk_floor,
    disk_reserve,
    mem_snapshot,
    queue_base,
    queue_command,
    queue_ops,
    queue_plan,
    queue_summary,
    queue_watch,
    run_record,
    suite_shape,
)
from ltvm_pkg import suite_queue as sq
from tests.test_suite_queue import FakeOps, _job, _pass, _queue
from tests.test_suite_queue_control import _statvfs

G = disk_floor.GIB


class SnapOps(FakeOps):
    """FakeOps whose machines can be snapshotted and restored.  A mount
    run always passes and leaves a settings sample.  restore_fails is a
    list of outcomes for the next restores: "refused" (nothing stopped)
    or "stopped" (the nodes are left stopped)."""

    def __init__(self, scripts: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__(scripts)
        self.refusal: str | None = None
        self.snapshot_fails = False
        self.restore_fails: list[str] = []
        self.stopped: set[str] = set()
        self.mount_fails = False

    def snapshot_refusal(self, name: str, shape: str) -> str | None:
        return self.refusal

    def mount(self, vm: str, job: dict[str, Any], run_id: str) -> None:
        self._call("mount", vm)
        verdict = "died" if self.mount_fails else "done"
        self.runs[run_id] = (vm, {"verdict": verdict, "results": []})

    def collect(self, vm: str, run_id: str, dest: Path) -> bool:
        if ".mount." in run_id:
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "state.start").write_text("{}\n")
            return True
        return super().collect(vm, run_id, dest)

    def snapshot(self, name: str, shape: str) -> dict[str, Any] | None:
        self._call("snapshot", name)
        if self.snapshot_fails:
            return None
        return {"tag": queue_ops.SNAPSHOT_TAG, "bytes": 2 * G, "timings": {}}

    def restore(self, name: str, shape: str) -> dict[str, Any] | None:
        self._call("restore", name)
        if self.restore_fails:
            how = self.restore_fails.pop(0)
            if how == "stopped":
                self.stopped.add(name)
            return None
        self.stopped.discard(name)
        return {"tag": queue_ops.SNAPSHOT_TAG, "timings": {"total_s": 3.0}}

    def run_states(self, name: str, shape: str) -> dict[str, str]:
        if name in self.stopped or name not in self.vms:
            return {}
        return {name: "running"}

    def destroy(self, vm: str, shape: str = "single") -> bool:
        self.stopped.discard(vm)
        return super().destroy(vm, shape)


def _steps(ops: FakeOps) -> list[str]:
    """What happened to machines, in order, without the VM names."""
    keep = ("create", "mount", "snapshot", "restore", "destroy", "start")
    out = []
    for what, _vm in ops.calls:
        if what.split()[0] in keep:
            out.append(what)
    return out


def _starts(jobs: list[dict[str, Any]]) -> list[str]:
    return [a["start"]["from"] for j in jobs for a in j["attempts"]]


def _run(
    tmp_path: Path, jobs: list[dict[str, Any]], ops: SnapOps, **cfg: Any
) -> sq.Queue:
    q = _queue(tmp_path, jobs, ops, max_vms=1, snapshots=True, **cfg)
    q.run()
    return q


class TestSnapshotStarts:
    def test_one_mount_then_a_restore_before_each_later_job(
        self, tmp_path: Path
    ) -> None:
        jobs = [
            _job("sanity.1of1", ["1"], 600),
            _job("sanityn.1of2", ["1"], 550),
            _job("sanity-dom.1of1", ["2"], 500),
        ]
        ops = SnapOps({j["id"]: [_pass(j["tests"])] for j in jobs})
        q = _run(tmp_path, jobs, ops)
        assert _steps(ops) == [
            "create",
            "mount",
            "snapshot",
            "start sanity.1of1",
            "restore",
            "start sanityn.1of2",
            "restore",
            "start sanity-dom.1of1",
            "destroy",
        ]
        # Every job runs on the mount, another suite's too.
        assert [
            w.split()[1] for w, _ in ops.calls if w.startswith("reuse")
        ] == [
            "sanity.1of1",
            "sanityn.1of2",
            "sanity-dom.1of1",
        ]
        assert _starts(jobs) == ["snapshot", "restore", "restore"]
        base = q.state["vms"][0]["snapshot"]["base"]
        assert base and (tmp_path / base).is_file()
        assert all(a["state_base"] == base for j in jobs for a in j["attempts"])
        summary = queue_summary.summarize(tmp_path, q.state)
        assert summary["snapshots"]["starts"] == {"restore": 2, "snapshot": 1}
        assert summary["snapshots"]["restores"] == 2

    def test_a_kept_mount_is_used_rather_than_restored(
        self, tmp_path: Path
    ) -> None:
        jobs = [
            _job("sanity.1of2", ["1"], 600),
            _job("sanityn.1of1", ["1"], 550),
            _job("sanity.2of2", ["2"], 500),
        ]
        ops = SnapOps({j["id"]: [_pass(j["tests"])] for j in jobs})
        _run(tmp_path, jobs, ops)
        assert _steps(ops) == [
            "create",
            "mount",
            "snapshot",
            "start sanity.1of2",
            "start sanity.2of2",
            "restore",
            "start sanityn.1of1",
            "destroy",
        ]
        assert _starts(jobs) == ["snapshot", "restore", "mounted"]

    def test_a_failed_job_is_followed_by_a_restore(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("sanity.fail", ["1"], 600), _job("sanity.2", ["2"], 500)]
        ops = SnapOps(
            {
                "sanity.fail": [
                    {"verdict": "done", "results": [("1", "FAIL", 3)]}
                ],
                "sanity.2": [_pass(["2"])],
            }
        )
        _run(tmp_path, jobs, ops)
        assert _starts(jobs) == ["snapshot", "restore"]
        assert [w for w, _ in ops.calls].count("create") == 1

    def test_a_crash_restores_rather_than_remakes(self, tmp_path: Path) -> None:
        jobs = [_job("sanity", ["1", "2"], 600)]
        ops = SnapOps(
            {
                "sanity": [
                    {
                        "verdict": "crash",
                        "results": [("1", "PASS", 3)],
                        "unfinished": "2",
                    },
                    _pass(["2"]),
                ]
            }
        )
        _run(tmp_path, jobs, ops)
        assert [w for w, _ in ops.calls].count("create") == 1
        assert "save_crash" in [w for w, _ in ops.calls]
        assert _starts(jobs) == ["snapshot", "restore"]
        assert jobs[0]["state"] == "done"

    def test_a_fresh_job_runs_on_a_restored_machine(
        self, tmp_path: Path
    ) -> None:
        jobs = [
            _job("sanity.51f", ["51f"], 600),
            _job("sanity.64", ["64"], 300),
        ]
        for j in jobs:
            j["fresh"] = True
        ops = SnapOps({j["id"]: [_pass(j["tests"])] for j in jobs})
        _run(tmp_path, jobs, ops)
        # Without snapshots the second needs a VM of its own.
        assert [w for w, _ in ops.calls].count("create") == 1
        assert _starts(jobs) == ["snapshot", "restore"]

    def test_fresh_jobs_of_one_suite_restore_every_time(
        self, tmp_path: Path
    ) -> None:
        # As ltvm bisect queues the repeats of one commit: a passing run
        # leaves its mount, but a fresh job never takes it.
        jobs = [_job(f"sanity.r{i}", ["1"], 600 - i) for i in range(3)]
        for j in jobs:
            j["fresh"] = True
        ops = SnapOps({j["id"]: [_pass(j["tests"])] for j in jobs})
        _run(tmp_path, jobs, ops)
        assert [w for w, _ in ops.calls].count("create") == 1
        assert _starts(jobs) == ["snapshot", "restore", "restore"]

    def test_fresh_jobs_without_a_snapshot_get_new_machines(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job(f"sanity.r{i}", ["1"], 600 - i) for i in range(2)]
        for j in jobs:
            j["fresh"] = True
        ops = SnapOps({j["id"]: [_pass(j["tests"])] for j in jobs})
        ops.refusal = "local NVMe disks"
        _run(tmp_path, jobs, ops)
        assert [w for w, _ in ops.calls].count("create") == 2
        assert _starts(jobs) == ["format", "format"]

    def test_another_environment_formats(self, tmp_path: Path) -> None:
        jobs = [_job("sanity.1", ["1"], 600), _job("sanity.2", ["2"], 500)]
        jobs[1]["env"] = ["SHARED_KEY=true"]
        ops = SnapOps({j["id"]: [_pass(j["tests"])] for j in jobs})
        _run(tmp_path, jobs, ops)
        assert _starts(jobs) == ["snapshot", "format"]
        assert "restore" not in [w for w, _ in ops.calls]

    def test_without_the_flag_nothing_changes(self, tmp_path: Path) -> None:
        jobs = [_job("sanity.1", ["1"], 600), _job("sanityn.1", ["1"], 500)]
        ops = SnapOps({j["id"]: [_pass(j["tests"])] for j in jobs})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        calls = [w for w, _ in ops.calls]
        assert not {"mount", "snapshot", "restore"} & set(calls)
        assert _starts(jobs) == ["format", "format"]
        assert "snapshots" not in queue_summary.summarize(tmp_path, q.state)


class TestFallbacks:
    def test_a_refused_machine_formats(self, tmp_path: Path) -> None:
        jobs = [_job("sanity.1", ["1"], 600), _job("sanityn.1", ["1"], 500)]
        ops = SnapOps({j["id"]: [_pass(j["tests"])] for j in jobs})
        ops.refusal = "a shmrdma device"
        q = _run(tmp_path, jobs, ops)
        assert _starts(jobs) == ["format", "format"]
        assert "mount" not in [w for w, _ in ops.calls]
        assert q.state["vms"][0]["snapshot_off"] == "a shmrdma device"
        log = (tmp_path / queue_base.LOG).read_text()
        assert "no memory snapshot (a shmrdma device)" in log

    def test_a_failed_snapshot_keeps_the_new_mount_once(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("sanity.1", ["1"], 600), _job("sanityn.1", ["1"], 500)]
        ops = SnapOps({j["id"]: [_pass(j["tests"])] for j in jobs})
        ops.snapshot_fails = True
        _run(tmp_path, jobs, ops)
        assert _starts(jobs) == ["mounted", "format"]

    def test_a_failed_mount_formats(self, tmp_path: Path) -> None:
        jobs = [_job("sanity.1", ["1"], 600)]
        ops = SnapOps({"sanity.1": [_pass(["1"])]})
        ops.mount_fails = True
        _run(tmp_path, jobs, ops)
        assert _starts(jobs) == ["format"]
        assert jobs[0]["attempts"][0]["start"]["mount_failed"]

    def test_a_refused_restore_cleans_up_and_formats(
        self, tmp_path: Path
    ) -> None:
        jobs = [
            _job("sanity.1", ["1"], 600),
            _job("sanityn.1", ["1"], 500),
            _job("sanity-dom.1", ["2"], 400),
        ]
        ops = SnapOps({j["id"]: [_pass(j["tests"])] for j in jobs})
        ops.restore_fails = ["refused"]
        _run(tmp_path, jobs, ops)
        # The job the restore failed for formats; so does the next, by
        # the rule without snapshots (another suite than the last).
        assert _starts(jobs) == ["snapshot", "format", "format"]
        assert [w for w, _ in ops.calls].count("restore") == 1
        assert jobs[1]["attempts"][0]["start"]["restore_failed"]

    def test_a_restore_that_stops_the_machine_remakes_it(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("sanity.1", ["1"], 600), _job("sanityn.1", ["1"], 500)]
        ops = SnapOps({j["id"]: [_pass(j["tests"])] for j in jobs})
        ops.restore_fails = ["stopped"]
        _run(tmp_path, jobs, ops)
        assert [w for w, _ in ops.calls].count("create") == 2
        # Not counted against the job: one attempt, on the new machine.
        assert len(jobs[1]["attempts"]) == 1
        assert jobs[1]["state"] == "done"
        assert _starts(jobs) == ["snapshot", "snapshot"]

    def test_repeated_lost_restores_turn_the_shape_off(
        self, tmp_path: Path
    ) -> None:
        jobs = [
            _job("a.1", ["1"], 600),
            _job("b.1", ["1"], 500),
            _job("c.1", ["1"], 400),
            _job("d.1", ["1"], 300),
        ]
        ops = SnapOps({j["id"]: [_pass(j["tests"])] for j in jobs})
        ops.restore_fails = ["stopped", "stopped"]
        q = _run(tmp_path, jobs, ops)
        assert all(j["state"] == "done" for j in jobs)
        assert q.mounts.snap_off == {"single": "2 snapshots or restores failed"}
        assert _starts(jobs)[-1] == "format"


class TestPlanAndRoom:
    def test_snapshot_environment_on_eligible_machines(
        self, tmp_path: Path
    ) -> None:
        from ltvm_pkg.whpx import SNAPSHOT_QUEUE_ENV

        cfg = {"vcpus": 2, "mem": 1024, "snapshots": True}
        assert queue_ops.Ops(cfg, tmp_path)._snapshot_env("single") == {
            SNAPSHOT_QUEUE_ENV: "1"
        }
        assert (
            queue_ops.Ops(
                {**cfg, "create_opts": ["--ost-pi"]}, tmp_path
            )._snapshot_env("single")
            == {}
        )
        assert (
            queue_ops.Ops({**cfg, "snapshots": False}, tmp_path)._snapshot_env(
                "single"
            )
            == {}
        )

    def test_shapes_it_cannot_save(self) -> None:
        cfg: dict[str, Any] = {"vcpus": 2, "mem": 3072}
        single = {"kind": "single", "mdts": 1, "osts": 2}
        assert suite_shape.snapshot_shape_refusal(cfg, single) is None
        assert "failover" in str(
            suite_shape.snapshot_shape_refusal(
                cfg, {**single, "failover": True}
            )
        )
        assert suite_shape.snapshot_shape_refusal(
            {**cfg, "keep_mounted": False}, single
        )
        for opt, what in (
            ("--nic=passthrough:0000:01:00.0", "passthrough"),
            ("--ost-pi=type1", "NVMe PI"),
            ("--p2pmem", "p2pmem"),
        ):
            why = suite_shape.snapshot_shape_refusal(
                {**cfg, "create_opts": [opt]}, single
            )
            assert why and what in why

    def test_the_plan_says_which_shapes(self) -> None:
        cfg: dict[str, Any] = {
            "vcpus": 2,
            "mem": 3072,
            "snapshots": True,
            "shapes": {
                "single": {"kind": "single", "mdts": 1, "osts": 2},
                "fo": {"kind": "cluster", "failover": True},
            },
        }
        lines = queue_plan.snapshot_lines(cfg, ["fo", "single"])
        assert "snapshots: single mount once" in lines[0]
        assert lines[1].startswith("snapshots: not for fo (failover")
        assert (
            queue_plan.snapshot_lines({**cfg, "snapshots": False}, ["single"])
            == []
        )

    def test_snapshot_counts_overrides_and_nvme_once(
        self, tmp_path: Path
    ) -> None:
        q = _queue(
            tmp_path,
            [],
            SnapOps({}),
            snapshots=True,
            create_opts=[
                "--disk-size=2G",
                "--mdt-disks=0",
                "--ost-disks=2",
                "--nvme=1G",
            ],
        )
        watch = queue_watch.DiskWatch(q, 15 * G)
        assert watch.snapshot_room("tt-q1", "single")[1] == 6 * G
        q.cfg["create_opts"].append("--disk-prealloc=full")
        assert watch.snapshot_room("tt-q1", "single")[1] == 8 * G

    def test_the_snapshot_is_reserved_with_the_machine(
        self, tmp_path: Path
    ) -> None:
        q = _queue(tmp_path, [], SnapOps({}), snapshots=True, disk_size="2G")
        # 3G of root, 6G of data, and a snapshot of 3G RAM plus 6G.
        q.disk = queue_watch.DiskWatch(
            q, 15 * G, statvfs=_statvfs({"/": 33 * G})
        )
        q.vm_record("tt-q1", 1)
        q.vm_record("tt-q2", 2)
        assert q.disk.admit("tt-q1", "single").ok
        assert not q.disk.admit("tt-q2", "single").ok
        res = q.disk.reservation
        assert res is not None
        (m,) = json.loads(res.path.read_text())["machines"]
        assert m["snap"] == 3072 * disk_floor.MIB + 6 * G
        assert m["snap_dir"] == str(
            mem_snapshot.scope_dir(mem_snapshot.VM, "tt-q1")
        )
        q.disk.stop()


class TestReservedSnapshots:
    def test_a_machines_snapshot_files_count_against_it(
        self, tmp_path: Path
    ) -> None:
        snap_dir = tmp_path / "snaps" / "vm-x1"
        snap_dir.mkdir(parents=True)
        (snap_dir / "t").mkdir()
        (snap_dir / "t" / "x1.ram").write_bytes(b"x" * 8192)
        m = disk_reserve.Machine(
            "x1", ("x1",), tmp_path, 0, tmp_path, 0, snap_dir, 10 * G
        )
        assert disk_reserve.Machine.of(m.as_dict()) == m
        assert (snap_dir, 10 * G) in m.new()
        r = disk_reserve.Reservation(tmp_path, "me")
        r.set([m])
        try:
            s = disk_reserve.scan(
                tmp_path,
                nodes_of=lambda n: disk_reserve.NodeDisks(True, [], []),
            )
        finally:
            r.release()
        (row,) = [x for x in s.running if x[0] == snap_dir]
        assert row[1] == 10 * G
        assert row[2] == [snap_dir / "t" / "x1.ram"]

    def test_an_old_record_reads_without_a_snapshot(self) -> None:
        m = disk_reserve.Machine.of(
            {
                "name": "x",
                "nodes": ["x"],
                "root_dir": "/a",
                "root": 1,
                "data_dir": "/b",
                "data": 2,
            }
        )
        assert m is not None and m.snap_dir is None and m.snap == 0
        assert "snap" not in m.as_dict()


class TestRecord:
    def test_note_adds_to_a_record(self, tmp_path: Path) -> None:
        run_record.note(tmp_path, "start", {"from": "restore"})
        assert not (tmp_path / run_record.RECORD).exists()
        (tmp_path / run_record.RECORD).write_text('{"schema": 1}')
        run_record.note(tmp_path, "start", {"from": "restore"})
        assert run_record.load(tmp_path) == {
            "schema": 1,
            "start": {"from": "restore"},
        }

    def test_a_retry_that_started_otherwise_is_a_difference(self) -> None:
        a = {"start": {"from": "snapshot"}}
        b = {"start": {"from": "restore"}}
        assert run_record.diff(a, b) == ["start: snapshot -> restore"]
        assert run_record.diff(a, a) == []

    def test_the_queue_writes_how_a_job_started(self, tmp_path: Path) -> None:
        jobs = [_job("sanity.1", ["1"], 600), _job("sanityn.1", ["1"], 500)]
        scripts = {j["id"]: [_pass(j["tests"])] for j in jobs}
        for j in jobs:
            scripts[j["id"]][0]["record"] = {"schema": 1}
        ops = SnapOps(scripts)
        _run(tmp_path, jobs, ops)
        recs = [
            run_record.load(tmp_path / j["attempts"][0]["dest"]) for j in jobs
        ]
        assert [r and r["start"]["from"] for r in recs] == [
            "snapshot",
            "restore",
        ]


class TestResumeOnAHostWithout:
    def test_snapshots_go_off_with_a_note(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        from tests.test_parser_coverage import ltvm

        (tmp_path / queue_base.STATE).write_text(
            json.dumps({"config": {"snapshots": True}, "jobs": []})
        )
        logged: list[str] = []
        seen: list[dict[str, Any]] = []

        def init(
            self: sq.Queue, qdir: Path, state: dict, ops: queue_ops.Ops, j: bool
        ) -> None:
            self.ops = ops
            self.log = logged.append  # type: ignore[method-assign]

        def run(queue: sq.Queue, held: Any) -> int:
            seen.append(queue.ops.cfg)
            return 0

        monkeypatch.setattr(queue_command, "_lock", lambda d: None)
        monkeypatch.setattr(queue_command, "prepare_resume", lambda queue: None)
        monkeypatch.setattr(queue_command, "_run", run)
        monkeypatch.setattr(sq.Queue, "__init__", init)
        monkeypatch.setattr(
            mem_snapshot, "host_problems", lambda: ["no rootless VMs"]
        )
        args = ltvm.build_parser().parse_args(
            ["suite", "queue", "--resume", str(tmp_path)]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        assert seen[0]["snapshots"] is False
        assert any("snapshots: off (no rootless VMs)" in m for m in logged)
