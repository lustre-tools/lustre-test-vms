"""[memory] packing = pooled: the admission arithmetic and its readers."""

from __future__ import annotations

import math
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from ltvm_pkg import mem_packing, mem_pool, qemu_run
from ltvm_pkg.mem_pool import NODE, SINGLE, Guest, Tenant
from ltvm_pkg.vm_state import VMInfo
from tests.test_qemu_run import tmp_vmdir  # noqa: F401

# conftest stubs the live reader; its own test needs the real one.
_CPU_BUSY = mem_packing.cpu_busy

P = mem_packing.Packing(0.5, 4.0, 5.0, mode="pooled", k=3.0, react=4.0)


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    conf = tmp_path / "ltvm.conf"
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
    monkeypatch.setattr(mem_packing, "is_macos", lambda: False)
    monkeypatch.setattr(mem_packing.host_ksm, "running", lambda: False)
    mem_packing._warned.clear()
    return conf


class TestSettings:
    def test_pooled_defaults(self, site: Path) -> None:
        site.write_text("[memory]\npacking = pooled\n")
        got = mem_packing.settings()
        assert got is not None and got.pooled
        assert got.cap == mem_packing.DEFAULT_POOLED_CAP
        assert got.k == 3.0 and got.foreign == 0.25
        assert (got.soft_mb, got.hard_mb, got.kill_mb) == (0, 0, 0)

    def test_pooled_needs_no_ksm(self, site: Path) -> None:
        # Without KSM it uses the no-KSM priors; measured falls back.
        site.write_text("[memory]\npacking = measured\n")
        assert mem_packing.settings() is None
        site.write_text("[memory]\npacking = pooled\n")
        assert mem_packing.settings() is not None

    def test_lines_and_knobs(
        self, site: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mem_packing, "_meminfo_mb", lambda key: 102400)
        site.write_text(
            "[memory]\npacking = pooled\npacking_k = 2.5\n"
            "packing_soft = 6G\npacking_hard = 2048\npacking_kill = 1%\n"
            "packing_pause = 30\npacking_evictions = 3\n"
        )
        got = mem_packing.settings()
        assert got is not None
        assert got.k == 2.5
        assert (got.soft_mb, got.hard_mb, got.kill_mb) == (6144, 2048, 1024)
        assert got.pause == 30 and got.evictions == 3

    def test_bad_line_warns(
        self, site: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        site.write_text("[memory]\npacking = pooled\npacking_soft = lots\n")
        got = mem_packing.settings()
        assert got is not None and got.soft_mb == 0
        assert "packing_soft must be" in capsys.readouterr().err


def _q(name: str, held: int, mem: int = 2560, kind: str = SINGLE) -> Guest:
    return Guest(name, mem, held, kind, queue=True, age=600)


class TestPlan:
    def test_one_new_guest_on_an_empty_host(self) -> None:
        r = mem_pool.plan(20000, 2000, [], [], [(2560, SINGLE, False)], P, True)
        mean, sd = mem_pool.PRIORS[(True, SINGLE)]
        assert r.need == math.ceil(mean * 2560)
        want = 3 * sd * 2560 + mem_pool.RISE_MB_S * 4 * 1
        assert r.margin == math.ceil(want)
        assert r.room == 20000 - 2000 - r.margin
        assert r.fits

    def test_margin_grows_with_the_root_of_the_count(self) -> None:
        guests = [_q(f"g{i}", 500) for i in range(99)]
        r = mem_pool.plan(
            200000, 0, guests, [], [(2560, SINGLE, False)], P, True
        )
        _, sd = mem_pool.PRIORS[(True, SINGLE)]
        want = 3 * sd * 2560 * 10 + mem_pool.RISE_MB_S * 4 * 10
        assert r.margin == math.ceil(want)
        # Each queue guest under its mean grows to it.
        mean = math.ceil(mem_pool.PRIORS[(True, SINGLE)][0] * 2560)
        assert r.growth == 99 * (mean - 500)

    def test_a_guest_over_its_mean_does_not_shrink(self) -> None:
        r = mem_pool.plan(
            50000, 0, [_q("big", 2000)], [], [(2560, SINGLE, False)], P, True
        )
        assert r.growth == 0

    def test_other_guests_count_at_their_peak(self) -> None:
        dev = Guest("dev", 4096, 500, SINGLE, queue=False)
        r = mem_pool.plan(50000, 0, [dev], [], [], P, True)
        peak = mem_pool.PEAKS[(True, SINGLE)]
        assert r.growth == math.ceil(peak * 4096) - 500
        # No pooled guest, so no margin.
        assert r.margin == 0

    def test_unmerged_guests_hold_all_of_it(self) -> None:
        g = Guest("nk", 2048, 300, SINGLE, queue=True, unmerged=True)
        r = mem_pool.plan(50000, 0, [g], [], [(1024, NODE, True)], P, True)
        assert r.growth == 2048 - 300
        assert r.need == 1024

    def test_tenants_grow(self) -> None:
        t = [Tenant("qemu x", "qemu", 4000, 7000), Tenant("b", "build", 1, 800)]
        r = mem_pool.plan(50000, 0, [], t, [], P, True)
        assert r.growth == r.tenants == 7800

    def test_observed_share_raises_the_prior(self) -> None:
        # Three settled guests at 0.6 of -m: a host where KSM merges
        # less than the priors.
        guests = [_q(f"g{i}", 1536) for i in range(3)]
        r = mem_pool.plan(
            50000, 0, guests, [], [(2560, SINGLE, False)], P, True
        )
        assert r.shares[SINGLE] == pytest.approx(0.6)
        assert r.need == math.ceil(0.6 * 2560)

    def test_observed_share_needs_three_settled(self) -> None:
        young = [
            Guest(f"g{i}", 2560, 2000, queue=True, age=5) for i in range(5)
        ]
        two = [_q("a", 2000), _q("b", 2000)]
        for guests in (young, two):
            r = mem_pool.plan(50000, 0, guests, [], [], P, True)
            assert r.shares[SINGLE] == mem_pool.PRIORS[(True, SINGLE)][0]

    def test_without_ksm_the_priors_are_higher(self) -> None:
        on = mem_pool.plan(9e9, 0, [], [], [(2560, SINGLE, False)], P, True)
        off = mem_pool.plan(9e9, 0, [], [], [(2560, SINGLE, False)], P, False)
        assert off.need > 1.5 * on.need

    def test_nodes_use_their_prior(self) -> None:
        r = mem_pool.plan(9e9, 0, [], [], [(2048, NODE, False)], P, True)
        assert r.need == math.ceil(mem_pool.PRIORS[(True, NODE)][0] * 2048)

    def test_ksm_priors_are_sookies_review_mix(self) -> None:
        # Sookie, 2026-12-14: the single-VM review suites with KSM's
        # scan-time advisor on; nodes scaled from single VMs.
        assert mem_pool.PRIORS[(True, SINGLE)] == (0.46, 0.13)
        assert mem_pool.PRIORS[(True, NODE)] == (0.44, 0.10)
        assert mem_pool.PRIORS[(False, SINGLE)] == (0.72, 0.09)
        assert mem_pool.PEAKS[(True, SINGLE)] == 0.86
        assert mem_pool.PEAKS[(True, NODE)] == 0.79

    @pytest.mark.parametrize(
        ("mem", "kind", "ksm", "lo", "hi"),
        [
            (2560, SINGLE, True, 75, 82),
            (2048, SINGLE, True, 95, 101),
            (2048, NODE, True, 100, 108),
            (2560, SINGLE, False, 50, 54),
        ],
    )
    def test_what_hundred_gb_holds(
        self, mem: int, kind: str, ksm: bool, lo: int, hi: int
    ) -> None:
        """What the defaults buy on 100 GB of room."""
        n = 0
        while True:
            guests = [
                Guest(f"g{i}", mem, 0, kind, queue=True, age=1e4)
                for i in range(n)
            ]
            r = mem_pool.plan(
                102400, 0, guests, [], [(mem, kind, False)], P, ksm
            )
            if not r.fits:
                break
            n += 1
        assert lo <= n <= hi

    def test_describe(self) -> None:
        r = mem_pool.plan(9e9, 0, [], [], [(2560, SINGLE, False)], P, True)
        text = "\n".join(r.describe())
        assert "pooled:" in text and "KSM merging" in text


class TestReaders:
    def test_ksm_merging(self) -> None:
        on = {"run": 1, "pages_sharing": 1_000_000, "pages_to_scan": 100}
        assert mem_pool.ksm_merging(on, 20000)
        # Sookie, 2026-12-14: 2% of 40 GB saved.
        weak = {"run": 1, "pages_sharing": 232914, "pages_to_scan": 100}
        assert not mem_pool.ksm_merging(weak, 40000)
        assert not mem_pool.ksm_merging({**on, "run": 0}, 20000)
        # No guests yet: by the scan rate.
        assert mem_pool.ksm_merging(
            {"run": 1, "pages_to_scan": 1000, "sleep_millisecs": 20}, 0
        )
        assert not mem_pool.ksm_merging(
            {"run": 1, "pages_to_scan": 100, "sleep_millisecs": 200}, 0
        )

    def test_counters(self, tmp_path: Path) -> None:
        for name, v in (("run", 1), ("pages_shared", 7), ("pages_sharing", 9)):
            (tmp_path / name).write_text(f"{v}\n")
        with patch.object(mem_pool.host_ksm, "KSM_DIR", tmp_path):
            got = mem_pool.ksm_counters()
        assert got["run"] == 1 and got["pages_sharing"] == 9
        assert got["sleep_millisecs"] == 20

    def _proc(
        self, tmp_path: Path, pid: int, rss_pages: int, **extra: str
    ) -> None:
        d = tmp_path / str(pid)
        d.mkdir()
        (d / "statm").write_text(f"999 {rss_pages} 0 0 0 0 0\n")
        for name, text in extra.items():
            (d / name).write_text(text)

    def test_held_takes_merged_pages_off(self, tmp_path: Path) -> None:
        page = os.sysconf("SC_PAGE_SIZE")
        mb = (1 << 20) // page
        self._proc(
            tmp_path,
            7,
            1200 * mb,
            ksm_stat=f"ksm_rmap_items 1\nksm_merging_pages {800 * mb}\n",
        )
        self._proc(tmp_path, 8, 1200 * mb)
        counters = {"pages_shared": 1, "pages_sharing": 3}
        with patch.object(mem_pool, "PROC", tmp_path):
            # 800 merged, a quarter of them still held as stable pages.
            assert mem_pool.held_mb(7, counters) == 1200 - 600
            # No ksm_stat (another user's): its RSS.
            assert mem_pool.held_mb(8, counters) == 1200

    @pytest.mark.parametrize(
        "argv, mb",
        [
            (["qemu", "-m", "4096"], 4096),
            (["qemu", "-m", "size=27262976k"], 26624),
            (["qemu", "-m", "4G,slots=2,maxmem=8G"], 4096),
            (["qemu", "-m", "2048M"], 2048),
            (["qemu", "-smp", "2"], 0),
        ],
    )
    def test_qemu_mem(self, argv: list[str], mb: int) -> None:
        assert mem_pool.qemu_mem_mb(argv) == mb

    def test_foreign_qemus(self, tmp_path: Path) -> None:
        mb = (1 << 20) // os.sysconf("SC_PAGE_SIZE")
        argv = "/usr/bin/qemu-system-x86_64\0-name\0guest=lv1,debug\0-m\0size=8388608k\0"
        self._proc(tmp_path, 11, 1000 * mb, cmdline=argv)
        self._proc(
            tmp_path, 12, 1000 * mb, cmdline="qemu-system-x86_64\0-m\0512\0"
        )
        self._proc(tmp_path, 13, 10, cmdline="bash\0")
        with patch.object(mem_pool, "PROC", tmp_path):
            got = mem_pool.foreign_qemus({12}, 0.25)
        assert got == [Tenant("qemu lv1", "qemu", 1000, (8192 - 1000) // 4)]

    def test_builds(self, tmp_path: Path) -> None:
        proc = tmp_path / "proc"
        cg = tmp_path / "cg"
        scope = cg / "user.slice" / "user-1.slice" / "user@1.service"
        scope = scope / "user.slice" / ("libpod-" + "a" * 64 + ".scope")
        (scope / "container").mkdir(parents=True)
        (scope / "cgroup.procs").write_text("")
        (scope / "container" / "cgroup.procs").write_text("21\n22\n")
        (scope / "memory.current").write_text(str(3 << 30))
        (scope / "memory.max").write_text("max\n")
        idle = cg / "machine.slice" / ("libpod-" + "b" * 64 + ".scope")
        idle.mkdir(parents=True)
        (idle / "cgroup.procs").write_text("23\n")
        (idle / "memory.current").write_text(str(1 << 30))
        capped = cg / "machine.slice" / ("libpod-" + "c" * 64 + ".scope")
        capped.mkdir(parents=True)
        (capped / "cgroup.procs").write_text("24\n")
        (capped / "memory.current").write_text(str(1 << 30))
        (capped / "memory.max").write_text(str(4 << 30))
        for pid, comm in (
            (21, "make"),
            (22, "cc1"),
            (23, "nginx"),
            (24, "make"),
        ):
            (proc / str(pid)).mkdir(parents=True)
            (proc / str(pid) / "comm").write_text(comm + "\n")
        with (
            patch.object(mem_pool, "PROC", proc),
            patch.object(mem_pool, "CGROUP", cg),
        ):
            got = {t.name: t for t in mem_pool.builds(8192)}
        assert set(got) == {"build aaaaaaaaaaaa", "build cccccccccccc"}
        assert got["build aaaaaaaaaaaa"].growth == 8192 - 3072
        assert got["build cccccccccccc"].growth == 4096 - 1024
        assert got["build aaaaaaaaaaaa"].path == str(scope)


def _running(tmp_vmdir: Path, *specs: tuple[str, int, str]) -> None:  # noqa: F811
    for i, (name, mem, owner) in enumerate(specs):
        VMInfo(
            name=name,
            ip=f"10.0.0.{i + 2}",
            pid=100 + i,
            mem=mem,
            owner_id=owner,
            last_boot=1,
        ).save()


class TestAdmission:
    @pytest.fixture
    def pooled(self, site: Path) -> Path:
        site.write_text("[memory]\npacking = pooled\nreserve = 1G\n")
        return site

    def _host(
        self, available: int, held: int = 500, psi: float = 0.0
    ) -> object:
        return (
            patch.object(
                qemu_run,
                "live_memory",
                return_value=qemu_run.LiveMemory(available),
            ),
            patch.object(mem_packing, "psi_some_avg10", return_value=psi),
            patch.object(qemu_run, "is_running", return_value=True),
            patch.object(qemu_run, "_read_meminfo_mb", return_value=65536),
            patch.object(mem_pool, "held_mb", return_value=held),
            patch.object(
                mem_pool,
                "ksm_counters",
                return_value={
                    "run": 1,
                    "pages_sharing": 10**7,
                    "pages_to_scan": 1000,
                    "sleep_millisecs": 20,
                },
            ),
            patch.object(mem_pool, "foreign_qemus", return_value=[]),
            patch.object(mem_pool, "builds", return_value=[]),
        )

    def test_queue_guests_pool_and_others_peak(
        self,
        pooled: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        _running(
            tmp_vmdir,
            ("q1", 2560, "suite-queue:/x"),
            ("q2", 2560, "suite-queue:/x"),
            ("dev", 2560, "claude:abc"),
        )
        ctx = self._host(20000)
        with ctx[0], ctx[1], ctx[2], ctx[3], ctx[4], ctx[5], ctx[6], ctx[7]:
            fits, need, room, live = qemu_run.live_admits([2560], False)
        mean, sd = mem_pool.PRIORS[(True, SINGLE)]
        assert need == math.ceil(mean * 2560)
        grow = 2 * (math.ceil(mean * 2560) - 500)
        grow += math.ceil(mem_pool.PEAKS[(True, SINGLE)] * 2560) - 500
        margin = math.ceil(
            3 * sd * 2560 * math.sqrt(3) + mem_pool.RISE_MB_S * 4 * math.sqrt(3)
        )
        assert room == 20000 - 1024 - grow - margin
        assert fits

    def test_refusal_names_the_pool(
        self,
        pooled: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        new = VMInfo(name="new", ip="10.0.0.9", mem=2560)
        ctx = self._host(1024 + 1500)
        with ctx[0], ctx[1], ctx[2], ctx[3], ctx[4], ctx[5], ctx[6], ctx[7]:
            short = qemu_run._live_shortfall(new)
        assert short is not None
        assert "pooled:" in short.message and "margin:" in short.message

    def test_psi_refuses(
        self,
        pooled: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        ctx = self._host(60000, psi=9.0)
        with ctx[0], ctx[1], ctx[2], ctx[3], ctx[4], ctx[5], ctx[6], ctx[7]:
            fits, *_ = qemu_run.live_admits([2560], False)
        assert not fits

    def test_cluster_nodes_use_the_node_prior(
        self,
        pooled: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        ctx = self._host(60000)
        with ctx[0], ctx[1], ctx[2], ctx[3], ctx[4], ctx[5], ctx[6], ctx[7]:
            _, need, _, _ = qemu_run.live_admits(
                [2048, 2048], False, kind="node"
            )
        assert need == 2 * math.ceil(mem_pool.PRIORS[(True, NODE)][0] * 2048)

    def test_budget_describes_pooled(self, pooled: Path) -> None:
        with patch.object(qemu_run, "_read_meminfo_mb", return_value=16384):
            budget = qemu_run.memory_budget()
        assert budget is not None
        assert budget.overcommit == mem_packing.DEFAULT_POOLED_CAP
        assert "packing pooled (k 3, cap 4)" in budget.describe()


class TestNoReservedFallback:
    def test_pooled_is_not_loosened_by_the_reserved_count(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        site.write_text("[memory]\npacking = pooled\nreserve = 8G\n")
        # 4 GiB available: the reserved count (1 GiB floor) would admit
        # a 2560 MiB guest; pooled keeps its 8 GiB reserve.
        with (
            patch.object(
                qemu_run, "live_memory", return_value=qemu_run.LiveMemory(4096)
            ),
            patch.object(mem_packing, "psi_some_avg10", return_value=0.0),
            patch.object(qemu_run, "_read_meminfo_mb", return_value=65536),
            patch.object(mem_pool, "foreign_qemus", return_value=[]),
            patch.object(mem_pool, "builds", return_value=[]),
        ):
            got = qemu_run.live_admits([2560], False)
        assert got is not None and got[0] is False


class TestPooledCpu:
    """Pooled packing admits on the CPU the host burns."""

    def _check(
        self,
        site: Path,
        running_vcpus: list[int],
        busy: float | None,
        psi: float | None = 1.0,
        vcpus: int = 4,
        nodes: set[str] | None = None,
        conf: str = "",
    ) -> object:
        site.write_text("[memory]\npacking = pooled\n" + conf)
        for i, n in enumerate(running_vcpus):
            VMInfo(
                name=f"r{i}", ip=f"10.0.0.{i + 2}", pid=100 + i, vcpus=n
            ).save()
        new = VMInfo(name="new", ip="10.0.0.99", vcpus=vcpus)
        with (
            patch.object(qemu_run, "is_running", return_value=True),
            patch.object(mem_packing, "host_cpus", return_value=8),
            patch.object(mem_packing, "cpu_psi_some_avg10", return_value=psi),
            patch.object(
                qemu_run, "_cluster_nodes", return_value=nodes or set()
            ),
        ):
            return qemu_run._cpu_shortfall(new, busy)

    def test_defaults(self, site: Path) -> None:
        site.write_text("[memory]\npacking = pooled\n")
        got = mem_packing.settings()
        assert got is not None
        assert (got.vcpu_ratio, got.cpu_psi, got.cpu_target) == (
            8.0,
            20.0,
            0.85,
        )

    def test_vcpus_past_the_cpus_are_not_a_cost(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        # 12 vCPUs running on 8 CPUs, which measured would refuse; the
        # host burns 4 of them, and a guest adds 0.72.
        assert self._check(site, [4, 4, 4], 0.5) is None

    def test_a_busy_host_refuses(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        # 6.4 of 8 busy + 0.72 > 0.85 x 8 = 6.8.
        short = self._check(site, [4], 0.8)
        assert isinstance(short, qemu_run._Shortfall)
        assert short.fits_when_idle
        assert "host busy:    6.4 of 8 CPUs" in short.message

    def test_a_node_expects_less(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        # 6.15 busy: a single VM's 0.72 passes 6.8, a node's 0.62 not.
        busy = 6.15 / 8
        assert self._check(site, [], busy) is not None
        assert self._check(site, [], busy, nodes={"new"}) is None

    def test_target_is_a_setting(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        conf = "packing_cpu_target = 0.95\n"
        assert self._check(site, [], 0.8, conf=conf) is None

    def test_cpu_pressure_refuses(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        assert self._check(site, [], 0.2, psi=15.0) is None
        short = self._check(site, [], 0.2, psi=25.0)
        assert isinstance(short, qemu_run._Shortfall)
        assert "PSI some avg10 25%" in short.message

    def test_the_vcpu_ceiling(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        # 8 x 8 CPUs = 64 vCPUs.
        assert self._check(site, [4] * 15, 0.1) is None
        short = self._check(site, [4] * 16, 0.1)
        assert isinstance(short, qemu_run._Shortfall)
        assert "64 vCPUs, ceiling 64" in short.message
        short = self._check(site, [], 0.1, vcpus=72)
        assert isinstance(short, qemu_run._Shortfall)
        assert not short.fits_when_idle

    def test_unreadable_busy_admits_on_the_rest(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        assert self._check(site, [4], None) is None

    def test_measured_keeps_its_vcpu_rule(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        site.write_text("[memory]\npacking = measured\n")
        VMInfo(name="r0", ip="10.0.0.2", pid=100, vcpus=8).save()
        new = VMInfo(name="new", ip="10.0.0.99", vcpus=4)
        with (
            patch.object(mem_packing.host_ksm, "running", return_value=True),
            patch.object(qemu_run, "is_running", return_value=True),
            patch.object(mem_packing, "host_cpus", return_value=8),
            patch.object(mem_packing, "cpu_psi_some_avg10", return_value=0.0),
        ):
            # Idle by /proc/stat, but 12 vCPUs pass 1 x 8.
            assert qemu_run._cpu_shortfall(new, 0.0) is not None


class TestCpuBusy:
    def test_busy_share_over_the_window(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stat = tmp_path / "stat"
        # user nice system idle iowait irq softirq steal guest guest_nice
        stat.write_text("cpu  100 0 100 700 100 0 0 0 50 0\ncpu0 1 2 3\n")
        monkeypatch.setattr(mem_packing, "STAT", stat)

        def tick(_s: float) -> None:
            # 300 busy (guest time inside user), 100 idle, 0 iowait.
            stat.write_text("cpu  300 0 200 800 100 0 0 0 250 0\n")

        monkeypatch.setattr(mem_packing.time, "sleep", tick)
        assert mem_packing.cpu_ticks() == (200, 1000)
        assert _CPU_BUSY(2.0) == pytest.approx(300 / 400)

    def test_unreadable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mem_packing, "STAT", tmp_path / "missing")
        assert _CPU_BUSY(0.0) is None


class TestOthers:
    def test_others_share_replaces_the_peak(self, site: Path) -> None:
        other = Guest("dev", 4096, 1000, SINGLE, queue=False)
        site.write_text("[memory]\npacking = pooled\npacking_others = 0\n")
        p = mem_packing.settings()
        assert p is not None and p.others == 0.0
        got = mem_pool.plan(
            40000, 8192, [other], [], [(2048, SINGLE, False)], p, True
        )
        assert got.growth == 0
        site.write_text("[memory]\npacking = pooled\npacking_others = 0.5\n")
        p = mem_packing.settings()
        assert p is not None
        got = mem_pool.plan(
            40000, 8192, [other], [], [(2048, SINGLE, False)], p, True
        )
        assert got.growth == 2048 - 1000

    def test_unset_takes_the_peak(self, site: Path) -> None:
        site.write_text("[memory]\npacking = pooled\n")
        p = mem_packing.settings()
        assert p is not None and p.others is None
