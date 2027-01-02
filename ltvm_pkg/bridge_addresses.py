"""Host-wide IPv4 leases for guests on fcbr0."""

from __future__ import annotations

import fcntl
import functools
import ipaddress
import json
import logging
import math
import os
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from . import whpx_state
from .vm_state import BRIDGE, VMInfo, VMNotFound

log = logging.getLogger(__name__)
HOST_STATE = Path("/opt/qemu-vms")
NIC_TYPES = ("tcp", "softroce")


PROC = Path("/proc")
_REGISTRY_MODE = 0o2770
_warned: set[str] = set()


class AddressError(RuntimeError):
    pass


class _RegistryUnusable(AddressError):
    pass


def _warn(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        log.warning("%s", message)


def _warn_unusable(problem: object) -> None:
    _warn(
        f"{problem}. VMs in other VM directories may get the same "
        "addresses; run `sudo ltvm install` to repair this"
    )


def _registry(host: Path) -> Path:
    return host / f".{BRIDGE}-addresses"


def install_registry(host: Path, gid: int) -> None:
    """Create the registry in *host*, or repair its owner and mode."""
    registry = _registry(host)
    try:
        with suppress(FileExistsError):
            registry.mkdir()
        fd = os.open(registry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise RuntimeError(f"{registry} is not a directory: {exc}") from exc
    try:
        os.fchown(fd, 0, gid)
        os.fchmod(fd, _REGISTRY_MODE)
    finally:
        os.close(fd)


def enabled() -> bool:
    return (
        sys.platform == "linux"
        and Path(f"/sys/class/net/{BRIDGE}/bridge").is_dir()
    )


def vm_ips(vm: VMInfo) -> list[str]:
    if vm.fork_ram:
        return []
    return [vm.ip] + [
        ip
        for nic, ip in zip(vm.nics, vm.nic_ips)
        if nic.type in NIC_TYPES and ip
    ]


def _bridge_qemus(proc: Path) -> Iterator[tuple[list[bytes], set[bytes]]]:
    """The arguments of every running QEMU with a NIC on the bridge, and
    the ids of the netdevs it has there."""
    for cmdline in proc.glob("[0-9]*/cmdline"):
        try:
            argv = whpx_state.qemu_argv(cmdline.read_bytes().split(b"\0"))
        except OSError:
            continue
        if b"qemu-system-" not in argv[0]:
            continue
        bridge_ids = {
            item[3:]
            for flag, netdev in zip(argv, argv[1:])
            if flag == b"-netdev"
            and (
                netdev.startswith((b"tap,", b"bridge,"))
                or whpx_state.SWITCH_SOCKET.search(netdev)
            )
            for item in netdev.split(b",")
            if item.startswith(b"id=")
        }
        if bridge_ids:
            yield argv, bridge_ids


def _booting_addresses(proc: Path = PROC) -> set[str]:
    """Find addresses of older QEMUs that may be too early to answer ARP."""
    addresses = set()
    for argv, bridge_ids in _bridge_qemus(proc):
        if b"-append" not in argv:
            continue
        idx = argv.index(b"-append") + 1
        if idx < len(argv):
            settings = dict(
                arg.decode("ascii", errors="ignore").split("=", 1)
                for arg in argv[idx].split()
                if arg.startswith((b"fc_ip=", b"fc_nic_ips="))
            )
            if b"net0" in bridge_ids:
                addresses.add(settings.get("fc_ip", ""))
            addresses.update(
                ip
                for idx, ip in enumerate(
                    settings.get("fc_nic_ips", "").split(","), 1
                )
                if f"net{idx}".encode() in bridge_ids and ip
            )
    addresses.discard("")
    return addresses


def running_nics() -> dict[str, str]:
    """The TAP devices and lower case MACs of the running QEMUs' bridge
    NICs, from every VM directory, with the name of the VM that has each."""
    nics = {}
    for argv, bridge_ids in _bridge_qemus(PROC):
        args = [arg.decode(errors="replace") for arg in argv]
        name = next((v for f, v in zip(args, args[1:]) if f == "-name"), "?")
        for flag, value in zip(args, args[1:]):
            opts = dict(o.split("=", 1) for o in value.split(",") if "=" in o)
            if flag == "-netdev" and opts.get("id", "").encode() in bridge_ids:
                key = opts.get("ifname", "")
            elif (
                flag == "-device"
                and opts.get("netdev", "").encode() in bridge_ids
            ):
                key = opts.get("mac", "").lower()
            else:
                continue
            if key:
                nics[key] = name
    return nics


def refuse_running(what: str, keys: list[str]) -> None:
    """Refuse the TAPs or MACs in *keys* that a running VM has.  They come
    from the VM's name, which another VM directory may use too."""
    running = running_nics()
    for key in keys:
        if other := running.get(key):
            raise AddressError(
                f"{what} {key} is in use by a running VM named "
                f"{other!r}, probably in another VM directory; stop "
                f"that VM, or create this one under another name"
            )


def _legacy_addresses(info: Path) -> set[str]:
    sockets = (HOST_STATE / "sockets").resolve()
    addresses = _booting_addresses()
    for path in sockets.glob("*.info"):
        if path != info and path.is_file():
            with suppress(VMNotFound, OSError, ValueError):
                addresses.update(
                    vm_ips(VMInfo.load(path.stem, sockets=sockets))
                )
    return addresses


def _own_macs(vm: VMInfo) -> frozenset[str]:
    macs = [vm.mac, *(mac for _i, _nic, _tap, mac in vm.extra_nics())]
    return frozenset(mac.lower() for mac in macs if mac)


def _answers(address: str, own: frozenset[str] = frozenset()) -> bool:
    """Whether another machine holds *address*.  *own* is the MACs of the
    VM about to start: the host's neighbor table still lists them as
    reachable for up to a minute after its last QEMU stopped."""
    if arping := _arping():
        cmd = [arping, "-D", "-q", "-c", "1", "-w", "1", "-I", BRIDGE, address]
        with suppress(OSError, subprocess.TimeoutExpired):
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=3
            )
            # Anything else is an error, such as no CAP_NET_RAW.
            if result.returncode in (0, 1) and not result.stderr:
                return result.returncode == 1
    cmd = ["ping", "-n", "-q", "-I", BRIDGE, "-c", "1", "-W", "1", address]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        if result.returncode == 0:
            return True
        if result.returncode != 1 or result.stderr:
            raise OSError(result.stderr.strip() or result.returncode)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _warn(f"Cannot probe addresses on {BRIDGE} for conflicts: {exc}")
    try:
        neighbors = subprocess.run(
            ["ip", "-j", "neigh", "show", "to", address, "dev", BRIDGE],
            capture_output=True,
            text=True,
            timeout=3,
            check=True,
        )
        return any(
            entry.get("lladdr")
            and entry["lladdr"].lower() not in own
            and {"REACHABLE", "PERMANENT"}.intersection(entry["state"])
            for entry in json.loads(neighbors.stdout)
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        _warn(f"Cannot read the neighbors on {BRIDGE}: {exc}")
        return False


# When each address was last found free by probe, and for whom.
_silent: dict[tuple[str, frozenset[str]], float] = {}
_SILENT_S = 30.0


def probe(addresses: list[str], own: frozenset[str] = frozenset()) -> None:
    """Look for a machine at each of *addresses* before the shared lock
    is taken: a free address takes a second to say so, and every create
    and start on the host waits for that lock.  A take in the next
    _SILENT_S then does not look again."""
    if not enabled():
        return

    def look(address: str) -> None:
        if not _was_silent(address, own) and not _answers(address, own):
            _silent[address, own] = time.monotonic()

    with ThreadPoolExecutor(max_workers=32) as pool:
        list(pool.map(look, filter(None, addresses)))


def probe_starts(vms: Sequence[VMInfo]) -> None:
    """probe() for the addresses of *vms*, which are about to start one
    after another, all at once."""
    with ThreadPoolExecutor(max_workers=max(1, len(vms))) as pool:
        list(pool.map(lambda vm: probe(vm_ips(vm), _own_macs(vm)), vms))


def _was_silent(address: str, own: frozenset[str]) -> bool:
    at = _silent.get((address, own), -math.inf)
    return time.monotonic() - at <= _SILENT_S


def _taken(address: str, own: frozenset[str]) -> bool:
    silent = _was_silent(address, own)
    _silent.pop((address, own), None)
    return not silent and _answers(address, own)


@functools.cache
def _arping() -> str | None:
    tool = shutil.which("arping")
    if tool is not None:
        with suppress(OSError, subprocess.TimeoutExpired):
            version = subprocess.run(
                [tool, "-V"], capture_output=True, text=True, timeout=2
            )
            if "iputils" in version.stdout + version.stderr:
                return tool
    return None


@contextmanager
def _locked() -> Iterator[Path]:
    try:
        host = HOST_STATE
        state = host.lstat()
        if stat.S_ISLNK(state.st_mode) and state.st_uid == 0:
            host = host.resolve()
        fd = os.open(host, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise _RegistryUnusable(
            f"Cannot open shared bridge state {HOST_STATE}: {exc}"
        ) from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            leases = _registry(host)
            try:
                leases.mkdir(mode=_REGISTRY_MODE)
            except FileExistsError:
                pass
            else:
                leases.chmod(_REGISTRY_MODE)
            st = leases.lstat()
            if (
                not stat.S_ISDIR(st.st_mode)
                or st.st_gid != os.fstat(fd).st_gid
                or st.st_mode & stat.S_IWOTH
            ):
                raise _RegistryUnusable(
                    f"Invalid shared bridge registry {leases}"
                )
            if not os.access(leases, os.R_OK | os.W_OK | os.X_OK):
                raise _RegistryUnusable(
                    f"Shared bridge registry {leases} is not writable"
                )
        except OSError as exc:
            raise _RegistryUnusable(
                f"Cannot use shared bridge registry: {exc}"
            ) from exc
        yield leases
    finally:
        os.close(fd)


class Reservation:
    """Addresses taken for one VM.  Without a *root* no lease is written
    and only the conflicts visible now are refused."""

    def __init__(
        self,
        root: Path | None,
        info: Path,
        own: frozenset[str] = frozenset(),
        *,
        check: bool = True,
    ):
        self.check = check
        self.root = root
        self.own = own
        self.info = info
        self.active = _legacy_addresses(info) if check else set()
        self.created: list[Path] = []

    def take(self, address: str) -> bool:
        if not self.check:
            return True
        try:
            address = str(ipaddress.IPv4Address(address))
        except ipaddress.AddressValueError as exc:
            raise AddressError(f"Invalid bridge address {address!r}") from exc
        if self.root is not None and not self._available(self.root / address):
            return False
        if address in self.active or _taken(address, self.own):
            return False
        if self.root is not None:
            lease = self.root / address
            try:
                lease.symlink_to(self.info)
                self.created.append(lease)
            except FileExistsError:
                pass
            except OSError as exc:
                _warn_unusable(f"Cannot write bridge reservation: {exc}")
        return True

    def _available(self, lease: Path) -> bool:
        """Whether no other VM holds *lease*; drops one left behind."""
        try:
            owner = lease.readlink()
        except FileNotFoundError:
            return True
        except OSError as exc:
            raise AddressError(
                f"Cannot read bridge reservation {lease}: {exc}"
            ) from exc
        if owner == self.info:
            return True
        if not owner.is_absolute():
            raise AddressError(f"Invalid bridge reservation {lease}")
        try:
            owner.stat()
        except FileNotFoundError:
            lease.unlink()
            return True
        except PermissionError:
            pass
        return False


@contextmanager
def reserve(
    info: Path, own: frozenset[str] = frozenset()
) -> Iterator[Reservation]:
    if not enabled():
        yield Reservation(None, info, check=False)
        return
    with ExitStack() as stack:
        root = None
        try:
            root = stack.enter_context(_locked())
        except _RegistryUnusable as exc:
            _warn_unusable(exc)
        reservation = Reservation(root, info.resolve(), own)
        try:
            yield reservation
        finally:
            if reservation.created and not reservation.info.exists():
                for lease in reservation.created:
                    lease.unlink()


def release(info: Path, addresses: list[str]) -> None:
    if not enabled() or not addresses or not _registry(HOST_STATE).is_dir():
        return
    try:
        with _locked() as root:
            for address in addresses:
                if not address:
                    continue
                with suppress(FileNotFoundError, ipaddress.AddressValueError):
                    lease = root / str(ipaddress.IPv4Address(address))
                    if lease.readlink() == info.resolve() and not info.exists():
                        lease.unlink()
    except (AddressError, OSError) as exc:
        _warn_unusable(exc)


def verify_start(vm: VMInfo) -> None:
    addresses = vm_ips(vm)
    if addresses:
        probe(addresses, _own_macs(vm))
        with reserve(vm.info_path, _own_macs(vm)) as bridge:
            for address in addresses:
                if address and not bridge.take(address):
                    raise AddressError(
                        f"IP {address} already used by another VM"
                    )
        if bridge.check:
            macs = [vm.mac] + [
                mac
                for _i, nic, _tap, mac in vm.extra_nics()
                if nic.type in NIC_TYPES
            ]
            refuse_running("MAC", [mac.lower() for mac in macs])
