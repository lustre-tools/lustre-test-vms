"""VMs that are being started: admitted, with no QEMU pid recorded yet.

A start checks the host for room under the launch lock
(``qemu_run._launch_lock``), takes a hold on its VMs there, and starts
QEMU with only the hold, so starts overlap.  Whatever counts running VMs
(``qemu_run._running_vms``) counts a held VM too, at pid 0, holding none
of the memory it will use.

A hold is a flock on ``.<name>.launch.lock`` in the sockets directory.
The kernel drops it with the process that starts the VM, so a start that
fails, a killed ltvm and a host reboot leave nothing to clean up, and a
file nobody has locked means nothing.

The pid is recorded before the hold is dropped.  A reader must therefore
ask ``held`` before it loads the VM: it then sees the hold, the pid or
both, and counts one VM.
"""

from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from . import vm_state
from .priv import ensure_lock_file

# How long another process may look at a lock file (held) and so keep it
# from being taken.
_LOOK_S = 1.0


class Starting(RuntimeError):
    """Another ltvm is starting the VM."""


def _path(name: str) -> Path:
    return vm_state.SOCKETS / f".{name}.launch.lock"


def held(name: str) -> bool:
    """Whether a live process is starting VM *name*."""
    try:
        fd = os.open(_path(name), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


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
