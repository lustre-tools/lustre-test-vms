"""Host-side crash dumps: QEMU writes the guest's memory when it panics.

A guest booted this way reserves no crashkernel memory and runs no
kdump.  Every VM has ``-device vmcoreinfo`` (qemu_run), through which
the guest kernel publishes its VMCOREINFO, so the dump is a kdump file
crash, drgn and lustre-crash read like one kdump wrote.  QEMU gets two
more things here:

- ``-device pvpanic`` (x86 only: the ISA device, whose ACPI node the
  guest's pvpanic driver binds), so a panic reaches the host at once as
  a GUEST_PANICKED event, and ``-action panic=none`` so QEMU only
  reports it;
- a second QMP socket, held by a watcher process started with QEMU.

The watcher stops the guest on that event, or on "Kernel panic - not
syncing" in the serial console where the guest has no pvpanic driver
(aarch64, or a panic before udev loads the module), writes the dump to
``<VM_DIR>/crash/<vm>/<time>/vmcore`` with a ``vmcore-dmesg.txt`` beside
it, and resets the guest, as kdump's reboot did.  The guest boots with
``panic=PANIC_WAIT``, so with no watcher it still reboots, without a
dump.  ``crash-collect`` and the suite queue take the dumps from there.

``--kdump`` (or ``[crash] kdump = on`` in /etc/ltvm.conf) boots a VM
the old way instead: crashkernel reserved, kdump in the guest.
"""

from __future__ import annotations

import configparser
import contextlib
import json
import os
import re
import select
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import site_config, vm_state, whpx_qmp
from .vm_state import VMInfo

DEFAULT_KDUMP = False

# The guest's panic= timeout.  The watcher stops the guest well within
# it; without a watcher the guest reboots after it, as it did after kdump.
PANIC_WAIT = 20

# In-guest kdump units, masked on the kernel command line of a guest
# that dumps from the host: without crashkernel they only fail.
# kdump-early is SUSE's, which loads the capture kernel from the initrd.
KDUMP_UNITS = ("kdump.service", "kdump-tools.service", "kdump-early.service")

PANIC_MARKER = b"Kernel panic - not syncing"
PANIC_END = b"---[ end Kernel panic"
# What ltvm-power logs before it crashes a node to cut its power
# (FAILURE_MODE=HARD): that panic is a fence, not a crash, so it is not
# dumped and the guest reboots after its own panic timeout.
POWER_OFF = b"ltvm-power: off"
# How long the watcher lets a panic seen on the console finish printing
# before it stops the guest.
CONSOLE_GRACE = 3.0

# Most preferred first.  The raw kdump formats (QEMU 8.2 and later) are
# not flattened, so crash and drgn read them without reassembly.
DUMP_FORMATS = ("kdump-raw-zlib", "kdump-zlib", "elf")
DUMP_TIMEOUT = 1800
VMCORE = "vmcore"
DMESG = "vmcore-dmesg.txt"
META = "host-dump.json"


def crash_root() -> Path:
    """The shared directory of every VM's dumps."""
    return vm_state.VM_DIR / "crash"


# -- settings -----------------------------------------------------------


def site_kdump() -> bool:
    """``[crash] kdump`` in /etc/ltvm.conf, or DEFAULT_KDUMP."""
    try:
        parser = site_config.load()
        return parser.getboolean("crash", "kdump", fallback=DEFAULT_KDUMP)
    except (configparser.Error, ValueError):
        return DEFAULT_KDUMP


def label(value: bool | None) -> str:
    return "default" if value is None else ("on" if value else "off")


def kdump_wanted(vm: VMInfo) -> bool:
    """Whether *vm* boots with in-guest kdump at its next start."""
    return site_kdump() if vm.kdump is None else vm.kdump


def watch_socket(name: str) -> Path:
    return vm_state.SOCKETS / f"{name}.watch.qmp"


def _watch_address(vm: VMInfo) -> Path | whpx_qmp.Address:
    """The watcher's QMP: a Unix socket, or a TCP port of a whpx VM's
    Windows QEMU."""
    if vm.backend:
        from . import whpx

        return whpx.monitor_address(vm, watch=True)
    return watch_socket(vm.name)


def _watch_arg(vm: VMInfo) -> str:
    if vm.backend:
        from . import whpx

        return whpx.monitor_arg(vm, watch=True)
    return f"unix:{watch_socket(vm.name)},server=on,wait=off"


def boot_args(vm: VMInfo) -> str:
    """The panic and crash dump part of the guest kernel command line."""
    if kdump_wanted(vm):
        crashkernel = "512M" if vm.mem >= 2048 else "256M"
        return f"panic=1 crashkernel={crashkernel}"
    masks = " ".join(f"systemd.mask={u}" for u in KDUMP_UNITS)
    return f"panic={PANIC_WAIT} oops=panic {masks}"


def qemu_args(vm: VMInfo) -> list[str]:
    """The QEMU arguments a guest that dumps from the host needs."""
    if kdump_wanted(vm):
        return []
    args = [
        "-qmp",
        _watch_arg(vm),
        "-action",
        "panic=none",
    ]
    if vm.arch in ("", "x86_64"):
        args += ["-device", "pvpanic"]
    return args


def booted_with(vm: VMInfo) -> bool:
    """Whether the running QEMU of *vm* dumps from the host.

    Its command line says (the watcher's QMP socket); where /proc cannot
    (macOS, another user's QEMU), the VM's setting does.
    """
    try:
        argv = Path(f"/proc/{vm.pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return not kdump_wanted(vm)
    if vm.backend:
        return _watch_arg(vm).encode() in argv
    return any(b".watch.qmp," in a for a in argv)


# -- where dumps live ---------------------------------------------------


def _state_root() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(
        Path.home() / ".local" / "state"
    )
    return Path(base) / "ltvm" / "crash"


def dump_roots(name: str) -> list[Path]:
    """Where *name*'s dumps may be: the shared VM directory, or this
    user's state directory where the shared one cannot be written."""
    return [crash_root() / name, _state_root() / name]


def writable_root(name: str) -> Path:
    """The directory this process writes *name*'s dumps to, created."""
    shared = crash_root()
    try:
        shared.mkdir(exist_ok=True)
        st = shared.stat()
        if st.st_uid == os.geteuid() and st.st_mode & 0o1777 != 0o1777:
            # Any user's watcher makes its own VM's directory here,
            # as in the claims directory.
            shared.chmod(st.st_mode & 0o7777 | 0o1777)
        d = shared / name
        d.mkdir(exist_ok=True)
        if os.access(d, os.W_OK):
            return d
    except OSError:
        pass
    d = _state_root() / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def dumps(name: str) -> list[Path]:
    """*name*'s complete dumps, oldest first."""
    found = []
    for root in dump_roots(name):
        try:
            found += [d for d in root.iterdir() if (d / VMCORE).is_file()]
        except OSError:
            continue
    return sorted(found, key=lambda d: (d / VMCORE).stat().st_mtime)


def unreadable(name: str) -> str | None:
    """Why some of *name*'s dumps may be missing from dumps(): a
    directory that cannot be read.  None when all can."""
    for root in dump_roots(name):
        try:
            for d in root.iterdir():
                if d.is_dir():
                    with contextlib.suppress(FileNotFoundError):
                        (d / VMCORE).stat()
        except FileNotFoundError:
            continue
        except OSError as e:
            return str(e)
    return None


def latest(name: str, since: float = 0) -> Path | None:
    """*name*'s newest complete dump written at or after *since*."""
    found = dumps(name)
    if found and (found[-1] / VMCORE).stat().st_mtime >= since:
        return found[-1]
    return None


def remove_all(name: str) -> None:
    """Remove *name*'s dumps (destroy); what cannot be removed stays."""
    for root in dump_roots(name):
        if root.is_dir() and not root.is_symlink():
            shutil.rmtree(root, ignore_errors=True)


def copy_dump(src: Path, dest: Path) -> None:
    """Copy a dump directory's files into *dest*, hard links where the
    file system allows them: a vmcore can be gigabytes."""
    dest.mkdir(parents=True, exist_ok=True)
    for f in src.iterdir():
        if not f.is_file() or f.is_symlink():
            continue
        target = dest / f.name
        target.unlink(missing_ok=True)
        try:
            os.link(f, target)
        except OSError:
            shutil.copy2(f, target)


def watcher_pid(name: str) -> int | None:
    """The pid of *name*'s watcher, None when none runs."""
    for root in dump_roots(name):
        try:
            pid = int((root / "watch.pid").read_text().strip())
            os.kill(pid, 0)
        except PermissionError:
            pass
        except (OSError, ValueError):
            continue
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return pid  # no /proc (macOS): the pid is alive
        if b"ltvm_pkg.host_dump" in cmdline and name.encode() in cmdline:
            return pid
    return None


# -- QMP ----------------------------------------------------------------


class QmpClosed(RuntimeError):
    pass


class Qmp:
    """One QMP connection that keeps the events it reads."""

    def __init__(
        self,
        addr: Path | whpx_qmp.Address,
        timeout: float = 10,
    ) -> None:
        if isinstance(addr, whpx_qmp.Address):
            self.sock = addr.connect(timeout)
        else:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(timeout)
            self.sock.connect(str(addr))
        self.buf = bytearray()
        self.events: list[dict[str, Any]] = []
        try:
            greeting = self._read_frame(timeout)
            if greeting is None or "QMP" not in greeting:
                raise QmpClosed("QMP greeting missing")
            self.execute("qmp_capabilities", timeout=timeout)
        except BaseException:
            self.sock.close()
            raise

    def close(self) -> None:
        self.sock.close()

    def _read_frame(self, timeout: float | None) -> dict[str, Any] | None:
        """The next frame, or None when none came within *timeout*."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while b"\n" not in self.buf:
            wait = None
            if deadline is not None:
                wait = max(0.0, deadline - time.monotonic())
            pending = (
                self.sock.pending()
                if isinstance(self.sock, ssl.SSLSocket)
                else 0
            )
            if not pending and not select.select([self.sock], [], [], wait)[0]:
                return None
            tls = isinstance(self.sock, ssl.SSLSocket)
            previous = self.sock.gettimeout()
            if tls:
                self.sock.settimeout(wait)
            try:
                chunk = self.sock.recv(65536)
            except (ssl.SSLWantReadError, TimeoutError):
                return None
            finally:
                if tls:
                    self.sock.settimeout(previous)
            if not chunk:
                raise QmpClosed("QMP socket closed")
            self.buf.extend(chunk)
        line, _, rest = bytes(self.buf).partition(b"\n")
        self.buf = bytearray(rest)
        return json.loads(line)  # type: ignore[no-any-return]

    def execute(
        self,
        command: str,
        arguments: dict[str, Any] | None = None,
        fds: list[int] | None = None,
        timeout: float = 60,
    ) -> Any:
        request: dict[str, Any] = {"execute": command}
        if arguments:
            request["arguments"] = arguments
        data = json.dumps(request).encode() + b"\n"
        if fds:
            socket.send_fds(self.sock, [data], fds)
        else:
            self.sock.sendall(data)
        deadline = time.monotonic() + timeout
        while True:
            frame = self._read_frame(max(0.0, deadline - time.monotonic()))
            if frame is None:
                raise TimeoutError(f"QMP {command} did not answer")
            if "event" in frame:
                self.events.append(frame)
                continue
            if "error" in frame:
                raise RuntimeError(
                    f"QMP {command}: "
                    f"{frame['error'].get('desc', frame['error'])}"
                )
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


# -- writing a dump -----------------------------------------------------

_UTS_OFFSET = 12
_UTS_LEN = 65
_BLOCK_SIZE_OFFSET = _UTS_OFFSET + 6 * _UTS_LEN + 6 + 16 + 4
_SUB_VMCOREINFO_OFFSET = 32


def fix_kdump_header(path: Path, machine: str) -> None:
    """Fill in the utsname QEMU leaves blank in a kdump file's header.

    libkdumpfile, and so drgn, takes the architecture from it and will
    not open the file without one; crash does not care.  Only for a
    file that is not flattened (the kdump-raw formats).
    """
    with open(path, "r+b") as f:
        head = f.read(_BLOCK_SIZE_OFFSET + 4)
        if head[:8] not in (b"KDUMP   ", b"DISKDUMP"):
            return
        sysname = head[_UTS_OFFSET : _UTS_OFFSET + _UTS_LEN].split(b"\0")[0]
        if sysname == b"Linux":
            return
        (block_size,) = struct.unpack_from("<i", head, _BLOCK_SIZE_OFFSET)
        f.seek(block_size + _SUB_VMCOREINFO_OFFSET)
        vi_off, vi_size = struct.unpack("<QQ", f.read(16))
        release = "unknown"
        if vi_off and vi_size:
            f.seek(vi_off)
            for line in f.read(vi_size).decode("ascii", "replace").split("\n"):
                if line.startswith("OSRELEASE="):
                    release = line.split("=", 1)[1]
        for i, value in ((0, "Linux"), (2, release), (3, "#1"), (4, machine)):
            f.seek(_UTS_OFFSET + i * _UTS_LEN)
            f.write(value.encode()[: _UTS_LEN - 1].ljust(_UTS_LEN, b"\0"))


def write_dump(
    qmp: Qmp, dest: Path, arch: str, staging: Path | None = None
) -> str:
    """Dump the guest's memory to ``dest/vmcore``; return the format.

    QEMU stops the guest while it writes and starts it again only if it
    was running.  The file is opened here and handed to QEMU, so it
    belongs to this user whoever QEMU runs as.  A Windows QEMU takes no
    descriptor: it writes *staging*, on a Windows drive, and the file
    is moved from there.
    """
    caps = qmp.execute("query-dump-guest-memory-capability")
    have = caps.get("formats", []) if isinstance(caps, dict) else []
    fmt = next((f for f in DUMP_FORMATS if f in have), "elf")
    part = dest / f"{VMCORE}.part"
    if staging is not None:
        from . import whpx

        staging.parent.mkdir(parents=True, exist_ok=True)
        staging.unlink(missing_ok=True)
        protocol = f"file:{whpx.win_path(staging)}"
    else:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            qmp.execute("getfd", {"fdname": "ltvm-dump"}, fds=[fd])
        finally:
            os.close(fd)
        protocol = "fd:ltvm-dump"
    qmp.execute(
        "dump-guest-memory",
        {
            "paging": False,
            "protocol": protocol,
            "detach": True,
            "format": fmt,
        },
    )
    deadline = time.monotonic() + DUMP_TIMEOUT
    while True:
        status = qmp.execute("query-dump").get("status")
        if status == "completed":
            break
        if status == "failed":
            (staging or part).unlink(missing_ok=True)
            raise RuntimeError("QEMU reports the dump failed")
        if time.monotonic() > deadline:
            raise RuntimeError(f"dump not done after {DUMP_TIMEOUT}s")
        time.sleep(0.25)
    if staging is not None:
        shutil.move(staging, part)
        # QEMU creates the file read-only, and the copy kept that.
        part.chmod(0o644)
    if fmt.startswith("kdump-raw"):
        fix_kdump_header(part, arch or "x86_64")
    part.rename(dest / VMCORE)
    return fmt


def new_dump_dir(name: str) -> Path:
    root = writable_root(name)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    d = root / stamp
    n = 1
    while d.exists():
        d = root / f"{stamp}.{n}"
        n += 1
    d.mkdir()
    return d


_ESCAPES = re.compile(rb"\x1b(\[[0-9;?]*[A-Za-z]|[()][A-Za-z0-9]|[A-Za-z])|\r")


def write_dmesg(dump_dir: Path, console_tail: bytes) -> None:
    """vmcore-dmesg.txt: the console since the guest last booted.

    Not the log buffer kdump's vmcore-dmesg read out: makedumpfile
    cannot read QEMU's kdump files.  It holds the panic and its trace,
    which the guest prints to the console at any log level.
    """
    (dump_dir / DMESG).write_bytes(_ESCAPES.sub(b"", console_tail))


# -- the watcher --------------------------------------------------------


class Console:
    """The guest's serial console log, followed as it grows."""

    def __init__(self, path: Path, offset: int) -> None:
        self.path = path
        self.offset = offset
        self.boot = offset
        # What has been read and not yet searched by saw()
        self.tail = b""

    def read(self) -> None:
        try:
            with open(self.path, "rb") as f:
                size = os.fstat(f.fileno()).st_size
                if size < self.offset:
                    self.offset = self.boot = 0
                f.seek(self.offset)
                data = f.read(size - self.offset)
        except OSError:
            return
        self.offset += len(data)
        self.tail = (self.tail + data)[-(1 << 16) :]

    def saw(self, marker: bytes) -> bool:
        """Whether *marker* appeared since the last time it was found."""
        self.read()
        found = marker in self.tail
        if found:
            self.tail = self.tail[self.tail.rindex(marker) + len(marker) :]
        return found

    def since_boot(self, limit: int = 1 << 20) -> bytes:
        """The console since the guest last booted, its last *limit*."""
        self.read()
        try:
            with open(self.path, "rb") as f:
                start = max(self.boot, self.offset - limit)
                f.seek(start)
                return f.read(max(0, self.offset - start))
        except OSError:
            return b""

    def rebooted(self) -> None:
        self.read()
        self.boot = self.offset
        self.tail = b""


def _log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def _connect(path: Path | whpx_qmp.Address, wait: float = 30) -> Qmp | None:
    deadline = time.monotonic() + wait
    while True:
        try:
            return Qmp(path)
        except (OSError, QmpClosed):
            if time.monotonic() > deadline:
                return None
            time.sleep(0.2)


def handle_panic(qmp: Qmp, vm: VMInfo, console: Console, how: str) -> None:
    """Stop the guest, dump it, and reset it."""
    try:
        qmp.execute("stop")
        console.read()
        d = new_dump_dir(vm.name)
        _log(f"{vm.name} panicked ({how}); dumping to {d}")
        t0 = time.monotonic()
        try:
            staging = None
            if vm.backend:
                from . import whpx

                staging = whpx.dump_staging(vm)
            fmt = write_dump(qmp, d, vm.arch, staging)
        except Exception:
            shutil.rmtree(d, ignore_errors=True)
            raise
        write_dmesg(d, console.since_boot())
        (d / META).write_text(
            json.dumps(
                {
                    "vm": vm.name,
                    "time": int(time.time()),
                    "trigger": how,
                    "format": fmt,
                    "kernel": vm.kernel,
                    "kver": vm.kver,
                    "seconds": round(time.monotonic() - t0, 1),
                },
                indent=2,
            )
            + "\n"
        )
        _log(f"{vm.name}: dump done in {time.monotonic() - t0:.1f}s")
    except Exception as e:  # noqa: BLE001 - the guest must still reboot
        _log(f"{vm.name}: dump failed: {e}")
    finally:
        try:
            qmp.execute("system_reset")
            qmp.execute("cont")
        except Exception as e:  # noqa: BLE001
            _log(f"{vm.name}: reset failed: {e}")
        console.rebooted()


def watch(name: str, log_offset: int) -> int:
    """Watch *name*'s QEMU for a panic until it exits."""
    vm = VMInfo.load(name)
    root = writable_root(name)
    (root / "watch.pid").write_text(f"{os.getpid()}\n")
    qmp = _connect(_watch_address(vm))
    if qmp is None:
        _log(f"{name}: no QMP at {_watch_address(vm)}; not watching")
        return 1
    console = Console(vm.log_path, log_offset)
    _log(f"{name}: watching QEMU pid {vm.pid}")
    try:
        while True:
            events = qmp.wait_events(0.5)
            how = next(
                (
                    "pvpanic"
                    for e in events
                    if e.get("event") == "GUEST_PANICKED"
                ),
                "",
            )
            if not how and console.saw(PANIC_MARKER):
                # Let the panic finish printing; pvpanic, if the guest
                # has it, arrives meanwhile.
                deadline = time.monotonic() + CONSOLE_GRACE
                how = "console"
                while time.monotonic() < deadline:
                    if any(
                        e.get("event") == "GUEST_PANICKED"
                        for e in qmp.wait_events(0.2)
                    ):
                        how = "pvpanic"
                        break
                    if console.saw(PANIC_END):
                        break
            if how and POWER_OFF in console.since_boot():
                _log(f"{name}: powered off by ltvm-power; not dumped")
                console.rebooted()
            elif how:
                handle_panic(qmp, vm, console, how)
    except (QmpClosed, OSError):
        _log(f"{name}: QEMU exited")
        return 0
    finally:
        qmp.close()


def start_watcher(vm: VMInfo, log_offset: int, prefix: list[str]) -> None:
    """Start *vm*'s watcher in the background; *prefix* puts it in a
    scope of its own, as QEMU's (qemu_run._guest_scope)."""
    try:
        root = writable_root(vm.name)
        log = open(root / "watch.log", "a")
    except OSError as e:
        print(
            f"warning: {vm.name}: cannot start the crash dump watcher: {e}",
            file=sys.stderr,
        )
        return
    pkg_root = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (pkg_root, env.get("PYTHONPATH", "")) if p
    )
    argv = [
        sys.executable,
        "-m",
        "ltvm_pkg.host_dump",
        vm.name,
        str(log_offset),
    ]
    err: OSError | None = None
    with log:
        for cmd in ([*prefix, *argv], argv) if prefix else (argv,):
            try:
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                    env=env,
                    cwd="/",
                )
                return
            except OSError as e:
                err = e
        print(
            f"warning: {vm.name}: cannot start the crash dump watcher: {err}",
            file=sys.stderr,
        )


if __name__ == "__main__":
    sys.exit(watch(sys.argv[1], int(sys.argv[2])))
