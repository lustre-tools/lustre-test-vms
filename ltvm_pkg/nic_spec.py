"""The ``--nic TYPE[:key=value,...]`` spec of one extra NIC.

One parser turns the CLI text into a :class:`NicSpec`, and ``str()`` turns
it back into the canonical text that the ``.info`` file stores, so a spec
reads back as the value it was saved from.

A key is one entry in ``_KEYS``: the field it fills, the NIC types that
accept it, and a converter that validates the value.  A new per-NIC
option is a new field on ``NicSpec`` plus one entry there.

A type can name one key as positional, so the first item may leave out
``key=``.  ``passthrough:0000:85:00.1`` is ``passthrough:bdf=0000:85:00.1``,
which keeps the spelling ltvm has always accepted, and the one older
``.info`` files hold.
"""

from __future__ import annotations

import ipaddress
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, fields

# The extra-NIC types, in the order the CLI help lists them.
NIC_TYPES = ("tcp", "softroce", "passthrough", "shmnet", "shmrdma")

# NICs on shmrdmad's switch: a shmnet NIC, and a shmrdma one, which is a
# shmnet NIC with an RDMA device bound to it.
SWITCH_NIC_TYPES = ("shmnet", "shmrdma")


class NicSpecError(ValueError):
    """A --nic value that does not parse or validate."""


@dataclass(frozen=True)
class NicSpec:
    """One extra NIC (eth1, eth2, ...) as given to ``--nic``."""

    type: str
    # PCI address of the host device a passthrough NIC hands to the guest.
    bdf: str = ""
    # Guest NUMA node the NIC's PCI device reports (node=N), or None for
    # the default: no node (-1), as every virtio NIC on ltvm's PCI root.
    node: int | None = None
    # Empty values keep the existing automatic LNet names and subnets.
    net: str = ""
    subnet: str = ""
    subnet6: str = ""
    # vhost-user socket of a shmnet NIC's switch; empty is the daemon
    # ltvm runs for this user.
    socket: str = ""
    # Queue pairs of a shmnet NIC (queues=N).
    queues: int = 1
    # Receive TSO on a shmnet NIC (tso=off: the switch cuts TCP frames
    # into MSS-sized segments for it).
    tso: bool = True
    # Link speed in Mbps the virtio NIC advertises (speed=N); None is
    # DEFAULT_SPEED and 0 advertises none.
    speed: int | None = None
    # Host interface a tcp NIC sits on instead of ltvm's NAT bridge
    # (lan=IFACE): the NIC's TAP joins IFACE when it is a bridge, else
    # the NIC is a macvtap on it.  Its VM is then on the host's own L2
    # network, where VMs on other hosts of that network reach it.
    lan: str = ""
    max_qp_wr: int = 0
    max_send_sge: int = 0
    max_recv_sge: int = 0
    max_cqe: int = 0
    max_fast_reg_page_list_len: int = 0

    @property
    def has_limits(self) -> bool:
        return any(getattr(self, key) for key in _LIMITS)

    def shmrdma_tag(self, index: int) -> str:
        """Match shmrdma_limits() within the 36 byte virtio-fs tag."""
        tag = f"shmrdma@eth{index}"
        if self.has_limits:
            tag += "".join(f":{getattr(self, k):x}" for k in _LIMITS)
        return tag

    @classmethod
    def parse(cls, raw: str) -> NicSpec:
        """Parse ``TYPE[:key=value,...]``; raise NicSpecError if invalid."""
        if not raw or not raw.strip():
            raise NicSpecError("--nic value is empty")
        # A NIC has a fixed set of short keys; bound parser work before split.
        if len(raw) > 512:
            raise NicSpecError("--nic value is longer than 512 characters")
        type_part, sep, rest = raw.partition(":")
        nic_type = type_part.strip().lower()
        if nic_type not in NIC_TYPES:
            raise NicSpecError(
                f"unknown --nic type {nic_type!r}: valid types are: "
                f"{', '.join(NIC_TYPES)}"
            )
        values: dict[str, object] = {}
        if sep:
            if not rest.strip():
                raise NicSpecError(f"--nic {raw}: nothing after ':'")
            for pos, item in enumerate(rest.split(",")):
                key, eq, val = item.partition("=")
                if not eq:
                    positional = _POSITIONAL.get(nic_type)
                    if pos != 0 or positional is None:
                        raise NicSpecError(
                            f"--nic {raw}: {item!r} is not key=value"
                            f"{_keys_hint(nic_type)}"
                        )
                    key, val = positional, item
                key = key.strip().lower()
                k = _KEYS.get(key)
                if k is None or nic_type not in k.types:
                    raise NicSpecError(
                        f"--nic {raw}: unknown key {key!r} for type "
                        f"{nic_type!r}{_keys_hint(nic_type)}"
                    )
                if k.field in values:
                    raise NicSpecError(f"--nic {raw}: {key} given twice")
                values[k.field] = k.convert(val.strip())
        if nic_type == "passthrough" and "bdf" not in values:
            raise NicSpecError(
                "--nic passthrough requires a PCIe BDF arg, "
                "e.g. --nic passthrough:0000:85:00.1"
            )
        spec = cls(type=nic_type, **values)  # type: ignore[arg-type]
        expected = "tcp" if nic_type in ("tcp", "shmnet") else "o2ib"
        # The LND must agree with the NIC provider used by the guest.
        if spec.net and not spec.net.startswith(expected):
            raise NicSpecError(
                f"--nic {raw}: net must use {expected} for type {nic_type}"
            )
        return spec

    def __str__(self) -> str:
        """The canonical spelling, which parse() reads back unchanged."""
        items: list[str] = []
        positional = _POSITIONAL.get(self.type)
        for key, k in _KEYS.items():
            value = getattr(self, k.field)
            if value == _DEFAULTS[k.field]:
                continue
            if isinstance(value, bool):
                value = "on" if value else "off"
            if key == positional:
                # parse() takes the positional value only first.
                items.insert(0, str(value))
            else:
                items.append(f"{key}={value}")
        return f"{self.type}:{','.join(items)}" if items else self.type

    def cmdline_entry(self) -> str:
        """This NIC's entry in the guest's ``fc_nics=`` list.

        The guest knows only ``TYPE[;ARG]``, ARG being a passthrough BDF
        with its ':' turned into ';' so the list stays comma-separated.
        Every other key reaches the guest in a parameter of its own, or
        not at all, so an image older than the key reads the list as
        before.
        """
        if self.bdf:
            return f"{self.type};{self.bdf.replace(':', ';')}"
        # A shmnet NIC is a plain virtio-net to the guest.
        if self.type == "shmnet":
            return "tcp"
        return self.type

    @property
    def on_switch(self) -> bool:
        """Whether the NIC is a port on shmrdmad's switch."""
        return self.type in SWITCH_NIC_TYPES


# Mbps a virtio-net NIC advertises when not told otherwise.  socklnd
# picks its conns_per_peer from the NIC's ethtool speed (4 at 100G) and
# falls back to 1 when the NIC reports none, which no real node does.
DEFAULT_SPEED = 100000

# QEMU holds speed= in an int32.
_MAX_SPEED = 2**31 - 1


def parse_speed(value: str) -> int:
    """A link speed in Mbps; 0 or "none" advertises none."""
    value = value.strip().lower()
    if value == "none":
        return 0
    if not (value.isascii() and value.isdigit()) or int(value) > _MAX_SPEED:
        raise NicSpecError(
            f"speed {value!r}: expected Mbps (100000 for 100G), "
            f"or 0 or none to advertise no speed"
        )
    return int(value)


def speed_device_opts(speed: int | None) -> str:
    """The virtio-net-pci options that advertise *speed* Mbps.

    None is DEFAULT_SPEED; 0 adds nothing, so the guest reports the
    speed as unknown.
    """
    if speed is None:
        speed = DEFAULT_SPEED
    return f",speed={speed},duplex=full" if speed else ""


_BDF_RE = re.compile(
    r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]$"
)


def _bdf(value: str) -> str:
    """Check the existing PCI BDF spelling before it reaches sysfs."""
    if not _BDF_RE.match(value):
        raise NicSpecError(
            f"--nic passthrough arg {value!r} is not a valid PCIe BDF "
            f"(expected domain:bus:device.function like 0000:85:00.1)"
        )
    return value


# sizeof(sockaddr_un.sun_path), which a socket path must be shorter than
SUN_PATH_SIZE = 108 if sys.platform.startswith("linux") else 104


def sun_path_problem(path: str) -> str | None:
    """Why *path* is too long to bind or connect to, or None."""
    if len(os.fsencode(path)) >= SUN_PATH_SIZE:
        return f"socket path {path} is not shorter than {SUN_PATH_SIZE} bytes"
    return None


def socket_path_problem(value: str) -> str | None:
    """Why *value* cannot be a shmrdmad socket path, or None.

    ',' would split QEMU's -chardev options, '|' the NICS= list in the
    .info file, ':' and '=' a --nic spec (the positional form str()
    writes would read back as a key), and a control character could
    start a new .info line.
    """
    if not value.startswith("/") or any(
        c in ",|:= " or not c.isprintable() for c in value
    ):
        return (
            "absolute path of a shmrdmad socket, without ',', '|', ':', "
            "'=', blanks or control characters"
        )
    if sun_path_problem(value):
        return f"absolute path of a shmrdmad socket, shorter than {SUN_PATH_SIZE} bytes"
    return None


# The most queue pairs shmrdmad gives a shmnet port.
SHMNET_MAX_QUEUES = 8


def _queues(value: str) -> int:
    """A shmnet NIC's queue pairs, 1 to the daemon's limit."""
    if not value.isdigit() or not 1 <= int(value) <= SHMNET_MAX_QUEUES:
        raise NicSpecError(
            f"--nic shmnet queues={value!r}: expected 1 to {SHMNET_MAX_QUEUES}"
        )
    return int(value)


def _on_off(value: str) -> bool:
    """on or off."""
    if value.lower() not in ("on", "off"):
        raise NicSpecError(f"--nic: expected on or off, not {value!r}")
    return value.lower() == "on"


def _socket(value: str) -> str:
    """An absolute path to a shmrdmad switch socket."""
    problem = socket_path_problem(value)
    if problem:
        raise NicSpecError(
            f"--nic shmnet socket {value!r}: expected the {problem}"
        )
    return value


_IFACE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}")


def _iface(value: str) -> str:
    """A host network interface name (lan=)."""
    if not _IFACE_RE.fullmatch(value):
        raise NicSpecError(f"lan={value!r} is not a network interface name")
    return value


def _node(value: str) -> int:
    """Read a bounded decimal NUMA node; topology checks run at create."""
    if not value.isdigit():
        raise NicSpecError(
            f"--nic node={value!r}: expected a NUMA node number (0, 1, ...)"
        )
    return int(value)


def _net(value: str) -> str:
    """Accept one canonical TCP or o2ib network name with a 16-bit ID."""
    match = re.fullmatch(r"(tcp|o2ib)(0|[1-9][0-9]{0,4})", value)
    if match is None or int(match[2]) > 65535:
        raise NicSpecError(
            f"--nic net={value!r}: expected tcp0..tcp65535 or o2ib0..o2ib65535"
        )
    return value


def _subnet(value: str, version: int) -> str:
    """Check a strict unicast CIDR and leave its canonical spelling."""
    # Scope IDs belong to link-local addresses, not reusable data subnets.
    if "%" in value:
        raise NicSpecError(
            f"--nic subnet={value!r}: scope IDs are not supported"
        )
    try:
        network = ipaddress.ip_network(value, strict=True)
    except ValueError as exc:
        raise NicSpecError(f"--nic subnet={value!r}: {exc}") from None
    if network.version != version:
        raise NicSpecError(f"--nic subnet={value!r}: expected IPv{version}")
    # Ordinary data subnets need at least two distinct host addresses.
    maximum = 30 if version == 4 else 126
    if network.prefixlen > maximum:
        raise NicSpecError(
            f"--nic subnet={value!r}: IPv{version} prefix must be /{maximum} or shorter"
        )
    forbidden = (
        (
            "0.0.0.0/8",
            "127.0.0.0/8",
            "169.254.0.0/16",
            "224.0.0.0/4",
            "240.0.0.0/4",
        )
        if version == 4
        else ("::/128", "::1/128", "fe80::/10", "ff00::/8")
    )
    if any(
        network.overlaps(ipaddress.ip_network(block)) for block in forbidden
    ):
        raise NicSpecError(
            f"--nic subnet={value!r}: expected a unicast network"
        )
    return str(network)


def _subnet4(value: str) -> str:
    """Read a data NIC's IPv4 subnet."""
    return _subnet(value, 4)


def _subnet6(value: str) -> str:
    """Read a data NIC's IPv6 subnet."""
    return _subnet(value, 6)


@dataclass(frozen=True)
class _Key:
    field: str
    types: tuple[str, ...]
    convert: Callable[[str], object]


# Tag order is shared with the guest. Zero is reserved for omitted keys.
_LIMITS = {
    "max_qp_wr": 16384,
    "max_send_sge": 16,
    "max_recv_sge": 16,
    "max_cqe": 1048575,
    "max_fast_reg_page_list_len": 4096,
}


def _limit_key(key: str, maximum: int) -> _Key:
    def parse(value: str) -> int:
        if not re.fullmatch("[0-9]+", value) or not 1 <= int(value) <= maximum:
            raise NicSpecError(f"--nic shmrdma {key} must be 1 to {maximum}")
        return int(value)

    return _Key(key, ("shmrdma",), parse)


# key -> where it goes and who takes it.  Iteration order is the order
# str() writes the keys in.
_KEYS: dict[str, _Key] = {
    "bdf": _Key("bdf", ("passthrough",), _bdf),
    # Not passthrough: the guest sets the node of the NIC it finds as
    # ethN, and a passed-through device need not appear as ethN.
    "node": _Key("node", ("tcp", "softroce", "shmnet", "shmrdma"), _node),
    "net": _Key("net", ("tcp", "softroce", "shmnet", "shmrdma"), _net),
    "subnet": _Key(
        "subnet", ("tcp", "softroce", "shmnet", "shmrdma"), _subnet4
    ),
    "subnet6": _Key(
        "subnet6", ("tcp", "softroce", "shmnet", "shmrdma"), _subnet6
    ),
    "socket": _Key("socket", ("shmnet",), _socket),
    "queues": _Key("queues", ("shmnet",), _queues),
    "tso": _Key("tso", ("shmnet",), _on_off),
    # Not passthrough: a real device reports its own speed.
    "speed": _Key("speed", ("tcp", "softroce"), parse_speed),
    "lan": _Key("lan", ("tcp",), _iface),
    **{k: _limit_key(k, v) for k, v in _LIMITS.items()},
}

# The key a type's first item may give without "key=".
_POSITIONAL: dict[str, str] = {"passthrough": "bdf", "shmnet": "socket"}

_DEFAULTS = {f.name: f.default for f in fields(NicSpec)}


def _keys_hint(nic_type: str) -> str:
    """List only the keys accepted by this NIC type."""
    keys = [key for key, k in _KEYS.items() if nic_type in k.types]
    if not keys:
        return f" (type {nic_type!r} takes no keys)"
    return f" (keys for {nic_type!r}: {', '.join(keys)})"


def load_stored(raw: str) -> NicSpec:
    """A spec read back from an ``.info`` file.

    ltvm before this parser stored whatever followed ``TYPE:`` and used
    it only for passthrough, so a stored ``tcp:<junk>`` loads as plain
    ``tcp`` rather than making the VM unreadable.
    """
    try:
        return NicSpec.parse(raw)
    except NicSpecError:
        nic_type = raw.partition(":")[0].strip().lower()
        # Only the old positional junk spelling is compatible. A broken
        # keyed spec must not silently discard its stored network layout.
        if (
            nic_type in NIC_TYPES
            and nic_type != "passthrough"
            and "=" not in raw
        ):
            return NicSpec(type=nic_type)
        raise


def numa_problem(nics: list[NicSpec], numa_nodes: int) -> str | None:
    """Why a NIC's node= does not fit *numa_nodes*, or None if all do."""
    for idx, nic in enumerate(nics, start=1):
        if nic.node is None:
            continue
        if numa_nodes < 2:
            return (
                f"--nic {nic} (eth{idx}) needs --numa-nodes 2 or more "
                f"(the VM has {numa_nodes})"
            )
        if nic.node >= numa_nodes:
            return (
                f"--nic {nic} (eth{idx}): node {nic.node} does not exist; "
                f"the VM's {numa_nodes} NUMA nodes are 0-{numa_nodes - 1}"
            )
    return None
