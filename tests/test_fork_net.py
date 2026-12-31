"""The network of a cluster fork: forknet, the switch, and its life."""

from __future__ import annotations

import mmap
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from ltvm_pkg import fork_net, shmrdma

_problem = fork_net.problem

ALL = b"\xff" * 6
MULTICAST = bytes.fromhex("333300000001")
# QEMU's NET_BUFSIZE, which forknet's MAX_FRAME has to be
MAX_FRAME = 4096 + 65536


def mac(n: int) -> bytes:
    return bytes([2, 0, 0, 0, 0, n])


A, B, C, NOBODY = mac(1), mac(2), mac(3), mac(99)


@pytest.fixture(scope="module")
def cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile forknet once for all of these tests."""
    if not shmrdma._compiler():
        pytest.skip("needs a C compiler")
    made = tmp_path_factory.mktemp("forknet-cache")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("XDG_CACHE_HOME", str(made))
        assert _problem.__wrapped__() is None  # compiles it
    return made


@pytest.fixture
def sockets(cache: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The socket directory, its path short enough for macOS."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    with tempfile.TemporaryDirectory(prefix="ltvm-", dir="/tmp") as d:
        monkeypatch.setattr(fork_net, "SOCKETS", Path(d))
        yield Path(d)


def until(done: Callable[[], object], seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while not done():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


class Node:
    """What a node's QEMU does with its end."""

    def __init__(self, lan: Path) -> None:
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(str(lan))
        self.sock.settimeout(10)
        self.data = b""

    def send(self, dst: bytes, src: bytes, body: bytes = b"") -> bytes:
        frame = dst + src + b"\x08\x00" + body
        self.sock.sendall(len(frame).to_bytes(4, "big") + frame)
        return frame

    def _read(self, n: int) -> bytes:
        while len(self.data) < n:
            more = self.sock.recv(1 << 18)
            if not more:
                raise EOFError
            self.data += more
        got, self.data = self.data[:n], self.data[n:]
        return got

    def recv(self) -> bytes:
        return self._read(int.from_bytes(self._read(4), "big"))


@pytest.fixture
def join(sockets: Path) -> Iterator[Callable[[Path, int], list[Node]]]:
    made: list[Node] = []

    def _join(lan: Path, count: int) -> list[Node]:
        nodes = [Node(lan) for _ in range(count)]
        made.extend(nodes)
        # The last to connect is accepted last: once it is heard, all are.
        hello = nodes[-1].send(ALL, NOBODY, b"hello")
        assert [n.recv() for n in nodes[:-1]] == [hello] * (count - 1)
        return nodes

    yield _join
    for node in made:
        node.sock.close()


def test_a_frame_goes_only_to_the_port_that_has_the_address(join):
    with fork_net.network() as lan:
        a, b, c = join(lan, 3)
        # No port has sent from B yet, so all others get it.
        to_b = a.send(B, A)
        assert b.recv() == c.recv() == to_b
        to_a = b.send(A, B)
        assert a.recv() == to_a
        to_b = a.send(B, A, b"again")
        assert b.recv() == to_b
        # Neither reached c: the next it gets is this.
        assert b.send(ALL, B) == c.recv()


@pytest.mark.parametrize("dst", [ALL, MULTICAST, mac(98)])
def test_a_frame_for_no_one_port_goes_to_all_others(join, dst):
    with fork_net.network() as lan:
        a, b, c = join(lan, 3)
        for node, src in ((a, A), (b, B), (c, C)):
            node.send(src, src)  # known, and not sent back to it
        frame = a.send(dst, A, b"x" * 100)
        assert b.recv() == c.recv() == frame
        # a does not get its own.
        assert b.send(A, B) == a.recv()


def test_an_address_moves_to_the_port_that_sends_from_it(join):
    with fork_net.network() as lan:
        a, b, c = join(lan, 3)
        a.send(ALL, A)
        b.recv(), c.recv()
        b.send(ALL, A)
        a.recv(), c.recv()
        frame = c.send(A, C, b"moved")
        assert b.recv() == frame
        assert b.send(ALL, B) == a.recv()


def test_a_group_address_is_no_ports_own(join):
    with fork_net.network() as lan:
        a, b, c = join(lan, 3)
        a.send(ALL, A)
        a.send(ALL, MULTICAST)
        for node in (b, c):
            node.recv(), node.recv()
        # a still has its own, and frames to the group go to all.
        assert b.send(A, B) == a.recv()
        assert b.send(MULTICAST, B) == a.recv() == c.recv()


def test_an_address_goes_with_its_port(join):
    with fork_net.network() as lan:
        a, b, c = join(lan, 3)
        b.send(ALL, B)
        a.recv(), c.recv()
        b.sock.close()
        c.sock.settimeout(0.05)

        def reaches_c() -> bool:
            a.send(B, A)
            try:
                return c.recv()[:6] == B
            except TimeoutError:
                return False

        assert until(reaches_c)


def test_frames_keep_their_edges(join):
    """However many come in one read, and wherever it ends."""
    with fork_net.network() as lan:
        a, b = join(lan, 2)
        frames = [B + A + bytes([n]) * (n * 37) for n in range(1, 200)]
        data = b"".join(len(f).to_bytes(4, "big") + f for f in frames)
        for at in range(3000):
            a.sock.sendall(data[at : at + 1])
        a.sock.sendall(data[3000:])
        assert [b.recv() for _ in frames] == frames


def test_a_port_that_stops_reading_loses_whole_frames_alone(join):
    count, size = 400, 60000
    with fork_net.network() as lan:
        a, stopped, c = join(lan, 3)
        for n in range(count):
            frame = a.send(ALL, A, n.to_bytes(4, "big") * (size // 4))
            assert c.recv() == frame
        stopped.sock.settimeout(1)
        got = []
        with pytest.raises(TimeoutError):
            while True:
                frame = stopped.recv()
                n = frame[14:18]
                assert frame[14:] == n * (size // 4)
                got.append(int.from_bytes(n, "big"))
        assert not stopped.data
        assert got == list(range(len(got)))
        assert 0 < len(got) < count
        # It is a port like any other again.
        assert a.send(ALL, A, b"after") == stopped.recv() == c.recv()


@pytest.mark.parametrize("length", [0, MAX_FRAME + 1, 0xFFFFFFFF])
def test_a_bad_length_closes_only_its_port(join, length):
    with fork_net.network() as lan:
        a, b, bad = join(lan, 3)
        bad.sock.sendall(length.to_bytes(4, "big"))
        with pytest.raises((EOFError, ConnectionError)):
            bad.recv()
        assert a.send(ALL, A) == b.recv()


def test_the_longest_frame_qemu_takes_passes(join):
    with fork_net.network() as lan:
        a, b = join(lan, 2)
        frame = a.send(ALL, A, os.urandom(MAX_FRAME - 14))
        assert len(frame) == MAX_FRAME
        assert b.recv() == frame


def test_a_frame_too_short_for_its_addresses_is_dropped(join):
    with fork_net.network() as lan:
        a, b = join(lan, 2)
        a.sock.sendall((13).to_bytes(4, "big") + bytes(13))
        assert a.send(ALL, A) == b.recv()


def test_the_addresses_are_behind_a_vnet_header(join):
    def send(node: Node, dst: bytes, src: bytes) -> bytes:
        # A header that would be a frame to C, from a group address.
        header = C + MULTICAST
        node.send(C, MULTICAST)  # nothing behind it: dropped
        frame = header + dst + src + b"\x08\x00"
        node.sock.sendall(len(frame).to_bytes(4, "big") + frame)
        return frame

    with fork_net.network(vnet_hdr=True) as lan:
        assert fork_net.has_vnet_hdr(lan)
        assert fork_net.has_vnet_hdr(str(lan))
        nodes = [Node(lan) for _ in range(3)]
        a, b, c = nodes
        hello = send(c, ALL, C)
        assert a.recv() == b.recv() == hello
        assert send(a, C, A) == c.recv()
        assert send(c, A, C) == a.recv()
        # b got neither.
        assert send(a, ALL, A) == b.recv()
        for node in nodes:
            node.sock.close()


def test_a_network_made_again_has_the_headers_it_had(sockets):
    assert not fork_net.has_vnet_hdr(sockets / ".fn-x" / "s")
    with fork_net.network(vnet_hdr=True) as lan:
        pass
    assert until(lambda: not lan.parent.exists())
    with fork_net.rejoin(lan) as again:
        assert fork_net.has_vnet_hdr(again)
        a, b = Node(lan), Node(lan)
        time.sleep(0.2)
        frame = bytes(12) + ALL + A + b"\x08\x00"
        a.sock.sendall(len(frame).to_bytes(4, "big") + frame)
        assert b.recv() == frame
        a.sock.close()
        b.sock.close()


def test_a_network_lasts_as_long_as_its_nodes(join):
    with fork_net.network() as lan:
        a, b = join(lan, 2)
    # Its launcher is gone, for longer than an unused network stays.
    time.sleep(0.8)
    assert a.send(ALL, A) == b.recv()
    a.sock.close()
    time.sleep(0.8)
    assert lan.exists()
    b.sock.close()
    assert until(lambda: not lan.parent.exists())


def children(pid: int) -> list[int]:
    out = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True
    ).stdout
    pairs = [line.split() for line in out.splitlines()]
    return [int(child) for child, parent in pairs if int(parent) == pid]


@pytest.mark.parametrize("left", [None, "shmrdmad.log"])
def test_a_network_that_is_killed_still_cleans_up(
    sockets, join, monkeypatch, left
):
    started = []
    popen = subprocess.Popen

    class Popen(popen):  # type: ignore[misc,valid-type]
        def __init__(self, argv, **kw):
            super().__init__(argv, **kw)
            # Not the compiler, when this is the first test to need forknet.
            if Path(argv[0]).name.startswith("forknet"):
                started.append(self.pid)

    monkeypatch.setattr(subprocess, "Popen", Popen)
    with fork_net.network() as lan:
        monkeypatch.setattr(subprocess, "Popen", popen)
        a, _b = join(lan, 2)
        if left:
            (lan.parent / left).touch()
        (pid,) = started
        # It outlives a Ctrl-C at the launcher's terminal.
        assert os.getsid(pid) == pid != os.getsid(0)
        (switch,) = children(pid)
        os.kill(switch, signal.SIGKILL)
        with pytest.raises((EOFError, ConnectionError)):
            a.recv()
        assert until(lambda: not lan.parent.exists())
        # A node that starts now makes it again.
        with fork_net.rejoin(lan):
            c, d = join(lan, 2)
            assert c.send(ALL, C) == d.recv()


class Guest:
    """A virtio-net NIC on the shmnet segment: the vhost-user messages
    QEMU sends for it, and what its driver does in the guest's RAM."""

    RAM = 1 << 20
    BUF = 2048
    SLOTS = 8
    HDR = bytes(12)

    def __init__(self, path: Path) -> None:
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(str(path))
        fd = os.memfd_create("ram")
        os.ftruncate(fd, self.RAM)
        self.ram = mmap.mmap(fd, self.RAM)
        self._ask(2, struct.pack("<Q", 1 << 32 | 1 << 15))  # as Linux's does
        self._ask(5, struct.pack("<II4Q", 1, 0, 0, self.RAM, 0, 0), fd)
        os.close(fd)
        # All that arrives in RX buffers, which each hold one frame.
        for slot in range(self.SLOTS):
            self._offer(0, slot, 2, self.BUF)
        self.kicks = [self._ring(queue) for queue in (0, 1)]
        self.seen = self.sent = 0
        # The one with an answer: all before it has been done.
        self._ask(1, b"")
        assert len(self.sock.recv(20, socket.MSG_WAITALL)) == 20

    def _ask(self, request: int, payload: bytes, *fds: int) -> None:
        head = struct.pack("<III", request, 1, len(payload))
        socket.send_fds(self.sock, [head], list(fds))
        self.sock.sendall(payload)

    def _ring(self, queue: int) -> int:
        at = queue << 12
        kick = os.eventfd(0)
        self._ask(8, struct.pack("<II", queue, self.SLOTS))
        self._ask(
            9, struct.pack("<II4Q", queue, 0, at, at + 2048, at + 1024, 0)
        )
        self._ask(12, struct.pack("<Q", queue), kick)
        return kick

    def _buffer(self, queue: int, slot: int) -> int:
        return (1 + queue) * 0x10000 + slot * self.BUF

    def _offer(self, queue: int, slot: int, flags: int, size: int) -> None:
        at = queue << 12
        where = self._buffer(queue, slot)
        struct.pack_into(
            "<QIHH", self.ram, at + 16 * slot, where, size, flags, 0
        )
        struct.pack_into("<H", self.ram, at + 1024 + 4 + 2 * slot, slot)
        struct.pack_into("<H", self.ram, at + 1024 + 2, slot + 1)

    def send(self, dst: bytes, src: bytes, body: bytes = b"") -> bytes:
        frame = dst + src + b"\x08\x00" + body
        data = self.HDR + frame
        where = self._buffer(1, self.sent)
        self.ram[where : where + len(data)] = data
        self._offer(1, self.sent, 0, len(data))
        self.sent += 1
        os.eventfd_write(self.kicks[1], 1)
        return frame

    def received(self) -> int:
        return struct.unpack_from("<H", self.ram, 2048 + 2)[0]

    def recv(self) -> bytes:
        assert until(lambda: self.received() > self.seen)
        slot, size = struct.unpack_from(
            "<II", self.ram, 2048 + 4 + 8 * self.seen
        )
        self.seen += 1
        where = self._buffer(0, slot)
        return self.ram[where + len(self.HDR) : where + size]

    def close(self) -> None:
        self.sock.close()
        for kick in self.kicks:
            os.close(kick)


def server_of(sock: socket.socket) -> int:
    """The process that listens where *sock* is connected."""
    cred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    return struct.unpack("3i", cred)[0]


@pytest.mark.skipif(
    not hasattr(os, "eventfd") or not hasattr(os, "memfd_create"),
    reason="its guests have a memfd and eventfds",
)
def test_one_process_serves_guests_with_shared_ram(join):
    with fork_net.network(shared=True) as lan:
        d = shmrdma.fork_daemon(lan)
        a, b = join(lan, 2)
        x, y, z = (Guest(d.net_socket) for _ in range(3))
        # The nodes' private segment, and shmnet's.
        assert a.send(ALL, A) == b.recv()
        assert x.send(ALL, A) == y.recv() == z.recv()
        # B is a stream port's on one, and nobody's on the other.
        assert b.send(A, B) == a.recv()
        assert x.send(B, A) == y.recv() == z.recv()
        assert y.send(A, B) == x.recv()
        assert x.send(B, A, b"known") == y.recv()
        assert z.received() == z.seen
        assert a.send(B, A, b"streamed") == b.recv()
        # An address in use on shmnet stays; one of a node's may move.
        z.send(ALL, B)
        assert x.send(B, A, b"held") == y.recv()
        a.send(ALL, B)
        assert b.recv()[6:12] == B
        with socket.socket(socket.AF_UNIX) as rdma:
            rdma.connect(str(d.rdma_socket))
            servers = {server_of(s) for s in (a.sock, x.sock, rdma)}
        assert servers == set(children(d.pid()))
        assert len(servers) == 1
        for guest in (x, y, z):
            guest.close()
    # Its launcher has gone; the nodes' own ports are what it lasts for.
    time.sleep(0.8)
    assert b.send(ALL, B) == a.recv()
    assert d.rdma_socket.exists() and d.net_socket.exists()
    a.sock.close()
    b.sock.close()
    assert until(lambda: not lan.parent.exists())
    assert not d.pid()


def test_a_network_with_shared_ram_that_is_killed_cleans_up(sockets, join):
    with fork_net.network(shared=True) as lan:
        d = shmrdma.fork_daemon(lan)
        a, _b = join(lan, 2)
        assert until((lan.parent / "net.sock.stats").exists)
        killed = d.identity()
        (server,) = children(d.pid())
        os.kill(server, signal.SIGKILL)
        with pytest.raises((EOFError, ConnectionError)):
            a.recv()
        assert until(lambda: not lan.parent.exists())
        # Made again, it has all it had.
        with fork_net.rejoin(lan, shared=True):
            assert d.rdma_socket.is_socket() and d.net_socket.is_socket()
            assert killed != d.identity() != ""


@pytest.mark.parametrize("shared", [False, True])
def test_a_network_whose_waiting_process_is_killed_cleans_up(
    sockets, join, shared
):
    with fork_net.network(shared=shared) as lan:
        a, b = join(lan, 2)
        os.kill(shmrdma.fork_daemon(lan).pid(), signal.SIGKILL)
    time.sleep(0.8)
    assert a.send(ALL, A) == b.recv()
    a.sock.close()
    b.sock.close()
    assert until(lambda: not lan.parent.exists())


def test_what_an_older_ltvm_left_beside_its_network_goes(sockets):
    """Its network ran this at its end, for the shmrdmad it had started
    in the same directory."""
    directory = sockets / ".fn-old"
    directory.mkdir(mode=0o700)
    d = shmrdma.ensure_daemon(shmrdma.fork_daemon(directory / "s"))
    pid = d.pid()
    assert pid
    subprocess.run(
        [sys.executable, "-m", "ltvm_pkg.fork_net", str(directory)],
        cwd=shmrdma.SRC_DIR.parent,
        check=True,
    )
    assert not directory.exists()
    assert not shmrdma._proc_info(pid)[2]


def test_no_network_without_a_compiler(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(shmrdma, "_compiler", lambda: None)
    monkeypatch.setattr(fork_net, "SOCKETS", tmp_path)
    _problem.cache_clear()
    try:
        assert _problem() == (
            "forknet is built on the host and needs a C compiler: install gcc"
        )
    finally:
        _problem.cache_clear()
    with (
        pytest.raises(RuntimeError, match="install gcc"),
        fork_net.network(),
    ):
        pass
    assert not list(tmp_path.glob(".fn-*"))


@pytest.mark.parametrize("source", ["forknet.c", "shmrdmad.c"])
def test_builds_clean(source):
    cc = shmrdma._compiler()
    if not cc:
        pytest.skip("needs a C compiler")
    r = subprocess.run(
        [*cc, "-Wall", "-Wextra", *shmrdma.DAEMON_CFLAGS]
        + ["-fsyntax-only", source],
        cwd=shmrdma.SRC_DIR / "daemon",
        capture_output=True,
        text=True,
    )
    assert (r.returncode, r.stderr) == (0, "")
