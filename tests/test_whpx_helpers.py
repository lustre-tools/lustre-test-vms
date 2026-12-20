"""Compile and exercise the WHPX Ethernet helpers without a bridge or sudo."""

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

from ltvm_pkg import whpx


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
def switch_port():
    windows_dir = os.environ.get("LTVM_TEST_WHPX_WINDOWS_DIR")
    if not windows_dir:
        pytest.skip("set LTVM_TEST_WHPX_WINDOWS_DIR to a Windows scratch path")
    compiler = Path(
        "/mnt/c/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    )
    with tempfile.TemporaryDirectory(dir=windows_dir) as temp:
        scratch = Path(temp)
        shutil.copy(whpx.SOURCES / "ltvm-vswitch.cs", scratch / "switch.cs")
        subprocess.run(
            [
                str(compiler),
                "/nologo",
                "/optimize+",
                "/out:switch.exe",
                "switch.cs",
            ],
            cwd=scratch,
            check=True,
            capture_output=True,
        )
        with subprocess.Popen(
            [str(scratch / "switch.exe"), "0"],
            cwd=scratch,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as switch:
            try:
                assert select.select([switch.stdout], [], [], 5)[0]
                line = switch.stdout.readline().strip()
                assert line.startswith("listening on 127.0.0.1:"), line
                yield int(line.rsplit(":", 1)[1])
            finally:
                switch.terminate()
                switch.wait(timeout=5)


def test_slow_switch_port_drops_frames_without_blocking_others(switch_port):
    a = bytes.fromhex("020000000001")
    b = bytes.fromhex("020000000002")
    slow = bytes.fromhex("020000000003")
    broadcast = b"\xff" * 6
    port = switch_port
    with ExitStack() as stack:
        sender = stack.enter_context(_connect(port))
        healthy = stack.enter_context(_connect(port))
        stalled = stack.enter_context(_connect(port, receive_buffer=4096))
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
