"""suite_queue: a machine held before its VM boots says why: disk
space, host memory, host CPUs, fair share, the create stagger or
another cluster's create, not "waiting for memory" for all of them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import disk_floor as qd
from ltvm_pkg import (
    launch_waits,
    queue_base,
    queue_control,
    queue_summary,
    queue_watch,
)
from tests.test_suite_queue import _job, _pass, _queue
from tests.test_suite_queue_control import HookOps, _statvfs

G = qd.GIB


class Clock:
    def __init__(self) -> None:
        self.t = 10_000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(queue_base, "now", c)
    return c


class LaunchOps(HookOps):
    """A create whose launch is held *held* seconds for *reason*, as
    launch_qemu records it, then takes *making* seconds more to boot."""

    def __init__(self, clock: Clock, reason: str, held: float) -> None:
        super().__init__({"a": [_pass(["1"])]})
        self.clock = clock
        self.reason = reason
        self.held = held
        self.booted: float | None = None

    def create(self, vm: str, shape: str = "single") -> bool:
        path = self.waits_path(vm)
        path.parent.mkdir(parents=True, exist_ok=True)
        t = self.clock.t
        with open(path, "a") as f:
            for r, at in ((self.reason, t), (None, t + self.held)):
                f.write(json.dumps({"vm": vm, "reason": r, "at": at}) + "\n")
        self.clock.t += self.held + 8
        self.booted = self.clock.t
        self.clock.t += 20
        return super().create(vm, shape)

    def resources(
        self, vm: str, shape: str = "single"
    ) -> tuple[int, int, float | None, int]:
        return 2, 3072, self.booted, 1


def _log(qdir: Path) -> str:
    return (qdir / queue_base.LOG).read_text()


def _up_line(qdir: Path) -> str:
    return next(ln for ln in _log(qdir).splitlines() if ": up after" in ln)


class TestUpLine:
    def test_a_disk_hold_is_not_called_memory(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        ops = HookOps({"a": [_pass(["1"])]})
        q = _queue(tmp_path, [_job("a", ["1"], 60)], ops, max_vms=1)
        ops.qdir = tmp_path
        free = {"/": 0}
        q.disk = queue_watch.DiskWatch(
            q, 15 * G, statvfs=lambda p: _statvfs(free)(p)
        )

        def wait(seconds: float) -> None:
            clock.t += 90
            free["/"] = 100 * G

        q.disk.wait = wait  # type: ignore[method-assign]
        assert q.machines.bring_up("tt-q1", 1)
        line = _up_line(tmp_path)
        assert "memory" not in line
        assert "1m30s disk space" in line
        rec = q.state["vms"][0]
        assert rec["waits"] == {"disk": 90}
        assert rec["waiting"] is None

    def test_a_launch_held_for_cpu_says_cpu(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        ops = LaunchOps(clock, "cpu", 40)
        q = _queue(tmp_path, [_job("a", ["1"], 60)], ops, max_vms=1)
        ops.qdir = tmp_path
        assert q.machines.bring_up("tt-q1", 1)
        line = _up_line(tmp_path)
        assert "memory" not in line
        assert "40s host CPUs" in line
        assert q.state["vms"][0]["waits"] == {"cpu": 40}

    def test_a_launch_held_for_memory_says_memory(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        ops = LaunchOps(clock, "memory", 30)
        q = _queue(tmp_path, [_job("a", ["1"], 60)], ops, max_vms=1)
        ops.qdir = tmp_path
        assert q.machines.bring_up("tt-q1", 1)
        assert "30s host memory" in _up_line(tmp_path)

    def test_no_wait_says_none(self, tmp_path: Path, clock: Clock) -> None:
        ops = LaunchOps(clock, "cpu", 0)
        q = _queue(tmp_path, [_job("a", ["1"], 60)], ops, max_vms=1)
        ops.qdir = tmp_path
        assert q.machines.bring_up("tt-q1", 1)
        assert "(" not in _up_line(tmp_path)


def _state(rec: dict[str, Any]) -> dict[str, Any]:
    base = {
        "name": "tt-q1",
        "index": 1,
        "shape": "single",
        "kind": "single",
        "nodes": 1,
        "created": 900.0,
        "booted": None,
        "up": None,
        "destroyed": None,
        "vcpus": None,
        "mem": None,
        "result": "creating",
    }
    return {
        "config": {"vcpus": 2, "mem": 3072, "max_vms": 1},
        "jobs": [_job("a", ["1"], 60)],
        "vms": [{**base, **rec}],
        "started": 800.0,
        "finished": None,
    }


class TestStatus:
    @pytest.fixture(autouse=True)
    def _alive(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(queue_control, "runner_alive", lambda qdir: True)
        monkeypatch.setattr(
            queue_control, "disk_status", lambda cfg, state: {"filesystems": []}
        )

    def test_a_held_machine_says_why(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        st = queue_control.queue_status(
            tmp_path,
            _state({"waiting": {"reason": "share", "since": 880.0}}),
            t=1000.0,
        )
        assert st["held"] == [
            {
                "machine": "tt-q1",
                "reason": "share",
                "label": "fair share",
                "since": 880.0,
                "held_s": 120,
            }
        ]
        queue_control.print_status(st)
        out = capsys.readouterr().out
        assert "tt-q1 held 2m00s for fair share" in out
        assert "memory" not in out

    def test_a_create_held_by_its_launch_says_that_reason(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "vms").mkdir()
        (tmp_path / "vms" / "tt-q1.waits").write_text(
            json.dumps({"vm": "tt-q1", "reason": "cpu", "at": 950.0}) + "\n"
        )
        st = queue_control.queue_status(
            tmp_path,
            _state({"waiting": {"reason": "create", "since": 940.0}}),
            t=1000.0,
        )
        (h,) = st["held"]
        assert (h["reason"], h["label"]) == ("cpu", "host CPUs")

    def test_a_create_not_held_is_making_its_vm(self, tmp_path: Path) -> None:
        st = queue_control.queue_status(
            tmp_path,
            _state({"waiting": {"reason": "create", "since": 940.0}}),
            t=1000.0,
        )
        (h,) = st["held"]
        assert (h["reason"], h["label"]) == ("create", "making the VM")

    def test_a_queue_short_of_room_says_of_what(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state = _state({"booted": 950.0, "waiting": None})
        state["short"] = {
            "reasons": {"disk": "9.0G wanted on /d"},
            "since": 700.0,
            "logged": True,
        }
        st = queue_control.queue_status(tmp_path, state, t=1000.0)
        assert st["short"]["held_s"] == 300
        queue_control.print_status(st)
        out = capsys.readouterr().out
        assert "no room for another machine for 5m00s" in out
        assert "disk space: 9.0G wanted on /d" in out

    def test_a_booted_machine_is_not_held(self, tmp_path: Path) -> None:
        st = queue_control.queue_status(
            tmp_path, _state({"booted": 950.0, "waiting": None}), t=1000.0
        )
        assert st["held"] == []


class TestSummary:
    def test_the_wait_is_split_by_reason(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state = _state(
            {
                "booted": 1000.0,
                "up": 1100.0,
                "destroyed": 1900.0,
                "waits": {"disk": 60.0, "cpu": 30.0},
            }
        )
        c = queue_summary.summarize(tmp_path, state)["cost"]
        # The old key keeps its meaning: all of the time before boot.
        assert c["memory_wait_hours"] == round(100 / 3600, 3)
        assert c["wait_hours_by_reason"] == {
            "disk": round(60 / 3600, 3),
            "cpu": round(30 / 3600, 3),
            "create": round(10 / 3600, 3),
        }

    def test_a_record_without_reasons_is_not_broken_down(
        self, tmp_path: Path
    ) -> None:
        state = _state({"booted": 1000.0, "up": 1100.0, "destroyed": 1900.0})
        c = queue_summary.summarize(tmp_path, state)["cost"]
        assert c["wait_hours_by_reason"] == {"unknown": round(100 / 3600, 3)}


class TestLaunchWaitsFile:
    def test_read(self, tmp_path: Path) -> None:
        p = tmp_path / "w"
        rows = [
            ("n1", "memory", 0.0),
            ("n2", "memory", 5.0),
            ("n1", "cpu", 10.0),
            ("n2", None, 12.0),
            ("n1", None, 20.0),
            ("n3", "share", 30.0),
        ]
        p.write_text(
            "".join(
                json.dumps({"vm": v, "reason": r, "at": t}) + "\n"
                for v, r, t in rows
            )
            + "not json\n"
        )
        totals, current = launch_waits.read(p)
        assert totals == {"memory": 12.0, "cpu": 10.0}
        assert current == "share"

    def test_missing(self, tmp_path: Path) -> None:
        assert launch_waits.read(tmp_path / "none") == ({}, None)
