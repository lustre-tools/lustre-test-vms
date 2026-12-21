"""Compile and exercise the WHPX Ethernet helpers without a bridge or sudo."""

import hmac
import os
import select
import shutil
import socket
import struct
import subprocess
import tempfile
from contextlib import ExitStack, suppress
from pathlib import Path

import pytest

from ltvm_pkg import whpx, whpx_qmp


def _connect(port, receive_buffer=None):
    conn = socket.socket()
    try:
        conn.settimeout(5)
        if receive_buffer is not None:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer)
        conn.connect(("127.0.0.1", port))
    except OSError:
        conn.close()
        raise
    return conn


def _frame(dst, src, size=60):
    body = dst + src + b"\x08\x00" + bytes(size - 14)
    return struct.pack("!I", len(body)) + body


def _receive_frame(conn, expected):
    received = bytearray()
    while len(received) < len(expected):
        chunk = conn.recv(len(expected) - len(received))
        assert chunk
        received.extend(chunk)
    assert received == expected


@pytest.fixture
def switch_port(tmp_path):
    windows_dir = os.environ.get("LTVM_TEST_WHPX_WINDOWS_DIR")
    if not windows_dir:
        pytest.skip("set LTVM_TEST_WHPX_WINDOWS_DIR to a Windows scratch path")
    compiler = Path(
        "/mnt/c/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    )
    with tempfile.TemporaryDirectory(dir=windows_dir) as temp:
        scratch = Path(temp)
        exe = f"ltvm-test-switch-{scratch.name}.exe"
        shutil.copy(whpx.SOURCES / "ltvm-vswitch.cs", scratch / "switch.cs")
        subprocess.run(
            [
                str(compiler),
                "/nologo",
                "/optimize+",
                f"/out:{exe}",
                "switch.cs",
            ],
            cwd=scratch,
            check=True,
            capture_output=True,
        )
        key = tmp_path / "uplink.key"
        key.write_bytes(b"k" * 32)
        args = [
            str(scratch / exe),
            "0",
            whpx.win_path(scratch / "guest" / "s"),
            whpx_qmp.wsl_unc_path(key),
            "0123456789abcdef",
        ]
        with subprocess.Popen(
            args,
            cwd=scratch,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as switch:
            try:
                assert select.select([switch.stdout], [], [], 5)[0]
                line = switch.stdout.readline().strip()
                assert line.startswith("listening on 127.0.0.1:"), line
                port = int(line.rsplit(":", 1)[1])
                yield port, scratch / exe
            finally:
                if switch.poll() is None:
                    subprocess.run(
                        ["taskkill.exe", "/F", "/IM", exe],
                        capture_output=True,
                        timeout=5,
                        check=True,
                    )
                switch.wait(timeout=5)


def test_switch_stdio_uplink_transfers_frames_in_both_directions(switch_port):
    port, exe = switch_port
    a = bytes.fromhex("020000000001")
    b = bytes.fromhex("020000000002")
    with (
        _relay(port) as peer,
        subprocess.Popen(
            [str(exe), "--stdio-uplink", str(port)],
            cwd=exe.parent,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as uplink,
    ):
        try:

            def send(data):
                uplink.stdin.write(data)
                uplink.stdin.flush()

            _authenticate(send, uplink.stdout.read)
            assert uplink.stdout.read(4) == b"LTVA"
            outbound = _frame(b, a, 65000)
            send(outbound)
            _receive_frame(peer, outbound)

            expected = _frame(a, b, 65000)
            peer.sendall(expected)
            received = bytearray()
            while len(received) < len(expected):
                assert select.select([uplink.stdout], [], [], 5)[0]
                chunk = os.read(
                    uplink.stdout.fileno(), len(expected) - len(received)
                )
                assert chunk
                received.extend(chunk)
            assert received == expected
            uplink.stdin.close()
            assert uplink.wait(timeout=5) == 0
        finally:
            if uplink.poll() is None:
                uplink.kill()


def test_slow_switch_port_drops_frames_without_blocking_others(switch_port):
    a = bytes.fromhex("020000000001")
    b = bytes.fromhex("020000000002")
    slow = bytes.fromhex("020000000003")
    broadcast = b"\xff" * 6
    port, _exe = switch_port
    with ExitStack() as stack:
        sender = stack.enter_context(_relay(port))
        healthy = stack.enter_context(_relay(port))
        stalled = stack.enter_context(_relay(port, receive_buffer=4096))
        for conn, mac in ((stalled, slow), (healthy, b), (sender, a)):
            conn.sendall(_frame(broadcast, mac))
            others = {sender, healthy, stalled} - {conn}
            for peer in others:
                _receive_frame(peer, _frame(broadcast, mac))

        jumbo = _frame(slow, a, 65000)
        for _ in range(512):
            sender.sendall(jumbo)

        for dst in (broadcast, b):
            expected = _frame(dst, a)
            sender.sendall(expected)
            _receive_frame(healthy, expected)

        # An invalid header makes the switch close this learned port.
        stalled.sendall(b"\xff" * 4)
        with suppress(ConnectionResetError):
            while stalled.recv(65536):
                pass
        expected = _frame(slow, a)
        sender.sendall(expected)
        _receive_frame(healthy, expected)


def _authenticate(send, receive, valid=True):
    key = b"k" * 32
    client = os.urandom(32)
    send(client)
    response = receive(64)
    challenge = client + response[:32] + b"0123456789abcdef"
    assert response[32:] == hmac.digest(key, b"S" + challenge, "sha256")
    send(hmac.digest(key, b"R" + challenge, "sha256") if valid else bytes(32))


def _relay(port, receive_buffer=None):
    conn = _connect(port, receive_buffer)
    try:
        with conn.makefile("rb") as stream:
            _authenticate(conn.sendall, stream.read)
        _receive_frame(conn, b"LTVA")
    except BaseException:
        conn.close()
        raise
    return conn


def test_switch_authenticates_relay_before_admission(switch_port):
    port, _exe = switch_port
    with _connect(port) as relay, relay.makefile("rb") as stream:
        _authenticate(relay.sendall, stream.read, valid=False)
        assert not stream.read(1)
    with _relay(port):
        pass


def test_relay_completes_frames_and_shuts_down_on_tap_eof(tmp_path):
    compiler = shutil.which("cc")
    if not compiler or not all(
        Path("/usr/include", header).is_file()
        for header in ("linux/if_tun.h", "openssl/hmac.h")
    ):
        pytest.skip("requires a C compiler, Linux TAP and OpenSSL headers")
    harness = tmp_path / "relay-test.c"
    harness.write_text(
        r"""
#define _GNU_SOURCE
#include <assert.h>
#include <sys/uio.h>

ssize_t partial_writev(int fd, const struct iovec *iov, int count);
#define writev partial_writev
#define main relay_main
#include "ltvm-taprelay.c"
#undef main
#undef writev

static int calls;

ssize_t partial_writev(int fd, const struct iovec *iov, int count)
{
    unsigned char data[5];
    size_t size = 0;

    if (calls++ % 2 == 0) {
        errno = EINTR;
        return -1;
    }
    for (int i = 0; i < count && size < sizeof(data); ++i) {
        size_t len = iov[i].iov_len;
        if (len > sizeof(data) - size)
            len = sizeof(data) - size;
        memcpy(data + size, iov[i].iov_base, len);
        size += len;
    }
    return write(fd, data, size);
}

int main(void)
{
    unsigned char first[15] = { 1, 2, 3 };
    unsigned char second[16] = { 4, 5, 6 };
    unsigned char got[sizeof(first) + 4];
    int peers[2], tap[2];

    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, peers) == 0);
    assert(write_frame(peers[0], first, sizeof(first)) == 0);
    assert(recv(peers[1], got, sizeof(got), MSG_WAITALL) == sizeof(got));
    assert(memcmp(got, "\0\0\0\x0f", 4) == 0);
    assert(memcmp(got + 4, first, sizeof(first)) == 0);

    assert(socketpair(AF_UNIX, SOCK_DGRAM, 0, tap) == 0);
    tapfd = tap[0];
    assert(write_frame(peers[0], first, sizeof(first)) == 0);
    assert(write_frame(peers[0], second, sizeof(second)) == 0);
    assert(shutdown(peers[0], SHUT_WR) == 0);
    sock_to_tap(peers[1]);
    assert(read(tap[1], got, sizeof(got)) == sizeof(first));
    assert(memcmp(got, first, sizeof(first)) == 0);
    assert(read(tap[1], got, sizeof(got)) == sizeof(second));
    assert(memcmp(got, second, sizeof(second)) == 0);
    close(tap[0]);
    close(tap[1]);

    assert(pipe(tap) == 0);
    tapfd = tap[0];
    close(tap[1]);
    pid_t child = fork();
    assert(child >= 0);
    if (child == 0) {
        for (;;)
            pause();
    }
    struct uplink link = { .output = peers[1], .child = child };
    tap_to_sock(&link);
    int status;
    assert(waitpid(child, &status, 0) == child);
    assert(WIFSIGNALED(status) && WTERMSIG(status) == SIGTERM);
    return 0;
}
""",
    )
    runner = tmp_path / "relay-test"
    subprocess.run(
        [
            compiler,
            "-Wall",
            "-Wextra",
            "-Werror",
            "-fsanitize=alignment",
            "-fno-sanitize-recover=alignment",
            "-pthread",
            "-I",
            str(whpx.SOURCES),
            "-o",
            str(runner),
            str(harness),
            "-lcrypto",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run([str(runner)], check=True, timeout=5, capture_output=True)


@pytest.mark.parametrize(
    ("direct", "aio"), [(False, "threads"), (True, "threads"), (True, "native")]
)
def test_windows_file_zeroing_and_vectored_io(direct, aio):
    windows_dir = os.environ.get("LTVM_TEST_WHPX_WINDOWS_DIR")
    qemu_io = os.environ.get("LTVM_TEST_WHPX_QEMU_IO")
    if not windows_dir or not qemu_io:
        pytest.skip("requires a Windows scratch path and patched qemu-io.exe")

    exe = Path(qemu_io).resolve()
    with tempfile.TemporaryDirectory(dir=windows_dir) as temp:
        raw = Path(temp) / "disk.raw"
        opts = (
            "driver=raw,discard=unmap,"
            f"file.driver=file,file.filename={whpx.win_path(raw)},file.aio={aio},"
            f"file.cache.direct={'on' if direct else 'off'}"
        )

        def run(*commands, succeeds=True):
            argv = [str(exe), "--image-opts", opts]
            for command in commands:
                argv += ["-c", command]
            r = subprocess.run(
                argv, cwd=exe.parent, capture_output=True, text=True, timeout=20
            )
            assert (r.returncode == 0) == succeeds, r.stdout + r.stderr

        raw.touch()
        whpx.make_sparse(raw)
        with raw.open("r+b") as f:
            f.truncate(16 << 20)
        run("write -P 90 0 16M")
        run("write -z -n -u 1M 4K", succeeds=False)
        run(
            "read -P 90 1M 4K",
            "write -z -u 1M 4K",
            "read -P 0 1M 4K",
            "write -z -n -u 1M 8M",
            "discard 10M 2M",
            "read -P 90 0 1M",
            "read -P 0 1M 8M",
            "read -P 90 9M 1M",
            "read -P 0 10M 2M",
            "writev -P 33 10M 512 3584 4096",
            "readv -P 33 10M 512 3584 4096",
            "read -P 90 12M 4M",
            "flush",
        )
        raw.unlink()
        raw.write_bytes(bytes([90]) * (16 << 20))
        run("write -z -n -u 1M 8M", succeeds=False)
        run(
            "discard 10M 2M",
            "read -P 90 0 16M",
            "write -z -u 1M 8M",
            "read -P 0 1M 8M",
            "read -P 90 9M 7M",
            "flush",
        )
