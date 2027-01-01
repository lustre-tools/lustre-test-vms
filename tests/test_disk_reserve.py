"""disk_reserve: disk space reserved host wide, so two independent
admitters (two suite queues, a queue and a create, two creates) never
take the same free space."""

from __future__ import annotations

import fcntl
import json
import math
import os
import subprocess
import sys
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import disk_floor as qd
from ltvm_pkg import disk_reserve as dr
from ltvm_pkg import (
    disk_usage,
    queue_base,
    queue_watch,
    resource_estimate,
    sizes,
    suite_shape,
    vm_cluster,
    vm_commands,
    vm_state,
    whpx,
    whpx_create,
    whpx_launch,
)
from ltvm_pkg.queue_job import Job
from tests.test_suite_queue import _job, _pass, _queue
from tests.test_suite_queue_control import HookOps

G = qd.GIB
M = qd.MIB


def _statvfs(free: int) -> Any:
    return lambda path: SimpleNamespace(f_bavail=free // 4096, f_frsize=4096)


# Another process's create: it reserves a VM it never makes, says so
# and holds the reservation until its stdin closes.
_CHILD = """
import sys
from types import SimpleNamespace
from pathlib import Path
from ltvm_pkg import disk_floor as qd
d, root, data = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
st = lambda p: SimpleNamespace(f_bavail=22 * qd.GIB // 4096, f_frsize=4096)
short = qd.create_shortfall(
    15 * qd.GIB, qd.new_machine(d, root, data, ["c1"], root_dir=d), st
)
print("ok" if short is None else short, flush=True)
sys.stdin.read()
"""


def _create_shortfall(
    floor: int,
    data_dir: Path,
    root: int,
    data: int,
    statvfs: Any,
    **machine: Any,
) -> str | None:
    new = qd.new_machine(data_dir, root, data, **machine)
    return qd.create_shortfall(floor, new, statvfs)


def _files(directory: Path) -> list[Path]:
    return sorted(directory.glob(f"{dr.PREFIX}*.json"))


@pytest.fixture
def rdir() -> Path:
    return dr.reserve_dir()


@pytest.fixture(autouse=True)
def _no_own_reservation() -> Any:
    """Each test starts without this process's create reservation."""
    yield
    for r in dr._mine.values():
        r.release()
    dr._mine.clear()


class TestTwoAdmitters:
    def test_two_queues_do_not_take_the_same_room(
        self, tmp_path: Path, rdir: Path
    ) -> None:
        """19G free and a 15G floor fit one queue's VM."""
        st = _statvfs(19 * G)
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        qa = _queue(tmp_path / "a", [], HookOps({}))
        qb = _queue(tmp_path / "b", [], HookOps({}))
        qa.disk = queue_watch.DiskWatch(qa, 15 * G, statvfs=st)
        qb.disk = queue_watch.DiskWatch(qb, 15 * G, statvfs=st)
        qa.vm_record("tt-a1", 1)
        qb.vm_record("tt-b1", 1)
        assert qa.disk.admit("tt-a1", "single").ok
        r = qb.disk.admit("tt-b1", "single")
        assert not r.ok
        assert "running machines' growth" in r.reason
        assert not (qb.live_record("tt-b1") or {}).get("disk_admitted")
        # The first queue's machine destroyed, its tick drops it.
        (qa.live_record("tt-a1") or {})["destroyed"] = queue_base.now()
        qa.disk.tick()
        assert qb.disk.admit("tt-b1", "single").ok

    def test_a_queue_and_a_create(self, tmp_path: Path) -> None:
        st = _statvfs(22 * G)
        (tmp_path / "a").mkdir()
        q = _queue(tmp_path / "a", [], HookOps({}))
        q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=st)
        q.vm_record("tt-a1", 1)
        assert q.disk.admit("tt-a1", "single").ok
        grow = qd.Growth.of(suite_shape.single_default({}))
        short = _create_shortfall(
            15 * G, tmp_path, grow.root, grow.data, st, nodes=["solo"]
        )
        assert short is not None and "not enough free disk" in short
        # The queue's own child create adds nothing: its VM is reserved.
        assert (
            _create_shortfall(
                15 * G, tmp_path, grow.root, grow.data, st, nodes=["tt-a1"]
            )
            is None
        )
        assert dr._mine == {}

    def test_queue_children_reserve_only_the_extra_boot_files(
        self, tmp_path, rdir
    ):
        st = _statvfs(25 * G)
        parent = qd.new_machine(tmp_path, 3 * G, 2 * G, nodes=["co1-a"])
        assert dr.admit(15 * G, parent, statvfs=st).ok
        child = replace(parent, name="co1", root=7 * G)
        assert not dr.admit(15 * G, child, statvfs=st, extra_root=6 * G).ok
        assert dr.admit(15 * G, child, statvfs=st, extra_root=4 * G).ok
        assert dr.admit(15 * G, parent, statvfs=st) is None
        other = replace(
            parent, name="co2", nodes=("co2-a",), root=2 * G, data=0
        )
        assert not dr.admit(15 * G, other, statvfs=st).ok

    def test_another_process_then_its_death(
        self, tmp_path: Path, rdir: Path
    ) -> None:
        """A create in another process holds its room until it exits;
        with its VM never made, the reservation is then reaped."""
        st = _statvfs(22 * G)
        root, data = 3 * G, int(1.5 * G)
        child = subprocess.Popen(
            [sys.executable, "-c", _CHILD, str(tmp_path), str(root), str(data)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            cwd=Path(__file__).resolve().parent.parent,
        )
        assert child.stdin is not None and child.stdout is not None
        try:
            assert child.stdout.readline().strip() == "ok"
            short = _create_shortfall(
                15 * G,
                tmp_path,
                root,
                data,
                st,
                nodes=["c2"],
                root_dir=tmp_path,
            )
            assert short is not None
            assert "running machines' growth 4.5G" in short
        finally:
            child.stdin.close()
            child.wait(30)
        assert len(_files(rdir)) == 1
        assert (
            _create_shortfall(15 * G, tmp_path, root, data, st, nodes=["c2"])
            is None
        )
        # The dead one's file is gone; this process's remains.
        [mine] = _files(rdir)
        assert dr._mine[rdir].path == mine


def _machine(name: str, d: Path, root: int, data: int = 0) -> dr.Machine:
    return dr.Machine(name, (name,), d, root, d, data)


class TestReap:
    def _dead(self, rdir: Path, *machines: dr.Machine) -> Path:
        r = dr.Reservation(rdir, "gone")
        r.set(machines)
        r.release()
        return r.path

    def test_dead_owner_without_vms_is_removed(
        self, tmp_path: Path, rdir: Path
    ) -> None:
        path = self._dead(rdir, _machine("gone1", tmp_path, 3 * G))
        s = dr.scan(rdir, nodes_of=lambda n: None)
        assert s.running == [] and s.live_nodes == set()
        assert not path.exists()

    def test_dead_owner_with_a_running_vm_still_counts(
        self, tmp_path: Path, rdir: Path
    ) -> None:
        path = self._dead(rdir, _machine("vm1", tmp_path, 3 * G))
        disks = dr.NodeDisks(True, [], [])
        s = dr.scan(rdir, nodes_of=lambda n: disks)
        assert (tmp_path, 3 * G, []) in s.running
        # Dead: its VM is not covered for a create.
        assert s.live_nodes == set()
        assert path.exists()

    def test_dead_owner_with_a_stopped_vm_is_kept_not_counted(
        self, tmp_path: Path, rdir: Path
    ) -> None:
        path = self._dead(rdir, _machine("vm1", tmp_path, 3 * G))
        disks = dr.NodeDisks(False, [], [])
        assert dr.scan(rdir, nodes_of=lambda n: disks).running == []
        assert path.exists()

    def test_live_owner_counts_before_its_vm_exists(
        self, tmp_path: Path, rdir: Path
    ) -> None:
        r = dr.Reservation(rdir, "live")
        try:
            r.set([_machine("vm1", tmp_path, 3 * G)])
            s = dr.scan(rdir, nodes_of=lambda n: None)
            assert (tmp_path, 3 * G, []) in s.running
            assert s.live_nodes == {"vm1"}
        finally:
            r.release()

    def test_unreadable_file_is_ignored(self, rdir: Path) -> None:
        (rdir / f"{dr.PREFIX}junk.json").write_text("{not json")
        assert dr.scan(rdir).running == []


def _write(path: Path, nbytes: int) -> Path:
    with open(path, "wb") as f:
        f.write(b"x" * nbytes)
        f.flush()
        os.fsync(f.fileno())
    return path


def test_disk_history_uses_shape_and_suite_quantiles(tmp_path: Path) -> None:
    path = tmp_path / "history.json"
    history = disk_usage.History(path)
    single = suite_shape.single_default({})
    shape = disk_usage.profile(single, {})
    for _ in range(19):
        history.record(shape, "sanity", qd.Growth(512 * M, 128 * M))
    history.record(shape, "conf-sanity", qd.Growth(2 * G, G))
    history = disk_usage.History(path)

    assert history.estimate(shape, ["sanity"]) == qd.Growth(768 * M, 256 * M)
    assert history.estimate(shape, ["conf-sanity"]) == qd.Growth(
        2560 * M, 1280 * M
    )
    assert (
        history.estimate(disk_usage.profile({**single, "fs2": 1}, {}), [])
        is None
    )
    assert (
        history.estimate(disk_usage.profile(single, {"snapshots": True}), [])
        is None
    )
    assert (
        qd.Growth.capacity(single, {"snapshots": True}).root
        == 2 * qd.Growth.capacity(single, {}).root
    )


@pytest.mark.parametrize(
    "cfg, shape_options",
    [
        ({"keep_mounted": False}, {}),
        ({"create_opts": ["--p2pmem", "64M"]}, {}),
        ({}, {"ost_pi": "type1"}),
        ({}, {"failover": True}),
    ],
)
def test_refused_snapshot_preserves_capacity_and_history_key(
    cfg: dict[str, Any], shape_options: dict[str, Any]
) -> None:
    shape = {**suite_shape.single_default(cfg), **shape_options}
    requested = {**cfg, "snapshots": True}

    assert qd.Growth.capacity(shape, requested) == qd.Growth.capacity(
        shape, cfg
    )
    assert disk_usage.profile(shape, requested) == disk_usage.profile(
        shape, cfg
    )


def test_a_disk_is_counted_as_create_makes_it() -> None:
    """Regression: 1.1G was counted to the byte, over what the disk has."""
    made = sizes.disk("1.1G")
    assert made % M == 0
    spec = suite_shape.parse("single:disk=1.1G", {})
    disks = qd.data_disks(spec)
    cfg = {"create_opts": ["--nvme", "1.1G", "--root-size=1.1G"]}
    assert qd.target_bytes(spec, {}) == disks * made
    assert qd.nvme_bytes(spec, cfg) == made
    whole = {"create_opts": ["--root-size", str(made // M) + "M"]}
    got, want = (qd.Growth.capacity(spec, c).root for c in (cfg, whole))
    assert got == want


def test_nvme_disks_count_for_every_node() -> None:
    cfg = {"create_opts": ["--nvme", "1G", "--nvme=2G"]}
    assert qd.nvme_bytes(suite_shape.single_default({}), cfg) == 3 * G
    assert qd.nvme_bytes(suite_shape.single_default({}), {}) == 0


def test_cluster_nvme_matches_create() -> None:
    shape = suite_shape.parse("cluster:clients=2,run_from=mds1", {})
    cfg = {
        "cluster_create_opts": [
            "--client-nvme",
            "1G",
            "--client-nvme=2G",
            "--node-nvme",
            "q-oss1=1G",
            "--node-nvme=q-c1=2G",
        ]
    }
    nodes = suite_shape.cluster_nodes("q", shape)
    drives = vm_cluster._node_nvme_sizes(
        nodes, ["1G", "2G"], ["q-oss1=1G", "q-c1=2G"]
    )
    assert qd.nvme_bytes(shape, cfg) == sum(map(sum, drives.values())) == 12 * G
    assert (
        qd.Growth.capacity(shape, cfg).data
        == qd.Growth.capacity(shape, {}).data + 12 * G
    )


@pytest.mark.parametrize(
    "prealloc", [[], ["--disk-prealloc"], ["--disk-prealloc=full"]]
)
def test_queue_reserves_the_disks_create_will_allocate(
    tmp_path, rdir, prealloc
):
    q = _queue(
        tmp_path,
        [],
        HookOps({}),
        create_opts=[
            "--disk-size=3G",
            "--disk-size",
            "2G",
            "--mdt-disks=0",
            "--ost-disks",
            "3",
            "--nvme=2G",
            *prealloc,
        ],
        cluster_create_opts=[
            "--disk-size=2G",
            "--client-nvme=1G",
            "--mgt-disk",
            *prealloc,
        ],
    )
    watch = queue_watch.DiskWatch(q, 15 * G)
    watch.history = disk_usage.History(tmp_path / "empty.json")
    assert watch.candidate("single").data == (8 if prealloc else 4) * G
    assert watch.candidate("cluster").data == (16 if prealloc else 8) * G


def test_history_cannot_discount_preallocated_disks(
    tmp_path, rdir, monkeypatch
):
    q = _queue(
        tmp_path,
        [],
        HookOps({}),
        create_opts=["--disk-prealloc", "--disk-size=1G"],
    )
    watch = queue_watch.DiskWatch(q, 15 * G)
    small = resource_estimate.Estimate(M, 0, M)
    monkeypatch.setattr(
        watch,
        "forecast",
        lambda *args, **kwargs: {"root": small, "data": small},
    )
    machine = watch.candidate("single")
    assert machine.data == 6 * G
    assert machine.data_estimate is None


def test_queue_records_disk_end_and_peak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))
    job = _job("sanity", ["1"], 60)
    ops = HookOps({"sanity": [_pass(["1"])]})
    q = _queue(tmp_path, [job], ops, max_vms=1)
    root = _write(tmp_path / "root", 4 * M)
    data = _write(tmp_path / "data", 3 * M)
    ops.disk_files = lambda vm, shape: ([root], [data, data])  # type: ignore[method-assign]
    q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(100 * G))
    q.run()

    att = job.attempts[0]
    assert "resource_samples" not in att
    held = qd.allocated([root])
    assert att["resource_usage"]["root"] == [held, 0, held]

    assert (
        att["disk_end"]
        == att["disk_peak"]
        == [qd.allocated([root]), qd.allocated([data])]
    )
    assert (
        q.disk.history.estimate(q.disk._key("single"), [job.suite]) is not None
    )


def test_learned_admission_and_an_overrun_on_the_host(
    tmp_path: Path, rdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q = _queue(tmp_path, [], HookOps({}))
    q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(22 * G))
    q.disk.history = disk_usage.History(tmp_path / "usage.json")
    q.disk.history.record(
        q.disk._key("single"), "sanity", qd.Growth(512 * M, 128 * M)
    )
    names = ["tt-q1", "tt-q2"]
    for index, vm in enumerate(names, 1):
        q.vm_record(vm, index)
        assert q.disk.admit(vm, "single").ok
    overlay = _write(tmp_path / "root", M)
    root_bytes = 900 * M
    capacity = qd.Growth.capacity(q.ops.spec("single"), q.cfg)

    # Model a larger allocated file without actually writing a gigabyte.
    original = qd.allocated
    monkeypatch.setattr(
        qd,
        "allocated",
        lambda paths: root_bytes if overlay in paths else original(paths),
    )
    scan = dr.scan(
        rdir,
        nodes_of=lambda n: dr.NodeDisks(
            True, [overlay] if n == names[0] else [], []
        ),
    )
    assert (q.disk.root_dir("single"), capacity.root, [overlay]) in scan.running
    room = qd.room(15 * G, [], scan.running, statvfs=_statvfs(22 * G))
    assert not room.ok


def _start_attempt(job: Job, vm: str, **fields: Any) -> dict[str, Any]:
    n = len(job.attempts) + 1
    attempt = {
        "n": n,
        "run_id": f"r{n}",
        "started": queue_base.now(),
        "only": job.only,
        **fields,
    }
    job.attempts.append(attempt)
    job.state = "running"
    job.vm = vm
    return attempt


def test_near_floor_evicts_only_a_measured_running_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ltvm_pkg.resource_estimate import Estimate

    ops = HookOps({})
    job = _job("sanity", ["1"], 1)
    q = _queue(tmp_path, [job], ops)
    free = 100 * G
    q.disk = queue_watch.DiskWatch(
        q, 15 * G, statvfs=lambda path: _statvfs(free)(path)
    )
    q.disk.history = disk_usage.History(tmp_path / "usage.json")
    q.vm_record("tt-q1", 1)
    assert q.disk.admit("tt-q1", "single").ok
    q.disk.history.record_job(
        q.disk._key("single"),
        "sanity",
        {
            "root": Estimate(400 * M, 50 * M, 512 * M),
            "data": Estimate(100 * M, 20 * M, 128 * M),
        },
    )
    for index in (2, 3):
        vm = f"tt-q{index}"
        rec = q.vm_record(vm, index)
        assert q.disk.admit(vm, "single").ok
        assert rec["disk_forecast"]
        rec["disk_peak"] = [index * M, 0]
    ops.vms.update(("tt-q1", "tt-q2", "tt-q3"))
    killed: list[str] = []

    def kill(name: str, shape: str) -> bool:
        killed.append(name)
        return True

    monkeypatch.setattr(ops, "kill", kill, raising=False)
    free = 15 * G + 512 * M
    q.disk.tick()
    assert not q.disk.low
    assert not killed
    assert not q.evicted("tt-q3")

    attempt = _start_attempt(job, "tt-q2")
    q.disk.tick()
    assert killed == ["tt-q2"]
    assert q.evicted("tt-q2")
    assert attempt["disk_eviction"]
    assert not q.evicted("tt-q3")


def test_disk_eviction_waits_for_the_other_queues_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    free = 100 * G
    queues = []
    killed = []

    def kill(name: str, shape: str) -> bool:
        killed.append(name)
        return True

    for index in (1, 2):
        folder = tmp_path / str(index)
        folder.mkdir()
        job = _job("sanity", ["1"], 1)
        ops = HookOps({})
        q = _queue(folder, [job], ops)
        q.disk = queue_watch.DiskWatch(
            q, 15 * G, statvfs=lambda path: _statvfs(free)(path)
        )
        q.disk.history = disk_usage.History(folder / "usage.json")
        q.disk.history.record(
            q.disk._key("single"), "sanity", qd.Growth(512 * M, 128 * M)
        )
        vm = f"tt-q{index}"
        rec = q.vm_record(vm, index)
        assert q.disk.admit(vm, "single").ok
        _start_attempt(job, vm)
        ops.vms.add(vm)
        monkeypatch.setattr(ops, "kill", kill, raising=False)
        queues.append((q.disk, rec))

    (first, victim), (second, _) = queues
    free = 15 * G + 512 * M
    first.tick()
    first.tick()
    second.tick()
    assert killed == ["tt-q1"]

    victim["destroyed"] = queue_base.now()
    first.tick()
    second.tick()
    assert killed == ["tt-q1", "tt-q2"]


def test_disk_evictions_learn_peaks_and_stop_at_the_job_limit(
    tmp_path: Path,
) -> None:
    job = _job("sanity", ["1"], 1)
    q = _queue(tmp_path, [job], HookOps({}))
    q.disk = queue_watch.DiskWatch(q, 15 * G)
    q.disk.history = disk_usage.History(tmp_path / "usage.json")
    q.disk.eviction_limit = 2
    key = q.disk._key("single")

    for index, state in enumerate(("pending", "failed"), 1):
        vm = f"tt-q{index}"
        q.vm_record(vm, index)
        att = _start_attempt(
            job, vm, disk_eviction=True, disk_peak=[512 * M, index * G]
        )
        outcome = q.collector.finish_attempt(vm, job, "evicted", None, None)
        assert outcome.rebuild
        assert job.state == state
        assert job.disk_evictions == job.evictions == index
        assert not job.no_evict
        assert (
            q.disk.history.estimate(key, ["sanity"]).data == index * 5 * G // 4
        )
        data = q.disk.history.forecast(key, ["sanity"])["data"]
        assert data.peak == index * G
        assert data.mean == (index + 1) * G / 2
        assert "disk_end" not in att


def test_old_single_record_is_sampled_without_nodes_field(
    tmp_path: Path,
) -> None:
    job = _job("sanity", ["1"], 1)
    ops = HookOps({})
    q = _queue(tmp_path, [job], ops)
    root = _write(tmp_path / "root", 4 * M)
    ops.disk_files = lambda vm, shape: ([root], [])  # type: ignore[method-assign]
    q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(100 * G))
    vm = "tt-q1"
    rec = q.vm_record(vm, 1)
    rec.update(up=queue_base.now())
    rec.pop("nodes")
    att = _start_attempt(job, vm)

    q.disk.tick()

    assert att["disk_peak"] == [qd.allocated([root]), 0]
    assert q.disk.reservation is not None


def test_admission_guard_does_not_change_the_reported_floor(
    tmp_path: Path,
) -> None:
    room = qd.room(
        15 * G,
        [(tmp_path, M)],
        [],
        statvfs=_statvfs(16 * G),
        guard=G,
    )

    assert not room.ok
    assert room.floor == 15 * G
    assert room.guard == G
    assert not room.low
    assert "floor 15.0G, guard 1.0G" in room.reason


class TestNoDoubleCount:
    def test_grown_disk_is_subtracted(self, tmp_path: Path, rdir: Path) -> None:
        """A VM that has written part of what it is expected to is owed
        only the rest: free space already shows what it wrote."""
        overlay = _write(tmp_path / "vm1.qcow2", 1 * M)
        held = qd.allocated([overlay])
        assert held >= 1 * M
        r = dr.Reservation(rdir, "live")
        try:
            r.set([_machine("vm1", tmp_path, 3 * M)])
            disks = dr.NodeDisks(True, [overlay], [])
            s = dr.scan(rdir, nodes_of=lambda n: disks)
            room = qd.room(1 * G, [], s.running, statvfs=_statvfs(100 * G))
            [fs] = room.filesystems
            assert fs.owed == 3 * M - held
        finally:
            r.release()

    def test_shared_disk_counts_once(self, tmp_path: Path, rdir: Path) -> None:
        """A failover pair lists the same data disk on both nodes."""
        shared = _write(tmp_path / "pair-disk1.img", 1 * M)
        held = qd.allocated([shared])
        r = dr.Reservation(rdir, "live")
        try:
            r.set([dr.Machine("c", ("p", "q"), tmp_path, 0, tmp_path, 3 * M)])
            disks = dr.NodeDisks(True, [], [shared])
            s = dr.scan(rdir, nodes_of=lambda n: disks)
            room = qd.room(1 * G, [], s.running, statvfs=_statvfs(100 * G))
            assert room.filesystems[0].owed == 3 * M - held
        finally:
            r.release()

    def test_vm_in_two_reservations_counts_once(
        self, tmp_path: Path, rdir: Path
    ) -> None:
        """A queue resumed while its old runner's file still lists its
        VM: the VM counts once."""
        a = dr.Reservation(rdir, "old")
        b = dr.Reservation(rdir, "new")
        try:
            a.set([_machine("vm1", tmp_path, 3 * G)])
            b.set([_machine("vm1", tmp_path, 3 * G)])
            s = dr.scan(rdir, nodes_of=lambda n: None)
            assert sum(g for _, g, _ in s.running) == 3 * G
            assert dr.scan(rdir, seen_nodes={"vm1"}).running == []
        finally:
            a.release()
            b.release()


class TestOtherFilesystems:
    """overlays/ has room; the disk another VM's --disk-dir is on is
    full."""

    @pytest.fixture
    def dirs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Path, Path]:
        overlays, hdd = tmp_path / "overlays", tmp_path / "hdd"
        overlays.mkdir()
        hdd.mkdir()
        monkeypatch.setattr(qd, "overlays_dir", lambda: overlays)

        def device(path: Path) -> int:
            return 2 if hdd in (path, *path.parents) else 1

        monkeypatch.setattr(qd, "device_of", device)
        monkeypatch.setattr(qd, "room", partial(qd.room, device=device))
        return overlays, hdd

    @staticmethod
    def _free(hdd: Path) -> Any:
        return lambda path: _statvfs(10 * G if path == str(hdd) else 40 * G)(
            path
        )

    def test_a_create_checks_only_the_disks_it_uses(
        self, dirs: tuple[Path, Path], rdir: Path
    ) -> None:
        overlays, hdd = dirs
        st = self._free(hdd)
        other = dr.Reservation(rdir, "other")
        try:
            other.set([dr.Machine("big", ("big",), overlays, G, hdd, 30 * G)])
            short = _create_shortfall(
                15 * G, hdd, 3 * G, G, st, nodes=["on-hdd"]
            )
            assert short is not None and str(hdd) in short
            assert (
                _create_shortfall(
                    15 * G, overlays, 3 * G, G, st, nodes=["elsewhere"]
                )
                is None
            )
        finally:
            other.release()

    def test_a_queue_waits_only_for_the_disks_a_machine_uses(
        self, tmp_path: Path, dirs: tuple[Path, Path], rdir: Path
    ) -> None:
        overlays, hdd = dirs
        q = _queue(
            tmp_path,
            [],
            HookOps({}),
            cluster_create_opts=[f"--disk-dir={hdd}"],
        )
        q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=self._free(hdd))
        assert q.disk.admit("tt-q1", "single").ok
        held = q.disk.admit("tt-q-cl1", "cluster")
        assert not held.ok and str(hdd) in held.reason
        q.disk.tick()
        assert q.disk.low
        q.disk.stop()

    def test_another_vms_full_disk_is_not_the_queues(
        self, tmp_path: Path, dirs: tuple[Path, Path], rdir: Path
    ) -> None:
        overlays, hdd = dirs
        q = _queue(tmp_path, [], HookOps({}))
        q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=self._free(hdd))
        other = dr.Reservation(rdir, "other")
        try:
            other.set([dr.Machine("big", ("big",), overlays, G, hdd, 30 * G)])
            assert q.disk.admit("tt-q1", "single").ok
            q.disk.tick()
            assert not q.disk.low
        finally:
            other.release()
            q.disk.stop()


class TestCluster:
    def test_admission_checks_only_filesystems_the_new_vm_uses(
        self, tmp_path: Path, rdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        native = tmp_path / "native"
        windows = tmp_path / "windows"
        native.mkdir()
        windows.mkdir()
        monkeypatch.setattr(
            qd, "device_of", lambda path: 1 if path == native else 2
        )
        other = dr.Reservation(rdir, "other")
        try:
            other.set([_machine("native", native, 30 * G)])
            short = _create_shortfall(
                15 * G,
                windows,
                3 * G,
                0,
                _statvfs(20 * G),
                nodes=["whpx"],
                root_dir=windows,
            )
            assert short is None
        finally:
            other.release()

    def test_admitted_as_a_unit(self, tmp_path: Path, rdir: Path) -> None:
        nodes = ["cl-mds", "cl-oss", "cl-client"]
        root, data = 3 * 3 * G, 2 * G
        # One node would fit; the cluster does not.
        tight = _statvfs(15 * G + 5 * G)
        short = _create_shortfall(
            15 * G, tmp_path, root, data, tight, nodes=nodes, name="cl"
        )
        assert short is not None and "new cluster" in short
        assert dr._mine == {}
        roomy = _statvfs(15 * G + 12 * G)
        assert (
            _create_shortfall(
                15 * G, tmp_path, root, data, roomy, nodes=nodes, name="cl"
            )
            is None
        )
        rec = json.loads(_files(rdir)[0].read_text())
        assert [m["name"] for m in rec["machines"]] == ["cl"]
        assert rec["machines"][0]["nodes"] == nodes
        # Each node's create finds its VM reserved and adds nothing.
        for n in nodes:
            assert (
                _create_shortfall(15 * G, tmp_path, 3 * G, 0, tight, nodes=[n])
                is None
            )
        rec = json.loads(_files(rdir)[0].read_text())
        assert len(rec["machines"]) == 1


class TestFileBackedRam:
    @pytest.fixture
    def windows(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setattr(whpx, "overlays", lambda: tmp_path)
        monkeypatch.setattr(whpx, "file_ram_dir", lambda: tmp_path)
        monkeypatch.setattr(qd, "_statvfs", _statvfs(19 * G))
        return tmp_path

    def test_single_vm_combines_backing_and_overlay_growth(
        self, windows: Path
    ) -> None:
        args = SimpleNamespace(
            name="solo", backend="whpx", mem=8192, disk_floor="15G"
        )
        with pytest.raises(SystemExit):
            vm_commands._wait_for_disk(args, 0, 0, 0)
        assert dr._mine == {}

    def test_cluster_combines_backing_before_the_first_node(
        self, windows: Path
    ) -> None:
        nodes = [
            vm_state.ClusterNode("cl-mds", ["mgs", "mds"], mdt_disks=1),
            vm_state.ClusterNode("cl-client", ["client"]),
        ]
        with pytest.raises(SystemExit):
            vm_cluster._require_cluster_disk(
                "cl",
                nodes,
                {},
                "1G",
                "",
                "15G",
                0,
                room=whpx_create.disk_room(
                    "whpx", lambda: {"cl-mds": 4096, "cl-client": 4096}
                ),
            )
        assert dr._mine == {}

    def test_queue_reserves_backing_once_until_launch_allocates_it(
        self, windows: Path, rdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        q = _queue(windows, [], HookOps({}))
        q.cfg["create_opts"] = ["--backend", "whpx", "--mem=8192"]
        q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(19 * G))
        q.vm_record("tt-a1", 1)
        blocked = q.disk.admit("tt-a1", "single")
        assert not blocked.ok
        assert blocked.need[str(windows)] > 11 * G

        q.disk.statvfs = _statvfs(32 * G)
        admitted = q.disk.admit("tt-a1", "single")
        assert admitted.ok
        scanned = dr.scan(rdir, nodes_of=lambda _: None)
        assert (
            sum(size for _, size, _ in scanned.running)
            == admitted.need[str(windows)]
        )

        monkeypatch.setattr(qd, "_statvfs", _statvfs(19 * G))
        args = SimpleNamespace(name="tt-a1", backend="whpx", mem=8192)
        assert vm_commands._wait_for_disk(args, 0, 0, 0) == 0
        assert dr._mine == {}
        with dr.host_lock(rdir):
            assert (
                whpx_launch.ram_room(rdir, {"tt-a1": (windows, 8193 * M)})
                is None
            )
            over = whpx_launch.ram_room(rdir, {"tt-a1": (windows, 9 * G)})
        assert over is not None and not over.ok
        assert over.need == {str(windows): 9 * G - 8193 * M}

        allocated = dr.NodeDisks(True, [], [])
        scanned = dr.scan(rdir, nodes_of=lambda _: allocated)
        assert sum(size for _, size, _ in scanned.running) == (
            admitted.need[str(windows)] - 8193 * M
        )
        monkeypatch.setattr(dr, "node_disks", lambda _: allocated)
        q.disk.statvfs = _statvfs(32 * G - 8193 * M)
        [fs] = q.disk.room().filesystems
        assert fs.owed == admitted.need[str(windows)] - 8193 * M
        q.disk.stop()


class TestLock:
    def test_free_after_admission(self, tmp_path: Path, rdir: Path) -> None:
        assert (
            _create_shortfall(
                15 * G, tmp_path, 1 * G, 0, _statvfs(100 * G), nodes=["v"]
            )
            is None
        )
        fd = os.open(rdir / dr.ADMIT_LOCK, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def test_floor_off_still_reserves(self, tmp_path: Path, rdir: Path) -> None:
        assert (
            _create_shortfall(0, tmp_path, 1 * G, 0, _statvfs(0), nodes=["v"])
            is None
        )
        s = dr.scan(rdir, nodes_of=lambda n: None)
        assert s.live_nodes == {"v"}


def test_shared_template_charged_once_across_reservations(
    tmp_path: Path, rdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = dr.SharedBase("digest", tmp_path / "digest")
    base.path.mkdir()
    image = _write(base.path / "root.qcow2", 8 * M)
    os.link(image, base.path / "duplicate")
    held = image.stat().st_blocks * 512
    assert held > 0
    read_space = dr.shared_space
    walks = []

    def shared_space(bases):
        with (rdir / dr.ADMIT_LOCK).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        walks.append(True)
        return read_space(bases)

    monkeypatch.setattr(dr, "shared_space", shared_space)
    qa = dr.Reservation(rdir, "first")
    qb = dr.Reservation(rdir, "second")
    m = dr.Machine("fork", ("fork",), tmp_path, M, tmp_path, M, base=base)
    candidate = dr.Machine("new", ("new",), tmp_path, M, tmp_path, M)
    try:
        qa.set([], [base])
        qb.set([m], [base])
        assert dr.Machine.of(m.as_dict()) == m
        for index, resources in enumerate(([m], [])):
            qb.set(resources)
            room = dr.admit(15 * G, candidate, _statvfs(16 * G), directory=rdir)
            assert room is not None and room.ok
            assert len(walks) == index
            assert room.shared_bases == {str(base.path): held}
            assert room.as_dict()["shared_bases"] == room.shared_bases
            assert len(walks) == index + 1
            assert room.filesystems[0].free == 16 * G
            dr._mine.pop(rdir).release()
        q = _queue(tmp_path, [], HookOps({}))
        q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(100 * G))
        q.disk.tick()
        assert q.state["disk"]["shared_bases"] == {str(base.path): held}
        assert len(walks) == 3
        assert q.disk.reservation is not None
        q.disk.reservation.release()
    finally:
        qa.release()
        qb.release()
    assert not dr.scan(rdir).bases


def test_measured_growth_pools_across_queue_reservations(
    tmp_path: Path, rdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ltvm_pkg.resource_estimate import Estimate

    monkeypatch.setattr(qd, "packing_k", lambda: 3.0)
    estimate = Estimate(100 * M, 50 * M, 180 * M)
    capacity = qd.Growth(512 * M, 0)
    first = dr.Machine(
        "one",
        ("one",),
        tmp_path,
        310 * M,
        tmp_path,
        0,
        capacity=capacity,
        root_estimate=estimate,
    )
    second = dr.Machine(
        "two",
        ("two",),
        tmp_path,
        310 * M,
        tmp_path,
        0,
        capacity=capacity,
        root_estimate=estimate,
    )
    a = dr.Reservation(rdir, "queue one")
    b = dr.Reservation(rdir, "queue two")
    try:
        a.set([first])
        b.set([second])
        scan = dr.scan(rdir, nodes_of=lambda _: None)
        room = qd.room(
            15 * G,
            [],
            scan.running,
            statvfs=_statvfs(15 * G + 420 * M),
            claims=scan.claims,
        )
        assert room.ok
        assert room.filesystems[0].owed == 200 * M + math.ceil(150 * M * 2**0.5)
        old = qd.room(
            15 * G,
            first.new() + second.new(),
            [],
            statvfs=_statvfs(15 * G + 420 * M),
        )
        assert not old.ok
    finally:
        a.release()
        b.release()


def test_pooled_growth_on_two_filesystems(tmp_path: Path) -> None:
    from ltvm_pkg.resource_estimate import Estimate

    root = tmp_path / "root"
    data = tmp_path / "data"
    estimate = Estimate(100 * M, 20 * M, 130 * M)
    held = _write(tmp_path / "disk.qcow2", 120 * M)
    claims = [
        qd.DiskClaim("same", root, estimate, 1 * G),
        qd.DiskClaim("same", data, estimate, 1 * G, [held]),
    ]
    room = qd.room(
        15 * G,
        [],
        [],
        statvfs=_statvfs(15 * G + 200 * M),
        device=lambda path: 1 if path == root else 2,
        claims=claims,
    )
    by_path = {f.path: f for f in room.filesystems}
    k = qd.packing_k()
    assert room.need[str(root)] == (100 + k * 20) * M
    assert by_path[data].owed == k * 20 * M
    assert room.ok


def test_planning_room_uses_same_claims_without_reserving(
    tmp_path: Path, rdir: Path
) -> None:
    from ltvm_pkg.resource_estimate import Estimate

    q = _queue(tmp_path, [], HookOps({}))
    watch = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(18 * G))
    watch.history = disk_usage.History(tmp_path / "usage.json")
    watch.history.record_job(
        watch._key("single"),
        "sanity",
        {
            "root": Estimate(400 * M, 40 * M, 460 * M),
            "data": Estimate(300 * M, 60 * M, 420 * M),
        },
    )
    watch.history.record_job(
        watch._key("single"),
        "quota",
        {
            "root": Estimate(1200 * M, 40 * M, 1260 * M),
            "data": Estimate(1500 * M, 60 * M, 1620 * M),
        },
    )
    a = watch.candidate("single", "sanity")
    b = watch.candidate("single", "sanity")
    assert a.name != b.name
    room = watch.planning_room([a, b])
    assert room.ok
    assert not _files(rdir)
    fork = watch.candidate("single", "sanity", disk_usage.FORK)
    assert watch.planning_room([fork]).ok
    assert fork.root < 512 * M
    assert fork.data < 2 * G
    source = watch.candidate("single", "sanity", disk_usage.TEMPLATE)
    assert source.snap >= 2 * G
    assert not watch.planning_room([source]).ok
    before = watch.planning_room([a])
    q.vm_record("tt-q1", 1)
    q.disk = watch
    admitted = watch.admit("tt-q1", "single", "sanity")
    assert admitted.ok
    assert admitted.need == before.need
    watch.stop()


def test_planning_baseline_credits_only_this_queues_files(
    tmp_path: Path, rdir: Path
) -> None:
    q = _queue(tmp_path, [], HookOps({}))
    q.disk = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(100 * G))
    path = _write(tmp_path / "own-disk", 8 * M)
    q.ops.disk_files = lambda vm, shape: ([path], [path])  # type: ignore[method-assign]
    own = q.vm_record("tt-q1", 1)
    own["up"] = queue_base.now()
    other = dr.Reservation(rdir, "other")
    try:
        other.set([_machine("other", q.disk.root_dir("single"), 80 * M)])
        [now] = q.disk.planning_room([]).filesystems
        planned = q.disk.planning_baseline()
        [baseline] = planned.filesystems
        assert now.owed > baseline.owed == 80 * M
        assert baseline.free == now.free + qd.allocated([path])
        assert planned.floor == 15 * G + qd.GUARD
        assert not own.get("disk_admitted")
    finally:
        other.release()


def test_unseen_standard_queue_counts_sparse_disks_with_a_margin(
    tmp_path, rdir
):
    q = _queue(tmp_path, [], HookOps({}))
    watch = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(37 * G))
    watch.history = disk_usage.History(tmp_path / "empty.json")
    machines = [watch.candidate("single", "sanity") for _ in range(12)]

    assert all(
        m.root_estimate and m.root_estimate.mean == 512 * M for m in machines
    )
    room = watch.planning_room(machines)
    assert room.ok
    [fs] = room.filesystems
    assert room.need[str(fs.path)] > 12 * (512 + 700) * M
    assert room.need[str(fs.path)] < 21 * G
    q.cfg["create_opts"] = ["--disk-prealloc"]
    assert watch.candidate("single", "sanity").root_estimate is None


def test_disk_admission_reclaims_an_idle_fork_template(tmp_path, rdir):
    from ltvm_pkg import fork_cache

    q = _queue(tmp_path, [], HookOps({}))
    q.forks.cache = fork_cache.Cache(tmp_path / "fork-cache")
    directory = q.forks.cache.root / ("a" * 64)
    directory.mkdir(parents=True)
    path = _write(directory / "guest.ram", 8 * M)
    size = qd.allocated([path])
    watch = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(100 * G))
    q.disk = watch
    q.vm_record("tt-q1", 1)
    machine = watch.candidate("single", "sanity", name="tt-q1")
    initial = watch.room(machine)
    [fs] = initial.filesystems
    minimum = (
        initial.floor + initial.guard + fs.owed + initial.need[str(fs.path)]
    )
    minimum = (minimum + 4095) // 4096 * 4096
    watch.statvfs = lambda p: _statvfs(
        minimum + (0 if path.exists() else size)
    )(p)
    actual = watch.room(machine)
    watch.statvfs = lambda p: _statvfs(
        minimum - 4096 + (0 if path.exists() else size)
    )(p)
    before = watch.room(machine)
    assert actual.ok
    assert not before.ok
    assert (
        watch.planning_baseline().filesystems[0].free
        == before.filesystems[0].free + size
    )
    try:
        assert watch.admit("tt-q1", "single", "sanity").ok
        assert not directory.exists()
    finally:
        watch.stop()


def test_fork_overrun_reserves_more_than_held_without_charging_full_disk(
    tmp_path, rdir
):
    q = _queue(tmp_path, [], HookOps({}))
    watch = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(100 * G))
    fields = watch._candidate_fields("tt-q1", "single", disk_usage.FORK)
    base = dr.SharedBase("template", tmp_path / "template")
    fields.update(base.as_dict(), disk_overrun=True, disk_held=[M, 2 * G])
    machine = watch._machine(fields)
    assert machine.data_estimate is not None
    assert 2 * G < machine.data_estimate.mean < machine.capacity.data
    claims = []
    machine.new(claims)
    assert len(claims) == 2


@pytest.mark.parametrize("alive", [True, False])
def test_an_overrun_with_a_forecast_owes_a_share_of_what_it_holds(
    tmp_path: Path, rdir: Path, alive: bool
) -> None:
    q = _queue(tmp_path, [], HookOps({}))
    watch = queue_watch.DiskWatch(q, 15 * G, statvfs=_statvfs(100 * G))
    fields = watch._candidate_fields("tt-q1", "single", disk_usage.ORDINARY)
    assert fields["disk_forecast"]
    fields.update(disk_overrun=True)
    machine = watch._machine(fields)
    data = _write(tmp_path / "data", 64 * M)
    machine = replace(machine, data=32 * M)
    assert machine.capacity is not None
    claims: list[qd.DiskClaim] = []
    whole = machine.running([], [data], alive, claims)
    if not alive:
        assert [size for _, size, _ in whole] == [
            machine.capacity.root,
            machine.capacity.data,
        ]
        return
    assert not whole
    held = qd.allocated([data])
    assert claims[1].estimate.mean >= held + 128 * M
    assert claims[1].estimate.mean < machine.capacity.data
