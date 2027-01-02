"""The options of ltvm's deploys and mounts.

``DEPLOY_OPTIONS`` lists each option of ``ltvm deploy-lustre`` and ``ltvm
cluster deploy`` once, and ``MOUNT_OPTIONS`` each of ``llmount`` and ``ltvm
cluster llmount``.  The parsers are built from them, so a new option
reaches both commands of a pair, unless ``CLUSTER_WHITEOUTS`` or
``VM_WHITEOUTS`` says why a deploy of one of them does not take it.
"""

from __future__ import annotations

import argparse

from . import quick_mount, real_nids, timewarp, timewarp_nodes
from .completion import complete_vms
from .deploy import FSTYPES
from .vm_cluster import IP_FAMILIES, MDT_PLACEMENTS
from .vm_options import Option


def _role_fstype(role: str, what: str) -> Option:
    return Option(
        (f"--{role}-fstype",),
        choices=FSTYPES,
        help=f"OSD backend of the {what} where it is not --fstype's, "
        "e.g. --fstype ldiskfs --ost-fstype zfs.  Kept by later deploys "
        "until one gives --fstype or --zfs",
    )


MOUNT_OPTIONS: tuple[Option, ...] = (
    Option(
        ("--server-only",),
        spelling="switch",
        help="Mount the servers only, no clients",
    ),
    Option(
        ("--no-format",),
        spelling="switch",
        help="Mount the file system the disks already hold, without "
        "formatting them",
    ),
    quick_mount.OPTION,
    real_nids.OPTION,
)
# Beside them, as an unmount takes these too, and a cluster's neither.
TIMEWARP_OPTIONS = timewarp.options("the mount or unmount")


DEPLOY_OPTIONS: tuple[Option, ...] = (
    Option(
        ("--lustre-tree", "--build"),
        declared="each command has its own default, and its own name for it",
        help="Lustre source tree to build and deploy",
    ),
    Option(
        ("--kernel",),
        help="Kernel to deploy for; it must be the one the VM boots, which "
        "is the default",
        node_help="Kernel to deploy for; it must be the one that every node "
        "deployed to boots, which is the default",
    ),
    Option(
        ("--image-lustre",),
        spelling="switch",
        help="Build and install nothing: run the Lustre each node's image "
        "was built with (a fetched image's packaged Lustre), and only make "
        "the nodes one cluster (hosts, pdsh, cfg/local.sh).  ldiskfs only",
    ),
    Option(
        ("--mount",), spelling="switch", help="Mount Lustre after deploying"
    ),
    quick_mount.OPTION,
    Option(
        ("--mount-timeout",),
        type=int,
        metavar="SECONDS",
        help="Time limit for --mount, the cleanup before llmount.sh "
        "included (default: 3 minutes plus 1 per target, 3 per target on "
        "ZFS)",
    ),
    real_nids.OPTION,
    Option(
        ("--server-only",),
        spelling="switch",
        help="Build for and deploy to the server nodes (MGS, MDS, OSS) "
        "only, leaving pure clients as they are; with --mount, mount the "
        "servers only.  With --client-only, puts two Lustre trees on one "
        "cluster, e.g. 2.15 servers and a master client",
    ),
    Option(
        ("--client-only",),
        spelling="switch",
        help="Build for and deploy to the pure client nodes only, leaving "
        "the servers as they are",
    ),
    Option(
        ("--node",),
        dest="only_nodes",
        spelling="repeat",
        metavar="VM",
        completer=complete_vms,
        help="Build for and deploy to this node only (repeatable), leaving "
        "the rest as they are",
    ),
    Option(
        ("--userspace-only",),
        spelling="switch",
        help="Deploy only userspace (tools, tests) -- skip kernel modules "
        "and depmod",
        node_help="Deploy only userspace (tools, tests) from the existing "
        "staging, without building -- skip kernel modules and depmod",
    ),
    Option(
        ("--force-compat",),
        spelling="switch",
        help="Override a Lustre-tree compatibility refusal (not errors).  "
        "Only when the deploy builds: not for a fetched Lustre or with "
        "--userspace-only",
    ),
    Option(
        ("--configure",),
        help="Extra configure arguments for the build, as for `build "
        "lustre` (e.g. --configure=--enable-crypto).  The build always "
        "runs when this is given; it is incremental.",
    ),
    Option(
        ("--lnds",),
        metavar="LIST",
        help="Build the hardware LNDs too, as for `build lustre` "
        "(kfi, efa, or all), and ship kfabric.ko with kkfilnd.  The "
        "build always runs when this is given.",
    ),
    Option(
        ("--ost-count",),
        type=int,
        metavar="N",
        help="Run N OSTs; those past the VM's OST disks are file-backed "
        "in its root filesystem, sized to fit it.  Kept in cfg/local.sh "
        "by later deploys; 0 goes back to one OST per disk.",
        node_help="Run N OSTs; those past the OSS disks are file-backed, "
        "spread over the OSS nodes.  Kept by later deploys; 0 goes back "
        "to one OST per disk.",
    ),
    Option(
        ("--ram-osts",),
        type=int,
        default=0,
        metavar="N",
        help="Back N OSTs with brd ram devices instead of virtio disks, "
        "for benchmarks that want the OST's backing store out of the "
        "measurement.  Overrides the OSTDEV mapping from --ost-disks.",
    ),
    Option(
        ("--ram-ost-size",),
        type=int,
        default=32,
        metavar="GB",
        help="Size of each ram device in GiB (default: 32).  brd allocates "
        "on write, so this is a ceiling rather than a reservation -- but "
        "the memory is real and is not reclaimed until the device is "
        "removed.",
    ),
    Option(
        ("--ram-mdt",),
        spelling="switch",
        help="Put the MDT on a ram device too (default: leave it alone)",
    ),
    Option(
        ("--zfs",),
        spelling="switch",
        help="Build Lustre --with-zfs and install ZFS into the VM "
        "alongside it.  Implies --fstype zfs unless --fstype says "
        "otherwise.",
        node_help="Ship ZFS and run the cluster on it (implies --fstype zfs)",
    ),
    Option(
        ("--zfs-version",),
        metavar="VER",
        help="OpenZFS release to use (default: the target's zfs.version "
        "in targets.yaml).  Implies --zfs.",
    ),
    Option(
        ("--zfs-source",),
        metavar="DIR",
        help="Build OpenZFS from this source tree instead of a release, "
        "and ship it.  Implies --zfs.",
    ),
    Option(
        ("--dkms",),
        spelling="switch",
        help="Ship modules that dkms built from Lustre's and ZFS's DKMS "
        "packages (RHEL family targets).  Implies --zfs.",
    ),
    Option(
        ("--zfs-arc-max",),
        metavar="SIZE",
        help="Cap on the ZFS ARC for a ZFS deploy: auto (default: a "
        "quarter of the VM's memory, at least 640M), off (ZFS's own "
        "default, most of memory), a size (768M, 1G) or a share of "
        "memory (30%%).  LTVM_ZFS_ARC_MAX sets it when this is not given.",
        node_note="  Each ZFS node gets its own.",
    ),
    Option(
        ("--e2fsprogs",),
        metavar="BUILD",
        help="Install this e2fsprogs over the image's own: a directory of "
        "RPMs, a Whamcloud release (1.47.4-wc2), a Jenkins build "
        "(e2fsprogs-reviews/1612) or the URL of a page linking the RPMs",
        node_note=".  On every node with RPM packages",
    ),
    Option(
        ("--fstype",),
        choices=FSTYPES,
        help="Pin FSTYPE in the VM's cfg/local.sh, which is what "
        "llmount.sh and auster read (default: keep what an earlier "
        "deploy pinned).  FSTYPE in the environment still wins.  "
        "With --userspace-only, zfs needs ZFS on the VM already.",
        node_help="OSD backend written into the cluster's cfg/local.sh "
        "(default: the backend of the last deploy, else ldiskfs).  wbcfs "
        "is Lustre's experimental in-memory one: a target is empty again "
        "after each mount",
    ),
    _role_fstype("mdt", "MDTs"),
    _role_fstype("ost", "OSTs"),
    _role_fstype("mgt", "MGT"),
    Option(
        ("--ip-family",),
        choices=list(IP_FAMILIES),
        help="Address family of the cluster's NIDs; ipv6 needs a tcp "
        "extra NIC (default: the family of the last deploy, else ipv4)",
    ),
    Option(
        ("--mdt-placement",),
        choices=list(MDT_PLACEMENTS),
        help="How MDTs go across MDS hosts: round-robin as Autotest does "
        "(mds1 and mds3 on the first of two hosts, mds2 and mds4 on the "
        "second), or consecutive (each host's MDTs in a run).  Kept by "
        "later deploys; default round-robin.",
    ),
    *timewarp.options("the mount at its end", "the mount"),
)

# A deploy to one of them takes every option above, or this is why not.
CLUSTER_WHITEOUTS = {
    "ram_osts": "generate_local_sh(), which writes a cluster's cfg/local.sh, "
    "knows only disks and files",
    "ram_ost_size": "it goes with --ram-osts",
    "ram_mdt": "it goes with --ram-osts",
    "timewarp": timewarp_nodes.WHY,
    "timewarp_budget": "it goes with --timewarp",
}
VM_WHITEOUTS = {
    "image_lustre": "`create` and `llmount` run it as it is",
    "server_only": "it names nodes; `llmount --server-only` leaves the "
    "client out",
    "client_only": "it names nodes",
    "only_nodes": "it names nodes",
    "mdt_placement": "every MDT is on the one VM",
    "mdt_fstype": "deploy.py, which writes a VM's cfg/local.sh, has one "
    "backend for all its targets",
    "ost_fstype": "as --mdt-fstype",
    "mgt_fstype": "as --mdt-fstype",
    "ip_family": "a VM's NID is the one its lnet.conf gives it",
}
# `cluster deploy --image-lustre` takes the rest of a cluster's options, and
# refuses these because it ...
_BUILDS = "builds and installs nothing"
_NO_ZFS = "runs on ldiskfs: the published images have no ZFS"
IMAGE_WHITEOUTS = {
    "lustre_tree": _BUILDS,
    "kernel": _BUILDS,
    "server_only": _BUILDS,
    "client_only": _BUILDS,
    "only_nodes": _BUILDS,
    "userspace_only": _BUILDS,
    "force_compat": _BUILDS,
    "configure": _BUILDS,
    "lnds": _BUILDS,
    "e2fsprogs": _BUILDS,
    "zfs": _NO_ZFS,
    "zfs_version": _NO_ZFS,
    "zfs_source": _NO_ZFS,
    "dkms": _NO_ZFS,
    "zfs_arc_max": _NO_ZFS,
}
if _stale := (CLUSTER_WHITEOUTS | VM_WHITEOUTS | IMAGE_WHITEOUTS).keys() - {
    o.name for o in DEPLOY_OPTIONS
}:
    raise ValueError(f"the whiteouts name no option: {sorted(_stale)}")


def given(args: argparse.Namespace) -> argparse.Namespace:
    """The arguments of either deploy command under the same names, with
    the defaults of the options that it does not take."""
    return argparse.Namespace(
        **{
            **{option.name: option.default for option in DEPLOY_OPTIONS},
            "lustre_tree": getattr(args, "lustre_source", None),
            "target": None,
            "json": False,
            **vars(args),
        }
    )
