"""disk_reserve: disk space reserved host wide, so two independent
admitters (two suite queues, a queue and a create, two creates) never
take the same free space."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import disk_floor as qd
from ltvm_pkg import disk_reserve as dr
from ltvm_pkg import suite_queue as sq
from ltvm_pkg import suite_shape, vm_cluster, vm_commands, whpx
from tests.test_suite_queue import _queue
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
short = qd.create_shortfall(15 * qd.GIB, d, root, data, st, nodes=["c1"])
print("ok" if short is None else short, flush=True)
sys.stdin.read()
"""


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
        """22G free and a 15G floor: each queue alone has room for one
        default single VM (about 4.5G), not both together."""
        grow = qd.Growth.of(suite_shape.single_default({}))
        assert 22 * G - (grow.root + grow.data) >= 15 * G
        assert 22 * G - 2 * (grow.root + grow.data) < 15 * G
        st = _statvfs(22 * G)
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        qa = _queue(tmp_path / "a", [], HookOps({}))
        qb = _queue(tmp_path / "b", [], HookOps({}))
        qa.disk = sq.DiskWatch(qa, 15 * G, statvfs=st)
        qb.disk = sq.DiskWatch(qb, 15 * G, statvfs=st)
        qa.vm_record("tt-a1", 1)
        qb.vm_record("tt-b1", 1)
        assert qa.disk.admit("tt-a1", "single").ok
        r = qb.disk.admit("tt-b1", "single")
        assert not r.ok
        assert "running machines' growth" in r.reason
        assert not (qb.live_record("tt-b1") or {}).get("disk_admitted")
        # The first queue's machine destroyed, its tick drops it.
        (qa.live_record("tt-a1") or {})["destroyed"] = sq.now()
        qa.disk.tick()
        assert qb.disk.admit("tt-b1", "single").ok

    def test_a_queue_and_a_create(self, tmp_path: Path) -> None:
        st = _statvfs(22 * G)
        (tmp_path / "a").mkdir()
        q = _queue(tmp_path / "a", [], HookOps({}))
        q.disk = sq.DiskWatch(q, 15 * G, statvfs=st)
        q.vm_record("tt-a1", 1)
        assert q.disk.admit("tt-a1", "single").ok
        grow = qd.Growth.of(suite_shape.single_default({}))
        short = qd.create_shortfall(
            15 * G, tmp_path, grow.root, grow.data, st, nodes=["solo"]
        )
        assert short is not None and "not enough free disk" in short
        # The queue's own child create adds nothing: its VM is reserved.
        assert (
            qd.create_shortfall(
                15 * G, tmp_path, grow.root, grow.data, st, nodes=["tt-a1"]
            )
            is None
        )
        assert dr._mine == {}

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
            short = qd.create_shortfall(
                15 * G, tmp_path, root, data, st, nodes=["c2"]
            )
            assert short is not None
            assert "running machines' growth 4.5G" in short
        finally:
            child.stdin.close()
            child.wait(30)
        assert len(_files(rdir)) == 1
        assert (
            qd.create_shortfall(15 * G, tmp_path, root, data, st, nodes=["c2"])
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
            short = qd.create_shortfall(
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
        short = qd.create_shortfall(
            15 * G, tmp_path, root, data, tight, nodes=nodes, name="cl"
        )
        assert short is not None and "new cluster" in short
        assert dr._mine == {}
        roomy = _statvfs(15 * G + 12 * G)
        assert (
            qd.create_shortfall(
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
                qd.create_shortfall(
                    15 * G, tmp_path, 3 * G, 0, tight, nodes=[n]
                )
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
            SimpleNamespace(
                name=name,
                failover_for=None,
                is_mgs=False,
                is_mds=False,
                mdt_disks=0,
                ost_disks=0,
            )
            for name in ("cl-mds", "cl-client")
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
                backend="whpx",
                ram_dir=windows,
                sizes={"cl-mds": 4096, "cl-client": 4096},
            )
        assert dr._mine == {}

    def test_queue_reserves_backing_once_until_launch_allocates_it(
        self, windows: Path, rdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        q = _queue(windows, [], HookOps({}))
        q.cfg["create_opts"] = ["--backend", "whpx", "--mem=8192"]
        q.disk = sq.DiskWatch(q, 15 * G, statvfs=_statvfs(19 * G))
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
            assert dr.ram_room(rdir, {"tt-a1": (windows, 8193 * M)}) is None
            over = dr.ram_room(rdir, {"tt-a1": (windows, 9 * G)})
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
            qd.create_shortfall(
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
            qd.create_shortfall(0, tmp_path, 1 * G, 0, _statvfs(0), nodes=["v"])
            is None
        )
        s = dr.scan(rdir, nodes_of=lambda n: None)
        assert s.live_nodes == {"v"}
