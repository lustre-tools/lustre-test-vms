"""Starts that overlap: launch_hold and vm_launch.launch_together."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest

from ltvm_pkg import (
    admission,
    bridge_addresses,
    disk_reserve,
    fork_net,
    host_memory,
    l3_bind,
    launch_hold,
    mem_packing,
    mem_pool,
    qemu_run,
    shmrdma,
    vcpu_pin,
    vm_launch,
)
from ltvm_pkg.vm_state import VMInfo
from tests.test_qemu_run import _make_vm, tmp_vmdir  # noqa: F401

pytestmark = pytest.mark.usefixtures("tmp_vmdir")


def _vm(tmp: Path, name: str, **fields: object) -> VMInfo:
    vm = _make_vm(tmp, name=name, mem=1000)
    for key, value in fields.items():
        setattr(vm, key, value)
    vm.overlay_path.touch()
    vm.save()
    return vm


class TestHold:
    def test_counts_until_it_ends(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _vm(tmp_vmdir, "a", pid=0)
        assert not admission._running_vms()
        with launch_hold.hold(["a"]):
            assert launch_hold.held("a")
            assert [(v.name, v.pid) for v in admission._running_vms()] == [
                ("a", 0)
            ]
            assert not admission._running_vms(skip="a")
            disks = disk_reserve.node_disks("a")
            assert disks is not None and disks.running
            # Recorded and still held: one VM, at its pid.
            vm.update_pid(41)
            with patch.object(
                qemu_run, "is_running", side_effect=lambda v: v.pid == 41
            ):
                assert [v.pid for v in admission._running_vms()] == [41]
        assert not launch_hold.held("a")
        assert not list(tmp_vmdir.glob("sockets/.*.launch.lock"))

    def test_a_stale_pid_reads_as_none(self, tmp_vmdir: Path) -> None:  # noqa: F811
        _vm(tmp_vmdir, "a", pid=99999999)
        with launch_hold.hold(["a"]):
            assert [v.pid for v in admission._running_vms()] == [0]

    def test_a_second_start_of_the_vm_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(launch_hold, "_LOOK_S", 0.05)
        with launch_hold.hold(["a"]):
            with pytest.raises(launch_hold.Starting, match="'a' is already"):
                with launch_hold.hold(["b", "a"]):
                    pytest.fail("held twice")
            assert launch_hold.held("a") and not launch_hold.held("b")

    def test_a_killed_start_lets_go(self, tmp_vmdir: Path) -> None:  # noqa: F811
        _vm(tmp_vmdir, "a")
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import time\n"
                "from ltvm_pkg import launch_hold\n"
                "with launch_hold.hold(['a']):\n"
                "    print('held', flush=True)\n"
                "    time.sleep(60)\n",
            ],
            env=dict(os.environ, LTVM_VM_DIR=str(tmp_vmdir)),
            stdout=subprocess.PIPE,
            text=True,
        )
        assert child.stdout is not None
        try:
            assert child.stdout.readline() == "held\n"
            assert launch_hold.held("a") and admission._running_vms()
        finally:
            child.kill()
            child.communicate()
        # The file is still there, and means nothing.
        assert (tmp_vmdir / "sockets" / ".a.launch.lock").exists()
        assert not launch_hold.held("a") and not admission._running_vms()
        with launch_hold.hold(["a"]):
            assert launch_hold.held("a")


class Host:
    """A host whose QEMUs are pids in a set."""

    def __init__(self) -> None:
        self.live: set[int] = set()
        self.started: list[str] = []
        self.start: Callable[[VMInfo], None] = lambda vm: None
        self.lock = threading.Lock()

    def start_qemu(self, vm: VMInfo, **_kw: object) -> None:
        self.start(vm)
        with self.lock:
            pid = 100 + len(self.started)
            self.started.append(vm.name)
            self.live.add(pid)
        vm.update_pid(pid)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Host:
    host = Host()
    monkeypatch.setattr(admission, "is_macos", lambda: False)
    monkeypatch.setattr(vm_launch, "is_macos", lambda: False)
    monkeypatch.setattr(qemu_run, "is_running", lambda vm: vm.pid in host.live)
    monkeypatch.setattr(qemu_run, "_start_qemu", host.start_qemu)
    monkeypatch.setattr(admission, "_cpu_shortfall", lambda *a: None)
    monkeypatch.setattr(admission, "_share_shortfall", lambda *a: None)
    monkeypatch.setattr(admission, "live_admits", lambda *a, **kw: None)
    _budget(monkeypatch, 100_000)
    return host


def _budget(
    monkeypatch: pytest.MonkeyPatch, mb: int, overcommit: float = 1.0
) -> None:
    budget = host_memory.MemoryBudget(mb, "MemTotal", 0, overcommit)
    monkeypatch.setattr(host_memory, "memory_budget", lambda *a: budget)


def _launch(*groups: list[VMInfo]) -> list[int]:
    """Start every group at the same time: each one's exit code."""

    def one(vms: list[VMInfo]) -> int:
        try:
            vm_launch.launch_together(vms)
        except SystemExit as exc:
            return int(exc.code or 0)
        return 0

    with ThreadPoolExecutor(len(groups)) as pool:
        return list(pool.map(one, groups))


class TestLaunchTogether:
    def test_starts_that_fit_overlap(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
    ) -> None:
        together = threading.Barrier(4, timeout=20)
        host.start = lambda vm: together.wait() and None
        assert (
            _launch(*([_vm(tmp_vmdir, f"v{i}")] for i in range(4))) == [0] * 4
        )
        assert len(host.started) == 4

    def test_room_for_one_starts_one(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _budget(monkeypatch, 1500)
        host.start = lambda vm: time.sleep(0.3)
        codes = _launch(*([_vm(tmp_vmdir, f"v{i}")] for i in range(4)))
        assert sorted(codes) == [0, 1, 1, 1]
        assert len(host.started) == 1

    def test_a_cluster_counts_whole_from_its_check(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """While the first node starts, the second has its room."""
        _budget(monkeypatch, 2500)
        single = _vm(tmp_vmdir, "single")
        codes = []

        def start(vm: VMInfo) -> None:
            if vm.name == "n0":
                codes.extend(_launch([single]))

        host.start = start
        nodes = [_vm(tmp_vmdir, "n0"), _vm(tmp_vmdir, "n1")]
        assert _launch(nodes) == [0]
        assert codes == [1]
        assert host.started == ["n0", "n1"]

    def test_a_failed_start_gives_its_room_back(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _budget(monkeypatch, 1500)

        def fail(vm: VMInfo) -> None:
            assert launch_hold.held(vm.name)
            qemu_run.die("no QEMU")

        host.start = fail
        assert _launch([_vm(tmp_vmdir, "a")]) == [1]
        assert not launch_hold.held("a")
        host.start = lambda vm: None
        assert _launch([_vm(tmp_vmdir, "b")]) == [0]

    def test_a_vm_started_meanwhile_is_not_started_twice(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        vm = _vm(tmp_vmdir, "a")
        stale = VMInfo.load("a")
        assert _launch([vm]) == [0]
        with patch.object(vm_launch, "_launchable", return_value=True):
            assert _launch([stale]) == [1]
        assert "already running" in capsys.readouterr().err

    def test_an_older_ltvm_waits_for_the_starts(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
    ) -> None:
        import fcntl

        def older(vm: VMInfo) -> None:
            with open(tmp_vmdir / ".launch.lock") as lock:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        host.start = older
        assert _launch([_vm(tmp_vmdir, "a")]) == [0]


class TestBudgetOfACluster:
    """The running VMs together may commit the budget times the
    overcommit, and no VM more than the budget: each VM is held to the
    second, never the sum of a cluster's nodes."""

    @pytest.mark.parametrize(
        ("overcommit", "mems", "fits"),
        [
            (1.0, [61440], True),
            (1.0, [61441], False),
            (1.0, [16384] * 3, True),
            (1.0, [16384] * 4, False),
            (2.0, [61441], False),
            # 81920 MiB, above the budget and under twice it.
            (2.0, [16384] * 5, True),
            (2.0, [16384] * 7, True),
            (2.0, [16384] * 8, False),
            (2.0, [4096, 4096, 61441], False),
        ],
    )
    def test_each_vm_and_the_sum(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
        monkeypatch: pytest.MonkeyPatch,
        overcommit: float,
        mems: list[int],
        fits: bool,
    ) -> None:
        _budget(monkeypatch, 61440, overcommit)
        vms = [
            VMInfo(name=f"n{i}", ip="", mem=mem) for i, mem in enumerate(mems)
        ]
        names = {vm.name for vm in vms}
        # The host is idle: what does not fit now never will, so a wait
        # is refused at once too.
        for wait in (0, 600):
            with pytest.raises(SystemExit) if not fits else nullcontext():
                with admission.room_for(vms, wait):
                    assert {v.name for v in launch_hold.reserved()} == names

    def test_it_waits_for_what_a_stopped_vm_would_free(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _budget(monkeypatch, 61440, 2.0)
        monkeypatch.setattr(
            admission, "running_vm_memory", lambda **kw: [("old", 50000)]
        )
        vms = [VMInfo(name=f"n{i}", ip="", mem=16384) for i in range(5)]
        short = admission._memory_shortfall(*vms)
        assert short is not None and short.fits_when_idle
        # 50000 + 81920 - 122880
        assert "shortfall:    9040 MiB" in short.message


class TestKeepRoom:
    """A VM stopped to be started again (a memory restore)."""

    def test_no_other_start_takes_it(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _budget(monkeypatch, 1500)
        vm, other = _vm(tmp_vmdir, "a"), _vm(tmp_vmdir, "b")
        assert _launch([vm]) == [0]
        with admission.keep_room([vm]) as kept:
            assert kept == {"a"}
            host.live.clear()
            vm.update_pid(0)
            assert _launch([other]) == [1]
            vm_launch.launch_qemu(vm, kept=True)
        assert host.started == ["a", "a"]
        assert not launch_hold.held("a")
        assert [v.name for v in admission._running_vms()] == ["a"]

    def test_it_comes_back_on_a_host_that_filled_up(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        vm = _vm(tmp_vmdir, "a")
        assert _launch([vm]) == [0]
        for name in ("live_admits", "_cpu_shortfall", "_share_shortfall"):
            monkeypatch.setattr(admission, name, lambda *a, **kw: pytest.fail())
        _budget(monkeypatch, 500)
        with admission.keep_room([vm]):
            host.live.clear()
            vm.update_pid(0)
            vm_launch.launch_qemu(vm, kept=True)
        assert host.started == ["a", "a"]

    def test_a_stopped_vm_has_none_to_keep(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        vm = _vm(tmp_vmdir, "a")
        _budget(monkeypatch, 500)
        with admission.keep_room([vm]) as kept:
            assert kept == set() and not launch_hold.held("a")
            with pytest.raises(SystemExit):
                vm_launch.launch_qemu(vm)
        assert host.started == []


class TestPlacement:
    @pytest.fixture(autouse=True)
    def _pins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cores = [vcpu_pin.Core((i, i + 4)) for i in range(4)]
        nodes = {cpu: 0 for cpu in range(8)}
        monkeypatch.setattr(vcpu_pin, "unsupported", lambda: None)
        monkeypatch.setattr(vcpu_pin, "host_cores", lambda: cores)
        monkeypatch.setattr(vcpu_pin, "cpu_nodes", lambda: nodes)
        monkeypatch.setattr(vcpu_pin, "cpu_busy", lambda *a: {})

    def test_overlapping_starts_take_different_cores(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        together = threading.Barrier(2, timeout=20)
        plans: dict[str, set[int]] = {}

        def start(vm: VMInfo, *, place: qemu_run._Place, **kw: object) -> None:
            assert place.pin is not None
            plans[vm.name] = set(place.pin.cpus)
            together.wait()

        monkeypatch.setattr(qemu_run, "_start_qemu", start)
        vms = [[_vm(tmp_vmdir, n, pin=True)] for n in ("a", "b")]
        assert _launch(*vms) == [0, 0]
        assert plans["a"] and not plans["a"] & plans["b"]

    def test_l3_group_of_a_start_counts(self, tmp_vmdir: Path) -> None:  # noqa: F811
        _vm(tmp_vmdir, "a", l3_cpus="4-7", vcpus=4)
        groups = [
            l3_bind.Group(tuple(range(4))),
            l3_bind.Group((4, 5, 6, 7)),
        ]
        assert l3_bind.group_load("b", groups) == [0, 0]
        with launch_hold.hold(["a"]):
            assert l3_bind.group_load("b", groups) == [0, 4]

    def test_ports_of_starting_forks_are_not_given_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ports = iter([5001, 5002])

        class Listener:
            def __enter__(self) -> Listener:
                return self

            def __exit__(self, *a: object) -> None: ...

            def bind(self, address: object) -> None: ...

            def getsockname(self) -> tuple[str, int]:
                return "", next(ports)

        monkeypatch.setattr(vm_launch.socket, "socket", Listener)
        assert vm_launch._free_port({5001}) == 5002


class TestReaders:
    def test_pooled_counts_a_start_once(
        self,
        tmp_vmdir: Path,  # noqa: F811
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Its QEMU is up and its pid not recorded: not a stranger's."""
        vm = _vm(tmp_vmdir, "a")
        proc = tmp_path / "proc"
        for pid, pidfile in ((11, vm.pid_path), (12, "/else.pid")):
            (proc / str(pid)).mkdir(parents=True)
            argv = f"qemu-system-x86_64\0-m\0{4096}\0-pidfile\0{pidfile}\0"
            (proc / str(pid) / "cmdline").write_text(argv)
        monkeypatch.setattr(mem_pool, "PROC", proc)
        got = mem_pool.foreign_qemus(set(), 0.25, None, [str(vm.pid_path)])
        assert [t.name for t in got] == ["qemu 12"]

    def test_remembered_qemus(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mem_pool, "PROC", tmp_path)

        def proc(pid: int, argv0: str) -> None:
            (tmp_path / str(pid)).mkdir()
            (tmp_path / str(pid) / "cmdline").write_text(argv0 + "\0")

        proc(1, "init")
        proc(2, "/usr/bin/qemu-system-x86_64")
        assert mem_pool.qemu_pids() == {2}
        proc(3, "qemu-kvm")
        (tmp_path / "2" / "cmdline").unlink()
        (tmp_path / "2").rmdir()
        assert mem_pool.qemu_pids() == {3}

    def test_the_busy_sample_is_topped_up(
        self,
        tmp_vmdir: Path,  # noqa: F811
        host: Host,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(mem_packing, "host_cpus", lambda: 10)
        monkeypatch.setattr(admission, "_expected_cpus", lambda *a: 2.0)
        host.live = {1, 2}
        _vm(tmp_vmdir, "old", pid=1, last_boot=100)
        _vm(tmp_vmdir, "new", pid=2, last_boot=201)
        _vm(tmp_vmdir, "next")
        with launch_hold.hold(["next"]):
            assert admission._with_new_guests(0.1, 200.5, "") == pytest.approx(
                0.5
            )

    def test_a_daemon_keeps_a_vm_that_is_starting(
        self,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        d = shmrdma.Daemon("tester", os.geteuid(), tmp_vmdir)
        _vm(tmp_vmdir, "a", shmrdma="auto")
        assert not shmrdma.attached_vms(d)
        with launch_hold.hold(["a"]):
            assert shmrdma.attached_vms(d) == ["a"]


class TestProbe:
    @pytest.fixture(autouse=True)
    def _bridge(
        self,
        tmp_vmdir: Path,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> Iterator[None]:
        self.asked: list[tuple[str, bool]] = []
        self.locked = False
        self.answer = False
        real = bridge_addresses._locked

        from contextlib import contextmanager

        @contextmanager
        def locked() -> Iterator[Path]:
            with real() as root:
                self.locked = True
                yield root
                self.locked = False

        def answers(address: str, own: frozenset[str] = frozenset()) -> bool:
            self.asked.append((address, self.locked))
            return self.answer

        shared = tmp_vmdir / "shared"
        shared.mkdir()
        monkeypatch.setattr(bridge_addresses, "HOST_STATE", shared)
        monkeypatch.setattr(bridge_addresses, "enabled", lambda: True)
        monkeypatch.setattr(bridge_addresses, "_booting_addresses", set)
        monkeypatch.setattr(bridge_addresses, "running_nics", dict)
        monkeypatch.setattr(bridge_addresses, "_locked", locked)
        monkeypatch.setattr(bridge_addresses, "_answers", answers)
        monkeypatch.setattr(bridge_addresses, "_silent", {})
        yield

    def test_a_start_probes_outside_the_lock(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _vm(tmp_vmdir, "a")
        bridge_addresses.verify_start(vm)
        assert self.asked == [(vm.ip, False)]

    def test_an_old_probe_is_not_trusted(
        self,
        tmp_vmdir: Path,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(bridge_addresses, "_SILENT_S", -1.0)
        vm = _vm(tmp_vmdir, "a")
        bridge_addresses.verify_start(vm)
        assert self.asked == [(vm.ip, False), (vm.ip, True)]

    def test_an_answer_still_refuses(self, tmp_vmdir: Path) -> None:  # noqa: F811
        self.answer = True
        with pytest.raises(bridge_addresses.AddressError):
            bridge_addresses.verify_start(_vm(tmp_vmdir, "a"))

    def test_a_create_probes_before_the_locks(self) -> None:
        from ltvm_pkg import vm_net

        with vm_net.alloc_ip("a") as ips:
            assert self.asked == [(ips[0], False)]
        self.asked.clear()
        ip = f"{vm_net.subnet_for_nic(0)}.77"
        with vm_net.alloc_ip("a", explicit_ip=ip):
            assert self.asked == [(ip, False)]


def test_two_nodes_do_not_remake_one_network_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager, nullcontext

    up: list[int] = []

    @contextmanager
    def serve(path: Path, shared: bool) -> Iterator[None]:
        time.sleep(0.1)
        up.append(1)
        yield

    monkeypatch.setattr(fork_net, "SOCKETS", tmp_path)
    monkeypatch.setattr(
        fork_net, "_connect", lambda path: nullcontext() if up else None
    )
    monkeypatch.setattr(fork_net, "_serve", serve)

    def join(_i: int) -> None:
        with fork_net.rejoin(tmp_path / "net" / "sock"):
            time.sleep(0.2)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(join, range(2)))
    assert up == [1]
