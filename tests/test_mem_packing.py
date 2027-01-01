"""[memory] packing = measured: admission by the memory guests hold."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from ltvm_pkg import (
    admission,
    host_memory,
    mem_packing,
    mem_pool,
    qemu_run,
)
from ltvm_pkg.vm_state import VMInfo
from tests.test_qemu_run import tmp_vmdir  # noqa: F401


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    conf = tmp_path / "ltvm.conf"
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
    monkeypatch.setattr(mem_packing, "is_macos", lambda: False)
    monkeypatch.setattr(mem_packing.host_ksm, "running", lambda: True)
    mem_packing._warned.clear()
    return conf


@pytest.fixture
def measured(site: Path) -> Path:
    site.write_text(
        "[memory]\npacking = measured\npacking_hold = 0.5\n"
        "packing_cap = 3\npacking_psi = 5\nreserve = 1G\n"
    )
    return site


class TestSettings:
    def test_pooled_by_default(self, site: Path) -> None:
        got = mem_packing.settings()
        assert got is not None and got.pooled
        site.write_text("[memory]\novercommit = 2\n")
        got = mem_packing.settings()
        assert got is not None and got.pooled
        site.write_text("[memory]\npacking = reserved\n")
        assert mem_packing.settings() is None

    def test_macos_is_pooled_too(
        self, site: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mem_packing, "is_macos", lambda: True)
        got = mem_packing.settings()
        assert got is not None and got.pooled

    def test_measured_defaults(self, site: Path) -> None:
        site.write_text("[memory]\npacking = measured\n")
        assert mem_packing.settings() == mem_packing.Packing(
            mem_packing.DEFAULT_HOLD,
            mem_packing.DEFAULT_CAP,
            mem_packing.DEFAULT_PSI,
        )

    def test_measured_values(self, measured: Path) -> None:
        assert mem_packing.settings() == mem_packing.Packing(0.5, 3.0, 5.0)

    @pytest.mark.parametrize(
        "line",
        [
            "packing_hold = 0",
            "packing_hold = 2",
            "packing_cap = 0.5",
            "packing_psi = lots",
        ],
    )
    def test_bad_number_warns_and_is_the_default(
        self, site: Path, line: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        site.write_text(f"[memory]\npacking = measured\n{line}\n")
        got = mem_packing.settings()
        assert got == mem_packing.Packing(
            mem_packing.DEFAULT_HOLD,
            mem_packing.DEFAULT_CAP,
            mem_packing.DEFAULT_PSI,
        )
        assert "warning: ignoring [memory]" in capsys.readouterr().err

    def test_unknown_mode_is_reserved(
        self, site: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        site.write_text("[memory]\npacking = dense\n")
        assert mem_packing.settings() is None
        assert "packing must be one of" in capsys.readouterr().err

    @pytest.mark.parametrize("ksm", [False, None])
    def test_no_ksm_is_reserved(
        self,
        measured: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        ksm: bool | None,
    ) -> None:
        monkeypatch.setattr(mem_packing.host_ksm, "running", lambda: ksm)
        assert mem_packing.settings() is None
        assert mem_packing.settings() is None
        err = capsys.readouterr().err
        assert err.count("needs KSM, which is off on this host") == 1


class TestReaders:
    @pytest.mark.skipif(
        sys.platform != "linux", reason="reads /proc/<pid>/smaps_rollup"
    )
    def test_rss_of_this_process(self) -> None:
        rss = mem_packing.resident_mb(os.getpid())
        assert rss is not None and rss > 0
        assert mem_packing.resident_mb(0) is None

    def test_pss_of_this_process(self) -> None:
        got = mem_packing.pss_mb(os.getpid())
        if not Path(f"/proc/{os.getpid()}/smaps_rollup").exists():
            assert got is None
        else:
            assert got is not None and got > 0

    def test_pss_of_no_process(self) -> None:
        assert mem_packing.pss_mb(0) is None
        assert mem_packing.pss_mb(2**22 + 12345) is None

    def test_psi(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        psi = tmp_path / "memory"
        psi.write_text(
            "some avg10=12.50 avg60=3.00 avg300=1.00 total=1\n"
            "full avg10=2.00 avg60=0.00 avg300=0.00 total=1\n"
        )
        monkeypatch.setattr(mem_packing, "PSI_PATH", psi)
        assert mem_packing.psi_some_avg10() == 12.5
        monkeypatch.setattr(mem_packing, "PSI_PATH", tmp_path / "none")
        assert mem_packing.psi_some_avg10() is None


class TestExpected:
    P = mem_packing.Packing(0.4, 3.0, 5.0)

    def test_merged_and_not(self) -> None:
        assert mem_packing.expected_mb(2560, False, self.P) == 1024
        assert mem_packing.expected_mb(2560, True, self.P) == 2560

    def test_growth(self) -> None:
        with patch.object(mem_packing, "pss_mb", return_value=600):
            assert mem_packing.growth_mb(2560, False, 1, self.P) == 424
        with patch.object(mem_packing, "pss_mb", return_value=1500):
            assert mem_packing.growth_mb(2560, False, 1, self.P) == 0
        with (
            patch.object(mem_packing, "pss_mb", return_value=None),
            patch.object(mem_packing, "resident_mb", return_value=900),
        ):
            assert mem_packing.growth_mb(2560, False, 1, self.P) == 124
        with (
            patch.object(mem_packing, "pss_mb", return_value=None),
            patch.object(mem_packing, "resident_mb", return_value=None),
        ):
            assert mem_packing.growth_mb(2560, False, 1, self.P) == 1024


def _running(tmp_vmdir: Path, *specs: tuple[str, int, bool]) -> None:  # noqa: F811
    for i, (name, mem, no_ksm) in enumerate(specs):
        VMInfo(
            name=name, ip=f"10.0.0.{i + 2}", pid=100 + i, mem=mem, no_ksm=no_ksm
        ).save()


class TestAdmission:
    @pytest.fixture(autouse=True)
    def _no_foreign_qemus(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Pooled admission scans /proc for other QEMUs; macOS has none.
        if sys.platform != "linux":
            proc = tmp_path / "proc"
            proc.mkdir()
            monkeypatch.setattr(mem_pool, "PROC", proc)

    def _live(self, available: int, psi: float | None = 0.0) -> object:
        return (
            patch.object(
                host_memory,
                "live_memory",
                return_value=host_memory.LiveMemory(available),
            ),
            patch.object(mem_packing, "psi_some_avg10", return_value=psi),
            patch.object(qemu_run, "is_running", return_value=True),
            patch.object(host_memory, "_read_meminfo_mb", return_value=16384),
        )

    def test_budget_takes_the_cap(self, measured: Path) -> None:
        with (
            patch.object(host_memory, "_read_meminfo_mb", return_value=16384),
            patch.object(
                host_memory, "_cgroup_memory_limit_mb", return_value=0
            ),
        ):
            budget = host_memory.memory_budget()
        assert budget is not None
        assert budget.packing == mem_packing.Packing(0.5, 3.0, 5.0)
        assert budget.overcommit == 3.0
        assert budget.limit_mb == 3 * (16384 - 1024)
        assert budget.describe().endswith(
            ", packing measured (hold 0.5, cap 3)"
        )

    def test_reserved_budget_is_unchanged(self, site: Path) -> None:
        site.write_text("[memory]\npacking = reserved\novercommit = 2\n")
        with patch.object(host_memory, "_read_meminfo_mb", return_value=16384):
            budget = host_memory.memory_budget()
        assert budget is not None
        assert budget.packing is None
        assert budget.overcommit == 2.0
        assert "packing" not in budget.describe()

    def test_headroom_takes_growth_and_reserve(
        self,
        measured: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        _running(tmp_vmdir, ("a", 2560, False), ("b", 2048, True))
        a, b, c, d = self._live(10000)
        with a, b, c, d, patch.object(mem_packing, "pss_mb", return_value=800):
            room = admission.live_headroom()
        # a may grow 1280 - 800, b (not merged) 2048 - 800; 1 GiB reserve.
        assert room is not None
        assert room[0] == 10000 - 480 - 1248 - 1024

    def test_admits_the_expected_hold(
        self,
        measured: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        new = VMInfo(name="new", ip="10.0.0.9", mem=2560)
        # Room for 1280 (half its -m) but not for 2560.
        a, b, c, d = self._live(1024 + 1300)
        with a, b, c, d:
            assert admission._live_shortfall(new) is None
        a, b, c, d = self._live(1024 + 1200)
        with a, b, c, d:
            short = admission._live_shortfall(new)
        assert short is not None and short.fits_when_idle
        assert "expected:     1280 MiB" in short.message

    def test_psi_refuses(
        self,
        measured: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        new = VMInfo(name="new", ip="10.0.0.9", mem=2560)
        a, b, c, d = self._live(12000, psi=7.5)
        with a, b, c, d:
            short = admission._live_shortfall(new)
        assert short is not None
        assert "critical (PSI some avg10 7.5%)" in short.message
        a, b, c, d = self._live(12000, psi=None)
        with a, b, c, d:
            assert admission._live_shortfall(new) is None

    def test_never_stricter_than_reserved(
        self,
        measured: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        # a's PSS is small but it is resident: measured counts it growing
        # 1948 MiB, reserved only 96 MiB still to fault in.
        _running(tmp_vmdir, ("a", 4096, False))
        new = VMInfo(name="new", ip="10.0.0.9", mem=2560)
        a, b, c, d = self._live(1024 + 2560 + 500)
        with (
            a,
            b,
            c,
            d,
            patch.object(mem_packing, "pss_mb", return_value=100),
            patch.object(admission, "resident_mb", return_value=4000),
        ):
            room = admission.live_headroom()
            assert room is not None and room[0] < 1280
            assert admission._live_shortfall(new) is None
        a, b, c, d = self._live(1024 + 2560 + 500, psi=7.5)
        with (
            a,
            b,
            c,
            d,
            patch.object(mem_packing, "pss_mb", return_value=100),
            patch.object(admission, "resident_mb", return_value=4000),
        ):
            assert admission._live_shortfall(new) is not None

    def test_cap_is_at_least_the_overcommit(self, measured: Path) -> None:
        measured.write_text(
            "[memory]\npacking = measured\novercommit = 4\nreserve = 1G\n"
        )
        with patch.object(host_memory, "_read_meminfo_mb", return_value=16384):
            budget = host_memory.memory_budget()
        assert budget is not None and budget.overcommit == 4.0

    def test_reserved_mode_wants_the_whole_size(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        new = VMInfo(name="new", ip="10.0.0.9", mem=2560)
        a, b, c, d = self._live(1024 + 2000)
        with a, b, c, d:
            assert admission._live_shortfall(new) is not None

    def test_cap_refuses(
        self,
        measured: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        # Budget 3072, cap 3: 9216 MiB of -m.  Three 2560 guests run.
        _running(
            tmp_vmdir,
            ("a", 2560, False),
            ("b", 2560, False),
            ("c", 2560, False),
        )
        new = VMInfo(name="new", ip="10.0.0.9", mem=2560)
        with (
            patch.object(host_memory, "_read_meminfo_mb", return_value=4096),
            patch.object(qemu_run, "is_running", return_value=True),
        ):
            short = admission._memory_shortfall(new)
        assert short is not None
        assert "packing:      measured" in short.message
        assert "packing_cap 3" in short.message

    def test_cluster_counts_expected_holds(self, measured: Path) -> None:
        def nodes(mem: int) -> list[VMInfo]:
            return [VMInfo(name=n, ip="", mem=mem) for n in ("k-mds1", "k-c")]

        budget = host_memory.MemoryBudget(
            16384, "MemTotal", 1024, 3.0, mem_packing.Packing(0.5, 3.0, 5.0)
        )
        live = host_memory.LiveMemory(5000)
        with (
            patch("ltvm_pkg.host_memory.memory_budget", return_value=budget),
            patch("ltvm_pkg.admission.running_vm_memory", return_value=[]),
            patch("ltvm_pkg.admission._cpu_shortfall", return_value=None),
            patch(
                "ltvm_pkg.admission.live_headroom", return_value=(2100, live)
            ),
        ):
            # Two 2048 nodes are expected to hold 2048 together.
            with admission.room_for(nodes(2048)):
                pass
            with pytest.raises(SystemExit):
                with admission.room_for(nodes(2560)):
                    pytest.fail("let in")


def test_a_recent_pss_is_not_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    held = iter([500, 650])
    monkeypatch.setattr(mem_packing.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mem_packing, "pss_mb", lambda pid: next(held))
    assert mem_packing.recent_pss_mb(7) == 500
    clock[0] += mem_packing.PSS_AGE_S
    assert mem_packing.recent_pss_mb(7) == 500
    clock[0] += 1
    assert mem_packing.recent_pss_mb(7) == 650


@pytest.mark.parametrize(
    "cpus, busy, fits",
    [
        (8, 0.45, True),
        (8, 0.6, False),
        # Too small for all four nodes at once: they start when it is idle.
        (2, 0.0, True),
        (2, 0.6, False),
    ],
)
def test_cpu_admission_counts_every_node(
    monkeypatch: pytest.MonkeyPatch, cpus: int, busy: float, fits: bool
) -> None:
    packing = mem_packing.Packing(
        0.5, 4.0, 5.0, vcpu_ratio=8, mode="pooled", cpu_target=0.85
    )
    monkeypatch.setattr(mem_packing, "settings", lambda: packing)
    monkeypatch.setattr(mem_packing, "host_cpus", lambda: cpus)
    monkeypatch.setattr(mem_packing, "cpu_psi_some_avg10", lambda: 0.0)
    nodes = [VMInfo(f"cl1-n{i}", "", vcpus=4) for i in range(4)]
    monkeypatch.setattr(admission, "_running_vms", lambda skip="": [])
    monkeypatch.setattr(
        admission, "_cluster_nodes", lambda: {n.name for n in nodes}
    )
    got = admission._cpu_shortfall(nodes[0], busy, True, nodes[1:])
    assert (got is None) == fits


class TestCpu:
    def _check(
        self,
        tmp_vmdir: Path,  # noqa: F811
        running_vcpus: list[int],
        psi: float | None,
        vcpus: int = 4,
    ) -> object:
        for i, n in enumerate(running_vcpus):
            VMInfo(
                name=f"r{i}", ip=f"10.0.0.{i + 2}", pid=100 + i, vcpus=n
            ).save()
        new = VMInfo(name="new", ip="10.0.0.99", vcpus=vcpus)
        with (
            patch.object(qemu_run, "is_running", return_value=True),
            patch.object(mem_packing, "host_cpus", return_value=8),
            patch.object(mem_packing, "cpu_psi_some_avg10", return_value=psi),
        ):
            return admission._cpu_shortfall(new)

    def test_reserved_mode_ignores_cpu(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        assert self._check(tmp_vmdir, [4] * 10, 90.0) is None

    def test_within_the_ratio(
        self,
        measured: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        # 1 x 8 CPUs: one 4-vCPU guest and a second fit.
        assert self._check(tmp_vmdir, [4], 1.0) is None

    def test_over_the_ratio(
        self,
        measured: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        short = self._check(tmp_vmdir, [4, 4], 0.0)
        assert isinstance(short, admission._Shortfall)
        assert short.fits_when_idle
        assert "8 vCPUs of 8" in short.message

    def test_too_big_for_the_host(
        self,
        measured: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        short = self._check(tmp_vmdir, [], 0.0, vcpus=32)
        assert isinstance(short, admission._Shortfall)
        assert not short.fits_when_idle

    def test_cpu_pressure_refuses(
        self,
        measured: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        short = self._check(tmp_vmdir, [4], 35.0)
        assert isinstance(short, admission._Shortfall)
        assert "PSI some avg10 35%" in short.message

    def test_settings(self, site: Path) -> None:
        site.write_text(
            "[memory]\npacking = measured\npacking_vcpu_ratio = 3\n"
            "packing_cpu_psi = 10\n"
        )
        got = mem_packing.settings()
        assert got is not None
        assert (got.vcpu_ratio, got.cpu_psi) == (3.0, 10.0)
