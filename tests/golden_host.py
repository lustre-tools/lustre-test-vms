"""A simulated host for the launch and QMP characterization tests.

The tests in test_launch_goldens.py and test_qmp_goldens.py run real
ltvm commands in this process and record what they did to the host:
the commands they ran, the QEMU command line, the QMP commands, the
signals.  This module is that host.  Nothing here reaches the real
machine: every subprocess goes to a recorder that refuses a command it
does not know, and every place the launch path reads host state (sysfs,
/proc, the platform, the installed QEMU, live processes) is given a
fixed answer, so a golden is the same on any machine that runs it.

Paths under the per-test root are written as ``@ROOT@`` in a golden,
the Python interpreter as ``@PYTHON@`` and the checkout as ``@LTVM@``.
Nothing else is rewritten: PIDs, clocks, MACs, IPs and tokens are fixed
here instead.
"""

from __future__ import annotations

import contextlib
import difflib
import importlib
import importlib.machinery
import importlib.util
import json
import os
import pkgutil
import platform
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

# The conftest stubs both functions; bound here, before any test.
from ltvm_pkg import mac_host
from ltvm_pkg.qemu_run import machine_types, newest_machine
from ltvm_pkg.vm_commands import Boots
from tests.conftest import _returns, fake_ext4
from tests.ltvm_script import load_ltvm

_wait_for = Boots.wait_for

REPO = Path(__file__).resolve().parent.parent
GOLDENS = Path(__file__).resolve().parent / "goldens"
UPDATE_ENV = "LTVM_UPDATE_GOLDENS"

FIRST_PID = 4242
FORK_PORT = 40001
CLOCK = 1700000000
USER = "golden-user"
# The files a test makes belong to whoever runs it, and ltvm compares
# their owner with its own user.
UID = os.getuid() or 1000
BRIDGE_HELPER = Path("/usr/lib/qemu/qemu-bridge-helper")
# Homebrew's prefix for the package, from which ltvm derives the socket.
VMNET_PREFIX = Path("/opt/homebrew/opt/socket_vmnet")
KVER = "5.14.0-611.13.1.el9_7_lustre"
QEMU_VERSION = (11, 2, 0)
# `-machine help`: a create takes the newest versioned type that is not
# deprecated, whatever QEMU the machine running the tests has.
MACHINE_TYPES = {
    "x86_64": """\
Supported machines are:
microvm              microvm (i386)
pc-q35-noble         Ubuntu 24.04 PC (Q35 + ICH9, 2009)
q35                  Standard PC (Q35 + ICH9, 2009) (alias of pc-q35-11.2)
pc-q35-11.2          Standard PC (Q35 + ICH9, 2009)
pc-q35-10.1          Standard PC (Q35 + ICH9, 2009)
pc-q35-4.2           Standard PC (Q35 + ICH9, 2009) (deprecated)
none                 empty machine
""",
    "aarch64": """\
Supported machines are:
virt                 QEMU 11.2 ARM Virtual Machine (alias of virt-11.2)
virt-11.2            QEMU 11.2 ARM Virtual Machine
virt-10.1            QEMU 10.1 ARM Virtual Machine
none                 empty machine
""",
}

# Two host NUMA nodes of eight CPUs, SMT pairs (n, n + 8), and on an
# ``l3`` host four L3 groups of two cores.
NODE_CPUS = {0: "0-3,8-11", 1: "4-7,12-15"}
PASSTHROUGH_BDF = "0000:3b:00.1"
L3_GROUPS = ("0-1,8-9", "2-3,10-11", "4-5,12-13", "6-7,14-15")


def updating() -> bool:
    return os.environ.get(UPDATE_ENV) == "1"


def check_golden(path: Path, text: str) -> None:
    """Compare *text* with the golden at *path*, or write it when
    LTVM_UPDATE_GOLDENS=1."""
    if updating():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return
    rel = path.relative_to(REPO)
    if not path.exists():
        pytest.fail(
            f"no golden {rel}; write it with {UPDATE_ENV}=1 and review it",
            pytrace=False,
        )
    want = path.read_text()
    if want == text:
        return
    diff = "".join(
        difflib.unified_diff(
            want.splitlines(keepends=True),
            text.splitlines(keepends=True),
            f"{rel} (golden)",
            f"{rel} (now)",
        )
    )
    pytest.fail(
        f"{rel} changed.  The order of QEMU's devices decides the guest's "
        f"PCI addresses and whether a memory snapshot still loads, and the "
        f"order of QMP commands and signals is what a guest sees, so a "
        f"difference here is a behaviour change.  If it is intended, "
        f"regenerate with {UPDATE_ENV}=1 and review the diff.\n{diff}",
        pytrace=False,
    )


def check_no_strays(directory: Path, expected: set[str]) -> None:
    """Every golden under *directory* belongs to a case, and the reverse."""
    if updating():
        for stray in directory.glob("*.txt"):
            if stray.name not in expected:
                stray.unlink()
        return
    have = {p.name for p in directory.glob("*.txt")}
    assert have == expected, (
        f"goldens without a case: {sorted(have - expected)}; "
        f"cases without a golden: {sorted(expected - have)}"
    )


_ltvm_module: Any = None


def ltvm_script() -> Any:
    """The ``ltvm`` script as a module (it has no .py extension)."""
    global _ltvm_module
    if _ltvm_module is None:
        mod = load_ltvm()
        _ltvm_module = mod
    return _ltvm_module


def _import_everything() -> None:
    """Import every ltvm module before anything is patched.

    A module first imported during a test would bind the patched values
    (``from .vm_state import SOCKETS``) and keep them after monkeypatch
    has put the originals back, so later tests in the worker would see
    this test's temporary directories.
    """
    import ltvm_pkg

    for info in pkgutil.walk_packages(ltvm_pkg.__path__, "ltvm_pkg."):
        importlib.import_module(info.name)
    ltvm_script()


@dataclass(frozen=True)
class HostKind:
    """Which machine is simulated."""

    name: str
    system: str  # platform.system()
    machine: str  # platform.machine()
    # How QEMU is started: "shared" as the user (the bridge helper on
    # Linux, socket_vmnet's socket on macOS), "classic" through sudo with
    # TAPs ltvm makes itself, "root" by root.
    mode: str = "shared"
    macos_version: str = "15.5"
    l3: bool = False  # several L3 cache groups, on bare metal
    libnuma: bool = True  # QEMU can bind memory to a host node
    numactl: bool = True
    vhost_net: bool = False
    guest_scope: bool = False  # a user manager that gives QEMU a scope
    nested_apple: bool = False  # Linux KVM inside a VM on Apple Silicon
    hvf_el2: bool = True

    @property
    def macos(self) -> bool:
        return self.system == "Darwin"


LINUX = HostKind("linux", "Linux", "x86_64")
MACOS = HostKind("macos", "Darwin", "arm64")


class _Proxy:
    """A module with a few attributes replaced, for one importer only.

    ``sys.platform`` and ``time.sleep`` cannot be patched for one module
    without patching them for pytest too; the module under test is given
    this in place of the module instead.
    """

    def __init__(self, real: Any, **over: Any) -> None:
        self.__dict__["_real"] = real
        self.__dict__.update(over)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class SerialExecutor:
    """ThreadPoolExecutor that runs each task as it is submitted, so
    work the product spreads over threads happens in submission order."""

    def __init__(self, *_a: Any, **_k: Any) -> None:
        pass

    def __enter__(self) -> SerialExecutor:
        return self

    def __exit__(self, *_a: Any) -> None:
        pass

    def submit(self, fn: Callable[..., Any], *a: Any, **k: Any) -> Future[Any]:
        fut: Future[Any] = Future()
        try:
            fut.set_result(fn(*a, **k))
        except BaseException as e:  # noqa: BLE001
            fut.set_exception(e)
        return fut

    def map(self, fn: Callable[..., Any], *its: Iterable[Any]) -> Any:
        return [fn(*a) for a in zip(*its, strict=False)]

    def shutdown(self, *_a: Any, **_k: Any) -> None:
        pass


def _as_completed(futures: Iterable[Future[Any]], *_a: Any) -> Any:
    return iter(list(futures))


def _confined(fake: Path) -> Callable[..., Path]:
    """Path() for a module that reads kernel files by their full name:
    those come from *fake*, so the real machine's are never read."""

    def make(*parts: Any) -> Path:
        path = Path(*parts)
        if path.parts[:2] in (("/", "sys"), ("/", "proc")):
            return fake / path.relative_to("/")
        return path

    return make


class _Port:
    """The socket launch_qemu binds to find a free port for a fork's ssh:
    nothing is bound, and the ports count up from FORK_PORT."""

    taken = 0

    def __enter__(self) -> _Port:
        return self

    def __exit__(self, *_a: Any) -> None:
        pass

    def bind(self, _address: Any) -> None:
        type(self).taken += 1

    def getsockname(self) -> tuple[str, int]:
        return "127.0.0.1", FORK_PORT - 1 + self.taken


class _Identity:
    """The guest's end of a fork's identity port: it quiesces, or takes
    the name and seed it is sent and answers with its new host key."""

    def __init__(self, host: Host, vm: str) -> None:
        self.host = host
        self.vm = vm
        self.replies = [b"QUIESCED\n"]

    def __enter__(self) -> _Identity:
        return self

    def __exit__(self, *_a: Any) -> None:
        pass

    def makefile(self, _mode: str) -> _Identity:
        return self

    def sendall(self, data: bytes) -> None:
        self.host.note(f"identity {self.vm} {data.decode().strip()}")
        if data == b"disconnect\n":
            return
        self.replies = [b"HOSTKEY ssh-ed25519 AAAA\n", b"READY\n"]

    def readline(self, _limit: int) -> bytes:
        return self.replies.pop(0)


class _Child:
    """A child ltvm that has already run, as Popen would return it."""

    def __init__(self, pid: int, rc: int) -> None:
        self.pid = pid
        self.rc = rc

    def wait(self, timeout: float | None = None) -> int:
        return self.rc


def _completed(
    argv: list[str], rc: int = 0, out: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, rc, out, "")


@dataclass
class Qemu:
    """One QEMU the host has started."""

    vm: str
    pid: int
    pidfile: Path
    sockets: list[Path]
    overlay: Path
    as_root: bool = False  # started through sudo, or by root
    stopped: bool = False  # SIGSTOP
    paused: bool = False  # QMP stop, or -S
    incoming: bool = False  # -incoming, its RAM not loaded yet
    loading: bool = False  # migrate-incoming sent, one poll still to come
    migrating: bool = False  # migrate sent, one poll still to come
    vcpus: int = 1
    argv: list[str] = field(default_factory=list)

    def threads(self) -> range:
        """Its threads but the first: the vCPUs, then the rest."""
        return range(self.pid + 100, self.pid + 110)


@dataclass
class Host:
    kind: HostKind
    root: Path
    monkeypatch: pytest.MonkeyPatch
    events: list[str] = field(default_factory=list)
    lock: threading.RLock = field(default_factory=threading.RLock)
    procs: dict[int, Qemu] = field(default_factory=dict)
    # On macOS, each QEMU's command line and what ltvm set in its
    # environment; then the latter, of the last one started.
    mac_procs: dict[int, tuple[list[str], set[str]]] = field(
        default_factory=dict
    )
    qemu_env: set[str] = field(default_factory=set)
    next_pid: int = FIRST_PID
    no_signals: bool = False  # neither kill() nor sudo reaches a QEMU
    # Internal snapshots of each qcow2, as qemu-img and QMP make them.
    snapshots: dict[str, list[str]] = field(default_factory=dict)
    # The backing file each qcow2 was made with.
    backing: dict[str, Path] = field(default_factory=dict)
    # Extra answers for commands a test expects: (argv) -> result or None.
    responders: list[Callable[[list[str]], Any]] = field(default_factory=list)
    # Extra QMP answers: (vm, command, arguments) -> result or None.
    qmp_responders: list[Callable[[str, str, Any], Any]] = field(
        default_factory=list
    )

    # -- layout ---------------------------------------------------------

    @property
    def vm_dir(self) -> Path:
        return self.root / "vms"

    @property
    def sockets(self) -> Path:
        return self.vm_dir / "sockets"

    @property
    def overlays(self) -> Path:
        return self.vm_dir / "overlays"

    @property
    def qemu_bin(self) -> Path:
        return self.root / "qemu" / "bin"

    @property
    def rootfs(self) -> Path:
        """Where the simulated machine's /sys and /proc are."""
        return self.root / "rootfs"

    @property
    def shm_dir(self) -> Path:
        return self.root / "shmrdma"

    def artifacts(self, target: str, arch: str) -> tuple[Path, Path]:
        """Make (image, kernel) for *target* as a build would leave them."""
        base = self.root / "artifacts" / target / arch
        kdir = base / "kernels" / "5.14-rhel9.7"
        idir = base / "images" / "5.14-rhel9.7" / "base"
        kernel = kdir / "vmlinuz"
        image = idir / "base.ext4"
        if not kernel.exists():
            kdir.mkdir(parents=True)
            idir.mkdir(parents=True)
            kernel.write_bytes(b"kernel")
            (kdir / "meta.json").write_text(
                json.dumps({"kernel_version": KVER})
            )
            image.write_bytes(fake_ext4())
            (idir / "meta.json").write_text(
                json.dumps(
                    {
                        "shmrdma_kmod": True,
                        "shmrdma_kmod_images": {image.name: True},
                        "shmrdma_nic_tags": True,
                        "p2pmem_kmod": True,
                    }
                )
            )
        return image, kernel

    # -- the record -----------------------------------------------------

    def note(self, line: str) -> None:
        with self.lock:
            self.events.append(line)

    def scrub(self, text: str) -> str:
        return (
            text.replace(str(self.root), "@ROOT@")
            .replace(sys.executable, "@PYTHON@")
            .replace(str(REPO), "@LTVM@")
        )

    def take(self) -> list[str]:
        """The events so far, scrubbed; the record starts again."""
        with self.lock:
            out = [self.scrub(e) for e in self.events]
            self.events.clear()
        return out

    # -- processes ------------------------------------------------------

    def qemu_of(self, vm: str) -> Qemu | None:
        for proc in self.procs.values():
            if proc.vm == vm:
                return proc
        return None

    def _exit(self, pid: int) -> None:
        proc = self.procs.pop(pid)
        shutil.rmtree(self.rootfs / "proc" / str(pid), ignore_errors=True)
        proc.pidfile.unlink(missing_ok=True)
        for sock in proc.sockets:
            sock.unlink(missing_ok=True)

    def _own(self, pid: int) -> Qemu:
        """The process *pid*, if this user may signal and pin it."""
        for proc in self.procs.values():
            if pid not in (proc.pid, *proc.threads()):
                continue
            if self.no_signals or (proc.as_root and self.kind.mode != "root"):
                raise PermissionError(pid)
            return proc
        raise ProcessLookupError(pid)

    def _os_kill(self, pid: int, sig: int) -> None:
        self._own(pid)
        self._kill(pid, sig)

    def _setaffinity(self, tid: int, cpus: Iterable[int]) -> None:
        from ltvm_pkg.vcpu_pin import format_cpulist

        self._own(tid)
        self.note(f"sched_setaffinity {tid} {format_cpulist(list(cpus))}")

    def _kill(self, pid: int, sig: int) -> None:
        proc = self.procs[pid]
        if sig == 0:
            return
        self.note(f"signal {signal.Signals(sig).name} {proc.vm}")
        if sig in (signal.SIGTERM, signal.SIGKILL):
            self._exit(pid)
        elif sig == signal.SIGSTOP:
            proc.stopped = True
        elif sig == signal.SIGCONT:
            proc.stopped = False

    # -- QMP ------------------------------------------------------------

    def _qmp(
        self,
        qmp_path: Path,
        command: str,
        arguments: dict[str, Any] | None = None,
        timeout: float = 5,
    ) -> Any:
        path = Path(qmp_path)
        vm = path.name.removesuffix(".qmp")
        with self.lock:
            args = (
                ""
                if arguments is None
                else " " + json.dumps(arguments, sort_keys=True)
            )
            self.note(f"qmp {vm} {command}{args}")
            proc = self.qemu_of(vm)
            if proc is None or not path.exists():
                raise ConnectionRefusedError(f"QMP socket {path}")
            if proc.stopped:
                raise TimeoutError("QMP: no answer")
            for respond in self.qmp_responders:
                # A responder raises for a command that is to fail.
                got = respond(vm, command, arguments)
                if got is not None:
                    return got
            return self._qmp_answer(proc, command, arguments or {})

    def _qmp_answer(
        self, proc: Qemu, command: str, args: dict[str, Any]
    ) -> Any:
        if command == "query-status":
            if proc.incoming:
                proc.incoming, was = proc.loading is False, proc.loading
                return {"status": "inmigrate" if was else "prelaunch"}
            state = "paused" if proc.paused else "running"
            return {"status": state, "running": not proc.paused}
        if command == "stop":
            proc.paused = True
        elif command == "cont":
            proc.paused = False
        elif command == "query-version":
            major, minor, micro = QEMU_VERSION
            return {"qemu": {"major": major, "minor": minor, "micro": micro}}
        elif command == "query-migrate-capabilities":
            return [
                {"capability": "multifd", "state": False},
                {"capability": "mapped-ram", "state": False},
            ]
        elif command == "migrate":
            Path(args["uri"].removeprefix("file:")).write_bytes(b"ram" * 64)
            proc.migrating = True
        elif command == "query-migrate":
            proc.migrating, was = False, proc.migrating
            return {"status": "active" if was else "completed"}
        elif command == "migrate-incoming":
            proc.loading = True
        elif command == "blockdev-snapshot-internal-sync":
            self.snapshots.setdefault(str(proc.overlay), []).append(
                args["name"]
            )
        elif command == "blockdev-snapshot-delete-internal-sync":
            tags = self.snapshots.get(str(proc.overlay), [])
            if args["name"] in tags:
                tags.remove(args["name"])
        elif command == "query-cpus-fast":
            return [
                {"cpu-index": i, "thread-id": proc.pid + 100 + i}
                for i in range(proc.vcpus)
            ]
        return {}

    # -- subprocess -----------------------------------------------------

    def _run(self, cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        argv = [str(c) for c in cmd]
        with self.lock:
            if "-pidfile" in argv:
                # What this launch alone sets in QEMU's environment.
                self.qemu_env = {
                    f"{var}={value}"
                    for var, value in (kwargs.get("env") or {}).items()
                    if os.environ.get(var) != value
                }
                for setting in sorted(self.qemu_env):
                    self.note(f"env {setting}")
            return self._dispatch(argv)

    def _popen(self, cmd: Any, **kwargs: Any) -> Any:
        argv = [str(c) for c in cmd]
        for respond in self.responders:
            got = respond(argv)
            if got is not None:
                return got
        if argv[:2] == [sys.executable, str(REPO / "ltvm")]:
            # A suite queue's child.
            with self.monkeypatch.context() as mp:
                for var, value in (kwargs.get("env") or {}).items():
                    if os.environ.get(var) != value:
                        mp.setenv(var, value)
                return _Child(0, self.child(argv, argv[2:]).returncode)
        raise AssertionError(f"unstubbed Popen: {argv}")

    def _dispatch(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        for respond in self.responders:
            got = respond(argv)
            if got is not None:
                return got  # type: ignore[no-any-return]
        bare = argv[:]
        while bare and bare[0] in ("sudo", "-n"):
            bare.pop(0)
        if "-name" in bare and "-pidfile" in bare:
            return self._spawn(argv)
        if bare[1:] == ["--version"] and "qemu-system-" in bare[0]:
            version = ".".join(map(str, QEMU_VERSION))
            return _completed(argv, out=f"QEMU emulator version {version}\n")
        if bare[1:] == ["-machine", "help"] and "qemu-system-" in bare[0]:
            arch = bare[0].rpartition("qemu-system-")[2]
            return _completed(argv, out=MACHINE_TYPES[arch])
        if bare[:2] == ["ps", "-p"]:
            # How is_running asks on macOS.
            proc = self.procs.get(int(bare[2]))
            if proc is None:
                return _completed(argv, 1)
            return _completed(argv, out=" ".join(proc.argv))
        if (
            len(bare) > 1
            and bare[0] == sys.executable
            and bare[1] == str(REPO / "ltvm")
        ):
            return self.child(argv, bare[2:])
        tool = Path(bare[0]).name if bare else ""
        out = ""
        if tool == "qemu-img":
            out = self._qemu_img(bare)
        elif tool == "truncate":
            Path(bare[-1]).write_bytes(b"")
        elif tool == "fallocate":
            Path(bare[-1]).write_bytes(b"")
        elif tool == "touch":
            Path(bare[-1]).touch()
        elif tool == "mkdir":
            Path(bare[-1]).mkdir(parents=True, exist_ok=True)
        elif tool == "cp":
            shutil.copyfile(bare[-2], bare[-1])
        elif tool in ("ssh", "sshpass"):
            # A guest command: the guest is not there, and answers yes.
            guest = next(a for a in bare if a.startswith("root@"))
            self.note(f"ssh {guest} {bare[-1]}")
            return _completed(argv)
        elif tool == "stat":
            out = "socket\n"
        elif tool == "kill":
            # Signal numbers differ between Linux and macOS.
            sig = signal.Signals(int(bare[1][1:]))
            self.note("$ " + shlex.join([*argv[:-2], f"-{sig.name}", bare[2]]))
            if self.no_signals:
                return _completed(argv, 1)
            self._kill(int(bare[2]), sig)
            return _completed(argv)
        elif tool not in (
            "ip",
            "chown",
            "chmod",
            "taskset",
            "rm",
            "true",
        ):
            raise AssertionError(f"unstubbed external command: {argv}")
        self.note("$ " + shlex.join(argv))
        return _completed(argv, out=out)

    def _qemu_img(self, bare: list[str]) -> str:
        verb = bare[1]
        if verb == "create":
            # The overlay is the last word; a preallocated raw disk is
            # followed by its size.
            target = bare[-1] if "-b" in bare else bare[-2]
            Path(target).write_bytes(b"")
            if "-b" in bare:
                self.backing[target] = Path(bare[bare.index("-b") + 1])
        elif verb == "info":
            tags = self.snapshots.get(bare[-1], [])
            return json.dumps({"snapshots": [{"name": t} for t in tags]})
        elif verb == "snapshot":
            image = bare[-1]
            tags = self.snapshots.setdefault(image, [])
            if bare[2] == "-c":
                tags.append(bare[3])
            elif bare[2] == "-d" and bare[3] in tags:
                tags.remove(bare[3])
            elif bare[2] == "-l":
                rows = [
                    f"{i + 1:<4} {tag:<24} 0 B 2023-11-14 22:13:20 "
                    "00:00:00.000 0"
                    for i, tag in enumerate(tags)
                ]
                return "\n".join(
                    [
                        "Snapshot list:",
                        "ID   TAG   VM SIZE   DATE   VM CLOCK   ICOUNT",
                        *rows,
                    ]
                )
        return ""

    def _spawn(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        pid = self.next_pid
        self.next_pid += 1
        name = argv[argv.index("-name") + 1]
        pidfile = Path(argv[argv.index("-pidfile") + 1])
        sockets = []
        for i, arg in enumerate(argv[:-1]):
            if arg == "-qmp":
                sockets.append(Path(argv[i + 1].split(":")[1].split(",")[0]))
        self.note("QEMU")
        for arg in argv:
            self.note("  " + arg)
        pidfile.write_text(f"{pid}\n")
        for sock in sockets:
            sock.touch()
        # What the process shows once its launchers have exec'd it.
        first = next(i for i, a in enumerate(argv) if "/qemu-system-" in a)
        seen = argv[first:]
        if self.kind.macos:
            self.mac_procs[pid] = (seen, self.qemu_env)
        else:
            proc_dir = self.rootfs / "proc" / str(pid)
            proc_dir.mkdir(parents=True)
            (proc_dir / "comm").write_text(Path(seen[0]).name[:15] + "\n")
            (proc_dir / "cmdline").write_bytes("\0".join(seen).encode())
        overlay = ""
        for arg in argv:
            if arg.startswith("id=rootfs,file="):
                overlay = arg.split(",")[1].removeprefix("file=")
        incoming = "-incoming" in argv
        smp = argv[argv.index("-smp") + 1]
        vcpus = int(smp.split(",")[0].removeprefix("cpus="))
        self.procs[pid] = Qemu(
            name,
            pid,
            pidfile,
            sockets,
            Path(overlay),
            paused="-S" in argv,
            incoming=incoming,
            vcpus=vcpus,
            argv=seen,
            as_root=argv[0] == "sudo" or self.kind.mode == "root",
        )
        return _completed(argv)

    # -- VM records -----------------------------------------------------

    def forget_machine(self, vm: str) -> None:
        """Make *vm*'s record one from before ltvm kept the machine type."""
        info = self.sockets / f"{vm}.info"
        lines = info.read_text().splitlines(keepends=True)
        kept = [line for line in lines if not line.startswith("MACHINE=")]
        assert len(kept) == len(lines) - 1
        info.write_text("".join(kept))

    # -- running ltvm ---------------------------------------------------

    def ltvm(self, *argv: str) -> int:
        """Run ``ltvm ARGV`` in this process."""
        mod = ltvm_script()
        saved = sys.argv
        sys.argv = ["ltvm", *argv]
        try:
            rc = mod.main()
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 1
        finally:
            sys.argv = saved
        return int(rc or 0)

    def play(
        self, step: Iterable[str], capsys: pytest.CaptureFixture[str]
    ) -> list[str]:
        """Run one ltvm command and return its part of a golden: what it
        did, the errors and warnings it printed, and its exit code."""
        step = list(step)
        net = "192.168.105" if self.kind.macos else "192.168.100"
        rc = self.ltvm(
            *(
                a.replace("@ROOT@", str(self.root)).replace("@NET@", net)
                for a in step
            )
        )
        complaints = []
        error = False
        for line in capsys.readouterr().err.splitlines():
            # An error may go on over more lines; a warning is one.
            error = error or line.startswith("error")
            if error or line.startswith("warning"):
                complaints.append("! " + self.scrub(line))
        return [
            f"> ltvm {shlex.join(step)}",
            *self.take(),
            *complaints,
            f"exit {rc}",
        ]

    def child(
        self, argv: list[str], args: list[str]
    ) -> subprocess.CompletedProcess[str]:
        """A child ``ltvm`` the command under test runs: in this process."""
        self.note("$ ltvm " + shlex.join(args))
        rc = self.ltvm(*args)
        self.note(f"exit {rc}")
        return _completed(argv, rc)


def _ltvm_modules() -> list[Any]:
    return [
        m
        for n, m in list(sys.modules.items())
        if m is not None and (n == "ltvm_pkg" or n.startswith("ltvm_pkg."))
    ] + [ltvm_script()]


def _everywhere(mp: pytest.MonkeyPatch, name: str, value: Any) -> None:
    """Set *name* in every ltvm module that imported it by name."""
    for mod in _ltvm_modules():
        if name in vars(mod):
            mp.setattr(mod, name, value)


def _fake_kernel_files(host: Host) -> None:
    """The /sys and /proc of the simulated machine; none on macOS."""
    from ltvm_pkg.vcpu_pin import parse_cpulist

    host.rootfs.mkdir()
    if host.kind.macos:
        return

    def put(name: str, text: str) -> None:
        path = host.rootfs / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    cpu = "sys/devices/system/cpu"
    for n in range(16):
        put(
            f"{cpu}/cpu{n}/topology/thread_siblings_list",
            f"{n % 8},{n % 8 + 8}\n",
        )
    if host.kind.l3:
        for text in L3_GROUPS:
            for n in parse_cpulist(text):
                put(f"{cpu}/cpu{n}/cache/index3/shared_cpu_list", text + "\n")
    for n, cpus in NODE_CPUS.items():
        node = f"sys/devices/system/node/node{n}"
        put(f"{node}/cpulist", cpus + "\n")
        put(f"{node}/meminfo", f"Node {n} MemFree: 33554432 kB\n")
    put(
        "proc/stat",
        "".join(f"cpu{n} 0 0 0 0 0 0 0 0 0 0\n" for n in range(16)),
    )
    put("proc/cmdline", "root=/dev/sda1 intel_iommu=on\n")
    (host.rootfs / "sys/kernel/iommu_groups/0").mkdir(parents=True)
    (host.rootfs / "sys/bus/pci/devices" / PASSTHROUGH_BDF).mkdir(parents=True)


def _sequential(items: Iterable[Any], fn: Callable[[Any], Any]) -> list[str]:
    """mem_snapshot._parallel, one item after another."""
    errors = []
    for item in items:
        try:
            fn(item)
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))
    return errors


def _in_turn(boots: Any, boot: Callable[[], object]) -> threading.Thread:
    """vm_commands.Boots.wait_for, for one guest after another."""
    thread = _wait_for(boots, boot)
    thread.join()
    return thread


def _run_sequential(
    vms: Iterable[Any], fn: Callable[[Any], object], *, timeout: Any = None
) -> dict[str, BaseException | None]:
    """mem_snapshot_qmp.run_parallel, one node after another."""
    results: dict[str, BaseException | None] = {}
    for vm in vms:
        try:
            fn(vm)
        except KeyboardInterrupt:  # which only the main thread gets
            raise
        except BaseException as e:  # noqa: BLE001
            results[vm.name] = e
        else:
            results[vm.name] = None
    return results


def _fake_forks(host: Host) -> None:
    """Give fork templates and workers fixed names for what they draw at
    random, and stand in for their guests and the cluster network."""
    from ltvm_pkg import fork_net, mem_packing, qemu_run, vm_fork, vm_launch

    mp = host.monkeypatch
    drawn = iter(range(1, 1000))
    mp.setattr(_Port, "taken", 0)
    mp.setattr(vm_launch, "socket", _Proxy(socket, socket=_Port))
    mp.setattr(
        qemu_run, "uuid", _Proxy(uuid, uuid4=lambda: uuid.UUID(int=next(drawn)))
    )
    mp.setattr(
        vm_fork, "os", _Proxy(os, urandom=lambda n: bytes([next(drawn)]) * n)
    )
    mp.setattr(vm_fork, "_identity_socket", lambda vm: _Identity(host, vm.name))
    mp.setattr(mem_packing, "pss_mb", _returns(1000))

    @contextlib.contextmanager
    def network(
        *, shared: bool = False, vnet_hdr: bool = False
    ) -> Iterator[Path]:
        host.note("fork network up")
        yield host.sockets / ".fn-golden" / ("v" if vnet_hdr else "s")
        host.note("fork network released by the launcher")

    mp.setattr(fork_net, "network", network)

    @contextlib.contextmanager
    def own(vm: Any, fds: list[int]) -> Iterator[None]:
        host.note(f"shmrdmad of {vm.name} up")
        yield
        host.note(f"shmrdmad of {vm.name} left to its QEMU")

    mp.setattr(fork_net, "own", own)

    @contextlib.contextmanager
    def memory_file(vm: Any) -> Iterator[Path]:
        # The simulated guests write no RAM: one file is there to copy.
        path = host.root / "memfd" / vm.name
        path.parent.mkdir(exist_ok=True)
        Path(vm.fork_ram or path).touch()
        yield path

    mp.setattr(vm_fork, "memory_file", memory_file)


def make_host(kind: HostKind, root: Path, mp: pytest.MonkeyPatch) -> Host:  # noqa: C901, PLR0915
    """Build the simulated host under *root* and point ltvm at it."""
    _import_everything()
    from ltvm_pkg import (
        admission,
        bridge_addresses,
        cluster_failover,
        disk_io,
        host_dump,
        host_setup,
        l3_bind,
        mem_snapshot,
        mem_snapshot_qmp,
        page_reporting,
        priv,
        processes,
        qemu_run,
        qemu_scope,
        rootless,
        saved_boot,
        shmrdma,
        shmrdma_req,
        vcpu_pin,
        vfio,
        vm_claim,
        vm_cluster,
        vm_commands,
        vm_create,
        vm_fork,
        vm_net,
        vm_state,
    )

    host = Host(kind, root, mp)
    for d in (host.sockets, host.overlays, host.qemu_bin, host.shm_dir):
        d.mkdir(parents=True)
    for arch in ("x86_64", "aarch64"):
        (host.qemu_bin / f"qemu-system-{arch}").write_text("")
    (host.qemu_bin / "qemu-img").write_text("")

    # -- where things live --
    paths = {
        "VM_DIR": host.vm_dir,
        "SOCKETS": host.sockets,
        "OVERLAYS": host.overlays,
        "QEMU_BIN": host.qemu_bin,
        "QEMU_IMG": str(host.qemu_bin / "qemu-img"),
    }
    for name, value in paths.items():
        _everywhere(mp, name, value)
    subnet = "192.168.105" if kind.macos else "192.168.100"
    _everywhere(mp, "SUBNET", subnet)
    _everywhere(mp, "GATEWAY", f"{subnet}.1")
    _everywhere(mp, "EXTRA_SUBNET", "172.16.100")
    _everywhere(mp, "EXTRA_SUBNET6", "fd17:2016:1000:f100")
    mp.setattr(vm_net, "_IP_LOCK_PATH", host.vm_dir / ".ip-alloc.lock")
    mp.setattr(vm_net, "_HOSTS_LOCK_PATH", host.vm_dir / ".hosts.lock")
    mp.setattr(rootless, "HOSTS_DIR", host.vm_dir / "hosts.d")
    # A VM outside the host's default directory gets a MAC made from its path.
    mp.setattr(bridge_addresses, "HOST_STATE", host.vm_dir)
    mp.setattr(vm_claim, "VM_DIR", host.vm_dir)
    mp.setenv("LTVM_SNAPSHOT_DIR", str(root / "snapshots"))

    # How long the test's temporary directory is must not matter.
    _everywhere(mp, "SUN_PATH_SIZE", 4096)

    # -- which machine this is --
    mp.setattr(platform, "system", _returns(kind.system))
    mp.setattr(platform, "machine", _returns(kind.machine))
    mp.setattr(
        platform,
        "mac_ver",
        _returns((kind.macos_version if kind.macos else "", ("", "", ""), "")),
    )
    mp.setattr(host_setup, "is_macos", _returns(kind.macos))
    _everywhere(mp, "is_macos", _returns(kind.macos))
    # What pooled packing would read of a real Mac: no other process.
    mp.setattr(mac_host, "pids", _returns([]))
    mp.setattr(
        mac_host, "argv", lambda pid: host.mac_procs.get(pid, ([], set()))[0]
    )
    mp.setattr(
        mac_host,
        "started_with",
        lambda pid, setting: setting in host.mac_procs[pid][1],
    )
    mp.setattr(mac_host, "footprints", _returns({}))
    mp.setattr(mac_host, "started", _returns((0, 0)))
    mp.setattr(mac_host, "cpu_ticks", _returns(None))
    # A Mac with ltvm's own QEMU, which builds only aarch64.
    mp.setattr(
        page_reporting, "macos_qemu_releases", lambda arch: arch == "aarch64"
    )
    # A Linux host has ltvm's own QEMU too.
    mp.setattr(disk_io, "qemu_mentions", _returns(True))
    _everywhere(mp, "is_wsl2", _returns(False))
    fake_sys = _Proxy(sys, platform="darwin" if kind.macos else "linux")
    for mod in (qemu_run, qemu_scope, cluster_failover):
        mp.setattr(mod, "sys", fake_sys)
    mp.setattr(shmrdma, "_LINUX", not kind.macos)
    mp.setattr(
        shmrdma,
        "SHARED_RAM_BACKEND",
        "memory-backend-shm" if kind.macos else "memory-backend-memfd",
    )
    mp.setattr(vm_state, "_nested_kvm_on_apple", _returns(kind.nested_apple))
    _everywhere(mp, "newest_machine", newest_machine)
    mp.setattr(qemu_run, "machine_types", machine_types.__wrapped__)
    mp.setattr(qemu_run, "hvf_el2_supported", _returns(kind.hvf_el2))
    mp.setattr(qemu_run, "qemu_supports_hvf_vgic", _returns(True))
    mp.setattr(
        host_setup,
        "_brew_socket_vmnet_prefix",
        _returns(VMNET_PREFIX if kind.macos else None),
    )
    mp.delenv("LTVM_VMNET_SOCKET", raising=False)
    mp.setattr(host_setup, "ensure_socket_vmnet_running", _returns(None))
    for var in ("LTVM_FORCE_TCG", "LTVM_QEMU_PREFIX", "SUDO_USER", "SUDO_UID"):
        mp.delenv(var, raising=False)

    # -- who runs ltvm --
    euid = 0 if kind.mode == "root" else UID
    mp.setattr(os, "geteuid", _returns(euid))
    mp.setattr(os, "getuid", _returns(euid))
    user = "root" if kind.mode == "root" else USER
    mp.setenv("USER", user)
    mp.setenv("LOGNAME", user)
    mp.setattr("getpass.getuser", _returns(user))
    owner = None if kind.mode == "root" else (USER, USER)
    mp.setattr(priv, "invoking_user", _returns(owner))
    _everywhere(mp, "invoking_user", _returns(owner))
    mp.setattr(priv, "sudo_prime", _returns(None))
    mp.setattr(priv, "_sudo_refused", False)
    ready = rootless.Readiness(
        helper=None if kind.macos else BRIDGE_HELPER,
        problems=[] if kind.mode == "shared" else ["a classic host"],
    )
    mp.setattr(rootless, "readiness", _returns(ready))
    if os.stat(root).st_uid == 0:
        # The suite runs as root: no VM file can belong to UID.
        mp.setattr(
            vm_commands,
            "_require_manageable",
            lambda vm, verb: vm_claim.require(vm.name, verb),
        )
    mp.setattr(rootless, "drop_to_sudo_user", _returns(False))
    mp.setattr(rootless, "drop_to_owner", _returns(False))

    # -- host state the launch reads --
    _fake_kernel_files(host)
    confined = _confined(host.rootfs)
    for mod in (processes, qemu_run, host_dump, vm_commands, mem_snapshot):
        mp.setattr(mod, "Path", confined)
    system = host.rootfs / "sys" / "devices" / "system"
    for mod in (vcpu_pin, l3_bind):
        mp.setattr(mod, "SYS_CPU", system / "cpu")
        mp.setattr(mod, "SYS_NODE", system / "node")
    mp.setattr(vcpu_pin, "PROC_STAT", host.rootfs / "proc" / "stat")
    mp.setattr(l3_bind, "CPUINFO", host.rootfs / "proc" / "cpuinfo")
    mp.setattr(vfio, "SYSFS_ROOT", host.rootfs / "sys")
    mp.setattr(vfio, "PROC_CMDLINE", host.rootfs / "proc" / "cmdline")
    mp.setattr(l3_bind, "LOAD_INTERVAL", 0)
    mp.setattr(os, "sched_getaffinity", _returns(set(range(16))), raising=False)

    mp.setattr(os, "sched_setaffinity", host._setaffinity, raising=False)
    mp.setattr(
        vcpu_pin, "_threads", lambda pid: [pid, *host.procs[pid].threads()]
    )
    mp.setattr(
        qemu_run, "qemu_binds_numa", _returns(kind.libnuma and not kind.macos)
    )
    tools = {}
    if not kind.macos:
        tools["taskset"] = "/usr/bin/taskset"
        if kind.numactl:
            tools["numactl"] = "/usr/bin/numactl"
        if kind.guest_scope:
            tools["systemd-run"] = "/usr/bin/systemd-run"
    mp.setattr(shutil, "which", lambda name, *a, **k: tools.get(name))
    mp.setattr(qemu_run, "vhost_net_usable", _returns(kind.vhost_net))
    mp.setenv("LTVM_GUEST_SCOPE", "1" if kind.guest_scope else "0")
    mp.setenv("XDG_RUNTIME_DIR", f"/run/user/{UID}")
    mp.setattr(qemu_scope, "_manager_outlives_login", _returns(True))
    mp.setattr(qemu_scope.secrets, "token_hex", lambda n=4: "c0ffee00"[: 2 * n])
    # Sleeping only moves the clock, so a wait that never ends fails at
    # its deadline without taking the time.
    elapsed = [0.0]

    def sleep(seconds: float) -> None:
        elapsed[0] += seconds

    clock = _Proxy(
        time,
        time=_returns(CLOCK),
        time_ns=_returns(CLOCK * 10**9),
        monotonic=lambda: elapsed[0],
        sleep=sleep,
    )
    for mod in (
        admission,
        qemu_run,
        qemu_scope,
        vcpu_pin,
        saved_boot,
        vm_commands,
        vm_create,
        cluster_failover,
        vm_fork,
    ):
        mp.setattr(mod, "time", clock)
    mp.setattr(mem_snapshot, "time", clock)
    # Memory, CPU and share admission read the host's RAM and load.
    for name in ("_memory_shortfall", "_cpu_shortfall", "_share_shortfall"):
        mp.setattr(admission, name, _returns(None))

    # -- the processes QEMU runs as --
    mp.setattr(os, "kill", host._os_kill)
    mp.setattr(
        host_dump,
        "start_watcher",
        lambda vm, offset, prefix: host.note(
            shlex.join(["watcher", vm.name, str(offset), *prefix])
        ),
    )

    # -- QMP --
    mp.setattr(vm_commands, "qmp_execute", host._qmp)
    _everywhere(mp, "qmp_execute", host._qmp)
    mp.setattr(mem_snapshot, "_parallel", _sequential)
    mp.setattr(mem_snapshot_qmp, "run_parallel", _run_sequential)

    _fake_forks(host)

    # -- shmrdmad: one daemon, already running --
    daemon = shmrdma.Daemon(USER, UID, host.shm_dir)
    mp.setattr(shmrdma, "daemon_for", lambda vm, create=False: daemon)
    mp.setattr(shmrdma, "start_for", _returns(None))
    mp.setattr(
        shmrdma, "verify_sockets", lambda vm: shmrdma.vm_sockets(vm, daemon)
    )
    mp.setattr(shmrdma.Daemon, "identity", lambda self: "4141:77")
    mp.setattr(shmrdma_req, "refusal", _returns(None))
    mp.setattr(vm_commands, "_check_shmrdma_socket", _returns(None))

    def bind_to_vfio(bdf: str) -> str:
        host.note(f"vfio bind {bdf}")
        return "mlx5_core"

    mp.setattr(vfio, "bind_to_vfio", bind_to_vfio)

    # -- artifacts: what a build of the target left behind --
    def resolve_os_artifacts(
        os_name: str,
        arch: str = "x86_64",
        kernel: str | None = None,
        variant: str = "base",
    ) -> vm_state.OSArtifacts:
        image, vmlinuz = host.artifacts(os_name, arch)
        return vm_state.OSArtifacts(image, vmlinuz, 2048, arch)

    _everywhere(mp, "resolve_os_artifacts", resolve_os_artifacts)
    _everywhere(
        mp,
        "overlay_backing_file",
        lambda overlay: host.backing.get(str(overlay)),
    )

    # -- the guest: it boots and answers, and nothing is asked of it --
    for name in (
        "provision_vm_ssh",
        "wait_for_ssh",
        "check_layout",
        "_seed_kdump_boot",
        "_check_nic_numa",
        "_check_shmrdma_nics",
        "_check_p2pmem",
        "register_ssh_name",
        "unregister_ssh_name",
    ):
        mp.setattr(vm_commands, name, _returns(None))
    mp.setattr(vm_net, "provision_vm_ssh", _returns(None))
    mp.setattr(Boots, "wait_for", _in_turn)
    mp.setattr(vm_cluster, "_distribute_cluster_hosts", _returns([]))
    mp.setattr(vm_cluster, "uuid", _Proxy(uuid, uuid4=lambda: uuid.UUID(int=1)))
    mp.setattr(vm_cluster, "ThreadPoolExecutor", SerialExecutor)
    mp.setattr(vm_cluster, "as_completed", _as_completed)

    # -- every external command --
    mp.setattr(subprocess, "run", host._run)
    mp.setattr(subprocess, "Popen", host._popen)
    for name in ("check_output", "check_call", "call"):
        mp.setattr(
            subprocess,
            name,
            lambda cmd, *a, **k: (_ for _ in ()).throw(
                AssertionError(f"unstubbed subprocess call: {cmd}")
            ),
        )
    return host
