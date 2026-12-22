"""Host-wide IPv4 leases for guests on fcbr0."""

from __future__ import annotations

import fcntl
import functools
import ipaddress
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from .vm_state import BRIDGE, VMInfo, VMNotFound

log = logging.getLogger(__name__)
HOST_STATE = Path("/opt/qemu-vms")
NIC_TYPES = ("tcp", "softroce")


class AddressError(RuntimeError):
    pass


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


def _booting_addresses(proc: Path = Path("/proc")) -> set[str]:
    """Find addresses of older QEMUs that may be too early to answer ARP."""
    addresses = set()
    for cmdline in proc.glob("[0-9]*/cmdline"):
        try:
            argv = cmdline.read_bytes().split(b"\0")
        except OSError:
            continue
        if b"qemu-system-" not in argv[0] or b"-append" not in argv:
            continue
        bridge_ids = {
            item[3:]
            for flag, netdev in zip(argv, argv[1:])
            if flag == b"-netdev" and netdev.startswith((b"tap,", b"bridge,"))
            for item in netdev.split(b",")
            if item.startswith(b"id=")
        }
        if not bridge_ids:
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
        reply = 1
    else:
        cmd = ["ping", "-n", "-q", "-I", BRIDGE, "-c", "1", "-W", "1", address]
        reply = 0
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AddressError(
            f"Cannot probe {address} on {BRIDGE}: {exc}"
        ) from exc
    if result.returncode not in (0, 1) or result.stderr:
        raise AddressError(
            f"Cannot probe {address} on {BRIDGE}: {result.stderr.strip() or result.returncode}"
        )
    if arping or result.returncode == reply:
        return result.returncode == reply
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
        raise AddressError(
            f"Cannot read the neighbor for {address} on {BRIDGE}: {exc}"
        ) from exc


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
        raise AddressError(
            f"Cannot open shared bridge state {HOST_STATE}: {exc}"
        ) from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            leases = host / f".{BRIDGE}-addresses"
            try:
                leases.mkdir(mode=0o2770)
            except FileExistsError:
                pass
            else:
                leases.chmod(0o2770)
            st = leases.lstat()
            if (
                not stat.S_ISDIR(st.st_mode)
                or st.st_gid != os.fstat(fd).st_gid
                or st.st_mode & stat.S_IWOTH
            ):
                raise AddressError(f"Invalid shared bridge registry {leases}")
        except OSError as exc:
            raise AddressError(
                f"Cannot use shared bridge registry: {exc}"
            ) from exc
        yield leases
    finally:
        os.close(fd)


class Reservation:
    def __init__(
        self,
        root: Path | None,
        info: Path,
        own: frozenset[str] = frozenset(),
    ):
        self.root = root
        self.own = own
        self.info = info
        self.active = _legacy_addresses(info) if root is not None else set()
        self.created: list[Path] = []

    def take(self, address: str) -> bool:
        if self.root is None:
            return True
        try:
            address = str(ipaddress.IPv4Address(address))
        except ipaddress.AddressValueError as exc:
            raise AddressError(f"Invalid bridge address {address!r}") from exc
        lease = self.root / address
        try:
            owner = lease.readlink()
        except FileNotFoundError:
            owner = None
        except OSError as exc:
            raise AddressError(
                f"Cannot read bridge reservation {lease}: {exc}"
            ) from exc
        if owner is not None and owner != self.info:
            if not owner.is_absolute():
                raise AddressError(f"Invalid bridge reservation {lease}")
            try:
                owner.stat()
            except FileNotFoundError:
                lease.unlink()
                owner = None
            except PermissionError:
                return False
            else:
                return False
        if address in self.active or _answers(address, self.own):
            return False
        if owner is None:
            lease.symlink_to(self.info)
            self.created.append(lease)
        return True


@contextmanager
def reserve(
    info: Path, own: frozenset[str] = frozenset()
) -> Iterator[Reservation]:
    if not enabled():
        yield Reservation(None, info)
        return
    with _locked() as root:
        reservation = Reservation(root, info.resolve(), own)
        try:
            yield reservation
        finally:
            if reservation.created and not reservation.info.exists():
                for lease in reservation.created:
                    lease.unlink()


def release(info: Path, addresses: list[str]) -> None:
    if (
        not enabled()
        or not addresses
        or not (HOST_STATE / f".{BRIDGE}-addresses").is_dir()
    ):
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
        log.warning("%s", exc)


def verify_start(vm: VMInfo) -> None:
    addresses = vm_ips(vm)
    if addresses:
        with reserve(vm.info_path, _own_macs(vm)) as bridge:
            for address in addresses:
                if address and not bridge.take(address):
                    raise AddressError(
                        f"IP {address} already used by another VM"
                    )
