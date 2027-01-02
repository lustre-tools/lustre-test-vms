"""host_wait: commands waiting for room take turns, whatever the room."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import (
    admission,
    build_budget,
    disk_floor,
    host_memory,
    host_wait,
    launch_hold,
    mem_packing,
    mem_pool,
    qemu_run,
    queue_share,
    vm_launch,
    whpx_launch,
)
from ltvm_pkg.vm_state import VMInfo
from tests.test_qemu_run import _make_vm, tmp_vmdir  # noqa: F401

GIB = disk_floor.GIB


@contextmanager
def _waiting(
    line: str, want: dict[str, Any], *, ago: float = 60, silent: float = 0
) -> Iterator[queue_share.Held]:
    """Another command in *line* since *ago* seconds, which looked last
    *silent* seconds ago."""
    now = time.time()
    held = queue_share.hold(
        f"{host_wait.PREFIX}{line}-",
        {"owner": "", "what": "the other", "since": now - ago, "want": want},
    )
    assert held is not None
    os.utime(held.fd, (now - silent, now - silent))
    try:
        yield held
    finally:
        held.close()


def _wait(line: str = "x", seconds: float = 60) -> host_wait.Wait:
    return host_wait.Wait(line, "mine", seconds, 0.01)


class TestLine:
    def test_the_longest_waiting_is_first(self) -> None:
        with (
            _waiting("x", {"n": 1}, ago=10),
            _waiting("x", {"n": 2}, ago=30),
            _waiting("other", {"n": 3}, ago=90),
            _wait() as mine,
        ):
            first = mine.first()
            assert first is not None and first.want == {"n": 2}
            assert "the other" in first.describe()

    def test_only_those_that_came_before(self) -> None:
        with _wait() as a, _wait() as b:
            a.again("full", {}, say="a waits")
            b.again("full", {}, say="b waits")
            assert a.first() is None
            first = b.first()
            assert first is not None and first.what == "mine"
            a.leave()
            assert b.first() is None

    def test_a_command_that_does_not_wait_is_not_held(self) -> None:
        with _waiting("x", {}), _wait(seconds=0) as mine:
            assert mine.first() is None
            with pytest.raises(SystemExit):
                mine.again("full", {}, say="waits")
            assert not mine.waited

    def test_a_time_to_come_is_now(self) -> None:
        with _waiting("x", {}, ago=-1e300), _wait() as mine:
            first = mine.first()
            assert first is not None and first.since <= time.time()
            assert "the other" in first.describe()

    def test_one_that_stopped_looking_holds_nothing(self) -> None:
        silent = host_wait.STALE_SECONDS + 1
        with _waiting("x", {}, silent=silent) as other, _wait() as mine:
            assert mine.first() is None
            other.renew()
            assert mine.first() is not None

    def test_a_killed_one_leaves_the_line(self) -> None:
        code = (
            "import sys; from ltvm_pkg import host_wait as h\n"
            "w = h.Wait('x', 'child', 60, 0.01)\n"
            "w.again('full', {}, say='waits'); print('in', flush=True)\n"
            "sys.stdin.read()"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            cwd=Path(__file__).parent.parent,
        )
        try:
            assert child.stdout and child.stdout.readline() == b"in\n"
            with _wait() as mine:
                first = mine.first()
                assert first is not None
                assert (first.what, first.pid) == ("child", child.pid)
                child.kill()
                child.wait(10)
                assert mine.first() is None
        finally:
            child.kill()
            child.communicate()

    def test_nothing_is_held_for_a_want_the_caller_refuses(self) -> None:
        with (
            _waiting("x", {"n": 9}, ago=90),
            _waiting("x", {"n": 1}, ago=10),
            _wait() as mine,
        ):
            first = mine.first(lambda want: want["n"] < 5)
            assert first is not None and first.want == {"n": 1}

    def test_a_registry_that_cannot_be_written_still_waits(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(queue_share, "hold", lambda *_a: None)
        with _wait() as mine:
            mine.again("full", {}, say="waits")
            assert mine.waited and mine.first() is None

    def test_says_so_once_then_every_so_often(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        clock = [0.0]
        monkeypatch.setattr(
            host_wait,
            "time",
            SimpleNamespace(
                time=time.time,
                monotonic=lambda: clock[0],
                sleep=lambda s: clock.__setitem__(0, clock[0] + s),
            ),
        )
        with host_wait.Wait("x", "mine", 100, 10) as mine:
            for _ in range(6):
                mine.again("full", {}, say="waits", say_every=30)
        assert capsys.readouterr().err.count("waits") == 2


class TestVMs:
    """Starts of VMs on a host of 40000 MiB with 2000 for guests."""

    @pytest.fixture(autouse=True)
    def _host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.started: list[str] = []
        self.up: set[str] = set()
        budget = host_memory.MemoryBudget(2000, "MemTotal", 0, 1.0)

        def start(vm: VMInfo, **_kw: object) -> None:
            self.started.append(vm.name)
            self.up.add(vm.name)

        for name, value in {
            "_start_qemu": start,
            "is_running": lambda vm: vm.name in self.up,
        }.items():
            monkeypatch.setattr(qemu_run, name, value)
        monkeypatch.setattr(admission, "_cpu_shortfall", lambda *a: None)
        monkeypatch.setattr(admission, "_MEMORY_POLL_SECONDS", 0.02)
        for module in (admission, vm_launch):
            monkeypatch.setattr(module, "is_macos", lambda: False)
        monkeypatch.setattr(host_memory, "memory_budget", lambda *a: budget)
        monkeypatch.setattr(host_memory, "_read_meminfo_mb", lambda _k: 40000)

    def _vm(self, tmp: Path, name: str, mem: int) -> VMInfo:
        vm = _make_vm(tmp, name=name, mem=mem)
        vm.pid = 0
        vm.overlay_path.touch()
        vm.save()
        return vm

    def _old(self, tmp: Path, mem: int) -> None:
        """A VM that runs already."""
        self._vm(tmp, "old", mem)
        self.up.add("old")

    def _want(self, *mems: int) -> dict[str, Any]:
        vms = [
            VMInfo(name=f"other{i}", ip="", mem=m) for i, m in enumerate(mems)
        ]
        return {"vms": [launch_hold.counted(vm) for vm in vms]}

    def test_a_small_start_does_not_pass_a_bigger_one(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._old(tmp_vmdir, 1000)
        small = self._vm(tmp_vmdir, "small", 500)
        with _waiting("vm", self._want(1500)):
            with pytest.raises(SystemExit):
                vm_launch.launch_qemu(small, wait_seconds=1)
            assert self.started == []
            err = capsys.readouterr().err
            assert "held for the other" in err and "1500 MiB" in err
            # One that does not wait takes what there is.
            vm_launch.launch_qemu(small)
        assert self.started == ["small"]

    def test_room_for_both_holds_no_one(self, tmp_vmdir: Path) -> None:  # noqa: F811
        with _waiting("vm", self._want(1000)):
            vm = self._vm(tmp_vmdir, "small", 500)
            vm_launch.launch_qemu(vm, wait_seconds=1)
        assert self.started == ["small"]

    def test_nothing_is_held_for_a_quarter_of_the_host(
        self,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        with _waiting("vm", self._want(6000, 6000)):
            vm = self._vm(tmp_vmdir, "small", 500)
            vm_launch.launch_qemu(vm, wait_seconds=1)
        assert self.started == ["small"]

    def test_starts_go_in_the_order_they_came(
        self,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        self._old(tmp_vmdir, 1900)
        threads = []
        for name, mem in (("big", 1500), ("small", 600), ("late", 700)):
            vm = self._vm(tmp_vmdir, name, mem)
            t = threading.Thread(
                target=vm_launch.launch_qemu,
                args=(vm,),
                kwargs={"wait_seconds": 30},
            )
            t.start()
            threads.append(t)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                line = host_wait._places("vm")
                if len(line) == len(threads):
                    break
                time.sleep(0.01)
            assert len(line) == len(threads)
        self.up.remove("old")
        threads[0].join(10)
        time.sleep(0.2)
        assert self.started == ["big"]
        self.up.clear()
        for t in threads:
            t.join(10)
        # Now there is room for both, so either may be first.
        assert sorted(self.started[1:]) == ["late", "small"]
        assert host_wait._places("vm") == []

    def test_a_cluster_is_let_in_whole(
        self,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        nodes = [self._vm(tmp_vmdir, f"c-{i}", 800) for i in range(2)]
        self._old(tmp_vmdir, 1000)
        with pytest.raises(SystemExit):
            with admission.room_for(nodes):
                pytest.fail("let in with room for one node")
        assert launch_hold.reserved() == []
        self.up.clear()
        late = self._vm(tmp_vmdir, "late", 500)
        with admission.room_for(nodes):
            assert {v.name for v in launch_hold.reserved()} == {"c-0", "c-1"}
            with pytest.raises(SystemExit):
                vm_launch.launch_qemu(late)
            # The nodes start on the room they were given, unchecked.
            for vm in nodes:
                vm_launch.launch_qemu(vm)
        assert self.started == ["c-0", "c-1"]
        assert launch_hold.reserved() == []

    def test_a_cluster_waits_with_none_of_its_nodes(
        self,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        """What two half made clusters waited on: each other's nodes."""
        self._old(tmp_vmdir, 1000)
        done = []

        def cluster(name: str) -> None:
            nodes = [self._vm(tmp_vmdir, f"{name}{i}", 900) for i in range(2)]
            with admission.room_for(nodes, 30):
                for vm in nodes:
                    vm_launch.launch_qemu(vm, wait_seconds=30)
            done.append(name)
            self.up.difference_update(vm.name for vm in nodes)

        threads = [
            threading.Thread(target=cluster, args=(name,)) for name in "ab"
        ]
        for t in threads:
            t.start()
        time.sleep(0.2)
        assert self.started == []
        self.up.remove("old")
        for t in threads:
            t.join(20)
        assert sorted(done) == ["a", "b"]
        # One whole cluster, then the other.
        assert [n[0] for n in self.started] in (list("aabb"), list("bbaa"))


class TestReserved:
    def test_counts_as_running_until_it_does(
        self,
        tmp_vmdir: Path,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        node = VMInfo(name="c-0", ip="", mem=700, no_ksm=True, owner_id="me")
        with launch_hold.reserve([node]):
            [seen] = admission._running_vms()
            assert (seen.name, seen.mem, seen.pid) == ("c-0", 700, 0)
            assert seen.unmerged_ram and seen.owner_id == "me"
            assert "c-0" in admission._cluster_nodes()
            assert admission._running_vms(skip="c-0") == []
            vm = _make_vm(tmp_vmdir, name="c-0", mem=700)
            vm.pid = 41
            vm.save()
            monkeypatch.setattr(qemu_run, "is_running", lambda v: True)
            assert [v.pid for v in admission._running_vms()] == [41]
        assert launch_hold.reserved() == []

    def test_another_vm_directory_has_its_own(
        self,
        tmp_vmdir: Path,  # noqa: F811
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        with launch_hold.reserve([VMInfo(name="c-0", ip="")]):
            monkeypatch.setattr(launch_hold.vm_state, "SOCKETS", tmp_path)
            assert launch_hold.reserved() == []

    @pytest.mark.parametrize("vms", [None, "x", [None], [{"name": "a"}], [3]])
    def test_an_entry_it_cannot_read_counts_nothing(
        self,
        tmp_vmdir: Path,  # noqa: F811
        vms: object,
    ) -> None:
        entry = {
            "owner": "",
            "dir": str(launch_hold.vm_state.SOCKETS),
            "vms": vms,
        }
        held = queue_share.hold(launch_hold.RESERVE_PREFIX, entry)
        assert held is not None
        assert launch_hold.reserved() == []
        held.close()

    def test_many_nodes(
        self,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        nodes = [
            VMInfo(name=f"c-{i}", ip="", kernel_args="x" * 1000)
            for i in range(100)
        ]
        with launch_hold.reserve(nodes):
            assert len(launch_hold.reserved()) == 100

    def test_keeps_the_host_defaults(self) -> None:
        vm = VMInfo(name="a", ip="", mem=5, vcpus=3)
        assert launch_hold.of_counted(launch_hold.counted(vm)) == vm

    def test_init_on_free_and_a_record_from_before_it(self) -> None:
        vm = VMInfo(name="a", ip="", init_on_free=False)
        d = launch_hold.counted(vm)
        assert launch_hold.of_counted(d) == vm
        del d["init_on_free"]
        assert launch_hold.of_counted(d) == VMInfo(name="a", ip="")

    @pytest.mark.parametrize("bad", [float("inf"), "x", [], None])
    def test_a_size_that_is_none(self, bad: object) -> None:
        d = launch_hold.counted(VMInfo(name="a", ip=""))
        assert launch_hold.of_counted({**d, "mem": bad}) is None

    @pytest.mark.parametrize(
        ("mem", "ends", "starts"),
        [(700, False, True), (900, False, False), (700, True, False)],
    )
    def test_a_node_starts_unchecked_in_the_room_kept_for_it(
        self,
        tmp_vmdir: Path,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        mem: int,
        ends: bool,
        starts: bool,
    ) -> None:
        """Not a bigger one, nor when who reserved the room has ended
        by the time the node has the launch lock."""
        node = VMInfo(name="c-0", ip="", mem=700)
        vm = _make_vm(tmp_vmdir, name="c-0", mem=mem)
        started = []
        monkeypatch.setattr(vm_launch, "_launchable", lambda v, i: True)
        monkeypatch.setattr(
            qemu_run, "_start_qemu", lambda v, **k: started.append(v.name)
        )
        monkeypatch.setattr(
            admission,
            "_memory_shortfall",
            lambda *a, **k: admission._Shortfall("no room", False),
        )
        kept = launch_hold.reserve([node])
        kept.__enter__()
        if ends:
            monkeypatch.setattr(
                admission,
                "_read_working_sets",
                lambda: kept.__exit__(None, None, None),
            )
        with nullcontext() if starts else pytest.raises(SystemExit):
            vm_launch.launch_together([vm])
        assert started == (["c-0"] if starts else [])
        if not ends:
            kept.__exit__(None, None, None)

    def test_a_fork_counts_whole(
        self,
        tmp_vmdir: Path,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        vm = _make_vm(tmp_vmdir, name="c-0", mem=1600)
        vm.fork_mb = 500
        asked = []
        monkeypatch.setattr(
            admission,
            "_memory_shortfall",
            lambda v, *o, **k: asked.append(v.fork_mb or v.mem),
        )
        with admission.room_for([vm]):
            [seen] = launch_hold.reserved()
            assert seen.mem == 1600
        assert asked == [1600]
        assert vm.fork_mb == 500

    @pytest.mark.parametrize("kind", ["", mem_pool.NODE])
    def test_a_single_vm_is_no_node(
        self,
        tmp_vmdir: Path,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        kind: str,
    ) -> None:
        """Nodes are expected to hold less memory than a VM of its own."""
        vm = _make_vm(tmp_vmdir, name="c-0")
        monkeypatch.setattr(
            admission, "_memory_shortfall", lambda *a, **k: None
        )
        with admission.room_for([vm], kind=kind):
            assert admission._kind(vm) == (kind or mem_pool.SINGLE)
            assert [v.name for v in launch_hold.reserved()] == ["c-0"]


class TestMixed:
    """Each guest counts by its own RAM, whichever comes first."""

    @pytest.mark.parametrize("unmerged_first", [True, False])
    def test_committed(
        self,
        tmp_vmdir: Path,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        unmerged_first: bool,
    ) -> None:
        # 6000 MiB in all: the unmerged guest counts 4000, the other 2000.
        budget = host_memory.MemoryBudget(4000, "MemTotal", 1000, 2.0)
        monkeypatch.setattr(host_memory, "memory_budget", lambda c=None: budget)
        monkeypatch.setattr(admission, "_live_shortfall", lambda *a, **k: None)
        vms = [
            VMInfo(name="a", ip="", mem=2000, no_ksm=unmerged_first),
            VMInfo(name="b", ip="", mem=2000, no_ksm=not unmerged_first),
        ]
        assert admission._memory_shortfall(*vms) is None
        vms[1].mem += 1
        assert admission._memory_shortfall(*vms) is not None

    @pytest.mark.parametrize("unmerged", [[True, False], [False, True]])
    def test_live(
        self, monkeypatch: pytest.MonkeyPatch, unmerged: list[bool]
    ) -> None:
        live = host_memory.LiveMemory(9000)
        monkeypatch.setattr(mem_packing, "settings", lambda: None)
        monkeypatch.setattr(
            admission, "live_headroom", lambda **k: (5000, live)
        )
        monkeypatch.setattr(
            admission, "admitted_mb", lambda m, u: m * (2 if u else 1)
        )
        verdict = admission.live_admits([1000, 1000], unmerged)
        assert verdict is not None and verdict[:2] == (True, 3000)


class TestDisk:
    FLOOR = 15 * GIB

    def _statvfs(self, free: int, size: int = 1000 * GIB) -> Any:
        return lambda _p: SimpleNamespace(
            f_bavail=free // 4096, f_blocks=size // 4096, f_frsize=4096
        )

    def _machine(self, d: Path, name: str, root: int) -> Any:
        return disk_floor.new_machine(d, root, 0, [name], root_dir=d)

    def _short(self, m: Any, st: Any, first: Any) -> str | None:
        with _waiting("disk", first.as_dict()), _wait("disk") as mine:
            return disk_floor.create_shortfall(self.FLOOR, m, st, line=mine)

    def test_the_first_in_line_keeps_its_room(self, tmp_path: Path) -> None:
        first = self._machine(tmp_path, "first", 10 * GIB)
        mine = self._machine(tmp_path, "mine", 3 * GIB)
        # Room for either, not both; then for both.
        short = self._short(mine, self._statvfs(27 * GIB), first)
        assert short is not None and "the other" in short
        assert self._short(mine, self._statvfs(40 * GIB), first) is None

    def test_other_filesystems_and_big_ones_hold_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        there = tmp_path / "there"
        there.mkdir()
        st = self._statvfs(27 * GIB)
        big = self._machine(tmp_path, "first", 251 * GIB)
        assert self._short(self._machine(tmp_path, "a", GIB), st, big) is None
        real = disk_floor.device_of
        monkeypatch.setattr(
            disk_floor,
            "device_of",
            lambda p: 1 if Path(p) == there else real(p),
        )
        first = self._machine(there, "first", 12 * GIB)
        assert self._short(self._machine(tmp_path, "b", GIB), st, first) is None

        # The first on this filesystem is behind one waiting for another.
        here = self._machine(tmp_path, "here", 11 * GIB)
        small = self._machine(tmp_path, "c", 2 * GIB)
        with _waiting("disk", first.as_dict()):
            assert self._short(small, st, here) is not None

    def test_the_share_is_of_all_it_writes_there(self, tmp_path: Path) -> None:
        big = disk_floor.new_machine(
            tmp_path, 200 * GIB, 200 * GIB, ["first"], root_dir=tmp_path
        )
        mine = self._machine(tmp_path, "mine", GIB)
        assert self._short(mine, self._statvfs(27 * GIB), big) is None

    @pytest.mark.parametrize("bad", [{}, {"root": float("inf")}, {"ram": 3}])
    def test_a_want_it_cannot_read_holds_nothing(
        self, tmp_path: Path, bad: dict[str, Any]
    ) -> None:
        want = self._machine(tmp_path, "first", 10 * GIB).as_dict()
        mine = self._machine(tmp_path, "mine", 3 * GIB)
        want = {**want, **bad} if bad else {}
        with _waiting("disk", want), _wait("disk") as line:
            short = disk_floor.create_shortfall(
                self.FLOOR, mine, self._statvfs(27 * GIB), line=line
            )
        assert short is None

    def test_a_wait_ends_when_there_is_room(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        free = [10 * GIB]
        monkeypatch.setattr(
            disk_floor, "_statvfs", lambda p: self._statvfs(free[0])(p)
        )
        monkeypatch.setattr(disk_floor, "POLL_SECONDS", 0.01)
        mine = self._machine(tmp_path, "mine", GIB)
        threading.Timer(0.1, lambda: free.__setitem__(0, 40 * GIB)).start()
        assert disk_floor.wait_for_room(self.FLOOR, mine, 30) >= 0.05
        assert host_wait._places("disk") == []


class TestBuilds:
    def _plan(self, **kw: Any) -> build_budget.Grant | None:
        s = build_budget.Settings(
            max_jobs=8,
            max_jobs_per_build=8,
            min_jobs=2,
            reserve_mb=0,
            job_mb=1,
            memory_limit=False,
            slots=Path("/nonexistent"),
        )
        return build_budget.plan(s, base_mb=0, avail_mb=None, others=[], **kw)

    def test_the_first_in_line_keeps_its_jobs(self) -> None:
        first = build_budget.Grant(6, 0)
        grant = self._plan(first=first)
        assert grant is not None and grant.jobs == 2
        assert self._plan(first=first, want=4) is None
        assert self._plan(first=first, want=2) is not None
        # Alone, a build always runs.
        assert self._plan(want=40) is not None

    def test_a_want_it_cannot_read_holds_nothing(self) -> None:
        want = {"jobs": float("inf"), "mem_mb": "x"}
        with _waiting("build", want), _wait("build") as mine:
            assert build_budget._wanted(mine.first()) == build_budget.Grant(
                0, 0
            )

    def test_slots_go_in_the_order_they_came(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(build_budget, "_usable_cpus", lambda: 8)
        monkeypatch.setattr(build_budget, "POLL_SECONDS", 0.02)
        order = []

        def build(what: str, want: int) -> None:
            with build_budget.slot("lustre", what=what, want=want):
                order.append(what)
                time.sleep(0.1)

        threads = []
        with build_budget.slot("lustre", what="/a", want=6):
            for what, want in (("/big", 8), ("/small", 2)):
                t = threading.Thread(target=build, args=(what, want))
                t.start()
                threads.append(t)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if len(host_wait._places("build")) == len(threads):
                        break
                    time.sleep(0.01)
            time.sleep(0.1)
            assert order == []
        for t in threads:
            t.join(10)
        assert order == ["/big", "/small"]


class TestWindows:
    def _launch(
        self, monkeypatch: pytest.MonkeyPatch, free_mb: int, **kw: Any
    ) -> list[str]:
        started: list[str] = []
        w = whpx_launch
        plan = SimpleNamespace(ram_dir=None)
        monkeypatch.setattr(w.whpx, "network_launch", nullcontext)
        monkeypatch.setattr(w.whpx, "ensure_network", lambda: "net")
        monkeypatch.setattr(w.launch_hold, "_launch_lock", nullcontext)
        monkeypatch.setattr(w.qemu_run, "is_running", lambda vm: False)
        monkeypatch.setattr(w.admission, "_MEMORY_POLL_SECONDS", 0.01)
        monkeypatch.setattr(
            w.whpx,
            "memory_shortfall",
            lambda sizes, **k: (
                ("no room", True) if sum(sizes) > free_mb else None
            ),
        )
        monkeypatch.setattr(
            w, "_start", lambda vm, *a, **k: started.append(vm.name)
        )
        w.launch(VMInfo(name="w", ip="", mem=1000), plan=plan, **kw)
        return started

    def test_the_first_in_line_keeps_its_room(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        with _waiting("whpx", {"mem_mb": 2000}):
            with pytest.raises(SystemExit):
                self._launch(monkeypatch, 2500, wait_seconds=0.05)
            assert "held for the other" in capsys.readouterr().err
            assert self._launch(monkeypatch, 3000, wait_seconds=5) == ["w"]
            # One that does not wait takes what there is.
            assert self._launch(monkeypatch, 2500) == ["w"]
        with _waiting("whpx", {"mem_mb": 20000}):
            assert self._launch(monkeypatch, 2500, wait_seconds=5) == ["w"]

    def test_a_wait_joins_the_line(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = []
        real = host_wait.Wait.again

        def again(wait: Any, *a: Any, **k: Any) -> None:
            real(wait, *a, **k)
            seen.extend(p.want for _, p in host_wait._places("whpx"))

        monkeypatch.setattr(host_wait.Wait, "again", again)
        with pytest.raises(SystemExit):
            self._launch(monkeypatch, 10, wait_seconds=0.05)
        assert seen and seen[0] == {"mem_mb": 1000}
        assert host_wait._places("whpx") == []
