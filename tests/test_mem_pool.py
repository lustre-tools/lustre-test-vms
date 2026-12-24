"""[memory] packing = pooled: the admission arithmetic and its readers."""

from __future__ import annotations

import contextlib
import json
import math
import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from ltvm_pkg import mem_packing, mem_pool, mem_watch, qemu_run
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
    monkeypatch.setattr(qemu_run, "is_macos", lambda: False)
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
    return Guest(name, mem, held, kind, evictable=True, age=600)


class TestPlan:
    def test_one_new_guest_on_an_empty_host(self) -> None:
        r = mem_pool.plan(
            20000, 2000, [], [], [(2560, SINGLE, False, True)], P, True
        )
        mean, sd = mem_pool.PRIORS[(True, SINGLE)]
        assert r.need == math.ceil(mean * 2560)
        want = 3 * sd * 2560 + mem_pool.RISE_MB_S * 4 * 1
        assert r.margin == math.ceil(want)
        assert r.room == 20000 - 2000 - r.margin
        assert r.fits

    def test_margin_grows_with_the_root_of_the_count(self) -> None:
        guests = [_q(f"g{i}", 500) for i in range(99)]
        r = mem_pool.plan(
            200000, 0, guests, [], [(2560, SINGLE, False, True)], P, True
        )
        _, sd = mem_pool.PRIORS[(True, SINGLE)]
        want = 3 * sd * 2560 * 10 + mem_pool.RISE_MB_S * 4 * 10
        assert r.margin == math.ceil(want)
        # Each queue guest under its mean grows to it.
        mean = math.ceil(mem_pool.PRIORS[(True, SINGLE)][0] * 2560)
        assert r.growth == 99 * (mean - 500)

    def test_a_guest_over_its_mean_does_not_shrink(self) -> None:
        r = mem_pool.plan(
            50000,
            0,
            [_q("big", 2000)],
            [],
            [(2560, SINGLE, False, True)],
            P,
            True,
        )
        assert r.growth == 0

    def test_other_guests_count_at_their_peak(self) -> None:
        dev = Guest("dev", 4096, 500, SINGLE, evictable=False)
        r = mem_pool.plan(50000, 0, [dev], [], [], P, True)
        peak = mem_pool.PEAKS[SINGLE]
        assert r.growth == math.ceil(peak * 4096) - 500
        # No pooled guest, so no margin.
        assert r.margin == 0
        assert (r.pooled, r.held) == (0, 1)

    def test_without_ksm_others_count_at_all_their_memory(self) -> None:
        dev = Guest("dev", 4096, 500, NODE, evictable=False)
        r = mem_pool.plan(50000, 0, [dev], [], [], P, False)
        assert r.growth == 4096 - 500


class TestEvictability:
    """Only guests a suite queue may evict share the pooled margin."""

    def test_evictable_only(self) -> None:
        guests = [_q(f"g{i}", 500) for i in range(3)]
        r = mem_pool.plan(
            50000, 0, guests, [], [(2560, SINGLE, False, True)], P, True
        )
        mean, sd = mem_pool.PRIORS[(True, SINGLE)]
        assert r.need == math.ceil(mean * 2560)
        assert r.fixed == 0
        want = 3 * sd * 2560 * 2 + mem_pool.RISE_MB_S * 4 * 2
        assert r.margin == math.ceil(want)
        assert (r.pooled, r.held) == (3, 0)

    def test_a_new_ordinary_guest_counts_at_its_worst(self) -> None:
        for ksm, share in ((True, mem_pool.PEAKS[SINGLE]), (False, 1.0)):
            r = mem_pool.plan(
                50000, 0, [], [], [(2560, SINGLE, False, False)], P, ksm
            )
            assert r.need == r.fixed == math.ceil(share * 2560)
            # Nothing pools, so no margin.
            assert r.margin == 0

    def test_new_ordinary_nodes_use_the_node_peak(self) -> None:
        r = mem_pool.plan(
            50000, 0, [], [], [(2048, NODE, False, False)] * 2, P, True
        )
        assert r.need == 2 * math.ceil(mem_pool.PEAKS[NODE] * 2048)

    def test_non_evictable_only(self) -> None:
        guests = [
            Guest(f"d{i}", 2048, 600, SINGLE, evictable=False, age=1e4)
            for i in range(4)
        ]
        r = mem_pool.plan(
            50000, 0, guests, [], [(2048, SINGLE, False, False)], P, True
        )
        worst = math.ceil(mem_pool.PEAKS[SINGLE] * 2048)
        assert r.growth == 4 * (worst - 600)
        assert r.need == worst
        assert r.margin == 0
        assert (r.pooled, r.held) == (0, 4)
        # Their holds do not move the evictable shares.
        assert r.shares[SINGLE] == mem_pool.PRIORS[(True, SINGLE)][0]

    def test_mixed(self) -> None:
        guests = [
            _q("q1", 500),
            _q("q2", 500),
            Guest("dev", 2560, 800, SINGLE, evictable=False),
        ]
        r = mem_pool.plan(
            50000,
            0,
            guests,
            [],
            [(2560, SINGLE, False, True), (2560, SINGLE, False, False)],
            P,
            True,
        )
        mean, sd = mem_pool.PRIORS[(True, SINGLE)]
        worst = math.ceil(mem_pool.PEAKS[SINGLE] * 2560)
        assert r.growth == 2 * (math.ceil(mean * 2560) - 500) + worst - 800
        assert r.need == math.ceil(mean * 2560) + worst
        assert r.fixed == worst
        # Two running and one new evictable guest pool; dev does not.
        want = 3 * sd * 2560 * math.sqrt(3) + mem_pool.RISE_MB_S * 4 * (
            math.sqrt(3)
        )
        assert r.margin == math.ceil(want)
        assert (r.pooled, r.held) == (2, 1)

    def test_unmerged_new_guest_is_whole_either_way(self) -> None:
        for evict in (True, False):
            r = mem_pool.plan(
                50000, 0, [], [], [(1024, SINGLE, True, evict)], P, True
            )
            assert r.need == 1024
            assert r.fixed == (0 if evict else 1024)

    def test_unmerged_guests_hold_all_of_it(self) -> None:
        g = Guest("nk", 2048, 300, SINGLE, evictable=True, unmerged=True)
        r = mem_pool.plan(
            50000, 0, [g], [], [(1024, NODE, True, True)], P, True
        )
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
            50000, 0, guests, [], [(2560, SINGLE, False, True)], P, True
        )
        assert r.shares[SINGLE] == pytest.approx(0.6)
        assert r.need == math.ceil(0.6 * 2560)

    def test_observed_share_needs_three_settled(self) -> None:
        young = [
            Guest(f"g{i}", 2560, 2000, evictable=True, age=5) for i in range(5)
        ]
        two = [_q("a", 2000), _q("b", 2000)]
        for guests in (young, two):
            r = mem_pool.plan(50000, 0, guests, [], [], P, True)
            assert r.shares[SINGLE] == mem_pool.PRIORS[(True, SINGLE)][0]

    def test_without_ksm_the_priors_are_higher(self) -> None:
        on = mem_pool.plan(
            9e9, 0, [], [], [(2560, SINGLE, False, True)], P, True
        )
        off = mem_pool.plan(
            9e9, 0, [], [], [(2560, SINGLE, False, True)], P, False
        )
        assert off.need > 1.5 * on.need

    def test_nodes_use_their_prior(self) -> None:
        r = mem_pool.plan(9e9, 0, [], [], [(2048, NODE, False, True)], P, True)
        assert r.need == math.ceil(mem_pool.PRIORS[(True, NODE)][0] * 2048)

    def test_a_guest_under_prior_mem_holds_what_a_2_gib_one_does(self) -> None:
        mean, sd = mem_pool.PRIORS[(True, SINGLE)]
        small = mem_pool.plan(
            9e9, 0, [], [], [(1536, SINGLE, False, True)], P, True
        )
        full = mem_pool.plan(
            9e9, 0, [], [], [(2048, SINGLE, False, True)], P, True
        )
        assert small.need == full.need == math.ceil(mean * 2048)
        assert small.margin == full.margin
        # Never more than all of its own -m.
        assert mem_pool.expected_share(0.72, 1024) == 1.0
        assert mem_pool.expected_share(mean, 4096) == mean
        r = mem_pool.plan(
            9e9, 0, [], [], [(1024, SINGLE, False, True)], P, False
        )
        assert r.need == 1024
        assert qemu_run.queue_want(1536, SINGLE, False)[0] == full.need

    def test_observed_share_is_of_prior_mem_under_it(self) -> None:
        guests = [_q(f"g{i}", 1200, mem=1536) for i in range(3)]
        r = mem_pool.plan(
            50000, 0, guests, [], [(1536, SINGLE, False, True)], P, True
        )
        assert r.shares[SINGLE] == round(1200 / 2048, 3)
        assert r.need == 1200

    def test_ksm_priors_are_sookies_review_mix(self) -> None:
        # Sookie, 2026-12-14: the single-VM review suites with KSM's
        # scan-time advisor on; nodes scaled from single VMs.
        assert mem_pool.PRIORS[(True, SINGLE)] == (0.46, 0.13)
        assert mem_pool.PRIORS[(True, NODE)] == (0.44, 0.10)
        assert mem_pool.PRIORS[(False, SINGLE)] == (0.72, 0.09)
        assert mem_pool.PEAKS[SINGLE] == 0.86
        assert mem_pool.PEAKS[NODE] == 0.79
        assert mem_pool.worst_share(SINGLE, False) == 1.0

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
        """What the defaults buy on 100 GB of room, a queue's guests."""
        assert lo <= _hundred_gb(mem, kind, ksm, True) <= hi

    @pytest.mark.parametrize(
        ("mem", "kind", "ksm", "n"),
        [
            (2560, SINGLE, True, 46),
            (2048, SINGLE, True, 58),
            (2048, NODE, True, 63),
            (2560, SINGLE, False, 40),
            (2048, NODE, False, 50),
        ],
    )
    def test_what_hundred_gb_holds_of_ordinary_guests(
        self, mem: int, kind: str, ksm: bool, n: int
    ) -> None:
        """Guests nobody evicts, each at its worst: with KSM merging a
        few more than the reserved count's 40 and 50, without it the
        same."""
        assert _hundred_gb(mem, kind, ksm, False) == n

    def test_describe(self) -> None:
        r = mem_pool.plan(
            90000, 0, [], [], [(2560, SINGLE, False, True)], P, True
        )
        text = "\n".join(r.describe())
        assert "pooled:" in text and "KSM merging" in text
        r = mem_pool.plan(
            90000, 0, [], [], [(2560, SINGLE, False, False)], P, False
        )
        text = "\n".join(r.describe())
        assert "2560 MiB of it not evictable, counted at all its -m" in text


def _hundred_gb(
    mem: int, kind: str, ksm: bool, evict: bool, reclaim: bool = False
) -> int:
    """How many guests of one kind 100 GB of room admits."""
    n = 0
    while True:
        guests = [
            Guest(
                f"g{i}", mem, 0, kind, evictable=evict, age=1e4, reclaim=reclaim
            )
            for i in range(n)
        ]
        r = mem_pool.plan(
            102400, 0, guests, [], [(mem, kind, False, evict)], P, ksm, reclaim
        )
        if not r.fits:
            return n
        n += 1


class TestReclaim:
    """Guests booted with guest reclaim's arguments hold less."""

    def test_new_guests_use_the_reclaim_prior(self) -> None:
        for kind, mem in ((SINGLE, 2048), (NODE, 2048)):
            r = mem_pool.plan(
                9e9, 0, [], [], [(mem, kind, False, True)], P, True, True
            )
            mean, sd = mem_pool.RECLAIM_PRIORS[kind]
            assert r.need == math.ceil(mean * mem)
            want = 3 * sd * mem + mem_pool.RISE_MB_S * 4
            assert r.margin == math.ceil(want)
            assert r.shares[f"{kind} reclaim"] == mean

    def test_without_ksm_reclaim_changes_nothing(self) -> None:
        new = [(2048, SINGLE, False, True)]
        on = mem_pool.plan(9e9, 0, [], [], new, P, False, True)
        off = mem_pool.plan(9e9, 0, [], [], new, P, False, False)
        assert (on.need, on.margin, on.shares) == (
            off.need,
            off.margin,
            off.shares,
        )

    def test_running_guests_grow_to_their_own_prior(self) -> None:
        guests = [
            Guest("r", 2048, 100, evictable=True, age=1e4, reclaim=True),
            Guest("b", 2048, 100, evictable=True, age=1e4),
        ]
        r = mem_pool.plan(9e9, 0, guests, [], [], P, True)
        reclaim = math.ceil(mem_pool.RECLAIM_PRIORS[SINGLE][0] * 2048)
        base = math.ceil(mem_pool.PRIORS[(True, SINGLE)][0] * 2048)
        assert r.growth == (reclaim - 100) + (base - 100)
        sds = (
            mem_pool.RECLAIM_PRIORS[SINGLE][1],
            mem_pool.PRIORS[(True, SINGLE)][1],
        )
        var = sum((sd * 2048) ** 2 for sd in sds)
        want = 3 * math.sqrt(var) + mem_pool.RISE_MB_S * 4 * math.sqrt(2)
        assert r.margin == math.ceil(want)

    def test_observed_shares_stay_with_their_kind(self) -> None:
        # Three settled guests without reclaim at 0.6 do not raise what
        # a guest with it is expected to hold, and the reverse.
        base = [_q(f"b{i}", 1229, mem=2048) for i in range(3)]
        r = mem_pool.plan(
            9e9, 0, base, [], [(2048, SINGLE, False, True)], P, True, True
        )
        assert r.shares[SINGLE] == pytest.approx(0.6, abs=0.001)
        assert r.shares["single reclaim"] == mem_pool.RECLAIM_PRIORS[SINGLE][0]
        hot = [
            Guest(f"r{i}", 2048, 820, evictable=True, age=1e4, reclaim=True)
            for i in range(3)
        ]
        r = mem_pool.plan(
            9e9, 0, hot, [], [(2048, SINGLE, False, True)], P, True, True
        )
        assert r.shares["single reclaim"] == pytest.approx(0.4, abs=0.001)
        assert r.shares[SINGLE] == mem_pool.PRIORS[(True, SINGLE)][0]

    def test_guests_nobody_evicts_keep_their_peak(self) -> None:
        dev = Guest("dev", 2048, 100, evictable=False, reclaim=True)
        r = mem_pool.plan(
            9e9, 0, [dev], [], [(2048, SINGLE, False, False)], P, True, True
        )
        worst = math.ceil(mem_pool.PEAKS[SINGLE] * 2048)
        assert r.growth == worst - 100
        assert r.need == worst

    def test_reclaim_priors_are_sookies_review_mix(self) -> None:
        # Sookie, 2026-12-14: 2 GiB guests with init_on_free=1 and
        # page_reporting_order=3, the review suites, KSM merging.
        assert mem_pool.RECLAIM_PRIORS[SINGLE] == (0.27, 0.07)
        assert mem_pool.RECLAIM_PRIORS[NODE] == (0.22, 0.06)

    @pytest.mark.parametrize(
        ("mem", "kind", "evict", "n"),
        [
            (2048, SINGLE, True, 170),
            (2560, SINGLE, True, 135),
            (2048, NODE, True, 209),
            (2048, SINGLE, False, 58),
            (2048, NODE, False, 63),
        ],
    )
    def test_what_hundred_gb_holds(
        self, mem: int, kind: str, evict: bool, n: int
    ) -> None:
        assert _hundred_gb(mem, kind, True, evict, reclaim=True) == n


class TestReaders:
    @staticmethod
    def _ksm(tmp_path: Path, **values: object) -> Path:
        d = tmp_path / "ksm"
        d.mkdir(exist_ok=True)
        for name, v in values.items():
            (d / name).write_text(f"{v}\n")
        return d

    def test_ksm_merging_by_what_it_saves(self, tmp_path: Path) -> None:
        # Slow scanning: only the savings can say it merges.
        d = self._ksm(tmp_path, pages_to_scan=100, sleep_millisecs=200)
        page = os.sysconf("SC_PAGE_SIZE")
        gb = (1 << 30) // page
        with patch.object(mem_pool.host_ksm, "KSM_DIR", d):
            on = {"run": 1, "pages_sharing": 4 * gb}
            assert mem_pool.ksm_merging(on, 20000)
            assert not mem_pool.ksm_merging({**on, "run": 0}, 20000)
            # Zero pages merged into the kernel's zero page count too.
            zero = {"run": 1, "pages_sharing": gb, "ksm_zero_pages": 3 * gb}
            assert mem_pool.ksm_merging(zero, 20000)
            # Sookie, 2026-12-14: 2% of 40 GB saved, at 500 pages/s.
            weak = {"run": 1, "pages_sharing": 232914}
            assert not mem_pool.ksm_merging(weak, 40000)

    def test_ksm_merging_by_a_scan_that_keeps_up(self, tmp_path: Path) -> None:
        weak = {"run": 1, "pages_sharing": 0}
        # Fast enough: 30000 pages every 20 ms scans 40 GB in about 7 s.
        d = self._ksm(tmp_path, pages_to_scan=30000, sleep_millisecs=20)
        with patch.object(mem_pool.host_ksm, "KSM_DIR", d):
            assert mem_pool.ksm_merging(weak, 40000)
        # The scan-time advisor aims at 200 s, within doctor's 300 s.
        d = self._ksm(
            tmp_path,
            advisor_mode="none [scan-time]",
            advisor_target_scan_time=200,
            advisor_max_pages_to_scan=30000,
            pages_to_scan=0,
        )
        with patch.object(mem_pool.host_ksm, "KSM_DIR", d):
            assert mem_pool.ksm_merging(weak, 40000)
            assert not mem_pool.ksm_merging({"run": 0}, 40000)

    def test_ksm_merging_on_a_fresh_host(self, tmp_path: Path) -> None:
        """No guests yet: whether a scan of the host's memory keeps up."""
        page = os.sysconf("SC_PAGE_SIZE")
        host = (64 << 30) // page
        d = self._ksm(tmp_path, pages_to_scan=100, sleep_millisecs=200)
        with (
            patch.object(mem_pool.host_ksm, "KSM_DIR", d),
            patch.object(mem_pool.host_ksm, "host_pages", return_value=host),
        ):
            # Ubuntu's default, 100 pages every 200 ms: 9 hours for 64 GB.
            assert not mem_pool.ksm_merging({"run": 1}, 0)
            (d / "pages_to_scan").write_text("30000\n")
            # 64 GB at 30000 pages every 200 ms: 112 s.
            assert mem_pool.ksm_merging({"run": 1}, 0)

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

    def test_build_owner(self, tmp_path: Path) -> None:
        proc = tmp_path / "proc"
        scope = tmp_path / "libpod-a.scope"
        (scope / "container").mkdir(parents=True)
        (scope / "cgroup.procs").write_text("")
        (scope / "container" / "cgroup.procs").write_text("31\n32\n")
        for pid, env in (
            (31, "PATH=/bin\0HOME=/root\0"),
            (32, "JOBS=4\0LTVM_OWNER_ID=suite-queue:/q\0"),
        ):
            (proc / str(pid)).mkdir(parents=True)
            (proc / str(pid) / "environ").write_text(env)
        with patch.object(mem_pool, "PROC", proc):
            assert mem_pool.build_owner(str(scope)) == "suite-queue:/q"
            (proc / "32" / "environ").unlink()
            # Unreadable (another user's): no owner.
            assert mem_pool.build_owner(str(scope)) is None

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

    @pytest.mark.parametrize(
        ("held", "limit", "growth"),
        [
            # 47 GB is a peak for 80 jobs at once; it is not charged.
            (3000, 47104, 8192 - 3000),
            (3000, 4096, 1096),
            (12000, 47104, 3000),
            (12000, 14336, 2336),
            (12000, None, 3000),
        ],
    )
    def test_a_build_is_charged_for_what_it_holds(
        self, tmp_path: Path, held: int, limit: int | None, growth: int
    ) -> None:
        scope = tmp_path / "cg" / ("libpod-" + "a" * 64 + ".scope")
        scope.mkdir(parents=True)
        (scope / "cgroup.procs").write_text("21\n")
        cache = 9000
        (scope / "memory.current").write_text(str((held + cache) << 20))
        (scope / "memory.stat").write_text(
            f"anon {(held - 300) << 20}\nfile {cache << 20}\n"
            f"kernel {300 << 20}\nshmem 0\n"
        )
        (scope / "memory.max").write_text(
            "max\n" if limit is None else str(limit << 20)
        )
        (tmp_path / "proc" / "21").mkdir(parents=True)
        (tmp_path / "proc" / "21" / "comm").write_text("make\n")
        with (
            patch.object(mem_pool, "PROC", tmp_path / "proc"),
            patch.object(mem_pool, "CGROUP", tmp_path / "cg"),
        ):
            (got,) = mem_pool.builds(8192)
        assert (got.held, got.growth) == (held, growth)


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

    @pytest.fixture
    def queue(self, tmp_path: Path) -> str:
        """A suite queue whose watcher is running: this process."""
        qdir = tmp_path / "queue"
        qdir.mkdir()
        mem_watch.write_watching(qdir, [])
        return f"suite-queue:{qdir}"

    @contextlib.contextmanager
    def _host(
        self, available: int, held: int = 500, psi: float = 0.0
    ) -> Iterator[None]:
        page = os.sysconf("SC_PAGE_SIZE")
        with (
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
                return_value={"run": 1, "pages_sharing": 10**7},
            ),
            patch.object(
                qemu_run.host_ksm,
                "guest_pages",
                return_value=(8 << 30) // page,
            ),
            patch.object(mem_pool, "foreign_qemus", return_value=[]),
            patch.object(mem_pool, "builds", return_value=[]),
        ):
            yield

    def test_queue_guests_pool_and_others_peak(
        self,
        pooled: Path,
        queue: str,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        _running(
            tmp_vmdir,
            ("q1", 2560, queue),
            ("q2", 2560, queue),
            ("dev", 2560, "claude:abc"),
        )
        with self._host(20000):
            fits, need, room, live = qemu_run.live_admits(
                [2560], False, owner=queue
            )
        mean, sd = mem_pool.PRIORS[(True, SINGLE)]
        assert need == math.ceil(mean * 2560)
        grow = 2 * (math.ceil(mean * 2560) - 500)
        grow += math.ceil(mem_pool.PEAKS[SINGLE] * 2560) - 500
        margin = math.ceil(
            3 * sd * 2560 * math.sqrt(3) + mem_pool.RISE_MB_S * 4 * math.sqrt(3)
        )
        assert room == 20000 - 1024 - grow - margin
        assert fits

    def test_an_ordinary_create_counts_at_its_worst(
        self,
        pooled: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        _running(tmp_vmdir, ("dev", 2560, "claude:abc"))
        with self._host(20000):
            _, need, room, _ = qemu_run.live_admits(
                [2560], False, owner="claude:def"
            )
        worst = math.ceil(mem_pool.PEAKS[SINGLE] * 2560)
        assert need == worst
        # No evictable guest, so no margin.
        assert room == 20000 - 1024 - (worst - 500)

    def test_a_queue_that_stopped_watching_is_not_evictable(
        self,
        pooled: Path,
        queue: str,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        _running(tmp_vmdir, ("q1", 2560, queue))
        qdir = mem_watch.queue_dir(queue)
        assert qdir is not None
        mem_watch.stop_watching(qdir)
        with self._host(20000):
            _, need, room, _ = qemu_run.live_admits([2560], False, owner=queue)
        worst = math.ceil(mem_pool.PEAKS[SINGLE] * 2560)
        assert need == worst
        assert room == 20000 - 1024 - (worst - 500)

    def test_a_protected_guest_is_not_evictable(
        self,
        pooled: Path,
        queue: str,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        _running(tmp_vmdir, ("q1", 2560, queue), ("q2", 2560, queue))
        qdir = mem_watch.queue_dir(queue)
        assert qdir is not None
        mem_watch.write_watching(qdir, ["q2"])
        with self._host(20000):
            room, _ = qemu_run.pooled_room(
                [2560],
                False,
                "q3",
                mem_packing.settings(),  # type: ignore[arg-type]
                qemu_run.LiveMemory(20000),
                owner=queue,
            )
        assert (room.pooled, room.held) == (1, 1)
        assert room.fixed == 0

    def test_refusal_names_the_pool(
        self,
        pooled: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        new = VMInfo(name="new", ip="10.0.0.9", mem=2560)
        with self._host(1024 + 1500):
            short = qemu_run._live_shortfall(new)
        assert short is not None
        assert "pooled:" in short.message and "margin:" in short.message
        assert "not evictable" in short.message

    def test_psi_refuses(
        self,
        pooled: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        with self._host(60000, psi=9.0):
            fits, *_ = qemu_run.live_admits([2560], False)
        assert not fits

    def test_cluster_nodes_use_the_node_prior(
        self,
        pooled: Path,
        queue: str,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        with self._host(60000):
            _, need, _, _ = qemu_run.live_admits(
                [2048, 2048], False, kind="node", owner=queue
            )
            _, worst, _, _ = qemu_run.live_admits(
                [2048, 2048], False, kind="node"
            )
        assert need == 2 * math.ceil(mem_pool.PRIORS[(True, NODE)][0] * 2048)
        assert worst == 2 * math.ceil(mem_pool.PEAKS[NODE] * 2048)

    def test_reclaim_guests_use_their_prior(
        self,
        pooled: Path,
        queue: str,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        """Running guests by how their QEMU booted them, new ones by
        what they will get."""
        _running(tmp_vmdir, ("r1", 2048, queue), ("b1", 2048, queue))
        booted = {100: True, 101: False}
        with (
            self._host(60000),
            patch.object(
                qemu_run.guest_reclaim,
                "booted_with",
                side_effect=lambda pid: booted[pid],
            ),
        ):
            _, need, room, _ = qemu_run.live_admits(
                [2048], False, owner=queue, reclaim=True
            )
            _, base_need, _, _ = qemu_run.live_admits(
                [2048], False, owner=queue
            )
        rmean, rsd = mem_pool.RECLAIM_PRIORS[SINGLE]
        bmean, bsd = mem_pool.PRIORS[(True, SINGLE)]
        assert need == math.ceil(rmean * 2048)
        assert base_need == math.ceil(bmean * 2048)
        grow = math.ceil(rmean * 2048) - 500 + math.ceil(bmean * 2048) - 500
        var = 2 * (rsd * 2048) ** 2 + (bsd * 2048) ** 2
        margin = math.ceil(
            3 * math.sqrt(var) + mem_pool.RISE_MB_S * 4 * math.sqrt(3)
        )
        assert room == 60000 - 1024 - grow - margin

    def test_without_ksm_an_ordinary_guest_counts_whole(
        self,
        pooled: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        with (
            self._host(60000),
            patch.object(mem_pool, "ksm_merging", return_value=False),
        ):
            _, need, _, _ = qemu_run.live_admits([2560], False)
        assert need == 2560

    def test_budget_describes_pooled(self, pooled: Path) -> None:
        with patch.object(qemu_run, "_read_meminfo_mb", return_value=16384):
            budget = qemu_run.memory_budget()
        assert budget is not None
        assert budget.overcommit == mem_packing.DEFAULT_POOLED_CAP
        assert "packing pooled (k 3, cap 4)" in budget.describe()


class TestReserve:
    """Pooled admission caps the default reserve at 4 GiB; the watcher's
    lines keep the reserved count's 8 GiB default."""

    @pytest.mark.parametrize(
        ("total", "pooled", "watch"),
        [
            (8192, 2048, 2048),
            (16384, 4096, 4096),
            (24576, 4096, 6144),
            (102400, 4096, 8192),
        ],
    )
    def test_default(
        self,
        site: Path,
        total: int,
        pooled: int,
        watch: int,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(qemu_run, "is_macos", lambda: False)
        site.write_text("[memory]\npacking = pooled\n")
        assert qemu_run._memory_reserve(total) == pooled
        assert qemu_run.watch_reserve(total) == watch
        site.write_text("[memory]\npacking = reserved\n")
        assert qemu_run._memory_reserve(total) == watch

    def test_explicit_reserve_wins(self, site: Path) -> None:
        site.write_text("[memory]\npacking = pooled\nreserve = 10G\n")
        assert qemu_run._memory_reserve(102400) == 10240
        assert qemu_run.watch_reserve(102400) == 10240

    def test_macos_lines_come_from_the_pooled_reserve(
        self, site: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(qemu_run, "is_macos", lambda: True)
        assert qemu_run.watch_reserve(24576) == 1536

    def test_sookies_lines_do_not_move(
        self, site: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(qemu_run, "is_macos", lambda: False)
        site.write_text("[memory]\npacking = pooled\n")
        p = mem_packing.settings()
        assert p is not None
        lines = mem_watch.Lines.for_host(p, qemu_run.watch_reserve(102400))
        assert (lines.soft, lines.hard, lines.kill) == (8192, 4096, 2048)

    def test_pooled_admission_uses_the_cap(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        site.write_text("[memory]\npacking = pooled\n")
        with (
            patch.object(qemu_run, "_read_meminfo_mb", return_value=102400),
            patch.object(qemu_run, "_cgroup_memory_limit_mb", return_value=0),
            patch.object(mem_packing, "psi_some_avg10", return_value=0.0),
            patch.object(mem_pool, "foreign_qemus", return_value=[]),
            patch.object(mem_pool, "builds", return_value=[]),
        ):
            room, _ = qemu_run.pooled_room(
                [2048],
                False,
                "new",
                mem_packing.settings(),  # type: ignore[arg-type]
                qemu_run.LiveMemory(50000),
            )
            budget = qemu_run.memory_budget()
        assert room.reserve == 4096
        assert budget is not None and budget.reserve_mb == 4096


class TestWatching:
    """mem_watch.evictable: which guests a queue's watcher may evict."""

    def test_owners_that_are_not_queues(self) -> None:
        for owner in (None, "", "claude:abc", "pid:12", "suite-queue:rel"):
            assert not mem_watch.evictable(owner, "vm")

    def test_a_watching_queue(self, tmp_path: Path) -> None:
        mem_watch.write_watching(tmp_path, ["held", "held-n1"])
        owner = f"suite-queue:{tmp_path}"
        assert mem_watch.evictable(owner, "free")
        assert not mem_watch.evictable(owner, "held")
        assert not mem_watch.evictable(owner, "held-n1")

    def test_stale_or_dead(self, tmp_path: Path) -> None:
        owner = f"suite-queue:{tmp_path}"
        mem_watch.write_watching(tmp_path, [], t=1000.0)
        assert not mem_watch.evictable(owner, "vm", t=1000.0 + 60)
        assert mem_watch.evictable(owner, "vm", t=1000.0 + 5)
        # Another process wrote it, which has gone (its start differs).
        data = json.loads((tmp_path / mem_watch.WATCH_FILE).read_text())
        data["start"] = "1"
        (tmp_path / mem_watch.WATCH_FILE).write_text(json.dumps(data))
        assert not mem_watch.evictable(owner, "vm", t=1000.0 + 5)

    def test_unreadable_or_garbage(self, tmp_path: Path) -> None:
        owner = f"suite-queue:{tmp_path}"
        assert not mem_watch.evictable(owner, "vm")
        (tmp_path / mem_watch.WATCH_FILE).write_text("{not json")
        assert not mem_watch.evictable(owner, "vm")
        (tmp_path / mem_watch.WATCH_FILE).write_text("[]")
        assert not mem_watch.evictable(owner, "vm")

    def test_the_cache_reads_once(self, tmp_path: Path) -> None:
        owner = f"suite-queue:{tmp_path}"
        mem_watch.write_watching(tmp_path, [])
        cache: dict[Path, dict[str, object] | None] = {}
        assert mem_watch.evictable(owner, "a", cache=cache)
        mem_watch.stop_watching(tmp_path)
        assert mem_watch.evictable(owner, "b", cache=cache)
        assert not mem_watch.evictable(owner, "b")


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
    """Pooled packing admits an evictable guest on the CPU the host
    burns, and any other on the vCPU ceiling alone."""

    def _check(
        self,
        site: Path,
        running_vcpus: list[int],
        busy: float | None,
        psi: float | None = 1.0,
        vcpus: int = 4,
        nodes: set[str] | None = None,
        conf: str = "",
        evictable: bool = True,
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
            return qemu_run._cpu_shortfall(new, busy, evictable)

    def test_an_ordinary_guest_ignores_busy_and_pressure(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        # A developer's create is not held for a busy host, as under the
        # reserved count; the ceiling still holds.
        assert self._check(site, [4], 0.99, psi=90.0, evictable=False) is None
        short = self._check(site, [4] * 16, 0.1, evictable=False)
        assert isinstance(short, qemu_run._Shortfall)
        assert "ceiling 64" in short.message

    def test_evictable_is_looked_up_by_owner(
        self,
        site: Path,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        site.write_text("[memory]\npacking = pooled\n")
        new = VMInfo(name="new", ip="10.0.0.99", vcpus=4, owner_id="pid:1")
        with (
            patch.object(mem_packing, "host_cpus", return_value=8),
            patch.object(mem_packing, "cpu_psi_some_avg10", return_value=1.0),
            patch.object(qemu_run, "_cluster_nodes", return_value=set()),
        ):
            assert qemu_run._cpu_shortfall(new, 0.99) is None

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
        other = Guest("dev", 4096, 1000, SINGLE, evictable=False)
        site.write_text("[memory]\npacking = pooled\npacking_others = 0\n")
        p = mem_packing.settings()
        assert p is not None and p.others == 0.0
        got = mem_pool.plan(
            40000, 8192, [other], [], [(2048, SINGLE, False, True)], p, True
        )
        assert got.growth == 0
        site.write_text("[memory]\npacking = pooled\npacking_others = 0.5\n")
        p = mem_packing.settings()
        assert p is not None
        got = mem_pool.plan(
            40000, 8192, [other], [], [(2048, SINGLE, False, True)], p, True
        )
        assert got.growth == 2048 - 1000

    def test_overcommit_divides_the_peak(self, site: Path) -> None:
        """[memory] overcommit stretches the not-evictable worst case, as
        it stretches the reserved count's budget."""
        other = Guest("dev", 4096, 1000, SINGLE, evictable=False)
        site.write_text("[memory]\npacking = pooled\novercommit = 1.5\n")
        p = mem_packing.settings()
        assert p is not None and p.overcommit == 1.5
        got = mem_pool.plan(
            40000, 8192, [other], [], [(2048, SINGLE, False, False)], p, True
        )
        share = mem_pool.PEAKS[SINGLE] / 1.5
        assert share > got.shares["single"]
        assert got.growth == math.ceil(share * 4096) - 1000
        assert got.fixed == math.ceil(share * 2048)
        assert any("over overcommit 1.5" in line for line in got.describe())

    def test_overcommit_stops_at_the_evictable_share(self, site: Path) -> None:
        other = Guest("dev", 4096, 100, SINGLE, evictable=False)
        site.write_text("[memory]\npacking = pooled\novercommit = 10\n")
        p = mem_packing.settings()
        assert p is not None
        got = mem_pool.plan(40000, 8192, [other], [], [], p, True)
        floor = got.shares["single"]
        assert got.growth == math.ceil(floor * 4096) - 100

    def test_others_wins_over_overcommit(self, site: Path) -> None:
        other = Guest("dev", 4096, 1000, SINGLE, evictable=False)
        site.write_text(
            "[memory]\npacking = pooled\novercommit = 2\npacking_others = 0\n"
        )
        p = mem_packing.settings()
        assert p is not None
        got = mem_pool.plan(40000, 8192, [other], [], [], p, True)
        assert got.growth == 0

    def test_overcommit_leaves_unmerged_guests_whole(self, site: Path) -> None:
        site.write_text("[memory]\npacking = pooled\novercommit = 2\n")
        p = mem_packing.settings()
        assert p is not None
        got = mem_pool.plan(
            40000, 8192, [], [], [(2048, SINGLE, True, False)], p, True
        )
        assert got.need == 2048

    def test_unset_takes_the_peak(self, site: Path) -> None:
        site.write_text("[memory]\npacking = pooled\n")
        p = mem_packing.settings()
        assert p is not None and p.others is None
