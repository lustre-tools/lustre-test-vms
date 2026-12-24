"""Host devices a VM's NIC may use, given to the ltvm group by install.

A ``tcp:lan=IFACE`` NIC sits on the host's own network and a
``passthrough:BDF`` NIC is a host PCI device.  Both need root to set up,
and only ``ltvm install`` has it, so an admin names them once:

    sudo ltvm install --allow-nic tcp:lan=eno2 --allow-nic passthrough:...

and VMs then use them with no root at all:

* A bridge: ``allow IFACE`` in the ACL of QEMU's setuid bridge helper,
  as for ltvm's own bridge.
* Any other interface: PORTS macvtap ports on it (bridge mode, which
  changes nothing on the interface), ``ltvmt0`` and up, whose
  ``/dev/tapN`` the ltvm group may open.  A VM takes a free one, held by
  a flock that lasts as long as its QEMU, and gives it the NIC's MAC.
* A PCI device: bound to vfio-pci, its ``/dev/vfio/GROUP`` for the ltvm
  group, and no limit on the memory the group's processes lock.

The names are kept in ``CONF``; ``SCRIPT``, written from it, makes the
ports and binds the devices, now and from ``UNIT`` at boot or when the
device turns up.  Root runs SCRIPT, so it is a plain root-owned file and
not this module, which a user may own.
"""

from __future__ import annotations

import errno
import fcntl
import os
import resource
import shlex
import shutil
import struct
import subprocess
from contextlib import suppress
from pathlib import Path

from .nic_spec import NicSpec, NicSpecError
from .priv import atomic_write, ensure_lock_file
from .vm_state import SOCKETS

SYS_NET = Path("/sys/class/net")
SYS_PCI = Path("/sys/bus/pci/devices")
DEV = Path("/dev")

CONF = Path("/etc/ltvm/host-nics.conf")
SCRIPT = Path("/etc/ltvm/host-nics.sh")
UNIT = Path("/etc/systemd/system/ltvm-host-nics.service")
# After 80-net-setup-link.rules, which names the interfaces.
UDEV_RULE = Path("/etc/udev/rules.d/90-ltvm-host-nics.rules")
LIMITS = Path("/etc/security/limits.d/70-ltvm-vfio.conf")
FILES = (CONF, SCRIPT, UNIT, UDEV_RULE, LIMITS)

# Netdev names of the ports; an interface name has 15 characters at most.
PORT = "ltvmt"
PORTS = 8

_SIOCSIFHWADDR = 0x8924
_ARPHRD_ETHER = 1


class NicUnavailable(RuntimeError):
    """The host has no such device for VMs, or none free."""


def install_hint(nic: NicSpec) -> str:
    spec = f"tcp:lan={nic.lan}" if nic.lan else f"passthrough:{nic.bdf}"
    return f"run once on this host: sudo ltvm install --allow-nic {spec}"


# -- what a VM may use now ----------------------------------------------------
def is_bridge(iface: str) -> bool:
    return (SYS_NET / iface / "bridge").exists()


def ports(iface: str) -> list[str]:
    """The macvtap ports install made on *iface*."""
    found = [
        d.name
        for d in SYS_NET.glob(f"{PORT}*")
        if (d / f"lower_{iface}").exists()
    ]
    return sorted(found, key=lambda n: int(n[len(PORT) :] or 0))


def member_problem(iface: str) -> str:
    """Why *iface* cannot carry VMs, or "".

    A port of a bridge or a bond hands every frame to its master, and
    the host's traffic runs on the master, so that is what to name.
    """
    master = SYS_NET / iface / "master"
    if not master.exists():
        return ""
    name = Path(os.readlink(master)).name
    kind = "device"
    if (SYS_NET / iface / "brport").exists():
        kind = "bridge"
    elif (SYS_NET / iface / "bonding_slave").exists():
        kind = "bond"
    return (
        f"tcp:lan={iface}: {iface} is a port of {kind} {name}; "
        f"name the {kind}: tcp:lan={name}"
    )


def _lan_problem(nic: NicSpec) -> str:
    from . import rootless

    iface = nic.lan
    if not (SYS_NET / iface).exists():
        return f"tcp:lan={iface}: this host has no interface {iface}"
    problem = member_problem(iface)
    if problem:
        return problem
    if is_bridge(iface):
        helper = rootless.bridge_helper()
        if helper is None:
            return "no setuid qemu-bridge-helper; run `sudo ltvm install`"
        acl = rootless.bridge_acl(helper)
        if rootless.bridge_allowed(iface, acl):
            return ""
        return f"VMs may not use bridge {iface}; {install_hint(nic)}"
    if not ports(iface):
        return f"VMs may not use {iface}; {install_hint(nic)}"
    return ""


def vfio_group(bdf: str) -> Path | None:
    """The /dev/vfio node of PCI device *bdf*, when it has one."""
    link = SYS_PCI / bdf / "iommu_group"
    if not link.exists():
        return None
    return DEV / "vfio" / link.resolve().name


def _vfio_problem(nic: NicSpec) -> str:
    dev = SYS_PCI / nic.bdf
    if not dev.exists():
        return f"passthrough:{nic.bdf}: this host has no such PCI device"
    driver = dev / "driver"
    group = vfio_group(nic.bdf)
    if group is None:
        return f"passthrough:{nic.bdf}: no IOMMU group; is the IOMMU on?"
    if (
        not driver.exists()
        or driver.resolve().name != "vfio-pci"
        or not os.access(group, os.R_OK | os.W_OK)
    ):
        return f"VMs may not use PCI device {nic.bdf}; {install_hint(nic)}"
    _, hard = resource.getrlimit(resource.RLIMIT_MEMLOCK)
    if hard != resource.RLIM_INFINITY:
        return (
            f"passthrough:{nic.bdf}: this login may lock only "
            f"{hard >> 10} KiB of memory; log in again after `ltvm install "
            f"--allow-nic`, which lifts the limit for the ltvm group"
        )
    return ""


def problem(nic: NicSpec) -> str:
    """Why a VM of this user cannot have *nic* without root, or ""."""
    if nic.lan:
        return _lan_problem(nic)
    if nic.type == "passthrough":
        return _vfio_problem(nic)
    return ""


def needs_root(nic: NicSpec) -> bool:
    """Must QEMU run as root for *nic*?  Only a PCI device install was
    not told of: ltvm then binds it itself, under sudo."""
    return nic.type == "passthrough" and bool(_vfio_problem(nic))


def lift_memlock() -> None:
    """Let the QEMU about to start lock all its memory, as vfio does."""
    _, hard = resource.getrlimit(resource.RLIMIT_MEMLOCK)
    resource.setrlimit(resource.RLIMIT_MEMLOCK, (hard, hard))


# -- a VM's port --------------------------------------------------------------
def _address(port: str) -> str:
    with suppress(OSError):
        return (SYS_NET / port / "address").read_text().strip().lower()
    return ""


def _lock(port: str) -> int | None:
    """A descriptor holding *port*, or None when a QEMU has it.

    The lock is a file of its own: opening the port's /dev/tapN to look
    would give it one more queue, and the VM there would lose frames.
    """
    path = SOCKETS / f".{port}.lock"
    ensure_lock_file(path)
    fd = os.open(path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _set_mac(fd: int, port: str, mac: str) -> None:
    """Give macvtap *port*, open on *fd*, the address *mac*.

    The kernel lets whoever has the port's device do this, with no
    capability; `ip link set` would need one.
    """
    ifr = struct.pack(
        "16sH14s",
        port.encode(),
        _ARPHRD_ETHER,
        bytes.fromhex(mac.replace(":", "")),
    )
    fcntl.ioctl(fd, _SIOCSIFHWADDR, ifr.ljust(40, b"\0"))


def take_port(iface: str, mac: str) -> tuple[int, int]:
    """(tap, lock): descriptors of a free port of *iface* with *mac*.

    QEMU inherits both; the port is free again when it exits.
    """
    mac = mac.lower()
    # An idle port keeps its last VM's address, and an interface takes
    # an address once, so a VM that had a port before gets that one.
    names = sorted(ports(iface), key=lambda p: _address(p) != mac)
    for port in names:
        lock = _lock(port)
        if lock is None:
            if _address(port) == mac:
                raise NicUnavailable(
                    f"tcp:lan={iface}: another VM has the address {mac}"
                )
            continue
        tap = -1
        try:
            index = int((SYS_NET / port / "ifindex").read_text())
            tap = os.open(DEV / f"tap{index}", os.O_RDWR | os.O_CLOEXEC)
            if _address(port) != mac:
                _set_mac(tap, port, mac)
        except OSError as e:
            if tap >= 0:
                os.close(tap)
            os.close(lock)
            if e.errno == errno.EACCES:
                raise NicUnavailable(
                    f"tcp:lan={iface}: this user may not open {port}'s "
                    f"device; log in again if you were just added to the "
                    f"ltvm group"
                ) from e
            raise NicUnavailable(f"tcp:lan={iface}: {port}: {e}") from e
        return tap, lock
    raise NicUnavailable(
        f"tcp:lan={iface}: all {len(names)} ports are in use; for more: "
        f"sudo ltvm install --allow-nic tcp:lan={iface} --nic-ports N"
    )


class Ports:
    """The ports a VM being launched takes; ours until the block ends,
    and then only its QEMU's, if that started."""

    def __init__(self) -> None:
        self.fds: list[int] = []

    def __enter__(self) -> Ports:
        return self

    def __exit__(self, *_exc: object) -> None:
        for fd in self.fds:
            os.close(fd)
        self.fds = []

    def take(self, iface: str, mac: str) -> int:
        tap, lock = take_port(iface, mac)
        self.fds += [tap, lock]
        return tap


# -- install ------------------------------------------------------------------
def parse(raw: str) -> NicSpec:
    """An --allow-nic argument: which host device, and nothing else."""
    nic = NicSpec.parse(raw)
    if nic.lan and nic == NicSpec(type="tcp", lan=nic.lan):
        return nic
    if nic.bdf and nic == NicSpec(type="passthrough", bdf=nic.bdf):
        return nic
    raise NicSpecError(
        f"--allow-nic {raw}: expected tcp:lan=IFACE or passthrough:BDF"
    )


def allowed() -> tuple[list[str], int]:
    """The specs in CONF, and the ports each interface gets."""
    specs: list[str] = []
    count = PORTS
    with suppress(OSError):
        for line in CONF.read_text().splitlines():
            key, _, value = line.partition("=")
            if key == "nic":
                specs.append(value)
            elif key == "ports" and value.isdigit():
                count = int(value)
    return specs, count


def _split(specs: list[str]) -> tuple[list[str], list[str]]:
    nics = [parse(s) for s in specs]
    return [n.lan for n in nics if n.lan], [n.bdf for n in nics if n.bdf]


def script_text(ifaces: list[str], bdfs: list[str], count: int) -> str:
    """The script root runs, at install, at boot and when a device
    appears.  Run again, it leaves what is there alone."""
    out = [
        "#!/bin/sh",
        "# Written by `ltvm install --allow-nic`; changes are lost.",
        "rc=0",
        "port() {",
        "    [ -e /sys/class/net/$1 ] || return 0",
        "    if [ ! -e /sys/class/net/$2 ]; then",
        "        ip link add link $1 name $2 type macvtap mode bridge ||",
        "            { rc=1; return; }",
        "    fi",
        "    # The host must not answer on an idle port: no ARP, no IPv6.",
        "    sysctl -qw net.ipv6.conf.$2.disable_ipv6=1 2>/dev/null",
        "    ip link set $2 arp off up || rc=1",
        "}",
        "vfio() {",
        "    dev=/sys/bus/pci/devices/$1",
        "    [ -e $dev ] || return 0",
        "    modprobe vfio-pci",
        '    [ "$(basename "$(readlink $dev/driver)")" = vfio-pci ] && return',
        "    echo vfio-pci > $dev/driver_override",
        "    [ -e $dev/driver ] && echo $1 > $dev/driver/unbind",
        "    echo $1 > /sys/bus/pci/drivers_probe || rc=1",
        "}",
    ]
    n = 0
    for iface in ifaces:
        for _ in range(count):
            out.append(f"port {shlex.quote(iface)} {PORT}{n}")
            n += 1
    out += [f"vfio {shlex.quote(b)}" for b in bdfs]
    return "\n".join([*out, "exit $rc", ""])


def udev_text(ifaces: list[str], bdfs: list[str]) -> str:
    from .rootless import GROUP

    wants = f'TAG+="systemd", ENV{{SYSTEMD_WANTS}}+="{UNIT.name}"'
    out = ["# ltvm: host devices its VMs may use (ltvm install --allow-nic)"]
    if ifaces:
        out += [
            f'SUBSYSTEM=="macvtap", KERNELS=="{PORT}*", '
            f'GROUP="{GROUP}", MODE="0660"',
            f'SUBSYSTEM=="net", KERNEL=="{PORT}*", ENV{{NM_UNMANAGED}}="1"',
        ]
    for i in ifaces:
        # NAME is empty for an interface that keeps the kernel's name.
        out += [
            f'SUBSYSTEM=="net", {key}=="{i}", {wants}'
            for key in ("KERNEL", "NAME")
        ]
    for b in bdfs:
        out += [
            f'SUBSYSTEM=="vfio", '
            f'TEST=="/sys/kernel/iommu_groups/%k/devices/{b}", '
            f'GROUP="{GROUP}", MODE="0660"',
            f'SUBSYSTEM=="pci", KERNEL=="{b}", {wants}',
        ]
    return "\n".join(out) + "\n"


UNIT_TEXT = f"""\
[Unit]
Description=Host devices for ltvm VMs' NICs
After=network.target

[Service]
Type=oneshot
ExecStart=/bin/sh {SCRIPT}

[Install]
WantedBy=multi-user.target
"""


def install(specs: list[str], count: int | None = None) -> list[str]:
    """Let the ltvm group's VMs use the devices *specs* name, besides
    those already allowed; returns what was done.  As root."""
    from . import rootless

    before, had = allowed()
    new = [str(parse(s)) for s in specs]
    count = count or had
    every = list(dict.fromkeys([*before, *new]))
    for spec in new:
        nic = parse(spec)
        if nic.lan:
            if not (SYS_NET / nic.lan).exists():
                raise NicUnavailable(f"this host has no interface {nic.lan}")
            if member_problem(nic.lan):
                raise NicUnavailable(member_problem(nic.lan))
        elif not (SYS_PCI / nic.bdf).exists():
            raise NicUnavailable(f"this host has no PCI device {nic.bdf}")
        elif not (SYS_PCI / nic.bdf / "iommu_group").exists():
            raise NicUnavailable(
                f"{nic.bdf} is in no IOMMU group; turn the IOMMU on first"
            )
    ifaces, bdfs = _split(every)
    bridges = [i for i in ifaces if is_bridge(i)]
    ifaces = [i for i in ifaces if i not in bridges]
    done = []

    CONF.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    atomic_write(
        CONF, "".join(f"nic={s}\n" for s in every) + f"ports={count}\n"
    )
    for br in bridges:
        rootless.allow_bridge(br)
        done.append(f"tcp:lan={br}: bridge helper allows it")
    if bdfs:
        atomic_write(
            LIMITS,
            "# ltvm: a VM with a PCI device locks all its memory\n"
            f"@{rootless.GROUP} - memlock unlimited\n",
        )
    if not ifaces and not bdfs:
        return done
    atomic_write(SCRIPT, script_text(ifaces, bdfs, count), 0o755)
    atomic_write(UDEV_RULE, udev_text(ifaces, bdfs))
    if shutil.which("udevadm"):
        _run(["udevadm", "control", "--reload"])
    if shutil.which("systemctl"):
        atomic_write(UNIT, UNIT_TEXT)
        _run(["systemctl", "daemon-reload"])
        _run(["systemctl", "enable", UNIT.name])
    r = _run(["/bin/sh", str(SCRIPT)])
    if r.returncode:
        raise NicUnavailable(f"{SCRIPT} failed: {r.stderr.strip()}")
    if shutil.which("udevadm"):
        # The nodes made before the rule, or before udev read it.
        for subsystem in ("macvtap", "vfio"):
            _run(["udevadm", "trigger", f"--subsystem-match={subsystem}"])
        _run(["udevadm", "settle", "--timeout=10"])
    done += [f"tcp:lan={i}: {len(ports(i))} ports" for i in ifaces]
    done += [f"passthrough:{b}: bound to vfio-pci" for b in bdfs]
    return done


def remove() -> list[str]:
    """Undo install(); returns what was removed.  A port in use goes
    with its VM's link, so uninstall removes the VMs first."""
    from . import rootless

    ifaces, bdfs = _split(allowed()[0])
    gone = []
    # First, as giving a device back is an event the udev rules answer
    # by starting the unit, which would set it all up again.
    if UNIT.exists() and shutil.which("systemctl"):
        _run(["systemctl", "disable", "--now", UNIT.name])
    for path in FILES:
        if path.exists():
            _run(["rm", "-f", str(path)])
            gone.append(str(path))
    if gone and shutil.which("udevadm"):
        _run(["udevadm", "control", "--reload"])
    if gone and shutil.which("systemctl"):
        _run(["systemctl", "daemon-reload"])
    for bdf in bdfs:
        dev = SYS_PCI / bdf
        if (dev / "driver").exists():
            # Back to the driver the kernel picks for it.
            _run(
                [
                    "sh",
                    "-c",
                    'echo > "$1/driver_override"; '
                    'echo "$2" > "$1/driver/unbind"; '
                    'echo "$2" > /sys/bus/pci/drivers_probe',
                    "sh",
                    str(dev),
                    bdf,
                ]
            )
            gone.append(bdf)
    for iface in ifaces:
        if rootless.forbid_bridge(iface):
            gone.append(f"allow {iface}")
        for port in ports(iface):
            _run(["ip", "link", "del", port])
            gone.append(port)
    return gone


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    from .priv import sudo_run

    return sudo_run(argv, check=False, quiet=True)


def doctor_lines() -> tuple[list[str], list[str]]:
    """(problems, notes) for `ltvm doctor`."""
    problems, notes = [], []
    for spec in allowed()[0]:
        nic = parse(spec)
        why = problem(nic)
        if why:
            problems.append(f"nic {spec}: {why}")
        elif nic.lan and not is_bridge(nic.lan):
            names = ports(nic.lan)
            free = 0
            for port in names:
                fd = _lock(port)
                if fd is not None:
                    free += 1
                    os.close(fd)
            notes.append(f"nic {spec}: {len(names)} ports, {free} free")
        else:
            notes.append(f"nic {spec}: ok")
    return problems, notes
