"""WHPX backend: guests run as Windows QEMU processes, started from WSL2.

Nested KVM inside WSL2 is slow at what Lustre tests do most (process
creation, page faults, small I/O).  A Windows QEMU on the Windows
Hypervisor Platform runs the same guest one level down.  ltvm itself
stays in WSL:

- QEMU is ``qemu-system-x86_64.exe``, started through WSL interop.  Its
  Linux-side process is a stub named like QEMU, with QEMU's command line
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
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

from . import site_config, vm_state
from .host_setup import HOST_CONFIG_DIR, is_wsl2
from .nic_spec import NicSpec
from .priv import invoking_user, sudo_run

BACKEND = "whpx"

DEFAULT_STORE = "/mnt/c/ltvm"
DEFAULT_QEMU = "/mnt/c/Program Files/qemu"
DEFAULT_SWITCH_PORT = 44900
DEFAULT_QMP_BASE = 44000

# ltvm's QEMU for Windows: upstream plus the patches in
# host-config/whpx/qemu (memory returned to Windows, NMI delivery).
# Built and packed by build-qemu.sh there and published as the GitHub
# release qemu-windows-<version>; bump this and the zip's sha256 with a
# new one.
QEMU_VERSION = "11.2.0-1"
_QEMU_SHA256 = (
    "9fe8f615ad5b89fd7458d7dc5be5054338090c06ae2d06fbc7bee86979655e9d"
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

UPLINK_TAP = "ltvm-whpx0"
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


def accel() -> str:
    """QEMU's accel= value: whpx, plus any ``[whpx] accel_options``
    (LTVM_WHPX_ACCEL_OPTIONS), such as ``hyperv=off``."""
    extra = _setting("LTVM_WHPX_ACCEL_OPTIONS", "accel_options", "")
    return f"whpx,{extra}" if extra else "whpx"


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


def qemu_binary() -> str:
    return str(qemu_dir() / _QEMU_EXE)


def qemu_features() -> frozenset[str]:
    """What the QEMU in use can do beyond upstream, from its LTVM-QEMU
    file: ``ram-discard`` (guest memory given back to Windows) and
    ``nmi``.  A stock QEMU has no such file and none of them."""
    try:
        text = (qemu_dir() / "LTVM-QEMU").read_text()
    except OSError:
        return frozenset()
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "features":
            return frozenset(value.split())
    return frozenset()


def ensure_qemu() -> None:
    """Fetch ltvm's QEMU for Windows into the store, once.

    Not when the site names a QEMU.  If the download fails and Windows
    has a QEMU installed, that one is used, without the features above.
    """
    if _setting("LTVM_WHPX_QEMU", "qemu", ""):
        return
    dest = bundled_qemu_dir()
    if (dest / _QEMU_EXE).exists():
        return
    with _lock("qemu"):
        if (dest / _QEMU_EXE).exists():
            return
        try:
            _fetch_qemu(dest)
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
        r = subprocess.run(
            ["curl", "-fsSL", url, "-o", str(archive)],
            capture_output=True,
            text=True,
        )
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
    base = _port("LTVM_WHPX_QMP_BASE", "qmp_base", DEFAULT_QMP_BASE)
    return base + int(vm.ip.rsplit(".", 1)[1])


# The crash dump watcher's QMP port is the VM's QMP port plus this.
_WATCH_OFFSET = 300


def watch_port(vm: Any) -> int:
    return qmp_port(vm) + _WATCH_OFFSET


def dump_staging(vm: Any) -> Path:
    """Where QEMU writes *vm*'s crash dump before the watcher takes it:
    a Windows QEMU writes to a Windows path, not to a descriptor."""
    return store() / "crash" / f"{vm.name}.vmcore"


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
    mode = networking_mode()
    if mode and mode != "mirrored":
        return (
            f"WSL networking is {mode}; the whpx backend needs mirrored "
            f"networking, where WSL and Windows share 127.0.0.1 "
            f"(networkingMode=mirrored under [wsl2] in .wslconfig, "
            f"then wsl --shutdown)"
        )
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


def vm_problem(vm: Any) -> str | None:
    """Why *vm* cannot be a WHPX guest, or None."""
    from . import p2pmem, whpx_placement

    if vm.arch not in ("", "x86_64"):
        return "the whpx backend runs x86_64 guests only"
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
    if vm.disk_dir and not on_windows_drive(vm.disk_dir):
        return (
            f"--disk-dir {vm.disk_dir} is not on a Windows drive "
            f"(/mnt/<letter>/...)"
        )
    if vm.disk_prealloc:
        return "the whpx backend does not preallocate data disks"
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


def pci_assignment_problem() -> str:
    return (
        "--nic passthrough needs host PCI assignment. QEMU on WHPX "
        "has no WinHvPlatform VPCI device backend"
    )


# ── Windows memory ───────────────────────────────────────


def commit_mb() -> tuple[int, int] | None:
    """(free, limit) of Windows' commit charge in MiB, or None.

    Windows charges a guest's whole -m against this when QEMU starts,
    whatever the guest touches, and refuses the allocation past the
    limit (RAM plus page files).
    """
    try:
        out = powershell(
            "$o = Get-CimInstance Win32_OperatingSystem; "
            "'{0} {1}' -f $o.FreeVirtualMemory, $o.TotalVirtualMemorySize",
            timeout=20,
        )
        free, total = (int(x) // 1024 for x in out.split())
    except (WhpxError, subprocess.TimeoutExpired, OSError, ValueError):
        return None
    return free, total


def memory_problem(vm: Any) -> str | None:
    """Why Windows cannot take *vm* now, or None.

    ``[whpx] commit_check = off`` (LTVM_WHPX_COMMIT_CHECK) skips it.
    """
    if _setting("LTVM_WHPX_COMMIT_CHECK", "commit_check", "on").lower() in (
        "off",
        "0",
        "no",
        "false",
    ):
        return None
    commit = commit_mb()
    if commit is None:
        return None
    free, limit = commit
    need = vm.mem + GUEST_OVERHEAD_MB
    if vm.p2pmem:
        from . import p2pmem

        need += p2pmem.parse(vm.p2pmem).size_mb
    if free - need >= COMMIT_RESERVE_MB:
        return None
    return (
        f"Windows has {free} MiB of commit free of {limit}, and this "
        f"guest charges {need} MiB whatever it uses ({COMMIT_RESERVE_MB} "
        f"MiB are kept free).  Stop a guest, or raise the limit: a larger "
        f"Windows page file, or a smaller memory= for WSL in .wslconfig"
    )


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


def qmp_endpoint(path: Path) -> tuple[str, int] | None:
    """The TCP endpoint behind a VM's ``socket_path``, or None.

    A WHPX VM has no QMP socket at that path.  Every QMP caller passes
    the path, so the endpoint is found from the .info beside it, which
    leaves those callers alone.
    """
    if path.suffix != ".qmp":
        return None
    try:
        text = path.with_suffix(".info").read_text()
    except OSError:
        return None
    vals = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if vals.get("BACKEND") != BACKEND or "IP" not in vals:
        return None
    base = _port("LTVM_WHPX_QMP_BASE", "qmp_base", DEFAULT_QMP_BASE)
    try:
        return "127.0.0.1", base + int(vals["IP"].rsplit(".", 1)[1])
    except (ValueError, IndexError):
        return None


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
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    except PermissionError:
        sudo_run(["install", "-m", "0666", "/dev/null", str(path)], quiet=True)
        fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _cache_name(src: Path, suffix: str = "") -> str:
    st = src.stat()
    return f"{src.name}-{st.st_size}-{st.st_mtime_ns}{suffix}"


def cached_image(image: str | Path) -> Path:
    """A qcow2 copy of base image *image* in the store, made once.

    The copy is qcow2 because a raw base image is sparse and a plain
    file on NTFS is not.  A rebuilt image has a new size or mtime, so
    it gets a new copy and VMs on the old one keep theirs.
    """
    src = Path(os.path.realpath(image))
    dst = store() / "images" / _cache_name(src, ".qcow2")
    if dst.exists():
        _touch(dst)
        return dst
    with _lock("images"):
        if dst.exists():
            _touch(dst)
            return dst
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + f".tmp{os.getpid()}")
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
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise WhpxError(
                f"copying {src} to {dst.parent} failed: "
                f"{(r.stderr or r.stdout).strip()}"
            )
        os.replace(tmp, dst)
    return dst


def cached_kernel(kernel: str | Path) -> Path:
    """A copy of *kernel* in the store, made once per build of it."""
    src = Path(os.path.realpath(kernel))
    dst = store() / "kernels" / _cache_name(src)
    if dst.exists():
        return dst
    with _lock("kernels"):
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + f".tmp{os.getpid()}")
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)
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


def prune_store(now: float | None = None) -> list[Path]:
    """Remove the image, kernel and QEMU copies no whpx VM needs.

    An image copy is needed while an overlay in the store names it, a
    kernel copy while a whpx VM's kernel is that build, and a QEMU
    other than the current one while any whpx VM runs on it.  Returns
    what was removed.
    """
    from .image_store import overlay_backing_file
    from .qemu_run import is_running

    root = store()
    if not root.is_dir():
        return []
    now = time.time() if now is None else now
    images = {
        os.path.realpath(backing)
        for overlay in overlays().glob("*.qcow2")
        if (backing := overlay_backing_file(overlay)) is not None
    }
    kernels: set[str] | None = set()
    running = False
    for name in vm_state.VMInfo.all_names():
        try:
            vm = vm_state.VMInfo.load(name)
        except (vm_state.VMNotFound, ValueError):
            continue
        if not vm.backend:
            continue
        running = running or is_running(vm)
        try:
            if kernels is not None:
                src = Path(os.path.realpath(vm.kernel))
                kernels.add(str(root / "kernels" / _cache_name(src)))
        except OSError:
            # Its kernel is gone, so its copy cannot be named: keep all.
            kernels = None

    def stale(path: Path) -> bool:
        used = 0.0
        for f in (path, _used_mark(path)):
            with contextlib.suppress(OSError):
                used = max(used, f.stat().st_mtime)
        return now - used > _PRUNE_GRACE_S

    doomed = [
        p
        for p in (root / "images").glob("*.qcow2")
        if not p.name.startswith(".")
        and os.path.realpath(p) not in images
        and stale(p)
    ]
    if kernels is not None and (root / "kernels").is_dir():
        doomed += [
            p
            for p in (root / "kernels").iterdir()
            if not p.name.startswith(".") and str(p) not in kernels and stale(p)
        ]
    removed: list[Path] = []
    for path in doomed:
        with contextlib.suppress(OSError):
            path.unlink()
            removed.append(path)
        with contextlib.suppress(OSError):
            _used_mark(path).unlink()
    if not running:
        for old in root.glob("qemu-*"):
            if old.is_dir() and old != bundled_qemu_dir():
                shutil.rmtree(old, ignore_errors=True)
                if not old.exists():
                    removed.append(old)
    return removed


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


# Prints "<logical cpu>:<efficiency class>" for each CPU of group 0.
_CPU_CLASSES = r"""
$sig = '[DllImport("kernel32.dll")]
public static extern bool GetSystemCpuSetInformation(
    IntPtr info, uint len, out uint ret, IntPtr proc, uint flags);'
$k = Add-Type -MemberDefinition $sig -Name Cpu -Namespace Ltvm -PassThru
$len = [uint32]0
[void]$k::GetSystemCpuSetInformation([IntPtr]::Zero, 0, [ref]$len, [IntPtr]::Zero, 0)
$buf = [Runtime.InteropServices.Marshal]::AllocHGlobal([int]$len)
[void]$k::GetSystemCpuSetInformation($buf, $len, [ref]$len, [IntPtr]::Zero, 0)
$off = 0
while ($off -lt $len) {
  $size = [Runtime.InteropServices.Marshal]::ReadInt32($buf, $off)
  $group = [Runtime.InteropServices.Marshal]::ReadInt16($buf, $off + 12)
  $cpu = [Runtime.InteropServices.Marshal]::ReadByte($buf, $off + 14)
  $eff = [Runtime.InteropServices.Marshal]::ReadByte($buf, $off + 18)
  if ($group -eq 0) { "{0}:{1}" -f $cpu, $eff }
  $off += $size
}
"""


def parse_fast_cores(listing: str) -> int:
    """The affinity mask of the fastest CPUs in a _CPU_CLASSES listing.

    0 when every CPU is in the same class: there is nothing to pin to.
    """
    classes: dict[int, int] = {}
    for line in listing.split():
        cpu, _, eff = line.partition(":")
        if cpu.isdigit() and eff.isdigit() and int(cpu) < 64:
            classes[int(cpu)] = int(eff)
    if len(set(classes.values())) < 2:
        return 0
    best = max(classes.values())
    return sum(1 << cpu for cpu, eff in classes.items() if eff == best)


def fast_core_mask() -> int:
    """Affinity mask of the host's performance cores; 0 for no pinning.

    On a CPU with fast and slow cores Windows runs a windowless QEMU on
    the slow ones: creating 20,000 files in a guest took 32 s there and
    12 s pinned to the fast cores.  ``[whpx] pin = off`` (LTVM_WHPX_PIN)
    disables it.  The answer is kept in the store: the CPU does not
    change, and asking costs a PowerShell start.
    """
    if _setting("LTVM_WHPX_PIN", "pin", "auto").strip().lower() in (
        "off",
        "0",
        "no",
        "false",
    ):
        return 0
    cache = store() / "fast-cores"
    try:
        return int(cache.read_text().strip(), 16)
    except (OSError, ValueError):
        pass
    try:
        mask = parse_fast_cores(powershell(_CPU_CLASSES))
    except (WhpxError, subprocess.TimeoutExpired, OSError) as e:
        print(f"warning: could not read the CPU classes: {e}", file=sys.stderr)
        return 0
    with contextlib.suppress(OSError):
        cache.write_text(f"{mask:x}\n")
    return mask


def pin_processes(filter_expr: str, *, fast: bool = True) -> list[int]:
    """Pin the Windows processes matching *filter_expr* to the fast
    cores, if the host has slow ones, and return their Windows pids."""
    mask = fast_core_mask() if fast else 0
    pin = (
        f"(Get-Process -Id $_.ProcessId).ProcessorAffinity = {mask}; "
        if mask
        else ""
    )
    script = (
        f"Get-CimInstance Win32_Process | Where-Object {{ {filter_expr} }} | "
        f"ForEach-Object {{ {pin}$_.ProcessId }}"
    )
    try:
        return [int(x) for x in powershell(script).split() if x.isdigit()]
    except (WhpxError, subprocess.TimeoutExpired, OSError) as e:
        print(f"warning: could not pin to the fast cores: {e}", file=sys.stderr)
        return []


def pin_vm(vm: Any, *, fast: bool = True) -> int:
    """Pin *vm*'s QEMU and return its Windows pid, 0 if not found."""
    name = re.escape(vm.name)
    pids = pin_processes(
        f"$_.Name -eq '{_QEMU_EXE}' -and $_.CommandLine -match ' -name {name} '",
        fast=fast,
    )
    return pids[0] if pids else 0


# ── the switch and its uplink ────────────────────────────


def _bin() -> Path:
    return store() / "bin"


def _stale(built: Path, source: Path) -> bool:
    """Whether *built* was made from a different *source* than today's."""
    stamp = built.with_name(built.name + ".src")
    try:
        return not built.exists() or stamp.read_bytes() != source.read_bytes()
    except OSError:
        return True


def _stamp(built: Path, source: Path) -> None:
    shutil.copyfile(source, built.with_name(built.name + ".src"))


def build_switch() -> Path:
    """ltvm-vswitch.exe, compiled by the C# compiler Windows ships."""
    source = SOURCES / "ltvm-vswitch.cs"
    exe = _bin() / "ltvm-vswitch.exe"
    if not _stale(exe, source):
        return exe
    _bin().mkdir(parents=True, exist_ok=True)
    cs = _bin() / source.name
    shutil.copyfile(source, cs)
    tmp = _bin() / f"ltvm-vswitch.{os.getpid()}.exe"
    powershell(
        f"Add-Type -Path '{win_path(cs)}' -OutputAssembly '{win_path(tmp)}' "
        f"-OutputType ConsoleApplication",
        timeout=120,
    )
    if not tmp.exists():
        raise WhpxError("compiling ltvm-vswitch produced no executable")
    try:
        os.replace(tmp, exe)
    except OSError as e:
        # Windows will not replace a running executable.
        with contextlib.suppress(OSError):
            tmp.unlink()
        if not exe.exists():
            raise WhpxError(f"could not install {exe}: {e}") from e
        return exe
    _stamp(exe, source)
    return exe


def build_relay() -> Path:
    source = SOURCES / "ltvm-taprelay.c"
    relay = _bin() / "ltvm-taprelay"
    if not _stale(relay, source):
        return relay
    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc:
        raise WhpxError(
            "the whpx backend needs a C compiler to build ltvm-taprelay "
            "(apt install gcc)"
        )
    _bin().mkdir(parents=True, exist_ok=True)
    tmp = _bin() / f"ltvm-taprelay.{os.getpid()}"
    r = subprocess.run(
        [cc, "-O2", "-pthread", "-o", str(tmp), str(source)],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        raise WhpxError(f"building ltvm-taprelay failed: {r.stderr.strip()}")
    os.replace(tmp, relay)
    _stamp(relay, source)
    return relay


def _detached(argv: list[str], log: Path) -> subprocess.Popen[bytes]:
    with open(log, "ab") as out:
        return subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            start_new_session=True,
            cwd=_interop_cwd(),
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


def _uplink_up() -> bool:
    """Whether the uplink tap exists with a relay holding it open."""
    try:
        carrier = Path(f"/sys/class/net/{UPLINK_TAP}/carrier").read_text()
    except OSError:
        return False
    return carrier.strip() == "1"


def ensure_network() -> None:
    """Start the switch and its uplink to ltvm's bridge, if not running."""
    port = switch_port()
    with _lock("net"):
        logs = store() / "log"
        logs.mkdir(parents=True, exist_ok=True)
        if not _listening(port):
            exe = build_switch()
            _detached([str(exe), str(port)], logs / "vswitch.log")
            deadline = time.monotonic() + 10
            while not _listening(port):
                if time.monotonic() > deadline:
                    raise WhpxError(
                        f"ltvm-vswitch did not start listening on "
                        f"127.0.0.1:{port}; see {logs / 'vswitch.log'}"
                    )
                time.sleep(0.2)
            pin_processes("$_.Name -eq 'ltvm-vswitch.exe'")
        if not _uplink_up():
            relay = build_relay()
            owner = invoking_user()
            user = owner[0] if owner else "root"
            sudo_run(["ip", "link", "del", UPLINK_TAP], check=False, quiet=True)
            sudo_run(
                ["ip", "tuntap", "add", "dev", UPLINK_TAP, "mode", "tap"]
                + ["user", user],
                quiet=True,
            )
            sudo_run(
                ["ip", "link", "set", UPLINK_TAP, "mtu", str(GUEST_MTU)]
                + ["master", vm_state.BRIDGE, "up"],
                quiet=True,
            )
            _detached(
                [str(relay), UPLINK_TAP, str(port)], logs / "taprelay.log"
            )
            deadline = time.monotonic() + 5
            while not _uplink_up():
                if time.monotonic() > deadline:
                    raise WhpxError(
                        f"ltvm-taprelay did not attach to {UPLINK_TAP}; "
                        f"see {logs / 'taprelay.log'}"
                    )
                time.sleep(0.1)


def netdev(netdev_id: str) -> str:
    """The -netdev for one guest NIC: a port on the switch.

    QEMU dials the switch and redials if it restarts.
    """
    return (
        f"stream,id={netdev_id},server=off,addr.type=inet,"
        f"addr.host=127.0.0.1,addr.port={switch_port()},reconnect-ms=500"
    )


# ── launch ───────────────────────────────────────────────

_FILE_OPT = re.compile(r"(?<![\w-])file=(/mnt/[a-z]/[^,]*)")


def windows_args(args: list[str]) -> list[str]:
    """*args* with every ``file=/mnt/x/...`` option naming a Windows path."""
    return [
        _FILE_OPT.sub(lambda m: f"file={win_path(m.group(1))}", a) for a in args
    ]


def start(vm: Any, argv: list[str], log: IO[Any]) -> int:
    """Start QEMU and return the pid of its Linux-side stub.

    A Windows QEMU cannot daemonize, so it stays a child of this ltvm
    in its own session and outlives it.  It is up once its QMP port
    answers.
    """
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
        cwd=_interop_cwd(),
    )
    port = qmp_port(vm)
    deadline = time.monotonic() + 30
    while not _listening(port, timeout=0.2):
        rc = proc.poll()
        if rc is not None:
            raise WhpxError(f"QEMU exited at once (rc={rc})")
        if time.monotonic() > deadline:
            proc.kill()
            raise WhpxError(
                f"QEMU did not open its QMP port, 127.0.0.1:{port}, in 30 s"
            )
        time.sleep(0.1)
    return proc.pid
