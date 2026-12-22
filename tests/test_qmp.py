"""The bytes both kinds of QMP client send, and how they read replies.

The QMP goldens replace qmp_execute, so nothing there sees the socket.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import socket
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from ltvm_pkg.host_dump import Qmp, QmpClosed
from ltvm_pkg.vm_commands import qmp_execute

GREETING = b'{"QMP": {"version": {}}}\n'
OK = b'{"return": {}}\n'


class Server:
    """QEMU's side of one connection: sends the greeting, then one
    script entry (a list of writes) for each request.  An entry of None
    closes the connection; with none left it stays silent."""

    def __init__(
        self,
        path: Path,
        script: list[list[bytes] | None],
        greeting: bytes = GREETING,
    ) -> None:
        self.path = path
        self.script = script
        self.greeting = greeting
        self.received: list[bytes] = []
        self.fds: list[int] = []
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(1)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        conn, _ = self.listener.accept()
        with conn:
            conn.sendall(self.greeting)
            script = iter(self.script)
            while True:
                data, fds, _flags, _addr = socket.recv_fds(conn, 65536, 4)
                self.fds += fds
                if not data:
                    return
                self.received.append(data)
                writes = next(script, [])
                if writes is None:
                    return
                for chunk in writes:
                    conn.sendall(chunk)

    def close(self) -> None:
        self.thread.join(5)
        self.listener.close()


@pytest.fixture
def path() -> Iterator[Path]:
    # Under /tmp: macOS's tmp_path is too long for a unix socket path.
    d = Path(tempfile.mkdtemp(prefix="ltvm-qmp-", dir="/tmp"))
    yield d / "q.qmp"
    shutil.rmtree(d, ignore_errors=True)


def test_one_command_on_the_wire(path: Path) -> None:
    server = Server(path, [[OK], [b'{"return": {"a": 1}}\n']])
    got = qmp_execute(path, "set_link", {"name": "net0", "up": False})
    server.close()
    assert got == {"a": 1}
    caps, command = (d.decode() for d in server.received)
    tag = re.escape(json.loads(command)["id"])
    assert re.fullmatch(rf"ltvm-{os.getpid()}-\d+", json.loads(command)["id"])
    assert re.fullmatch(
        rf'{{"execute": "qmp_capabilities", "id": "{tag}-caps"}}\n', caps
    )
    assert re.fullmatch(
        rf'{{"execute": "set_link", "id": "{tag}", '
        r'"arguments": {"name": "net0", "up": false}}\n',
        command,
    )


def test_one_command_skips_events_and_stale_replies(path: Path) -> None:
    server = Server(
        path,
        [
            [
                b'{"return": {}, "id": "ltvm-1-1-caps"}\n{"event": "STOP"}\n',
                b'{"error": {"desc": "already complete"}}\n',
            ],
            [
                b'{"return": {"n": 1}, "id": "ltvm-1-1"}\n{"event": ',
                b'"RESUME"}\n{"return": ',
                b'{"n": 2}}\n',
            ],
        ],
    )
    assert qmp_execute(path, "query-status") == {"n": 2}
    server.close()


def test_one_command_reports_errors(path: Path) -> None:
    server = Server(path, [[OK], [b'{"error": {"desc": "no such"}}\n']])
    with pytest.raises(RuntimeError, match="^no such$"):
        qmp_execute(path, "nope")
    server.close()


def test_one_command_connection_closed(path: Path) -> None:
    server = Server(path, [[OK], None])
    with pytest.raises(RuntimeError, match="^QMP socket closed mid-response$"):
        qmp_execute(path, "query-status")
    server.close()


@pytest.mark.parametrize("greeting", [b"", GREETING])
def test_one_command_times_out(path: Path, greeting: bytes) -> None:
    server = Server(path, [[OK]], greeting)
    with pytest.raises(TimeoutError, match="^timed out$"):
        qmp_execute(path, "query-status", timeout=0.05)
    server.close()


def test_session_on_the_wire(path: Path) -> None:
    server = Server(path, [[OK], [b'{"event": "STOP"}\n' + OK], [OK]])
    with contextlib.closing(Qmp(path)) as qmp, open(os.devnull) as f:
        assert qmp.execute("stop") == {}
        assert [e["event"] for e in qmp.wait_events(0)] == ["STOP"]
        assert qmp.wait_events(0) == []
        qmp.execute("getfd", {"fdname": "x"}, fds=[f.fileno()])
    server.close()
    assert server.received == [
        b'{"execute": "qmp_capabilities"}\n',
        b'{"execute": "stop"}\n',
        b'{"execute": "getfd", "arguments": {"fdname": "x"}}\n',
    ]
    assert len(server.fds) == 1
    os.close(server.fds[0])


def test_session_failures(path: Path) -> None:
    server = Server(path, [[OK], [b'{"error": {"desc": "bad"}}\n'], [], None])
    with contextlib.closing(Qmp(path)) as qmp:
        with pytest.raises(RuntimeError, match="^QMP cont: bad$"):
            qmp.execute("cont")
        with pytest.raises(TimeoutError, match="^QMP cont did not answer$"):
            qmp.execute("cont", timeout=0.05)
        with pytest.raises(QmpClosed, match="^QMP socket closed$"):
            qmp.execute("cont")
    server.close()
