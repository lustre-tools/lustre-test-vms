"""A private Ethernet segment for the QEMU stream backends of one cluster."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from . import shmrdma
from .priv import ensure_lock_file
from .vm_state import SOCKETS, nic_ip6

_MAX_FRAME = 1 << 17
_MAX_BACKLOG = 1 << 20
_LINGER = 0.5
# Extra NICs share a subnet of their own, one address per node and NIC.
_NIC_NET = "10.79.0"
_NODE_NICS = 8


def nic_addresses(ip: str, nics: int) -> tuple[list[str], list[str]]:
    """The IPv4 and IPv6 addresses of the extra NICs of the node at *ip*.
    Every cluster uses the same ones, each on its own daemon's switch."""
    node = int(ip.rsplit(".", 1)[1]) - 100
    first = 1 + node * _NODE_NICS
    if nics > _NODE_NICS or first + nics > 255:
        raise ValueError(f"no addresses for {nics} extra NICs of {ip}")
    v4 = [f"{_NIC_NET}.{first + i}" for i in range(nics)]
    return v4, [nic_ip6(address) for address in v4]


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
    """Wait until a helper that no longer answers has cleaned up."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except FileNotFoundError:
        return
    try:
        deadline = time.monotonic() + 5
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
                # The connection keeps the helper until the node has its own.
                stack.enter_context(held)
            else:
                _wait_ended(path.parent)
                path.unlink(missing_ok=True)
                path.parent.mkdir(mode=0o700, exist_ok=True)
                stack.enter_context(_serve(path))
            if shared:
                shmrdma.ensure_daemon(shmrdma.fork_daemon(path))
        yield path


@contextlib.contextmanager
def _rejoin_lock() -> Iterator[None]:
    path = SOCKETS / ".fork-net.lock"
    ensure_lock_file(path)
    with open(path) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def network(*, shared: bool = False) -> Iterator[Path]:
    """A new network, with a shmrdmad of its own for *shared* RAM guests."""
    path = Path(tempfile.mkdtemp(prefix=".fn-", dir=SOCKETS)) / "s"
    with _serve(path):
        if shared:
            shmrdma.ensure_daemon(shmrdma.fork_daemon(path))
        yield path


@contextlib.contextmanager
def _serve(path: Path) -> Iterator[None]:
    directory = path.parent
    read_fd, lease = os.pipe()
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", __name__, str(path), str(read_fd)],
            cwd=Path(__file__).resolve().parent.parent,
            start_new_session=True,
            pass_fds=(read_fd,),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except BaseException:
        os.close(lease)
        directory.rmdir()
        raise
    finally:
        os.close(read_fd)
    try:
        deadline = time.monotonic() + 5
        while True:
            if _answers(path):
                break
            if process.poll() is not None or time.monotonic() >= deadline:
                if process.poll() is not None:
                    path.unlink(missing_ok=True)
                    directory.rmdir()
                raise RuntimeError("could not start the fork network")
            time.sleep(0.05)
        yield
    finally:
        # The helper stays while either the launcher or at least one QEMU
        # has a connection, including when the queue stops for --resume.
        os.close(lease)
        process.poll()


async def serve(path: Path, lease: int) -> None:
    peers: set[asyncio.StreamWriter] = set()
    ended = asyncio.Event()
    leased = True

    def end_if_unused() -> None:
        if not peers and not leased:
            ended.set()

    def end_lease() -> None:
        nonlocal leased
        loop.remove_reader(lease)
        os.close(lease)
        leased = False
        # A node that has just connected may still wait to be accepted.
        loop.call_later(_LINGER, end_if_unused)

    async def forward(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peers.add(writer)
        try:
            while True:
                header = await reader.readexactly(4)
                size = int.from_bytes(header, "big")
                if not 0 < size <= _MAX_FRAME:
                    return
                packet = header + await reader.readexactly(size)
                for peer in peers:
                    if peer is not writer and (
                        peer.transport.get_write_buffer_size() < _MAX_BACKLOG
                    ):
                        peer.write(packet)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            peers.discard(writer)
            writer.close()
            loop.call_later(_LINGER, end_if_unused)

    loop = asyncio.get_running_loop()
    server = await asyncio.start_unix_server(forward, path=str(path))
    loop.add_reader(lease, end_lease)
    async with server:
        await ended.wait()


if __name__ == "__main__":
    sock = Path(sys.argv[1])
    # Held until this process ends, see _wait_ended().
    fcntl.flock(os.open(sock.parent, os.O_RDONLY), fcntl.LOCK_EX)
    try:
        asyncio.run(serve(sock, int(sys.argv[2])))
    finally:
        sock.unlink(missing_ok=True)
        shmrdma.stop_dir(sock.parent, os.geteuid())
        shutil.rmtree(sock.parent)
