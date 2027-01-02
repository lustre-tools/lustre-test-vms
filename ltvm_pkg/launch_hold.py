"""VMs that are being started: admitted, with no QEMU pid recorded yet.

A start checks the host for room under the launch lock
(``_launch_lock``), takes a hold on its VMs there, and starts
QEMU with only the hold, so starts overlap.  Whatever counts running VMs
(``admission._running_vms``) counts a held VM too, at pid 0, holding none
of the memory it will use.

A hold is a flock on ``.<name>.launch.lock`` in the sockets directory.
The kernel drops it with the process that starts the VM, so a start that
fails, a killed ltvm and a host reboot leave nothing to clean up, and a
file nobody has locked means nothing.

The pid is recorded before the hold is dropped.  A reader must therefore
ask ``held`` before it loads the VM: it then sees the hold, the pid or
both, and counts one VM.

A cluster's nodes are started by an ltvm each, over minutes, so their
room is reserved (``reserve``) from the moment there is enough for all
of them until the last one runs.  The reservation is an entry in the
queue registry (queue_share) with what each node needs, since a node
being created has no VM record yet.  A node counts as long as it is
reserved, holds or runs, once.
"""

from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Iterable, Iterator
from contextlib import (
    AbstractContextManager,
    ExitStack,
    contextmanager,
    suppress,
)
from pathlib import Path
from typing import Any

from . import lockfiles, queue_share, vm_state
from .priv import ensure_dir, ensure_lock_file
from .vm_state import VMInfo

# How long another process may look at a lock file (held) and so keep it
# from being taken.
_LOOK_S = 1.0

RESERVE_PREFIX = "r-"


class Starting(RuntimeError):
    """Another ltvm is starting the VM."""


@contextmanager
def _launch_lock() -> Iterator[None]:
    """Serialise the check for room with the count of what it lets
    through.

    Two launches that each find room in the same free memory would
    otherwise both start and overcommit the host, and memory freed by a
    stopping VM wakes every waiting ``--wait`` at once.  Held until the
    new VMs are (``hold``), with the CPUs they take recorded, or
    their pids are.

    Two files, for an older ltvm in the same VM directory.  It starts
    its QEMU under ``.launch.lock`` alone and knows no holds, so every
    start shares that one (_older_kept_out) until its pids are recorded.
    """
    with _older_kept_out(), _flock(".admit.lock", fcntl.LOCK_EX):
        yield


def _older_kept_out() -> AbstractContextManager[None]:
    return _flock(".launch.lock", fcntl.LOCK_SH)


@contextmanager
def _flock(name: str, mode: int) -> Iterator[None]:
    path = vm_state.VM_DIR / name
    ensure_dir(path.parent)
    with lockfiles.lock_file(path, mode):
        yield


def _path(name: str) -> Path:
    return vm_state.SOCKETS / f".{name}.launch.lock"


def held(name: str, *, unknown: bool = False) -> bool:
    """Whether a live process is starting VM *name*.  *unknown* is the
    answer when this user may not look."""
    return lockfiles.is_locked(_path(name), unknown=unknown)


def _try(path: Path) -> int | None:
    """Lock *path*: its descriptor, or None when another has it."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Its last holder may have unlinked it since the open.
        if os.path.samestat(os.fstat(fd), os.stat(path)):
            return fd
    except BlockingIOError:
        pass
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return None


def _take(name: str) -> int:
    path = _path(name)
    deadline = time.monotonic() + _LOOK_S
    while True:
        ensure_lock_file(path)
        late = time.monotonic() > deadline
        try:
            if (fd := _try(path)) is not None:
                return fd
        except FileNotFoundError:
            if late:
                raise
        if late:
            raise Starting(f"VM '{name}' is already being started")
        time.sleep(0.01)


@contextmanager
def _hold(name: str) -> Iterator[None]:
    fd = _take(name)
    try:
        yield
    finally:
        # Left behind where only root may unlink it, which is harmless.
        with suppress(OSError):
            _path(name).unlink()
        # A child forked by another thread may have a copy of fd until
        # it execs, so closing it would not be enough.
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@contextmanager
def hold(names: Iterable[str]) -> Iterator[None]:
    """Count VMs *names* as running until the block ends.  Taken under
    the launch lock, so two starts never hold the same VM."""
    with ExitStack() as stack:
        for name in names:
            stack.enter_context(_hold(name))
        yield


# What admission counts of a VM that has no record yet, or another's.
_COUNTED = (
    "name",
    "mem",
    "vcpus",
    "owner_id",
    "kernel_args",
    "page_reporting",
    "guest_reclaim",
    "init_on_free",
)


def counted(vm: VMInfo) -> dict[str, Any]:
    """What admission needs to know of *vm*, for of_counted."""
    return {
        **{k: getattr(vm, k) for k in _COUNTED},
        "unmerged": vm.unmerged_ram,
        "resumes": vm.resumes,
    }


def of_counted(d: Any) -> VMInfo | None:
    """The VM that ``counted`` described, or None for something else.
    Another user wrote it, so nothing in it is taken as it is."""

    def flag(key: str) -> bool | None:
        return None if d[key] is None else bool(d[key])

    try:
        return VMInfo(
            name=str(d["name"]),
            ip="",
            mem=min(max(0, int(d["mem"])), 1 << 30),
            vcpus=min(max(0, int(d["vcpus"])), 1 << 16),
            owner_id=None if d["owner_id"] is None else str(d["owner_id"]),
            kernel_args=str(d["kernel_args"] or ""),
            page_reporting=flag("page_reporting"),
            guest_reclaim=flag("guest_reclaim"),
            # An ltvm from before the option does not write it.
            init_on_free=flag("init_on_free") if "init_on_free" in d else None,
            no_ksm=bool(d["unmerged"]),
            resumes=bool(d.get("resumes")),
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


@contextmanager
def reserve(vms: Iterable[VMInfo], *, single: bool = False) -> Iterator[None]:
    """Count *vms* as running until the block ends.  Taken under the
    launch lock, once there is room for all of them.  They are the nodes of
    a cluster unless *single*."""
    held = queue_share.hold(
        RESERVE_PREFIX,
        {
            "owner": "",
            "dir": str(vm_state.SOCKETS),
            "vms": [counted(vm) for vm in vms],
            "single": single,
        },
    )
    try:
        yield
    finally:
        if held is not None:
            held.close()


def reserved(*, nodes: bool = False) -> list[VMInfo]:
    """The VMs of this VM directory whose room is reserved, or, with
    *nodes*, those of them that are a cluster's."""
    out = []
    for e in queue_share.entries(queue_share.registry_dir(), RESERVE_PREFIX):
        vms = e.data.get("vms")
        if e.data.get("dir") != str(vm_state.SOCKETS) or not isinstance(
            vms, list
        ):
            continue
        if nodes and e.data.get("single"):
            continue
        out += [vm for d in vms if (vm := of_counted(d)) is not None]
    return out
