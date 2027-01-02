"""Pooled packing on macOS: what it reads there (mac_host), and how
that reaches admission, the queue's watcher and the fork budgets."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import (
    admission,
    disk_usage,
    guest_reclaim,
    host_capacity,
    host_memory,
    mac_host,
    mem_packing,
    mem_pool,
    mem_watch,
    page_reporting,
    resource_estimate,
    suite_shape,
    vm_fork,
)
from ltvm_pkg.mem_watch import HARD, OK, SOFT, Lines, Reading, Watch
from ltvm_pkg.vm_state import VMInfo

on_macos = pytest.mark.skipif(
    sys.platform != "darwin", reason="reads the macOS host"
)

# conftest replaces it on a host with no /proc.
_real_proc_start = mem_watch._proc_start

PODMAN = f"{host_memory.PODMAN_LABEL}m"


@pytest.fixture
def macos(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for module in (
        guest_reclaim,
        mem_packing,
        mem_pool,
        mem_watch,
        resource_estimate,
        host_memory,
        admission,
    ):
        monkeypatch.setattr(module, "is_macos", lambda: True)
    # A Mac has no /proc, where a test's pids may be this host's.
    monkeypatch.setattr(mem_pool, "PROC", tmp_path / "no-proc")
    monkeypatch.setattr(mac_host, "_held", (-1e9, {}))


@on_macos
class TestThisMac:
    """The real host, against what other tools say of it."""

    def test_memory(self) -> None:
        stats = mac_host.vm_stats()
        assert stats is not None
        out = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
        said = {
            k: int(v.strip(" ."))
            for k, _, v in (x.partition(":") for x in out.splitlines()[1:])
        }
        total = os.sysconf("SC_PHYS_PAGES")
        for key, line in (
            ("internal", "Anonymous pages"),
            ("external", "File-backed pages"),
            ("wire", "Pages wired down"),
            ("compressor", "Pages occupied by compressor"),
        ):
            assert abs(stats[key] - said[line]) < total // 20, key
        mb = total * os.sysconf("SC_PAGE_SIZE") >> 20
        assert 0 < (mac_host.available_mb(mb) or 0) < mb
        assert mac_host.swapped_out() >= 0

    def test_cpu_ticks_advance(self) -> None:
        a = mac_host.cpu_ticks()
        time.sleep(0.1)
        b = mac_host.cpu_ticks()
        assert a and b
        assert b[1] > a[1] and 0 <= b[0] - a[0] <= b[1] - a[1]

    def test_a_process(self) -> None:
        before = time.time()
        argv = [sys.executable, "-c", "import time; time.sleep(60)", "x y"]
        with subprocess.Popen(argv) as p:
            try:
                time.sleep(0.2)
                assert p.pid in mac_host.pids()
                assert "ython" in os.path.basename(mac_host.exe(p.pid))
                assert mac_host.argv(p.pid)[1:] == argv[1:]
                at = mac_host.started(p.pid)
                assert at and abs(at[0] - before) <= 2
                held = mac_host.footprints([p.pid, 0])
                assert held.keys() == {p.pid} and held[p.pid] < 50
            finally:
                p.kill()
        assert mac_host.argv(p.pid) == []
        assert mac_host.started(p.pid) is None
        assert mac_host.cpu_seconds(p.pid) is None
        assert mac_host.footprints([p.pid]) == {}

    def test_own_cpu_time(self) -> None:
        used = mac_host.cpu_seconds(os.getpid())
        assert used is not None
        assert abs(used - time.process_time()) < 1


@on_macos
def test_a_process_s_command_line_and_environment() -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()", "", "a b"],
        stdin=subprocess.PIPE,
        env={**os.environ, "LTVM_PLANTED": "YES"},
    )
    try:
        deadline = time.monotonic() + 10
        while mac_host.argv(child.pid)[-2:] != ["", "a b"]:
            assert time.monotonic() < deadline, "child never exec'd"
            time.sleep(0.01)
        assert mac_host.started_with(child.pid, "LTVM_PLANTED=YES")
        assert not mac_host.started_with(child.pid, "LTVM_PLANTED=NO")
        assert not mac_host.started_with(child.pid, "a b")
    finally:
        child.communicate(b"")
    assert mac_host.argv(child.pid) == []


class TestHeld:
    def test_the_answers_are_shared_for_a_while(
        self, macos: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: list[set[int]] = []

        def footprints(which: Any) -> dict[int, int]:
            asked.append(set(which))
            return {p: p * 100 for p in which if p != 9}

        monkeypatch.setattr(mac_host, "footprints", footprints)
        monkeypatch.setattr(mac_host, "qemus", lambda: {1, 2})
        assert mac_host.held_mb(1) == 100
        assert mem_packing.pss_mb(2) == 200
        assert mem_pool.held_mb(2, {}) == 200
        assert admission.resident_mb(2) == 200
        assert asked == [{1, 2}]
        # One that started since is asked about.
        assert mac_host.held_mb(3) == 300
        assert asked[-1] == {1, 2, 3}
        assert mem_packing.pss_mb(9) is None
        assert mem_pool.rss_mb(9) == 0
        assert mac_host.held_mb(0) is None

    def test_a_failing_tool_is_not_run_for_every_guest(
        self, macos: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runs = []

        def hang(argv: list[str], **kw: Any) -> None:
            runs.append(argv)
            raise subprocess.TimeoutExpired(argv, kw["timeout"])

        monkeypatch.setattr(mac_host, "qemus", lambda: {5, 6})
        monkeypatch.setattr(mac_host.subprocess, "run", hang)
        assert [mac_host.held_mb(p) for p in (5, 6, 5)] == [None] * 3
        assert len(runs) == 1

    def test_footprints_output(self, monkeypatch: pytest.MonkeyPatch) -> None:
        out = (
            "qemu-system-aarch64 [46368]: 64-bit    Footprint: 70254592 B "
            "(16384 bytes per page)\n"
            "x [1]: 64-bit (translated)   Footprint: 1048576 B (16384 "
            "bytes per page)\n    phys_footprint: 999999999 B\n"
            "Summary Footprint: 71303168 B\n"
        )
        seen: list[list[str]] = []

        def run(argv: list[str], **kw: Any) -> Any:
            seen.append(argv)
            return SimpleNamespace(stdout=out)

        monkeypatch.setattr(mac_host.subprocess, "run", run)
        assert mac_host.footprints([46368, 1]) == {46368: 67, 1: 1}
        assert seen[0][-4:] == ["-p", "46368", "-p", "1"]
        assert mac_host.footprints([]) == {}
        assert len(seen) == 1


class TestQemus:
    def test_foreign_qemus(
        self, macos: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        argv = {
            5: ["/opt/qemu-system-aarch64", "-name", "a", "-m", "2048"],
            6: [],  # another user's
        }
        monkeypatch.setattr(mac_host, "qemus", lambda: {4, 5, 6})
        monkeypatch.setattr(mac_host, "argv", lambda pid: argv[pid])
        monkeypatch.setattr(
            mac_host, "exe", lambda pid: "/x/qemu-system-aarch64"
        )
        monkeypatch.setattr(mac_host, "held_mb", lambda pid: {5: 1024}.get(pid))
        got = mem_pool.foreign_qemus({4}, 0.25)
        assert [(t.name, t.held, t.growth) for t in got] == [
            ("qemu a", 1024, 256),
            ("qemu 6", 0, 0),
        ]

    def test_guest_reclaim_from_the_command_line(
        self, macos: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        append = f"root=x {guest_reclaim.REPORTING_ORDER} "
        append += guest_reclaim.INIT_ON_FREE
        argv = ["qemu", "-device", page_reporting.DEVICE, "-append", append]
        monkeypatch.setattr(mac_host, "argv", lambda pid: argv)
        assert guest_reclaim.booted_with(5)
        monkeypatch.setattr(mac_host, "argv", lambda pid: [])
        assert not guest_reclaim.booted_with(5)

    def test_a_guests_cpu(
        self, macos: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mac_host, "started", lambda pid: (100, pid))
        monkeypatch.setattr(mac_host, "cpu_seconds", lambda pid: pid / 2)
        assert resource_estimate.process_cpu([3, 4]) == (
            ((3, "100.000003"), (4, "100.000004")),
            3.5,
        )
        monkeypatch.setattr(mac_host, "cpu_seconds", lambda pid: None)
        assert resource_estimate.process_cpu([3]) is None


class TestWatcher:
    def test_reading(
        self, macos: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live: list[Any] = [host_memory.LiveMemory(5000)]
        monkeypatch.setattr(host_memory, "live_memory", lambda: live[0])
        monkeypatch.setattr(mac_host, "swapped_out", lambda: 70)
        page = os.sysconf("SC_PAGE_SIZE") // 1024
        assert mem_watch.read_host(1.0) == Reading(
            1.0, 5000, swapout=70, page_kb=page
        )
        live[0] = host_memory.LiveMemory(5000, "critical")
        got = mem_watch.read_host(1.0)
        assert got is not None and got.critical
        live[0] = None
        assert mem_watch.read_host(1.0) is None

    def test_levels(self) -> None:
        packing = mem_packing.Packing(0.5, 4, 5, mode="pooled", swap_soft=64)
        w = Watch(Lines(4096, 2048, 1024, 3072), packing)
        w.step(Reading(0, 9000, page_kb=16), [])
        assert w.level == OK
        # 5,000 pages of 16 KiB in a second.
        w.step(Reading(1, 9000, swapout=5000, page_kb=16), [])
        assert w.level == SOFT and "78 MB/s" in w.reason
        w.step(Reading(2, 9000, swapout=5000, critical=True), [])
        assert w.level == HARD

    def test_a_running_queue_is_watching(
        self, macos: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        starts = {os.getpid(): (5, 7)}
        monkeypatch.setattr(mac_host, "started", starts.get)
        monkeypatch.setattr(mem_watch, "_proc_start", _real_proc_start)
        mem_watch.write_watching(tmp_path, [])
        owner = f"{mem_watch.QUEUE_OWNER}{tmp_path}"
        assert mem_watch.evictable(owner, "a")
        starts[os.getpid()] = (6, 7)
        assert not mem_watch.evictable(owner, "a")
        starts.clear()
        assert not mem_watch.evictable(owner, "a")


class TestPodman:
    @pytest.fixture
    def machine(
        self, macos: None, monkeypatch: pytest.MonkeyPatch
    ) -> dict[int, str]:
        procs = {
            10: "/opt/vfkit",
            11: "/S/com.apple.Virtualization.VirtualMachine",
            12: "/S/com.apple.Virtualization.VirtualMachine",
        }
        starts = {10: (100, 0), 11: (50, 0), 12: (101, 0)}
        monkeypatch.setattr(
            host_memory, "podman_machine_memory", lambda: [(PODMAN, 8192)]
        )
        monkeypatch.setattr(mac_host, "pids", lambda: list(procs))
        monkeypatch.setattr(mac_host, "exe", lambda pid: procs[pid])
        monkeypatch.setattr(
            mac_host, "argv", lambda pid: ["vfkit", "/x/m.sock"]
        )
        monkeypatch.setattr(mac_host, "started", starts.get)
        monkeypatch.setattr(
            mac_host, "footprints", lambda pids: {p: p * 100 for p in pids}
        )
        return procs

    def test_a_running_machine_may_grow(self, machine: dict[int, str]) -> None:
        (got,) = host_memory.podman_tenants(0.25)
        assert (got.held, got.growth) == (2200, (8192 - 2200) // 4)

    def test_a_stopped_machine_is_not_counted(
        self, machine: dict[int, str]
    ) -> None:
        del machine[10]
        assert host_memory.podman_tenants(0.25) == []


class TestShares:
    """Queue guests count at what they were seen to hold on a Mac."""

    @pytest.mark.parametrize(
        ("reclaim", "single", "node"), [(True, 0.46, 0.26), (False, 0.72, 0.72)]
    )
    def test_priors(
        self, macos: None, reclaim: bool, single: float, node: float
    ) -> None:
        packing = mem_packing.Packing(0.5, 4, 5, mode="pooled", k=0, react=0)

        def need(kind: str) -> int:
            return mem_pool.plan(
                20000,
                0,
                [],
                [],
                [(1792, kind, False, True)],
                packing,
                False,
                reclaim,
            ).need

        assert abs(need(mem_pool.SINGLE) - single * 2048) <= 1
        assert abs(need(mem_pool.NODE) - node * 2048) <= 1

    def test_linux_without_ksm_gains_nothing_from_reclaim(self) -> None:
        assert not mem_pool.reclaims(False, True)
        assert mem_pool.prior("single", False, True)[0] == 0.72

    def test_running_guests_raise_the_share(self, macos: None) -> None:
        guests = [
            mem_pool.Guest(
                str(i), 2048, 1536, evictable=True, age=900, reclaim=True
            )
            for i in range(3)
        ]
        packing = mem_packing.Packing(0.5, 4, 5, mode="pooled")
        room = mem_pool.plan(20000, 0, guests, [], [], packing, False, True)
        assert room.shares["single reclaim"] == 0.75
        assert room.shares["node reclaim"] == 0.26

    def test_reclaim_is_the_reporting_order_alone(self, macos: None) -> None:
        assert guest_reclaim.active(guest_reclaim.REPORTING_ORDER)
        assert not guest_reclaim.active("page_reporting.x=3 init_on_free=1")

    @pytest.mark.parametrize(
        ("held", "nodes", "want"),
        [(300, 1, 943), (300, 3, 533), (1200, 1, 1500), (1700, 1, 1792)],
    )
    def test_fork_budget(
        self,
        macos: None,
        monkeypatch: pytest.MonkeyPatch,
        held: int,
        nodes: int,
        want: int,
    ) -> None:
        monkeypatch.setattr(vm_fork, "is_macos", lambda: True)
        monkeypatch.setattr(mem_packing, "pss_mb", lambda pid: held)
        monkeypatch.setattr(guest_reclaim, "expected", lambda vm: True)
        vm = VMInfo(name="t", ip="", mem=1792, pid=5)
        assert vm_fork._budget(vm, nodes) == want

    @pytest.mark.parametrize("macos_host", [True, False])
    def test_a_template_counts_at_its_forecast(
        self,
        monkeypatch: pytest.MonkeyPatch,
        macos: None,
        macos_host: bool,
    ) -> None:
        for module in (host_memory, admission):
            monkeypatch.setattr(module, "is_macos", lambda: macos_host)
        vms = [
            VMInfo(name=n, ip="", mem=1536, pid=0, owner_id="q", fork_ram="/x")
            for n in ("a", "b")
        ]
        memory = resource_estimate.Estimate(450, 0, 1536)
        monkeypatch.setattr(admission, "_memory_vms", lambda skip="": vms)
        monkeypatch.setattr(mem_watch, "evictable", lambda *a: True)
        monkeypatch.setattr(
            mem_watch,
            "forecasts",
            lambda *a: dict.fromkeys("abc", mem_watch.Forecast(memory)),
        )
        monkeypatch.setattr(mac_host, "qemus", lambda: set())
        monkeypatch.setattr(host_memory, "podman_machine_memory", lambda: [])
        packing = mem_packing.Packing(0.5, 4, 5, mode="pooled", k=0, react=0)
        room, _ = admission.pooled_room(
            [1536], True, "c", packing, host_memory.LiveMemory(9000), owner="q"
        )
        want = 450 if macos_host else 1536
        assert (room.need, room.growth) == (want, 2 * want)

    @pytest.mark.parametrize(
        ("kind", "shape", "mean"),
        [
            (disk_usage.FORK, "cluster", 530),
            (disk_usage.ORDINARY, "single", 940),
            (disk_usage.TEMPLATE, "cluster", 450),
            (disk_usage.TEMPLATE, "single", 1550),
        ],
    )
    def test_queue_forecasts(
        self,
        macos: None,
        monkeypatch: pytest.MonkeyPatch,
        kind: str,
        shape: str,
        mean: int,
    ) -> None:
        monkeypatch.setattr(disk_usage, "is_macos", lambda: True)
        spec = suite_shape.parse(f"{shape}:mem=1792", {})
        got = disk_usage.queue_memory(spec, {}, kind)
        nodes, _, _ = suite_shape.size(spec)
        assert got is not None and got.mean == mean * nodes

    def test_compression_does_not_make_room(self, macos: None) -> None:
        """Available memory recovers as the host compresses its guests."""
        packing = mem_packing.Packing(
            0.5, 9, 5, mode="pooled", k=0, react=0, others=1
        )
        guests = [mem_pool.Guest("a", 9000, 9000) for _ in range(2)]
        new = [(1000, "single", True, True)]
        total = 24576
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(host_memory, "_read_meminfo_mb", lambda k: total)
            room = mem_pool.plan(9000, 0, guests, [], new, packing, False)
            assert room.fits
            held = admission.pooled_ceiling(room)
            # 24576 less the 6144 reserve and the 18000 in use.
            assert (held.fits, held.room) == (False, 432)
            assert any("432 MiB left" in x for x in held.describe())
            mp.setattr(admission, "is_macos", lambda: False)
            assert admission.pooled_ceiling(room) is room

    def test_watch_lines_in_percent(
        self, macos: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        conf = tmp_path / "ltvm.conf"
        conf.write_text("[memory]\npacking_soft = 25%\n")
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
        monkeypatch.setattr("platform.system", lambda: "Darwin")
        monkeypatch.setattr(mac_host, "sysctl_int", lambda name: 24 << 30)
        got = mem_packing.settings()
        assert got is not None and got.soft_mb == 6144

    @pytest.mark.usefixtures("macos")
    def test_reserve(self) -> None:
        assert host_memory._memory_reserve(24576, pooled=True) == 1536
        assert host_memory._memory_reserve(65536, pooled=True) == 4096
        assert host_memory._memory_reserve(24576, pooled=False) == 6144
        assert host_memory.watch_reserve(24576) == 1536


class TestFixedGuests:
    """A guest nobody may evict leaves the podman machine its room."""

    @pytest.fixture
    def shortfall(self, macos: None, monkeypatch: pytest.MonkeyPatch) -> Any:
        packing = mem_packing.Packing(0.5, 4, 5, mode="pooled")
        budget = host_memory.MemoryBudget(24576, "MemTotal", 4096, 4, packing)
        others = [
            VMInfo(name="mine", ip="", mem=4096),
            VMInfo(name="q1", ip="", mem=4096, owner_id="suite-queue:/q"),
        ]
        monkeypatch.setattr(admission, "_memory_vms", lambda skip="": others)
        monkeypatch.setattr(
            host_memory, "podman_machine_memory", lambda: [(PODMAN, 8192)]
        )
        monkeypatch.setattr(
            mem_watch, "evictable", lambda owner, *a: bool(owner)
        )
        return lambda mem, owner=None: admission._fixed_shortfall(
            VMInfo(name="new", ip="", mem=mem, owner_id=owner), budget, ()
        )

    def test_a_start_is_held_to_it(self, shortfall: Any) -> None:
        budget = host_memory.MemoryBudget(
            24576,
            "MemTotal",
            4096,
            4,
            mem_packing.Packing(0.5, 4, 5, mode="pooled"),
        )
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(host_memory, "memory_budget", lambda *a: budget)
            mp.setattr(admission, "_live_shortfall", lambda *a, **_kw: None)
            for owner, refused in ((None, True), ("suite-queue:/q", False)):
                vm = VMInfo(name="new", ip="", mem=6145, owner_id=owner)
                got = admission._memory_shortfall(vm)
                assert (got is not None) is refused
                if got:
                    assert "podman machine m" in got.message

    def test_a_cluster_is_held_to_it(
        self,
        shortfall: Any,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        budget = host_memory.MemoryBudget(
            24576,
            "MemTotal",
            4096,
            4,
            mem_packing.Packing(0.5, 4, 5, mode="pooled"),
        )
        live = host_memory.LiveMemory(9000)
        monkeypatch.setattr(host_memory, "memory_budget", lambda *a: budget)
        monkeypatch.setattr(
            admission, "live_admits", lambda *a, **k: (True, 0, 0, live)
        )
        monkeypatch.setattr(admission, "_read_working_sets", lambda: None)
        monkeypatch.setattr(admission, "_cpu_shortfall", lambda *a: None)
        monkeypatch.setattr(mem_packing, "cpu_busy", lambda: 0.0)

        def ask(mem: int, owner: str | None) -> None:
            nodes = [
                VMInfo(name=n, ip="", mem=mem, owner_id=owner)
                for n in ("k-mds1", "k-c")
            ]
            with admission.room_for(nodes):
                pass

        ask(3072, None)
        ask(3073, "suite-queue:/q")
        with pytest.raises(SystemExit):
            ask(3073, None)
        said = capsys.readouterr().err
        assert "18432 MiB (MemTotal 24576 MiB less the reserve)" in said
        assert "VM 'k-mds1' and 1 more" in said

    def test_a_protected_fork_may_fill_its_memory(
        self, macos: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fork = VMInfo(
            name="f", ip="", mem=1536, fork_mb=533, fork_ram="/x", owner_id="q"
        )
        packing = mem_packing.Packing(0.5, 4, 5, mode="pooled")
        monkeypatch.setattr(admission, "_memory_vms", lambda skip="": [fork])
        monkeypatch.setattr(mac_host, "qemus", lambda: set())
        monkeypatch.setattr(host_memory, "podman_machine_memory", lambda: [])
        monkeypatch.setattr(mem_watch, "forecasts", lambda *a: {})
        for evict, mem in ((True, 533), (False, 1536)):
            monkeypatch.setattr(mem_watch, "evictable", lambda *a, e=evict: e)
            guests, _, _ = admission.pooled_inputs(packing)
            assert [g.mem for g in guests] == [mem]

    def test_counts_only_guests_like_it(self, shortfall: Any) -> None:
        # 24576 - 6144 - 8192 - 4096
        assert shortfall(6144) is None
        got = shortfall(6145)
        assert got is not None and got.fits_when_idle
        assert "podman machine m" in got.message
        assert "q1" not in got.message
        assert not shortfall(10241).fits_when_idle

    def test_a_queues_guest_is_not_held_to_it(self, shortfall: Any) -> None:
        assert shortfall(20000, "suite-queue:/q") is None

    @pytest.mark.parametrize(
        ("owner", "want"),
        [
            # The kernel's figure, less what "mine" may yet fault in, what
            # q1 is expected to reach and 1 GiB.
            (None, 14000 - (4096 - 1000) - (1885 - 1000) - 1024),
            ("suite-queue:/q", None),
        ],
    )
    def test_live_room(
        self,
        shortfall: Any,
        monkeypatch: pytest.MonkeyPatch,
        owner: str | None,
        want: int | None,
    ) -> None:
        packing = mem_packing.Packing(0.5, 4, 5, mode="pooled")
        live = host_memory.LiveMemory(6000, compressible_mb=14000)
        monkeypatch.setattr(mem_packing, "settings", lambda: packing)
        monkeypatch.setattr(host_memory, "live_memory", lambda vm=None: live)
        monkeypatch.setattr(admission, "resident_mb", lambda pid: 1000)
        monkeypatch.setattr(guest_reclaim, "expected", lambda vm: True)
        pooled = SimpleNamespace(room=5, need=6)
        monkeypatch.setattr(admission, "pooled_room", lambda *a: (pooled, live))
        got = admission.live_admits([2048], False, "new", owner=owner)
        assert got is not None
        fits, need, room, _ = got
        assert (fits, need, room) == (
            (False, 6, 5) if want is None else (True, 2048, want)
        )
        monkeypatch.setattr(
            host_memory,
            "live_memory",
            lambda vm=None: host_memory.LiveMemory(
                6000, "critical", compressible_mb=14000
            ),
        )
        got = admission.live_admits([2048], False, "new", owner=owner)
        assert got is not None and not got[0]

    def test_host_capacity_reports_it(
        self, shortfall: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        packing = mem_packing.Packing(0.5, 4, 5, mode="pooled")
        budget = host_memory.MemoryBudget(24576, "MemTotal", 3072, 4, packing)
        monkeypatch.setattr(host_memory, "memory_budget", lambda: budget)
        monkeypatch.setattr(admission, "resident_mb", lambda pid: 9999)
        live = host_memory.LiveMemory(2000, compressible_mb=9000)
        # 6144 MiB by the count, 7976 by the live numbers.
        assert host_capacity.fixed_admits(packing, live, 2000) == 3
        live = host_memory.LiveMemory(2000, compressible_mb=3000)
        assert host_capacity.fixed_admits(packing, live, 1900) == 1

    def test_linux_has_no_such_count(
        self, shortfall: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(admission, "is_macos", lambda: False)
        assert shortfall(20000) is None
