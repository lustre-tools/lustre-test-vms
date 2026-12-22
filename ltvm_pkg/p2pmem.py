"""--p2pmem: PCI peer-to-peer DMA memory for a VM.

The VM gets QEMU's ivshmem-plain device, whose BAR 2 is a shared memfd,
and the guest's ltvm_p2pmem.ko (built with shmrdma.ko) publishes that
BAR as P2PDMA memory: /sys/bus/pci/devices/<bdf>/p2pmem/allocate.  It
stands in for a GPU's or an NVMe CMB's memory when testing P2PDMA users
such as Lustre's direct I/O path.

Because the BAR is fd-backed RAM, QEMU hands it to vhost-user backends
with the guest's RAM, so shmrdmad can read and write it: an o2ib
transfer from P2P memory really moves the data.

The kernel allows P2P between two devices when they share a PCIe
switch, or through a host bridge it trusts (AMD Zen and later, a few
Intel Xeons).  QEMU's q35 host bridge is not on that list, so on an
Intel host the provider and the RDMA device must share a switch.
``near=`` puts the provider and one RDMA device under one emulated
switch (x3130); ``near=none`` leaves the provider on the root bus.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .nic_spec import NicSpec
    from .vm_state import VMInfo

# ivshmem's BAR must be a power of two; the kernel maps P2P memory in
# 2 MiB subsections.
MIN_MB = 2
MAX_MB = 64 * 1024

# Slot numbers for the switch's ports; chassis numbers clear of the
# passthrough root ports (one per NIC index).
_CHASSIS = 200

_SIZE_RE = re.compile(r"^(\d+)([MmGg])?$")


class P2PMemError(ValueError):
    """A --p2pmem spec ltvm cannot use."""


@dataclass(frozen=True)
class P2PMem:
    """A parsed --p2pmem spec.

    ``near`` is "auto" (eth0's --shmrdma device, else the first --nic
    shmrdma NIC's), "none", or a NIC name (eth0, ethN).
    """

    size_mb: int
    near: str = "auto"

    def __str__(self) -> str:
        size = (
            f"{self.size_mb // 1024}G"
            if self.size_mb % 1024 == 0
            else f"{self.size_mb}M"
        )
        return size if self.near == "auto" else f"{size}:near={self.near}"


def _size_mb(value: str) -> int:
    m = _SIZE_RE.match(value)
    if not m:
        raise P2PMemError(
            f"--p2pmem size {value!r}: give a size such as 64M or 1G"
        )
    mb = int(m.group(1)) * (1024 if (m.group(2) or "M") in "Gg" else 1)
    if mb < MIN_MB or mb > MAX_MB or mb & (mb - 1):
        raise P2PMemError(
            f"--p2pmem size {value!r}: must be a power of two from "
            f"{MIN_MB}M to {MAX_MB // 1024}G (ivshmem's BAR)"
        )
    return mb


def parse(spec: str) -> P2PMem:
    """Parse ``SIZE[:near=auto|none|ethN]``."""
    size, _, rest = spec.partition(":")
    near = "auto"
    for kv in filter(None, rest.split(",")):
        key, eq, val = kv.partition("=")
        if key != "near" or not eq:
            raise P2PMemError(
                f"--p2pmem {spec!r}: unknown option {kv!r} (near=auto, "
                "near=none or near=ethN)"
            )
        if val not in ("auto", "none") and not re.fullmatch(r"eth\d+", val):
            raise P2PMemError(
                f"--p2pmem {spec!r}: near= takes auto, none or ethN"
            )
        near = val
    return P2PMem(_size_mb(size), near)


def rdma_nics(shmrdma: str, nics: Sequence[NicSpec]) -> list[str]:
    """The NICs that have a shmrdma device, eth0 first."""
    out = ["eth0"] if shmrdma else []
    out += [f"eth{i}" for i, n in enumerate(nics, 1) if n.type == "shmrdma"]
    return out


def near_nic(vm: VMInfo, p: P2PMem) -> str | None:
    """The NIC whose RDMA device shares the provider's switch, if any."""
    if p.near == "none":
        return None
    nics = rdma_nics(vm.shmrdma, vm.nics)
    if p.near == "auto":
        return nics[0] if nics else None
    return p.near


def problem(spec: str, shmrdma: str, nics: Sequence[NicSpec]) -> str | None:
    """Why a VM with *shmrdma* and *nics* cannot have *spec*, or None."""
    try:
        p = parse(spec)
    except P2PMemError as e:
        return str(e)
    have = rdma_nics(shmrdma, nics)
    if p.near not in ("auto", "none") and p.near not in have:
        return (
            f"--p2pmem near={p.near}: that NIC has no shmrdma device "
            f"(RDMA NICs: {', '.join(have) or 'none'})"
        )
    return None


@dataclass
class QemuPlan:
    """QEMU arguments for a VM's P2P memory.

    ``args`` go with the other devices; ``rdma_bus`` is the bus= the
    named NIC's shmrdma device takes (empty for the root bus).
    """

    args: list[str]
    near: str | None
    rdma_bus: str


def qemu_plan(
    vm: VMInfo, backend: str, *, shared: bool = True
) -> QemuPlan | None:
    """The devices for *vm*'s --p2pmem, or None without one.

    *backend* backs BAR 2. With shmrdma it must be shared.
    """
    if not vm.p2pmem:
        return None
    p = parse(vm.p2pmem)
    near = near_nic(vm, p)
    sharing = ",share=on" if shared else ""
    args = [
        "-object",
        f"{backend},id=p2pmem0,size={p.size_mb}M{sharing}",
    ]
    device = "ivshmem-plain,id=p2pmemdev0,memdev=p2pmem0"
    if not shared:
        device += ",master=on"
    if near is None:
        args += ["-device", device]
        return QemuPlan(args, None, "")
    args += [
        "-device",
        f"pcie-root-port,id=p2prp0,chassis={_CHASSIS}",
        "-device",
        "x3130-upstream,id=p2psw0,bus=p2prp0",
        "-device",
        f"xio3130-downstream,id=p2pdn0,bus=p2psw0,chassis={_CHASSIS + 1},"
        "slot=0",
        "-device",
        f"xio3130-downstream,id=p2pdn1,bus=p2psw0,chassis={_CHASSIS + 2},"
        "slot=1",
        "-device",
        f"{device},bus=p2pdn0",
    ]
    return QemuPlan(args, near, "p2pdn1")


# Guest-side check: the published P2P memory, one line per device.
GUEST_CHECK = (
    "for d in /sys/bus/pci/devices/*/p2pmem; do "
    '[ -e "$d/published" ] || continue; '
    'echo "$(basename "$(dirname "$d")") $(cat "$d/published") '
    '$(cat "$d/size")"; done'
)
