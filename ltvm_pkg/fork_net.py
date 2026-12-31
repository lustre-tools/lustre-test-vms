"""A private Ethernet segment for the QEMU stream backends of one cluster,
or of a single VM that needs what comes with it.

The segment is a socket in a directory of its own and a shmrdmad that
switches frames between the nodes connected to it
(``shmrdma/daemon/forknet.c``) and, when they share their RAM with it,
serves their shmrdma and shmnet devices too.  It ends with its last node.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import os
import shutil
import socket
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from . import shmrdma
from .priv import ensure_lock_file
from .vm_state import SOCKETS, VMInfo, nic_ip6

# The socket's name, which outlives the segment in each node's record, says
# what its frames start with.
_PLAIN = "s"
_VNET_HDR = "v"
_VNET_HDR_SIZE = 12
# Extra NICs share a subnet of their own, one address per node and NIC.
_NIC_NET = "10.79.0"
_NODE_NICS = 8


def nic_addresses(ip: str, nics: int) -> tuple[list[str], list[str]]:
    """The IPv4 and IPv6 addresses of the extra NICs of the node at *ip*,
    a single VM's when below 100.  Every fork uses the same ones, each on
    its own daemon's switch."""
    node = max(0, int(ip.rsplit(".", 1)[1]) - 100)
    first = 1 + node * _NODE_NICS
    if nics > _NODE_NICS or first + nics > 255:
        raise ValueError(f"no addresses for {nics} extra NICs of {ip}")
    v4 = [f"{_NIC_NET}.{first + i}" for i in range(nics)]
    return v4, [nic_ip6(address) for address in v4]


def has_vnet_hdr(path: str | Path) -> bool:
    """Whether each frame on the network at *path* starts with a struct
    virtio_net_hdr_v1."""
    return Path(path).name == _VNET_HDR


@functools.cache
def problem() -> str | None:
    """Why this host cannot run a network, or None."""
    try:
        shmrdma.build_daemon("forknet")
    except (RuntimeError, OSError) as e:
        return str(e).splitlines()[0].rstrip(":")
    return None


def _connect(path: Path) -> socket.socket | None:
    probe = socket.socket(socket.AF_UNIX)
    try:
        probe.settimeout(0.1)
        probe.connect(str(path))
    except (FileNotFoundError, ConnectionRefusedError, TimeoutError):
        probe.close()
        return None
    return probe


def _answers(path: Path) -> bool:
    probe = _connect(path)
    if probe is None:
        return False
    probe.close()
    return True


def _wait_ended(directory: Path) -> None:
    """Wait until a network that no longer answers has cleaned up."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except FileNotFoundError:
        return
    try:
        # An older ltvm's may take 5 s to stop its shmrdmad, after a Python
        # has started.
        deadline = time.monotonic() + 15
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        "the old fork network did not end"
                    ) from None
            time.sleep(0.05)
    finally:
        os.close(fd)


@contextlib.contextmanager
def rejoin(path: Path, *, shared: bool = False) -> Iterator[Path]:
    """The network at *path*, made again if it ended with its last node."""
    with contextlib.ExitStack() as stack:
        # One at a time: another node's start may be making it again.
        with _rejoin_lock():
            held = _connect(path)
            if held is not None:
                # The connection keeps the network until the node has its own.
                stack.enter_context(held)
            else:
                _wait_ended(path.parent)
                path.unlink(missing_ok=True)
                path.parent.mkdir(mode=0o700, exist_ok=True)
                stack.enter_context(_serve(path, shared))
        yield path


@contextlib.contextmanager
def _rejoin_lock() -> Iterator[None]:
    path = SOCKETS / ".fork-net.lock"
    ensure_lock_file(path)
    with open(path) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def network(*, shared: bool = False, vnet_hdr: bool = False) -> Iterator[Path]:
    """A new network, whose shmrdmad also serves the devices of *shared*
    RAM guests.  *vnet_hdr*: see has_vnet_hdr()."""
    directory = Path(tempfile.mkdtemp(prefix=".fn-", dir=SOCKETS))
    path = directory / (_VNET_HDR if vnet_hdr else _PLAIN)
    with _serve(path, shared):
        yield path


@contextlib.contextmanager
def own(vm: VMInfo, fds: list[int]) -> Iterator[None]:
    """A network for *vm* alone, a single VM that needs only its shmrdmad.
    Nothing will connect to it, so *fds* gets the lease that keeps it up,
    for *vm*'s QEMU to inherit: it ends when that QEMU does."""
    directory = vm.fork_lan.parent
    # The one of the QEMU before, or what a host crash left of it.
    _wait_ended(directory)
    with contextlib.suppress(FileNotFoundError):
        shutil.rmtree(directory)
    directory.mkdir(mode=0o700)
    with _serve(vm.fork_lan, shared=True) as lease:
        fds.append(os.dup(lease))
        yield


@contextlib.contextmanager
def _serve(path: Path, shared: bool) -> Iterator[int]:
    read_fd, lease = os.pipe()
    try:
        header = _VNET_HDR_SIZE if has_vnet_hdr(path) else 0
        up = shmrdma.start(
            shmrdma.fork_daemon(path),
            lambda: _answers(path),
            shared=shared,
            args=["-f", str(path), "-l", str(read_fd), "-o", str(header)],
            part="forknet",
            pass_fds=(read_fd,),
        )
        if not up:
            raise RuntimeError("could not start the fork network")
    except BaseException:
        # start() kills its waiting process; the other ends with the lease.
        os.close(lease)
        shutil.rmtree(path.parent, ignore_errors=True)
        raise
    finally:
        os.close(read_fd)
    try:
        yield lease
    finally:
        # The network stays while either the launcher or at least one QEMU
        # has a connection, including when the queue stops for --resume.
        os.close(lease)


if __name__ == "__main__":
    # The network of an older ltvm, which had a shmrdmad of its own beside
    # it, becomes this process at its end and passes on its directory's lock
    # (_wait_ended).
    ended = Path(sys.argv[1])
    shmrdma.stop_dir(ended, os.geteuid())
    shutil.rmtree(ended)
