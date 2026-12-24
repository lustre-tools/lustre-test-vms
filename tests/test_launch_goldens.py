"""Characterization goldens for the QEMU command line.

Each case runs real ``ltvm`` commands on a simulated host
(tests/golden_host.py) and compares everything they did to the host
with a file under tests/goldens/launch/: the commands run, then QEMU's
argv one argument per line.  The order of the devices decides the
guest's PCI addresses and whether a memory snapshot still loads, so any
difference fails, order included.

These pin today's behaviour; they are not a specification.  A change
that means to alter the command line regenerates them with
``LTVM_UPDATE_GOLDENS=1 pytest tests/test_launch_goldens.py`` and the
diff is reviewed with the change.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.golden_host import (
    GOLDENS,
    LINUX,
    MACOS,
    PASSTHROUGH_BDF,
    HostKind,
    check_golden,
    check_no_strays,
    make_host,
)

DIR = GOLDENS / "launch"
OWNER = ("--owner", "golden")
# Not an ltvm command: rewrites the VM's record.
FORGET_MACHINE = "forget-machine"


@dataclass(frozen=True)
class Case:
    name: str
    steps: tuple[tuple[str, ...], ...]
    env: tuple[tuple[str, str], ...] = ()


def create(name: str, *args: str) -> tuple[str, ...]:
    return ("create", name, "rocky9", *OWNER, *args)


def one(case: str, *args: str) -> Case:
    """A case that creates the VM co1-vm with *args*."""
    return Case(case, (create("co1-vm", *args),))


# Every case runs on both hosts.  One that master refuses on a host
# pins the refusal: its golden records the exit code and that no QEMU
# started.
COMMON = [
    one("default"),
    one("mem-vcpus", "--mem", "6144", "--vcpus", "4"),
    one("disks", "--mdt-disks", "2", "--ost-disks", "4", "--disk-size", "1G"),
    one("no-data-disks", "--mdt-disks", "0", "--ost-disks", "0"),
    one("root-size", "--root-size", "16G"),
    one("nvme", "--nvme", "2G", "--nvme", "512M"),
    one("ost-pi-512", "--ost-pi", "512"),
    one("ost-pi-4096", "--ost-pi", "4096"),
    one("ost-pi-mixed", "--ost-pi", "mixed", "--ost-disks", "3"),
    one("disk-prealloc", "--disk-prealloc", "--nvme", "1G"),
    one("disk-prealloc-full", "--disk-prealloc=full"),
    *(
        one(f"disk-cache-{mode}", "--disk-cache", mode, "--nvme", "1G")
        for mode in (
            "none",
            "writeback",
            "writethrough",
            "directsync",
            "unsafe",
        )
    ),
    one("disk-dir", "--disk-dir", "@ROOT@/disks"),
    one("nic-tcp", "--nic", "tcp"),
    one("nic-softroce", "--nic", "softroce"),
    one(
        "nic-extras",
        "--nic",
        "tcp:speed=25000",
        "--nic",
        "softroce:net=o2ib1",
        "--nic",
        "tcp:speed=0",
    ),
    one("nic-shmnet", "--nic", "shmnet"),
    one("nic-shmnet-queues", "--nic", "shmnet:queues=4,tso=off"),
    one("nic-shmrdma", "--nic", "shmrdma"),
    one("nic-shmrdma-two", "--nic", "shmrdma", "--nic", "shmrdma"),
    one("nic-passthrough", "--nic", f"passthrough:{PASSTHROUGH_BDF}"),
    one(
        "nic-mixed",
        "--shmrdma",
        "--nic",
        "tcp",
        "--nic",
        "shmrdma",
        "--nic",
        f"passthrough:{PASSTHROUGH_BDF}",
    ),
    one("eth0-speed-none", "--eth0-speed", "0"),
    one("shmrdma", "--shmrdma"),
    one("pin", "--pin", "--vcpus", "4"),
    one("no-pin", "--no-pin"),
    one("numa-nodes", "--numa-nodes", "2", "--vcpus", "4", "--mem", "4096"),
    one(
        "numa-dist",
        "--numa-nodes",
        "3",
        "--vcpus",
        "3",
        "--mem",
        "3072",
        "--numa-dist",
        "10,15,17;15,10,15;17,15,10",
    ),
    one(
        "numa-nic-node",
        "--numa-nodes",
        "2",
        "--vcpus",
        "4",
        "--nic",
        "tcp:node=1",
        "--nic",
        "softroce",
    ),
    one("numa-shmrdma", "--numa-nodes", "2", "--vcpus", "4", "--shmrdma"),
    one("host-node", "--host-node", "1"),
    one("host-node-shmrdma", "--host-node", "0", "--shmrdma"),
    one("host-node-pin", "--host-node", "1", "--pin"),
    one("l3-bind", "--l3-bind"),
    one("no-l3-bind", "--no-l3-bind"),
    one("p2pmem", "--p2pmem", "64M"),
    one("p2pmem-near-shmrdma", "--shmrdma", "--p2pmem", "1G"),
    one(
        "p2pmem-near-nic",
        "--nic",
        "shmrdma",
        "--nic",
        "shmrdma",
        "--p2pmem",
        "64M:near=eth2",
    ),
    one("p2pmem-near-none", "--shmrdma", "--p2pmem", "64M:near=none"),
    one("timewarp", "--timewarp"),
    one("disable-nesting", "--disable-nesting"),
    one("nesting", "--nesting"),
    one("arch-x86_64", "--arch", "x86_64"),
    one("arch-aarch64", "--arch", "aarch64"),
    one("no-ksm", "--no-ksm"),
    one("kdump", "--kdump"),
    one("no-page-reporting", "--no-page-reporting"),
    one("no-guest-reclaim", "--no-guest-reclaim"),
    one("kernel-args", "--kernel-args", "slub_debug=FZPU panic=5"),
    one("explicit-ip", "--ip", "@NET@.77"),
    Case(
        "failover-pair",
        (
            create("co2-mds", "--share-disks", "--mdt-disks", "2"),
            create("co2-mds-fo", "--disks-from", "co2-mds"),
        ),
    ),
    Case(
        "failover-pair-nvme",
        (
            create("co2-oss", "--share-disks", "--ost-disks", "2"),
            create("co2-oss-fo", "--disks-from", "co2-oss", "--nvme", "1G"),
        ),
    ),
    # The start path, after a stop, against the create path.
    Case(
        "stop-start",
        (
            create("co1-vm", "--nic", "tcp", "--nvme", "1G"),
            ("stop", "co1-vm"),
            ("start", "co1-vm"),
        ),
    ),
    # A VM from before ltvm recorded the machine type starts with the
    # command line it was made with, which its memory snapshots depend
    # on; a VM made next to it gets the versioned type.
    Case(
        "before-machine-type",
        (
            create("co1-old", "--nic", "tcp"),
            ("stop", "co1-old"),
            (FORGET_MACHINE, "co1-old"),
            ("start", "co1-old"),
            create("co1-new", "--nic", "tcp"),
        ),
    ),
    # `vm set` changes what the next start launches.
    Case(
        "set-then-start",
        (
            create("co1-vm"),
            ("stop", "co1-vm"),
            (
                "vm",
                "set",
                "co1-vm",
                "--vcpus",
                "4",
                "--mem",
                "4096",
                "--numa-nodes",
                "2",
                "--disk-cache",
                "none",
            ),
            ("start", "co1-vm"),
        ),
    ),
    Case(
        "cluster-failover",
        (
            (
                "cluster",
                "create",
                "co2",
                "rocky9",
                "mgs+mds:co2-mds:1",
                "oss:co2-oss:2",
                "client:co2-c1",
                "--failover",
                "co2-mds-fo=co2-mds",
                *OWNER,
            ),
        ),
    ),
    Case(
        "cluster-options",
        (
            (
                "cluster",
                "create",
                "co3",
                "rocky9",
                "mgs+mds+oss:co3-srv:1:2",
                "client:co3-c1",
                "--nic",
                "softroce",
                "--client-nvme",
                "1G",
                "--ost-pi",
                "4096",
                "--disk-cache",
                "writeback",
                "--vcpus",
                "4",
                "--mem",
                "3072",
                *OWNER,
            ),
        ),
    ),
    Case(
        "force-tcg",
        (create("co1-vm"),),
        env=(("LTVM_FORCE_TCG", "1"),),
    ),
]

# Host variants run with a smaller set of cases each.
LINUX_CLASSIC = dataclasses.replace(LINUX, name="linux-classic", mode="classic")
LINUX_ROOT = dataclasses.replace(LINUX, name="linux-root", mode="root")
LINUX_L3 = dataclasses.replace(LINUX, name="linux-l3", l3=True)
LINUX_NO_LIBNUMA = dataclasses.replace(
    LINUX, name="linux-no-libnuma", libnuma=False
)
LINUX_NO_NUMACTL = dataclasses.replace(
    LINUX, name="linux-no-numactl", libnuma=False, numactl=False
)
LINUX_VHOST = dataclasses.replace(LINUX, name="linux-vhost", vhost_net=True)
LINUX_CLASSIC_VHOST = dataclasses.replace(
    LINUX_CLASSIC, name="linux-classic-vhost", vhost_net=True
)
LINUX_SCOPE = dataclasses.replace(LINUX, name="linux-scope", guest_scope=True)
LINUX_ARM = dataclasses.replace(
    LINUX, name="linux-arm64", machine="aarch64", nested_apple=True
)
MACOS_14 = dataclasses.replace(MACOS, name="macos-14", macos_version="14.6")
MACOS_NO_EL2 = dataclasses.replace(MACOS, name="macos-no-el2", hvf_el2=False)

_by_name = {c.name: c for c in COMMON}
VARIANTS: list[tuple[HostKind, list[str]]] = [
    (LINUX, list(_by_name)),
    (MACOS, list(_by_name)),
    (
        LINUX_CLASSIC,
        [
            "default",
            "nic-extras",
            "nic-shmrdma",
            "nic-passthrough",
            "shmrdma",
            "pin",
            "stop-start",
            "before-machine-type",
            "failover-pair",
        ],
    ),
    (
        LINUX_ROOT,
        ["default", "nic-extras", "shmrdma", "stop-start", "cluster-failover"],
    ),
    (
        LINUX_L3,
        ["default", "l3-bind", "no-l3-bind", "pin", "host-node", "mem-vcpus"],
    ),
    (LINUX_NO_LIBNUMA, ["host-node", "host-node-shmrdma"]),
    (LINUX_NO_NUMACTL, ["host-node"]),
    (LINUX_VHOST, ["default", "nic-extras"]),
    (LINUX_CLASSIC_VHOST, ["nic-extras"]),
    (LINUX_SCOPE, ["default", "host-node-pin", "kdump", "nic-passthrough"]),
    (LINUX_ARM, ["default", "arch-x86_64", "numa-nodes", "force-tcg"]),
    (MACOS_14, ["default", "disable-nesting"]),
    (MACOS_NO_EL2, ["default"]),
]

PARAMS = [
    pytest.param(kind, _by_name[case], id=f"{kind.name}-{case}")
    for kind, cases in VARIANTS
    for case in cases
]


def golden_path(kind: HostKind, case: Case) -> Path:
    return DIR / f"{kind.name}-{case.name}.txt"


def describe(kind: HostKind) -> str:
    extra = [
        f"{f.name}={getattr(kind, f.name)}"
        for f in dataclasses.fields(kind)
        if f.name not in ("name", "system", "machine")
        and getattr(kind, f.name) != getattr(LINUX, f.name)
    ]
    return " ".join([kind.system, kind.machine, *extra])


def run_case(
    kind: HostKind,
    case: Case,
    root: Path,
    mp: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str:
    host = make_host(kind, root, mp)
    (root / "disks").mkdir()
    lines = [f"# host: {kind.name} ({describe(kind)})"]
    for var, value in case.env:
        mp.setenv(var, value)
        lines.append(f"# env: {var}={value}")
    for step in case.steps:
        if step[0] == FORGET_MACHINE:
            host.forget_machine(step[1])
            lines.append(f"# {step[1]}: MACHINE dropped from its record")
            continue
        lines += host.play(step, capsys)
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize(("kind", "case"), PARAMS)
def test_launch_golden(
    kind: HostKind,
    case: Case,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    text = run_case(kind, case, tmp_path / "host", monkeypatch, capsys)
    check_golden(golden_path(kind, case), text)


def test_every_golden_has_a_case() -> None:
    check_no_strays(
        DIR,
        {
            golden_path(kind, _by_name[c]).name
            for kind, cs in VARIANTS
            for c in cs
        },
    )
