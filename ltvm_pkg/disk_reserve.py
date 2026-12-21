"""Disk space reserved host wide, so independent admitters do not
count the same free space (disk_floor).

Each suite queue's disk watch, each `ltvm create` and each `ltvm
cluster create` checks that a filesystem keeps the floor after a new
machine has grown.  Checked one admitter at a time, two queues (or a
queue and a create) each saw the same free space and each took it.
Now every admitter takes one host lock (an flock on ADMIT_LOCK in the
queue registry, queue_share.registry_dir), reads every reservation,
subtracts them as well as its own, and writes its own reservation
before letting the lock go. For WHPX file-backed RAM the same lock
covers QEMU allocating the backing and publishing that it is running.

A reservation is a file ``d-*.json`` per process: its owner, and per
machine the VMs it is made of and what it is expected to write in the
directory its root overlays go in and the one its data disks go in.
The process holds an flock on the file for as long as it lives, which
is how others tell it is alive.  What a machine's disks already hold
is subtracted from what it is expected to write, so a disk that has
grown is not counted twice; a file listed twice (a failover pair's
shared disks), or a VM listed by two reservations, counts once.

A live owner's machines count from admission, before their VMs exist.
Once the owner is gone its file stays while any of its VMs exist, and
counts the machines with a node still running (a create's VM goes on
writing after `ltvm create` has returned).  A file with none of its VMs
left is removed (when this user may).  A create run by a queue or a
cluster create, for a VM that live owner already reserved, adds
nothing of its own.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import disk_floor

ADMIT_LOCK = "disk-admit.lock"
PREFIX = "d-"


def reserve_dir() -> Path:
    from .queue_share import registry_dir

    return registry_dir()


@contextlib.contextmanager
def host_lock(directory: Path) -> Iterator[None]:
    """The host's admission lock.  When it cannot be opened the caller
    goes on unlocked, as a registry that cannot be used is ignored."""
    from .build_budget import _open_shared

    try:
        fd = _open_shared(directory / ADMIT_LOCK, os.O_RDONLY | os.O_CREAT)
    except OSError:
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Machine:
    """One reserved machine: a VM or a cluster, admitted as a unit."""

    name: str
    nodes: tuple[str, ...]
    root_dir: Path
    root: int
    data_dir: Path
    data: int
    # Memory snapshots (mem_snapshot): the machine's own snapshot
    # directory, and what its snapshots are expected to hold there.
    snap_dir: Path | None = None
    snap: int = 0
    ram_dir: Path | None = None
    ram: dict[str, int] = field(default_factory=dict)

    def new(self) -> list[tuple[Path, int]]:
        out = [(self.root_dir, self.root), (self.data_dir, self.data)]
        if self.snap_dir is not None and self.snap:
            out.append((self.snap_dir, self.snap))
        if self.ram_dir is not None and self.ram:
            out.append((self.ram_dir, sum(self.ram.values())))
        return out

    def pending_ram(self, active: set[str]) -> dict[str, tuple[Path, int]]:
        path = self.ram_dir
        if path is None:
            return {}
        return {
            n: (path, size) for n, size in self.ram.items() if n not in active
        }

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "nodes": list(self.nodes),
            "root_dir": str(self.root_dir),
            "root": self.root,
            "data_dir": str(self.data_dir),
            "data": self.data,
        }
        if self.snap_dir is not None and self.snap:
            d["snap_dir"] = str(self.snap_dir)
            d["snap"] = self.snap
        if self.ram_dir is not None and self.ram:
            d["ram_dir"] = str(self.ram_dir)
            d["ram"] = self.ram
        return d

    @classmethod
    def of(cls, d: Any) -> Machine | None:
        try:
            nodes = tuple(str(n) for n in d["nodes"])
            snap = max(0, int(d.get("snap") or 0))
            return cls(
                str(d["name"]),
                nodes,
                Path(str(d["root_dir"])),
                max(0, int(d["root"])),
                Path(str(d["data_dir"])),
                max(0, int(d["data"])),
                Path(str(d["snap_dir"]))
                if snap and d.get("snap_dir")
                else None,
                snap,
                Path(str(d["ram_dir"])) if d.get("ram_dir") else None,
                {
                    n: max(0, int(size))
                    for n, size in (d.get("ram") or {}).items()
                    if n in nodes
                },
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            return None


def snapshot_files(snap_dir: Path | None) -> list[Path]:
    """The files under a machine's snapshot directory, at any depth."""
    if snap_dir is None:
        return []
    out: list[Path] = []
    for top, _dirs, files in os.walk(snap_dir):
        out += [Path(top) / f for f in files]
    return out


@dataclass
class NodeDisks:
    running: bool
    roots: list[Path]
    datas: list[Path]


def node_disks(name: str) -> NodeDisks | None:
    """VM *name*'s disk files and whether its QEMU runs; None when there
    is no such VM."""
    from .qemu_run import is_running
    from .vm_state import VMInfo, VMNotFound

    try:
        info = VMInfo.load(name)
    except (VMNotFound, OSError, RuntimeError, ValueError):
        return None
    return NodeDisks(
        is_running(info),
        [info.overlay_path],
        info.disk_paths() + info.nvme_paths(),
    )


@dataclass
class Scan:
    """The reservations on the host, as disk_floor.room's *running*."""

    running: list[tuple[Path, int, list[Path]]] = field(default_factory=list)
    # VMs a live owner has reserved.
    live_nodes: set[str] = field(default_factory=set)
    ram: dict[str, tuple[Path, int]] = field(default_factory=dict)


def _probe(fd: int) -> bool:
    """Whether the file's owner holds its lock (is alive)."""
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as e:
        return e.errno in (errno.EAGAIN, errno.EWOULDBLOCK)
    fcntl.flock(fd, fcntl.LOCK_UN)
    return False


def scan(
    directory: Path,
    skip: Path | None = None,
    seen_nodes: Iterable[str] = (),
    nodes_of: Callable[[str], NodeDisks | None] = node_disks,
) -> Scan:
    """Every reservation in *directory* but the file *skip*, and none
    of a machine with a VM in *seen_nodes* (already counted).  Call
    with host_lock held."""
    out = Scan()
    ignored = set(seen_nodes)
    seen = set(ignored)
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return out
    for fname in names:
        if not (fname.startswith(PREFIX) and fname.endswith(".json")):
            continue
        path = directory / fname
        if skip is not None and path == skip:
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            alive = _probe(fd)
            try:
                data = json.loads(os.read(fd, 1 << 20) or b"null")
            except (OSError, ValueError):
                continue
        finally:
            os.close(fd)
        if not isinstance(data, dict) or not isinstance(
            data.get("machines"), list
        ):
            continue
        exists = False
        for raw in data["machines"]:
            m = Machine.of(raw)
            if m is None or ignored & set(m.nodes):
                continue
            disks = {n: nodes_of(n) for n in m.nodes}
            present = [d for d in disks.values() if d is not None]
            exists = exists or bool(present)
            if alive:
                out.live_nodes.update(m.nodes)
                active = {n for n, d in disks.items() if d and d.running}
                for n, claim in m.pending_ram(active).items():
                    out.ram.setdefault(n, claim)
            if seen & set(m.nodes):
                continue
            if not alive and not any(d.running for d in present):
                continue
            seen |= set(m.nodes)
            roots = [p for d in present for p in d.roots]
            datas = [p for d in present for p in d.datas]
            out.running.append((m.root_dir, m.root, roots))
            out.running.append((m.data_dir, m.data, datas))
            if m.snap_dir is not None and m.snap:
                out.running.append(
                    (m.snap_dir, m.snap, snapshot_files(m.snap_dir))
                )
        if not alive and not exists:
            with contextlib.suppress(OSError):
                path.unlink()
    out.running.extend((path, size, []) for path, size in out.ram.values())
    return out


def ram_room(
    directory: Path, requests: dict[str, tuple[Path, int]]
) -> disk_floor.Room | None:
    """Check backing allocations beyond the RAM already reserved for
    these nodes. Call with host_lock held until QEMU records its PID."""
    s = scan(directory)
    new = []
    for name, (path, size) in requests.items():
        old_path, old_size = s.ram.get(name, (path, 0))
        if (disk_floor.device_of(old_path) or old_path) == (
            disk_floor.device_of(path) or path
        ):
            size -= old_size
        if size > 0:
            new.append((path, size))
    if not new:
        return None
    devices = {disk_floor.device_of(path) or path for path, _ in new}
    running = [
        entry
        for entry in s.running
        if (disk_floor.device_of(entry[0]) or entry[0]) in devices
    ]
    return disk_floor.room(disk_floor.floor_of({}), new, running)


_seq_lock = threading.Lock()
_seq = [0]


class Reservation:
    """This process's reservation file, locked while the process lives."""

    def __init__(self, directory: Path, owner: str) -> None:
        from .build_budget import _open_shared, _user

        with _seq_lock:
            _seq[0] += 1
            n = _seq[0]
        self.path = directory / f"{PREFIX}{_user()}-{os.getpid()}-{n}.json"
        self.fd = _open_shared(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        self.owner = owner
        self.user = _user()
        self.started = time.time()
        self.machines: dict[str, Machine] = {}
        self.write()

    def set(self, machines: Iterable[Machine]) -> None:
        """Reserve exactly *machines*.  Call with host_lock held."""
        new = {m.name: m for m in machines}
        if new != self.machines:
            self.machines = new
            self.write()

    def add(self, m: Machine) -> None:
        self.machines[m.name] = m
        self.write()

    def write(self) -> None:
        if self.fd < 0:
            return
        text = json.dumps(
            {
                "owner": self.owner,
                "user": self.user,
                "pid": os.getpid(),
                "started": self.started,
                "machines": [m.as_dict() for m in self.machines.values()],
            }
        ).encode()
        os.ftruncate(self.fd, 0)
        os.pwrite(self.fd, text, 0)

    def release(self) -> None:
        """Let go of the lock; the file stays while its VMs exist."""
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


# This process's own reservation, for create and cluster create: one
# per registry directory, held until the process exits.
_mine: dict[Path, Reservation] = {}


def _own(directory: Path) -> Reservation:
    r = _mine.get(directory)
    if r is None:
        for other in _mine.values():
            other.release()
        _mine.clear()
        r = Reservation(directory, os.environ.get("LTVM_OWNER_ID") or "")
        _mine[directory] = r
    return r


def admit(
    floor: int,
    machine: Machine,
    statvfs: Callable[[str], Any] | None = None,
    directory: Path | None = None,
    nodes_of: Callable[[str], NodeDisks | None] = node_disks,
) -> disk_floor.Room | None:
    """Reserve *machine* when its filesystems keep *floor* free after
    the machine and every reservation on those filesystems have grown.
    The Room, refused or not; None when nothing was checked: a live
    owner already reserved the machine's VMs (a queue's or a cluster's
    child create), or *floor* is 0 (reserved all the same)."""
    d = directory or reserve_dir()
    with host_lock(d):
        s = scan(d, nodes_of=nodes_of)
        if set(machine.nodes) <= s.live_nodes:
            return None
        r = None
        if floor > 0:
            new = machine.new()
            devices = {disk_floor.device_of(path) or path for path, _ in new}
            running = [
                entry
                for entry in s.running
                if (disk_floor.device_of(entry[0]) or entry[0]) in devices
            ]
            r = disk_floor.room(floor, new, running, statvfs=statvfs)
            if not r.ok:
                return r
        try:
            _own(d).add(machine)
        except OSError as e:
            disk_floor._warn(f"cannot reserve disk space in {d}: {e}")
        return r


def forget(name: str) -> None:
    """Release this process's reservation for a finished operation."""
    directory = reserve_dir()
    with host_lock(directory):
        own = _mine.get(directory)
        if own is not None and own.machines.pop(name, None) is not None:
            with contextlib.suppress(OSError):
                own.write()
