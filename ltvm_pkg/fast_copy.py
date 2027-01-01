"""Put a staging tree into a VM over one ssh connection, sending only the
files the VM does not already have.

The guest's half is guest_copy_agent.py, sent over the same connection.
It compares the host's list of files with what is on its disk, takes the
missing ones into temporary names, and puts them all in place at once.
The deploy's other guest commands run through the same connection too
(GuestSession.run), so a deploy logs in once.

A guest without python3 gets the older tar stream (deploy._stream_tree).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import mmap
import os
import select
import shlex
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import module_strip, vm_net

COPY_ENV = "LTVM_DEPLOY_COPY"  # "tar" for the older stream
_BOOT = (
    "import sys;i=sys.stdin.buffer;"
    "exec(compile(i.read(int(i.readline())),'ltvm-copy-agent','exec'))"
)
_READY = b"\0ltvm-copy-agent\0"  # READY in guest_copy_agent.py
_NO_PYTHON = 86


class SessionError(RuntimeError):
    """The connection or the agent in the guest failed."""


class AgentError(SessionError):
    """The agent's own report of what it could not do."""


class Stalled(SessionError):
    """The guest takes nothing more, though the connection is open."""


class NoAgent(RuntimeError):
    """This guest cannot run the agent."""


class NotConnected(RuntimeError):
    """ssh did not get in, so nothing else would either."""


@dataclass
class StagedFile:
    path: str  # in the guest
    src: Path
    mode: int
    size: int
    sha: str
    mtime_ns: int
    sig: str  # depmod_signature of a .ko, else ""
    strip: bool


@dataclass
class Manifest:
    files: list[StagedFile] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)
    dirs: list[tuple[str, int]] = field(default_factory=list)


def _read(src: Path) -> memoryview:
    with open(src, "rb") as f:
        # Mapped, a module's debug info is never read.
        if os.fstat(f.fileno()).st_size > 1 << 20:
            return memoryview(mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ))
        return memoryview(f.read())


def _pieces(src: Path, strip: bool) -> list[module_strip.Buffer]:
    data = _read(src)
    return module_strip.without_debug_info(data) if strip else [data]


def _staged_file(
    src: Path, path: str, st: os.stat_result, strip: bool, module: bool
) -> StagedFile:
    data = _read(src)
    pieces = module_strip.without_debug_info(data) if strip else [data]
    h = hashlib.sha256()
    for p in pieces:
        h.update(p)
    return StagedFile(
        path,
        src,
        st.st_mode & 0o7777,
        sum(len(p) for p in pieces),
        h.hexdigest(),
        st.st_mtime_ns,
        module_strip.depmod_signature(data) if module else "",
        strip,
    )


def scan(staging: Path, *, modules: bool, strip: bool) -> Manifest:
    """Everything *staging* installs, hashed as it will be in the guest.

    In one thread: most files are small, and with more the interpreter's
    lock made this five times slower (0.34 s against 0.07 s).
    """
    m = Manifest()
    for dirpath, dirnames, filenames in os.walk(staging):
        d = Path(dirpath)
        rel = d.relative_to(staging)
        top = rel.parts == ()
        if not modules and rel.parts == ("lib",):
            dirnames[:] = [n for n in dirnames if n != "modules"]
        if top:
            dirnames[:] = [n for n in dirnames if not n.startswith(".ltvm-")]
            filenames = [n for n in filenames if not n.startswith(".ltvm-")]
        else:
            m.dirs.append(("/" + str(rel), os.stat(d).st_mode & 0o7777))
        for name in list(dirnames) + filenames:
            src, path = d / name, "/" + str(rel / name)
            st = os.lstat(src)
            if src.is_symlink():
                m.links.append((path, os.readlink(src)))
            elif name in filenames:
                ko = rel.parts[:2] == ("lib", "modules") and name.endswith(
                    ".ko"
                )
                m.files.append(_staged_file(src, path, st, ko and strip, ko))
    m.files.sort(key=lambda f: f.path)
    return m


_scans: dict[Any, Manifest] = {}
_scan_lock = threading.Lock()


def manifest(staging: Path, *, modules: bool, strip: bool) -> Manifest:
    """scan(), once for all the nodes of a cluster.  The caller holds the
    staging's lock, and the tree's own times are in the key anyway."""
    from .vm_fork import staging_id

    with _scan_lock:
        key = (str(staging), staging_id(staging), modules, strip)
        if key not in _scans:
            _scans[key] = scan(staging, modules=modules, strip=strip)
        return _scans[key]


def merged(manifests: list[Manifest]) -> Manifest:
    """One tree of several, a later one's files over an earlier one's."""
    files: dict[str, StagedFile] = {}
    links: dict[str, str] = {}
    dirs: dict[str, int] = {}
    for m in manifests:
        files.update((f.path, f) for f in m.files)
        links.update(m.links)
        dirs.update(m.dirs)
    return Manifest(
        sorted(files.values(), key=lambda f: f.path),
        sorted(links.items()),
        sorted(dirs.items()),
    )


class GuestSession:
    """One ssh connection to a VM, with the agent at its other end."""

    def __init__(self, host: str, timeout: int) -> None:
        self.host = host
        self.timeout = timeout
        self.lock = threading.Lock()
        # Why no further request can be made, once one has failed: a late
        # reply to it would be taken for the next one's.
        self.broken = ""
        self.err = tempfile.TemporaryFile()
        source = Path(__file__).with_name("guest_copy_agent.py").read_bytes()
        command = (
            f"command -v python3 >/dev/null || exit {_NO_PYTHON}; "
            f"exec python3 -I -S -c {shlex.quote(_BOOT)}"
        )
        self.proc = subprocess.Popen(
            vm_net.sshpass_ssh_argv(
                host,
                command,
                extra_opts=[
                    "-o",
                    "ConnectTimeout=5",
                    *(["-o", "Compression=yes"] if "~" in host else []),
                    *vm_net.SSH_KEEPALIVE_OPTS,
                ],
            ),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.err,
            bufsize=0,
        )
        assert self.proc.stdin is not None
        # So that a write cannot wait longer than _write's select does.
        os.set_blocking(self.proc.stdin.fileno(), False)
        try:
            self._write([b"%d\n" % len(source), source])
            self._ready(time.monotonic() + timeout)
        except SessionError as e:
            rc = self.proc.poll()
            self.close()
            if vm_net.ssh_never_connected(rc or 0, str(e)):
                raise NotConnected(str(e)) from None
            if rc != _NO_PYTHON:
                print(
                    f"  warning: {e}; copying the whole build instead",
                    file=sys.stderr,
                )
            raise NoAgent(host) from None

    def _failed(self, what: str) -> SessionError:
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.proc.wait(2)
        self.err.seek(0)
        text = self.err.read().decode(errors="replace").strip()
        self.broken = (
            f"{what} ({self.host}, rc={self.proc.poll()}): {text[-600:]}"
        )
        return SessionError(self.broken)

    def _ready(self, deadline: float) -> None:
        """Read up to the agent's first word."""
        seen = b""
        while not seen.endswith(_READY):
            if len(seen) > 1 << 16:
                raise self._failed("the login printed too much")
            seen += self._read(1, deadline)

    def _write(self, pieces: Iterable[module_strip.Buffer]) -> None:
        assert self.proc.stdin is not None
        fd = self.proc.stdin.fileno()
        try:
            for piece in pieces:
                view = memoryview(piece)
                # A limit on progress, not on the whole transfer.
                end = time.monotonic() + self.timeout
                while view:
                    left = end - time.monotonic()
                    if left <= 0 or not select.select([], [fd], [], left)[1]:
                        what = f"no progress for {self.timeout}s"
                        raise Stalled(str(self._failed(what)))
                    try:
                        n = os.write(fd, view[: 1 << 16])
                    except BlockingIOError:  # less room than it takes
                        time.sleep(0.01)
                        continue
                    view = view[n:]
                    end = time.monotonic() + self.timeout
        except (BrokenPipeError, ConnectionError):
            raise self._failed("the connection closed") from None

    def _read(self, n: int, deadline: float) -> bytes:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        data = b""
        while len(data) < n:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                raise self._failed("no answer in time")
            chunk = os.read(fd, n - len(data))
            if not chunk:
                raise self._failed("the connection closed")
            data += chunk
        return data

    def _reply(self, timeout: float) -> dict[str, Any]:
        end = time.monotonic() + timeout
        (size,) = struct.unpack(">I", self._read(4, end))
        reply: dict[str, Any] = json.loads(self._read(size, end))
        self.broken = ""
        if "error" in reply:
            raise AgentError(f"{self.host}: {reply['error']}")
        return reply

    def ask(
        self,
        msg: dict[str, Any],
        payload: Iterable[module_strip.Buffer] = (),
        timeout: float | None = None,
    ) -> dict[str, Any]:
        data = json.dumps(msg).encode()
        with self.lock:
            if self.broken:
                raise SessionError(self.broken)
            # Until the whole reply is here, whatever ends this early.
            self.broken = f"{self.host}: an earlier request did not finish"
            sent = False
            try:
                try:
                    self._write([struct.pack(">I", len(data)), data])
                    self._write(payload)
                    sent = True
                except Stalled:
                    raise
                except SessionError as e:
                    # The agent may have said why it stopped reading: a full
                    # disk, most often.
                    try:
                        self._reply(5)
                    except AgentError:
                        raise
                    except (SessionError, OSError, ValueError, struct.error):
                        pass
                    self.broken = str(e)
                    raise
                return self._reply(timeout or self.timeout)
            except SessionError as e:
                # The agent ends with a put that failed.
                if not sent or msg["op"] == "put":
                    self.broken = self.broken or str(e)
                raise

    def run(
        self, script: str, timeout: float, stdin: str | None = None
    ) -> subprocess.CompletedProcess:
        """What vm_net.run_ssh does, without a login: a connection that
        drops is exit 255, as ssh has it."""
        try:
            r = self.ask(
                {
                    "op": "run",
                    "script": script,
                    "timeout": timeout,
                    "stdin": stdin,
                },
                timeout=timeout + 30,
            )
        except SessionError as e:
            return subprocess.CompletedProcess(script, 255, "", str(e))
        if r.get("timeout"):
            raise vm_net.SshTimeout(self.host, script, timeout)
        return subprocess.CompletedProcess(script, r["rc"], r["out"], r["err"])

    def lost(self) -> str:
        """Why no request can be made any more, or ""."""
        if not self.broken and self.proc.poll() is not None:
            self.broken = f"the connection closed ({self.host})"
        return self.broken

    def close(self) -> None:
        if self.proc.stdin is not None:
            with contextlib.suppress(OSError):
                self.proc.stdin.close()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        if self.proc.stdout is not None:
            self.proc.stdout.close()
        self.err.close()


def _connect(host: str, timeout: int) -> GuestSession:
    """A session, tried again as run_ssh does for a VM still booting."""
    for delay in vm_net.SSH_CONNECT_RETRY_DELAYS:
        try:
            return GuestSession(host, timeout)
        except NotConnected as e:
            print(f"{e}; retrying in {delay}s", file=sys.stderr)
            time.sleep(delay)
    return GuestSession(host, timeout)


@contextlib.contextmanager
def session(host: str, timeout: int) -> Iterator[GuestSession | None]:
    """A session that every run_ssh to *host* in this process uses, or None
    where the guest cannot have one."""
    if os.environ.get(COPY_ENV) == "tar":
        yield None
        return
    if vm_net.open_session(host) is not None:
        yield vm_net.SESSIONS[host]
        return
    try:
        s = _connect(host, timeout)
    except NoAgent:
        yield None
        return
    vm_net.SESSIONS[host] = s
    try:
        yield s
    finally:
        vm_net.SESSIONS.pop(host, None)
        s.close()


@contextlib.contextmanager
def sessions(hosts: list[str], timeout: int) -> Iterator[Callable[[], None]]:
    """session() for each of a cluster's nodes, opened at once.  Yields what
    closes them early: before a mount, which has its own connections.  A
    node that cannot be reached is left to its own deploy to report."""
    opened: list[GuestSession] = []

    def start(host: str) -> None:
        with contextlib.suppress(NoAgent, NotConnected):
            s = GuestSession(host, timeout)
            vm_net.SESSIONS[host] = s
            opened.append(s)

    def close() -> None:
        while opened:
            s = opened.pop()
            vm_net.SESSIONS.pop(s.host, None)
            s.close()

    if os.environ.get(COPY_ENV) != "tar":
        with ThreadPoolExecutor(max(1, len(hosts))) as ex:
            list(ex.map(start, hosts))
    try:
        yield close
    finally:
        close()


def send(
    s: GuestSession,
    m: Manifest,
    installs: list[str],
    kver: str,
) -> dict[str, Any]:
    """Give the guest the files of *m* it lacks; its plan's reply."""
    plan = s.ask(
        {
            "op": "plan",
            "files": [
                [f.path, f.mode, f.size, f.sha, f.mtime_ns, f.sig]
                for f in m.files
            ],
            "links": m.links,
            "dirs": m.dirs,
            "kver": kver,
            "installs": installs,
        }
    )
    need = [m.files[i] for i in plan["need"]]

    def contents() -> Iterator[module_strip.Buffer]:
        # One file at a time: each one mapped holds a descriptor, and a
        # cluster's nodes are sent to at once.
        for f in need:
            try:
                got = _pieces(f.src, f.strip)
            except OSError as e:
                raise RuntimeError(f"cannot read the build: {e}") from None
            if sum(len(p) for p in got) != f.size:
                raise RuntimeError(f"{f.src} changed during the deploy")
            yield from got

    s.ask({"op": "put"}, contents())
    plan["sent_bytes"] = sum(f.size for f in need)
    plan["sent"] = [f.path for f in need]
    plan.update(s.ask({"op": "commit", "installs": installs}))
    return plan
