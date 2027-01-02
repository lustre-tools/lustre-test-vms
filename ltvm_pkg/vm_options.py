"""The options that shape a new VM.

``OPTIONS`` lists each one once.  ``ltvm create`` and ``ltvm cluster
create`` both build their parsers from it, so a new option reaches both,
unless ``CLUSTER_WHITEOUTS`` says why a cluster does not take it.  Options
only a cluster has are declared in ``cli/cluster.py``.

Their dry runs, ``ltvm vm set`` and the warning of a ``create`` that finds
the VM there use the table too.  A new option has ``set_help``, or
``fixed``, or neither when it is about the create and not about the VM.

``VMOptions`` carries their values as one object: from the parsed
arguments to the ``ltvm create`` of each of a cluster's nodes, and to the
VM's record.  An option that goes there needs a field of its name in it, and
one that is recorded as given a field of its name in ``VMInfo``.
"""

from __future__ import annotations

import argparse
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from typing import Any, Literal

from . import timewarp_nodes
from .completion import complete_directories, complete_vms
from .nic_spec import DEFAULT_SPEED, NicSpecError, parse_speed
from .vm_state import (
    DISK_CACHE_MODES,
    DISK_PREALLOC_MODES,
    default_disk_cache,
)


def _wait_seconds(value: str) -> int:
    """argparse type for --wait: a whole, non-negative number of seconds."""
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"not a whole number of seconds: {value!r}"
        ) from None
    if seconds < 0:
        raise argparse.ArgumentTypeError(f"cannot wait {seconds}s")
    return seconds


def _speed_arg(value: str) -> int:
    """--eth0-speed's value, as parse_speed reads it."""
    try:
        return parse_speed(value)
    except NicSpecError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


@dataclass(frozen=True)
class Option:
    """One option, as argparse takes it.

    *spelling* is what its value looks like on a command line:

    - ``value``: ``--numa-nodes N``
    - ``joined``: ``--kernel-args=VALUE``, one word, for a value that may
      start with '-' or be left out
    - ``switch``: ``--no-ksm``
    - ``tristate``: ``--pin`` or ``--no-pin``; None is the host's default
    - ``repeat``: ``--nic A --nic B``
    """

    flags: tuple[str, ...]
    help: str
    # cluster create's help: this, or *help* and *node_note*.
    node_help: str = ""
    node_note: str = ""
    spelling: Literal["value", "joined", "switch", "tristate", "repeat"] = (
        "value"
    )
    dest: str = ""
    type: Callable[[str], Any] | None = None
    default: Any = None
    metavar: str | None = None
    choices: Sequence[str] | None = None
    nargs: str | None = None
    const: str | None = None
    # `_attach_completers`, in `ltvm`, fills in those it knows by option.
    completer: Any = None
    # Options of the same group exclude each other.  Keep them adjacent:
    # argparse's usage line shows a group only then.
    group: str = ""
    # Why add_options() leaves it to the command.
    declared: str = ""
    # Whether a node's create is given it, and so VMOptions has it; and
    # whether it is given it even at the default.
    passed: bool = True
    always: bool = False
    # Whether the VM's record holds the value as given.  `create` looks up
    # or parses the rest first, and records what it made of them.
    recorded: bool = True
    # What a plan, `vm set` and a warning call it, if not its name, and how
    # its value reads there, if show() cannot tell.
    label: str = ""
    text: Callable[[Any], str] | None = None
    # `ltvm vm set`'s help, if that changes it, and the word there for the
    # default.  *fixed*: only a new VM can have another value.
    set_help: str = ""
    unset: str = ""
    fixed: bool = False

    @property
    def name(self) -> str:
        """Its attribute in the parsed arguments."""
        long = next(f for f in self.flags if f.startswith("--"))
        return self.dest or long[2:].replace("-", "_")

    @property
    def title(self) -> str:
        return self.label or self.name.replace("_", " ")

    @property
    def set_flag(self) -> str:
        """Its flag in `vm set`, where --no-ksm is --ksm off."""
        return self.flags[-1].replace("--no-", "--")

    @property
    def set_name(self) -> str:
        """Its attribute in the arguments of `vm set`."""
        return self.set_flag[2:].replace("-", "_")

    def add_to(
        self, parser: argparse._ActionsContainer, *, cluster: bool
    ) -> None:
        text = self.help
        if cluster:
            text = self.node_help or text + self.node_note
        how: dict[str, Any]
        if self.spelling == "switch":
            how = {"action": "store_true"}
        elif self.spelling == "tristate":
            how = {"action": argparse.BooleanOptionalAction, "default": None}
        else:
            how = {
                "action": "append" if self.spelling == "repeat" else "store",
                "type": self.type,
                "default": self.default,
                "metavar": self.metavar,
                "choices": self.choices,
                "nargs": self.nargs,
                "const": self.const,
            }
        action = parser.add_argument(
            *self.flags, dest=self.name, help=text, **how
        )
        if self.completer:
            action.completer = self.completer  # type: ignore[attr-defined]

    def add_to_set(self, parser: argparse._ActionsContainer) -> None:
        """Declare it for `vm set`, where None is not given.  from_set()
        reads what may be the word for the default."""
        how: dict[str, Any] = {"metavar": self.metavar, "type": self.type}
        if self.spelling in ("switch", "tristate"):
            on_off = ["on", "off"]
            if self.spelling == "tristate":
                on_off.append("default")
            how = {"choices": on_off}
        elif self.unset:
            how = (
                {"choices": [*self.choices, self.unset]}
                if self.choices
                else {"metavar": f"{self.metavar}|{self.unset}"}
            )
        parser.add_argument(
            self.set_flag, dest=self.set_name, help=self.set_help, **how
        )

    def from_set(self, value: Any) -> Any:
        """The value that *value*, given to `vm set`, stands for."""
        if self.spelling == "tristate":
            return {"on": True, "off": False}.get(value)
        if self.spelling == "switch":
            return (value == "on") is (self.set_flag == self.flags[-1])
        if self.unset and value == self.unset:
            return _DEFAULTS[self.name]
        return self.type(value) if self.type else value

    def show(self, value: Any) -> str:
        """*value* in words, as `vm set` takes it where it takes one."""
        if self.text:
            return self.text(value)
        if self.spelling == "tristate" and value is None:
            return "default"
        if self.spelling in ("switch", "tristate"):
            on = bool(value) is (self.set_flag == self.flags[-1])
            return "on" if on else "off"
        if value in (None, "", ()):
            return self.unset or "(none)"
        if self.spelling == "repeat":
            return ", ".join(map(str, value))
        return str(value)

    def words(self, value: Any) -> list[str]:
        """*value* as it is typed, with the last of the flags."""
        flag = self.flags[-1]
        if self.spelling == "joined":
            return [f"{flag}={value}"]
        if self.spelling == "switch":
            return [flag]
        if self.spelling == "tristate":
            return [flag if value else f"--no-{flag[2:]}"]
        values = value if self.spelling == "repeat" else [value]
        return [word for v in values for word in (flag, str(v))]


_OWN_DISKS = "  Applies to every node with its own disks."


def _eth0_speed_help(where: str = "") -> str:
    return (
        f"Link speed the mgmt NIC (eth0) advertises{where}, in Mbps; "
        f"0 or 'none' advertises none.  Default {DEFAULT_SPEED}, "
        "from which LNet's socklnd picks conns_per_peer 4; an extra "
        "NIC takes speed= in its --nic spec."
    )


def _backend_help(who: str) -> str:
    return (
        f"How the {who}. whpx uses Windows QEMU on the "
        "Windows Hypervisor Platform from WSL2. The default is "
        "/etc/ltvm.conf's [whpx] default, else native. See docs/WHPX.md."
    )


def _numa_dist_help(where: str) -> str:
    return (
        f"NUMA distance table {where}, rows split by ';' and values "
        "by ',', e.g. '10,15,17;15,10,15;17,15,10': N x N for "
        "--numa-nodes N, 10 on the diagonal, 11-255 elsewhere, may "
        "be asymmetric.  Default: QEMU's 10 local, 20 remote."
    )


_NUMA_DIST_FILE_HELP = (
    "Read the distance table from FILE, which holds the output "
    "of `numactl -H` (or only its 'node distances:' block)."
)


def speed_text(speed: int | None) -> str:
    """An eth0 speed, as --eth0-speed gives it or a VM's record has it."""
    if speed is None:
        return f"default ({DEFAULT_SPEED})"
    return str(speed) if speed else "none"


def _on_off_help(what: str, default: str, flag: str) -> str:
    return f"{what} ('default' for {default}), as `ltvm create {flag}`"


OPTIONS: tuple[Option, ...] = (
    Option(
        ("--vcpus",),
        type=int,
        default=2,
        always=True,
        help="vCPU count (default: 2)",
        node_help="vCPUs per node (default: 2)",
        set_help="New vCPU count",
    ),
    Option(
        ("--require-new",),
        recorded=False,
        spelling="switch",
        help="Fail if the VM exists",
    ),
    Option(("--creation-id",), type=uuid.UUID, help=argparse.SUPPRESS),
    Option(
        ("--mem",),
        type=int,
        help="Memory in MB (default: target's "
        "default_mem from targets.yaml, "
        "else 2048)",
        node_help="Memory per node in MB (default: the target's default_mem)",
        text="{}M".format,
        set_help="New memory size in MB",
    ),
    Option(
        ("--target",),
        recorded=False,
        declared="beside the positional target, which each command words "
        "its own way",
        help="OS target",
        fixed=True,
    ),
    Option(
        ("--arch",),
        recorded=False,
        declared="a common option of every command",
        help="CPU architecture",
        fixed=True,
    ),
    Option(
        ("--kernel",),
        recorded=False,
        help="Kernel version to boot (default: the target's)",
        node_help="Kernel every node boots (default: the target's); "
        "`cluster deploy` then builds Lustre for it",
        fixed=True,
    ),
    Option(
        ("--variant",),
        recorded=False,
        default="base",
        help="Target variant to boot (default: base). E.g. 'mofed'.",
        node_help="Target variant every node boots (default: base). "
        "E.g. 'mofed'.",
        fixed=True,
    ),
    Option(
        ("--disk-size",),
        recorded=False,
        help="Per-disk size for the MDT/OST disks, suffix M or G "
        "(e.g. 500M, 2G); default 500M, max 100G",
        node_help="Per-disk size with suffix M or G (e.g. 500M, 2G)",
        fixed=True,
    ),
    Option(
        ("--root-size",),
        recorded=False,
        help="Root (OS) disk size, suffix M or G (e.g. 16G); default 8G, "
        "max 100G.  The guest grows its root filesystem into it on "
        "boot.",
        node_help="Root (OS) disk size per node, suffix M or G (e.g. 16G)",
        fixed=True,
    ),
    Option(
        ("--owner", "--owner-id"),
        dest="owner_id",
        metavar="ID",
        help="Opaque lifecycle owner/session ID. Explicit value overrides "
        "$LTVM_OWNER_ID; otherwise defaults to pid:<ltvm-pid>.",
        node_help="Opaque lifecycle owner/session ID, applied to every node",
    ),
    # Both counts always, including zero.  Omitting a flag lets
    # `ltvm create`'s defaults (1 MDT, 2 OST) apply, so an oss-only
    # node silently gained an MDT-slot disk ahead of its OSTs -- which
    # shifts every /dev/vd* letter past what generate_local_sh computes
    # (its disk_offset assumes exactly the disks the role asked for).
    # The result mounted fine, because the backing files are
    # identical-size scratch images, while OSTDEV1 pointed at the
    # spurious disk and the last real OST disk went unused.
    Option(
        ("--mdt-disks",),
        type=int,
        default=1,
        always=True,
        help="Number of MDT disks (default: 1)",
        fixed=True,
    ),
    Option(
        ("--ost-disks",),
        type=int,
        default=2,
        always=True,
        help="Number of OST disks (default: 2)",
        fixed=True,
    ),
    Option(
        ("-N", "--nic"),
        recorded=False,
        spelling="repeat",
        metavar="TYPE[:KEY=VALUE,...]",
        help="Add an extra NIC beyond the mgmt NIC (eth0).  Repeat for "
        "multiple.  Types: 'tcp' (plain virtio-net), 'softroce' "
        "(virtio-net with rdma_rxe brought up on it at boot, for "
        "o2iblnd without RDMA hardware), and 'passthrough:<BDF>' "
        "(bind a PCI device to vfio-pci and hand it to the guest; "
        "needs a host IOMMU).  Options follow the ':' as "
        "comma-separated key=value pairs; passthrough's BDF may "
        "omit its 'bdf=' key.  node=N (not passthrough) puts the NIC "
        "on guest NUMA node N of --numa-nodes. net= groups NICs on "
        "one LNet network; subnet= and subnet6= choose their IPv4 "
        "and IPv6 data networks (not passthrough).  "
        "'shmnet[:SOCKET]' is a virtio-net NIC on shmrdmad's "
        "host-memory switch instead of the bridge; the guest "
        "configures it as a tcp NIC (see --shmrdma), queues=N "
        "(1-8) gives it N queue pairs, and tso=off has the switch "
        "deliver MSS-sized TCP segments to it rather than 64 KB "
        "frames.  'shmrdma' is a shmnet NIC with a shmrdma RDMA "
        "device bound to it (o2ib, one more rail per NIC; see "
        "`ltvm vm link` for taking it down).  Set max_qp_wr, "
        "max_send_sge, max_recv_sge, max_cqe or "
        "max_fast_reg_page_list_len on each shmrdma NIC.  "
        "speed=MBPS (tcp, softroce) is the link speed the "
        "NIC advertises, "
        f"default {DEFAULT_SPEED}; speed=0 or speed=none advertises "
        "none, as upstream CI's VMs do.  lan=IFACE (tcp, Linux) "
        "puts the NIC on the host's own network instead of ltvm's "
        "NAT'd bridge: its TAP joins IFACE when that is a bridge, "
        "else it is a macvtap on IFACE (no change to the host's "
        "network; the VM cannot reach this host through it).  It "
        "gets no automatic address.  lan= needs `sudo ltvm install "
        "--allow-nic tcp:lan=IFACE` once per host; a passthrough "
        "device not given to VMs that way makes QEMU run as root.",
        node_help="Extra NIC applied to every node; repeat for multiple. "
        "Same syntax as `ltvm create --nic`.",
        label="extra nics",
        fixed=True,
    ),
    Option(
        ("--ost-pi",),
        choices=("512", "4096", "mixed"),
        help="Put ldiskfs OST disks on NVMe with T10 PI at this interval in "
        "bytes. Mixed alternates 4096 and 512, starting at 4096.",
        node_help="Put every OSS's ldiskfs OST disks on NVMe with T10 PI. "
        "Same intervals as create --ost-pi.",
        label="OST PI",
        fixed=True,
    ),
    Option(
        ("--nvme",),
        recorded=False,
        spelling="repeat",
        metavar="SIZE",
        help="Add a local NVMe drive, e.g. 2G or 512M (64M to 100G). "
        "Repeat for more drives.",
        fixed=True,
    ),
    Option(
        ("--share-disks",),
        spelling="switch",
        help="Let one failover partner (a VM made with --disks-from "
        "this one) open this VM's MDT/OST disks at the same time.  "
        "The disks bypass the host page cache (cache=none).",
        fixed=True,
    ),
    Option(
        ("--disks-from",),
        metavar="VM",
        completer=complete_vms,
        help="Make a failover partner: attach the MDT/OST disks of VM, "
        "which needs --share-disks, in the same order (vdb, ...) "
        "instead of disks of its own",
        fixed=True,
    ),
    Option(
        ("--disk-floor",),
        recorded=False,
        metavar="SIZE",
        help="Refuse (or with --wait, wait) while the filesystem for the "
        "VM's overlay or data disks would keep less than SIZE free once "
        "the VM has grown (its root overlay and half its data disks); 0 "
        "turns the check off (default [storage] vm_free_floor in "
        "/etc/ltvm.conf, else 15G).",
        node_note=_OWN_DISKS,
    ),
    Option(
        ("--disk-dir",),
        metavar="DIR",
        completer=complete_directories,
        help="Create MDT/OST and NVMe disks in DIR (absolute, existing) "
        "instead of the overlays directory, e.g. on another filesystem.",
        node_note=_OWN_DISKS,
        fixed=True,
    ),
    Option(
        ("--disk-cache",),
        choices=DISK_CACHE_MODES,
        metavar="MODE",
        help="QEMU cache= mode for the root overlay and the MDT/OST and "
        "NVMe disks: "
        + ", ".join(DISK_CACHE_MODES)
        + ".  Unset is unsafe (no host fsync on guest flushes), or "
        "/etc/ltvm.conf's [storage] disk_cache; 'none' bypasses the host "
        "page cache.  Shared failover disks are always none.",
        node_note=_OWN_DISKS,
        text=lambda mode: mode or f"default ({default_disk_cache()})",
        unset="default",
        set_help="New QEMU cache mode for the root overlay and data disks; "
        "'default' is ltvm's (unsafe, or [storage] disk_cache in "
        "/etc/ltvm.conf)",
    ),
    Option(
        ("--disk-prealloc",),
        spelling="joined",
        nargs="?",
        const="falloc",
        choices=DISK_PREALLOC_MODES,
        metavar="MODE",
        help="Create MDT/OST and NVMe disks fully allocated (without this "
        "option they are sparse): falloc, when no MODE is given (full when "
        "the filesystem will not), or --disk-prealloc=full to write them "
        "out.  The guest's discards then leave them allocated.",
        node_note=_OWN_DISKS,
        fixed=True,
    ),
    Option(
        ("--kernel-args",),
        spelling="joined",
        metavar="ARGS",
        help="Extra kernel command-line arguments, appended after ltvm's "
        "own on every boot (e.g. 'slub_debug=FZPU page_owner=on').  "
        "Fixed at create time.",
        node_help="Extra kernel command-line arguments for every node, as "
        "`ltvm create --kernel-args`",
        fixed=True,
    ),
    Option(
        ("--disable-nesting",),
        spelling="switch",
        group="nesting",
        help="No nested virtualization on WHPX. On a Mac, the default.",
        fixed=True,
    ),
    Option(
        ("--nesting",),
        spelling="switch",
        group="nesting",
        help="On a Mac, give the guest nested virtualization (/dev/kvm), "
        "to run VMs of its own. Off by default there, because it makes "
        "the guest much slower. M3 or later. `ltvm vm set --nesting` "
        "changes it.",
        set_help="Nested virtualization on a Mac, as `ltvm create --nesting`",
    ),
    Option(
        ("--no-fork",),
        spelling="switch",
        recorded=False,
        help="Boot the VM, and save no boot.  By default a VM starts from "
        "the saved boot of an earlier one like it, which is faster and "
        "shares its memory (docs/SAVED_BOOTS.md)",
        node_help="Boot every node independently, even when nodes can share "
        "a boot",
    ),
    Option(
        ("--no-ksm",),
        spelling="switch",
        help="Keep this VM's memory out of the host's page merging (KSM), "
        "for timing runs: a merged page costs a host fault when the "
        "guest writes it.  Costs host memory: the VM counts in full "
        "against the memory budget, [memory] overcommit or not.  "
        "WHPX guests always run without page merging. "
        "`ltvm vm set --ksm on|off` changes it on a stopped VM.",
        node_help="Keep every node's memory out of the host's page merging "
        "(KSM), as `ltvm create --no-ksm`",
        label="ksm",
        set_help="Whether the host may merge the VM's memory (KSM): 'off' "
        "is `ltvm create --no-ksm`",
    ),
    Option(
        ("--backend",),
        recorded=False,
        choices=["native", "whpx"],
        help=_backend_help("VM runs"),
        node_help=_backend_help("nodes run"),
        fixed=True,
    ),
    Option(
        ("--numa-nodes",),
        type=int,
        default=0,
        metavar="N",
        help="Simulate N NUMA nodes: the vCPUs (which N must divide) and "
        "memory split evenly, one socket per node -- for testing "
        "Lustre CPTs.  0 (the default) is none; `ltvm vm set` "
        "changes it on a stopped VM.",
        node_help="Simulated NUMA nodes on every node, as "
        "`ltvm create --numa-nodes`",
        set_help="New simulated NUMA node count (0 for none)",
    ),
    Option(
        ("--numa-dist",),
        spelling="joined",
        metavar="MATRIX",
        group="numa_dist",
        unset="default",
        help=_numa_dist_help("for --numa-nodes"),
        node_help=_numa_dist_help("for every node"),
        set_help=_numa_dist_help("('default' for QEMU's)"),
    ),
    Option(
        ("--numa-dist-file",),
        metavar="FILE",
        group="numa_dist",
        # Read once, here: a node gets the table as --numa-dist.
        passed=False,
        help=_NUMA_DIST_FILE_HELP,
        set_help=_NUMA_DIST_FILE_HELP,
    ),
    Option(
        ("--shmrdma",),
        spelling="joined",
        nargs="?",
        const="auto",
        default="",
        metavar="SOCKET",
        help="Give the VM a shmrdma device: an RDMA (RoCE) device whose "
        "transfers to other VMs on this host are one memcpy by "
        "shmrdmad, and LNet on o2ib over it.  Guest RAM becomes a "
        "shared memfd.  ltvm builds and starts the daemon for you; "
        "SOCKET names one you run yourself instead.",
        node_help="A shmrdma device on every node, with LNet on o2ib over it, "
        "as `ltvm create --shmrdma`",
        unset="none",
        set_help="Add a shmrdma device ('auto' for ltvm's daemon), or "
        "'none' to drop it",
    ),
    Option(
        ("--host-node",),
        type=int,
        default=-1,
        metavar="N",
        help="Bind the VM to host NUMA node N: guest memory is allocated "
        "there and QEMU runs on that node's CPUs.  On a multi-node "
        "host, VMs that talk to each other (and shmrdmad, see "
        "[shmrdma] nodes in /etc/ltvm.conf) on one node move data "
        "several times faster.  WHPX accepts node 0 on a single-node "
        "Windows host.  `ltvm vm set` changes it.",
        node_help="Bind every node to host NUMA node N, as "
        "`ltvm create --host-node`",
        text=lambda node: str(node) if node >= 0 else "none",
        set_help="Bind to host NUMA node N (-1 for none)",
    ),
    Option(
        ("--pin",),
        spelling="tristate",
        help="Give each vCPU thread a host core of its own, with QEMU's "
        "other threads on those cores' SMT siblings, choosing the "
        "least busy cores no other pinned VM holds, on one NUMA "
        "node (--host-node's, if given) when one has enough.  "
        "On a 2-socket EPYC host it ran a sanity subset 14%% faster "
        "on 4-vCPU guests, for a sixth less host CPU, and made no "
        "difference on 2-vCPU ones.  The cores are held from "
        "each start to the stop; too few free and the VM starts "
        "unpinned, with a warning.  Pinned cores are not reserved "
        "against unpinned VMs or other processes, which may still "
        "run on them.  --no-pin overrides [host] pin = on in "
        "/etc/ltvm.conf.  Linux and WHPX; `ltvm vm set --pin` changes it.",
        node_help="Pin every node's vCPUs to host cores of their own, as "
        "`ltvm create --pin`",
        set_help=_on_off_help(
            "Pin each vCPU to a host core of its own",
            "[host] pin in /etc/ltvm.conf",
            "--pin",
        ),
    ),
    Option(
        ("--l3-bind",),
        spelling="tristate",
        help="Run all of QEMU's threads on the CPUs of one L3 cache group "
        "(an EPYC CCX), the one with the fewest bound vCPUs, so the "
        "vCPUs keep their cache.  On by default on bare-metal Linux "
        "and WHPX hosts with more than one L3 group; on a dual EPYC "
        "7551 it cut host CPU 9%% and test time 5%%.  Not done for "
        "a --pin VM or one with more vCPUs than a group has CPUs.  "
        "--no-l3-bind overrides [host] l3_bind in /etc/ltvm.conf; "
        "`ltvm vm set --l3-bind` changes it.",
        node_help="Bind each node's QEMU to one L3 cache group, as "
        "`ltvm create --l3-bind`",
        set_help=_on_off_help(
            "Bind QEMU to one L3 cache group",
            "[host] l3_bind in /etc/ltvm.conf",
            "--l3-bind",
        ),
    ),
    Option(
        ("--page-reporting",),
        spelling="tristate",
        help="Give the guest a virtio-balloon that reports the memory it "
        "frees, which the host then takes back (free page reporting); "
        "the guest keeps all of --mem.  On by default; "
        "--no-page-reporting overrides [memory] page_reporting in "
        "/etc/ltvm.conf.  On macOS it needs ltvm's own QEMU.  `ltvm vm "
        "set --page-reporting` changes it on a stopped VM.",
        node_help="Free page reporting on every node, as "
        "`ltvm create --page-reporting`",
        set_help=_on_off_help(
            "Free page reporting",
            "[memory] page_reporting in /etc/ltvm.conf",
            "--page-reporting",
        ),
    ),
    Option(
        ("--guest-reclaim",),
        spelling="tristate",
        help="Have the guest give back the memory it has free: free page "
        "reporting down to 32 KiB blocks, and freed pages zeroed for "
        "KSM on native Linux (guest kernel arguments; --kernel-args can "
        "override each).  On by "
        "default; --no-guest-reclaim overrides [memory] guest_reclaim "
        "in /etc/ltvm.conf.  On macOS it needs ltvm's own QEMU.  `ltvm "
        "vm set --guest-reclaim` changes it on a stopped VM.",
        node_help="Guest memory reclaim on every node, as "
        "`ltvm create --guest-reclaim`",
        set_help=_on_off_help(
            "Guest memory reclaim",
            "[memory] guest_reclaim in /etc/ltvm.conf",
            "--guest-reclaim",
        ),
    ),
    Option(
        ("--init-on-free",),
        spelling="tristate",
        help="Boot the guest kernel with init_on_free=1, which zeroes "
        "each page as it is freed so that the host's KSM can take it "
        "back.  By default a part of --guest-reclaim, where KSM runs.  "
        "--no-init-on-free helps a VM that you expect to reboot over and "
        "over: there a 4 GiB VM boots in about 4 s, not 11 to 13.  Do not "
        "use it otherwise: "
        "the VM then holds more of the host's memory for as long as it "
        "runs.  `ltvm vm set --init-on-free` changes it on a stopped VM.",
        node_help="init_on_free=1 on every node, as "
        "`ltvm create --init-on-free`",
        label="init_on_free",
        set_help="Zero freed pages in the guest ('default' for what guest "
        "reclaim makes of it).  off boots a 4 GiB VM in about 4 s, not 11 "
        "to 13, on a host with KSM: for a VM that you expect to reboot "
        "over and over, and not otherwise, as it holds more of the host's "
        "memory",
    ),
    Option(
        ("--kdump",),
        spelling="tristate",
        help="Collect crashes with kdump in the guest, as before: "
        "crashkernel memory reserved and a crash kernel loaded.  "
        "Off by default: QEMU dumps the guest's memory from the host "
        "when it panics.  --kdump overrides [crash] kdump in "
        "/etc/ltvm.conf; `ltvm vm set --kdump` changes it on a "
        "stopped VM.",
        node_help="In-guest kdump on every node, as `ltvm create --kdump`",
        set_help=_on_off_help(
            "In-guest kdump", "[crash] kdump in /etc/ltvm.conf", "--kdump"
        ),
    ),
    Option(
        ("--p2pmem",),
        default="",
        metavar="SIZE[:near=NIC]",
        help="Give the VM SIZE (a power of two, e.g. 64M or 1G) of PCI "
        "P2PDMA memory, published at /sys/bus/pci/devices/<bdf>/"
        "p2pmem/allocate, for testing P2PDMA users such as Lustre "
        "direct I/O.  shmrdma devices can DMA to it.  near=NIC "
        "(default auto: eth0's --shmrdma device, else the first "
        "--nic shmrdma) puts it and that NIC's RDMA device under one "
        "PCIe switch, which an Intel host needs for P2P; near=none "
        "leaves it on the root bus.",
        node_help="P2PDMA memory on every client node, as "
        "`ltvm create --p2pmem`",
        unset="none",
        set_help="Add or change P2PDMA memory, as `ltvm create --p2pmem`, or "
        "'none' to drop it",
    ),
    Option(
        ("--eth0-speed",),
        type=_speed_arg,
        metavar="MBPS",
        help=_eth0_speed_help(),
        node_help=_eth0_speed_help(" on every node"),
        text=speed_text,
        unset="default",
        set_help="New link speed for eth0 in Mbps; 0 or 'none' advertises "
        f"none, 'default' is ltvm's ({DEFAULT_SPEED})",
    ),
    # What no node is given, or not as one of its options.
    Option(("--ip",), passed=False, help="Static IP address", fixed=True),
    Option(
        ("--image",), passed=False, help="Explicit base image path", fixed=True
    ),
    Option(
        ("--timewarp",),
        spelling="tristate",
        passed=False,
        help="Skip the guest's idle time in the commands on this VM, as "
        "`ltvm vm timewarp NAME on` does later (docs/TIMEWARP.md).  Default: "
        "a single VM is made so that it can be turned on, where the target "
        "and the host allow it.  --no-timewarp leaves that out, which are "
        "the kernel arguments nohz=on ibt=off, and for good",
        fixed=True,
    ),
    Option(
        ("--host",),
        metavar="HOST",
        passed=False,
        help="Create the VM on another host, an ssh destination "
        "([user@]host[:port]) with the same ltvm installed. Commands about "
        "the VM then work from here: those on the VM itself go to its "
        "host, and deploys, exec and suites reach it through that host",
        node_help="Run every node on HOST, but those --node-host puts "
        "elsewhere (VM=local for this host). A cluster whole on one host "
        "needs no NIC on a shared network",
    ),
    Option(
        ("--dry-run", "-n"),
        spelling="switch",
        passed=False,
        help="Resolve and validate everything, print what would be "
        "created, and write nothing.  Needs no root.",
        node_help="Print the node plan and create nothing.  Needs no root.",
    ),
    Option(
        ("--wait",),
        type=_wait_seconds,
        default=0,
        metavar="SECONDS",
        passed=False,
        help="When the host has no room for the VM (memory, CPU or disk "
        "space), wait up to SECONDS for it instead of failing at once "
        "(default: 0)",
        node_help="When the host has no room for a node (memory, CPU or disk "
        "space), the node waits up to SECONDS for it instead of failing "
        "at once (default: 0)",
    ),
)

# What `cluster create` does not take, and why.  Its parser then does not
# know the option at all.
CLUSTER_WHITEOUTS = {
    "ip": "each node gets its own address",
    "image": "nodes take their target's image",
    "mdt_disks": "the node spec gives them",
    "ost_disks": "the node spec gives them",
    "nvme": "--client-nvme and --node-nvme say which nodes",
    "share_disks": "--failover sets up the pair",
    "disks_from": "--failover sets up the pair",
    "creation_id": "internal; cluster create makes its own",
    "timewarp": timewarp_nodes.WHY,
    "require_new": "cluster create always passes it to its nodes",
}
if _stale := CLUSTER_WHITEOUTS.keys() - {o.name for o in OPTIONS}:
    raise ValueError(f"CLUSTER_WHITEOUTS names no option: {sorted(_stale)}")


def add_options(
    parser: argparse.ArgumentParser,
    options: Sequence[Option] = OPTIONS,
    *,
    cluster: bool = False,
    whiteouts: Mapping[str, str] | None = None,
) -> None:
    """Declare *options* on *parser*: for one VM, or with *cluster* those a
    cluster takes, worded for its nodes.  *whiteouts* are the ones to leave
    out, here CLUSTER_WHITEOUTS for a cluster and none for a VM."""
    if whiteouts is None:
        whiteouts = CLUSTER_WHITEOUTS if cluster else {}
    groups: dict[str, argparse._ActionsContainer] = {"": parser}
    for option in options:
        if option.declared or option.name in whiteouts:
            continue
        if option.group not in groups:
            groups[option.group] = parser.add_mutually_exclusive_group()
        option.add_to(groups[option.group], cluster=cluster)


SET_OPTIONS = tuple(option for option in OPTIONS if option.set_help)


def add_set_options(parser: argparse.ArgumentParser) -> None:
    """Declare on *parser* what `ltvm vm set` changes."""
    dist = parser.add_mutually_exclusive_group()
    for option in SET_OPTIONS:
        option.add_to_set(dist if option.group == "numa_dist" else parser)


@dataclass(frozen=True)
class VMOptions:
    """The options one VM is made with, each under its name in OPTIONS.

    ``dataclasses.replace`` makes one node's own from the cluster's.
    """

    vcpus: int = 2
    require_new: bool = False
    creation_id: str = ""
    # None is the target's default_mem, which the VM's own create looks up.
    mem: int | None = None
    target: str | None = None
    arch: str | None = None
    kernel: str | None = None
    variant: str = "base"
    disk_size: str | None = None
    root_size: str | None = None
    owner_id: str | None = None
    mdt_disks: int = 1
    ost_disks: int = 2
    nic: tuple[str, ...] = ()
    ost_pi: str = ""
    nvme: tuple[str, ...] = ()
    share_disks: bool = False
    disks_from: str = ""
    disk_floor: str | None = None
    disk_dir: str = ""
    disk_cache: str = ""
    disk_prealloc: str = ""
    kernel_args: str = ""
    disable_nesting: bool = False
    nesting: bool = False
    no_fork: bool = False
    no_ksm: bool = False
    backend: str | None = None
    numa_nodes: int = 0
    numa_dist: str = ""
    shmrdma: str = ""
    host_node: int = -1
    # None is the host's default, for these six.
    pin: bool | None = None
    l3_bind: bool | None = None
    page_reporting: bool | None = None
    guest_reclaim: bool | None = None
    init_on_free: bool | None = None
    kdump: bool | None = None
    p2pmem: str = ""
    eth0_speed: int | None = None

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> VMOptions:
        """The options in *args*, which a caller may have made by hand: one
        it left out, or gave as None, has the default."""
        given: dict[str, Any] = {}
        for name in _DEFAULTS:
            value = getattr(args, name, None)
            if isinstance(value, list):
                value = tuple(value)
            elif isinstance(value, uuid.UUID):
                value = str(value)
            if value is not None:
                given[name] = value
        return cls(**given)

    def parsed(self, **more: Any) -> argparse.Namespace:
        """What `ltvm create` has these options as, and *more*."""
        parser = argparse.ArgumentParser()
        add_options(parser)
        for declared in ("--target", "--arch"):
            parser.add_argument(declared)
        args = parser.parse_args(self.argv())
        return argparse.Namespace(**{**vars(args), **more})

    def argv(self, *, cluster: bool = False) -> list[str]:
        """The flags that give `ltvm create` these options, or, with
        *cluster*, `ltvm cluster create` those it takes."""
        words: list[str] = []
        for option in OPTIONS:
            if not option.passed or (
                cluster and option.name in CLUSTER_WHITEOUTS
            ):
                continue
            value = getattr(self, option.name)
            if option.always or value not in (None, "", _DEFAULTS[option.name]):
                words += option.words(value)
        return words

    def plan(self, *told: str) -> list[str]:
        """A dry run's lines for the options that are not at their default,
        but for *told*, which it words itself."""
        return [
            f"  {option.title + ':':<8} {option.show(value)}"
            for option in OPTIONS
            if option.passed
            and option.name not in told
            and (value := getattr(self, option.name)) != _DEFAULTS[option.name]
        ]

    def info_fields(self) -> dict[str, Any]:
        """The options a VMInfo holds as they were given, by its names."""
        return {
            option.name: getattr(self, option.name)
            for option in OPTIONS
            if option.passed and option.recorded
        }


_DEFAULTS = {f.name: f.default for f in fields(VMOptions)}
