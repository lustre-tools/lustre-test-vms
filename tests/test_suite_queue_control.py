"""suite_queue: limits changed while the runner runs (--set), the free
disk floor (disk_floor, DiskWatch), a full filesystem (ENOSPC), QEMU's
io-error pause, and stopping the runner (--stop)."""

from __future__ import annotations

import argparse
import errno
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import disk_floor as qd
from ltvm_pkg import (
    queue_base,
    queue_command,
    queue_control,
    queue_machines,
    queue_ops,
    queue_watch,
    suite_schedule,
    vm_state,
)
from ltvm_pkg import suite_queue as sq
from ltvm_pkg.queue_job import Job, read_state
from tests.test_suite_queue import FakeOps, _job, _pass, _queue

G = qd.GIB


class HookOps(FakeOps):
    """FakeOps that calls on_start(n) as job n starts, before the
    hold_starts wait, and reports disk files and run states."""

    def __init__(self, scripts: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__(scripts)
        self.on_start: Any = None
        self.states: dict[str, dict[str, str]] = {}
        self.conts: list[str] = []
        self.collect_errors: list[OSError] = []

    def start(
        self, vm: str, job: Job, run_id: str, reuse: bool = False
    ) -> None:
        if self.on_start is not None:
            with self.lock:
                n = sum(1 for w, _ in self.calls if w.startswith("start"))
            self.on_start(n + 1, vm)
        super().start(vm, job, run_id, reuse)

    def collect(self, vm: str, run_id: str, dest: Path) -> bool:
        if self.collect_errors:
            raise self.collect_errors.pop(0)
        return super().collect(vm, run_id, dest)

    def disk_files(
        self, name: str, shape: str
    ) -> tuple[list[Path], list[Path]]:
        return [], []

    def run_states(self, name: str, shape: str) -> dict[str, str]:
        return dict(self.states.get(name, {}))

    def cont_node(self, node: str) -> bool:
        self.conts.append(node)
        for states in self.states.values():
            if node in states:
                states[node] = "running"
        return True


def _starts(ops: FakeOps) -> list[tuple[str, str]]:
    return [(w.split()[1], vm) for w, vm in ops.calls if w.startswith("start")]


def _write_control(qdir: Path, **values: Any) -> None:
    (qdir / queue_base.CONTROL).write_text(json.dumps(values))


def _taken(q: sq.Queue, **values: Any) -> None:
    """Wait until the running queue has taken the limits of the control
    file.

    Only its dispatcher may take them, between two looks at the pending
    jobs.  From another thread the new limit could come between its
    measuring the room, under the old one, and its choosing a job for
    that room: it then made a machine over the limit.
    """
    deadline = time.monotonic() + 60
    while (
        any(q.cfg[key] != value for key, value in values.items())
        or q.scheduler.resource_dirty
    ):
        assert time.monotonic() < deadline
        q.changed.set()
        time.sleep(0.01)


def _log(qdir: Path) -> str:
    try:
        return (qdir / queue_base.LOG).read_text()
    except FileNotFoundError:
        return ""


# -- disk_floor ---------------------------------------------------------


class TestSizes:
    @pytest.mark.parametrize(
        "text,want",
        [
            ("15G", 15 * G),
            ("500M", 500 * qd.MIB),
            ("1T", 1 << 40),
            ("2", 2 * G),
        ],
    )
    def test_parse(self, text: str, want: int) -> None:
        assert qd.parse_size(text) == want

    def test_bad(self) -> None:
        with pytest.raises(qd.SizeError):
            qd.parse_size("lots")

    def test_floor_from_queue_then_site_then_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert qd.floor_of({}) == qd.DEFAULT_FLOOR
        site = tmp_path / "ltvm.conf"
        site.write_text("[storage]\nvm_free_floor = 40G\n")
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(site))
        assert qd.floor_of({}) == 40 * G
        assert qd.floor_of({"disk_floor": "5G"}) == 5 * G

    def test_a_bad_site_value_warns_and_is_ignored(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        site = tmp_path / "ltvm.conf"
        site.write_text("[storage]\nvm_free_floor = plenty\n")
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(site))
        assert qd.floor_of({}) == qd.DEFAULT_FLOOR
        assert "vm_free_floor" in capsys.readouterr().err

    def test_disk_dir_of(self) -> None:
        assert qd.disk_dir_of(["--disk-dir", "/hdd"]) == Path("/hdd")
        assert qd.disk_dir_of(["--disk-dir=/nvme"]) == Path("/nvme")
        assert qd.disk_dir_of(["--no-ksm"]) is None


class TestGrowth:
    def test_single(self) -> None:
        from ltvm_pkg import suite_shape

        spec = suite_shape.single_default({"disk_size": "2G"})
        g = qd.Growth.of(spec)
        # 2 MDTs and 4 OSTs of 2G, half written.
        assert g == qd.Growth(root=qd.ROOT_GROWTH, data=6 * G)

    def test_cluster(self) -> None:
        from ltvm_pkg import suite_shape

        spec = suite_shape.cluster_default({})
        g = qd.Growth.of(spec)
        # mds1 (2 MDTs), oss1 (4 OSTs), two clients, 3G disks.
        assert g.root == 4 * qd.ROOT_GROWTH
        assert g.data == int(6 * 3 * G * qd.DATA_FILL)

    def test_combined_server(self) -> None:
        from ltvm_pkg import suite_shape

        spec = suite_shape.parse("cluster:servers=combined,clients=1", {})
        assert qd.data_disks(spec) == spec["mdts"] + spec["osts"]


def _statvfs(free: dict[str, int]) -> Any:
    """A statvfs answering *free* bytes for paths under each key."""

    def stat(path: str) -> Any:
        best = max((k for k in free if path.startswith(k)), key=len)
        return SimpleNamespace(f_bavail=free[best] // 4096, f_frsize=4096)

    return stat


class TestRoom:
    def test_fits_and_not(self, tmp_path: Path) -> None:
        st = _statvfs({"/": 20 * G})
        ok = qd.room(15 * G, [(tmp_path, 4 * G)], [], statvfs=st)
        assert ok.ok
        short = qd.room(15 * G, [(tmp_path, 6 * G)], [], statvfs=st)
        assert not short.ok
        assert "20.0G free" in short.reason

    def test_running_machines_owe_what_they_have_not_written(
        self, tmp_path: Path
    ) -> None:
        f = tmp_path / "vm.qcow2"
        f.write_bytes(b"x" * (1 << 20))
        st = _statvfs({"/": 20 * G})
        r = qd.room(15 * G, [], [(tmp_path, 3 * G, [f])], statvfs=st)
        held = qd.allocated([f])
        assert r.filesystems[0].owed == 3 * G - held
        assert r.ok
        r = qd.room(
            15 * G, [(tmp_path, 3 * G)], [(tmp_path, 3 * G, [f])], statvfs=st
        )
        assert not r.ok

    def test_below_the_floor_now(self, tmp_path: Path) -> None:
        r = qd.room(
            15 * G, [], [], watch=[tmp_path], statvfs=_statvfs({"/": G})
        )
        assert r.low and not r.ok

    def test_unmeasurable_is_not_counted(self, tmp_path: Path) -> None:
        def broken(path: str) -> Any:
            raise OSError(errno.EIO, "no")

        assert qd.room(15 * G, [(tmp_path, 9 * G)], [], statvfs=broken).ok


# -- limits changed while running -------------------------------------


class TestSet:
    def test_raising_makes_machines_at_once(self, tmp_path: Path) -> None:
        jobs = [_job(f"s{i}", ["1"], 600 - i) for i in range(3)]
        ops = HookOps({j.id: [_pass(["1"])] for j in jobs})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        # Every job waits until three have started, which takes three
        # machines: the first one's start raises the limit.
        ops.hold_starts = 3

        def raise_limit(n: int, vm: str) -> None:
            if n == 1:
                _write_control(tmp_path, max_vms=3)
                _taken(q, max_vms=3)

        ops.on_start = raise_limit
        q.run()
        assert all(j.state == "done" for j in jobs)
        assert sorted(vm for w, vm in ops.calls if w == "create") == [
            "tt-q1",
            "tt-q2",
            "tt-q3",
        ]
        assert q.cfg["max_vms"] == 3
        assert not (tmp_path / queue_base.CONTROL).exists()
        assert "--set: max_vms 1 -> 3" in _log(tmp_path)

    def test_raising_the_resource_target_admits_more_machines(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs = [_job(f"s{i}", ["1"], 600 - i) for i in range(3)]
        ops = HookOps({j.id: [_pass(["1"])] for j in jobs})
        q = _queue(tmp_path, jobs, ops, max_vms=3, resource_target=25)
        q.disk = queue_watch.DiskWatch(q, 0)
        monkeypatch.setattr(
            suite_schedule,
            "host",
            lambda target, owner, disk, caps: suite_schedule.Host(
                int(12_000 * target / 100), 10, 24, disk, caps
            ),
        )
        ops.hold_starts = 3

        def raise_target(n: int, vm: str) -> None:
            if n == 1:
                _write_control(tmp_path, resource_target=90)

        ops.on_start = raise_target
        q.run()
        assert all(j.state == "done" for j in jobs)
        assert len(ops.made) == 3
        assert q.cfg["resource_target"] == 90
        assert "--set: resource_target 25 -> 90.0" in _log(tmp_path)

    def test_lowering_lets_jobs_finish_then_destroys_the_surplus(
        self, tmp_path: Path
    ) -> None:
        """The machine that stays goes on with the next job while the
        other is being destroyed."""
        jobs = [_job(f"s{i}", ["1"], 600 - i) for i in range(4)]
        ops = HookOps({j.id: [_pass(["1"])] for j in jobs})
        q = _queue(tmp_path, jobs, ops, max_vms=2)
        ops.hold_starts = 2

        def lower(n: int, vm: str) -> None:
            if n == 2:
                _write_control(tmp_path, max_vms=1)
                _taken(q, max_vms=1)

        ops.on_start = lower
        destroy = ops.destroy

        def slow_destroy(vm: str, shape: str = "single") -> bool:
            with ops.cond:
                went_on = ops.cond.wait_for(
                    lambda: (
                        ops.n_started > 2
                        or any(w == "destroy" for w, _ in ops.calls)
                    ),
                    10,
                )
            return destroy(vm, shape) and went_on

        ops.destroy = slow_destroy  # type: ignore[method-assign]
        q.run()
        assert all(j.state == "done" for j in jobs)
        starts = _starts(ops)
        # The two jobs that ran when the limit fell finished; the rest
        # ran on the one machine left.
        assert len(starts) == 4
        assert len({vm for _, vm in starts[2:]}) == 1
        assert sorted(vm for w, vm in ops.calls if w == "create") == [
            "tt-q1",
            "tt-q2",
        ]
        assert ops.vms == set()
        assert "than the limit of 1 now; destroying it" in _log(tmp_path)

    def test_a_limit_changed_while_measuring_is_measured_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The room just measured is for the old limit."""
        q = _queue(tmp_path, [_job("a", ["1"], 60)], HookOps({}), max_vms=2)
        host = suite_schedule.host

        def measure(*args: Any) -> suite_schedule.Host:
            _write_control(tmp_path, max_vms=1)
            q.scheduler.apply_control()
            return host(*args)

        monkeypatch.setattr(suite_schedule, "host", measure)
        q.scheduler.refresh_resources()
        assert q.scheduler.resource_dirty
        q.scheduler.refresh_resources()
        assert not q.scheduler.resource_dirty
        assert q.scheduler.capacity is not None
        assert q.scheduler.capacity.caps == queue_base.machine_caps(q.cfg)

    def test_a_slot_waiting_to_make_its_machine_gives_up(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("a", ["1"], 60)]
        ops = HookOps({"a": [_pass(["1"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.scheduler.slots = {"single": {1, 2}}
        assert q.scheduler.over_limit("single")
        q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs({"/": 0}))
        q.disk.wait = lambda seconds: None  # type: ignore[method-assign]
        rec = q.vm_record("tt-q2", 2)
        with pytest.raises(queue_machines.Retire):
            q.machines.gate("tt-q2")
        assert q.scheduler.retire("single", 2)
        assert not q.scheduler.retire("single", 1)
        assert rec["destroyed"] is None  # bring_up marks it, not gate

    def test_control_values(self) -> None:
        assert queue_base.control_values({"max_vms": 3, "at": 1}) == {
            "max_vms": 3
        }
        assert queue_base.control_values({"max_clusters": 0}) == {
            "max_clusters": 0
        }
        assert queue_base.control_values({"disk_floor": "30G"}) == {
            "disk_floor": "30G"
        }
        for bad in ({"max_vms": 0}, {"max_vms": "4"}, {"max_clusters": -1}):
            with pytest.raises(ValueError):
                queue_base.control_values(bad)
        with pytest.raises(ValueError):
            queue_base.control_values({"disk_floor": "lots"})

    def test_a_bad_control_file_is_ignored(self, tmp_path: Path) -> None:
        q = _queue(tmp_path, [], HookOps({}), max_vms=2)
        _write_control(tmp_path, max_vms=0)
        q.scheduler.apply_control()
        assert q.cfg["max_vms"] == 2
        assert not (tmp_path / queue_base.CONTROL).exists()
        assert "ignoring" in _log(tmp_path)


def _set_args(qdir: Path, **kw: Any) -> argparse.Namespace:
    return argparse.Namespace(
        set_dir=str(qdir),
        max_vms=kw.get("max_vms"),
        max_clusters=kw.get("max_clusters"),
        disk_floor=kw.get("disk_floor"),
    )


def _saved(qdir: Path, **cfg: Any) -> None:
    state = {"config": {"max_vms": 4, **cfg}, "jobs": [], "vms": []}
    (qdir / queue_base.STATE).write_text(json.dumps(state))


class TestSetCommand:
    def test_with_a_runner_it_asks_the_runner(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _saved(tmp_path)
        held = queue_base._lock(tmp_path)
        try:
            assert (
                queue_control.cmd_queue_set(_set_args(tmp_path, max_vms=20))
                == 0
            )
            assert (
                queue_control.cmd_queue_set(_set_args(tmp_path, max_clusters=2))
                == 0
            )
        finally:
            held.close()
        want = json.loads((tmp_path / queue_base.CONTROL).read_text())
        assert want["max_vms"] == 20 and want["max_clusters"] == 2
        # queue.json is the runner's to write.
        assert json.loads((tmp_path / queue_base.STATE).read_text())[
            "config"
        ] == {"max_vms": 4}
        assert "asked the runner" in capsys.readouterr().out

    def test_without_one_it_saves_for_resume(self, tmp_path: Path) -> None:
        _saved(tmp_path)
        assert queue_control.cmd_queue_set(_set_args(tmp_path, max_vms=8)) == 0
        cfg = json.loads((tmp_path / queue_base.STATE).read_text())["config"]
        assert cfg["max_vms"] == 8
        assert not (tmp_path / queue_base.CONTROL).exists()

    def test_refuses_nothing_and_bad_values(self, tmp_path: Path) -> None:
        _saved(tmp_path)
        with pytest.raises(SystemExit):
            queue_control.cmd_queue_set(_set_args(tmp_path))
        with pytest.raises(SystemExit):
            queue_control.cmd_queue_set(_set_args(tmp_path, max_vms=0))
        with pytest.raises(SystemExit):
            queue_control.cmd_queue_set(_set_args(tmp_path / "nope", max_vms=2))

    def test_no_room(
        self,
        tmp_path: Path,
        no_room: set[str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _saved(tmp_path)
        before = (tmp_path / queue_base.STATE).read_text()
        no_room.update((queue_base.STATE, queue_base.CONTROL))
        args = _set_args(tmp_path, max_vms=8)
        with pytest.raises(SystemExit):
            queue_control.cmd_queue_set(args)
        assert "error: cannot update" in capsys.readouterr().err
        held = queue_base._lock(tmp_path)
        try:
            with pytest.raises(SystemExit):
                queue_control.cmd_queue_set(args)
        finally:
            held.close()
        assert "error: cannot write" in capsys.readouterr().err
        assert (tmp_path / queue_base.STATE).read_text() == before
        assert not list(tmp_path.glob(".*.tmp"))

    def test_status_shows_limits_and_what_is_asked(
        self, tmp_path: Path
    ) -> None:
        _saved(tmp_path, max_clusters=1, resource_target=85.0)
        state = json.loads((tmp_path / queue_base.STATE).read_text())
        held = queue_base._lock(tmp_path)
        try:
            queue_control.cmd_queue_set(_set_args(tmp_path, max_vms=12))
            st = queue_control.queue_status(tmp_path, state)
        finally:
            held.close()
        assert st["limits"] == {
            "max_vms": 4,
            "max_clusters": 1,
            "resource_target": 85.0,
        }
        assert st["pending_set"]["max_vms"] == 12
        assert st["disk"]["floor"] == qd.DEFAULT_FLOOR
        assert st["disk"]["io_error"] == {}


# -- free disk floor and io-error -------------------------------------


class TestDiskWatch:
    def test_whpx_queue_checks_windows_disk_space(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        native = tmp_path / "native"
        native.mkdir()
        windows = tmp_path / "windows"
        overlays = windows / "overlays"
        overlays.mkdir(parents=True)
        monkeypatch.setattr(qd, "overlays_dir", lambda: native)
        monkeypatch.setenv("LTVM_WHPX_STORE", str(windows))
        q = _queue(
            tmp_path,
            [_job("a", ["1"], 60)],
            HookOps({}),
            disk_size="2G",
            create_opts=["--backend=whpx"],
        )
        free = _statvfs({str(native): 1 * G, str(windows): 30 * G})
        q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=free)
        q.vm_record("tt-q1", 1)
        assert q.disk.admit("tt-q1", "single").ok
        assert q.disk.reservation is not None
        record = json.loads(q.disk.reservation.path.read_text())["machines"][0]
        assert record["root_dir"] == record["data_dir"] == str(overlays)
        monkeypatch.setattr(qd, "_statvfs", free)
        status = queue_control.disk_status(q.cfg, q.state)
        assert [
            (item["path"], item["low"]) for item in status["filesystems"]
        ] == [(str(overlays), False)]

    def test_admits_one_at_a_time(self, tmp_path: Path) -> None:
        q = _queue(tmp_path, [], HookOps({}), disk_size="2G")
        # A single VM: 3G of root and 6G of data; 15G floor.
        q.disk = queue_watch.DiskWatch(
            q, 15 * G, statvfs=_statvfs({"/": 30 * G})
        )
        q.vm_record("tt-q1", 1)
        q.vm_record("tt-q2", 2)
        assert q.disk.admit("tt-q1", "single").ok
        r = q.disk.admit("tt-q2", "single")
        assert not r.ok
        assert "running machines' growth 9.0G" in r.reason
        assert (q.live_record("tt-q1") or {})["disk_admitted"]
        assert not (q.live_record("tt-q2") or {}).get("disk_admitted")

    def test_creates_wait_for_space(self, tmp_path: Path) -> None:
        jobs = [_job("a", ["1"], 60)]
        ops = HookOps({"a": [_pass(["1"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        free = {"/": 1 * G}
        q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(free))
        t = threading.Thread(target=q.run, daemon=True)
        t.start()
        deadline = time.monotonic() + 5
        while "waiting for disk space" not in _log(tmp_path):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert not [c for c in ops.calls if c[0] == "create"]
        free["/"] = 100 * G
        with q.disk.cond:
            q.disk.cond.notify_all()
        t.join(10)
        assert not t.is_alive()
        assert jobs[0].state == "done"
        assert "held" in _log(tmp_path)

    def test_a_machine_there_is_no_disk_for_is_not_made(
        self, tmp_path: Path
    ) -> None:
        """Room for one: it runs both jobs."""
        jobs = [_job("a", ["1"], 60), _job("b", ["1"], 50)]
        ops = HookOps({"a": [_pass(["1"])], "b": [_pass(["1"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=2, disk_size="2G")
        q.disk = queue_watch.DiskWatch(
            q, 15 * G, statvfs=_statvfs({"/": 30 * G})
        )
        t = threading.Thread(target=q.run, daemon=True)
        t.start()
        t.join(10)
        assert not t.is_alive()
        assert all(j.state == "done" for j in jobs)
        assert [vm for w, vm in ops.calls if w == "create"] == ["tt-q1"]
        assert [r["name"] for r in q.state["vms"]] == ["tt-q1"]
        assert ops.vms == set()

    def test_io_error_is_reported_and_resumed_once_there_is_room(
        self, tmp_path: Path
    ) -> None:
        ops = HookOps({})
        q = _queue(tmp_path, [], ops)
        rec = q.vm_record("tt-q1", 1)
        rec["booted"] = queue_base.now()
        free = {"/": 2 * G}
        q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(free))
        ops.states["tt-q1"] = {"tt-q1": "io-error"}
        q.disk.tick()
        assert q.disk.low
        assert q.paused("tt-q1")
        assert ops.conts == []
        assert q.state["disk"]["io_error"] == {"tt-q1": ["tt-q1"]}
        log = _log(tmp_path)
        assert "below the floor" in log and "io-error" in log
        free["/"] = 100 * G
        q.disk.tick()
        assert ops.conts == ["tt-q1"]
        assert "back above the floor" in _log(tmp_path)
        q.disk.tick()
        assert not q.paused("tt-q1")
        assert q.state["disk"]["io_error"] == {}

    def test_only_the_queues_own_machines_are_asked(
        self, tmp_path: Path
    ) -> None:
        ops = HookOps({})
        q = _queue(tmp_path, [], ops)
        asked: list[str] = []

        def run_states(name: str, shape: str) -> dict[str, str]:
            asked.append(name)
            return {}

        ops.run_states = run_states  # type: ignore[method-assign]
        rec = q.vm_record("tt-q1", 1)
        rec["booted"] = queue_base.now()
        gone = q.vm_record("tt-q2", 2)
        gone["booted"] = queue_base.now()
        gone["destroyed"] = queue_base.now()
        q.disk = queue_watch.DiskWatch(
            q, 15 * G, statvfs=_statvfs({"/": 100 * G})
        )
        q.disk.tick()
        assert asked == ["tt-q1"]


# -- a full filesystem ----------------------------------------------------


def _unsaved(q: sq.Queue) -> bool:
    return q.unsaved


class TestNoSpace:
    def test_a_worker_hit_by_enospc_requeues_without_counting(
        self, tmp_path: Path
    ) -> None:
        jobs = [_job("a", ["1"], 60)]
        ops = HookOps({"a": [_pass(["1"]), _pass(["1"])]})
        ops.collect_errors = [
            OSError(errno.ENOSPC, "No space left on device", "results.yml")
        ]
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        job = jobs[0]
        assert job.state == "done"
        # The attempt the full disk broke is not kept.
        assert len(job.attempts) == 1
        assert [vm for w, vm in ops.calls if w == "create"] == [
            "tt-q1",
            "tt-q1",
        ]
        log = _log(tmp_path)
        assert "no space left on device (results.yml)" in log
        assert "a back to pending, not counted" in log
        assert "worker error" not in log

    def test_save_keeps_going_and_writes_later(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        q = _queue(tmp_path, [], HookOps({}))
        real = os.fsync
        full = [True]

        def fsync(fd: int) -> None:
            if full[0]:
                raise OSError(errno.ENOSPC, "No space left on device")
            real(fd)

        monkeypatch.setattr(os, "fsync", fsync)
        q.state["marker"] = 1
        q.save()
        assert _unsaved(q)
        assert not list(tmp_path.glob(".*.tmp"))
        full[0] = False
        q.save()
        assert not _unsaved(q)
        assert (
            json.loads((tmp_path / queue_base.STATE).read_text())["marker"] == 1
        )

    def test_log_survives_a_full_disk(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        q = _queue(tmp_path, [], HookOps({}))
        (tmp_path / queue_base.LOG).mkdir()  # opening it fails
        real_open = open

        def full_open(path: Any, *a: Any, **kw: Any) -> Any:
            if str(path).endswith(queue_base.LOG):
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_open(path, *a, **kw)

        monkeypatch.setattr("builtins.open", full_open)
        q.log("one")
        q.log("two")
        out = capsys.readouterr()
        assert "one" in out.out and "two" in out.out
        assert out.err.count("cannot write") == 1

    def test_the_output_is_on_the_full_disk_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A bisect sends it to runner.out in the queue's directory."""

        class Full(io.StringIO):
            error = errno.ENOSPC

            def flush(self) -> None:
                raise OSError(self.error, os.strerror(self.error))

        def no_room(fd: int) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        out = Full()
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(sys, "stderr", out)
        q = _queue(tmp_path, [], HookOps({}))
        q.log("one")
        assert _log(tmp_path).endswith(" one\n")
        monkeypatch.setattr(os, "fsync", no_room)
        assert q.save() is False
        assert "cannot write" in _log(tmp_path)
        (tmp_path / queue_base.LOG).unlink()
        (tmp_path / queue_base.LOG).mkdir()
        q.log("two")
        assert "two" in out.getvalue()
        Full.error = errno.EIO
        with pytest.raises(OSError, match="Input/output"):
            q.log("three")

    def test_two_commands_write_one_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The first has written its text, and not yet put it in place,
        when the second does all of its own."""
        real = os.fsync
        other = queue_base.RunnerFiles(tmp_path)

        def fsync(fd: int) -> None:
            real(fd)
            monkeypatch.setattr(os, "fsync", real)
            th = threading.Thread(target=other.write, args=("s", "second"))
            th.start()
            th.join(10)

        monkeypatch.setattr(os, "fsync", fsync)
        assert queue_base.RunnerFiles(tmp_path).write("s", "first")
        assert (tmp_path / "s").read_text() == "first"
        assert not list(tmp_path.glob(".*.tmp"))


# -- stopping the runner -------------------------------------------------


_HOLDER = """
import sys, time
from pathlib import Path
from ltvm_pkg import queue_base
f = queue_base._lock(Path(sys.argv[1]))
print("locked", flush=True)
time.sleep(60)
"""


class TestEnd:
    """What tells another host that the queue has ended, summary.json,
    comes after the state that it copies back."""

    def _run(self, qdir: Path, q: Any) -> int:
        return queue_command._run(q, queue_base._lock(qdir))

    def _state(self, qdir: Path) -> dict[str, Any]:
        state: dict[str, Any] = json.loads((qdir / "queue.json").read_text())
        return state

    def test_the_runner_is_there_until_all_is_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        q = _queue(
            tmp_path,
            [_job("sanity", ["1"], 60)],
            HookOps({"sanity": [_pass(["1"])]}),
        )
        seen: list[Any] = []
        replace = os.replace

        def note(src: Any, dst: Any) -> None:
            replace(src, dst)
            if self._state(tmp_path)["finished"]:
                alive = queue_base.runner_alive(tmp_path)
                seen.append((Path(dst).name, alive))

        monkeypatch.setattr(os, "replace", note)
        assert self._run(tmp_path, q) == vm_state.EXIT_OK
        assert seen == [
            ("queue.json", True),
            ("summary.json", True),
            ("results.json", True),
        ]
        assert not queue_base.runner_alive(tmp_path)

    @pytest.mark.parametrize("full_at", ["queue.json", "summary.json"])
    def test_no_room_leaves_it_to_resume(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        full_at: str,
    ) -> None:
        q = _queue(
            tmp_path,
            [_job("sanity", ["1"], 60)],
            HookOps({"sanity": [_pass(["1"])]}),
        )
        write = q.files.write

        def no_room(name: str, text: str) -> bool:
            if name == full_at and q.state["finished"]:
                return False
            return write(name, text)

        monkeypatch.setattr(q.files, "write", no_room)
        assert self._run(tmp_path, q) == vm_state.EXIT_ERROR
        assert f"--resume {tmp_path}" in capsys.readouterr().err
        assert not (tmp_path / "summary.json").exists()
        assert not (tmp_path / "results.json").exists()

        again = sq.Queue(
            tmp_path, read_state(tmp_path / "queue.json"), HookOps({})
        )
        queue_command.prepare_resume(again)
        assert self._run(tmp_path, again) == vm_state.EXIT_OK
        assert self._state(tmp_path)["finished"]
        summary = json.loads((tmp_path / "summary.json").read_text())
        assert [j["result"] for j in summary["jobs"]] == ["pass"]


class TestStop:
    def test_lock_records_the_runner(self, tmp_path: Path) -> None:
        held = queue_base._lock(tmp_path)
        try:
            info = queue_base.runner_info(tmp_path)
            assert info is not None
            assert info["pid"] == os.getpid()
            assert info["start"] == queue_base.proc_start(os.getpid())
            assert queue_base.runner_alive(tmp_path)
        finally:
            held.close()

    def test_stops_the_runner(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _saved(tmp_path)
        p = subprocess.Popen(
            [sys.executable, "-c", _HOLDER, str(tmp_path)],
            stdout=subprocess.PIPE,
            text=True,
            cwd=Path(sq.__file__).parent.parent,
        )
        try:
            assert p.stdout is not None
            assert p.stdout.readline().strip() == "locked"
            assert queue_control.cmd_queue_stop(str(tmp_path), wait=10) == 0
            assert p.wait(10) != 0
        finally:
            p.kill()
            p.wait()
        assert "stopped the runner" in capsys.readouterr().out
        assert not queue_base.runner_alive(tmp_path)

    def test_no_runner(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _saved(tmp_path)
        assert queue_control.cmd_queue_stop(str(tmp_path)) == 0
        assert "no runner" in capsys.readouterr().out

    def test_refuses_a_reused_pid(self, tmp_path: Path) -> None:
        _saved(tmp_path)
        held = queue_base._lock(tmp_path)
        try:
            info = queue_base.runner_info(tmp_path) or {}
            info["start"] = "not when it started"
            (tmp_path / queue_base.LOCK).write_text(json.dumps(info))
            with pytest.raises(SystemExit):
                queue_control.cmd_queue_stop(str(tmp_path))
        finally:
            held.close()

    @pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
    def test_sigterm_and_a_hangup_are_a_ctrl_c(
        self, sig: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("stdout", "stderr"):
            monkeypatch.setattr(sys, name, getattr(sys, name))

        old = signal.signal(sig, signal.default_int_handler)
        try:
            with (
                pytest.raises(queue_command._Stopped),
                queue_command.stoppable(),
            ):
                os.kill(os.getpid(), sig)
                time.sleep(10)
            assert signal.getsignal(sig) is signal.default_int_handler
        finally:
            signal.signal(sig, old)


# -- ltvm create's floor ----------------------------------------------------


def _create_args(**kw: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "name": "wb9-x",
        "disk_floor": None,
        "mdt_disks": 1,
        "ost_disks": 2,
        "disk_dir": "",
        "nvme_sizes": [],
    }
    return argparse.Namespace(**{**base, **kw})


class TestCreateFloor:
    def _free(
        self, monkeypatch: pytest.MonkeyPatch, free: dict[str, int]
    ) -> None:
        monkeypatch.setattr(qd, "_statvfs", _statvfs(free))

    def test_refused_below_the_floor(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ltvm_pkg import vm_commands

        self._free(monkeypatch, {"/": 16 * G})
        with pytest.raises(SystemExit):
            vm_commands._wait_for_disk(_create_args(), 2 * G, None, 0)
        err = capsys.readouterr().err
        assert "not enough free disk space" in err
        assert (
            "16.0G free, wants 21.0G (floor 15.0G, the new one's 6.0G)" in err
        )

    def test_fits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from ltvm_pkg import vm_commands

        # 3G root and half of 3 x 2G: 6G over the 15G floor.
        self._free(monkeypatch, {"/": 21 * G})
        assert vm_commands._wait_for_disk(_create_args(), 2 * G, None, 0) == 0

    def test_preallocated_disks_count_in_full(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ltvm_pkg import vm_commands

        # 3G root, and all of 3 x 2G rather than half.
        args = _create_args(disk_prealloc="falloc")
        self._free(monkeypatch, {"/": 21 * G})
        with pytest.raises(SystemExit):
            vm_commands._wait_for_disk(args, 2 * G, None, 0)
        assert "the new one's 9.0G" in capsys.readouterr().err
        self._free(monkeypatch, {"/": 24 * G})
        assert vm_commands._wait_for_disk(args, 2 * G, None, 0) == 0

    @pytest.mark.parametrize(("preallocate", "need"), [(False, 7), (True, 8)])
    def test_a_clusters_preallocated_disks_count_in_full(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        preallocate: bool,
        need: int,
    ) -> None:
        from ltvm_pkg import vm_cluster

        nodes = [
            vm_cluster.parse_node_spec("mgs+mds:cl-mds:1"),
            vm_cluster.parse_node_spec("oss:cl-oss:1"),
        ]
        self._free(monkeypatch, {"/": 15 * G})
        with pytest.raises(SystemExit):
            vm_cluster._require_cluster_disk(
                "cl", nodes, {}, "1G", None, "15G", 0, preallocate=preallocate
            )
        assert f"the new one's {need}.0G" in capsys.readouterr().err

    def test_a_failover_partner_has_no_data_disks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg import vm_commands

        self._free(monkeypatch, {"/": 18 * G + qd.MIB})
        assert vm_commands._wait_for_disk(_create_args(), 2 * G, 0, 0) == 0

    def test_zero_turns_it_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from ltvm_pkg import vm_commands

        self._free(monkeypatch, {"/": 0})
        args = _create_args(disk_floor="0")
        assert vm_commands._wait_for_disk(args, 2 * G, None, 0) == 0

    def test_waits_for_room(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from ltvm_pkg import vm_commands

        free = {"/": 1 * G}
        self._free(monkeypatch, free)

        def sleep(s: float) -> None:
            free["/"] = 100 * G

        monkeypatch.setattr(vm_commands.time, "sleep", sleep)
        assert vm_commands._wait_for_disk(_create_args(), G, None, 60) >= 0
        assert free["/"] == 100 * G

    def test_the_queue_passes_its_floor_on(self) -> None:
        ops = queue_ops.Ops(
            {"vcpus": 2, "mem": 2048, "disk_floor": "40G"}, Path("/q")
        )
        argv = ops.create_argv("tt-q1")
        assert argv[argv.index("--disk-floor") + 1] == "40G"
        argv = ops.create_argv("tt-q-cl1", "cluster")
        assert argv[argv.index("--disk-floor") + 1] == "40G"
