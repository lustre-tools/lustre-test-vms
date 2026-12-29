"""Multi-node cluster management commands."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import ipaddress
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from . import guest_reclaim as _reclaim
from . import (
    host_dump,
    interrupts,
    numa_dist,
    refusal_log,
    remote_host,
    shmrdma_req,
    vm_claim,
    whpx_create,
)
from .nic_spec import NicSpec
from .nic_spec import numa_problem as nic_numa_problem
from .qemu_run import (
    die,
    host_node_problem,
    is_running,
    room_for,
    run,
    shared_numa_problem,
)
from .vm_net import (
    GUEST_HOSTS_DEFAULT_SCRIPT,
    SSH_KEEPALIVE_OPTS,
    SSH_OPTS,
    nic_network_problem,
    run_ssh,
    ssh_wait_budget,
    ssh_wait_cap,
    sshpass_argv,
    sshpass_ssh_argv,
)
from .vm_options import VMOptions
from .vm_owner import resolve_owner_id
from .vm_state import (
    CLUSTER_SSH_TIMEOUT,
    DEFAULT_TARGET,
    EXIT_TIMEOUT,
    EXIT_UNREACHABLE,
    MDT_PLACEMENTS,
    SHARED_DISK_CACHE,
    SOCKETS,
    ClusterInfo,
    ClusterNode,
    ClusterNotFound,
    VMInfo,
    VMNotFound,
    cluster_ssh_timeout,
    default_disk_cache,
    lustre_libdir,
    mdt_layout,
    remote_dir,
)

# Guest helpers that local.sh names: POWER_DOWN/POWER_UP and ZPOOL.
POWER_HELPER = "/usr/sbin/ltvm-power"
ZPOOL_HELPER = "/usr/sbin/ltvm-zpool"
GUEST_HELPERS = {
    POWER_HELPER: Path(__file__).parent / "ltvm-power.sh",
    ZPOOL_HELPER: Path(__file__).parent / "ltvm-zpool.sh",
}
SHARED_EXPORT = "/export/shared"
SHARED_MOUNT = "/mnt/shared"


def _sudo_prefix() -> list[str]:
    """``["sudo"]`` unless we are already root or VMs need no root here.

    Used for the per-node ``ltvm create`` / ``ltvm destroy`` children so
    they inherit the outer SUDO_USER rather than having a nested sudo
    overwrite it with "root".
    """
    from . import rootless

    return [] if os.geteuid() == 0 or rootless.ready() else ["sudo"]


def _ltvm() -> list[str]:
    """The argv that runs this checkout's ltvm, for a child command.

    A bare "ltvm" runs whichever install is first in PATH, and a
    worktree's cluster then creates its nodes with another checkout's
    code, which may not know a new flag ("unrecognized arguments").
    """
    return [
        sys.executable,
        str(Path(__file__).resolve().parent.parent / "ltvm"),
    ]


def parse_node_spec(spec: str) -> ClusterNode:
    """Parse a node spec like 'mgs+mds:myvm:1' or 'oss:myoss:3'.

    Format: roles:vmname[:diskcount[:ostcount]][@NETS].  A node with
    both the mds and oss roles takes diskcount MDTs and diskcount OSTs,
    or ostcount OSTs when that is given ('mgs+mds+oss:srv:2:4').  NETS
    lists the node's LNet NICs (docs/LNET_ROUTING.md):
    'client:c1@tcp2', 'router:r1@tcp1,tcp2'.
    """
    from .lnet_routing import ROUTER_ROLE, NetListError, parse_net_list

    spec_part, at, nets_part = spec.partition("@")
    nics: list[str] = []
    if at:
        try:
            nics = [str(n) for n in parse_net_list(nets_part)]
        except NetListError as e:
            die(f"node spec '{spec}': {e}")
    parts = spec_part.split(":")
    if len(parts) < 2 or len(parts) > 4:
        die(
            f"invalid node spec '{spec}': need roles:name[:disks[:osts]][@nets]"
        )

    roles_str = parts[0]
    name = parts[1]
    # Validate the node name shares the same restrictions cmd_create
    # enforces -- spaces or special chars would break /etc/hosts /
    # SSH config / hostname / fc_name= cmdline.
    from .vm_commands import _validate_vm_name

    _validate_vm_name(name)
    if len(parts) > 2:
        try:
            disk_count = int(parts[2])
        except ValueError:
            die(
                f"invalid disk count '{parts[2]}' in spec '{spec}': "
                f"must be a non-negative integer "
                f"(format: roles:name[:disks[:osts]])"
            )
    else:
        disk_count = 0

    roles = roles_str.lower().split("+")
    for r in roles:
        if r not in ("mgs", "mds", "oss", "client", ROUTER_ROLE):
            die(f"unknown role '{r}' in spec '{spec}'")
    if ROUTER_ROLE in roles:
        # A router's LNet must outlive the framework's module unloads,
        # which a Lustre role on the same node would trigger.
        if roles != [ROUTER_ROLE]:
            die(
                f"node spec '{spec}': router is a role of its own "
                f"(router:name@net1,net2)"
            )
        if len(parts) > 2:
            die(f"node spec '{spec}': a router has no disks")
        if len({NicSpec.parse(n).net for n in nics}) < 2:
            die(
                f"node spec '{spec}': a router needs NICs on two nets or "
                f"more (router:{name}@tcp1,tcp2)"
            )

    ost_count = disk_count
    if len(parts) > 3:
        if "mds" not in roles or "oss" not in roles:
            die(
                f"node spec '{spec}': a separate OST count is for a node "
                f"with both the mds and oss roles (mgs+mds+oss:name:2:4)"
            )
        if not re.fullmatch(r"[0-9]+", parts[3]) or int(parts[3]) < 1:
            die(
                f"invalid OST count '{parts[3]}' in spec '{spec}': must be "
                f"a positive integer"
            )
        ost_count = int(parts[3])

    mdt_disks = 0
    ost_disks = 0
    if "mds" in roles:
        mdt_disks = max(disk_count, 1)
    if "oss" in roles:
        ost_disks = max(ost_count, 1)

    return ClusterNode(
        name=name,
        roles=roles,
        mdt_disks=mdt_disks,
        ost_disks=ost_disks,
        nics=nics,
    )


FAILOVER_ROLE = "failover"


def failover_partners(
    spec_nodes: list[ClusterNode], failover: dict[str, str]
) -> list[ClusterNode]:
    """The failover partner nodes `--failover PARTNER=PRIMARY` adds.

    A partner attaches its primary's MDT and OST disks and can mount
    each of the primary's targets. The primary must hold disks and
    has at most one partner. The partner's name is new to the cluster.
    """
    from .vm_commands import _validate_vm_name

    by_name = {n.name: n for n in spec_nodes}
    seen: dict[str, str] = {}
    partners: list[ClusterNode] = []
    for partner, primary in failover.items():
        _validate_vm_name(partner)
        if partner in by_name:
            die(
                f"--failover {partner}={primary}: {partner!r} is a node "
                f"spec; the partner is a new node that ltvm creates"
            )
        node = by_name.get(primary)
        if node is None:
            die(
                f"--failover {partner}={primary}: no node {primary!r} in "
                f"the node specs"
            )
        if not (node.is_mgs or node.is_mds or node.is_oss):
            die(
                f"--failover {partner}={primary}: {primary!r} is a client "
                f"and has no targets to fail over"
            )
        if primary in seen:
            die(
                f"--failover: {primary!r} has two partners, {seen[primary]!r} "
                f"and {partner!r}; a failover pair has two nodes"
            )
        seen[primary] = partner
        partners.append(
            ClusterNode(
                name=partner,
                roles=[FAILOVER_ROLE],
                failover_for=primary,
                nics=list(node.nics),
            )
        )
    return partners


def server_reach(nodes: list[ClusterNode]) -> list[tuple[list[str], str]]:
    """The nets of each server that every other node must reach.

    The MGS is reached on its first net, which MGSNID names; any other
    server on any of its nets, since it registers them all.
    """
    from .lnet_routing import nic_nets

    out: list[tuple[list[str], str]] = []
    for n in nodes:
        nets = nic_nets([NicSpec.parse(x) for x in n.nics])
        if n.is_mgs and nets:
            out.append((nets[:1], f"the MGS {n.name}"))
        elif n.is_server and nets:
            out.append((nets, f"server {n.name}"))
    return out


def node_nic_lists(
    nodes: list[ClusterNode], cluster_nics: list[str], shmrdma: str
) -> dict[str, list[NicSpec]]:
    """Each node's own NICs from its @NET list, or {} when no node has one.

    Every node must then have one, and the cluster-wide --nic and
    --shmrdma are refused: a net of one name would otherwise sit on
    different wires on different nodes.  Dies on a layout a router
    cannot join (docs/LNET_ROUTING.md).
    """
    from .lnet_routing import NodeNets, reach_problem, wire_problem

    listed = [n for n in nodes if n.nics]
    if not listed:
        return {}
    bare = [n.name for n in nodes if not n.nics]
    if bare:
        die(
            f"{', '.join(bare)} {'has' if len(bare) == 1 else 'have'} no "
            f"@NET list while {listed[0].name} has one: in a cluster with "
            f"network lists, every node needs one (client:NAME@tcp1)"
        )
    if cluster_nics:
        die(
            "--nic gives every node the same NICs; with @NET lists in the "
            "node specs, give each node's NICs there instead"
        )
    if shmrdma:
        die(
            "--shmrdma puts every node's eth0 on o2ib0; with @NET lists, "
            "name an o2ib net in each node's list instead (@o2ib1)"
        )
    node_nics = {n.name: [NicSpec.parse(x) for x in n.nics] for n in nodes}
    problem = wire_problem(node_nics)
    if problem:
        die(problem)
    for n in nodes:
        problem = nic_network_problem(node_nics[n.name])
        if problem:
            die(f"{n.name}: {problem}")
    graph = [
        NodeNets(
            name=n.name,
            router=n.is_router,
            nids=tuple((nic.net, "", "") for nic in node_nics[n.name]),
        )
        for n in nodes
    ]
    problem = reach_problem(graph, server_reach(nodes))
    if problem:
        die(problem)
    return node_nics


# What a node's LNet will run on: the networks= value of its lnet.conf,
# a separator, every address the node holds, then each RDMA device's
# netdevs as <ibdev>/device/net/<netdev>.  rc.local composes lnet.conf
# at boot from the node's NICs (setup-lnet-config.sh), so asking the
# node keeps that rule in one place.  A passthrough net is named by its
# HCA (o2ib0(mlx5_0)), whose address is on one of those netdevs.
_IBDEV_MARK = "-- ibdev"
LNET_PROBE = (
    'sed -n \'s/.*networks="\\([^"]*\\)".*/\\1/p\' '
    "/etc/modprobe.d/lnet.conf 2>/dev/null | head -n 1; "
    "echo --; ip -o addr show; "
    f"echo '{_IBDEV_MARK}'; "
    "ls -d /sys/class/infiniband/*/device/net/* 2>/dev/null; true"
)

# The first net of a networks= value: its type ("o2ib" holds a digit,
# so the index is the digits that end the name), then the interfaces.
_NET_RE = re.compile(r"\s*([a-z][a-z0-9]*?)(\d*)\s*(?:\(([^)]*)\)|(?=,)|$)")


def mdt_placement_name(cluster: ClusterInfo) -> str:
    """The cluster's MDT placement as `--mdt-placement` spells it."""
    return cluster.mdt_placement or MDT_PLACEMENTS[0]


# The address families a cluster's NIDs can use.  The extra NICs hold
# both, so this is a choice made at deploy, not at create.
IP_FAMILIES = ("ipv4", "ipv6")


@dataclass(frozen=True)
class ClusterLnet:
    """The LNet net a cluster's local.sh names, as its MGS runs it."""

    nettype: str
    mgsnid: str
    # LNet takes an interface's IPv6 address only when it is configured
    # with `lnetctl lnet configure --large`.  FORCE_LARGE_NID=true is
    # what makes the test framework do that.
    force_large_nid: bool = False


def lnet_from_probe(
    output: str, ip_family: str = "ipv4", all_nets: bool = False
) -> ClusterLnet:
    """Read LNET_PROBE output from the MGS into its NETTYPE and MGSNID.

    The first net in lnet.conf is the one the MGS NID is on, and its
    first interface is the one that carries it.  With no lnet.conf,
    LNet runs tcp on the first interface, which is eth0.  *ip_family*
    picks which of that interface's addresses the NID uses.  With
    *all_nets* (a cluster whose clients are on different nets), MGSNID
    lists the MGS's NID on every net, comma-separated, and NETTYPE is
    the first one's.

    Raises ValueError when the MGS has no usable address for a net.
    """
    networks, _, addrs = output.partition("--\n")
    addrs, _, ibdevs = addrs.partition(f"{_IBDEV_MARK}\n")
    networks = networks.strip() or "tcp0(eth0)"
    if not all_nets:
        return _net_lnet(networks, addrs, ibdevs, ip_family)
    # Nets are comma-separated, and so are a net's interfaces.
    parts = [p for p in re.split(r",(?![^(]*\))", networks) if p.strip()]
    each = [_net_lnet(p, addrs, ibdevs, ip_family) for p in parts]
    return dataclasses.replace(each[0], mgsnid=",".join(x.mgsnid for x in each))


def _net_lnet(
    networks: str, addrs: str, ibdevs: str, ip_family: str
) -> ClusterLnet:
    """lnet_from_probe() for the first net of *networks*."""
    m = _NET_RE.match(networks)
    if not m:
        raise ValueError(f"cannot parse lnet.conf networks={networks!r}")
    nettype, index, ifaces = m.group(1), m.group(2), m.group(3) or "eth0"
    iface = ifaces.split(",")[0].strip()
    # Every generated config names the net without its index, and
    # "tcp" and "tcp0" are the same net to Lustre.
    net = nettype if index in ("", "0") else f"{nettype}{index}"
    ipv6 = ip_family == "ipv6"
    if ipv6 and nettype != "tcp":
        raise ValueError(
            f"--ip-family ipv6 needs tcp, and the MGS runs {net}: "
            f'test-framework.sh fails with "FORCE_LARGE_NID only '
            f'supported by tcp"'
        )

    netdevs = {iface}
    for path in ibdevs.split():
        parts = path.split("/")
        if parts[-4:-1] == [iface, "device", "net"]:
            netdevs.add(parts[-1])
    for line in addrs.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[1] not in netdevs:
            continue
        # A link-local IPv6 address is not a NID LNet will use.
        if fields[2] == ("inet6" if ipv6 else "inet") and (
            not ipv6 or "global" in fields
        ):
            ip = fields[3].split("/")[0]
            return ClusterLnet(
                nettype=nettype, mgsnid=f"{ip}@{net}", force_large_nid=ipv6
            )
    family = "global IPv6" if ipv6 else "IPv4"
    others = sorted(netdevs - {iface})
    where = f"{iface} ({', '.join(others)})" if others else iface
    raise ValueError(f"no {family} address on {where}, which carries {net}")


def _node_ssh(name: str, ip: str) -> str:
    try:
        vm = VMInfo.load(name)
    except VMNotFound:
        return ip
    return vm.ssh_host if vm.fork_ram else ip


def _probe_node_lnet(
    node: ClusterNode, ip_family: str, all_nets: bool = False
) -> ClusterLnet:
    """Ask *node* which net and address its NID is on."""
    r = run_ssh(_node_ssh(node.name, node.ip), LNET_PROBE, timeout=30)
    if r.returncode != 0:
        die(
            f"cannot read the LNet config of {node.name}: "
            f"{(r.stderr or r.stdout).strip()}"
        )
    try:
        return lnet_from_probe(r.stdout, ip_family, all_nets)
    except ValueError as e:
        die(f"{node.name}: {e}")


def probe_mgs_lnet(
    cluster: ClusterInfo, ip_family: str = "ipv4"
) -> ClusterLnet:
    """Ask the cluster's MGS which net and address its NID is on.

    An MGS with a failover partner has two NIDs, and MGSNID names both,
    colon-separated, which is how a client mount and --mgsnode list an
    MGS that can run on either node.
    """
    mgs = cluster.mgs_node()
    lnet = _probe_node_lnet(
        mgs, ip_family, all_nets=any(n.ib_addr for n in cluster.get_nodes())
    )
    partner = cluster.failover_partners().get(mgs.name)
    if partner is None:
        return lnet
    other = _probe_node_lnet(cluster.node(partner), ip_family)
    return dataclasses.replace(lnet, mgsnid=f"{lnet.mgsnid}:{other.mgsnid}")


CLUSTER_BLOCK_BEGIN = "# --- Cluster configuration"
CLUSTER_BLOCK_END = "# --- END cluster configuration"


@dataclass
class OstFilePlan:
    """Where a cluster's file-backed OSTs go: OST index to OSS node."""

    hosts: dict[int, str]
    size_kb: int


def plan_ost_files(
    cluster: ClusterInfo,
    ost_count: int,
    node_ips: dict[str, str],
    disk_sizes: dict[str, int] | None,
    *,
    prune: bool,
) -> OstFilePlan | None:
    """Spread the OSTs past the OSS disks over the OSS nodes, in turn.

    Every OSS node is prepared, so one that holds no file OST any more
    has its old files removed (with ``prune``).  The size is the
    smallest any node can give its share, so all OSTs stay alike.
    """
    from ltvm_pkg.deploy import (
        ost_file_kb,
        ost_space_error,
        prepare_ost_files,
    )

    oss_list = cluster.oss_nodes()
    if ost_count and not oss_list:
        die(f"cluster {cluster.name!r} has no OSS node for --ost-count")
    first = sum(n.ost_disks for n in oss_list) + 1
    hosts = {
        idx: oss_list[i % len(oss_list)].name
        for i, idx in enumerate(range(first, ost_count + 1))
    }
    cap_kb = _min_disk_kb(oss_list, disk_sizes)
    size_kb = 0
    for node in oss_list:
        keep = [i for i, h in hosts.items() if h == node.name]
        try:
            space = prepare_ost_files(node_ips[node.name], keep, prune=prune)
        except RuntimeError as e:
            die(f"{node.name}: {e}")
        if not keep:
            continue
        kb = ost_file_kb(space, len(keep), cap_kb)
        if not kb:
            die(ost_space_error(node.name, len(keep), space))
        size_kb = min(size_kb, kb) if size_kb else kb
    if not hosts:
        return None
    return OstFilePlan(hosts=hosts, size_kb=size_kb)


def _min_disk_kb(
    nodes: list[ClusterNode], disk_sizes: dict[str, int] | None
) -> int:
    """Smallest per-disk size among ``nodes`` in KB, or 0 if unknown."""
    sizes = [(disk_sizes or {}).get(n.name, 0) for n in nodes]
    if not sizes or not all(sizes):
        return 0
    return min(sizes) // 1024


def generate_local_sh(
    cluster: ClusterInfo,
    os_family: str = "rhel",
    fstype: str = "ldiskfs",
    lnet: ClusterLnet | None = None,
    disk_sizes: dict[str, int] | None = None,
    ost_count: int = 0,
    ost_files: OstFilePlan | None = None,
    shared_nfs: bool = False,
    ost_pi: dict[str, str] | None = None,
    fstypes: dict[str, str] | None = None,
) -> str:
    """Generate the cluster block for cfg/local.sh.

    The block goes into the tree's own cfg/local.sh, after each node's
    disk block, rather than replacing the file: the stock file defines
    what every suite reads -- TSTUSR, RUNAS, QUOTA_USERS and the rest --
    with ``${VAR:-default}``, and this block overrides only what the
    cluster decides.

    ``fstype`` selects the OSD backend.  Only this line changes for
    ZFS: the MDSDEV*/OSTDEV* written above are the *vdevs* ZFS builds
    its pools on (test-framework.sh's mdsvdevname/ostvdevname), and the
    dataset names default to ``$FSNAME-mdt<n>/mdt<n>``.  ``fstypes``
    names another backend for the "mdt", "ost" or "mgt" targets.

    ``lnet`` is the net the MGS runs, from probe_mgs_lnet().  Without
    it, the MGS NID is its mgmt address on tcp.

    ``disk_sizes`` maps node name to its per-disk size in bytes.  The
    sizes go in this block because it is the only one a client gets,
    and llmount formats every target from the first client: without
    them it falls back to the framework's few-hundred-MB defaults.

    ``ost_count`` (--ost-count) replaces the count of OSS disks, and
    ``ost_files`` places the OSTs past those disks in files.

    ``shared_nfs`` means every client has mounted the cluster share.
    """
    from . import nvme_pi
    from .deploy import (
        FSTYPES,
        env_count,
        fstype_line,
        ost_file_path,
        role_fstype_line,
    )

    for fs in (fstype, *(fstypes or {}).values()):
        if fs not in FSTYPES:
            raise ValueError(f"unsupported fstype: {fs!r}")
    mgs = cluster.mgs_node()
    if lnet is None:
        lnet = ClusterLnet(nettype="tcp", mgsnid=f"{mgs.ip}@tcp")
    mds_list = cluster.mds_nodes()
    oss_list = cluster.oss_nodes()
    client_list = cluster.client_nodes()
    # primary -> partner.  The framework moves a facet to
    # ${facet}failover_HOST on `fail <facet>`, formats it with
    # --failnode for that host (which turns ldiskfs MMP on), and finds
    # it there under the same device name: the partner attaches the
    # primary's disks in the primary's order.
    partner_of = cluster.failover_partners()

    lustre_dir = lustre_libdir(os_family)
    lines = [
        f"{CLUSTER_BLOCK_BEGIN} (generated by ltvm cluster deploy) ---",
        f"# Cluster: {cluster.name}",
        "",
        "FSNAME=lustre",
        f"NETTYPE={lnet.nettype}",
        # Written for both families: an explicit false stops a true
        # from an earlier ipv6 deploy from staying in effect.
        f"FORCE_LARGE_NID={'true' if lnet.force_large_nid else 'false'}",
        "",
        f"LUSTRE={lustre_dir}",
        f"RLUSTRE={lustre_dir}",
        f"RPWD={lustre_dir}/tests",
        "",
    ]

    lines.append(f"mgs_HOST={mgs.name}")
    if mgs.name in partner_of:
        lines.append(f"mgsfailover_HOST={partner_of[mgs.name]}")
    lines.append(f"MGSNID={lnet.mgsnid}")

    if mgs.own_mgt:
        # After the MDTs where the host has some, so they keep their names.
        letter = chr(ord("b") + (mgs.mdt_disks if mgs.is_mds else 0))
        lines.append(f"MGSDEV=/dev/vd{letter}")
    lines.append("")

    if mds_list:
        lines.append(f"mds_HOST={mds_list[0].name}")
        total_mdts = sum(n.mdt_disks for n in mds_list)
        lines.append(env_count("MDSCOUNT", total_mdts))
        mds_kb = _min_disk_kb(mds_list, disk_sizes)
        if mds_kb:
            lines.append(f"MDSSIZE={mds_kb}")

        # MDS disks always start at /dev/vdb on the MDS node: a
        # combined MGS uses the first MDT, and an MGT of its own is
        # after the MDTs or on another node.
        layout = mdt_layout(mds_list, cluster.mdt_placement)
        for mdt_idx, (mds_node, d) in enumerate(layout, 1):
            lines.append(f"MDSDEV{mdt_idx}=/dev/vd{chr(ord('b') + d)}")
            # Per target even with one MDS node: all_mdts_nodes()
            # reads these directly, before facet_host() fills them.
            lines.append(f"mds{mdt_idx}_HOST={mds_node.name}")
            if mds_node.name in partner_of:
                lines.append(
                    f"mds{mdt_idx}failover_HOST={partner_of[mds_node.name]}"
                )
        lines.append("")

    if oss_list:
        lines.append(f"ost_HOST={oss_list[0].name}")
        total_osts = ost_count or sum(n.ost_disks for n in oss_list)
        lines.append(env_count("OSTCOUNT", total_osts))
        ost_kb = _min_disk_kb(oss_list, disk_sizes)
        if ost_files is not None:
            ost_kb = ost_files.size_kb
        if ost_kb:
            lines.append(f"OSTSIZE={ost_kb}")

        if ost_pi:
            lines.extend(("LTVM_PI_INTERVAL=()", *nvme_pi.FLAKEY_CONFIG))
        ost_idx = 1
        for oss_node in oss_list:
            # OST disks come after the node's MDTs and its MGT.
            disk_offset = 1 + int(oss_node.own_mgt)
            if oss_node.is_mds:
                disk_offset += oss_node.mdt_disks

            for d in range(oss_node.ost_disks):
                mode = (ost_pi or {}).get(oss_node.name)
                if mode:
                    lines.extend(
                        nvme_pi.config_lines(
                            oss_node.name, d + 1, mode, ost_idx
                        )
                    )
                else:
                    letter = chr(ord("a") + disk_offset + d)
                    lines.append(f"OSTDEV{ost_idx}=/dev/vd{letter}")
                lines.append(f"ost{ost_idx}_HOST={oss_node.name}")
                if oss_node.name in partner_of:
                    lines.append(
                        f"ost{ost_idx}failover_HOST={partner_of[oss_node.name]}"
                    )
                ost_idx += 1
        for idx, host in (ost_files.hosts if ost_files else {}).items():
            lines.append(f"OSTDEV{idx}={ost_file_path(idx)}")
            lines.append(f"ost{idx}_HOST={host}")
        lines.append("")

    if client_list:
        client_names = ",".join(n.name for n in client_list)
        lines.append(f"CLIENTS={client_names}")
        # RCLIENTS is the variable the test framework actually reads.
        #
        # init_clients_lists() (test-framework.sh, called unconditionally
        # from init_logging()) rebuilds CLIENTS *from* RCLIENTS:
        #
        #     clients="$SINGLECLIENT $HOSTNAME $RCLIENTS"
        #     export CLIENTS=$(comma_list $clients)
        #
        # so a CLIENTS= set here and nothing else is overwritten with
        # just the local node, and every remote client silently drops
        # out.  Multi-client suites (sanityn, parallel-scale,
        # recovery-*-scale) then run green against one client while
        # appearing to have used the whole cluster.
        #
        # Tests are driven from the first client, which is the node
        # init_clients_lists() treats as local, so the remote set is
        # clients[1:].  Space-separated to match what hostlist_expand()
        # and the rest of the framework expect.
        rclients = [n.name for n in client_list[1:]]
        if rclients:
            lines.append('RCLIENTS="{}"'.format(" ".join(rclients)))
        # init_gss() reads CLIENTCOUNT during setup, before
        # init_clients_lists() sets it; empty, its key loop is a bash
        # syntax error and SHARED_KEY setup never copies the keys out.
        lines.append(f"CLIENTCOUNT=${{CLIENTCOUNT:-{len(client_list)}}}")
    if shared_nfs:
        lines.append("SHARED_DIRECTORY=${_ltvm_env_SHARED_DIRECTORY-}")
        lines.append(f"SHARED_DIRECTORY=${{SHARED_DIRECTORY:-{SHARED_MOUNT}}}")
    lines.append("")

    # FSTYPE last: the suite runner records the last one in the file.
    for role, fs in (fstypes or {}).items():
        lines.append(role_fstype_line(role, fs))
    lines.append(fstype_line(fstype))
    lines.append("OSTSEQWIDTH=${OSTSEQWIDTH:-0x20000}")
    lines.append("")

    lines.append("LCTL=/usr/sbin/lctl")
    lines.append("LFS=/usr/bin/lfs")
    lines.append("")

    # FAILURE_MODE=HARD calls these with a node name; see ltvm-power.sh.
    lines.append(f'POWER_DOWN="{POWER_HELPER} off"')
    lines.append(f'POWER_UP="{POWER_HELPER} on"')
    # What recovery-*-scale runs on the clients, as cfg/ncli.sh sets it.
    lines.append("CLIENT_LOADS=(${LOADS:-dd tar dbench iozone})")
    # A failover partner must reread the partitions before an import;
    # see ltvm-zpool.sh.
    lines.append(f"ZPOOL={ZPOOL_HELPER}")
    lines.append("")

    lines.append('PDSH="pdsh -S -Rssh -w"')
    # The stock file has already set this false when the environment did
    # not set it, so go back to the environment's value first.
    lines.append("LOAD_MODULES_REMOTE=${_ltvm_env_LOAD_MODULES_REMOTE-}")
    lines.append("LOAD_MODULES_REMOTE=${LOAD_MODULES_REMOTE:-true}")
    if lnet.force_large_nid:
        # As the stock local.sh does for FORCE_LARGE_NID, which it reads
        # before this block sets it: a node that loads its modules on
        # mount configures LNet without --large, on IPv4.
        lines.append("LOAD_MODULES_REMOTE=true")
    lines.append("MOUNT=/mnt/lustre")
    lines.append("MOUNT1=${MOUNT1:-$MOUNT}")
    lines.append("MOUNT2=/mnt/lustre2")
    lines.append("MOUNT3=${MOUNT3:-${MOUNT}3}")
    lines.append("DIR=${DIR:-$MOUNT}")
    lines.append("DIR1=${DIR1:-$MOUNT1}")
    lines.append("DIR2=${DIR2:-$MOUNT2}")
    lines.append("DIR3=${DIR3:-$MOUNT3}")
    lines.append("")

    lines.append(f"{CLUSTER_BLOCK_END} ---")

    return "\n".join(lines) + "\n"


# ── cluster commands ─────────────────────────────────────


def _create_one_node(
    node: ClusterNode,
    options: VMOptions,
    *,
    host: str = "",
    boot: Path | None = None,
    creation_id: str = "",
    wait_seconds: int = 0,
) -> tuple[str, int, str]:
    """Create a single cluster VM via ltvm subprocess.

    *options* are this node's, except for what follows from its roles and
    disks, which is settled here.

    With *host*, the VM is created by ltvm on that host, over ssh, as
    root there when it has a passthrough NIC.

    Returns (node_name, returncode, combined_output).
    Running via subprocess avoids threading issues with shared print/state
    inside cmd_create, and lets all nodes boot concurrently.
    """
    own = dataclasses.replace(
        options,
        require_new=True,
        creation_id=creation_id,
        mdt_disks=node.mdt_slots,
        ost_disks=node.ost_disks,
        ost_pi=options.ost_pi if node.ost_disks else "",
        disks_from=node.failover_for,
        p2pmem=options.p2pmem if node.is_client else "",
    )
    if node.failover_for and not own.nvme:
        # It makes no disks: a partner attaches its primary's.
        own = dataclasses.replace(
            own, disk_dir="", disk_cache="", disk_prealloc=""
        )
    # No `sudo` prefix when already root: cluster create requires root, so
    # a nested sudo would reset SUDO_USER to "root" in the child and the
    # child's ~/.ssh bookkeeping would target root's home instead of the
    # invoking user's.  (On macOS that is a hard failure -- root's home is
    # /var/root and /root is on the read-only system volume.)
    cmd = ["create", node.name, *own.argv()]
    if wait_seconds:
        cmd += ["--wait", str(wait_seconds)]
    if host:
        env = {
            "LTVM_SSH_TIMEOUT_DEFAULT": str(CLUSTER_SSH_TIMEOUT),
            **remote_host.ssh_timeout_env(),
        }
        cmd = remote_host.host_ltvm_argv(host, cmd, env=env, tied=True)
    else:
        cmd = _sudo_prefix() + [*_ltvm(), *cmd]
        if boot is not None:
            from .vm_fork import CLUSTER_BOOT

            cmd = ["env", f"{CLUSTER_BOOT}={boot}", *cmd]

    try:
        r = _run_prefixed(
            cmd,
            node.name,
            timeout=_node_create_timeout(_node_arch(own.target, own.arch))
            + wait_seconds,
            tied=bool(host),
        )
    except subprocess.TimeoutExpired as e:
        # See _write_cluster_local_sh: don't propagate out of the parallel
        # executor; report the failure via the (name, rc, output) tuple
        # so the cluster create driver can summarise per-node failures.
        return node.name, 1, f"create timed out after {e.timeout}s"
    combined = r.stdout
    if r.stderr:
        combined = combined + r.stderr if combined else r.stderr
    return node.name, r.returncode, combined.rstrip("\n")


def _placement(
    args: argparse.Namespace,
    spec_nodes: list[ClusterNode],
    partners: list[ClusterNode],
    nic_specs: list[Any],
) -> tuple[
    dict[str, str], dict[str, list[str]], dict[str, str], dict[str, str]
]:
    """Where each node runs, its own NICs, and its cross-host addresses.

    Returns (node_hosts, node_nics, cluster_addrs, ib_addrs): the ssh
    destination of each node placed on another host (`--node-host`),
    each node's extra NICs besides --nic (`--node-nic`), and, when the
    cluster spans hosts, every node's address on the network they all
    share, from --cluster-subnet (a cluster whole on one other host
    needs none).  That network is InfiniBand (each
    node's passthrough VF, IPoIB) or the hosts' own Ethernet (each
    node's tcp:lan= NIC).  A cluster can mix them: then every node is on
    Ethernet, the servers and any client with a VF on InfiniBand too,
    and ib_addrs holds their addresses there, from the subnet after
    --cluster-subnet.
    """
    from .vm_commands import parse_nics

    names = {n.name for n in spec_nodes}
    node_hosts: dict[str, str] = {}
    for name, host in (getattr(args, "node_hosts", None) or {}).items():
        if name not in names:
            die(
                f"--node-host {name}={host}: no node {name!r} in the node specs"
            )
        try:
            node_hosts[name] = remote_host.check_host(host)
        except ValueError as e:
            die(f"--node-host {name}={host}: {e}")
    node_nics: dict[str, list[str]] = {}
    parsed: dict[str, list[Any]] = {}
    for name, specs in (getattr(args, "node_nics", None) or {}).items():
        if name not in names:
            die(f"--node-nic {name}=...: no node {name!r} in the node specs")
        parsed[name] = parse_nics(list(specs))
        node_nics[name] = [str(n) for n in parsed[name]]
    # One host's device can go to one node.
    taken: dict[tuple[str, str], str] = {}
    for name, nics in parsed.items():
        for nic in nics:
            if not getattr(nic, "bdf", ""):
                continue
            key = (node_hosts.get(name, ""), nic.bdf)
            if key in taken:
                die(
                    f"--node-nic: {nic.bdf} on "
                    f"{key[0] or 'this host'} is given to both "
                    f"{taken[key]} and {name}"
                )
            taken[key] = name
    if not node_hosts:
        return node_hosts, node_nics, {}, {}

    if partners:
        die(
            "--failover with --node-host: a failover pair shares its "
            "disks, which cannot cross hosts"
        )
    if any(n.type == "passthrough" for n in nic_specs):
        die(
            "--nic passthrough gives every node the same device; give "
            "each node its own with --node-nic NODE=passthrough:BDF"
        )
    if getattr(args, "shmrdma", ""):
        die(
            "--shmrdma with --node-host: shmrdma shares the hosts' memory, "
            "which nodes on different hosts cannot"
        )
    one_host = len(node_hosts) == len(spec_nodes) and (
        len(set(node_hosts.values())) == 1
    )
    if one_host and not any(
        x.type == "passthrough" or x.lan
        for x in [*nic_specs, *(x for nics in parsed.values() for x in nics)]
    ):
        # They meet on that host's own VM network, as nodes here do.
        return node_hosts, node_nics, {}, {}
    if any(n.nics for n in spec_nodes):
        die(
            "--node-host with @NET lists: a net is a wire on one host (its "
            "bridge or its shared-memory switch), so nodes on different "
            "hosts cannot share one; put the whole cluster on one host with "
            "--host"
        )
    links: dict[str, set[str]] = {}
    for n in spec_nodes:
        nics = [*nic_specs, *parsed.get(n.name, [])]
        for x in nics:
            if x.on_switch:
                die(
                    f"{n.name}: a {x.type} NIC is a port on this host's "
                    f"shared-memory switch, which nodes on other hosts "
                    f"cannot reach"
                )
            if x.type in ("tcp", "softroce") and not x.lan:
                die(
                    f"{n.name}: a {x} NIC is on this host's own NAT'd VM "
                    f"network, which nodes on other hosts cannot reach; "
                    f"put it on the hosts' shared network with "
                    f"tcp:lan=IFACE"
                )
        for kind, own in (
            ("VF", [x for x in nics if x.type == "passthrough"]),
            ("lan= NIC", [x for x in nics if x.lan]),
        ):
            if len(own) > 1:
                die(
                    f"{n.name}: nodes on different hosts reach each other "
                    f"on one {kind} each, and it has {len(own)}: "
                    f"{', '.join(str(x) for x in own)}"
                )
        links[n.name] = {
            "o2ib" if x.type == "passthrough" else "tcp"
            for x in nics
            if x.type == "passthrough" or x.lan
        }
    lacking = [n.name for n in spec_nodes if not links[n.name]]
    if lacking:
        die(
            f"nodes on different hosts reach each other on their own NICs: "
            f"give {', '.join(lacking)} a VF with --node-nic "
            f"NODE=passthrough:BDF (InfiniBand), or every node a NIC on "
            f"the hosts' shared Ethernet with --nic tcp:lan=IFACE (each "
            f"host's VM network is its own)"
        )
    kinds = set().union(*links.values())
    mixed = len(kinds) > 1
    if mixed:
        # Without an LNet router an InfiniBand-only node and an
        # Ethernet-only one cannot meet, and every node reaches every
        # other by name (pdsh, NFS): Ethernet is what all of them share,
        # and servers are on both, for clients of either.
        no_eth = sorted(k for k, v in links.items() if "tcp" not in v)
        if no_eth:
            die(
                f"a cluster mixing InfiniBand and Ethernet meets on "
                f"Ethernet: give {', '.join(no_eth)} a tcp:lan= NIC too "
                f"(clients with a VF run LNet over InfiniBand)"
            )
        no_ib = sorted(
            n.name
            for n in spec_nodes
            if n.is_server and "o2ib" not in links[n.name]
        )
        if no_ib:
            die(
                f"a cluster mixing InfiniBand and Ethernet has its servers "
                f"on both, for clients of either: give {', '.join(no_ib)} a "
                f"VF with --node-nic NODE=passthrough:BDF"
            )
    subnet = getattr(args, "cluster_subnet", None) or (
        remote_host.DEFAULT_CLUSTER_SUBNET
    )
    order = [n.name for n in spec_nodes]
    ib_addrs: dict[str, str] = {}
    try:
        addrs = remote_host.cluster_addresses(order, subnet)
        if mixed:
            ib_all = remote_host.cluster_addresses(
                order, remote_host.ib_subnet(subnet)
            )
            ib_addrs = {k: v for k, v in ib_all.items() if "o2ib" in links[k]}
    except ValueError as e:
        die(str(e))
    return node_hosts, node_nics, addrs, ib_addrs


def _destroy_created(
    nodes: list[ClusterNode], node_hosts: dict[str, str], creation_id: str
) -> list[str]:
    """A failed create can leave a partial VM. Only undo this attempt."""
    left = []
    for node in sorted(nodes, key=lambda n: not n.failover_for):
        host = node_hosts.get(node.name, "")
        args = ["destroy", node.name, "--if-creation-id", creation_id]
        cmd = (
            remote_host.host_ltvm_argv(host, args)
            if host
            else _sudo_prefix() + [*_ltvm(), *args]
        )
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            if host:
                with contextlib.suppress(VMNotFound):
                    mirror = VMInfo.load(node.name)
                    if (
                        mirror.remote_host == host
                        and mirror.creation_id == creation_id
                    ):
                        remote_host.drop_record(node.name)
            continue
        left.append(node.name)
        where = f" on {host}" if host else ""
        print(
            f"warning: failed to destroy VM '{node.name}'{where} during "
            f"cleanup: {(r.stderr or r.stdout).strip()[-300:]}",
            file=sys.stderr,
        )
    return left


def _preflight_hosts(
    nodes: list[ClusterNode],
    node_hosts: dict[str, str],
    nics: list[str],
    node_nics: dict[str, list[str]],
) -> None:
    """Die, before any node exists, on what would stop one on its host."""
    from . import host_nics
    from .vm_commands import parse_nics

    def why(node: ClusterNode) -> str:
        specs = [*nics, *node_nics.get(node.name, [])]
        host = node_hosts.get(node.name, "")
        if host:
            return remote_host.probe(host, node.name, specs)
        return "; ".join(
            p
            for n in parse_nics(specs)
            if n.lan and (p := host_nics.problem(n))
        )

    with ThreadPoolExecutor(max_workers=max(1, len(nodes))) as pool:
        found = list(zip(nodes, pool.map(why, nodes)))
    problems = [f"{node.name}: {p}" for node, p in found if p]
    if problems:
        die("no node was created:\n  " + "\n  ".join(problems))


def _join_hosts_network(nodes: list[ClusterNode], prefix: int) -> None:
    """Make nodes on different hosts able to reach each other.

    Each node's NIC on the network the hosts share -- its passthrough
    InfiniBand VF, or its tcp:lan= NIC -- gets its address (node.addr),
    and LNet runs there.  Every node's root key goes into every node's
    authorized_keys: images built on different hosts have different
    keys, and pdsh runs from any node to any other.  *prefix* is the
    length of --cluster-subnet.
    """
    macs = {n.name: _lan_mac(n.name) for n in nodes}
    mixed = any(n.ib_addr for n in nodes)
    fabric = (
        "Ethernet and InfiniBand"
        if mixed
        else "Ethernet"
        if any(macs.values())
        else "InfiniBand"
    )
    print(f"\n--- Joining the nodes across hosts ({fabric} addresses)...")
    failed = _parallel_cluster_op(
        nodes,
        lambda node: _node_step(
            node,
            remote_host.link_script(
                node.addr,
                prefix,
                macs[node.name],
                node.ib_addr,
                _lnet_nets(node),
            ),
            f"{node.addr}"
            + (f" and {node.ib_addr}" if node.ib_addr else "")
            + f" on the {fabric} link",
        ),
        success_verb="address set",
        failure_verb="address FAILED",
    )
    if failed:
        die(f"no {fabric} address on {', '.join(failed)}")
    keys: set[str] = set()
    for node in nodes:
        r = run_ssh(node.ip, "cat /root/.ssh/id_ed25519.pub", timeout=60)
        if r.returncode != 0 or not r.stdout.strip().startswith("ssh-"):
            die(f"{node.name}: cannot read its root key")
        keys.add(r.stdout.strip().splitlines()[0])
    block = "\n".join(sorted(keys)) + "\n"
    script = (
        "umask 077; f=/root/.ssh/authorized_keys; touch $f; "
        'while read -r k; do grep -qxF "$k" $f || echo "$k" >> $f; done'
    )
    failed = []
    for node in nodes:
        r = subprocess.run(
            sshpass_ssh_argv(node.ip, script, extra_opts=SSH_KEEPALIVE_OPTS),
            input=block,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if r.returncode != 0:
            failed.append(node.name)
    if failed:
        die(f"root keys not shared with {', '.join(failed)}")

    # Each node reaches every other one by its cluster address, and a
    # node on InfiniBand every other one there.
    def probe_of(node: ClusterNode) -> str:
        peers = [n.addr for n in nodes]
        if node.ib_addr:
            peers += [n.ib_addr for n in nodes if n.ib_addr]
        return " && ".join(f"ping -c1 -W3 {a} >/dev/null" for a in peers)

    failed = _parallel_cluster_op(
        nodes,
        lambda node: _node_step(node, probe_of(node), "reaches every node"),
        success_verb="reaches the others",
        failure_verb="cannot reach the others",
    )
    if failed:
        hints = []
        if "InfiniBand" in fabric:
            hints.append("is a subnet manager running on the fabric?")
        if "Ethernet" in fabric:
            hints.append(
                "are the lan= interfaces on one L2 network, and does it "
                "let a port carry other MAC addresses (not Wi-Fi)?"
            )
        hint = " ".join(hints)
        die(
            f"{', '.join(failed)} cannot reach every node over {fabric}: {hint}"
        )


def _lnet_nets(node: ClusterNode) -> tuple[str, ...]:
    """The nets LNet runs on *node* in a cluster that mixes fabrics.

    Servers run both, for clients of either; a client runs InfiniBand
    when it has a VF, else Ethernet.  Empty outside such a cluster: the
    node's one link decides.
    """
    if not node.ib_addr:
        return ()
    return ("o2ib", "tcp") if node.is_server else ("o2ib",)


def _lan_mac(name: str) -> str:
    """MAC of VM *name*'s tcp:lan= NIC, or "" when it has none."""
    for _idx, nic, _tap, mac in VMInfo.load(name).extra_nics():
        if nic.lan:
            return mac
    return ""


def _node_step(
    node: ClusterNode, script: str, what: str
) -> tuple[str, int, str]:
    try:
        r = run_ssh(node.ip, script, timeout=120)
    except subprocess.TimeoutExpired as e:
        return node.name, 1, f"{what}: timed out after {e.timeout}s"
    return node.name, r.returncode, (r.stdout + r.stderr).strip()


class _Creates:
    """The node creates under way, so that an interrupt can end them."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.procs: dict[subprocess.Popen[str], bool] = {}
        self.stopping = False

    @contextlib.contextmanager
    def running(
        self, proc: subprocess.Popen[str], tied: bool
    ) -> Iterator[None]:
        with self.lock:
            self.procs[proc] = tied
            late = self.stopping
        if late:
            self.stop()
        try:
            yield
        finally:
            with self.lock:
                self.procs.pop(proc, None)

    @contextlib.contextmanager
    def ended_by_interrupt(self) -> Iterator[None]:
        """For inside a pool, which waits for its creates when left."""
        self.stopping = False
        try:
            yield
        except KeyboardInterrupt:
            self.stop()
            raise

    def stop(self) -> None:
        """Have every create undo itself: a local one on SIGTERM, one on
        another host (*tied*) when its stdin closes."""
        with self.lock:
            self.stopping = True
            procs = dict(self.procs)
        for proc, tied in procs.items():
            with contextlib.suppress(OSError):
                if tied and proc.stdin is not None:
                    proc.stdin.close()
                else:
                    proc.terminate()


_creates = _Creates()


def _run_prefixed(
    cmd: list[str], name: str, *, timeout: float, tied: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run a node's child command, echoing each line it writes as
    ``  <name>: <line>`` as it comes, and return its whole output.

    Captured to the end, a five-node create printed nothing for minutes
    while the nodes booted, so a redirected log could not show which
    one was slow.  Raises TimeoutExpired, having killed the child, past
    ``timeout``.  *tied*: a create on another host
    (remote_host.host_ltvm_argv), which ends when its stdin does.
    """
    # The children wait for ssh as long as cluster_ssh_timeout() says,
    # unless the user set LTVM_SSH_TIMEOUT, which they inherit as is.
    env = dict(
        os.environ,
        PYTHONUNBUFFERED="1",
        LTVM_SSH_TIMEOUT_DEFAULT=str(CLUSTER_SSH_TIMEOUT),
    )
    lines: list[str] = []
    expired = threading.Event()
    with (
        subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if tied else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            env=env,
            # A Ctrl-C must reach the ltvm on the host, not its ssh.
            start_new_session=tied,
        ) as proc,
        _creates.running(proc, tied),
    ):

        def _expire() -> None:
            expired.set()
            proc.kill()

        timer = threading.Timer(timeout, _expire)
        timer.start()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.append(line)
                print(f"  {name}: {line.rstrip()}", flush=True)
            rc = proc.wait()
        finally:
            timer.cancel()
    if expired.is_set():
        raise subprocess.TimeoutExpired(cmd, timeout, "".join(lines))
    return subprocess.CompletedProcess(cmd, rc, "".join(lines), "")


# Headroom over the inner `ltvm create`'s own budgets: disk creation
# and launching QEMU happen outside them.
_NODE_CREATE_HEADROOM = 270


def _node_arch(os_target: str | None, arch: str | None) -> str:
    """The arch a node's `ltvm create` will boot."""
    from .cli.util import arch_for

    return arch_for(os_target or DEFAULT_TARGET, arch)


def _node_create_timeout(arch: str = "x86_64") -> int:
    """Wall-clock budget for one node's child `ltvm create`.

    A backstop over the child's own limits, which end it first: the
    longest wait for SSH (ssh_wait_cap, which stretches
    cluster_ssh_timeout() while the guest's console moves) and the kdump seeding after it,
    whose restart alone may take 300s on a loaded host.  A budget of
    SSH_TIMEOUT + 270s killed nodes that were up and seeding kdump, and
    the cleanup loop then destroyed the whole cluster.
    """
    from .vm_commands import KDUMP_SEED_BUDGET

    return (
        ssh_wait_cap(ssh_wait_budget(cluster_ssh_timeout(), arch))
        + KDUMP_SEED_BUDGET
        + _NODE_CREATE_HEADROOM
    )


def _node_targets(
    node_specs: list[ClusterNode],
    targets: list[str | None] | None,
    os_target: str | None,
) -> dict[str, str | None]:
    """Map each node name to its own target, or None for the cluster's.

    A node whose own target is the cluster-wide one maps to None, so
    `rocky9 mgs:a:1 rocky9 client:b` behaves as if written once.
    """
    if targets is None:
        targets = [None] * len(node_specs)
    if len(targets) != len(node_specs):
        die("internal error: node_targets does not match node specs")
    from .target_config import list_targets

    known = set(list_targets())
    result: dict[str, str | None] = {}
    for node, t in zip(node_specs, targets):
        if t is not None and t not in known:
            die(f"unknown target {t!r} for node {node.name!r}")
        result[node.name] = t if t != os_target else None
    return result


def _node_kernels(
    node_specs: list[ClusterNode],
    kernels: list[str | None] | None,
    node_targets: dict[str, str | None],
    os_target: str | None,
) -> dict[str, str | None]:
    """Map each node name to its own kernel, or None.

    A node kernel is one of the node's own target's: declared in
    targets.yaml or already built.  Checked here, before any node is
    created, rather than by the node's `ltvm create` once the others
    are up.
    """
    from .target_config import TargetConfig

    if kernels is None:
        kernels = [None] * len(node_specs)
    if len(kernels) != len(node_specs):
        die("internal error: node_kernels does not match node specs")
    result: dict[str, str | None] = {}
    for node, k in zip(node_specs, kernels):
        result[node.name] = k
        if k is None:
            continue
        target = node_targets.get(node.name) or os_target or DEFAULT_TARGET
        try:
            tc = TargetConfig(target)
        except ValueError as e:
            die(f"node {node.name!r}: {e}")
        declared = tc.declared_kernels()
        if tc._short_kernel_name(k) in declared:
            continue
        if (tc.output_dir / "kernels" / tc.resolve_kernel(k)).is_dir():
            continue
        die(
            f"node {node.name!r}: {target} has no kernel {k!r} "
            f"(declared: {', '.join(declared)})"
        )
    return result


def _node_variants(
    node_specs: list[ClusterNode],
    variants: list[str | None] | None,
    node_targets: dict[str, str | None],
    os_target: str | None,
) -> dict[str, str | None]:
    """Map each node name to its own variant, or None.

    A node variant is one its own target declares, checked here before
    any node is created.
    """
    from .target_config import TargetConfig

    if variants is None:
        variants = [None] * len(node_specs)
    if len(variants) != len(node_specs):
        die("internal error: node_variants does not match node specs")
    result: dict[str, str | None] = {}
    for node, v in zip(node_specs, variants):
        result[node.name] = v
        if v is None:
            continue
        target = node_targets.get(node.name) or os_target or DEFAULT_TARGET
        try:
            TargetConfig(target).variant(v)
        except ValueError as e:
            die(f"node {node.name!r}: {e}")
    return result


def _node_nvme_sizes(
    nodes: list[ClusterNode], client_flags: list[str], node_flags: list[str]
) -> dict[str, list[int]]:
    from .vm_commands import parse_nvme_size

    client_sizes = [parse_nvme_size(s, "--client-nvme") for s in client_flags]
    sizes = {
        node.name: client_sizes.copy() if node.is_client else []
        for node in nodes
    }
    for item in node_flags:
        name, sep, size = item.partition("=")
        if not sep or not name or not size:
            die(f"--node-nvme {item!r}: expected VM=SIZE")
        if name not in sizes:
            die(f"--node-nvme {item!r}: no node {name!r} in the cluster")
        sizes[name].append(parse_nvme_size(size, f"--node-nvme {name}="))
    return sizes


def _print_cluster_plan(
    cluster_name: str,
    node_specs: list[ClusterNode],
    options: _NodeOptions,
    vm: VMOptions,
    backend: str,
) -> None:
    """Report what `cluster create` would do, for --dry-run.

    Per-node IPs are not shown: each node's `ltvm create` claims one
    under a lock, so there is no honest answer without claiming them.
    """
    from .vm_commands import nvme_summary

    print(
        f"Would create cluster '{cluster_name}' with {len(node_specs)} nodes:"
    )
    for node in node_specs:
        disks = []
        if node.mdt_disks:
            disks.append(f"{node.mdt_disks} MDT")
        if node.own_mgt:
            disks.append("1 MGT")
        if node.ost_disks:
            disks.append(f"{node.ost_disks} OST")
        if node.failover_for:
            disks.append(f"those of {node.failover_for}")
        own = options.own_targets.get(node.name)
        own_kernel = options.own_kernels.get(node.name)
        own_variant = options.own_variants.get(node.name)
        nvme = nvme_summary(options.nvme[node.name])
        print(
            f"  {node.name:<20} roles={'+'.join(node.roles):<16} "
            f"disks={', '.join(disks) or 'none'}"
            + (f"  nvme={nvme}" if nvme else "")
            + (f"  OST PI={vm.ost_pi}" if vm.ost_pi and node.ost_disks else "")
            + (f"  target={own}" if own else "")
            + (f"  kernel={own_kernel}" if own_kernel else "")
            + (f"  variant={own_variant}" if own_variant else "")
            + (f"  nics={' '.join(node.nics)}" if node.nics else "")
        )
    mem_desc = f"{vm.mem} MB" if vm.mem is not None else "target default"
    arch_desc = f" arch={options.arch}" if options.arch else ""
    print(
        "Applied to every node:"
        if not any(options.own_targets.values())
        else "Applied to every node without its own target:"
    )
    variant_desc = (
        f" variant={options.variant}" if options.variant != "base" else ""
    )
    print(f"  target:  {options.target or 'default'}{arch_desc}{variant_desc}")
    if backend:
        print(f"  backend: {backend}")
    print(f"  kernel:  {options.kernel or 'target default'}")
    print(f"  cpu/mem: {vm.vcpus} vcpus, {mem_desc}")
    if vm.disk_size:
        print(f"  disk:    {vm.disk_size} each")
    if vm.root_size:
        print(f"  root:    {vm.root_size} each")
    if vm.disk_dir:
        print(f"  disks:   in {vm.disk_dir}")
    cache = vm.disk_cache or f"{default_disk_cache()} (default)"
    if any(n.failover_for for n in node_specs):
        cache += f", {SHARED_DISK_CACHE} on the failover pairs' shared disks"
    print(f"  cache:   {cache}")
    if vm.disk_prealloc:
        print(f"  prealloc: {vm.disk_prealloc}")
    if vm.disk_floor is not None:
        print(f"  floor:   {vm.disk_floor} kept free")
    if vm.nic:
        print(f"  nics:    eth0 (mgmt) + {', '.join(vm.nic)}")
    if vm.kernel_args:
        print(f"  cmdline: + {vm.kernel_args}")
    if vm.disable_nesting:
        print("  nesting: disabled for every node")
    if vm.nesting:
        print("  nesting: on for every node (macOS)")
    if vm.numa_nodes:
        print(f"  numa:    {vm.numa_nodes} nodes")
    if vm.numa_dist:
        print(f"  dist:    {vm.numa_dist}")
    if vm.host_node >= 0:
        print(f"  host:    NUMA node {vm.host_node}")
    if vm.shmrdma:
        print(f"  shmrdma: {vm.shmrdma}")
    if vm.p2pmem:
        print(f"  p2pmem:  {vm.p2pmem} on client nodes")
    if vm.eth0_speed is not None:
        speed = f"{vm.eth0_speed} Mbps" if vm.eth0_speed else "no link speed"
        print(f"  eth0:    {speed}")
    if vm.no_ksm:
        print("  ksm:     off (memory not merged, counted in full)")
    # None is the host's default, which each node's create reads for itself.
    for label, value in (
        ("pin:", vm.pin),
        ("l3 bind:", vm.l3_bind),
        ("reports:", vm.page_reporting),
        ("reclaim:", vm.guest_reclaim),
        ("kdump:", vm.kdump),
    ):
        if value is not None:
            print(f"  {label:<8} {'on' if value else 'off'}")
    print(f"  owner:   {vm.owner_id}")
    print("Nothing was written.  Re-run without --dry-run to create it.")


def _require_cluster_disk(
    cluster_name: str,
    node_specs: list[ClusterNode],
    node_nvme: dict[str, list[int]],
    disk_size: str | None,
    disk_dir: str | None,
    floor_arg: str | None,
    wait_seconds: int,
    *,
    preallocate: bool = False,
    room: dict[str, Any] | None = None,
    boot_bytes: int = 0,
) -> bool:
    """Admit the cluster's disk growth as one unit (disk_reserve), or
    wait up to *wait_seconds* for it: each node's create then finds its
    VM reserved and adds nothing of its own, so no cluster is left half
    made for want of disk space."""
    from . import disk_floor
    from .vm_commands import _parse_disk_size

    try:
        floor = disk_floor.floor_of({"disk_floor": floor_arg})
    except disk_floor.SizeError as e:
        die(f"--disk-floor: {e}")
    size = _parse_disk_size(disk_size)
    data = 0
    for n in node_specs:
        disks = 0
        if not n.failover_for:
            disks = n.mdt_slots + n.ost_disks
        data += disks * size + sum(node_nvme.get(n.name) or [])
    room = room or {}
    data_dir = Path(
        disk_dir or room.get("root_dir") or disk_floor.overlays_dir()
    )
    nodes = [n.name for n in node_specs]
    machine = disk_floor.new_machine(
        data_dir,
        len(nodes) * disk_floor.ROOT_GROWTH,
        disk_floor.data_growth(data, preallocate),
        nodes=nodes,
        name=cluster_name,
        **room,
    )
    if boot_bytes:
        with_boot = dataclasses.replace(machine, root=machine.root + boot_bytes)
        if not disk_floor.create_shortfall(
            floor, with_boot, extra_root=boot_bytes
        ):
            return True
        print("No disk room for temporary RAM files, booting independently")
    disk_floor.wait_for_room(floor, machine, wait_seconds)
    return False


def _require_cluster_memory(
    node_specs: list[ClusterNode],
    mem: int | None,
    node_targets: dict[str, str | None],
    os_target: str | None,
    wait_seconds: int,
    unmerged_ram: bool = False,
    owner_id: str | None = None,
    reclaim: bool = False,
    backend: str = "",
    p2pmem: str = "",
) -> dict[str, int]:
    """Refuse a cluster whose nodes cannot all start, before any does.
    Each node's memory (MiB); empty when it cannot be told here.

    Each node's create checks only its own memory, so a cluster too big
    for the budget built the first nodes, failed the next and rolled
    them all back.  With --wait the running VMs may yet stop, so only
    a cluster too big for an idle host is refused.
    """
    from .qemu_run import (
        PODMAN_LABEL,
        charged_mb,
        fixed_count,
        guest_memory_budget,
        live_admits,
        macos_fixed,
        podman_machine_memory,
        running_vm_memory,
    )
    from .target_config import TargetConfig

    if backend:
        whpx_create.cluster_memory(
            node_specs, mem, node_targets, os_target, p2pmem, wait_seconds
        )
        return {}
    budget = guest_memory_budget()
    if budget is None:
        return {}
    sizes: dict[str, int] = {}
    for node in node_specs:
        if mem is not None:
            sizes[node.name] = mem
            continue
        target = node_targets.get(node.name) or os_target or DEFAULT_TARGET
        try:
            sizes[node.name] = TargetConfig(target).default_mem
        except (ValueError, FileNotFoundError):
            return {}
    need = sum(
        charged_mb(m, unmerged_ram, budget.overcommit) for m in sizes.values()
    )
    # Waiting can stop VMs, but not shrink the podman machine.
    running = (
        podman_machine_memory()
        if wait_seconds
        else running_vm_memory(overcommit=budget.overcommit)
    )
    used = sum(m for _, m in running)
    limit = budget.limit_mb
    describe = budget.describe()
    fixed = budget.packing is not None and macos_fixed(budget.packing, owner_id)
    if fixed:
        describe = f"{budget.source} {budget.total_mb} MiB less the reserve"
        limit, counted = fixed_count(budget)
        need = sum(sizes.values())
        if not wait_seconds:
            running, used = counted, sum(m for _, m in counted)

    def refuse(message: str) -> NoReturn:
        refusal_log.note(
            sizes, sum(sizes.values()), owner_id, "memory", message
        )
        die(message)

    biggest = max(sizes.values(), default=0)
    if biggest <= budget.budget_mb and used + need <= limit:
        # Each node's create checks live memory for itself only, so
        # without --wait the last nodes found no room and rolled the
        # first back.
        verdict = (
            None
            if wait_seconds
            else live_admits(
                list(sizes.values()),
                unmerged_ram,
                kind="node",
                owner=owner_id,
                reclaim=reclaim,
            )
        )
        if verdict is None:
            return sizes
        fits, total, headroom, live = verdict
        if fits:
            return sizes
        refuse(
            f"not enough free host memory for the cluster's "
            f"{len(node_specs)} nodes now\n"
            f"  requested:    {total} MiB\n"
            f"  room:         {max(0, headroom)} MiB of "
            f"{(live.compressible_mb if fixed else 0) or live.available_mb} "
            "MiB available"
            + (
                f"\n  memory pressure: {live.describe_pressure()}"
                if live.pressure
                else ""
            )
            + "\n  running VMs and other programs hold this memory; close "
            "programs, stop VMs, or --wait SECONDS"
        )
    lines = [
        f"not enough memory for the cluster's {len(node_specs)} nodes",
        f"  requested:    {need} MiB ({', '.join(f'{n} {m}' for n, m in sizes.items())})",
        f"  host budget:  {limit} MiB ({describe}"
        + (
            f", overcommit {budget.overcommit:g}"
            if budget.overcommit != 1.0 and not fixed
            else ""
        )
        + ")",
    ]
    vms = [(n, m) for n, m in running if not n.startswith(PODMAN_LABEL)]
    machines = [(n, m) for n, m in running if n.startswith(PODMAN_LABEL)]
    for label, entries in (
        ("running VM(s)", vms),
        ("podman machine(s)", machines),
    ):
        if entries:
            lines.append(
                f"  already used: {sum(m for _, m in entries)} MiB across "
                f"{len(entries)} {label}: "
                + ", ".join(
                    f"{n} {m}" for n, m in sorted(entries, key=lambda x: -x[1])
                )
            )
    hints = ["pass a smaller --mem", "create fewer nodes"]
    if vms:
        hints.insert(0, "stop VMs")
        hints.append("--wait SECONDS for running VMs to stop")
    if machines:
        hints.append("podman machine set --memory MiB (stop it first)")
    lines.append("  " + ", ".join(hints[:-1]) + ", or " + hints[-1])
    refuse("\n".join(lines))


def _boot_groups(nodes: list[ClusterNode]) -> list[list[str]]:
    """Only matching block device layouts can load the same QEMU state."""
    groups: dict[tuple[int, int], list[str]] = {}
    for node in nodes:
        key = (node.mdt_slots, node.ost_disks)
        groups.setdefault(key, []).append(node.name)
    return [group for group in groups.values() if len(group) > 1]


def _drop_orphaned_record(name: str, record: Path, dry_run: bool) -> None:
    """Remove the *record* of an earlier cluster *name* whose VMs are all
    gone; die on that of any other."""
    with contextlib.nullcontext() if dry_run else VMInfo(name, "")._info_lock():
        try:
            orphaned = ClusterInfo.load(name).orphaned()
        except ClusterNotFound:
            orphaned = None
        except (RuntimeError, ValueError):
            orphaned = False
        if orphaned is False:
            die(f"cluster '{name}' already exists")
        if orphaned and not dry_run:
            record.unlink(missing_ok=True)
            print(f"removed stale cluster record {name}: all its VMs are gone")


def _check_node_names(nodes: list[ClusterNode]) -> None:
    # Refuse a spec that names the same node twice.  Nothing checked,
    # so `cluster create co2 mgs+mds:co2-a:1 oss:co2-a:3` launched two
    # concurrent `ltvm create co2-a` subprocesses racing on one .info,
    # overlay and TAP -- or the loser adopted the winner and reported
    # success.  The saved ClusterInfo then carried the same host twice
    # with contradictory disk roles, and generate_local_sh assigned it
    # MDSDEV and OSTDEV letters from two different disk_offset
    # computations, pointing at overlapping devices.
    seen_names: set[str] = set()
    dupes: set[str] = set()
    for n in nodes:
        if n.name in seen_names:
            dupes.add(n.name)
        seen_names.add(n.name)
    if dupes:
        die(
            f"node name(s) listed more than once: "
            f"{', '.join(sorted(dupes))}\n"
            f"Each node in a cluster needs its own name."
        )

    # Report all conflicts up front. Each child rechecks under the IP lock.
    taken = [
        n.name
        for n in nodes
        if any((d / f"{n.name}.info").exists() for d in (SOCKETS, remote_dir()))
    ]
    if taken:
        die(
            f"VM(s) already exist: {', '.join(taken)}\n"
            f"cluster create would adopt them, and would destroy them "
            f"if another node failed.\n"
            f"Destroy them first, or pick different node names."
        )


def _cluster_nodes(
    args: argparse.Namespace,
) -> tuple[list[ClusterNode], list[ClusterNode]]:
    """The nodes of the specs, and their failover partners."""
    spec_nodes = [parse_node_spec(s) for s in args.nodes]
    partners = failover_partners(
        spec_nodes, dict(getattr(args, "failover", None) or {})
    )
    node_specs = spec_nodes + partners
    _check_node_names(node_specs)

    mgs_count = sum(1 for n in node_specs if n.is_mgs)
    if mgs_count == 0:
        die("cluster needs at least one node with mgs role")
    if mgs_count > 1:
        die("cluster can only have one MGS node")

    if not any(n.is_mds for n in node_specs):
        die("cluster needs at least one node with mds role")

    if getattr(args, "mgt_disk", False):
        mgs = next(n for n in node_specs if n.is_mgs)
        if not mgs.is_mds:
            die(
                f"--mgt-disk: {mgs.name} is no MDS, so its MGT has a disk "
                f"of its own already"
            )
        mgs.mgt_disk = True
    return spec_nodes, partners


def _check_ost_pi(
    ost_pi: str, spec_nodes: list[ClusterNode], partners: list[ClusterNode]
) -> None:
    from . import nvme_pi

    if partners:
        die("--ost-pi cannot be used with --failover")
    oss_nodes = [n for n in spec_nodes if n.is_oss]
    if not oss_nodes:
        die("--ost-pi requires an OSS")
    for node in oss_nodes:
        if problem := nvme_pi.layout_problem(ost_pi, node.ost_disks):
            die(f"{node.name}: {problem}")


@dataclass(frozen=True)
class _NodeOptions:
    """What each node boots, and its NVMe disks.

    *target*, *kernel* and *variant* are the cluster's.  The dicts give,
    by node name, what a node has of its own.
    """

    target: str | None
    arch: str | None
    kernel: str | None
    variant: str
    own_targets: dict[str, str | None]
    own_kernels: dict[str, str | None]
    own_variants: dict[str, str | None]
    nvme: dict[str, list[int]]

    # A node named after its own target boots that target's default
    # kernel, or its --node-kernel, and base variant: --kernel/--variant
    # name things in the cluster-wide target, and another target has
    # its own names.
    def target_of(self, name: str) -> str | None:
        return self.own_targets[name] or self.target

    def kernel_of(self, name: str) -> str | None:
        return self.own_kernels[name] or (
            None if self.own_targets[name] else self.kernel
        )

    def variant_of(self, name: str) -> str:
        return self.own_variants[name] or (
            "base" if self.own_targets[name] else self.variant
        )


def _node_options(
    args: argparse.Namespace,
    asked: VMOptions,
    spec_nodes: list[ClusterNode],
    partners: list[ClusterNode],
) -> _NodeOptions:
    node_nvme = _node_nvme_sizes(
        spec_nodes + partners,
        getattr(args, "client_nvme", None) or [],
        getattr(args, "node_nvme", None) or [],
    )
    os_target = getattr(args, "os", None)
    node_targets = _node_targets(
        spec_nodes, getattr(args, "node_targets", None), os_target
    )
    node_kernels = _node_kernels(
        spec_nodes,
        getattr(args, "node_kernels", None),
        node_targets,
        os_target,
    )
    node_variants = _node_variants(
        spec_nodes,
        getattr(args, "node_variants", None),
        node_targets,
        os_target,
    )
    # A partner boots what its primary boots: it mounts the same targets.
    for p in partners:
        node_targets[p.name] = node_targets[p.failover_for]
        node_kernels[p.name] = node_kernels[p.failover_for]
        node_variants[p.name] = node_variants[p.failover_for]
    return _NodeOptions(
        target=os_target,
        arch=asked.arch,
        kernel=asked.kernel,
        variant=asked.variant or "base",
        own_targets=node_targets,
        own_kernels=node_kernels,
        own_variants=node_variants,
        nvme=node_nvme,
    )


def _cluster_nics(specs: tuple[str, ...]) -> list[Any]:
    from .vm_commands import parse_nics

    # Multi-NIC: same list of --nic specs applies to every node in the
    # cluster.
    # Parsed here so a bad spec fails once, before any node exists, and
    # each node gets the canonical spelling.
    nic_specs = parse_nics(list(specs))
    # Validate one common layout before any cluster node can be created.
    network_issue = nic_network_problem(nic_specs)
    if network_issue:
        die(network_issue)
    return nic_specs


@dataclass(frozen=True)
class _Placement:
    """What _placement() returns, each by node name."""

    hosts: dict[str, str]
    nics: dict[str, list[str]]
    addrs: dict[str, str]
    ib_addrs: dict[str, str]


@dataclass(frozen=True)
class _CommonOptions:
    """What every node gets alike, checked or resolved once for all of
    them.

    *vm* is what a node's create is given, less what the node may have of
    its own (_NodeOptions, _Placement).
    """

    vm: VMOptions
    shared_ram: bool
    backend: str
    owner_id: str


def _common_options(
    args: argparse.Namespace,
    nic_specs: list[Any],
    node_nics: dict[str, list[NicSpec]],
    options: _NodeOptions,
) -> _CommonOptions:
    from .vm_commands import _validate_kernel_args

    vm = VMOptions.from_args(args)
    kernel_args = _validate_kernel_args(vm.kernel_args)
    for own in [nic_specs, *node_nics.values()]:
        problem = nic_numa_problem(own, vm.numa_nodes)
        if problem:
            die(problem)
    # Every NIC any node has, for the checks that cover them all.
    all_nics = nic_specs + [x for own in node_nics.values() for x in own]
    shared_ram = bool(vm.shmrdma) or any(n.on_switch for n in all_nics)
    backend = whpx_create.backend_for(args)
    if backend:
        whpx_create.check_shared(args, all_nics)
    # What every node's create would refuse alike; the image checks stay
    # with the nodes, whose targets differ.
    problem = (
        host_node_problem(vm.host_node, backend=backend)
        or (
            shared_numa_problem(
                vm.numa_nodes, _node_arch(options.target, options.arch)
            )
            if shared_ram and not backend
            else None
        )
        or shmrdma_req.refusal(
            shmrdma_req.features_of(
                vm.shmrdma, all_nics, vm.host_node, vm.p2pmem
            ),
            arch=_node_arch(options.target, options.arch),
            backend=backend,
        )
    )
    if problem:
        die(problem)
    try:
        owner_id = resolve_owner_id(vm.owner_id)
    except ValueError as e:
        die(str(e))
    # Resolved once (a file is read here, not by every node) and handed
    # to each node in the stored spelling.
    try:
        dist = numa_dist.resolve(
            getattr(args, "numa_dist", None),
            getattr(args, "numa_dist_file", None),
            vm.numa_nodes,
        )
    except numa_dist.NumaDistError as e:
        die(str(e))
    return _CommonOptions(
        vm=dataclasses.replace(
            vm,
            nic=tuple(str(n) for n in nic_specs),
            kernel_args=kernel_args,
            numa_dist=dist,
            # Any negative number is unbound.
            host_node=max(vm.host_node, -1),
            # The resolved value, so all members share one owner even
            # though each node's create has a different process PID.
            owner_id=owner_id,
        ),
        shared_ram=shared_ram,
        backend=backend,
        owner_id=owner_id,
    )


def _print_dry_run(
    cluster_name: str,
    nodes: list[ClusterNode],
    options: _NodeOptions,
    placement: _Placement,
    common: _CommonOptions,
) -> None:
    _print_cluster_plan(cluster_name, nodes, options, common.vm, common.backend)
    if placement.hosts or placement.nics:
        print("Placement:")
        for node in nodes:
            where = placement.hosts.get(node.name) or "this host"
            extra = ", ".join(placement.nics.get(node.name, [])) or "-"
            addr = placement.addrs.get(node.name, "")
            ib = placement.ib_addrs.get(node.name, "")
            print(
                f"  {node.name:20} on {where}; nics: {extra}"
                + (f"; cluster address {addr}" if addr else "")
                + (f", InfiniBand {ib}" if ib else "")
            )


def _shared_boots(
    args: argparse.Namespace,
    nodes: list[ClusterNode],
    options: _NodeOptions,
    placement: _Placement,
    common: _CommonOptions,
    counted: VMInfo,
    node_mem: dict[str, int],
) -> list[list[str]]:
    """The groups of *nodes* that can each be forked from one boot; none
    when the host or an option rules that out."""
    from . import host_dump, suite_fork, vm_fork

    if not (
        not getattr(args, "no_fork", False)
        and sys.platform == "linux"
        and not os.environ.get(vm_fork.SOURCE_NODES)
        and not os.environ.get("LTVM_FORK_SOURCE_RAM")
        and not (
            any(n.failover_for for n in nodes)
            or placement.hosts
            or common.vm.nic
            or common.vm.shmrdma
            or common.backend
            or common.vm.numa_nodes
            or common.vm.kernel_args
            or common.vm.p2pmem
            or common.vm.host_node >= 0
            or common.vm.ost_pi
        )
        and node_mem
        and (options.target or DEFAULT_TARGET) == "rocky9"
        and options.variant == "base"
        and not host_dump.kdump_wanted(counted)
        and suite_fork.host_arch() == "x86_64"
        and _node_arch(options.target, options.arch) == "x86_64"
        and not _sudo_prefix()
    ):
        return []
    groups = _boot_groups(
        [
            n
            for n in nodes
            if not (
                options.own_targets[n.name]
                or options.own_kernels[n.name]
                or options.own_variants[n.name]
                or options.nvme[n.name]
                or placement.nics.get(n.name)
                or n.nics
            )
        ]
    )
    if groups and (why := suite_fork.host_problem()):
        print(f"Booting nodes independently: {why}")
        return []
    return groups


def _admit_cluster(
    args: argparse.Namespace,
    nodes: list[ClusterNode],
    options: _NodeOptions,
    placement: _Placement,
    common: _CommonOptions,
) -> tuple[list[VMInfo], set[str]]:
    """Die unless this host has the memory and disk for the cluster, or
    gets them within --wait.

    Returns the VMs that room_for() is to hold room for, and the names
    of the nodes forked from a shared boot.
    """
    vm = common.vm
    wait_seconds: int = getattr(args, "wait", 0)
    # What admission counts of a node, until its create has recorded it.
    counted = VMInfo(
        name=args.name,
        ip="",
        vcpus=vm.vcpus,
        kernel_args=vm.kernel_args,
        owner_id=common.owner_id,
        no_ksm=vm.no_ksm or common.shared_ram,
        page_reporting=vm.page_reporting,
        guest_reclaim=vm.guest_reclaim,
        kdump=vm.kdump,
    )
    node_mem = _require_cluster_memory(
        [n for n in nodes if not placement.hosts.get(n.name)],
        vm.mem,
        options.own_targets,
        options.target,
        wait_seconds,
        unmerged_ram=counted.no_ksm,
        owner_id=common.owner_id,
        reclaim=_reclaim.expected(counted),
        backend=common.backend,
        p2pmem=vm.p2pmem,
    )

    from . import disk_floor

    groups = _shared_boots(
        args, nodes, options, placement, common, counted, node_mem
    )
    use_boot = _require_cluster_disk(
        args.name,
        nodes,
        options.nvme,
        vm.disk_size,
        vm.disk_dir,
        vm.disk_floor,
        wait_seconds,
        preallocate=bool(vm.disk_prealloc),
        boot_bytes=sum(
            (node_mem[g[0]] << 20) + disk_floor.ROOT_GROWTH for g in groups
        ),
        room=whpx_create.disk_room(
            common.backend,
            lambda: whpx_create.cluster_sizes(
                nodes, vm.mem, options.own_targets, options.target
            ),
        ),
    )
    peers = {name for group in groups for name in group} if use_boot else set()
    room = [
        dataclasses.replace(counted, name=n, mem=m) for n, m in node_mem.items()
    ]
    return room, peers


def _print_header(cluster_name: str, options: _NodeOptions) -> None:
    os_target, arch = options.target, options.arch
    print(f"=== Creating cluster '{cluster_name}' ===", flush=True)
    if os_target:
        print(f"    Target: {os_target}{(' arch=' + arch) if arch else ''}")
    if options.kernel:
        print(f"    Kernel: {options.kernel}")
    if options.variant != "base":
        print(f"    Variant: {options.variant}")
    for name, t in options.own_targets.items():
        if t:
            print(f"    Target: {t} for {name}")
    for name, k in options.own_kernels.items():
        if k:
            print(f"    Kernel: {k} for {name}")
    for name, v in options.own_variants.items():
        if v:
            print(f"    Variant: {v} for {name}")


def _create_wave(
    wave: list[ClusterNode],
    start: Callable[
        [ThreadPoolExecutor, ClusterNode, Path | None],
        Future[tuple[str, int, str]],
    ],
    peers: set[str],
) -> list[str]:
    """Create the nodes of *wave* in parallel and return those that failed.

    *start* submits the create of one node to the pool; one of *peers*
    gets the directory of the boot they share.
    """
    from . import vm_state

    failed: list[str] = []
    with (
        contextlib.ExitStack() as stack,
        ThreadPoolExecutor(max_workers=len(wave)) as executor,
        _creates.ended_by_interrupt(),
    ):
        boot = None
        if peers:
            boot = Path(
                stack.enter_context(
                    tempfile.TemporaryDirectory(
                        prefix=".cluster-boot-", dir=vm_state.OVERLAYS
                    )
                )
            )
        futures = {
            start(executor, node, boot if node.name in peers else None): node
            for node in wave
        }
        for future in as_completed(futures):
            node = futures[future]
            try:
                name, rc, output = future.result()
            except Exception as e:
                # Don't let one node's exception (e.g. TimeoutExpired
                # from the inner subprocess) abandon the remaining
                # futures.  Mark this one as failed and keep
                # collecting -- the cleanup loop below needs an
                # accurate `failed` list.
                name = node.name
                rc = -1
                output = f"exception: {type(e).__name__}: {e}"
            if rc != 0:
                print(f"\n--- {name}: FAILED (rc={rc}) ---\n{output}")
                failed.append(name)
            else:
                print(f"  {name}: up")
    return failed


def _load_addresses(
    nodes: list[ClusterNode], placement: _Placement, creation_id: str
) -> None:
    # Load IPs now that all VMs are running; a node on another host is
    # known here by a copy of that host's record.
    for node in nodes:
        node.host = placement.hosts.get(node.name, "")
        node.addr = placement.addrs.get(node.name, "")
        node.ib_addr = placement.ib_addrs.get(node.name, "")
        if node.host:
            try:
                with VMInfo(node.name, "")._info_lock():
                    if (remote_dir() / f"{node.name}.info").exists():
                        die(f"{node.name} already exists")
                    remote_host.mirror_record(node.host, node.name)
            except (
                remote_host.RemoteHostError,
                ValueError,
                OSError,
            ) as e:
                die(f"{node.name}: {e}")
        vm = VMInfo.load(node.name)
        if vm.creation_id != creation_id:
            die(f"{node.name} was replaced during cluster creation")
        node.ip = vm.ip
        if node.host and not node.addr:
            # All on one other host: they meet on its own VM network.
            node.addr = remote_host.split(vm.ip)[0]


def _cluster_info(
    name: str, owner_id: str, nodes: list[ClusterNode]
) -> ClusterInfo:
    return ClusterInfo(
        name=name,
        owner_id=owner_id,
        nodes=[
            {
                "name": n.name,
                "roles": n.roles,
                "mdt_disks": n.mdt_disks,
                "ost_disks": n.ost_disks,
                "ip": n.ip,
                # Only when set, so a cluster without failover keeps
                # the record an older ltvm reads without a warning.
                **({"failover_for": n.failover_for} if n.failover_for else {}),
                **({"host": n.host} if n.host else {}),
                **({"addr": n.addr} if n.addr else {}),
                **({"ib_addr": n.ib_addr} if n.ib_addr else {}),
                **({"mgt_disk": True} if n.mgt_disk else {}),
                **({"nics": n.nics} if n.nics else {}),
            }
            for n in nodes
        ],
    )


def _connect_nodes(
    cluster_name: str,
    nodes: list[ClusterNode],
    placement: _Placement,
    subnet: str | None,
) -> None:
    """Join the nodes across hosts, and give each the others' names."""
    if placement.addrs:
        _join_hosts_network(
            nodes,
            ipaddress.ip_network(
                subnet or remote_host.DEFAULT_CLUSTER_SUBNET
            ).prefixlen,
        )

    print("\n--- Writing the cluster's names into each node's /etc/hosts...")
    hosts_failed = _distribute_cluster_hosts(
        cluster_name, nodes, {n.name: n.ip for n in nodes}
    )
    if hosts_failed:
        print(
            f"  Warning: /etc/hosts not written on "
            f"{', '.join(hosts_failed)}; those nodes resolve the others "
            f"through the host's DNS until `ltvm cluster deploy` "
            f"writes it.",
            file=sys.stderr,
        )


def cmd_cluster_create(args: argparse.Namespace) -> None:
    cluster_name = args.name
    # Cluster name flows into filesystem paths (SOCKETS/<name>.cluster)
    # so it needs the same character whitelist as VM names.
    from .vm_commands import (
        _size_label,
        _validate_disk_options,
        _validate_vm_name,
    )

    _validate_vm_name(cluster_name)
    dry_run = getattr(args, "dry_run", False)
    record = ClusterInfo(cluster_name, []).path
    if record.exists():
        _drop_orphaned_record(cluster_name, record, dry_run)

    spec_nodes, partners = _cluster_nodes(args)
    node_specs = spec_nodes + partners
    # As typed: _validate_disk_options() normalizes some of them on *args*,
    # and _common_options() reads them again after it.
    asked = VMOptions.from_args(args)
    if asked.ost_pi:
        _check_ost_pi(asked.ost_pi, spec_nodes, partners)
    options = _node_options(args, asked, spec_nodes, partners)
    if partners and asked.disk_cache not in ("", "none"):
        die(
            f"--disk-cache {asked.disk_cache}: a failover pair's disks are "
            f"always cache=none"
        )
    _validate_disk_options(args)
    nic_specs = _cluster_nics(asked.nic)
    node_nics = node_nic_lists(node_specs, list(asked.nic), asked.shmrdma)
    if node_nics and partners:
        # The framework formats --failnode from the partner's hostname,
        # which names its management address, not a NID on its nets.
        die(
            "--failover is not supported with @NET lists: the test "
            "framework would give the targets a failover NID on the "
            "management network"
        )
    if node_nics and getattr(args, "node_nics", None):
        die(
            "--node-nic adds to the NICs that --nic gives every node; with "
            "@NET lists in the node specs, give each node's NICs there "
            "instead"
        )
    placement = _Placement(*_placement(args, spec_nodes, partners, nic_specs))
    common = _common_options(args, nic_specs, node_nics, options)

    if dry_run:
        # Everything above is validation and reads -- name rules,
        # duplicate node names, already-taken VMs, the mgs/mds role
        # rules, owner resolution.  The first thing written is a node,
        # created by the pool below.
        _print_dry_run(cluster_name, node_specs, options, placement, common)
        return

    if placement.hosts or any(n.lan for n in nic_specs):
        _preflight_hosts(
            node_specs, placement.hosts, list(common.vm.nic), placement.nics
        )
    room, peers = _admit_cluster(args, node_specs, options, placement, common)
    _print_header(cluster_name, options)

    creation_id = str(uuid.uuid4())
    recorded: os.stat_result | None = None
    shared = {p.failover_for for p in partners}

    def start(
        executor: ThreadPoolExecutor, node: ClusterNode, boot: Path | None
    ) -> Future[tuple[str, int, str]]:
        own = dataclasses.replace(
            common.vm,
            target=options.target_of(node.name),
            kernel=options.kernel_of(node.name),
            variant=options.variant_of(node.name),
            nic=(
                *common.vm.nic,
                *placement.nics.get(node.name, []),
                *node.nics,
            ),
            nvme=tuple(_size_label(size) for size in options.nvme[node.name]),
            share_disks=node.name in shared,
            backend=whpx_create.node_option(common.backend),
        )
        return executor.submit(
            _create_one_node,
            node,
            own,
            host=placement.hosts.get(node.name, ""),
            boot=boot,
            creation_id=creation_id,
            wait_seconds=getattr(args, "wait", 0),
        )

    # Until it is whole, a cluster that fails or is interrupted leaves
    # nothing: no node, on any host, and no record.
    with room_for(room, getattr(args, "wait", 0)), interrupts.handled():
        print(f"    Creating {len(spec_nodes)} nodes in parallel...")
        try:
            failed = _create_wave(spec_nodes, start, peers)
            # A partner's create reads its primary's .info and opens its disks,
            # so the partners come up after every primary is up.
            if partners and not failed:
                print(f"    Creating {len(partners)} failover partner(s)...")
                failed = _create_wave(partners, start, peers)

            if failed:
                die(f"vm create failed for: {', '.join(failed)}")

            _load_addresses(node_specs, placement, creation_id)
            cluster = _cluster_info(cluster_name, common.owner_id, node_specs)
            with VMInfo(cluster_name, "")._info_lock():
                if record.exists():
                    die(f"cluster '{cluster_name}' already exists")
                cluster.save()
                recorded = record.stat()
            _connect_nodes(
                cluster_name,
                node_specs,
                placement,
                getattr(args, "cluster_subnet", None),
            )
        except BaseException as e:
            if isinstance(e, KeyboardInterrupt):
                print("\ninterrupted", file=sys.stderr)
            interrupts.ignore()
            print("destroying the cluster's nodes...", file=sys.stderr)
            # A node that would not go stays in the record, if there is one.
            if (
                not _destroy_created(node_specs, placement.hosts, creation_id)
                and recorded
            ):
                with (
                    VMInfo(cluster_name, "")._info_lock(),
                    contextlib.suppress(FileNotFoundError),
                ):
                    if os.path.samestat(recorded, record.stat()):
                        record.unlink()
            raise

    print(f"\n=== Cluster '{cluster_name}' created ===")
    print(f"  owner: {common.owner_id}")
    for n in node_specs:
        partner = f" of {n.failover_for}" if n.failover_for else ""
        print(f"  {n.name:<20} {n.ip:<18} {'+'.join(n.roles)}{partner}")
    if getattr(args, "image_lustre", False):
        print()
        _deploy_image_lustre(
            argparse.Namespace(
                name=cluster_name,
                image_lustre=True,
                mount=getattr(args, "mount", False),
            )
        )
        return
    print(
        f"\nNext: ltvm cluster deploy {cluster_name} "
        f"--build /path/to/lustre-release [--mount]\n"
        f"  or, with no tree: ltvm cluster deploy {cluster_name} "
        f"--image-lustre [--mount]"
    )


def _deploy_one_node(
    node_name: str,
    lustre_tree: str | Path,
    os_family: str = "rhel",
    zfs_staging: Path | None = None,
    userspace_only: bool = False,
    need_zfs: bool = False,
    zfs_arc_max: str | None = None,
    e2fsprogs: str | None = None,
) -> tuple[str, int, str]:
    """Deploy Lustre to one cluster node.

    ``need_zfs`` refuses a node that has no ZFS to run its targets on.
    ``zfs_arc_max`` is --zfs-arc-max (deploy.configure_zfs_arc) and
    ``e2fsprogs`` --e2fsprogs, which a Debian family node goes without.

    Returns (node_name, returncode, output_message).

    `lustre_tree` is the source tree the cluster's `--build` was
    pointed at; it determines where the per-tree staging dir lives.
    """
    from ltvm_pkg.deploy import (
        configure_zfs_arc,
        configure_zfs_mmp,
        deploy_to_vm,
        require_zfs_modules,
    )
    from ltvm_pkg.lustre_build import staging_path as _staging_path

    vm = VMInfo.load(node_name)
    if not vm.os_id:
        raise RuntimeError(f"VM '{vm.name}' has no os_id; recreate it")
    target = vm.os_id
    # Pass vm.arch + kernel so the staging dir matches what
    # build-lustre wrote.  Staging is keyed per-kernel so two kernels'
    # userland can coexist under one lustre tree.
    vm_arch = vm.arch
    deploy_kernel: str | None = None
    if vm.kernel:
        vm_kernel_name = Path(vm.kernel).parent.name
        if vm_kernel_name:
            deploy_kernel = vm_kernel_name
    if deploy_kernel is None:
        return (
            node_name,
            1,
            f"cannot resolve kernel for {node_name}: vm.kernel is unset",
        )
    staging = _staging_path(
        lustre_tree,
        target,
        arch=vm_arch,
        kernel=deploy_kernel,
        variant=vm.variant,
    )
    try:
        if need_zfs:
            require_zfs_modules(vm)
            configure_zfs_mmp(vm)
            configure_zfs_arc(vm, zfs_arc_max)
        # No fstype here: the cluster block written further down
        # (generate_local_sh) sets FSTYPE for every node, after anything
        # written here.
        deploy_to_vm(
            vm,
            staging,
            os_family=os_family,
            zfs_staging=zfs_staging,
            userspace_only=userspace_only,
            zfs_arc_max=zfs_arc_max,
        )
        if e2fsprogs:
            from ltvm_pkg.e2fsprogs import OS_FAMILIES
            from ltvm_pkg.e2fsprogs import install as install_e2fsprogs

            if os_family in OS_FAMILIES:
                now = install_e2fsprogs(vm, e2fsprogs)
                print(f"    {node_name}: installed {now} from {e2fsprogs}")
            else:
                print(f"    {node_name}: keeps its e2fsprogs (no packages)")
        return node_name, 0, "ok"
    except RuntimeError as e:
        return node_name, 1, str(e)


def _deployed_fstype(cluster: ClusterInfo, os_family: str) -> str | None:
    """The FSTYPE in the cluster block on a cluster deployed before its
    record kept one, or None."""
    from ltvm_pkg.deploy import read_kept_blocks

    try:
        ip = VMInfo.load(cluster.local_node().name).ssh_host
        block = read_kept_blocks(ip, os_family).get(CLUSTER_BLOCK_BEGIN, "")
    except (VMNotFound, OSError, RuntimeError, subprocess.SubprocessError):
        return None
    m = re.search(r"^FSTYPE=(?:\$\{_ltvm_env_FSTYPE:-)?(\w+)", block, re.M)
    return m.group(1) if m else None


def _backends(
    args: argparse.Namespace,
    cluster: ClusterInfo,
    fstype: str | None,
    os_family: str,
) -> tuple[str, dict[str, str]]:
    """The cluster's FSTYPE, *fstype* or that of its last deploy, and the
    backend of each kind of target that has another."""
    given = {
        role: fs
        for role in ("mdt", "ost", "mgt")
        if (fs := getattr(args, f"{role}_fstype", None))
    }
    roles = given
    if fstype is None:
        roles = {**cluster.fstypes, **given}
        fstype = (
            cluster.fstype or _deployed_fstype(cluster, os_family) or "ldiskfs"
        )
    mgs = cluster.mgs_node()
    if "mgt" in given and not mgs.own_mgt:
        die("--mgt-fstype: this cluster's MGT is MDT0 (see --mdt-fstype)")
    # The framework tells a wbcfs MDT0 on the MGS's host to be the MGS.
    if roles.get("mdt", fstype) == "wbcfs" and mgs.own_mgt and mgs.is_mds:
        die("a wbcfs MDT0 holds the MGT; this cluster's has its own disk")
    if "wbcfs" in (fstype, *roles.values()) and cluster.failover_partners():
        die("wbcfs keeps a target in its node's memory: no failover")
    return fstype, {r: fs for r, fs in roles.items() if fs != fstype}


def _write_cluster_local_sh(
    node_name: str,
    node_ip: str,
    local_sh: str,
    ssh_opts: list[str],
    os_family: str = "rhel",
) -> tuple[str, int, str]:
    """Put the cluster block into a node's cfg/local.sh.

    Returns (node_name, returncode, output).
    """
    from ltvm_pkg.deploy import splice_local_sh_block

    lustre_dir = lustre_libdir(os_family)
    cfg_path = f"{lustre_dir}/tests/cfg/local.sh"
    script = (
        f"mkdir -p {lustre_dir}/tests/cfg && t=$(mktemp) && cat > $t && "
        + splice_local_sh_block(
            cfg_path, "$t", CLUSTER_BLOCK_BEGIN, CLUSTER_BLOCK_END
        )
        + "; rc=$?; rm -f $t; exit $rc"
    )
    from ltvm_pkg.deploy import step_timeout

    try:
        r = subprocess.run(
            sshpass_ssh_argv(node_ip, script, extra_opts=SSH_KEEPALIVE_OPTS),
            input=local_sh,
            capture_output=True,
            text=True,
            timeout=step_timeout(),
        )
    except subprocess.TimeoutExpired as e:
        # Don't propagate out of the parallel executor; the caller checks
        # the returncode field and reports per-node failures.  Without
        # this catch, one stalled node tracebacks out of future.result()
        # and aborts the cluster config rollout mid-flight.
        return node_name, 1, f"timed out after {e.timeout}s writing {cfg_path}"
    combined = r.stdout
    if r.stderr:
        combined = combined + r.stderr if combined else r.stderr
    return node_name, r.returncode, combined.rstrip("\n")


# rocky10 images built before their Dockerfile took pdsh from epel-10
# have none: the 10.1 base pins an EPEL branch without it.
_EPEL10_METALINK = (
    "https://mirrors.fedoraproject.org/metalink?repo=epel-10&arch=$basearch"
)
_PDSH_SCRIPTS = {
    "rhel": (
        "rpm -q pdsh pdsh-rcmd-ssh >/dev/null 2>&1 && exit 0; "
        "dnf -y -q install pdsh pdsh-rcmd-ssh >/dev/null 2>&1 || "
        f"dnf -y -q install --setopt=epel.metalink='{_EPEL10_METALINK}' "
        "pdsh pdsh-rcmd-ssh"
    ),
    "debian": (
        "command -v pdsh >/dev/null && exit 0; "
        "DEBIAN_FRONTEND=noninteractive apt-get install -y -q pdsh"
    ),
    "suse": (
        "rpm -q pdsh >/dev/null 2>&1 && exit 0; "
        "zypper -n -q install --no-recommends pdsh"
    ),
}


def _install_guest_helpers(
    node_name: str, node_ip: str
) -> tuple[str, int, str]:
    """Install the helpers that local.sh names (GUEST_HELPERS).

    Every node gets them: the framework runs POWER_DOWN from whichever
    node drives the suite, and $ZPOOL on the servers.  Returns
    (node_name, returncode, output).
    """
    from ltvm_pkg.deploy import step_timeout

    for dest, src in GUEST_HELPERS.items():
        try:
            r = subprocess.run(
                sshpass_ssh_argv(
                    node_ip,
                    f"cat > {dest} && chmod 755 {dest}",
                    extra_opts=SSH_KEEPALIVE_OPTS,
                ),
                input=src.read_text(),
                capture_output=True,
                text=True,
                timeout=step_timeout(),
            )
        except subprocess.TimeoutExpired as e:
            return node_name, 1, f"timed out after {e.timeout}s writing {dest}"
        if r.returncode != 0:
            return node_name, r.returncode, (r.stdout + r.stderr).rstrip("\n")
    return node_name, 0, ""


def _set_up_power(cluster: str) -> None:
    """Give the nodes the host power service, so that ltvm-power cuts a
    node's power; without it, it crashes the node."""
    from . import power_api

    try:
        endpoint = power_api.configure(cluster)
    except (OSError, power_api.PowerApiError) as e:
        power_api.warn(str(e))
        return
    if endpoint is not None:
        print(f"  host power service: {endpoint.url}")


def lnet_graph(cluster: ClusterInfo) -> list[Any]:
    """Each node's nets and NIDs, from its VM record, for plan_routes."""
    from .lnet_routing import NodeNets

    graph = []
    for n in cluster.get_nodes():
        try:
            vm = VMInfo.load(n.name)
        except VMNotFound as e:
            die(f"cluster node missing: {e}")
        # A VM remade under the node's name without its NICs would
        # otherwise plan its peers' routes away.
        have = [str(nic) for nic in vm.nics]
        if n.nics and have != n.nics:
            die(
                f"{n.name} has NICs {' '.join(have) or 'none'}, not the "
                f"{' '.join(n.nics)} its cluster record names: recreate the "
                f"cluster"
            )
        nids = tuple(
            (
                nic.net,
                vm.nic_ips[i] if i < len(vm.nic_ips) else "",
                vm.nic_ip6s[i] if i < len(vm.nic_ip6s) else "",
            )
            for i, nic in enumerate(vm.nics)
            if nic.net
        )
        graph.append(NodeNets(name=n.name, router=n.is_router, nids=nids))
    return graph


def _configure_node_lnet(
    node_name: str, node_ip: str, script: str
) -> tuple[str, int, str]:
    """Run one node's config_script as root.  Returns (name, rc, output)."""
    from ltvm_pkg.deploy import step_timeout

    try:
        r = subprocess.run(
            sshpass_ssh_argv(node_ip, "bash -s", extra_opts=SSH_KEEPALIVE_OPTS),
            input=script,
            capture_output=True,
            text=True,
            timeout=step_timeout(),
        )
    except subprocess.TimeoutExpired as e:
        return node_name, 1, f"timed out after {e.timeout}s"
    return node_name, r.returncode, (r.stdout + r.stderr).rstrip("\n")


def configure_cluster_lnet(
    cluster: ClusterInfo,
    ssh_hosts: dict[str, str],
    ip_family: str,
    restart_routers: frozenset[str],
) -> None:
    """Write every node's routes and router config, and start the routers.

    A router named in *restart_routers* is restarted, to load a new
    build or YAML; any other is started only if its LNet is down.
    """
    from .lnet_routing import (
        ROUTER_RESTART,
        ROUTER_START,
        config_script,
        plan_routes,
    )

    nodes = cluster.get_nodes()
    # Only a cluster made with @NET lists can have routes, or the files
    # an earlier deploy wrote for them.
    if not any(n.nics for n in nodes):
        return
    ipv6 = ip_family == "ipv6"
    plans = plan_routes(lnet_graph(cluster), ipv6=ipv6)
    routers = cluster.router_nodes()
    if any(plans.values()) or routers:
        print("\n--- LNet routes:")
        for n in nodes:
            routes = plans[n.name]
            what = ", ".join(f"{r.net} via {r.gateway}" for r in routes)
            print(
                f"  {n.name}: "
                + ("forwarding; " if n.is_router else "")
                + (what or "no routes")
            )
    failed = _parallel_cluster_op(
        nodes,
        lambda node: _configure_node_lnet(
            node.name,
            ssh_hosts[node.name],
            config_script(plans[node.name], node.is_router, ipv6),
        ),
        success_verb="LNet config written",
        failure_verb="LNet config FAILED",
    )
    if failed:
        die(f"LNet config failed for: {', '.join(failed)}")
    if not routers:
        return
    failed = _parallel_cluster_op(
        routers,
        lambda node: _run_on_node(
            node.name,
            ssh_hosts[node.name],
            ROUTER_RESTART if node.name in restart_routers else ROUTER_START,
        ),
        success_verb="forwarding",
        failure_verb="router start FAILED",
    )
    if failed:
        die(f"LNet router start failed for: {', '.join(failed)}")


def _run_on_node(
    node_name: str, node_ip: str, command: str
) -> tuple[str, int, str]:
    """Run a router command on a node.  Returns (name, rc, output)."""
    from ltvm_pkg.deploy import step_timeout

    from .lnet_routing import ROUTER_READY_SECONDS

    try:
        r = run_ssh(
            node_ip,
            command,
            timeout=max(step_timeout(), ROUTER_READY_SECONDS + 60),
        )
    except subprocess.TimeoutExpired as e:
        return node_name, 1, f"timed out after {e.timeout}s"
    return node_name, r.returncode, (r.stdout + r.stderr).rstrip("\n")


def start_routers(cluster: ClusterInfo) -> None:
    """Bring up any router whose LNet is down, before a mount."""
    from .lnet_routing import ROUTER_START

    routers = cluster.router_nodes()
    if not routers:
        return
    ips: dict[str, str] = {}
    for n in routers:
        try:
            ips[n.name] = VMInfo.load(n.name).ssh_host
        except VMNotFound as e:
            die(f"cluster node missing: {e}")
    failed = _parallel_cluster_op(
        routers,
        lambda node: _run_on_node(node.name, ips[node.name], ROUTER_START),
        success_verb="forwarding",
        failure_verb="router start FAILED",
    )
    if failed:
        die(f"LNet router start failed for: {', '.join(failed)}")


def _ensure_pdsh(
    node_name: str, node_ip: str, os_family: str
) -> tuple[str, int, str]:
    """Install pdsh on a node that lacks it.

    The cluster block sets PDSH to pdsh over ssh, and without it
    llmount.sh fails every remote command with rc 127.
    """
    script = _PDSH_SCRIPTS.get(os_family, _PDSH_SCRIPTS["rhel"])
    try:
        r = run_ssh(node_ip, script, timeout=600)
    except subprocess.TimeoutExpired as e:
        return node_name, 1, f"timed out after {e.timeout}s installing pdsh"
    return (
        node_name,
        r.returncode,
        ((r.stdout or "") + (r.stderr or "")).strip(),
    )


def _cluster_os_family(node_families: dict[str, str]) -> str:
    """The OS family whose Lustre directory the cluster block names.

    cfg/local.sh sets LUSTRE, RLUSTRE and RPWD once for every node, and
    the framework uses them on the other nodes too.  Any family will do
    once _link_lustre_libdirs has made each node's directory reachable
    under the others' names.
    """
    return min(node_families.values(), default="rhel")


def _link_lustre_libdirs(
    nodes: list[ClusterNode],
    node_ips: dict[str, str],
    node_families: dict[str, str],
) -> list[str]:
    """In a cluster whose nodes install Lustre in different places (rhel
    and suse /usr/lib64/lustre, debian /usr/lib/lustre), link each
    other place to the node's own.  Returns the nodes that failed.

    A directory already there is not replaced: it would be another
    Lustre install, and the framework would run its scripts.
    """
    libdirs = {lustre_libdir(f) for f in node_families.values()}
    if len(libdirs) < 2:
        return []

    def _link(node: ClusterNode) -> tuple[str, int, str]:
        own = lustre_libdir(node_families[node.name])
        steps = []
        for other in sorted(libdirs - {own}):
            q_own, q_other = shlex.quote(own), shlex.quote(other)
            steps.append(
                f"if [ -e {q_other} ] && [ ! -L {q_other} ]; then "
                f"echo {q_other} is not a link to {q_own} >&2; exit 1; fi; "
                f"mkdir -p {shlex.quote(str(Path(other).parent))} && "
                f"ln -sfn {q_own} {q_other}"
            )
        try:
            r = run_ssh(node_ips[node.name], " && ".join(steps), timeout=60)
        except subprocess.TimeoutExpired as e:
            return node.name, 1, f"timed out after {e.timeout}s"
        return (
            node.name,
            r.returncode,
            ((r.stdout or "") + (r.stderr or "")).strip(),
        )

    return _parallel_cluster_op(
        nodes,
        _link,
        success_verb="Lustre directories linked",
        failure_verb="Lustre directory link FAILED",
    )


GUEST_HOSTS_BEGIN = "# --- ltvm cluster"
GUEST_HOSTS_END = "# --- END ltvm cluster"

# Replace the block, or append it.  sed rather than a rewrite through a
# new file, so /etc/hosts keeps its inode and mode; a file with no
# trailing newline gets one, or the first entry would join its last line.
_GUEST_HOSTS_SCRIPT = (
    f"{{ {GUEST_HOSTS_DEFAULT_SCRIPT}; }} && "
    f"sed -i '/^{GUEST_HOSTS_BEGIN}/,/^{GUEST_HOSTS_END}/d' /etc/hosts && "
    '{ [ -z "$(tail -c 1 /etc/hosts)" ] || echo; cat; } >> /etc/hosts'
)


def cluster_hosts_block(name: str, members: list[tuple[str, str]]) -> str:
    """The /etc/hosts block naming every member of cluster *name*.

    *members* is ``(node name, ip)`` pairs.
    """
    lines = [f"{GUEST_HOSTS_BEGIN} {name} (generated by ltvm) ---"]
    lines += [f"{ip}\t{node}" for node, ip in members]
    lines.append(f"{GUEST_HOSTS_END} ---")
    return "\n".join(lines) + "\n"


def _write_cluster_hosts(
    node_name: str, node_ip: str, block: str
) -> tuple[str, int, str]:
    """Put the cluster's hosts block into one node's /etc/hosts."""
    from ltvm_pkg.deploy import step_timeout

    try:
        r = subprocess.run(
            sshpass_ssh_argv(
                node_ip, _GUEST_HOSTS_SCRIPT, extra_opts=SSH_KEEPALIVE_OPTS
            ),
            input=block,
            capture_output=True,
            text=True,
            timeout=step_timeout(),
        )
    except subprocess.TimeoutExpired as e:
        return node_name, 1, f"timed out after {e.timeout}s writing /etc/hosts"
    return node_name, r.returncode, (r.stdout + r.stderr).rstrip("\n")


def _distribute_cluster_hosts(
    cluster_name: str, nodes: list[ClusterNode], ips: dict[str, str]
) -> list[str]:
    """Write every member's name into each member's /etc/hosts.

    The nodes reach each other by name -- pdsh, ssh, mds_HOST and the
    rest of cfg/local.sh -- and the host's DNS is not something every
    host provides: a dnsmasq that forwards a name it does not know, or
    the AAAA query for one it does, can leave each lookup waiting out
    the resolver's timeout.  Returns the nodes that failed.
    """
    # A cluster spanning hosts names its nodes by their addresses on
    # the network they share (node.addr); ips stays what ssh reaches.
    block = cluster_hosts_block(
        cluster_name, [(n.name, n.addr or ips[n.name]) for n in nodes]
    )
    return _parallel_cluster_op(
        nodes,
        lambda node: _write_cluster_hosts(
            node.name, _node_ssh(node.name, ips[node.name]), block
        ),
        success_verb="/etc/hosts written",
        failure_verb="/etc/hosts FAILED",
    )


def _parallel_cluster_op(
    nodes: list,
    submit: Any,
    success_verb: str,
    failure_verb: str,
) -> list[str]:
    """Fan out ``submit(node)`` across a thread pool and collect results.

    Each submitted future must return a ``(name, rc, output)`` tuple.
    Prints per-node progress and returns the list of failed node names
    so the caller can decide whether to die() or continue.
    """
    failed: list[str] = []
    with ThreadPoolExecutor(max_workers=len(nodes)) as executor:
        futures = {executor.submit(submit, node): node for node in nodes}
        for future in as_completed(futures):
            node = futures[future]
            try:
                name, rc, output = future.result()
            except Exception as e:
                # _deploy_one_node can raise past its own except
                # RuntimeError -- VMInfo.load raises VMNotFound, which
                # is not a RuntimeError -- and an unguarded result()
                # aborted the whole fan-out with a Python traceback:
                # no per-node report, no "deploy failed for: ...",
                # update_deploy never recorded, local.sh never
                # distributed.  cmd_cluster_create already wraps its
                # result() for exactly this reason.
                name = getattr(node, "name", str(node))
                print(f"\n--- {name}: {failure_verb} ---\n{e}")
                failed.append(name)
                continue
            if rc != 0:
                print(f"\n--- {name}: {failure_verb} (rc={rc}) ---\n{output}")
                failed.append(name)
            else:
                print(f"  {name}: {success_verb}")
    return failed


_NFS_EXPORT_SCRIPT = """\
command -v exportfs >/dev/null || {
    echo "exportfs is missing. Rebuild the server image with NFS support." >&2
    exit 1
}
install -d -m 1777 "$1"
[ -L "$3" ] || { rmdir "$3" 2>/dev/null || :; ln -sT "$1" "$3"; }
mkdir -p /etc/exports.d
printf '%s\\n' "$2" > /etc/exports.d/ltvm-shared.exports
systemctl enable --now nfs-server.service
exportfs -ra
"""

_NFS_MOUNT_SCRIPT = """\
source=$1
target=$2
entry="$source $target nfs nofail,_netdev 0 0"
command -v mount.nfs >/dev/null || {
    echo "mount.nfs is missing. Rebuild the client image with NFS support." >&2
    exit 1
}
exec 9>>/etc/fstab
flock 9
configured=false
if grep -Fxq -- "$entry" /etc/fstab; then
    configured=true
elif findmnt --fstab --mountpoint "$target" >/dev/null; then
    echo "$target already has a different /etc/fstab entry" >&2
    exit 1
fi

if findmnt -M "$target" >/dev/null &&
    ! timeout 20s stat -t "$target" >/dev/null 2>&1; then
    # The server was given a new root disk (`ltvm vm reimage`).
    umount -f -l "$target"
fi
if findmnt -M "$target" >/dev/null; then
    if ! findmnt -M "$target" -S "$source" -t nfs,nfs4 -O rw >/dev/null; then
        echo "$target is already mounted and is not a writable $source" >&2
        exit 1
    fi
else
    mkdir -p "$target"
    timeout 30s mount -t nfs "$source" "$target"
fi

if ! "$configured"; then
    [ -z "$(tail -c 1 /etc/fstab)" ] || echo >&9
    printf '%s\\n' "$entry" >&9
    systemctl daemon-reload
fi
"""


def _setup_shared_nfs(cluster: ClusterInfo, node_ips: dict[str, str]) -> bool:
    """Make the test share available on all nodes, or warn and omit it.

    The node the suites start on serves it: recovery-*-scale powers the
    servers off, and parallel-scale-nfsv3 stops the MDS's NFS server."""
    if len(cluster.client_nodes()) < 2:
        return False
    server = cluster.local_node()
    others = [n for n in cluster.get_nodes() if n.name != server.name]
    export_line = " ".join(
        [SHARED_EXPORT]
        + [
            f"{n.addr or node_ips[n.name]}(rw,sync,no_root_squash,no_subtree_check)"
            for n in others
        ]
    )

    def run_on(n: ClusterNode, script: str, *args: str) -> tuple[str, int, str]:
        cmd = shlex.join(["bash", "-ec", script, "ltvm-shared-nfs", *args])
        try:
            result = run_ssh(
                _node_ssh(n.name, node_ips[n.name]), cmd, timeout=60
            )
        except (OSError, subprocess.SubprocessError) as e:
            return n.name, 1, str(e)
        return (
            n.name,
            result.returncode,
            ((result.stdout or "") + (result.stderr or "")).strip(),
        )

    _, rc, output = run_on(
        server, _NFS_EXPORT_SCRIPT, SHARED_EXPORT, export_line, SHARED_MOUNT
    )
    if rc:
        print(
            f"Warning: {server.name}: NFS export of {SHARED_EXPORT} failed "
            f"(rc={rc}). Leaving SHARED_DIRECTORY unset.\n{output}",
            file=sys.stderr,
        )
        return False

    failed = _parallel_cluster_op(
        others,
        lambda n: run_on(
            n, _NFS_MOUNT_SCRIPT, f"{server.name}:{SHARED_EXPORT}", SHARED_MOUNT
        ),
        success_verb=f"NFS mounted at {SHARED_MOUNT}",
        failure_verb=f"NFS mount at {SHARED_MOUNT} FAILED",
    )
    if failed:
        print(
            f"Warning: NFS setup failed on {', '.join(sorted(failed))}. "
            "Leaving SHARED_DIRECTORY unset.",
            file=sys.stderr,
        )
    return not failed


def _validate_lustre_source(path: Path) -> None:
    """Die with a clear message if path is not a Lustre source tree.

    Only checks that the directory looks like a Lustre tree.
    Cluster deploy runs `ltvm build lustre` itself, so a freshly
    cloned tree (no .ko files yet) is valid input.
    """
    if not path.is_dir():
        die(f"--build:'{path}' is not a directory")

    missing = [
        name
        for name in ("configure.ac", "lustre", "lnet")
        if not (path / name).exists()
    ]
    if missing:
        die(
            f"--build:'{path}' does not look like a Lustre "
            f"source tree (missing: {', '.join(missing)})"
        )


def _refresh_fresh_staging(staging: Path, src: Path) -> None:
    """Bring a staging the build is skipped for in line with the tree's
    scripts and test files, as single-node deploy does."""
    from .cli.deploy import _refresh_staged_sources
    from .lustre_build import staging_lock
    from .staging_sources import needs_refresh

    with staging_lock(staging, exclusive=False):
        try:
            copies = needs_refresh(staging, src)
        except OSError:
            copies = True
    if not copies:
        return
    with staging_lock(staging, exclusive=True):
        err = _refresh_staged_sources(
            staging, src, userspace_only=False, quiet=False
        )
    if err is not None:
        die(err)


def _cluster_staging_fresh(
    staging: Path,
    src: Path,
    *,
    target: str,
    kernel_name: str,
    arch: str,
    variant: str,
    want_zfs: bool,
    zfs_version: str | None,
    zfs_source: str | None,
    configure: str | None,
    want_dkms: bool = False,
) -> bool:
    """Can cluster deploy ship this staging without a build?

    The same test as deploy-lustre's.  Without it every cluster deploy
    rebuilt, and one without ZFS reconfigured a shared tree that a ZFS
    deploy had just built, so the next ZFS deploy rebuilt in turn.
    """
    if configure or not (staging / ".ltvm-staging-stamp").is_file():
        return False
    from .cli.deploy import staging_is_fresh
    from .target_config import TargetConfig

    if zfs_source:
        from .zfs_build import ZfsBuildError, source_label

        try:
            zfs_version = source_label(Path(zfs_source))
        except ZfsBuildError:
            return False
    tc = TargetConfig(target, arch=arch, variant=variant)
    return staging_is_fresh(
        staging,
        src,
        tc=tc,
        target=target,
        kernel=tc.resolve_kernel(kernel_name),
        want_zfs=want_zfs,
        zfs_version=zfs_version,
        quiet=False,
        want_dkms=want_dkms,
    )


def _staged_zfs(
    build: str,
    target: str,
    kernel_name: str | None,
    arch: str,
    variant: str,
    zfs_version_arg: str | None,
) -> Path:
    """Return the ZFS staging dir the Lustre build for this kernel used."""
    from .lustre_build import read_staging_meta
    from .lustre_build import staging_path as _staging_path
    from .target_config import TargetConfig
    from .zfs_build import ZfsBuildError, find_zfs_staging, rebuild_flag

    tc = TargetConfig(target, arch=arch, variant=variant)
    meta = read_staging_meta(
        _staging_path(
            build,
            target,
            arch=arch,
            kernel=kernel_name or tc.default_kernel,
            variant=variant,
        )
    )
    staged_zfs = meta.get("zfs_version") if isinstance(meta, dict) else None
    if not staged_zfs:
        die(
            "ZFS was requested but the Lustre build produced no ZFS "
            "record -- rerun with --force to reconfigure"
        )
    try:
        zfs_staging = find_zfs_staging(
            tc,
            kernel_name,
            staged_zfs,
            recorded=meta.get("zfs_dir") if isinstance(meta, dict) else None,
        )
    except ZfsBuildError as e:
        die(
            f"{e}\n  Rebuild Lustre with it: ltvm build lustre {target} "
            f"--lustre-tree {build} --kernel {kernel_name} "
            f"{rebuild_flag(staged_zfs)} --force"
        )
    print(f"    ZFS: {staged_zfs} ({target})")
    from .cli.deploy import dkms_note

    if note := dkms_note(meta):
        print(f"  {note}")
    return zfs_staging


def _node_vm_family(cluster: ClusterInfo, name: str) -> tuple[VMInfo, str]:
    """A node's VM record and the OS family of its target."""
    try:
        vm = VMInfo.load(name)
    except VMNotFound as e:
        die(f"cluster {cluster.name!r}: cannot load node: {e}")
    if not vm.os_id:
        return vm, "rhel"
    from .target_config import TargetConfig

    # Not DEFAULT_TARGET on a bad target: that deployed rocky9 modules
    # onto whatever the cluster ran.
    try:
        return vm, TargetConfig(vm.os_id, arch=vm.arch or None).os_family
    except ValueError as e:
        die(f"cluster {cluster.name!r}: target {vm.os_id!r}: {e}")


# Run on each node by --image-lustre: the Lustre its image holds, or
# why it cannot run its roles from it.  argv: libdir, server (0 or 1),
# the deploy record.
_IMAGE_LUSTRE_PROBE = r"""
libdir=$1 server=$2 deployed=$3
if [ -e "$deployed" ]; then echo "a deploy installed Lustre over it"; exit 3; fi
v=$(modinfo -F version lustre 2>/dev/null)
if [ -z "$v" ]; then echo "no lustre.ko in its image"; exit 2; fi
missing=
[ -f "$libdir/tests/test-framework.sh" ] || missing="$missing $libdir/tests"
if [ "$server" = 1 ]; then
	for m in mgs mdt ofd osd_ldiskfs; do
		modinfo -F filename "$m" >/dev/null 2>&1 || missing="$missing $m.ko"
	done
fi
if [ -n "$missing" ]; then echo "its image lacks$missing"; exit 2; fi
echo "$v"
"""


def image_lustre_versions(
    cluster: ClusterInfo,
    nodes: list[ClusterNode],
    node_ips: dict[str, str],
    node_families: dict[str, str],
) -> dict[str, str]:
    """The Lustre version each node's image holds; dies naming every
    node that cannot run its roles from its image."""
    from .deploy import DEPLOYED_FILES

    def probe(n: ClusterNode) -> tuple[str, int, str]:
        cmd = shlex.join(
            [
                "bash",
                "-c",
                _IMAGE_LUSTRE_PROBE,
                "ltvm-image-lustre",
                lustre_libdir(node_families[n.name]),
                "1" if n.is_server else "0",
                DEPLOYED_FILES,
            ]
        )
        try:
            r = run_ssh(node_ips[n.name], cmd, timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            return n.name, 1, str(e)
        out = (r.stdout or "").strip().splitlines()
        return (
            n.name,
            r.returncode,
            out[-1] if out else (r.stderr or "").strip(),
        )

    with ThreadPoolExecutor(max_workers=max(1, len(nodes))) as ex:
        results = list(ex.map(probe, nodes))
    bad = [f"  {name}: {msg}" for name, rc, msg in results if rc]
    if bad:
        die(
            f"cluster {cluster.name!r} cannot run on its images' Lustre:\n"
            + "\n".join(bad)
            + "\n  a node whose image has no Lustre needs `ltvm target fetch "
            "<target>`; one deployed to needs recreating, or `ltvm cluster "
            "deploy --build <tree>`"
        )
    return {name: msg for name, _, msg in results}


@contextlib.contextmanager
def _nodes_in_hand(names: list[str]) -> Iterator[None]:
    """Hold the deploy lock of every node in *names*; die naming a busy
    one."""
    try:
        with vm_claim.deploy_locks(names):
            yield
    except vm_claim.DeployInProgress as e:
        die(str(e))


def _deploy_ip_family(args: argparse.Namespace, cluster: ClusterInfo) -> str:
    """The address family of the NIDs: --ip-family's, else the one the
    cluster's last deploy used."""
    ip_family = getattr(args, "ip_family", None) or cluster.ip_family or "ipv4"
    if ip_family == "ipv6" and any(n.nics for n in cluster.get_nodes()):
        die(
            "--ip-family ipv6 is not supported on a cluster with @NET "
            "lists: their nets share one IPv6 subnet (docs/LNET_ROUTING.md)"
        )
    return ip_family


def _deploy_image_lustre(args: argparse.Namespace) -> None:
    """`cluster deploy --image-lustre`: configure the cluster to run the
    Lustre its images were built with, building and installing nothing."""
    given = [
        opt
        for opt, dest in (
            ("--build", "lustre_source"),
            ("--userspace-only", "userspace_only"),
            ("--server-only", "server_only"),
            ("--client-only", "client_only"),
            ("--zfs", "zfs"),
            ("--zfs-version", "zfs_version"),
            ("--zfs-source", "zfs_source"),
            ("--dkms", "dkms"),
            ("--e2fsprogs", "e2fsprogs"),
            ("--configure", "configure"),
            ("--force-compat", "force_compat"),
        )
        if getattr(args, dest, None)
    ]
    if given:
        die(f"--image-lustre builds and installs nothing; drop {given[0]}")
    if getattr(args, "fstype", None) == "zfs":
        die("--image-lustre runs on ldiskfs: the published images have no ZFS")
    if getattr(args, "zfs_arc_max", None) is not None:
        die(
            "--image-lustre runs on ldiskfs: the published images have no "
            "ZFS; drop --zfs-arc-max"
        )
    cluster = ClusterInfo.load(args.name)
    nodes = cluster.get_nodes()
    names = [n.name for n in nodes]
    vm_claim.require_all(names, "deploy to")
    try:
        for name in names:
            vm_claim.auto_claim(name)
    except vm_claim.ClaimHeld as e:
        die(str(e))
    try:
        vm_claim.require_no_deploy(sorted(names))
    except vm_claim.DeployInProgress as e:
        die(str(e))
    ip_family = _deploy_ip_family(args, cluster)
    lnet = probe_mgs_lnet(cluster, ip_family)
    node_families: dict[str, str] = {}
    node_ips: dict[str, str] = {}
    for n in nodes:
        vm, node_families[n.name] = _node_vm_family(cluster, n.name)
        node_ips[n.name] = vm.ssh_host
    os_family = _cluster_os_family(node_families)

    print(
        f"=== Configuring cluster '{cluster.name}' to run its images' "
        f"Lustre (nothing built or installed) ===",
        flush=True,
    )
    versions = image_lustre_versions(cluster, nodes, node_ips, node_families)
    for n in nodes:
        print(f"    {n.name:<20} {versions[n.name]}  ({'+'.join(n.roles)})")

    ost_count_arg = getattr(args, "ost_count", None)
    if ost_count_arg is not None and ost_count_arg < 0:
        die("--ost-count must be 0 or more")
    ost_count = cluster.ost_count if ost_count_arg is None else ost_count_arg
    recorded_placement = cluster.mdt_placement
    placement_arg = getattr(args, "mdt_placement", None)
    if placement_arg is not None:
        cluster.mdt_placement = (
            "" if placement_arg == MDT_PLACEMENTS[0] else placement_arg
        )
    with _nodes_in_hand(names):
        _configure_cluster(
            cluster,
            nodes,
            node_families,
            os_family,
            fstype="ldiskfs",
            lnet=lnet,
            ip_family=ip_family,
            ost_count=ost_count,
            ost_count_arg=ost_count_arg,
            recorded_placement=recorded_placement,
            prune=True,
            mount=args.mount,
            mount_timeout=getattr(args, "mount_timeout", None),
        )
    print(
        f"\n=== Cluster '{cluster.name}' runs its images' Lustre "
        f"({', '.join(sorted(set(versions.values())))}) ==="
    )


@dataclass(frozen=True)
class _DeployScope:
    """The nodes a cluster deploy builds for and deploys to."""

    nodes: list[ClusterNode]
    server_only: bool
    client_only: bool

    @property
    def names(self) -> list[str]:
        return sorted({n.name for n in self.nodes})

    @property
    def to_servers(self) -> bool:
        return any(n.is_server for n in self.nodes)


def _deploy_scope(
    args: argparse.Namespace, cluster: ClusterInfo, nodes: list[ClusterNode]
) -> _DeployScope:
    """Choose the nodes for --server-only, --client-only or --node, else
    all of them."""
    # The nodes built for and deployed to.  The rest of the cluster keeps
    # the Lustre it has, which is how one cluster runs two trees (2.15
    # servers under a master client): every node still gets the cluster's
    # local.sh, /etc/hosts and pdsh.
    server_only = bool(getattr(args, "server_only", False))
    client_only = bool(getattr(args, "client_only", False))
    chosen = list(getattr(args, "only_nodes", None) or [])
    if server_only + client_only + bool(chosen) > 1:
        die("--server-only, --client-only and --node exclude each other")
    deploy_nodes = nodes
    if server_only:
        deploy_nodes = [n for n in nodes if n.is_server]
    elif client_only:
        # A node that is also a server would lose its server build.
        deploy_nodes = [n for n in nodes if n.is_client and not n.is_server]
    elif chosen:
        if unknown := sorted(set(chosen) - {n.name for n in nodes}):
            die(f"cluster {cluster.name!r} has no node {', '.join(unknown)}")
        deploy_nodes = [n for n in nodes if n.name in chosen]
    if not deploy_nodes:
        die(
            f"cluster {cluster.name!r} has no "
            f"{'server' if server_only else 'client-only'} nodes to deploy to"
        )
    return _DeployScope(deploy_nodes, server_only, client_only)


@dataclass(frozen=True)
class _BuildGroup:
    """Nodes that run the same Lustre build, and what it is built for."""

    target: str
    kernel: str | None
    arch: str
    variant: str
    nodes: list[str]

    def staging(self, src: Path) -> Path | None:
        """Where a build of *src* for these nodes goes, or None when they
        have no kernel to build it for."""
        from .lustre_build import staging_path

        if not self.kernel:
            return None
        return staging_path(
            src,
            self.target,
            arch=self.arch,
            kernel=self.kernel,
            variant=self.variant,
        )


def _build_groups(
    cluster: ClusterInfo, nodes: list[ClusterNode], deploying: list[str]
) -> tuple[list[_BuildGroup], dict[str, str]]:
    """The builds that the *deploying* nodes need, and the OS family of
    every node."""
    # Group the nodes by what their Lustre build depends on, from each
    # VM's own metadata: a cluster may mix targets (e.g. 4 KiB-page
    # servers with a 16 KiB-page client), and build-lustre needs the
    # kernel tree and arch the VM actually runs -- not just the target's
    # defaults.
    groups: dict[tuple[str, str | None, str, str], list[str]] = {}
    node_families: dict[str, str] = {}
    for n in nodes:
        vm, node_families[n.name] = _node_vm_family(cluster, n.name)
        target = vm.os_id or DEFAULT_TARGET
        # vm.kernel points at .../kernels/<name>/vmlinuz; extract <name>
        kernel_name = Path(vm.kernel).parent.name if vm.kernel else None
        key = (target, kernel_name, vm.arch or "x86_64", vm.variant)
        if n.name in deploying:
            groups.setdefault(key, []).append(n.name)
    builds = [_BuildGroup(*key, names) for key, names in groups.items()]
    return builds, node_families


def _print_deploy_header(
    cluster: ClusterInfo,
    nodes: list[ClusterNode],
    scope: _DeployScope,
    build: str,
) -> None:
    print(f"=== Deploying to cluster '{cluster.name}' ===")
    print(f"    Build: {build}")
    if len(scope.nodes) < len(nodes):
        kept = [n.name for n in nodes if n.name not in scope.names]
        which = (
            "Servers"
            if scope.server_only
            else "Clients"
            if scope.client_only
            else "Nodes"
        )
        print(
            f"    {which} only: {', '.join(scope.names)}; leaving "
            f"{', '.join(kept)} as they are"
        )


@dataclass(frozen=True)
class _DeployOptions:
    """A cluster deploy's options, checked against its nodes.

    *fstypes* gives the backend of each kind of target whose backend is
    not *fstype*.  *on_zfs* is whether any target's is ZFS, *want_zfs*
    whether the deploy ships ZFS with its Lustre.
    """

    userspace_only: bool
    fstype: str
    fstypes: dict[str, str]
    on_zfs: bool
    want_zfs: bool
    zfs_version: str | None
    zfs_source: str | None
    zfs_arc_max: str | None
    dkms: bool
    e2fsprogs: str | None
    ost_count: int
    ost_count_arg: int | None


def _deploy_options(
    args: argparse.Namespace,
    cluster: ClusterInfo,
    scope: _DeployScope,
    os_family: str,
) -> _DeployOptions:
    """Check the deploy's options, with what the cluster's record keeps
    for those not given."""
    # --zfs-version implies --zfs; --fstype zfs implies both, since
    # the cluster cannot mount a ZFS target without ZFS on its nodes.
    # And --zfs on a deploy means "run on ZFS" unless --fstype says
    # otherwise -- same rule as single-node deploy-lustre.
    # Without --fstype or --zfs the cluster stays on the backend its
    # last deploy ran it on.
    fstype = getattr(args, "fstype", None)
    zfs_version_arg = getattr(args, "zfs_version", None)
    zfs_source = getattr(args, "zfs_source", None)
    if zfs_source and zfs_version_arg:
        die("pass --zfs-version or --zfs-source, not both")
    zfs_arc_max = getattr(args, "zfs_arc_max", None)
    if zfs_arc_max is not None:
        from ltvm_pkg.deploy import parse_zfs_arc_max

        try:
            zfs_arc_max = parse_zfs_arc_max(zfs_arc_max)
        except ValueError as e:
            die(f"--zfs-arc-max: {e}")
    if zfs_source:
        zfs_source = str(Path(zfs_source).expanduser().resolve())
    e2fsprogs = getattr(args, "e2fsprogs", None)
    if e2fsprogs:
        from ltvm_pkg.e2fsprogs import E2fsprogsError
        from ltvm_pkg.e2fsprogs import check as check_e2fsprogs

        try:
            e2fsprogs = check_e2fsprogs(e2fsprogs)
        except E2fsprogsError as e:
            die(str(e))
    dkms = bool(getattr(args, "dkms", False))
    ship_zfs = (
        bool(getattr(args, "zfs", False))
        or dkms
        or bool(zfs_version_arg)
        or bool(zfs_source)
    )
    userspace_only = bool(getattr(args, "userspace_only", False))
    if ship_zfs and userspace_only:
        die(
            "--zfs and --userspace-only are incompatible: a "
            "userspace-only deploy ships no kernel modules (--fstype zfs "
            "alone keeps a cluster that already has ZFS on it)"
        )
    if ship_zfs and not scope.to_servers:
        die(
            "--zfs ships ZFS for the servers' targets, and "
            f"{'--client-only' if scope.client_only else '--node'} deploys "
            "to no server"
        )
    if ship_zfs and fstype is None:
        fstype = "zfs"
    fstype, fstypes = _backends(args, cluster, fstype, os_family)
    on_zfs = "zfs" in (fstype, *fstypes.values())
    # A pure client never mounts a ZFS target.
    want_zfs = ship_zfs or (on_zfs and not userspace_only and scope.to_servers)
    ost_count_arg = getattr(args, "ost_count", None)
    if (fstypes.get("ost", fstype) != "ldiskfs" or ost_count_arg) and any(
        VMInfo.load(oss.name).ost_pi for oss in cluster.oss_nodes()
    ):
        die("--ost-pi requires ldiskfs and the cluster's configured OSTs")
    if ost_count_arg is not None and ost_count_arg < 0:
        die("--ost-count must be 0 or more")
    ost_count = cluster.ost_count if ost_count_arg is None else ost_count_arg
    return _DeployOptions(
        userspace_only=userspace_only,
        fstype=fstype,
        fstypes=fstypes,
        on_zfs=on_zfs,
        want_zfs=want_zfs,
        zfs_version=zfs_version_arg,
        zfs_source=zfs_source,
        zfs_arc_max=zfs_arc_max,
        dkms=dkms,
        e2fsprogs=e2fsprogs,
        ost_count=ost_count,
        ost_count_arg=ost_count_arg,
    )


def _refresh_userspace(
    cluster: ClusterInfo, group: _BuildGroup, which: str, src: Path
) -> None:
    """Bring a group's staging in line with the tree's scripts, for a
    deploy that builds nothing."""
    from .lustre_build import staging_lock

    # As single-node deploy --userspace-only: no build, the staging
    # as it stands plus any edited scripts copied into it.
    staging = group.staging(src)
    if staging is None:
        die(f"cluster {cluster.name!r}: {group.nodes[0]} has no kernel")
    if not staging.is_dir():
        die(
            f"No staging for {group.target}{which} -- run: ltvm build "
            f"lustre {group.target} --lustre-tree {src} --kernel "
            f"{group.kernel}"
        )
    from .cli.deploy import _refresh_staged_sources

    with staging_lock(staging, exclusive=True):
        err = _refresh_staged_sources(
            staging, src, userspace_only=True, quiet=False
        )
    if err is not None:
        die(err)


def _build_if_stale(
    args: argparse.Namespace,
    group: _BuildGroup,
    which: str,
    src: Path,
    opts: _DeployOptions,
) -> None:
    """Build the tree for a group's nodes, unless their staging will do.

    *which* names them in messages, when they are not all of the nodes.
    """
    from .lustre_build import build_turn
    from .lustre_version import version_warning

    # The staging another deploy built since needs no build of its own.
    built = group.staging(src)
    with build_turn(built) if built is not None else contextlib.nullcontext():
        if (
            built is not None
            and group.kernel
            and _cluster_staging_fresh(
                built,
                src,
                target=group.target,
                kernel_name=group.kernel,
                arch=group.arch,
                variant=group.variant,
                want_zfs=opts.want_zfs,
                zfs_version=opts.zfs_version,
                zfs_source=opts.zfs_source,
                configure=getattr(args, "configure", None),
                want_dkms=opts.dkms,
            )
        ):
            print(
                f"--- Staging up to date{which}, skipping build",
                flush=True,
            )
            if warning := version_warning(src):
                print(warning, flush=True)
            _refresh_fresh_staging(built, src)
            return
        build_cmd = _lustre_build_cmd(args, group, src, opts)
        # Flush first: with stdout not a terminal, this and the deploy
        # header above would otherwise land after the build's own output.
        print(
            f"--- Building Lustre against {group.target} kernel tree{which}...",
            flush=True,
        )
        rb = subprocess.run(build_cmd)
        if rb.returncode != 0:
            die(f"Lustre build failed (rc={rb.returncode})")


def _lustre_build_cmd(
    args: argparse.Namespace,
    group: _BuildGroup,
    src: Path,
    opts: _DeployOptions,
) -> list[str]:
    """The `ltvm build lustre` that makes what a group's nodes are sent."""
    build_cmd = [
        *_ltvm(),
        "build",
        "lustre",
        group.target,
        "--lustre-tree",
        str(src),
    ]
    if group.kernel:
        build_cmd += ["--kernel", group.kernel]
    # Forward --arch unconditionally.  Comparing against the literal
    # "x86_64" is wrong for a target whose default arch is something
    # else -- see the matching cmd_deploy comment.
    build_cmd += ["--arch", group.arch]
    # Each node deploys from its variant's staging dir, which a base
    # build does not write.
    if group.variant != "base":
        build_cmd += ["--variant", group.variant]
    if getattr(args, "force_compat", False):
        build_cmd += ["--force-compat"]
    # Without this a tree last built with `build lustre --configure`
    # is reconfigured with the defaults by every deploy.
    configure = getattr(args, "configure", None)
    if configure:
        build_cmd += [f"--configure={configure}"]
    if opts.want_zfs:
        build_cmd += ["--zfs"]
        if zfs_source := opts.zfs_source:
            build_cmd += ["--zfs-source", zfs_source]
        elif opts.zfs_version:
            build_cmd += ["--zfs-version", opts.zfs_version]
    if opts.dkms:
        build_cmd += ["--dkms"]
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        build_cmd = ["sudo", "-u", sudo_user] + build_cmd
    return build_cmd


def _prepare_stagings(
    args: argparse.Namespace,
    cluster: ClusterInfo,
    groups: list[_BuildGroup],
    src: Path,
    opts: _DeployOptions,
) -> None:
    """Make each group's staging what the deploy is to ship."""
    from .lustre_version import version_warning

    if opts.userspace_only:
        print("--- Userspace-only deploy (skipping build and kernel modules)")
        if warning := version_warning(src):
            print(warning, flush=True)
    # Build Lustre from source before deploying, once per distinct
    # target+kernel+arch+variant: nodes sharing one rsync from the same
    # staging dir.
    for group in groups:
        which = f" for {', '.join(group.nodes)}" if len(groups) > 1 else ""
        if opts.userspace_only:
            _refresh_userspace(cluster, group, which, src)
        else:
            _build_if_stale(args, group, which, src, opts)


def _group_shipment(
    args: argparse.Namespace,
    group: _BuildGroup,
    src: Path,
    opts: _DeployOptions,
    held: contextlib.ExitStack[bool | None],
) -> tuple[Path | None, str]:
    """The ZFS that a group's nodes are sent with their Lustre, if any, and
    the setup_source that says what they were sent.  The locks that keep
    it as it is go into ``held``."""
    from . import artifact_lock
    from .lustre_build import read_staging_meta, staging_lock
    from .setup_source import deployed_id, deployment
    from .target_config import ARTIFACTS_DIR

    if opts.want_zfs:
        held.enter_context(
            artifact_lock.using(ARTIFACTS_DIR / group.target / group.arch)
        )
    staging = group.staging(src)
    if staging is not None:
        held.enter_context(staging_lock(staging, exclusive=False))
    # Which ZFS to ship is the staged build's decision (osd_zfs.ko
    # is linked against one specific build), so resolve it once
    # per build rather than per node.
    zfs_staging: Path | None = None
    if opts.want_zfs:
        zfs_staging = _staged_zfs(
            str(src),
            group.target,
            group.kernel,
            group.arch,
            group.variant,
            opts.zfs_version,
        )
    if staging is None:
        return zfs_staging, ""
    meta = read_staging_meta(staging)
    record = deployment(
        src,
        meta,
        stage_id=deployed_id(staging),
        zfs_id=deployed_id(zfs_staging) if zfs_staging else "",
        userspace=opts.userspace_only,
        configure=getattr(args, "configure", None),
        unsupported=bool(
            opts.e2fsprogs or opts.zfs_source or opts.zfs_arc_max is not None
        ),
    )
    return zfs_staging, record


def _write_fork_stamp(stamp: str, groups: list[_BuildGroup], src: Path) -> None:
    """Tell the fork template's builder which staging its nodes were sent."""
    from .vm_fork import staging_id

    for group in groups:
        staging = group.staging(src)
        if staging is None:
            continue
        Path(stamp).write_text(json.dumps([str(staging), staging_id(staging)]))


def _ship_lustre(
    args: argparse.Namespace,
    scope: _DeployScope,
    groups: list[_BuildGroup],
    node_families: dict[str, str],
    src: Path,
    opts: _DeployOptions,
) -> dict[str, str]:
    """Send every node its group's staging, all at once, and return each
    node's setup_source."""
    setup_sources: dict[str, str] = {}
    zfs_by_node: dict[str, Path | None] = {}
    # Shared from here to the end of the streams: they may run beside
    # another deploy's, but no other build or refresh may rewrite these
    # stagings under them.  No kernel means that group's nodes fail anyway.
    with contextlib.ExitStack() as stream_locks:
        for group in groups:
            zfs_staging, record = _group_shipment(
                args, group, src, opts, stream_locks
            )
            setup_sources.update(dict.fromkeys(group.nodes, record))
            zfs_by_node.update(dict.fromkeys(group.nodes, zfs_staging))

        print(f"    Deploying to {len(scope.nodes)} nodes in parallel...")

        # Deploy to the nodes in parallel -- same as single-node deploy,
        # just run concurrently.
        failed = _parallel_cluster_op(
            scope.nodes,
            lambda node: _deploy_one_node(
                node.name,
                str(src),
                node_families[node.name],
                zfs_by_node.get(node.name),
                userspace_only=opts.userspace_only,
                need_zfs=(
                    opts.userspace_only and opts.on_zfs and node.is_server
                ),
                zfs_arc_max=opts.zfs_arc_max,
                e2fsprogs=opts.e2fsprogs,
            ),
            success_verb="deployed",
            failure_verb="FAILED",
        )
        if not failed and (stamp := os.environ.get("LTVM_FORK_DEPLOY_STAMP")):
            _write_fork_stamp(stamp, groups, src)

    if failed:
        die(f"deploy failed for: {', '.join(failed)}")
    return setup_sources


def _record_deploys(
    nodes: list[ClusterNode], build: str, setup_sources: dict[str, str]
) -> None:
    """Note on each node's VM what was deployed to it, and when."""
    # Record successful deploys on each VMInfo so `ltvm list` shows
    # last_deploy/build_path/kver -- single-node cmd_deploy does this
    # at the end of its flow; cluster deploy was missing it.
    import time as _time

    _now = int(_time.time())
    unrecorded: list[str] = []
    for node in nodes:
        try:
            vm = VMInfo.load(node.name)
            vm.update_deploy(_now, build, vm.kver, setup_sources[node.name])
        except VMNotFound:
            pass
        except PermissionError:
            # Same as single-node deploy: cluster deploy is unprivileged
            # and update_deploy never prompts, so a root-owned sockets/
            # without cached sudo costs only the bookkeeping.
            unrecorded.append(node.name)
    if unrecorded:
        print(
            f"  Warning: deploy metadata not recorded for "
            f"{', '.join(unrecorded)} (sockets dir is root-owned and "
            f"sudo needs a password); the deploy itself succeeded.",
            file=sys.stderr,
        )


def cmd_cluster_deploy(args: argparse.Namespace) -> None:
    if getattr(args, "image_lustre", False):
        _deploy_image_lustre(args)
        return
    cluster = ClusterInfo.load(args.name)
    nodes = cluster.get_nodes()
    src = Path(args.lustre_source or ".").expanduser().resolve()
    _validate_lustre_source(src)
    build = str(src)
    vm_claim.require_all([n.name for n in nodes], "deploy to")
    try:
        for n in nodes:
            vm_claim.auto_claim(n.name, build)
    except vm_claim.ClaimHeld as e:
        die(str(e))

    scope = _deploy_scope(args, cluster, nodes)
    # Before the build, not after it: deploy_to_vm would refuse these.
    try:
        vm_claim.require_no_deploy(scope.names)
    except vm_claim.DeployInProgress as e:
        die(str(e))

    # Before the build: a cluster whose MGS cannot name its NID is an
    # error to report now, not after every node is deployed.
    ip_family = _deploy_ip_family(args, cluster)
    lnet = probe_mgs_lnet(cluster, ip_family)

    groups, node_families = _build_groups(cluster, nodes, scope.names)
    os_family = _cluster_os_family(node_families)

    _print_deploy_header(cluster, nodes, scope, build)

    opts = _deploy_options(args, cluster, scope, os_family)
    # Kept by later deploys, as --ip-family and --ost-count are.
    recorded_placement = cluster.mdt_placement
    placement_arg = getattr(args, "mdt_placement", None)
    if placement_arg is not None:
        cluster.mdt_placement = (
            "" if placement_arg == MDT_PLACEMENTS[0] else placement_arg
        )

    _prepare_stagings(args, cluster, groups, src, opts)

    # The deployed nodes stay locked until their cluster block and the
    # cluster record are written: a snapshot between the two would save
    # the new Lustre under the old record.
    with _nodes_in_hand(scope.names):
        setup_sources = _ship_lustre(
            args, scope, groups, node_families, src, opts
        )
        _record_deploys(scope.nodes, build, setup_sources)
        _configure_cluster(
            cluster,
            nodes,
            node_families,
            os_family,
            fstype=opts.fstype,
            fstypes=opts.fstypes,
            lnet=lnet,
            ip_family=ip_family,
            ost_count=opts.ost_count,
            ost_count_arg=opts.ost_count_arg,
            recorded_placement=recorded_placement,
            prune=not opts.userspace_only,
            server_only=scope.server_only,
            mount=args.mount,
            mount_timeout=getattr(args, "mount_timeout", None),
            restart_routers=frozenset(
                n.name
                for n in scope.nodes
                if n.is_router and not opts.userspace_only
            ),
        )

    print(f"\n=== Cluster '{cluster.name}' deployed ===")


def _configure_cluster(
    cluster: ClusterInfo,
    nodes: list[ClusterNode],
    node_families: dict[str, str],
    os_family: str,
    *,
    fstype: str,
    lnet: ClusterLnet,
    ip_family: str,
    ost_count: int,
    ost_count_arg: int | None,
    recorded_placement: str,
    prune: bool,
    server_only: bool = False,
    mount: bool = False,
    mount_timeout: int | None = None,
    fstypes: dict[str, str] | None = None,
    restart_routers: frozenset[str] = frozenset(),
) -> None:
    """The half of a deploy that makes the nodes one cluster, whatever
    Lustre they hold: file OSTs, /etc/hosts, pdsh, the guest helpers,
    the Lustre directory links, every node's cluster block and its LNet
    routes, then the record and, with ``mount``, the mount.

    *restart_routers* names the routers that got new kernel modules."""
    # After each node's own disk block, so the cluster topology wins.
    from . import nvme_pi

    fstypes = fstypes or {}
    disk_sizes = {}
    ost_pi = {}
    for node in nodes:
        try:
            vm = VMInfo.load(node.name)
        except VMNotFound:
            continue
        disk_sizes[node.name] = vm.disk_size
        if node.is_oss and vm.ost_pi:
            ost_pi[node.name] = vm.ost_pi
            try:
                nvme_pi.require_devices(vm.ssh_host, node.name, vm.ost_disks)
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                die(str(e))
    if ost_pi and (fstypes.get("ost", fstype) != "ldiskfs" or ost_count):
        die("--ost-pi requires ldiskfs and the cluster's configured OSTs")
    ssh_opts = SSH_OPTS
    try:
        node_ips = {node.name: VMInfo.load(node.name).ip for node in nodes}
    except VMNotFound as e:
        die(f"cluster node missing: {e}")
    ssh_hosts = {name: _node_ssh(name, ip) for name, ip in node_ips.items()}
    # Also when going back to 0, to remove the files.
    ost_files = None
    if ost_count or ost_count_arg is not None:
        ost_files = plan_ost_files(
            cluster,
            ost_count,
            ssh_hosts,
            disk_sizes,
            prune=prune,
        )
    # Again on every deploy: a cluster made before create wrote it, or a
    # node whose write failed then, gets it here.
    failed_hosts = _distribute_cluster_hosts(cluster.name, nodes, node_ips)
    if failed_hosts:
        die(f"/etc/hosts update failed for: {', '.join(failed_hosts)}")
    failed_pdsh = _parallel_cluster_op(
        nodes,
        lambda node: _ensure_pdsh(
            node.name, ssh_hosts[node.name], node_families[node.name]
        ),
        success_verb="pdsh ready",
        failure_verb="pdsh install FAILED",
    )
    if failed_pdsh:
        die(
            f"pdsh is missing on {', '.join(failed_pdsh)} and could not be "
            f"installed; the framework runs every remote command through "
            f"it.  Rebuild the image (ltvm build image <target>) and "
            f"recreate the cluster."
        )
    failed_helpers = _parallel_cluster_op(
        nodes,
        lambda node: _install_guest_helpers(node.name, ssh_hosts[node.name]),
        success_verb="helpers installed",
        failure_verb="helper install FAILED",
    )
    if failed_helpers:
        die(f"guest helper install failed for: {', '.join(failed_helpers)}")
    _set_up_power(cluster.name)
    failed_links = _link_lustre_libdirs(nodes, ssh_hosts, node_families)
    if failed_links:
        die(f"Lustre directory links failed for: {', '.join(failed_links)}")
    local_sh = generate_local_sh(
        cluster,
        os_family=os_family,
        fstype=fstype,
        lnet=lnet,
        disk_sizes=disk_sizes,
        ost_count=ost_count,
        ost_files=ost_files,
        shared_nfs=_setup_shared_nfs(cluster, node_ips),
        **({"ost_pi": ost_pi} if ost_pi else {}),
        **({"fstypes": fstypes} if fstypes else {}),
    )
    print("\n--- Distributing cluster config (local.sh)...")
    print(local_sh)
    failed_sh = _parallel_cluster_op(
        nodes,
        lambda node: _write_cluster_local_sh(
            node.name,
            ssh_hosts[node.name],
            local_sh,
            ssh_opts,
            node_families[node.name],
        ),
        success_verb="local.sh written",
        failure_verb="local.sh FAILED",
    )

    if failed_sh:
        die(f"local.sh distribution failed for: {', '.join(failed_sh)}")

    configure_cluster_lnet(
        cluster, ssh_hosts, ip_family, restart_routers=restart_routers
    )

    # Only once every node holds the new local.sh, so the record always
    # describes what the nodes run.
    if (
        cluster.ip_family != ip_family
        or cluster.ost_count != ost_count
        or cluster.fstype != fstype
        or cluster.fstypes != fstypes
        or cluster.mdt_placement != recorded_placement
    ):
        cluster.ip_family = ip_family
        cluster.ost_count = ost_count
        cluster.fstype = fstype
        cluster.fstypes = fstypes
        try:
            cluster.save()
        except OSError as e:
            print(
                f"    warning: cannot record ip_family={ip_family} "
                f"ost_count={ost_count} fstype={fstype} "
                f"mdt_placement={mdt_placement_name(cluster)}: {e}"
            )

    if mount:
        print("=== Mounting Lustre filesystem ===")
        timeout = mount_timeout
        if timeout is None:
            from ltvm_pkg.deploy import llmount_timeout

            targets = sum(n.mdt_disks for n in cluster.mds_nodes()) + (
                ost_count or sum(n.ost_disks for n in cluster.oss_nodes())
            )
            timeout = llmount_timeout(
                targets, zfs="zfs" in (fstype, *fstypes.values())
            )
        _run_llmount(
            cluster,
            os_family,
            server_only=server_only,
            timeout=timeout,
            ost_count=ost_count,
        )
        print(
            "=== Lustre servers mounted ==="
            if server_only
            else "=== Lustre mounted ==="
        )


def _require_cluster_block(cluster: ClusterInfo, os_family: str) -> None:
    """Refuse to mount from a node whose cfg/local.sh does not describe
    the cluster: llmount.sh would format a filesystem on that node alone
    and report success."""
    from .deploy import read_kept_blocks

    node = cluster.local_node()
    try:
        blocks = read_kept_blocks(VMInfo.load(node.name).ssh_host, os_family)
    except subprocess.TimeoutExpired:
        return
    except RuntimeError as e:
        die(f"{node.name} is unreachable: {e}", EXIT_UNREACHABLE)
    if CLUSTER_BLOCK_BEGIN not in blocks:
        die(
            f"{node.name}'s cfg/local.sh has no cluster configuration, so "
            f"llmount.sh would format a single-node filesystem on it.  "
            f"Write it first: ltvm cluster deploy {cluster.name} --build "
            f"<lustre tree> --userspace-only, or --image-lustre to run the "
            f"images' Lustre"
        )


# llmount.sh --server-only, or what that does for a llmount.sh without
# the option (before 2.15.56, so every 2.15.x release), which hands its
# arguments to init_test_env: that prints its usage and exits 0, having
# mounted nothing.  setupall's server_only argument is older.
_SERVER_ONLY_MOUNT = (
    "if grep -q -e --server-only llmount.sh; then "
    "exec bash llmount.sh --server-only; fi; "
    'echo "ltvm: this llmount.sh has no --server-only; mounting the '
    'servers through test-framework.sh"; '
    '. "$LUSTRE/tests/test-framework.sh"; init_test_env; '
    '[ -z "$NOFORMAT" ] && formatall; '
    "setupall server_only"
)

# Lustre mounts on a node: its targets, and its clients (whose device is
# the MGS NID and fsname, nid:/fsname).
_COUNT_MOUNTS = (
    'awk \'$3 == "lustre" || $3 == "lustre_tgt" '
    '{ if (index($1, ":/")) c++; else t++ } '
    "END { print t + 0, c + 0 }' /proc/mounts"
)


def expected_targets(cluster: ClusterInfo, ost_count: int = 0) -> int:
    """How many targets llmount.sh mounts, as the cluster block counts
    them: the MDTs, the OSTs, and an MGT that is not MDT0."""
    mdts = sum(n.mdt_disks for n in cluster.mds_nodes())
    osts = ost_count or sum(n.ost_disks for n in cluster.oss_nodes())
    return mdts + osts + int(cluster.mgs_node().own_mgt)


def _check_mounted(
    cluster: ClusterInfo,
    node: ClusterNode,
    *,
    server_only: bool,
    ost_count: int,
) -> None:
    """Die unless the cluster's targets, and unless ``server_only`` a
    client on ``node``, are mounted.

    llmount.sh's exit status is not enough: one that does not know an
    option may print its usage and exit 0, or ignore it and mount
    something else.
    """
    servers = {
        n.name for n in cluster.get_nodes() if n.is_mgs or n.is_mds or n.is_oss
    }
    targets: dict[str, int] = {}
    clients = 0
    for name in sorted(servers | {node.name}):
        try:
            r = run(
                sshpass_ssh_argv(VMInfo.load(name).ssh_host, _COUNT_MOUNTS),
                capture_output=True,
                timeout=60,
            )
            if r.returncode != 0:
                die(
                    f"cannot read the Lustre mounts on {name} "
                    f"(rc={r.returncode}): "
                    f"{(r.stderr or '').strip() or '(no stderr)'}"
                )
            t, c = (int(x) for x in r.stdout.split())
        except (subprocess.TimeoutExpired, ValueError) as e:
            die(f"cannot read the Lustre mounts on {name}: {e}")
        if name in servers:
            targets[name] = t
        if name == node.name:
            clients = c
    want = expected_targets(cluster, ost_count)
    found = sum(targets.values())
    problems = []
    if found < want:
        per_node = ", ".join(f"{k} {v}" for k, v in sorted(targets.items()))
        problems.append(f"{found} of {want} targets are mounted ({per_node})")
    if not server_only and not clients:
        problems.append(f"no client is mounted on {node.name}")
    if problems:
        die(
            f"the mount exited 0, but {' and '.join(problems)}; the output "
            f"above says why"
        )


class _NodeWatch:
    """Ends a cluster-wide script when a node dies.

    The scripts wait on a node that stopped answering for as long as they
    are let, and ssh does not notice that its own guest rebooted.
    """

    def __init__(self, names: list[str]) -> None:
        self.nodes: list[
            tuple[VMInfo, host_dump.Console | remote_host.ConsoleWatch]
        ] = []
        for name in names:
            vm = VMInfo.load(name)
            if remote_host.host_of(vm):
                self.nodes.append((vm, remote_host.ConsoleWatch(vm)))
                continue
            try:
                size = vm.log_path.stat().st_size
            except OSError:
                size = 0
            self.nodes.append((vm, host_dump.Console(vm.log_path, size)))

    def check(self, script: str) -> None:
        """Die if a node panicked since the watch began, or its QEMU
        exited."""
        for vm, console in self.nodes:
            if console.saw(host_dump.PANIC_MARKER):
                die(
                    f"{vm.name} panicked during {script}\n"
                    f"  `ltvm vm console-log {vm.name}` shows the panic and "
                    f"`ltvm vm crash-collect {vm.name}` collects the vmcore"
                )
            if remote_host.host_of(vm):
                gone = remote_host.node_gone(vm)
            else:
                gone = not is_running(vm)
            if gone:
                die(
                    f"{vm.name}'s QEMU exited during {script}\n"
                    f"  `ltvm vm console-log {vm.name}` shows its last output"
                )

    def run(
        self, argv: list[str], script: str, timeout: int, *, quiet: bool = False
    ) -> int:
        """Run *argv* and return its status; raises TimeoutExpired."""
        out = subprocess.DEVNULL if quiet else None
        deadline = time.monotonic() + timeout
        with subprocess.Popen(argv, stdout=out, stderr=out) as p:
            try:
                while True:
                    left = deadline - time.monotonic()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        p.wait(timeout=max(0, min(1, left)))
                    self.check(script)
                    if p.returncode is not None:
                        return p.returncode
                    if left <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
            except BaseException:
                p.kill()
                raise


def _run_llmount(
    cluster: ClusterInfo,
    os_family: str,
    *,
    cleanup: bool = False,
    server_only: bool = False,
    timeout: int = 300,
    ost_count: int | None = None,
    no_format: bool = False,
) -> None:
    """Run llmount.sh, or with ``cleanup`` llmountcleanup.sh, for the cluster.

    The cluster block in cfg/local.sh names every node, so the one run
    brings the whole cluster up or down, remote module loads included.
    It runs on the first client, the node that block treats as local: run
    anywhere else, llmount.sh also mounts a client there that
    llmountcleanup.sh never unmounts, and lustre_rmmod then fails on it.
    A servers-only mount mounts no client, so it runs on the MGS node
    with the servers' own scripts: the clients may hold another Lustre,
    or none yet.  ``no_format`` mounts the targets as the disks hold them.
    """
    from .cluster_failover import require_no_moved_facets

    require_no_moved_facets(cluster, "unmount" if cleanup else "mount")
    node = cluster.local_node()
    if server_only and not cleanup:
        node = cluster.mgs_node()
    node_vm = VMInfo.load(node.name)
    lustre_dir = lustre_libdir(os_family)
    script = "llmountcleanup.sh" if cleanup else "llmount.sh"
    cmd = f"cd {lustre_dir}/tests && LUSTRE={lustre_dir} bash {script}"
    if cleanup:
        cmd += " && lustre_rmmod"
    elif server_only:
        cmd = (
            f"cd {lustre_dir}/tests && LUSTRE={lustre_dir} bash -c "
            f"{shlex.quote(_SERVER_ONLY_MOUNT)} llmount.sh"
        )

    if no_format:
        # The variable, not llmount.sh --no-format, which 2.15 has not.
        cmd = f"export NOFORMAT=true; {cmd}"

    watch = _NodeWatch([n.name for n in cluster.get_nodes()])
    if not cleanup:
        # A mounted cluster first comes down as llumount takes it down,
        # from the same node; then every node is swept for what that
        # left, dm-flakey maps above all, which hold the disks and fail
        # the format in llmount.sh.
        from .deploy import premount_sweep_script

        down = cluster.local_node()
        print(f"Cleaning up previous Lustre state from {down.name}...")
        with contextlib.suppress(subprocess.TimeoutExpired):
            watch.run(
                sshpass_ssh_argv(
                    VMInfo.load(down.name).ssh_host,
                    f"cd {lustre_dir}/tests && LUSTRE={lustre_dir} "
                    "bash llmountcleanup.sh; true",
                ),
                "llmountcleanup.sh",
                timeout,
                quiet=True,
            )
        # Not a router: it mounts nothing, and its lustre_rmmod would
        # stop the routing the mount needs.
        for n in cluster.get_nodes():
            if n.is_router:
                continue
            with contextlib.suppress(subprocess.TimeoutExpired):
                run(
                    sshpass_ssh_argv(
                        VMInfo.load(n.name).ssh_host, premount_sweep_script()
                    ),
                    capture_output=True,
                    timeout=180,
                )
            watch.check(f"the sweep before {script}")

        start_routers(cluster)

    print(f"Running {script} from {node.name}...", flush=True)
    try:
        rc = watch.run(sshpass_ssh_argv(node_vm.ssh_host, cmd), script, timeout)
    except subprocess.TimeoutExpired as e:
        die(
            f"{script} timed out after {e.timeout}s on {node.name}\n"
            f"  check `ssh {node.name} dmesg` and "
            f"`ltvm cluster exec {cluster.name} mds 'lctl dl'`; if it was "
            f"still making progress, rerun with a longer limit: "
            f"`ltvm cluster llmount {cluster.name} --timeout <seconds>`",
            EXIT_TIMEOUT,
        )
    if rc != 0:
        die(f"{script} failed (rc={rc})")
    if not cleanup:
        _check_mounted(
            cluster,
            node,
            server_only=server_only,
            ost_count=cluster.ost_count if ost_count is None else ost_count,
        )
        if any(VMInfo.load(oss.name).ost_pi for oss in cluster.oss_nodes()):
            from . import nvme_pi

            try:
                print(
                    nvme_pi.verify_mount(
                        node_vm.ssh_host, lustre_dir, server_only=server_only
                    )
                )
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                die(str(e))
        from .deploy import drop_page_cache

        # A servers-only mount leaves the clients to whatever they hold.
        drop_page_cache(
            {
                n.name: VMInfo.load(n.name).ssh_host
                for n in cluster.get_nodes()
                if not server_only or n.is_mgs or n.is_mds or n.is_oss
            }
        )


def cmd_cluster_llmount(args: argparse.Namespace) -> None:
    cluster = ClusterInfo.load(args.name)
    vm_claim.require_all(
        [n.name for n in cluster.get_nodes()],
        "unmount" if getattr(args, "cleanup", False) else "mount",
    )
    down = [n.name for n in cluster.get_nodes() if _node_state(n.name) != "up"]
    if down:
        die(
            f"cluster '{cluster.name}' has nodes not running: "
            f"{', '.join(down)}\n"
            f"  start them with: ltvm cluster start {cluster.name}",
            EXIT_UNREACHABLE,
        )
    from .vm_commands import _os_family_for_vm

    mgs_vm = VMInfo.load(cluster.mgs_node().name)
    os_family = _os_family_for_vm(mgs_vm, "libdir")
    if not args.cleanup:
        _require_cluster_block(cluster, os_family)
    _run_llmount(
        cluster,
        os_family,
        cleanup=args.cleanup,
        server_only=args.server_only,
        timeout=args.timeout,
        no_format=getattr(args, "no_format", False),
    )


def cmd_cluster_destroy(args: argparse.Namespace) -> None:
    # Nodes go through the single-VM destroy, so a cluster node is torn
    # down exactly as `ltvm destroy <node>` would do it.
    from .vm_commands import cmd_destroy

    for name in args.names:
        try:
            cluster = ClusterInfo.load(name)
        except ClusterNotFound:
            # Match `ltvm destroy`: a name that is already gone is not
            # an error, so a cleanup script can run it unconditionally.
            print(f"destroy: cluster {name} not found")
            continue
        vm_claim.require_all([n.name for n in cluster.get_nodes()], "destroy")
        print(f"=== Destroying cluster '{cluster.name}' ===")
        local, by_host = remote_host.remote_nodes(
            [n.name for n in cluster.get_nodes()]
        )
        failed = remote_host.on_hosts("destroy", by_host)
        if local:
            cmd_destroy(
                argparse.Namespace(names=local, drop_cluster_records=False)
            )
        if failed:
            die(
                f"cluster {cluster.name}: could not destroy "
                f"{', '.join(failed)} on their hosts; the record stays"
            )
        cluster.path.unlink(missing_ok=True)
        from . import mem_snapshot, power_api

        mem_snapshot.remove_scope(mem_snapshot.CLUSTER, cluster.name)
        power_api.forget(cluster.name)
        print(f"=== Cluster '{cluster.name}' destroyed ===")


def _node_status(name: str) -> tuple[str, list[int]]:
    """Power state and local NVMe sizes for one cluster member.

    ValueError is VMInfo.load's deliberate failure on a truncated or
    hand-edited .info; one casualty must not take out a whole listing.
    """
    try:
        vm = VMInfo.load(name)
    except VMNotFound:
        return "missing", []
    except ValueError:
        return "corrupt", []
    host = remote_host.host_of(vm)
    if host:
        return remote_host.state(name, host), vm.nvme_sizes
    return ("up" if is_running(vm) else "down"), vm.nvme_sizes


def _node_state(name: str) -> str:
    return _node_status(name)[0]


def cmd_cluster_list(args: argparse.Namespace) -> None:
    use_json = bool(getattr(args, "json", False))
    clusters: list[dict[str, Any]] = []
    for cname in ClusterInfo.all_names():
        try:
            cluster = ClusterInfo.load(cname)
        except ClusterNotFound:
            # Race: .cluster file disappeared between all_names() and load().
            continue
        except (RuntimeError, ValueError) as e:
            # Corrupt or malformed cluster file -- flag it and keep
            # listing the rest rather than crashing.  Better to see
            # "clusterA: <BROKEN: ...>" than to get nothing at all.
            clusters.append({"cluster": cname, "error": str(e)})
            continue
        clusters.append(
            {
                "cluster": cname,
                "owner_id": cluster.owner_id,
                "nodes": [
                    {
                        "name": n.name,
                        "roles": list(n.roles),
                        "state": _node_state(n.name),
                    }
                    for n in cluster.get_nodes()
                ],
            }
        )

    if use_json:
        print(json.dumps({"clusters": clusters}, indent=2))
        return
    if not clusters:
        print("(no clusters)")
        return
    for c in clusters:
        if "error" in c:
            print(f"{c['cluster']}: <BROKEN: {c['error']}>")
            continue
        summary = " ".join(
            f"{n['name']}({'+'.join(n['roles'])},{n['state']})"
            for n in c["nodes"]
        )
        print(f"{c['cluster']}: {summary} owner={c['owner_id'] or '-'}")


def cmd_cluster_status(args: argparse.Namespace) -> None:
    from .vm_commands import nvme_summary

    use_json = bool(getattr(args, "json", False))
    cluster = ClusterInfo.load(args.name)
    nodes = cluster.get_nodes()
    from .cluster_lustre_state import (
        lustre_state,
        print_history,
        print_lustre_state,
        wait_recovery,
    )

    wait = getattr(args, "wait_recovery", None)
    history: list[dict[str, Any]] = []
    if wait is None:
        lustre, recovered = lustre_state(cluster), None
    else:
        lustre, recovered, history = wait_recovery(cluster, wait)

    states = [_node_status(node.name) for node in nodes]
    facets: dict[str, list[str]] = {}
    for i, (node, _) in enumerate(cluster.mdt_hosts(), 1):
        facets.setdefault(node.name, []).append(f"mds{i}")
    if use_json:
        print(
            json.dumps(
                {
                    "cluster": cluster.name,
                    "owner_id": cluster.owner_id,
                    "ip_family": cluster.ip_family or "ipv4",
                    "ost_count": cluster.ost_count or None,
                    "mdt_placement": mdt_placement_name(cluster),
                    "nodes": [
                        {
                            "name": node.name,
                            "ip": node.ip,
                            "state": state,
                            "roles": list(node.roles),
                            "mdt_disks": node.mdt_disks,
                            "mdt_facets": facets.get(node.name, []),
                            "ost_disks": node.ost_disks,
                            "nvme_sizes": sizes,
                            "mgs_disk": node.own_mgt,
                            "failover_for": node.failover_for or None,
                            "host": node.host or None,
                            "addr": node.addr or None,
                        }
                        for node, (state, sizes) in zip(nodes, states)
                    ],
                    "lustre": lustre,
                    **(
                        {}
                        if recovered is None
                        else {"recovered": recovered, "history": history}
                    ),
                },
                indent=2,
            )
        )
        if recovered is False:
            raise SystemExit(1)
        return

    print(f"cluster: {cluster.name}")
    print(f"owner:   {cluster.owner_id or '-'}")
    print(f"family:  {cluster.ip_family or 'ipv4'}")
    if cluster.ost_count:
        print(f"osts:    {cluster.ost_count} (--ost-count)")
    if len(cluster.mds_nodes()) > 1:
        print(f"mdts:    {mdt_placement_name(cluster)}")
    print(f"nodes:   {len(nodes)}")
    print()

    for node, (state, sizes) in zip(nodes, states):
        status = "running" if state == "up" else "stopped"
        disks = ""
        if node.mdt_disks:
            disks += f" mdt={node.mdt_disks}"
            if node.name in facets:
                disks += f" ({','.join(facets[node.name])})"
        if node.ost_disks:
            disks += f" ost={node.ost_disks}"
        if sizes:
            disks += f" nvme={nvme_summary(sizes)}"
        if node.own_mgt:
            disks += " mgs=1"
        if node.failover_for:
            disks += f" disks of {node.failover_for}"
        roles = "+".join(node.roles)
        print(
            f"  {node.name:<20} {node.ip:<18} {status:<8} {roles:<12}{disks}",
        )
    print_lustre_state(lustre)
    if recovered is False:
        print_history(history)
        die(f"cluster not ready after {wait}s")


def cmd_cluster_ssh(args: argparse.Namespace) -> None:
    """Open an ssh session on one node of a cluster.

    Takes the namespace `cli/cluster.py` builds with `_qemu_ns`, where
    `command` is the argv.  It is not the argparse namespace: there the
    argv is `exec_command` and `command` is the subcommand name.
    """
    cluster = ClusterInfo.load(args.name)
    target = args.target
    nodes = cluster.get_nodes()

    # ssh opens one interactive session, so a role selects its first
    # node (unlike `cluster exec`, which fans out).  Prefer an exact
    # node-name match so an explicit name is never shadowed by a role.
    exact = [n for n in nodes if n.name == target]
    by_role = [n for n in nodes if target in n.roles]
    candidates = exact or by_role
    matched = candidates[0] if candidates else None
    if matched is None:
        die(
            f"no node matching '{target}' in cluster '{args.name}'",
        )
        raise AssertionError("unreachable")

    vm = VMInfo.load(matched.name)
    from .vm_net import ssh_endpoint

    host, opts = ssh_endpoint(vm.ssh_host)
    ssh_args = [
        *sshpass_argv(),
        "ssh",
        *opts,
        f"root@{host}",
        *args.command,
    ]
    os.execvp("sshpass", ssh_args)


def cmd_cluster_exec(args: argparse.Namespace) -> None:
    """Run a command on every node holding a role, or on one node.

    Takes the namespace `cli/cluster.py` builds with `_qemu_ns`, where
    `command` is the argv.  It is not the argparse namespace: there the
    argv is `exec_command` and `command` is the subcommand name.
    """
    cluster = ClusterInfo.load(args.name)
    target = args.target
    nodes = cluster.get_nodes()

    # A role names every node holding it.  Running on only the first
    # match reported one OSS out of three and exited 0, which reads as
    # "the whole role is healthy" -- and the docs describe this exact
    # command as "run a command on all OSS nodes".  An exact node name
    # still selects exactly that node.
    exact = [n for n in nodes if n.name == target]
    matches = exact or [n for n in nodes if target in n.roles]
    if not matches:
        die(
            f"no node matching '{target}' in cluster '{args.name}'",
        )
        raise AssertionError("unreachable")

    # Two idioms the user might type:
    #   ltvm cluster exec co2 oss 'lctl dl'     -> argv=['lctl dl']
    #   ltvm cluster exec co2 oss lctl dl       -> argv=['lctl', 'dl']
    #
    # shlex.join unconditionally quotes each arg, so the first form
    # becomes "'lctl dl'" -- a single shell token the remote bash
    # reads as a command name containing a space ("lctl dl: command
    # not found", rc=127).  When the argv is already one pre-joined
    # shell string (the user did the quoting), pass it verbatim;
    # otherwise safely quote each argv element so spaces / globs /
    # quotes inside individual args survive transport.
    if len(args.command) == 1:
        command = args.command[0]
    else:
        command = shlex.join(args.command)
    use_json = bool(getattr(args, "json", False))
    multi = len(matches) > 1
    worst = 0
    # Under --json the per-node output is collected and emitted as one
    # document at the end rather than streamed: a caller parsing stdout
    # cannot use a stream of remote command output interleaved with
    # "--- node ---" separators.  The human path is unchanged, and
    # still streams.
    results: list[dict[str, Any]] = []
    vm_claim.require_all([n.name for n in matches], "run commands on")
    for node in matches:
        vm = VMInfo.load(node.name)
        if multi and not use_json:
            print(f"--- {node.name} ---")
        try:
            r = run_ssh(vm.ssh_host, command, timeout=args.timeout)
        except subprocess.TimeoutExpired:
            if not multi and not use_json:
                die(f"timeout after {args.timeout}s", EXIT_TIMEOUT)
            results.append(
                {
                    "node": node.name,
                    "rc": EXIT_TIMEOUT,
                    "timed_out": True,
                    "stdout": "",
                    "stderr": f"timeout after {args.timeout}s",
                }
            )
            if not use_json:
                print(
                    f"{node.name}: timeout after {args.timeout}s",
                    file=sys.stderr,
                )
            worst = EXIT_TIMEOUT
            continue
        results.append(
            {
                "node": node.name,
                "rc": r.returncode,
                "timed_out": False,
                "stdout": r.stdout or "",
                "stderr": r.stderr or "",
            }
        )
        if not use_json:
            if r.stdout:
                print(r.stdout, end="")
            if r.stderr:
                print(r.stderr, end="", file=sys.stderr)
        # Exit non-zero if any node did; a role-wide command that
        # failed somewhere must not look like a clean run.
        if r.returncode != 0 and worst == 0:
            worst = r.returncode
    if use_json:
        print(
            json.dumps(
                {
                    "cluster": args.name,
                    "target": target,
                    "command": command,
                    "rc": worst,
                    "nodes": results,
                },
                indent=2,
            )
        )
    sys.exit(worst)


def cmd_cluster_krb5(args: argparse.Namespace) -> None:
    from .cluster_krb5 import cmd_cluster_krb5 as krb5

    krb5(args)


def cmd_cluster_failover(args: argparse.Namespace) -> None:
    from .cluster_failover import cmd_cluster_failover as failover

    failover(args)


def cmd_cluster_failback(args: argparse.Namespace) -> None:
    from .cluster_failover import cmd_cluster_failback as failback

    failback(args)
