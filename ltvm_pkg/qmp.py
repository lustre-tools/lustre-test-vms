"""The QMP client: QEMU's monitor, newline-delimited JSON on a socket.

``qmp_execute`` runs one command on a connection of its own.  ``Qmp`` is
a connection to keep, for a caller that wants the events or passes a
file descriptor (host_dump's watcher).
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import socket
import ssl
import time
from pathlib import Path
from typing import Any

from . import whpx, whpx_qmp

_IDS = itertools.count(1)


class QmpClosed(RuntimeError):
    pass


def connect(path: Path | whpx_qmp.Address, timeout: float) -> socket.socket:
    """A connection to the monitor that QEMU serves at *path*."""
    addr = whpx.qmp_address(path) if isinstance(path, Path) else path
    if addr:
        return addr.connect(timeout)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(str(path))
    except BaseException:
        sock.close()
        raise
    return sock


class Qmp:
    """One QMP connection that keeps the events it reads.

    With a *tag*, the capabilities request carries it as an id and may
    fail: an earlier client's own request, run late, can leave this
    connection negotiated already.
    """

    def __init__(
        self,
        path: Path | whpx_qmp.Address,
        timeout: float = 10,
        *,
        tag: str = "",
    ) -> None:
        self.sock = connect(path, timeout)
        self.timeout = timeout
        self.buf = bytearray()
        self.events: list[dict[str, Any]] = []
        try:
            greeting = self._read_frame(timeout, " before greeting")
            if greeting is None and tag:
                raise TimeoutError("timed out")
            if greeting is None or "QMP" not in greeting:
                raise QmpClosed("QMP greeting missing")
            if tag:
                self.request("qmp_capabilities", None, f"{tag}-caps", timeout)
            else:
                self.execute("qmp_capabilities", timeout=timeout)
        except BaseException:
            self.sock.close()
            raise

    def close(self) -> None:
        self.sock.close()

    def _send(
        self,
        command: str,
        arguments: dict[str, Any] | None,
        rid: str = "",
        fds: list[int] | None = None,
    ) -> None:
        request: dict[str, Any] = {"execute": command}
        if rid:
            request["id"] = rid
        if arguments:
            request["arguments"] = arguments
        data = json.dumps(request).encode() + b"\n"
        if fds:
            socket.send_fds(self.sock, [data], fds)
        else:
            self.sock.sendall(data)

    def _read_frame(
        self, timeout: float | None, when: str = ""
    ) -> dict[str, Any] | None:
        """The next frame, or None when none came within *timeout*.
        *when* completes the error for a connection that closes."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while b"\n" not in self.buf:
            wait = None
            if deadline is not None:
                wait = max(0.0, deadline - time.monotonic())
            self.sock.settimeout(wait)
            try:
                chunk = self.sock.recv(65536)
            except (TimeoutError, BlockingIOError, ssl.SSLWantReadError):
                return None
            finally:
                self.sock.settimeout(self.timeout)
            if not chunk:
                raise QmpClosed(f"QMP socket closed{when}")
            self.buf.extend(chunk)
        line, _, rest = bytes(self.buf).partition(b"\n")
        self.buf = bytearray(rest)
        return json.loads(line)  # type: ignore[no-any-return]

    def request(
        self,
        command: str,
        arguments: dict[str, Any] | None,
        rid: str,
        timeout: float,
    ) -> dict[str, Any]:
        """Send *command* with the id *rid*; return the reply to it.

        Skips events and the reply to a request another client sent
        before it gave up: QEMU can run that request after this
        connection opened (a busy main loop, as while it loads a memory
        snapshot), and the reply then comes here.  *timeout* bounds the
        wait for each frame.
        """
        self._send(command, arguments, rid)
        while True:
            frame = self._read_frame(timeout, " mid-response")
            if frame is None:
                raise TimeoutError("timed out")
            if ("return" in frame or "error" in frame) and (
                frame.get("id", rid) == rid
            ):
                return frame

    def execute(
        self,
        command: str,
        arguments: dict[str, Any] | None = None,
        fds: list[int] | None = None,
        timeout: float = 60,
    ) -> Any:
        """Run *command*, keeping the events that come before its reply."""
        self._send(command, arguments, fds=fds)
        deadline = time.monotonic() + timeout
        while True:
            frame = self._read_frame(max(0.0, deadline - time.monotonic()))
            if frame is None:
                raise TimeoutError(f"QMP {command} did not answer")
            if "event" in frame:
                self.events.append(frame)
                continue
            if "error" in frame:
                raise RuntimeError(f"QMP {command}: {_error(frame)}")
            return frame.get("return")

    def wait_events(self, timeout: float) -> list[dict[str, Any]]:
        """The events that arrived, waiting up to *timeout* for one."""
        if not self.events:
            frame = self._read_frame(timeout)
            if frame is not None and "event" in frame:
                self.events.append(frame)
            while True:
                frame = self._read_frame(0)
                if frame is None:
                    break
                if "event" in frame:
                    self.events.append(frame)
        out, self.events = self.events, []
        return out


def _error(frame: dict[str, Any]) -> str:
    return str(frame["error"].get("desc", frame["error"]))


def qmp_execute(
    qmp_path: Path,
    command: str,
    arguments: dict[str, Any] | None = None,
    timeout: float = 5,
) -> Any:
    """Run one QMP command over the VM's Unix socket; return its result."""
    tag = f"ltvm-{os.getpid()}-{next(_IDS)}"
    with contextlib.closing(Qmp(qmp_path, timeout, tag=tag)) as qmp:
        frame = qmp.request(command, arguments, tag, timeout)
    if "error" in frame:
        raise RuntimeError(_error(frame))
    return frame["return"]
