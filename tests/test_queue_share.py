"""queue_share: weighted max-min fair sharing of a host between suite
queues, its registry, and the hold it puts on a queue's launch."""

from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from ltvm_pkg import (
    admission,
    host_memory,
    lockfiles,
    mem_packing,
    mem_pool,
    mem_watch,
    qemu_run,
    queue_share,
    vm_launch,
)
from ltvm_pkg.queue_share import Capacity, QueueUse
from ltvm_pkg.vm_state import VMInfo
from tests.test_mem_pool import (
    TestAdmission,
    _running,
    site,  # noqa: F401
)
from tests.test_qemu_run import tmp_vmdir  # noqa: F401

# One guest's memory, in the simulations: 30 fit the queues' capacity.
G = 1000
CAP = Capacity(30 * G, 1000.0)


def _q(
    owner: str, n: int, weight: float = 1.0, waiting: bool = False
) -> QueueUse:
    return QueueUse(
        owner,
        weight,
        mem_mb=n * G,
        guests=n,
        waiting=waiting,
        want_mb=G if waiting else 0,
    )


class TestFairShares:
    def test_two_equal_queues_split_it(self) -> None:
        got = queue_share.fair_shares(
            CAP, [_q("a", 30, waiting=True), _q("b", 0, waiting=True)]
        )
        assert got == pytest.approx({"a": 0.5, "b": 0.5})

    def test_three_unequal_weights(self) -> None:
        qs = [
            _q("a", 0, 1, waiting=True),
            _q("b", 0, 2, waiting=True),
            _q("c", 0, 1, waiting=True),
        ]
        assert queue_share.fair_shares(CAP, qs) == pytest.approx(
            {"a": 0.25, "b": 0.5, "c": 0.25}
        )
        assert queue_share.entitled(qs) == pytest.approx(
            {"a": 0.25, "b": 0.5, "c": 0.25}
        )

    def test_a_queue_needing_less_leaves_the_rest(self) -> None:
        # c runs 3 guests and asks for no more: a tenth of the capacity.
        qs = [
            _q("a", 10, waiting=True),
            _q("b", 0, waiting=True),
            _q("c", 3),
        ]
        assert queue_share.fair_shares(CAP, qs) == pytest.approx(
            {"a": 0.45, "b": 0.45, "c": 0.1}
        )

    def test_a_queue_over_its_share_not_asking_is_cut_to_it(self) -> None:
        qs = [_q("a", 25), _q("b", 2, waiting=True)]
        assert queue_share.fair_shares(CAP, qs) == pytest.approx(
            {"a": 0.5, "b": 0.5}
        )

    def test_a_queue_ending_returns_its_share(self) -> None:
        qs = [
            _q("a", 10, waiting=True),
            _q("b", 10, waiting=True),
            _q("c", 10, waiting=True),
        ]
        assert queue_share.fair_shares(CAP, qs)["a"] == pytest.approx(1 / 3)
        assert queue_share.fair_shares(CAP, qs[:2])["a"] == pytest.approx(0.5)

    def test_use_is_the_dominant_resource(self) -> None:
        cap = Capacity(10000, 10.0)
        q = QueueUse("a", mem_mb=2000, cpus=5.0)
        assert queue_share.use_of(cap, q) == pytest.approx(0.5)
        q = QueueUse("a", mem_mb=8000, cpus=1.0)
        assert queue_share.use_of(cap, q) == pytest.approx(0.8)
        assert queue_share.dominant(Capacity(0, 0.0), 10, 1.0) == 0.0


class TestYield:
    def test_a_full_queue_yields_to_a_new_one(self) -> None:
        a, b = _q("a", 29), _q("b", 0, waiting=True)
        got = queue_share.yield_to(CAP, a, G, 0, G, math.inf, [a, b])
        assert got is b

    def test_room_for_both_goes_ahead(self) -> None:
        a, b = _q("a", 20), _q("b", 0, waiting=True)
        assert (
            queue_share.yield_to(CAP, a, G, 0, 2 * G, math.inf, [a, b]) is None
        )

    def test_not_for_a_queue_that_is_not_waiting(self) -> None:
        a, b = _q("a", 29), _q("b", 0)
        assert queue_share.yield_to(CAP, a, G, 0, G, math.inf, [a, b]) is None

    def test_not_for_a_queue_further_along(self) -> None:
        a, b = _q("a", 10, waiting=True), _q("b", 12, waiting=True)
        assert queue_share.yield_to(CAP, a, G, 0, G, math.inf, [a, b]) is None
        assert queue_share.yield_to(CAP, b, G, 0, G, math.inf, [a, b]) is a

    def test_by_use_per_weight(self) -> None:
        # a has twice b's weight: 18 guests is less use per weight than
        # b's 10, so b yields to a.
        a = _q("a", 18, weight=2, waiting=True)
        b = _q("b", 10, waiting=True)
        assert queue_share.yield_to(CAP, b, G, 0, G, math.inf, [a, b]) is a
        assert queue_share.yield_to(CAP, a, G, 0, G, math.inf, [a, b]) is None

    def test_the_furthest_below(self) -> None:
        a = _q("a", 20)
        b, c = _q("b", 5, waiting=True), _q("c", 2, waiting=True)
        got = queue_share.yield_to(CAP, a, G, 0, G, math.inf, [a, b, c])
        assert got is c

    def test_not_for_a_machine_that_could_never_fit(self) -> None:
        a = _q("a", 29)
        b = QueueUse("b", waiting=True, want_mb=31 * G)
        assert queue_share.yield_to(CAP, a, G, 0, G, math.inf, [a, b]) is None

    def test_cpu_room_counts(self) -> None:
        cap = Capacity(100 * G, 10.0)
        a = QueueUse("a", mem_mb=10 * G, cpus=8.0, guests=10)
        b = QueueUse("b", waiting=True, want_mb=G, want_cpus=0.7)
        # Memory for both, CPU for one.
        got = queue_share.yield_to(cap, a, G, 0.7, 50 * G, 1.0, [a, b])
        assert got is b
        assert queue_share.yield_to(cap, a, G, 0.7, 50 * G, 2.0, [a, b]) is None


def _simulate(
    weights: dict[str, float],
    start: dict[str, int],
    rounds: int,
    finishing: str | None = None,
) -> dict[str, int]:
    """Every queue always has jobs waiting and machines are reused.
    Each round a job ends on a machine of *finishing* (or of each queue
    in turn); the machine is given up if release_to says so, and room
    that frees goes to the first queue whose create does not yield."""
    have = dict(start)
    order = sorted(weights)
    for r in range(rounds):
        owner = finishing or order[r % len(order)]
        if not have[owner]:
            continue
        room = 30 * G - sum(have.values()) * G
        qs = [_q(o, have[o], weights[o], waiting=True) for o in weights]
        me = next(q for q in qs if q.owner == owner)
        # The queue whose job ended is not waiting for room.
        me.waiting = False
        if queue_share.release_to(CAP, me, G, 0, room, math.inf, qs):
            have[owner] -= 1
            room += G
        while room >= G:
            qs = [_q(o, have[o], weights[o], waiting=True) for o in weights]
            for o in order:
                me = next(q for q in qs if q.owner == o)
                if (
                    queue_share.yield_to(CAP, me, G, 0, room, math.inf, qs)
                    is None
                ):
                    have[o] += 1
                    room -= G
                    break
    return have


class TestConvergence:
    def test_a_second_queue_reaches_its_share(self) -> None:
        got = _simulate({"a": 1, "b": 1}, {"a": 30, "b": 0}, 30, "a")
        assert got == {"a": 15, "b": 15}

    def test_weights_two_to_one(self) -> None:
        got = _simulate({"a": 2, "b": 1}, {"a": 30, "b": 0}, 60)
        assert got == {"a": 20, "b": 10}

    def test_three_queues(self) -> None:
        weights = {"a": 1.0, "b": 1.0, "c": 2.0}
        got = _simulate(weights, {"a": 30, "b": 0, "c": 0}, 120)
        # Within one guest of 7.5, 7.5 and 15.
        for o, w in weights.items():
            assert abs(got[o] - 30 * w / 4) <= 1, got
        assert sum(got.values()) == 30


class TestRelease:
    def test_a_full_queue_gives_a_machine_up(self) -> None:
        a, b = _q("a", 30), _q("b", 0, waiting=True)
        got = queue_share.release_to(CAP, a, G, 0, 0, math.inf, [a, b])
        assert got is b

    def test_not_when_the_other_gets_room_anyway(self) -> None:
        a, b = _q("a", 20), _q("b", 0, waiting=True)
        got = queue_share.release_to(CAP, a, G, 0, G, math.inf, [a, b])
        assert got is None

    def test_no_handing_back_and_forth_at_the_share(self) -> None:
        # 8 and 7 of 30: without the machine a would have 7, no more
        # than b, so it keeps it.
        a, b = _q("a", 8), _q("b", 7, waiting=True)
        assert queue_share.release_to(CAP, a, G, 0, 0, math.inf, [a, b]) is None
        a, b = _q("a", 9), _q("b", 7, waiting=True)
        assert queue_share.release_to(CAP, a, G, 0, 0, math.inf, [a, b]) is b


class TestCapacity:
    def test_queues_share_the_room_and_their_own(self) -> None:
        qs = [QueueUse("a", mem_mb=4000, cpus=2.0)]
        cap = queue_share.capacity(6000, qs, 16, 0.75, None)
        assert cap == Capacity(10000, 12.0)

    def test_non_queue_load_leaves_less(self) -> None:
        # The host burns 8 CPUs, the queue's guests are expected to burn
        # 2: the other 6 are not the queues'.
        qs = [QueueUse("a", mem_mb=4000, cpus=2.0)]
        cap = queue_share.capacity(-500, qs, 16, 0.75, 0.5)
        assert cap == Capacity(4000, 6.0)

    def test_describe(self) -> None:
        qs = [_q("a", 20, waiting=True), _q("b", 5)]
        qs[0].info = {"queue_dir": "/q/a"}
        got = queue_share.describe(CAP, qs)
        assert got[0]["queue_dir"] == "/q/a"
        assert got[0]["share"] == 0.5
        assert got[1]["fair_share"] == pytest.approx(1 / 6, abs=1e-4)
        assert got[0]["fair_share"] == pytest.approx(5 / 6, abs=1e-4)
        assert got[0]["use"] == pytest.approx(2 / 3, abs=1e-4)
        assert set(got[0]) >= {
            "owner",
            "weight",
            "waiting",
            "guests",
            "mem_mb",
            "cpus",
            "use",
            "share",
            "fair_share",
        }


class TestRegistry:
    def test_register_and_wait(self, tmp_path: Path) -> None:
        a = queue_share.register("suite-queue:/a", tmp_path / "a", 2, 90)
        b = queue_share.register("suite-queue:/b", tmp_path / "b", 1)
        assert a is not None and b is not None
        with queue_share.waiting("suite-queue:/b", 1200, 0.72):
            got = {q.owner: q for q in queue_share.running()}
            assert got["suite-queue:/a"].weight == 2
            assert got["suite-queue:/a"].info["target_minutes"] == 90
            assert not got["suite-queue:/a"].waiting
            assert got["suite-queue:/b"].waiting
            assert got["suite-queue:/b"].want_mb == 1200
        got = {q.owner: q for q in queue_share.running()}
        assert not got["suite-queue:/b"].waiting
        a.close()
        assert [q.owner for q in queue_share.running()] == ["suite-queue:/b"]
        b.close()
        assert queue_share.running() == []

    def test_a_dead_queues_entry_is_ignored_and_removed(self) -> None:
        d = queue_share.registry_dir()
        stale = d / "q-someone-1-1-1.json"
        stale.write_text(json.dumps({"owner": "suite-queue:/gone"}))
        marker = d / "w-someone-1-1-2.json"
        marker.write_text(json.dumps({"owner": "suite-queue:/gone"}))
        assert queue_share.running() == []
        assert not stale.exists()
        assert not marker.exists()

    def test_a_reader_during_register_leaves_the_entry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Another queue lists the registry just before the lock is taken."""
        real = fcntl.flock

        def flock(fd: int, op: int) -> None:
            if op == fcntl.LOCK_EX:
                queue_share.running()
            real(fd, op)

        monkeypatch.setattr(lockfiles.fcntl, "flock", flock)
        held = queue_share.register("suite-queue:/a", tmp_path / "a", 1)
        assert held is not None
        assert [q.owner for q in queue_share.running()] == ["suite-queue:/a"]
        held.close()
        assert list(queue_share.registry_dir().iterdir()) == []

    def test_an_entry_is_whole_once_it_is_listed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A reader right after the rename sees the queue's share."""
        real = Path.rename
        seen: list[list[str]] = []

        def rename(self: Path, target: Path) -> Path:
            out = real(self, target)
            seen.append([q.owner for q in queue_share.running()])
            return out

        monkeypatch.setattr(Path, "rename", rename)
        held = queue_share.register("suite-queue:/a", tmp_path / "a", 1)
        assert held is not None
        held.close()
        assert seen == [["suite-queue:/a"]]

    def test_a_file_left_before_the_rename_is_removed(self) -> None:
        """Its process was killed there.  A new or locked one may be a
        queue about to be listed."""
        d = queue_share.registry_dir()
        old = time.time() - 3600
        left = [d / ".q-x-1-1-1.json", d / ".w-x-1-1-2.json"]
        locked, new, other = (
            d / ".q-x-1-1-3.json",
            d / ".q-x-1-1-4.json",
            d / ".other.json",
        )
        fd = self._locked(locked, "")
        for p in (*left, new, other):
            p.write_text("")
        for p in (*left, locked, other):
            os.utime(p, (old, old))
        try:
            assert queue_share.running() == []
            assert sorted(d.iterdir()) == sorted([locked, new, other])
        finally:
            os.close(fd)

    def test_a_failed_register_leaves_no_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def full(*_a: object) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(queue_share.os, "pwrite", full)
        assert queue_share.register("suite-queue:/a", tmp_path, 1) is None
        assert list(queue_share.registry_dir().iterdir()) == []

    @staticmethod
    def _locked(path: Path, text: str) -> int:
        path.write_text(text)
        fd = os.open(path, os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def test_garbage_is_skipped(self) -> None:
        d = queue_share.registry_dir()
        fds = [
            self._locked(d / "q-x-1-1-1.json", "{not json"),
            self._locked(d / "q-x-1-1-2.json", json.dumps(["a"])),
            self._locked(d / "q-x-1-1-3.json", json.dumps({"owner": 3})),
            self._locked(
                d / "q-x-1-1-4.json",
                json.dumps({"owner": "suite-queue:/ok", "weight": "heavy"}),
            ),
        ]
        try:
            got = queue_share.running()
            assert [q.owner for q in got] == ["suite-queue:/ok"]
            assert got[0].weight == 1.0
        finally:
            for fd in fds:
                os.close(fd)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
    def test_another_users_unreadable_entry_is_skipped(self) -> None:
        d = queue_share.registry_dir()
        fd = self._locked(
            d / "q-other-1-1-1.json", json.dumps({"owner": "suite-queue:/o"})
        )
        try:
            (d / "q-other-1-1-1.json").chmod(0)
            assert queue_share.running() == []
            assert (d / "q-other-1-1-1.json").exists()
        finally:
            os.close(fd)

    @pytest.mark.parametrize(
        ("raw", "want"),
        [(None, 1.0), ("x", 1.0), (-2, 1.0), (float("nan"), 1.0), (5, 5.0)],
    )
    def test_weights(self, raw: object, want: float) -> None:
        assert queue_share._weight(raw) == want
        assert queue_share._weight(10**9) == queue_share.MAX_WEIGHT

    def test_an_unusable_registry_falls_back_to_the_users(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        blocker = tmp_path / "file"
        blocker.write_text("")
        monkeypatch.setenv(queue_share.REGISTRY_ENV, str(blocker))
        lockfiles.shared_dir.cache_clear()
        got = queue_share.registry_dir()
        assert got != blocker and got.is_dir()

    def test_the_site_config_names_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conf = tmp_path / "ltvm.conf"
        conf.write_text(f"[memory]\nqueue_registry = {tmp_path / 'r'}\n")
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
        monkeypatch.delenv(queue_share.REGISTRY_ENV)
        assert queue_share.configured_dir() == tmp_path / "r"


class TestPlanOwners:
    def test_usage_and_breakdown(self) -> None:
        p = mem_packing.Packing(0.5, 4.0, 5.0, mode="pooled")
        guests = [
            mem_pool.Guest("a1", 2048, 500, evictable=True, owner="qa"),
            mem_pool.Guest("a2", 2048, 1500, mem_pool.NODE, True, owner="qa"),
            mem_pool.Guest("dev", 2048, 500, owner="me"),
            mem_pool.Guest("old", 2048, 500),
        ]
        tenants = [mem_pool.Tenant("build x", "build", 1000, 2000)]
        r = mem_pool.plan(10**5, 1024, guests, tenants, [], p, True)
        share = math.ceil(0.46 * 2048)
        assert r.owners["qa"].guests == 2
        assert r.owners["qa"].mem_mb == share + 1500
        assert r.owners["qa"].cpus == pytest.approx(0.72 + 0.62)
        assert "" not in r.owners
        assert r.breakdown["evictable"]["count"] == 2
        assert r.breakdown["evictable"]["held_mb"] == 2000
        assert r.breakdown["fixed"]["count"] == 2
        assert r.breakdown["build"] == {
            "count": 1,
            "held_mb": 1000,
            "counted_mb": 3000,
        }


class TestLaunchHold:
    """A queue's launch waits while another queue is further below its
    share; ordinary guests and nodes of a half made cluster do not."""

    _host = TestAdmission._host

    @pytest.fixture
    def pooled(self, site: Path) -> Path:  # noqa: F811
        site.write_text("[memory]\npacking = pooled\nreserve = 1G\n")
        return site

    @pytest.fixture
    def two(self, tmp_path: Path) -> Iterator[tuple[str, str]]:
        owners = []
        held = []
        for name in ("qa", "qb"):
            qdir = tmp_path / name
            qdir.mkdir()
            mem_watch.write_watching(qdir, [])
            owner = f"suite-queue:{qdir}"
            owners.append(owner)
            held.append(queue_share.register(owner, qdir, 1.0))
        yield owners[0], owners[1]
        for h in held:
            assert h is not None
            h.close()

    def _room(self, qa: str) -> int:
        with self._host(100000):
            pool, _ = admission.pooled_room(
                [2048],
                False,
                "qa9",
                mem_packing.settings(),  # type: ignore[arg-type]
                host_memory.LiveMemory(100000),
                owner=qa,
            )
        return 100000 - pool.room + pool.need

    def test_held_for_the_other_queue(
        self,
        pooled: Path,
        two: tuple[str, str],
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        qa, qb = two
        _running(tmp_vmdir, *[(f"qa{i}", 2048, qa) for i in range(4)])
        vm = VMInfo(name="qa9", ip="10.0.0.99", mem=2048, owner_id=qa)
        # Room for one more guest, not two.
        avail = self._room(qa) + 400
        with self._host(avail):
            assert admission._share_shortfall(vm, None, True) is None
            with queue_share.waiting(qb, 950, 0.72):
                got = admission._share_shortfall(vm, None, True)
                assert got is not None and got.fits_when_idle
                assert "further below its fair share" in got.message
                # An ordinary guest is not held.
                assert admission._share_shortfall(vm, None, False) is None
        with self._host(avail + 2000), queue_share.waiting(qb, 950, 0.72):
            # Room for both.
            assert admission._share_shortfall(vm, None, True) is None

    def test_a_half_made_cluster_is_finished(
        self,
        pooled: Path,
        two: tuple[str, str],
        tmp_vmdir: Path,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        qa, qb = two
        _running(
            tmp_vmdir,
            *[(f"qa{i}", 2048, qa) for i in range(4)],
            ("qa-cl1-mds1", 2048, qa),
        )
        vm = VMInfo(name="qa-cl1-oss1", ip="10.0.0.98", mem=2048, owner_id=qa)
        avail = self._room(qa) + 400
        monkeypatch.setenv(queue_share.MACHINE_ENV, "qa-cl1")
        with self._host(avail), queue_share.waiting(qb, 950, 0.72):
            assert admission._share_shortfall(vm, None, True) is None
            monkeypatch.setenv(queue_share.MACHINE_ENV, "qa-cl2")
            assert admission._share_shortfall(vm, None, True) is not None

    def test_launch_says_it_waits(
        self,
        pooled: Path,
        two: tuple[str, str],
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        """A queue guest refused for room leaves a wait marker for the
        other queues while it waits, and removes it after."""
        qa, _ = two
        vm = VMInfo(name="qa9", ip="10.0.0.99", mem=2048, owner_id=qa)
        vm.overlay_path.parent.mkdir(parents=True, exist_ok=True)
        vm.overlay_path.write_text("")
        seen = []
        short = admission._Shortfall("no room", True)
        answers = iter([short, short, None])

        def wait(*_a: object) -> None:
            seen.append([q.waiting for q in queue_share.running()])

        with (
            patch.object(qemu_run, "is_running", return_value=False),
            patch.object(vm_launch, "is_macos", return_value=False),
            patch("ltvm_pkg.image_store.check_backing", return_value=None),
            patch("ltvm_pkg.kernel_store.check_kernel", return_value=None),
            patch.object(qemu_run, "_shmrdma_preflight"),
            patch.object(
                admission,
                "_memory_shortfall",
                side_effect=lambda v, **_kw: next(answers),
            ),
            patch.object(admission, "_cpu_shortfall", return_value=None),
            patch.object(admission, "_share_shortfall", return_value=None),
            patch.object(admission, "wait_launch", side_effect=wait),
            patch.object(qemu_run, "_start_qemu") as start,
            patch.object(admission, "_cluster_nodes", return_value=set()),
        ):
            vm_launch.launch_qemu(vm, wait_seconds=60)
        assert start.called
        assert [sorted(x) for x in seen] == [[False, True]] * 2
        assert not any(q.waiting for q in queue_share.running())
