"""WHPX backend: guests run as Windows QEMU processes, started from WSL2.

Nested KVM inside WSL2 is slow at what Lustre tests do most (process
creation, page faults, small I/O).  A Windows QEMU on the Windows
Hypervisor Platform runs the same guest one level down.  ltvm itself
stays in WSL:

- QEMU starts through WSL interop as ``qemu-system-x86_64.exe`` for WHPX
  acceleration or ``qemu-system-aarch64.exe`` for TCG. Its Linux-side
  process is a stub named like QEMU, with QEMU's command line
  in /proc, and killing the stub ends the Windows process, so the pid
  ltvm records, ``is_running`` and ``kill_qemu`` work as on Linux.
- The files QEMU opens (root overlay, data disks, base image, kernel)
  live in a store on a Windows drive, reached from WSL under /mnt/<x>
  and named to QEMU as ``X:/...``.  The serial console is QEMU's
  standard output, which ltvm points at the VM's usual log file.
- QMP is TCP on 127.0.0.1; ``VMInfo.socket_path`` is then a small file
  holding ``tcp:HOST:PORT`` rather than a socket (see ``qmp_endpoint``).
- Every guest NIC connects to ltvm-vswitch, one small switch process on
  Windows, so traffic between guests stays there.  One tap on ltvm's
  bridge joins the switch through ltvm-taprelay, which puts the guests
  on the bridge with their usual addresses.

WSL must use mirrored networking, where WSL and Windows share
127.0.0.1.
"""

from __future__ import annotations

import configparser
import contextlib
import csv
import fcntl
import functools
import hashlib
import json
import os
import pwd
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import IO, Any

from . import site_config, vm_state, whpx_qmp
from .host_setup import HOST_CONFIG_DIR, is_wsl2
from .nic_spec import NicSpec
from .priv import SudoUnavailable, ensure_lock_file, invoking_user, sudo_run

BACKEND = "whpx"
MACHINE = "q35"
SNAPSHOT_QUEUE_ENV = "LTVM_WHPX_SNAPSHOT_QUEUE"

DEFAULT_STORE = "/mnt/c/ltvm"
DEFAULT_QEMU = "/mnt/c/Program Files/qemu"
DEFAULT_SWITCH_PORT = 44900
DEFAULT_QMP_BASE = 44000

# ltvm's QEMU for Windows: upstream plus the patches in
# host-config/whpx/qemu (memory returned to Windows, NMI delivery).
# Built and packed by build-qemu.sh there and published as the GitHub
# release qemu-windows-<version>; bump this and the zip's sha256 with a
# new one.
QEMU_VERSION = "11.2.0-5"
_QEMU_SHA256 = (
    "c8628fc5f0c2edd607122326a9ba0d3d17349dd4d7e7a62a5cb4a950450fb91c"
)
_QEMU_ASSET = f"qemu-{QEMU_VERSION}-windows-x86_64.zip"
_QEMU_URL = (
    "https://github.com/lustre-tools/lustre-test-vms/releases/download/"
    f"qemu-windows-{QEMU_VERSION}/{_QEMU_ASSET}"
)
_QEMU_EXE = "qemu-system-x86_64.exe"

# What a guest charges Windows beyond its -m (QEMU itself, firmware,
# device memory), and what a start leaves free for everything else.
GUEST_OVERHEAD_MB = 300
COMMIT_RESERVE_MB = 2048
AVAILABLE_RESERVE_MB = 1024

# The switch link has no segmentation offload, so a large MTU is what
# keeps bulk traffic between guests fast: a 300 MB Lustre write took
# 2.4 s at 1500 and 0.8 s at 64K.
GUEST_MTU = 65521

SOURCES = HOST_CONFIG_DIR / "whpx"
_DRIVE = re.compile(r"^/mnt/([a-z])(/.*)?$")


class WhpxError(RuntimeError):
    pass


def _setting(env: str, key: str, default: str) -> str:
    value = os.environ.get(env)
    if value:
        return value
    parser = configparser.ConfigParser()
    try:
        parser.read(site_config.path())
        return parser.get("whpx", key, fallback=default) or default
    except configparser.Error:
        return default


def site_default() -> bool:
    """Whether new VMs on this host use WHPX unless told otherwise."""
    value = _setting("LTVM_BACKEND", "default", "").strip().lower()
    return value in (BACKEND, "on", "1", "yes", "true")


def store() -> Path:
    return Path(_setting("LTVM_WHPX_STORE", "store", DEFAULT_STORE))


def uses_tcg(arch: str) -> bool:
    return arch == "aarch64"


def accel(*, disable_nesting: bool = False, arch: str = "x86_64") -> str:
    """QEMU's -accel value, including any site or environment options."""
    if uses_tcg(arch):
        return "tcg"
    extra = _setting("LTVM_WHPX_ACCEL_OPTIONS", "accel_options", "")
    options = extra.split(",") if extra else []
    features = qemu_features()
    if "snapshot" in features and not any(
        option.startswith("snapshot=") for option in options
    ):
        options.append("snapshot=auto")
    if (
        "snapshot-pmu" in features
        and os.environ.get(SNAPSHOT_QUEUE_ENV) == "1"
        and not any(
            option.startswith("snapshot-disable-pmu=") for option in options
        )
    ):
        options.append("snapshot-disable-pmu=on")
    if disable_nesting:
        if "nested-virt" not in features:
            raise WhpxError(
                "--disable-nesting requires WHPX QEMU with nested-virt"
            )
        options.append("nested-virt=off")
    return ",".join([BACKEND, *options])


def running_accel(vm: vm_state.VMInfo) -> str:
    """The WHPX options of the Windows QEMU launched through WSL."""
    return _running_arg(vm, b"-accel")


def running_machine(vm: vm_state.VMInfo) -> str:
    return _running_arg(vm, b"-machine")


def _running_arg(vm: vm_state.VMInfo, option: bytes) -> str:
    argv = Path(f"/proc/{vm.pid}/cmdline").read_bytes().split(b"\0")
    try:
        return os.fsdecode(argv[argv.index(option) + 1])
    except (ValueError, IndexError) as e:
        raise WhpxError(
            f"cannot find the running QEMU's {os.fsdecode(option)} option"
        ) from e


def bundled_qemu_dir() -> Path:
    """Where this release of ltvm's QEMU for Windows unpacks."""
    return store() / f"qemu-{QEMU_VERSION}"


def qemu_dir() -> Path:
    """The directory of the QEMU to run: the one the site names, else
    ltvm's own once fetched, else a QEMU installed on Windows."""
    explicit = _setting("LTVM_WHPX_QEMU", "qemu", "")
    if explicit:
        return Path(explicit)
    bundled = bundled_qemu_dir()
    if (bundled / _QEMU_EXE).exists():
        return bundled
    return Path(DEFAULT_QEMU)


def qemu_binary(arch: str = "x86_64") -> str:
    exe = "qemu-system-aarch64.exe" if uses_tcg(arch) else _QEMU_EXE
    return str(qemu_dir() / exe)


def memory_node(vm: vm_state.VMInfo, features: frozenset[str]) -> int:
    return vm.host_node if "win32-numa" in features else -1


def memory_id(vm: vm_state.VMInfo, features: frozenset[str]) -> str:
    if vm.shared_ram or memory_node(vm, features) >= 0:
        return "ram0"
    return "mach-virt.ram" if uses_tcg(vm.arch) else "pc.ram"


def machine(
    vm: vm_state.VMInfo, features: frozenset[str], ram_dir: Path | None = None
) -> str:
    model = "virt,gic-version=max" if uses_tcg(vm.arch) else MACHINE
    if vm.numa_nodes <= 1 and (
        ram_dir is not None or vm.shared_ram or memory_node(vm, features) >= 0
    ):
        model += f",memory-backend={memory_id(vm, features)}"
    return model


def _qemu_marker() -> dict[str, str]:
    try:
        lines = (qemu_dir() / "LTVM-QEMU").read_text().splitlines()
    except (OSError, UnicodeError):
        return {}
    return {
        key.strip(): value.strip()
        for line in lines
        for key, sep, value in (line.partition("="),)
        if sep
    }


def qemu_features() -> frozenset[str]:
    """The ltvm features listed by the selected Windows QEMU."""
    return frozenset(_qemu_marker().get("features", "").split())


def qemu_build_id() -> str:
    return _qemu_marker().get("build-id", "")


def ensure_qemu() -> None:
    """Fetch ltvm's QEMU for Windows into the store, once.

    Not when the site names a QEMU.  If the download fails and Windows
    has a QEMU installed, that one is used, without the features above.
    """
    explicit = _setting("LTVM_WHPX_QEMU", "qemu", "")
    if explicit:
        path = Path(explicit)
        if path.parent == store() and path.name.startswith("qemu-"):
            with _lock("qemu"):
                if not (path / _QEMU_EXE).is_file():
                    raise WhpxError(f"no Windows QEMU in {path}")
                _touch(path)
        return
    dest = bundled_qemu_dir()
    with _lock("qemu"):
        if (dest / _QEMU_EXE).exists():
            _touch(dest)
            return
        try:
            _fetch_qemu(dest)
            _touch(dest)
        except (WhpxError, OSError, zipfile.BadZipFile) as e:
            if not (Path(DEFAULT_QEMU) / _QEMU_EXE).exists():
                raise WhpxError(
                    f"could not fetch ltvm's QEMU for Windows: {e}"
                ) from e
            print(
                f"warning: could not fetch ltvm's QEMU for Windows ({e}); "
                f"using {DEFAULT_QEMU}, which cannot give guest memory "
                f"back to Windows or deliver an NMI",
                file=sys.stderr,
            )
            return


def _fetch_qemu(dest: Path) -> None:
    store().mkdir(parents=True, exist_ok=True)
    archive = store() / f".{_QEMU_ASSET}.{os.getpid()}"
    staging = store() / f".qemu-{QEMU_VERSION}.{os.getpid()}"
    # A mirror, or file:///path for a host without the network; the
    # checksum is checked all the same.
    url = _setting("LTVM_WHPX_QEMU_URL", "qemu_url", _QEMU_URL)
    print(f"Fetching ltvm's QEMU {QEMU_VERSION} for Windows (once)...")
    try:
        try:
            r = subprocess.run(
                ["curl", "-fsSL", "--max-time", "180", url, "-o", str(archive)],
                capture_output=True,
                text=True,
                timeout=185,
            )
        except subprocess.TimeoutExpired as exc:
            raise WhpxError(f"download of {url} timed out") from exc
        if r.returncode != 0:
            raise WhpxError(
                f"download of {url} failed (curl rc={r.returncode})"
            )
        digest = hashlib.sha256()
        with open(archive, "rb") as f:
            while chunk := f.read(1 << 20):
                digest.update(chunk)
        if digest.hexdigest() != _QEMU_SHA256:
            raise WhpxError(
                f"checksum mismatch for {_QEMU_ASSET}: expected "
                f"{_QEMU_SHA256}, got {digest.hexdigest()}"
            )
        with zipfile.ZipFile(archive) as z:
            z.extractall(staging)
        os.replace(staging, dest)
    finally:
        with contextlib.suppress(OSError):
            archive.unlink()
        shutil.rmtree(staging, ignore_errors=True)


def _port(env: str, key: str, default: int) -> int:
    raw = _setting(env, key, str(default))
    try:
        port = int(raw)
    except ValueError:
        return default
    return port if 1024 <= port <= 65000 else default


def switch_port() -> int:
    return _port("LTVM_WHPX_SWITCH_PORT", "switch_port", DEFAULT_SWITCH_PORT)


def qmp_port(vm: Any) -> int:
    """The VM's QMP port: a base plus the last octet of its address.

    ltvm gives every VM on a host its own address in the main subnet,
    so the octet is unique among them.
    """
    port = int(vm.backend_qmp_port)
    if not port:
        base = _port("LTVM_WHPX_QMP_BASE", "qmp_base", DEFAULT_QMP_BASE)
        port = base + int(vm.ip.rsplit(".", 1)[1])
    if not 1 <= port <= 65535 - _WATCH_OFFSET:
        raise WhpxError(f"QMP or crash watcher port out of range for {vm.name}")
    return port


# The crash dump watcher's QMP port is the VM's QMP port plus this.
_WATCH_OFFSET = 300


def watch_port(vm: Any) -> int:
    return qmp_port(vm) + _WATCH_OFFSET


def dump_staging(vm: vm_state.VMInfo) -> Path:
    """Where QEMU writes *vm*'s crash dump before the watcher takes it:
    a Windows QEMU writes to a Windows path, not to a descriptor."""
    return vm.overlay_path.parent.parent / "crash" / f"{vm.name}.vmcore"


def overlays() -> Path:
    return store() / "overlays"


def win_path(path: str | Path) -> str:
    """``/mnt/c/a/b`` as Windows names it, ``C:/a/b``.

    Forward slashes, which Windows and QEMU both take, so the result
    needs no escaping in a QEMU option string.
    """
    m = _DRIVE.match(str(path))
    if not m:
        raise WhpxError(
            f"{path} is not on a Windows drive (/mnt/<letter>/...); "
            f"a Windows QEMU cannot open it"
        )
    return f"{m.group(1).upper()}:{m.group(2) or '/'}"


def on_windows_drive(path: str | Path) -> bool:
    return bool(_DRIVE.match(str(path)))


def host_problem() -> str | None:
    """Why this host cannot run WHPX guests, or None."""
    if not is_wsl2():
        return "the whpx backend needs WSL2"
    mode = networking_mode()
    if mode and mode != "mirrored":
        return (
            f"WSL networking is {mode}. Windows QMP and the switch uplink "
            "listen on Windows 127.0.0.1, which is unreachable from WSL in "
            f"{mode} mode. Set networkingMode=mirrored under [wsl2] in "
            ".wslconfig and restart WSL with wsl --shutdown."
        )
    if not on_windows_drive(store()):
        return (
            f"the whpx store, {store()}, is not on a Windows drive "
            f"(/mnt/<letter>/...)"
        )
    explicit = _setting("LTVM_WHPX_QEMU", "qemu", "")
    if explicit and not Path(qemu_binary()).exists():
        return f"no Windows QEMU at {qemu_binary()} ([whpx] qemu)"
    if not shutil.which("powershell.exe"):
        return "powershell.exe is not on PATH (is WSL interop off?)"
    if not shutil.which("openssl"):
        return "the whpx backend needs openssl for QMP authentication"
    return None


def networking_mode() -> str:
    """WSL's networking mode, or "" when it cannot be read."""
    try:
        r = subprocess.run(
            ["wslinfo", "--networking-mode"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip().lower() if r.returncode == 0 else ""


def shm_problem(
    shmrdma: str, nics: list[NicSpec], numa_nodes: int
) -> str | None:
    """Check the shared-memory options for this Windows QEMU."""
    shared_nics = [nic for nic in nics if nic.on_switch]
    if not shmrdma and not shared_nics:
        return None
    features = qemu_features()
    if "shmrdma" not in features:
        return (
            "the whpx backend has no shmrdma or shmnet with this QEMU: "
            "a build with the shmrdma feature is required for Windows shared RAM"
        )
    sockets = [nic.socket for nic in shared_nics if nic.socket]
    if shmrdma not in ("", "auto"):
        sockets.append(shmrdma)
    for name in sockets:
        if "shmrdma-control" not in features or not _LOCAL_SHM_PIPE.fullmatch(
            name
        ):
            return (
                "WHPX uses a Windows named pipe such as //./pipe/my-daemon "
                "with a matching Windows QEMU bundle; Unix sockets are native only"
            )
    if "shmnet-mq" not in features and any(
        nic.queues > 1 for nic in shared_nics
    ):
        return "this WHPX QEMU supports only one queue pair per shmnet NIC"
    if "shmrdma-regions" not in features and (
        numa_nodes > 1 or any(nic.node is not None for nic in shared_nics)
    ):
        return "WHPX shared-memory devices need a single guest RAM section"
    # The 32 protocol slots include six Q35 low RAM splits, the PCI
    # hole and a shared P2P BAR.
    if numa_nodes > 24:
        return "WHPX shared RAM supports at most 24 guest NUMA nodes"
    return None


def shared_create_problem(
    shmrdma: str, nics: list[NicSpec], numa_nodes: int, dry_run: bool
) -> str | None:
    if problem := host_problem():
        return problem
    if not dry_run:
        try:
            ensure_qemu()
        except WhpxError as exc:
            return str(exc)
    return shm_problem(shmrdma, nics, numa_nodes)


def platform_problem(arch: str) -> str | None:
    if arch not in ("", "x86_64", "aarch64"):
        return f"the whpx backend does not support {arch} guests"
    return None


def disk_problem(disk_dir: str) -> str | None:
    if disk_dir and not on_windows_drive(disk_dir):
        return f"--disk-dir {disk_dir} is not on a Windows drive (/mnt/<letter>/...)"
    return None


def vm_problem(vm: vm_state.VMInfo) -> str | None:
    """Why *vm* cannot be a WHPX guest, or None."""
    from . import p2pmem, whpx_placement

    problem = platform_problem(vm.arch) or disk_problem(vm.disk_dir)
    if problem:
        return problem
    for nic in vm.nics:
        if nic.type == "passthrough":
            return pci_assignment_problem()
        if nic.type not in ("tcp", "softroce", "shmnet", "shmrdma"):
            return f"the whpx backend has no {nic.type} NICs"
    problem = shm_problem(vm.shmrdma, vm.nics, vm.numa_nodes)
    if problem:
        return problem
    if (
        vm.p2pmem
        and p2pmem.rdma_nics(vm.shmrdma, vm.nics)
        and "shmrdma-regions" not in qemu_features()
    ):
        return (
            "--p2pmem with shmrdma needs QEMU support for shared BAR mappings"
        )
    if vm.p2pmem and (
        problem := p2pmem.problem(vm.p2pmem, vm.shmrdma, vm.nics)
    ):
        return problem
    if problem := whpx_placement.host_node_problem(vm.host_node):
        return problem
    if vm.disks_from:
        try:
            owner = vm_state.VMInfo.load(vm.disks_from)
        except (vm_state.VMNotFound, ValueError):
            return None
        if not owner.backend:
            return (
                f"'{owner.name}', whose disks this VM attaches, is not a "
                f"whpx VM: a Windows QEMU and a Linux one cannot share them"
            )
    return None


def qemu_arch_problem(arch: str, features: frozenset[str]) -> str | None:
    if uses_tcg(arch) and (
        "aarch64-tcg" not in features or not Path(qemu_binary(arch)).is_file()
    ):
        return "aarch64 guests require the Windows QEMU bundle with aarch64-tcg"
    return None


def launch_problem(
    vm: vm_state.VMInfo, *, incoming: bool = False
) -> str | None:
    features = qemu_features()
    if problem := qemu_arch_problem(vm.arch, features):
        return problem
    tcg = uses_tcg(vm.arch)
    if vm.disable_nesting and not tcg and "nested-virt" not in features:
        return "--disable-nesting requires ltvm's Windows QEMU with nested-virt support"
    if vm.p2pmem and "ivshmem-plain" not in features:
        return "--p2pmem requires WHPX QEMU with ivshmem-plain"
    if incoming and not tcg and "snapshot" not in features:
        return "its Windows QEMU lacks the snapshot feature"
    if (
        vm.cache_mode in ("none", "directsync")
        and "direct-file-io" not in features
    ):
        return (
            f"cache={vm.cache_mode} needs ltvm's Windows QEMU "
            "with direct-file-io support for the qcow2 root disk"
        )
    return vm_problem(vm)


def qemu_tls_problem() -> str | None:
    """Check for functional GnuTLS support without generating credentials."""
    try:
        r = subprocess.run(
            [
                qemu_binary(),
                "-machine",
                "none",
                "-nodefaults",
                "-display",
                "none",
                "-object",
                "tls-creds-x509,id=ltvm-probe,endpoint=server,dir=NUL",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=_interop_cwd(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"cannot verify Windows QEMU's QMP TLS support: {exc}"
    if "Unable to access credentials NUL/ca-cert.pem" not in r.stderr:
        return (
            "Windows QEMU needs GnuTLS for authenticated QMP: "
            f"{r.stderr.strip() or 'TLS credential probe returned no diagnostic'}"
        )
    return None


def check_snapshot_mode(accel_options: str) -> None:
    """Ask the selected QEMU about WHP capabilities using an empty partition."""
    argv = [
        qemu_binary(),
        "-accel",
        accel_options,
        "-machine",
        MACHINE,
        "-m",
        "32",
        "-display",
        "none",
        "-nodefaults",
        "-no-user-config",
        "-S",
        "-qmp",
        "stdio",
    ]
    with tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
            cwd=_interop_cwd(),
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            stdin, stdout = proc.stdin, proc.stdout
            pending = bytearray()
            deadline = time.monotonic() + 10

            def read() -> dict[str, Any]:
                while b"\n" not in pending:
                    wait = max(0.0, deadline - time.monotonic())
                    if not select.select([stdout], [], [], wait)[0]:
                        raise WhpxError(
                            "Windows QEMU snapshot capability probe timed out"
                        )
                    chunk = os.read(stdout.fileno(), 4096)
                    if not chunk:
                        errors.seek(0)
                        detail = errors.read().decode(errors="replace").strip()
                        raise WhpxError(
                            f"Windows QEMU snapshot capability probe exited: {detail}"
                        )
                    pending.extend(chunk)
                line, _, rest = pending.partition(b"\n")
                pending[:] = rest
                frame = json.loads(line)
                if not isinstance(frame, dict):
                    raise WhpxError("invalid QMP snapshot capability response")
                return frame

            def send(cmd: str, args: dict[str, str] | None = None) -> None:
                frame: dict[str, Any] = {"execute": cmd}
                if args is not None:
                    frame["arguments"] = args
                stdin.write(json.dumps(frame).encode() + b"\n")
                stdin.flush()

            if "QMP" not in read():
                raise WhpxError("Windows QEMU did not return a QMP greeting")
            send("qmp_capabilities")
            if "return" not in read():
                raise WhpxError("Windows QEMU could not negotiate QMP")
            send("qom-get", {"path": "/machine", "property": "whpx-snapshot"})
            if read().get("return") is not True:
                raise WhpxError(
                    "the selected Windows QEMU cannot enable snapshot mode on this host"
                )
            send("quit")
            proc.wait(timeout=5)
        finally:
            _stop_started(proc)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stdin is not None:
                proc.stdin.close()


def network_launch() -> contextlib.AbstractContextManager[None]:
    return _lock(f"network-launch-{switch_port()}")


def pci_assignment_problem() -> str:
    return (
        "--nic passthrough on WHPX requires a VPCI device backend in QEMU. "
        "Assigning a NIC virtual function also requires an SR-IOV NIC "
        "whose Windows driver provisions VFs."
    )


# ── Windows memory ───────────────────────────────────────


@dataclass(frozen=True)
class WindowsMemory:
    commit_free_mb: int
    commit_limit_mb: int
    ram_available_mb: int
    ram_total_mb: int


def windows_memory(*, build_helper: bool = True) -> WindowsMemory | None:
    """Windows commit and physical memory in MiB."""
    try:
        try:
            out = _host_tool("commit", timeout=20, build=build_helper)
        except (WhpxError, subprocess.TimeoutExpired, OSError):
            out = powershell(
                "$o = Get-CimInstance Win32_OperatingSystem; "
                "'{0} {1} {2} {3}' -f $o.FreeVirtualMemory, $o.TotalVirtualMemorySize, "
                "$o.FreePhysicalMemory, $o.TotalVisibleMemorySize",
                timeout=20,
            )
        free, limit, available, total = (int(x) // 1024 for x in out.split())
    except (WhpxError, subprocess.TimeoutExpired, OSError, ValueError):
        return None
    return WindowsMemory(free, limit, available, total)


def _reserve_mb(name: str, default: int) -> int:
    value = _setting(f"LTVM_WHPX_{name.upper()}", name, str(default))
    try:
        reserve = int(value)
        if reserve >= 0:
            return reserve
    except ValueError:
        pass
    print(
        f"warning: [whpx] {name} must be a nonnegative MiB count",
        file=sys.stderr,
    )
    return default


def file_ram_dir(features: frozenset[str] | None = None) -> Path | None:
    value = _setting("LTVM_WHPX_RAM_DIR", "ram_dir", "").strip()
    if not value:
        return None
    if features is None:
        ensure_qemu()
        features = qemu_features()
    if "file-backed-ram" not in features:
        raise WhpxError("[whpx] ram_dir requires QEMU with file-backed-ram")
    path = Path(value).resolve()
    if not on_windows_drive(path) or not path.is_dir():
        raise WhpxError("[whpx] ram_dir must be an existing Windows directory")
    return path


def guest_memory_mb(mem: int, p2p: str, ram_dir: Path | None = None) -> int:
    """The Windows commit charge before the fixed QEMU startup overhead."""
    from . import p2pmem

    return (mem if ram_dir is None else 0) + (
        p2pmem.parse(p2p).size_mb if p2p else 0
    )


def ram_file_bytes(mem: int, guests: int = 1) -> int:
    # Leave one extra MiB per VM for the shared RAM metadata.
    return (mem + guests) << 20


def _commit_check() -> bool:
    return _setting(
        "LTVM_WHPX_COMMIT_CHECK", "commit_check", "on"
    ).lower() not in (
        "off",
        "0",
        "no",
        "false",
    )


def prepare_memory_check() -> None:
    if _commit_check():
        with contextlib.suppress(WhpxError, subprocess.TimeoutExpired, OSError):
            _host_tool_exe(build=True)


def ram_disk_shortfall(path: Path, need: int) -> tuple[str, bool] | None:
    disk = shutil.disk_usage(path)
    if disk.free >= need:
        return None
    return (
        f"{path} has {disk.free >> 20} MiB free; the guest RAM files "
        f"need {need >> 20} MiB",
        disk.total >= need,
    )


def memory_shortfall(
    sizes: list[int],
    *,
    build_helper: bool = True,
    ram_files: tuple[Path, int] | None = None,
) -> tuple[str, bool] | None:
    """The Windows admission failure and whether it can clear."""
    if ram_files is not None:
        path, size_mb = ram_files
        if shortfall := ram_disk_shortfall(
            path, ram_file_bytes(size_mb, len(sizes))
        ):
            return shortfall
    if not _commit_check():
        return None
    memory = windows_memory(build_helper=build_helper)
    if memory is None:
        return ("could not measure Windows commit or available memory", True)
    overhead = len(sizes) * GUEST_OVERHEAD_MB
    need = sum(sizes) + overhead
    reserve = _reserve_mb("commit_reserve_mb", COMMIT_RESERVE_MB)
    if memory.commit_free_mb - need < reserve:
        return (
            f"Windows has {memory.commit_free_mb} MiB of commit free of "
            f"{memory.commit_limit_mb}; requested guests charge about {need} MiB "
            f"and {reserve} MiB are reserved. Stop guests or increase the "
            "Windows page file",
            memory.commit_limit_mb - need >= reserve,
        )
    reserve = _reserve_mb("available_reserve_mb", AVAILABLE_RESERVE_MB)
    physical_need = (
        max(ram_files[1] + sum(sizes), overhead)
        if ram_files is not None
        else overhead
    )
    if memory.ram_available_mb - physical_need < reserve:
        reason = (
            f"allow about {physical_need} MiB for resident guest RAM"
            if ram_files is not None
            else f"allow about {physical_need} MiB for QEMU startup"
        )
        return (
            f"Windows has {memory.ram_available_mb} MiB of RAM available out of "
            f"{memory.ram_total_mb} MiB; {reason} and keep {reserve} MiB "
            "available. Stop guests or close "
            "programs to free Windows RAM",
            memory.ram_total_mb - physical_need >= reserve,
        )
    return None


@functools.cache
def _working_sets() -> dict[int, int]:
    """Working set in MiB of every Windows QEMU, by Windows pid."""
    try:
        r = subprocess.run(
            ["tasklist.exe", "/FO", "CSV", "/NH"]
            + ["/FI", f"IMAGENAME eq {_QEMU_EXE}"],
            capture_output=True,
            text=True,
            timeout=20,
            cwd=_interop_cwd(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    sets: dict[int, int] = {}
    for row in csv.reader(r.stdout.splitlines()):
        if len(row) < 5 or not row[1].isdigit():
            continue
        kb = re.sub(r"\D", "", row[4])
        if kb:
            sets[int(row[1])] = int(kb) // 1024
    return sets


def working_set_mb(vm: Any) -> int | None:
    """The memory *vm*'s QEMU holds on Windows, or None if unknown."""
    return _working_sets().get(vm.backend_pid) if vm.backend_pid else None


# ── QMP over TCP ─────────────────────────────────────────


def qmp_address(path: Path) -> whpx_qmp.Address | None:
    """Resolve a WHPX monitor from the VM's .info beside its socket path."""
    if path.suffix != ".qmp":
        return None
    try:
        text = path.with_suffix(".info").read_text()
    except OSError:
        return None
    vals = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if vals.get("BACKEND") != BACKEND or "IP" not in vals:
        return None
    try:
        port = int(vals.get("BACKEND_QMP_PORT") or 0)
        if not port:
            base = _port("LTVM_WHPX_QMP_BASE", "qmp_base", DEFAULT_QMP_BASE)
            port = base + int(vals["IP"].rsplit(".", 1)[1])
    except (ValueError, IndexError):
        return None
    if not 0 < port <= 65535:
        return None
    creds = whpx_qmp.credentials_path(path, vals.get("BACKEND_QMP_TLS", ""))
    return whpx_qmp.Address(port, creds)


def qmp_endpoint(path: Path) -> tuple[str, int] | None:
    addr = qmp_address(path)
    return ("127.0.0.1", addr.port) if addr else None


def monitor_address(
    vm: vm_state.VMInfo, *, watch: bool = False
) -> whpx_qmp.Address:
    port = watch_port(vm) if watch else qmp_port(vm)
    creds = whpx_qmp.credentials_path(vm.socket_path, vm.backend_qmp_tls)
    return whpx_qmp.Address(port, creds)


def monitor_arg(vm: vm_state.VMInfo, *, watch: bool = False) -> str:
    addr = monitor_address(vm, watch=watch)
    secure = ",tls-creds=ltvm-qmp" if addr.credentials is not None else ""
    return f"tcp:127.0.0.1:{addr.port},server=on,wait=off{secure}"


@contextlib.contextmanager
def qmp_credentials(vm: vm_state.VMInfo) -> Iterator[str]:
    previous = vm.backend_qmp_tls
    previous_port = vm.backend_qmp_port
    port = qmp_port(vm)
    try:
        path = whpx_qmp.create_credentials(vm.socket_path)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise WhpxError(f"creating QMP credentials: {exc}") from exc
    vm.backend_qmp_tls = path.name
    vm.backend_qmp_port = port
    try:
        try:
            arg = whpx_qmp.object_arg(path)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise WhpxError(
                f"preparing QMP credentials for Windows: {exc}"
            ) from exc
        yield arg
    except BaseException:
        vm.backend_qmp_tls = previous
        vm.backend_qmp_port = previous_port
        whpx_qmp.remove_credentials(vm.socket_path, path.name)
        raise
    else:
        try:
            whpx_qmp.remove_credentials(vm.socket_path, previous)
        except (
            OSError,
            SudoUnavailable,
            subprocess.SubprocessError,
            ValueError,
        ) as exc:
            print(
                f"warning: could not remove previous QMP credentials for {vm.name}: {exc}",
                file=sys.stderr,
            )


def _listening(port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


# ── the store: images, kernels ───────────────────────────


@contextlib.contextmanager
def _lock(name: str) -> Iterator[None]:
    """Serialise work on the store between ltvm processes.

    The lock file is in VM_DIR: flock is not dependable on a Windows
    drive.
    """
    path = vm_state.VM_DIR / f".whpx-{name}.lock"
    ensure_lock_file(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _cache_name(src: Path, suffix: str = "", *, legacy: bool = False) -> str:
    st = src.stat()
    key = f"{src.name}-{st.st_size}-{st.st_mtime_ns}"
    if not legacy:
        identity = hashlib.sha256(os.fsencode(src.resolve())).hexdigest()[:24]
        key = f"{key}-{identity}"
    return key + suffix


def cached_image(image: str | Path) -> Path:
    """A qcow2 copy of base image *image* in the store, made once.

    The copy is qcow2 because a raw base image is sparse and a plain
    file on NTFS is not.  A rebuilt image has a new size or mtime, so
    it gets a new copy and VMs on the old one keep theirs.
    """
    src = Path(os.path.realpath(image))
    dst = store() / "images" / _cache_name(src, ".qcow2")
    key = hashlib.sha256(os.fsencode(str(dst.resolve()).casefold())).hexdigest()
    with _lock(f"image-{key[:24]}"):
        with _lock("images"):
            if dst.exists():
                _touch(dst)
                return dst
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + f".tmp{os.getpid()}")
        try:
            print(f"Copying {src.name} to the whpx store (once per image)...")
            r = subprocess.run(
                [
                    vm_state.QEMU_IMG,
                    "convert",
                    "-f",
                    "raw",
                    "-O",
                    "qcow2",
                    str(src),
                    str(tmp),
                ],
                capture_output=True,
                text=True,
            )
            if r.returncode != 0:
                raise WhpxError(
                    f"copying {src} to {dst.parent} failed: "
                    f"{(r.stderr or r.stdout).strip()}"
                )
            with _lock("images"):
                # A launcher from an older checkout may have filled the cache.
                if not dst.exists():
                    os.replace(tmp, dst)
                _touch(dst)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
    return dst


def cached_kernel(kernel: str | Path) -> Path:
    """A copy of *kernel* in the store, made once per build of it."""
    src = Path(os.path.realpath(kernel))
    dst = store() / "kernels" / _cache_name(src)
    with _lock("kernels"):
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + f".tmp{os.getpid()}")
            try:
                shutil.copyfile(src, tmp)
                os.replace(tmp, dst)
            finally:
                tmp.unlink(missing_ok=True)
        _touch(dst)
    return dst


def _used_mark(path: Path) -> Path:
    return path.with_name(f".used-{path.name}")


def _touch(path: Path) -> None:
    """Mark a store copy as just used (see prune_store).  In a file
    beside it: a VM's image identity includes the copy's own mtime."""
    with contextlib.suppress(OSError):
        _used_mark(path).touch()


# A copy used this recently is kept even with nothing naming it: a
# create touches the image copy, then makes the overlay that names it.
_PRUNE_GRACE_S = 3600


@dataclass(frozen=True)
class StorePrune:
    path: Path
    bytes: int
    age_days: float
    error: str = ""


def _unused_store_copies(
    now: float, older_than_days: float
) -> list[StorePrune]:
    from .image_store import overlay_backing_file
    from .qemu_run import is_running

    root = store()
    images: set[str] = set()
    kernels: set[str] | None = set()
    running = False
    roots = set(overlays().glob("*.qcow2"))
    for name in vm_state.VMInfo.all_names():
        try:
            vm = vm_state.VMInfo.load(name)
        except vm_state.VMNotFound:
            continue
        except (OSError, ValueError):
            return []
        if not vm.backend:
            continue
        if vm.overlay_path.exists():
            roots.add(vm.overlay_path)
        running = running or is_running(vm)
        try:
            if kernels is not None:
                src = Path(os.path.realpath(vm.kernel))
                kernels.add(str(root / "kernels" / _cache_name(src)))
                kernels.add(
                    str(root / "kernels" / _cache_name(src, legacy=True))
                )
        except OSError:
            # Its kernel is gone, so its copy cannot be named: keep all.
            kernels = None

    doomed: list[Path] = []
    for overlay in roots:
        backing = overlay_backing_file(overlay)
        if backing is None:
            break
        images.add(os.path.realpath(backing))
    else:
        doomed.extend(
            p
            for p in (root / "images").glob("*.qcow2")
            if not p.name.startswith(".") and os.path.realpath(p) not in images
        )
    if kernels is not None and (root / "kernels").is_dir():
        doomed.extend(
            p
            for p in (root / "kernels").iterdir()
            if not p.name.startswith(".") and str(p) not in kernels
        )
    if not running:
        keep_qemu = {bundled_qemu_dir().resolve(), qemu_dir().resolve()}
        doomed.extend(
            p
            for p in root.glob("qemu-*")
            if p.is_dir()
            and not p.is_symlink()
            and p.resolve() not in keep_qemu
        )
    candidates = []
    for path in doomed:
        try:
            used = path.stat().st_mtime
        except OSError:
            continue
        with contextlib.suppress(OSError):
            used = max(used, _used_mark(path).stat().st_mtime)
        age = now - used
        if age <= max(_PRUNE_GRACE_S, older_than_days * 86400):
            continue
        files = (
            path.rglob("*")
            if path.is_dir() and not path.is_symlink()
            else [path]
        )
        size = 0
        for file in files:
            with contextlib.suppress(OSError):
                if file.is_file() and not file.is_symlink():
                    size += file.stat().st_blocks * 512
        candidates.append(StorePrune(path, size, age / 86400))
    return candidates


def clean_store(
    *, apply: bool, older_than_days: float = 0, now: float | None = None
) -> list[StorePrune]:
    """List unused store copies, or recheck and remove them under locks."""
    if not store().is_dir():
        return []
    now = time.time() if now is None else now
    if not apply:
        return _unused_store_copies(now, older_than_days)
    results = []
    with _lock("images"), _lock("kernels"), _lock("qemu"):
        for entry in _unused_store_copies(now, older_than_days):
            path = entry.path
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except OSError as exc:
                results.append(
                    StorePrune(path, entry.bytes, entry.age_days, str(exc))
                )
                continue
            with contextlib.suppress(OSError):
                _used_mark(path).unlink(missing_ok=True)
            results.append(entry)
    return results


def prune_store(now: float | None = None) -> list[Path]:
    return [
        entry.path
        for entry in clean_store(apply=True, now=now)
        if not entry.error
    ]


def backing_ref(vm: Any, image: str) -> str:
    """How *vm*'s overlay names base image *image*: relative to itself.

    WSL (qemu-img, ltvm's own checks) and the Windows QEMU see the
    store under different absolute names; a relative one serves both.
    """
    return os.path.relpath(image, vm.overlay_path.parent)


def make_sparse(path: Path) -> None:
    """Mark *path* sparse, so an unwritten data disk takes no space."""
    subprocess.run(
        ["fsutil.exe", "sparse", "setflag", win_path(path).replace("/", "\\")],
        capture_output=True,
        cwd=_interop_cwd(),
    )


def _interop_cwd() -> str:
    """A directory Windows can use as a working directory."""
    root = store()
    return str(root) if root.is_dir() else "/mnt/c"


# ── PowerShell, fast cores ───────────────────────────────


def powershell(script: str, timeout: float = 60) -> str:
    r = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=_interop_cwd(),
    )
    if r.returncode != 0:
        raise WhpxError(
            f"powershell failed (rc={r.returncode}): "
            f"{(r.stderr or r.stdout).strip()[:500]}"
        )
    return r.stdout.replace("\r", "")


def fast_core_mask() -> int:
    """The group 0 performance-core mask for single-group Windows hosts."""
    from . import whpx_placement

    if _setting("LTVM_WHPX_PIN", "pin", "auto").strip().lower() in (
        "off",
        "0",
        "no",
        "false",
    ):
        return 0
    try:
        _, cpus = whpx_placement.topology()
    except (WhpxError, subprocess.TimeoutExpired, OSError) as e:
        print(f"warning: could not read the CPU classes: {e}", file=sys.stderr)
        return 0
    if {cpu.group for cpu in cpus} != {0}:
        return 0
    classes = {cpu.efficiency for cpu in cpus}
    if len(classes) < 2:
        return 0
    best = max(classes)
    return sum(1 << cpu.index for cpu in cpus if cpu.efficiency == best)


def pin_switch(name: str) -> None:
    mask = fast_core_mask()
    if not mask:
        return
    try:
        powershell(
            f"Get-Process -Name '{name}' | ForEach-Object {{ "
            f"$_.ProcessorAffinity = [IntPtr][BitConverter]::ToInt64("
            f"[BitConverter]::GetBytes([uint64]{mask}), 0) }}"
        )
    except (WhpxError, subprocess.TimeoutExpired, OSError) as e:
        print(
            f"warning: could not pin the switch to the fast cores: {e}",
            file=sys.stderr,
        )


def pin_vm(vm: Any) -> None:
    from . import whpx_placement

    mask = fast_core_mask()
    if mask:
        try:
            whpx_placement.set_process_affinity(vm.backend_pid, mask)
        except (WhpxError, subprocess.TimeoutExpired, OSError) as e:
            print(
                f"warning: {vm.name}: could not pin to the fast cores: {e}",
                file=sys.stderr,
            )


# ── the switch and its uplink ────────────────────────────


def _bin() -> Path:
    return store() / "bin"


def _host_tool_exe(*, build: bool) -> Path:
    source = (SOURCES / "ltvm-whpx-host.cs").read_bytes()
    digest = hashlib.sha256(source).hexdigest()[:16]
    exe = _bin() / f"ltvm-whpx-host-{digest}.exe"
    if not exe.exists():
        if not build:
            raise WhpxError("the Windows host helper is unavailable")
        with _lock("host-tool"):
            if not exe.exists():
                exe.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=exe.parent) as work:
                    cs = Path(work) / "ltvm-whpx-host.cs"
                    cs.write_bytes(source)
                    tmp = Path(work) / exe.name
                    code = win_path(cs.resolve()).replace("'", "''")
                    output = win_path(tmp.resolve()).replace("'", "''")
                    powershell(
                        f"Add-Type -Path '{code}' -OutputAssembly '{output}' "
                        "-OutputType ConsoleApplication",
                        timeout=120,
                    )
                    os.replace(tmp, exe)
    return exe


def _host_tool(
    *args: str, timeout: float | None = None, build: bool = True
) -> str:
    exe = _host_tool_exe(build=build)
    result = subprocess.run(
        [str(exe), *args],
        cwd=_interop_cwd(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode:
        raise WhpxError(
            result.stderr.strip() or f"exit status {result.returncode}"
        )
    return result.stdout


def copy_snapshot_disk(source: Path, destination: Path) -> bool:
    """Use Windows file I/O when both paths refer to Windows files."""
    try:
        src = win_path(source.resolve())
        dst = win_path(destination.resolve())
        _host_tool("copy", src, dst)
    except (WhpxError, subprocess.TimeoutExpired, OSError):
        return False
    return True


def build_switch(port: int) -> Path:
    """ltvm-vswitch.exe, compiled by the C# compiler Windows ships."""
    source = SOURCES / "ltvm-vswitch.cs"
    version = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
    exe = _bin() / f"ltvm-vswitch-{port}-{version}.exe"
    if exe.exists():
        return exe
    _bin().mkdir(parents=True, exist_ok=True)
    cs = exe.with_suffix(f".{os.getpid()}.cs")
    tmp = cs.with_suffix(".exe")
    try:
        shutil.copyfile(source, cs)
        input_path = win_path(cs).replace("'", "''")
        output_path = win_path(tmp).replace("'", "''")
        powershell(
            f"Add-Type -Path '{input_path}' -OutputAssembly '{output_path}' "
            f"-OutputType ConsoleApplication",
            timeout=120,
        )
        if not tmp.exists():
            raise WhpxError("compiling ltvm-vswitch produced no executable")
        os.replace(tmp, exe)
    finally:
        cs.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
    return exe


def _relay_exe() -> Path:
    version = hashlib.sha256(
        (SOURCES / "ltvm-taprelay.c").read_bytes()
    ).hexdigest()[:16]
    return _bin() / f"ltvm-taprelay-{version}"


def relay_build_problem() -> str | None:
    if _relay_exe().is_file():
        return None
    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc:
        return "building the WHPX relay needs a C compiler"
    try:
        r = subprocess.run(
            [cc, "-x", "c", "-", "-o", os.devnull, "-lcrypto"],
            input=(
                "#include <openssl/crypto.h>\n"
                "int main(void) { return OpenSSL_version_num() == 0; }\n"
            ),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not check the WHPX relay compiler: {exc}"
    if r.returncode:
        return "building the WHPX relay needs OpenSSL development headers and libcrypto"
    return None


def build_relay() -> Path:
    source = SOURCES / "ltvm-taprelay.c"
    relay = _relay_exe()
    if relay.exists():
        return relay
    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc:
        raise WhpxError(
            "the whpx backend needs a C compiler to build ltvm-taprelay "
            "(apt install gcc)"
        )
    _bin().mkdir(parents=True, exist_ok=True)
    tmp = relay.with_suffix(f".{os.getpid()}")
    try:
        r = subprocess.run(
            [cc, "-O2", "-pthread", "-o", str(tmp), str(source), "-lcrypto"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if r.returncode != 0:
            raise WhpxError(
                f"building ltvm-taprelay failed (it needs OpenSSL development "
                f"headers and libcrypto): {r.stderr.strip()}"
            )
        os.replace(tmp, relay)
    finally:
        tmp.unlink(missing_ok=True)
    return relay


def _store_helper_user() -> pwd.struct_passwd | None:
    from .rootless import sudo_user

    if os.geteuid() != 0:
        return None
    user = sudo_user()
    if user is None or user.pw_uid == 0:
        raise WhpxError(
            "WHPX helpers require an unprivileged ltvm user. "
            "Run ltvm from that user's account."
        )
    return user


def _detached(argv: list[str], log: Path) -> subprocess.Popen[bytes]:
    user = _store_helper_user()
    credentials: dict[str, Any] = {}
    if user is not None:
        credentials = {
            "user": user.pw_uid,
            "group": user.pw_gid,
            "extra_groups": os.getgrouplist(user.pw_name, user.pw_gid),
        }
    with open(log, "ab") as out:
        return subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            start_new_session=True,
            cwd=_interop_cwd(),
            **credentials,
        )


_LOCAL_SHM_PIPE = re.compile(r"//\./pipe/([a-zA-Z0-9_.-]{1,90})")


def shmrdma_pipe(external: str = "") -> str:
    """The Windows name of a daemon, including an explicitly chosen pipe."""
    if external:
        match = _LOCAL_SHM_PIPE.fullmatch(external)
        if not match:
            raise WhpxError("expected a local Windows pipe, //./pipe/NAME")
        name = match[1]
    else:
        owner = invoking_user()
        user = owner[0] if owner else str(os.getuid())
        exe = qemu_dir() / "shmrdmad.exe"
        identity = hashlib.sha256(
            os.fsencode(f"{user}/{exe.resolve()}")
        ).hexdigest()[:24]
        name = f"ltvm-shmrdma-{identity}"
    return rf"\\.\pipe\{name}"


def shmrdma_request(exe: Path, pipe: str, line: str, timeout: float) -> str:
    """Send a link command using the Windows daemon's client."""
    try:
        result = subprocess.run(
            [str(exe), "--control", pipe, line],
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=_interop_cwd(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WhpxError(f"Windows shmrdmad request failed: {exc}") from exc
    if result.returncode:
        raise WhpxError(f"cannot reach the Windows shmrdmad at {pipe}")
    return result.stdout


def ensure_shmrdmad(external: str = "") -> tuple[str, int]:
    """Start the default daemon or find the selected Windows daemon."""
    exe = qemu_dir() / "shmrdmad.exe"
    if not exe.is_file():
        raise WhpxError(f"the Windows QEMU bundle is missing {exe.name}")
    pipe = shmrdma_pipe(external)
    name = pipe.rsplit("\\", 1)[1]
    log = store() / "log" / f"{name}.log"

    def probe() -> int:
        result = subprocess.run(
            [str(exe), "--probe", pipe],
            capture_output=True,
            text=True,
            timeout=5,
            cwd=_interop_cwd(),
        )
        return int(result.stdout) if result.returncode == 0 else 0

    try:
        if external:
            pid = probe()
            if not pid:
                raise WhpxError(
                    f"no matching Windows shmrdmad listening at {external}"
                )
            return pipe, pid
        with _lock(name):
            pid = probe()
            if pid:
                return pipe, pid
            log.parent.mkdir(parents=True, exist_ok=True)
            daemon = _detached([str(exe), pipe], log)
            deadline = time.monotonic() + 5
            while daemon.poll() is None and time.monotonic() < deadline:
                pid = probe()
                if pid:
                    return pipe, pid
                time.sleep(0.05)
            if daemon.poll() is None:
                daemon.kill()
                daemon.wait()
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise WhpxError(f"could not start Windows shmrdmad: {exc}") from exc
    raise WhpxError(f"Windows shmrdmad did not open its pipe; see {log}")


def _network_revision() -> str:
    sha = hashlib.sha256((SOURCES / "ltvm-vswitch.cs").read_bytes())
    sha.update((SOURCES / "ltvm-taprelay.c").read_bytes())
    return sha.hexdigest()[:16]


def _relay_running(port: int, revision: str = "") -> bool:
    suffix = f"-{revision}" if revision else ""
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(f"\0ltvm-whpx-relay-{port}{suffix}")
        except OSError:
            return False
    return True


def _uplink_up(port: int, tap: Path, revision: str) -> bool:
    """The relay publishes readiness only after authenticating its switch."""
    if not _relay_running(port, revision):
        return False
    try:
        carrier = (tap / "carrier").read_text()
    except OSError:
        return False
    return carrier.strip() == "1"


def _guest_socket(port: int) -> Path:
    return _bin() / f"switch-{port}" / "s"


def _switch_process(port: int) -> tuple[int, str] | None:
    """Windows PID and command line for an ltvm switch listening here."""
    lines = powershell(
        f"Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort {port} "
        "-State Listen -ErrorAction SilentlyContinue | ForEach-Object { "
        '$p = Get-CimInstance Win32_Process -Filter "ProcessId=$($_.OwningProcess)"; '
        'if ($p.ExecutablePath) { "$($p.ProcessId)|$($p.ExecutablePath)|$($p.CommandLine)" } }'
    )
    directory = PureWindowsPath(win_path(_bin().resolve()))
    for line in lines.splitlines():
        pid, executable, command = line.split("|", 2)
        path = PureWindowsPath(executable)
        if path.parent == directory and (
            path.name == "ltvm-vswitch.exe"
            or re.fullmatch(
                rf"ltvm-vswitch-{port}-[0-9a-f]{{16}}\.exe", path.name
            )
        ):
            return int(pid), command
    return None


def _relay_process(port: int) -> tuple[int, list[str]] | None:
    directory = _bin().resolve()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            args = (
                os.fsdecode((proc / "cmdline").read_bytes())
                .rstrip("\0")
                .split("\0")
            )
        except OSError:
            continue
        if len(args) < 3 or args[2] != str(port):
            continue
        executable = Path(args[0])
        if (
            executable.parent.resolve() == directory
            and (
                executable.name == "ltvm-taprelay"
                or re.fullmatch(r"ltvm-taprelay-[0-9a-f]{16}", executable.name)
            )
            and args[1] in ("ltvm-whpx0", f"ltvm-whpx{port}")
        ):
            return int(proc.name), args
    return None


def _relay_is_privileged(pid: int) -> bool:
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("Uid:"):
            return "0" in line.split()[1:]
    raise WhpxError(f"cannot read the uid of WHPX relay process {pid}")


def _network_guests(port: int) -> tuple[list[str], list[str], list[str]]:
    """Running guests with TCP, Unix sockets or an unknown transport."""
    from .qemu_run import is_running

    tcp: list[str] = []
    unix: list[str] = []
    unknown: list[str] = []
    for name in vm_state.VMInfo.all_names():
        try:
            vm = vm_state.VMInfo.load(name)
        except PermissionError:
            unknown.append(name)
            continue
        except (vm_state.VMNotFound, OSError, ValueError):
            continue
        if vm.backend != BACKEND or not is_running(vm):
            continue
        try:
            argv = os.fsdecode(Path(f"/proc/{vm.pid}/cmdline").read_bytes())
        except OSError:
            unknown.append(name)
            continue
        tcp_ports = re.findall(r"addr\.port=(\d+),", argv)
        unix_ports = re.findall(r"/switch-(\d+)/", argv)
        if str(port) in tcp_ports:
            tcp.append(name)
        elif str(port) in unix_ports:
            unix.append(name)
        elif not (tcp_ports or unix_ports):
            unknown.append(name)
    return tcp, unix, unknown


def network_busy(port: int) -> bool:
    return any(_network_guests(port))


def _previous_uplink(port: int, relay: tuple[int, list[str]] | None) -> bool:
    if relay is None:
        return False
    pid, args = relay
    tap = Path("/sys/class/net") / args[1]
    if len(args) >= 5:
        return _uplink_up(port, tap, args[-1])
    try:
        if (tap / "carrier").read_text().strip() != "1":
            return False
        links = Path(f"/proc/{pid}/fd").iterdir()
        inodes = set()
        for fd in links:
            with contextlib.suppress(FileNotFoundError):
                link = os.readlink(fd)
                if link.startswith("socket:["):
                    inodes.add(link[8:-1])
        peer = f"0100007F:{port:04X}"
        for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
            fields = line.split()
            if fields[2] == peer and fields[3] == "01" and fields[9] in inodes:
                return True
    except OSError:
        return False
    return False


def _stop_previous_network(
    port: int,
    switch: tuple[int, str] | None,
    relay: tuple[int, list[str]] | None,
) -> None:
    if relay is not None:
        pid, _args = relay
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            sudo_run(["kill", "-TERM", str(pid)], quiet=True)
    if switch is not None:
        pid, _command = switch
        powershell(f"Stop-Process -Id {pid} -Force -ErrorAction Stop")
    deadline = time.monotonic() + 3
    while _listening(port, timeout=0.1) or _relay_running(port):
        if time.monotonic() >= deadline:
            raise WhpxError(
                f"the previous switch or relay on port {port} did not stop"
            )
        time.sleep(0.05)


def _set_uplink_tap(tap: Path) -> None:
    if not tap.exists():
        group = vm_state.VM_DIR.stat().st_gid
        sudo_run(
            [
                "ip",
                "tuntap",
                "add",
                "dev",
                tap.name,
                "mode",
                "tap",
                "group",
                str(group),
            ],
            quiet=True,
        )
    sudo_run(
        [
            "ip",
            "link",
            "set",
            tap.name,
            "mtu",
            str(GUEST_MTU),
            "master",
            vm_state.BRIDGE,
            "up",
        ],
        quiet=True,
    )


def _stop_started(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def _restore_legacy_network(
    port: int,
    switch: tuple[int, str] | None,
    relay: tuple[int, list[str]] | None,
    tap: Path,
) -> None:
    exe = _bin() / "ltvm-vswitch.exe"
    helper = _bin() / "ltvm-taprelay"
    for existing, path in ((switch, exe), (relay, helper)):
        if existing is None and not path.is_file():
            raise WhpxError(f"the original helper {path} is missing")
    logs = store() / "log"
    logs.mkdir(parents=True, exist_ok=True)
    started = []
    try:
        if switch is None:
            started.append(
                _detached([str(exe), str(port)], logs / f"vswitch-{port}.log")
            )
        if relay is None:
            _set_uplink_tap(tap)
            args = [str(helper), tap.name, str(port)]
            child = _detached(args, logs / f"taprelay-{port}.log")
            started.append(child)
            relay = (child.pid, args)
        deadline = time.monotonic() + 5
        while not _previous_uplink(port, relay):
            if (
                any(proc.poll() is not None for proc in started)
                or time.monotonic() >= deadline
            ):
                raise WhpxError(
                    f"the old switch or relay on port {port} did not recover; see {logs}"
                )
            time.sleep(0.1)
    except BaseException:
        for proc in reversed(started):
            _stop_started(proc)
        raise


def _relay_key(port: int) -> Path:
    path = vm_state.VM_DIR / f".whpx-uplink-{port}.key"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    except FileExistsError:
        if path.is_symlink() or path.stat().st_mode & 0o037:
            raise WhpxError(f"{path} must be private to the ltvm group")
    else:
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(os.urandom(32))
        except OSError:
            path.unlink()
            raise
    return path


def network_upgrade_pending() -> bool:
    port = switch_port()
    revision = _network_revision()
    tap = Path("/sys/class/net") / f"ltvm-whpx{port}"
    if not network_busy(port) or _uplink_up(port, tap, revision):
        return False
    try:
        existing = _switch_process(port) if _listening(port) else None
    except (OSError, subprocess.SubprocessError, WhpxError):
        return False
    return existing is not None and not existing[1].rstrip('"').endswith(
        f" {revision}"
    )


def ensure_network() -> str | None:
    """Start the switch and its uplink to ltvm's bridge, if not running."""
    _store_helper_user()
    port = switch_port()
    revision = _network_revision()
    tap = Path("/sys/class/net") / f"ltvm-whpx{port}"
    with _lock(f"net-{port}"):
        guest = _guest_socket(port)
        guest_win = win_path(guest)
        if len(guest_win.encode("utf-8")) >= 108:
            raise WhpxError(
                f"Windows guest socket path is too long: {guest_win}"
            )
        relay = _relay_process(port)
        if relay is not None and _relay_is_privileged(relay[0]):
            raise WhpxError(
                f"stop the existing root-run WHPX relay on port {port} "
                "before starting guests with an unprivileged relay"
            )
        if guest.exists() and _uplink_up(port, tap, revision):
            if relay is None:
                raise WhpxError(
                    f"cannot identify the WHPX relay on port {port}"
                )
            return guest_win
        listening = _listening(port)
        existing = _switch_process(port) if listening else None
        if listening and existing is None:
            raise WhpxError(
                f"another service owns switch port 127.0.0.1:{port}"
            )
        tcp, unix, unknown = _network_guests(port)
        if existing is None or not existing[1].rstrip('"').endswith(
            f" {revision}"
        ):
            legacy_switch = existing is not None and guest_win not in existing[
                1
            ].replace("\\", "/")
            legacy_relay = relay is not None and len(relay[1]) == 3
            if tcp and not (unix or unknown):
                if (existing is not None and not legacy_switch) or (
                    relay is not None and not legacy_relay
                ):
                    raise WhpxError(
                        f"running guests {', '.join(tcp)} need their old TCP switch "
                        f"on port {port}, which now has an incompatible helper"
                    )
                try:
                    _restore_legacy_network(port, existing, relay, tap)
                except (WhpxError, OSError, subprocess.SubprocessError) as exc:
                    raise WhpxError(
                        f"cannot recover the old TCP switch for {', '.join(tcp)}: {exc}"
                    ) from exc
                return None
            if tcp or unknown or (unix and legacy_switch):
                if existing is not None and _previous_uplink(port, relay):
                    return None if legacy_switch else guest_win
                raise WhpxError(
                    f"cannot replace the switch on port {port} while "
                    f"{', '.join(tcp + unknown + unix)} may need its old transport"
                )
            if unix and existing is not None:
                if not _previous_uplink(port, relay):
                    raise WhpxError(
                        f"the running switch on port {port} has no connected relay"
                    )
                return guest_win
            if existing is not None or (
                relay is not None and relay[1][-1] != revision
            ):
                previous = (existing, relay)
            else:
                previous = None
        else:
            previous = None
        try:
            key = _relay_key(port)
            key_win = whpx_qmp.wsl_unc_path(key)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise WhpxError(f"preparing the relay key: {exc}") from exc
        logs = store() / "log"
        logs.mkdir(parents=True, exist_ok=True)
        switch_log = logs / f"vswitch-{port}.log"
        relay_log = logs / f"taprelay-{port}.log"
        switch_exe = build_switch(port) if not listening or previous else None
        relay_exe = (
            build_relay() if previous or not _relay_running(port) else None
        )
        if relay_exe is None and relay is None:
            raise WhpxError(f"cannot identify the WHPX relay on port {port}")
        if previous:
            _stop_previous_network(port, *previous)
        started = []
        try:
            if switch_exe is not None:
                switch = _detached(
                    [str(switch_exe), str(port), guest_win, key_win, revision],
                    switch_log,
                )
                started.append(switch)
                deadline = time.monotonic() + 10
                while not (guest.exists() and _listening(port)):
                    if switch.poll() is not None or time.monotonic() > deadline:
                        raise WhpxError(
                            f"ltvm-vswitch did not start listening on "
                            f"127.0.0.1:{port}; see {switch_log}"
                        )
                    time.sleep(0.2)
                pin_switch(switch_exe.stem)
            elif not guest.exists():
                raise WhpxError(
                    f"the listener at 127.0.0.1:{port} has no Windows guest socket"
                )
            if relay_exe is not None:
                _set_uplink_tap(tap)
                uplink_exe = switch_exe or build_switch(port)
                started.append(
                    _detached(
                        [
                            str(relay_exe),
                            tap.name,
                            str(port),
                            str(key),
                            str(uplink_exe),
                            revision,
                        ],
                        relay_log,
                    )
                )
            deadline = time.monotonic() + 5
            while not _uplink_up(port, tap, revision):
                if (
                    any(proc.poll() is not None for proc in started)
                    or time.monotonic() > deadline
                ):
                    raise WhpxError(
                        f"ltvm-taprelay did not connect {tap.name} to the "
                        f"switch on 127.0.0.1:{port}; see {relay_log} and {switch_log}"
                    )
                time.sleep(0.1)
        except BaseException:
            for proc in reversed(started):
                _stop_started(proc)
            raise
        return guest_win


def netdev(netdev_id: str, guest_socket: str | None = None) -> str:
    """The -netdev for one guest NIC: a port on the switch.

    QEMU dials the switch and redials if it restarts.
    """
    if guest_socket is None:
        address = (
            f"addr.type=inet,addr.host=127.0.0.1,addr.port={switch_port()}"
        )
    else:
        address = "addr.type=unix,addr.path=" + guest_socket.replace(",", ",,")
    return f"stream,id={netdev_id},server=off,{address},reconnect-ms=500"


# ── launch ───────────────────────────────────────────────

_FILE_OPT = re.compile(r"(?<![\w-])file=(/mnt/[a-z]/[^,]*)")


def windows_args(args: list[str]) -> list[str]:
    """*args* with every ``file=/mnt/x/...`` option naming a Windows path."""
    return [
        _FILE_OPT.sub(lambda m: f"file={win_path(m.group(1))}", a) for a in args
    ]


def start(
    vm: vm_state.VMInfo,
    argv: list[str],
    log: IO[Any],
    *,
    shm_control: tuple[str, str] = ("", ""),
) -> tuple[int, int]:
    """Authenticate the monitors and publish the entire launch record."""
    from .host_dump import Qmp, QmpClosed, kdump_wanted

    if not vm.backend_qmp_tls:
        raise WhpxError("WHPX startup requires fresh QMP credentials")
    monitors = [monitor_address(vm)]
    if not kdump_wanted(vm):
        monitors.append(monitor_address(vm, watch=True))
    for addr in monitors:
        if _listening(addr.port, timeout=0.1):
            raise WhpxError(f"QMP port 127.0.0.1:{addr.port} is already in use")

    proc = None
    try:
        with tempfile.TemporaryDirectory(
            prefix=".ltvm-pid-", dir=vm.overlay_path.parent
        ) as scratch:
            pid_path = Path(scratch) / "qemu.pid"
            proc = subprocess.Popen(
                [*argv, "-pidfile", win_path(pid_path)],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                cwd=_interop_cwd(),
            )
            deadline = time.monotonic() + 30
            for addr in monitors:
                while True:
                    if (rc := proc.poll()) is not None:
                        raise WhpxError(f"QEMU exited during startup (rc={rc})")
                    if time.monotonic() >= deadline:
                        raise WhpxError(
                            f"QEMU did not authenticate on 127.0.0.1:{addr.port} in 30 s"
                        )
                    try:
                        with contextlib.closing(Qmp(addr, timeout=0.25)):
                            break
                    except (OSError, QmpClosed):
                        time.sleep(0.05)
            if (rc := proc.poll()) is not None:
                raise WhpxError(f"QEMU exited during startup (rc={rc})")
            try:
                windows_pid = int(pid_path.read_text())
                if windows_pid <= 0:
                    raise ValueError("expected a positive PID")
            except (OSError, ValueError) as exc:
                raise WhpxError(
                    f"could not read Windows QEMU PID: {exc}"
                ) from exc
        vm.record_whpx_launch(
            proc.pid,
            windows_pid,
            int(time.time()),
            monitors[0].port,
            *shm_control,
        )
    except BaseException:
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        raise
    return proc.pid, windows_pid
