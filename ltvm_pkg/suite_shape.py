"""Job shapes for `ltvm suite queue`: what a job runs on.

A shape is a single VM or a cluster, with its layout.  The queue keeps
its shapes in its config, by name, each resolved to a dict of every
setting, so a --resume makes the same machines:

    single                    one VM, from --vcpus (default 4), --mem
                              (default 1792 MiB, 2048 with --zfs),
                              --mdt-disks (default 2), --ost-disks
                              (default 4) ...
    cluster                   the October layout: an MGS+MDS host with 2
                              MDTs, an OSS host with 4 OSTs, 2 clients;
                              --vcpus (default 4) and 1536 MB per node,
                              3 GB disks

`--shape NAME=SPEC` defines another, or redefines one of those two.  A
SPEC is the kind, then settings:

    single:mdts=4,mgs=1       4 MDTs and a separate MGT disk
    cluster:clients=3         a third client
    cluster:mgs=separate,failover=mds
    single:fs2=1              block devices for conf-sanity's second
                              file system
    cluster:slow=1            SLOW=yes
    cluster:ipv6=1            LNet on IPv6 NIDs
    single:numa=2             2 NUMA nodes
    cluster:rdma=1            LNet on o2ib, over a shmrdma device
    single:zfs=1              ZFS targets, in a queue without --zfs
    cluster:selinux=1,ssk=1   SELinux-enforcing clients, SHARED_KEY=true
    cluster:servers=combined,clients=1
                              2 VMs: one server with the MGS, MDTs and
                              OSTs, and one client

Single settings: vcpus, mem, disk (per disk; default the queue's
--disk-size), mdts, osts, mgs (1: a separate MGT, on an extra disk the job
names as MGSDEV), fs2 (1: three more disks, one MDT-slot and two OST-slot,
the job names as fs2mds_DEV, fs2ost_DEV and fs3ost_DEV), nics, slow,
selinux, zfs, target, numa (NUMA nodes the vCPUs and memory are spread
over), cgroup1 (1: boot with the memory controller on cgroup v1), rdma.
Cluster settings: mds, oss, clients (hosts of each), mdts and osts (disks
per MDS or OSS host), vcpus, mem, disk (per node), mdt_fs, ost_fs, mgt_fs
(ldiskfs, zfs or wbcfs: another backend for those targets), mgs (combined:
MDT0 holds the MGT; disk: a disk of its own on the first MDS host,
Autotest's combinedmdsmgs=false; oss: a disk of its own on the first OSS
host; separate: a node of its own), failover (mds, oss or mds+oss: a partner
for every host of each), mdt_placement (round-robin, Autotest's, or
consecutive; see `cluster deploy --mdt-placement`), servers (separate, or
combined: the MDS and OSS roles on one host, `<name>-srv`, with its mdts and
osts; one MDS and one OSS, any mgs but oss, no failover), nics, slow, ipv6,
selinux, ssk, krb5, zfs, rdma, target, variant, server_target (and _kernel,
_variant), and mds_, oss_ and mgs_ with the same.

nics is how many interfaces LNet runs on.  Above 1, each node gets that
many NICs besides eth0, all on tcp0 (`--nic tcp:net=tcp0`), and eth0
carries only ssh: an extra NIC takes LNet off eth0.  slow=1 runs the
shape's jobs with SLOW=yes, for subtests a suite leaves out without it;
`suite queue --slow` sets it on every shape.

rdma=1 creates the machines with `--shmrdma`, and deploying Lustre there
writes NETTYPE=o2ib to local.sh.  A single VM with it, numa or cgroup1
is an ordinary VM, never a fork.

ipv6=1 (clusters only) puts the NIDs on IPv6, as Autotest's
review-dne-ipv6 does: each node gets the tcp NICs of nics=N, at least
one, and the cluster is deployed with `--ip-family ipv6`, which writes
FORCE_LARGE_NID=true and the MGS's IPv6 NID into local.sh.  eth0 has
no IPv6 address, so LNet needs a NIC beside it.

selinux=1 boots the clients on the target's `selinux` variant (SELinux
enforcing, targeted policy) and leaves the servers on the base image, as
Autotest's review-dne-selinux-ssk groups do; a single VM boots on it whole.
ssk=1 runs the shape's jobs with SHARED_KEY=true (cluster only: Lustre gives
0@lo no flavor).  target names the OS target of the shape's machines, in
place of the queue's --target (and --kernel). variant names one of that
target's image variants (mofed-24, for the OFA stack).  server_target,
server_kernel and server_variant (cluster only) name another for the server
nodes, as in Autotest's sessions with one distro on the clients and another
on the servers, and mds_, oss_ and mgs_ with the same three words for the
nodes of one role; all run the queue's Lustre tree.  server_variant=selinux
is SELinux on the servers, and server_variant=base keeps them off the
shape's variant.  krb5=1 (cluster only) runs `ltvm cluster krb5` on the
cluster after its deploy: a KDC and keys for sanity-krb5, which gets this
shape when it names none.

An interop queue (`suite queue --server-tree`) gives every cluster
shape an `interop` setting naming its server and client releases, which
keys the timings apart from same-version runs; no SPEC sets it.

run_from=mds1 (mdsN, ossN, or mgs with mgs=separate) runs the suites on
that server, which mounts a client of its own beside the shape's, as
Autotest's facet=mds1.

mdt_fs=, ost_fs= and mgt_fs= (cluster only) put the MDTs, the OSTs or an
MGT of its own on another backend than the queue's: `ost_fs=zfs` in an
ldiskfs queue is ldiskfs MDTs with ZFS OSTs, Autotest's ostfstype=zfs.
wbcfs is Lustre's experimental in-memory OSD; `mdt_fs=wbcfs,ost_fs=wbcfs`
is Autotest's fstype=wbcfs.

A few shapes are named in PRESETS and need no --shape:

    ipv6                      Autotest's review-dne-ipv6: 2 MDS hosts
                              with 2 MDTs each, an OSS with 8 OSTs,
                              2 clients, NIDs on IPv6
    dne-selinux-ssk           Autotest's review-dne-selinux-ssk: RHEL
                              8.10, 2 MDS hosts with 4 MDTs, an OSS with
                              8 OSTs, 2 SELinux-enforcing clients, SSK
    interop                   the smallest cluster: one server with every
                              MDT and OST, and one client; an interop
                              queue's default
    o2ib                      the same cluster with LNet on o2ib over
                              shmrdma
    mdt4                      one VM with 4 MDTs, for the subtests that
                              need more than 2 (the queue sends those
                              in SUBTEST_NEEDS there by itself)
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import host_dump, whpx_create
from .deploy import FSTYPES, ROLE_FSTYPES
from .nvme_pi import layout_problem
from .vm_state import (
    DEFAULT_TARGET,
    DISK_SIZE_BYTES,
    MDT_PLACEMENTS,
    ClusterNode,
)

SINGLE = "single"
CLUSTER = "cluster"
KINDS = (SINGLE, CLUSTER)

# vCPUs per VM, single or cluster node, unless --vcpus or the shape
# says otherwise.  Fewer hide races.
DEFAULT_VCPUS = 4
# MiB per VM unless --mem or the shape says otherwise, for a guest that
# dumps from the host and so reserves no crash kernel (host_dump.py).
SINGLE_MEM = 1792
SINGLE_MEM_ZFS = 2048
# A guest booted with in-guest kdump ([crash] kdump = on) reserves this
# much for the crash kernel at those sizes: added to every default and
# memory floor here (kdump_mem).
KDUMP_MEM = 512
# MDTs and OSTs on a single VM unless --mdt-disks, --ost-disks or the
# shape says otherwise.  Fewer skip hundreds of subtests Autotest's DNE
# groups (4 MDTs, 8 OSTs) run; the few that want more are in
# SUBTEST_NEEDS.
SINGLE_MDTS = 2
SINGLE_OSTS = 4
CLUSTER_MEM = 1536
# What the server nodes boot where it is not the clients': server_* for
# every one of them, and mds_*, oss_* and mgs_* over that for the nodes
# of one role.
SERVER_ROLES = ("mds", "oss", "mgs")
BUILD = ("target", "kernel", "variant")
ROLE_BUILDS = tuple(
    f"{r}_{w}" for r in ("server", *SERVER_ROLES) for w in BUILD
)
CLUSTER_DEFAULT: dict[str, Any] = {
    "mds": 1,
    "oss": 1,
    "clients": 2,
    "mdts": 2,
    "osts": 4,
    "vcpus": DEFAULT_VCPUS,
    "mem": CLUSTER_MEM,
    "disk": "3G",
    "mgs": "combined",
    "failover": "",
    "mdt_placement": "round-robin",
    "servers": "separate",
    "nics": 1,
    "slow": 0,
    "ipv6": 0,
    "selinux": 0,
    "ssk": 0,
    "krb5": 0,
    "target": "",
    "variant": "",
    **dict.fromkeys(ROLE_BUILDS, ""),
    # The server node the suites run on, "" for the first client.
    "run_from": "",
    # An interop queue's server/client pair (--server-tree), set from
    # the queue's config, never by a SPEC: it keys the timings.
    "interop": "",
    "ost_pi": "",
    # ZFS targets in a queue whose other machines have ldiskfs (on_zfs).
    "zfs": 0,
    # The MDTs', OSTs' or MGT's own backend, "" for the machine's.
    "mdt_fs": "",
    "ost_fs": "",
    "mgt_fs": "",
    # LNet on o2ib over a shmrdma device.
    "rdma": 0,
}
# The smallest cluster: one server with every target, and one client.
REMOTE_SPEC = "cluster:servers=combined,clients=1"
# A need for Lustre's shared keys.  MDS and OSS are apart: sanity-sec 79
# counts a client's exports on the MDS host, and 32 mounts by the OSS's
# NID first, where no MGS may answer.
SSK_SPEC = "cluster:clients=1,ssk=1"
# The default shape of an interop queue.
INTEROP = "interop"
PI = "pi"
# One VM with 4 MDTs, as Autotest's DNE groups have: the shape the
# subtests that need 3 or 4 MDTs (mdts>=4 in SUBTEST_NEEDS) run on.
MDT4 = "mdt4"
PI_SUBTESTS = {
    "sanity": frozenset(
        {
            "77a",
            "77b",
            "77c",
            "77d",
            "77f",
            "77g",
            "77k",
            "77l",
            "77m",
            "77n",
            "77o",
            "810",
        }
    ),
}
# Shapes a suite may name without --shape, as SPECs; a --shape of the
# same name replaces one.
PRESETS: dict[str, str] = {
    "ipv6": "cluster:mds=2,mdts=2,oss=1,osts=8,clients=2,ipv6=1",
    "dne-selinux-ssk": (
        "cluster:mds=2,mdts=2,osts=8,selinux=1,ssk=1,target=rocky8"
    ),
    INTEROP: REMOTE_SPEC,
    "o2ib": f"{REMOTE_SPEC},rdma=1",
    # One interval: sanity 77f, 77l, 77n and 810 set the first OST's T10
    # type on every OST, which an OST of the other interval refuses.
    PI: "single:osts=1,ost_pi=4096",
    MDT4: "single:mdts=4",
    "pi512": "single:osts=1,ost_pi=512",
    "pi4096": "single:osts=1,ost_pi=4096",
}
# Settings that change what a subtest takes, and so key its timings.
_LAYOUT = {
    SINGLE: (
        "mdts",
        "osts",
        "mgs",
        "fs2",
        "nics",
        "slow",
        "selinux",
        "target",
        "variant",
        "ost_pi",
        "zfs",
        "numa",
        "cgroup1",
        "rdma",
    ),
    CLUSTER: (
        "mds",
        "oss",
        "clients",
        "mdts",
        "osts",
        "mgs",
        "failover",
        "mdt_placement",
        "servers",
        "nics",
        "slow",
        "ipv6",
        "selinux",
        "ssk",
        "krb5",
        "target",
        "variant",
        *ROLE_BUILDS,
        "run_from",
        "interop",
        "ost_pi",
        "zfs",
        "mdt_fs",
        "ost_fs",
        "mgt_fs",
        "rdma",
    ),
}
_INT = {
    "vcpus",
    "mem",
    "mdts",
    "osts",
    "mds",
    "oss",
    "clients",
    "nics",
    "fs2",
    "slow",
    "ipv6",
    "selinux",
    "ssk",
    "krb5",
    "zfs",
    "numa",
    "cgroup1",
    "rdma",
}
# Settings that are 0 or 1.
_FLAG = {
    "fs2",
    "slow",
    "ipv6",
    "selinux",
    "ssk",
    "krb5",
    "zfs",
    "cgroup1",
    "rdma",
}
_KEYS = {
    SINGLE: {
        "vcpus",
        "mem",
        "disk",
        "mdts",
        "osts",
        "mgs",
        "fs2",
        "nics",
        "slow",
        "selinux",
        "target",
        "variant",
        "ost_pi",
        "zfs",
        "numa",
        "cgroup1",
        "rdma",
    },
    CLUSTER: set(CLUSTER_DEFAULT) - {"interop"},
}
_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")
# An OS target, kernel or variant.
_BUILD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
# The fewest OSTs a suite needs, raised on any shape it runs on (fit).
# sanity-ec skips nearly every subtest below 3 OSTs and 58 below 8;
# Autotest's DNE groups run it with 8.
SUITE_OSTS: dict[str, int] = {"sanity-ec": 8}
REMOTE = "remote"
ZFS = "zfs"
RDMA = "rdma"
# Needs written as one word: the setting each gives a shape.
_WORD_NEEDS = {
    "mgs": ("mgs", "separate"),
    "cgroup1": ("cgroup1", "1"),
    RDMA: (RDMA, "1"),
}
SSK = "ssk"
# MDT1 on a host apart from MDT0, as in Autotest's DNE groups.
MDS2 = "cluster:mds=2,clients=1"
# What single-VM subtests need beyond the queue's single VM: a comma
# list of mem>=MIB, mdts>=N, osts>=N, disk>=SIZE (or <= of any), each
# set on a copy of the job's shape; or a cluster SPEC, whose unnamed
# settings, MDTs and OSTs per host among them, come from the single VM;
# remote, alone or with bounds, is a combined server and one client; ssk
# is SSK_SPEC; zfs is ZFS targets, where the Lustre build has them; mgs a
# separate MGT; cgroup1 the memory controller on cgroup v1; rdma an o2ib
# network on shmrdma, where the host has it.  The entries are subtests
# Autotest's review groups run (4 MDTs on 2 MDS hosts and 8 OSTs in the
# DNE groups, 1 MDT in review-ldiskfs) that skip on the single VM.  One
# that needs a bigger disk gets 5G, so each group shares a VM.  A
# subtest that needs more MDTs than the VM has is not listed here: the
# suite's scripts say so (suite_mdts), and one that needs 3 or 4 gets
# MDT_NEED, an entry here overriding.
SUBTEST_NEEDS: dict[str, dict[str, str]] = {
    # mds2 and mds3 on separate hosts, as well as 3 MDTs.
    "recovery-small": {"145": MDS2},
    "sanity": {
        "24H": MDS2,
        "27N": "mgs",
        "27T": REMOTE,
        # These fill OST0, and skip above 300000 KiB free an OST.
        "27m": "disk<=360M",
        "398k": "disk<=360M",
        "398l": "disk<=360M",
        "48f": MDS2,
        "51b": "disk>=5G",
        "51c": "disk>=5G",
        "51f": "mem>=2560",
        "56xc": "disk>=5G",
        "78": REMOTE,
        "100": REMOTE,
        "300k": "remote,disk>=5G",
        "300o": "disk>=1G",
        "300m": "mdts<=1",
        "300ui": "mdts<=1",
        "398c": "mem>=2560",
        # 411b writes 8 GB over the OSTs; both read cgroup v1 files.
        "411a": "cgroup1,disk>=5G",
        "411b": "cgroup1,disk>=5G",
        # A quarter of the dirty limit has to be 16 4M writes.
        "411c": "mem>=2560",
        # Four dd processes at once, each with a 128 MiB buffer.
        "428": "mem>=2560",
        # No floor for 857: after 51f it hits LU-21428's LBUG every time.
        "104c": ZFS,
        "119l": ZFS,
        "154k": ZFS,
        "312": ZFS,
        "805a": ZFS,
    },
    "conf-sanity": {
        "18": "disk>=5G",
        "111": "disk>=5G",
        "200f": "numa>=2",
        "108a": ZFS,
        "108d": ZFS,
        "141": ZFS,
        "166": ZFS,
    },
    # Not IOR, which skips below 20 GB of MDT: IOR 4 refuses the options
    # it passes.
    "dom-performance": {"compbench": "disk>=5G"},
    "mds-survey": {"2": "mdts<=1"},
    # Only 3a: from a remote client 1a to 1c find no OST and pass.
    "obdfilter-survey": {"3a": REMOTE},
    "sanity-hsm": {"19a": "osts>=6", "19b": "osts>=6"},
    "sanity-lfsck": {"34a": ZFS},
    # 4 also wants a separate MGS, where it fails every time (LU-17209).
    "sanity-lsnapshot": dict.fromkeys(
        ["0", "1a", "1b", "2", "3a", "3b", "4"], ZFS
    ),
    "sanity-lnet": {
        "180": f"{REMOTE},{RDMA}",
        "313": f"{REMOTE},{RDMA}",
        "314": f"{REMOTE},{RDMA}",
        "315": f"{REMOTE},{RDMA}",
    },
    # 1 and 67 want any GSS flavor, and shared keys need no KDC.
    "sanity-sec": dict.fromkeys(
        """1 28 29 30 30b 32 33 67 70 79 100 101 102 103 104 105 106
        200 201""".split(),
        SSK,
    ),
    "sanity-flr": {"50e": "osts>=8"},
    "sanity-pfl": {"13": "osts>=8"},
    "sanity-quota": {"96": "disk>=5G"},
    # Five fsx processes at once, OOM-killed at 2048 MiB under kdump's
    # reserve on both backends.
    "sanityn": {"16k": "mem>=2560"},
}
# The need of a subtest whose scripts ask for 3 or 4 MDTs (suite_mdts),
# where the single VM has fewer.  More than Autotest's 4 is a subtest
# meant to skip, and 2 is the default VM's own.
MDT_NEED = "mdts>=4"
MAX_MDTS = 4
BASE_OSTS = 8

# The shape, as a SPEC, a suite runs on when neither it nor
# --default-shape names one: suites that skip themselves, or most of
# their subtests, on the single VM.  A suite with an entry in a split
# file takes its shapes from there.
SUITE_SHAPE: dict[str, str] = {
    "lfsck-performance": "single:slow=1",
    "parallel-scale": CLUSTER,
    # iozone fails with ENOMEM on nodes with 2048 MB.
    "parallel-scale-cifs": "cluster:mem=3072",
    "parallel-scale-nfsv3": CLUSTER,
    "parallel-scale-nfsv4": CLUSTER,
    # Two hosts, each with a partner, for each role the suite fails.
    # double-scale fails two clients, then two others, if it has five.
    "recovery-double-scale": "cluster:mds=2,clients=5,failover=mds+oss",
    "recovery-mds-scale": "cluster:mds=2,clients=3,failover=mds",
    "recovery-oss-scale": "cluster:oss=2,clients=3,failover=oss",
    "recovery-random-scale": "cluster:mds=2,clients=3,failover=mds",
    # A KDC and keys; the suite cannot set up without them.
    "sanity-krb5": "cluster:krb5=1",
    # A remote server: 20d unloads the client's modules before each of
    # its commands, and with servers there waits 40 s in vain.
    "sanity-selinux": f"{REMOTE_SPEC},selinux=1",
    "scrub-performance": "single:slow=1",
}
# Settings a suite needs to do anything, unless its own environment
# (SUITE:VAR=VAL) gives another value.
_FAILOVERS = (
    "FAILURE_MODE=HARD",
    "DURATION=1800",
    "MINSLEEP=30",
)
SUITE_ENV: dict[str, tuple[str, ...]] = {
    # 2 mounts an OST as ldiskfs with the framework's OST options, and
    # ldiskfs refuses the default, localrecov.
    "large-lun": ("REFORMAT=yes", "OST_MOUNT_OPTS=-o errors=remount-ro"),
    # mib writes its results in the directory it starts in.
    "parallel-scale": ("MPIRUN_OPTIONS=--oversubscribe --wdir /tmp",),
    # 24 hours, a failover every 10 minutes, unless told otherwise.
    "recovery-double-scale": ("FAILURE_MODE=HARD", "FAILOVER_PERIOD=60"),
    "recovery-mds-scale": (*_FAILOVERS, "SERVER_FAILOVER_PERIOD=180"),
    "recovery-oss-scale": (*_FAILOVERS, "SERVER_FAILOVER_PERIOD=180"),
    # A round takes 200 s: recovery waits for the client that is down too.
    "recovery-random-scale": (*_FAILOVERS, "SERVER_FAILOVER_PERIOD=300"),
    # It formats the MDT after a cleanup that removes the dm-flakey
    # device it still names.
    "scrub-performance": ("FLAKEY=false",),
}

# A suite with subtests that run whole suites, while they are not cut out
# of it (suite_nested).
SUITE_MEM: dict[str, int] = {
    # Two copies of sanity at once: 51f opens 100,000 files in each.
    "dne_sanity": 6144,
    "sanity-compr": 3072,
}
_SIZE_RE = re.compile(r"^[0-9]+[MG]$")


class ShapeError(ValueError):
    pass


def keeps_mounted(cfg: dict[str, Any], spec: dict[str, Any]) -> bool:
    """Does a run on this shape leave Lustre mounted for the next run of
    its suite?  Not with failover partners, whose targets may be on the
    other node of the pair."""
    return bool(cfg.get("keep_mounted", True)) and not spec.get("failover")


# What --snapshots cannot save (mem_snapshot.unsupported), as `ltvm
# create` options a queue passes through --create-opt.
_SNAPSHOT_OPTS = {
    "passthrough": "passthrough NICs",
    "--p2pmem": "--p2pmem",
    "--ost-pi": "NVMe PI disks",
}


def create_opts(cfg: dict[str, Any], kind: str) -> list[str]:
    key = "cluster_create_opts" if kind == CLUSTER else "create_opts"
    return list(cfg.get(key) or [])


def snapshot_shape_refusal(
    cfg: dict[str, Any], spec: dict[str, Any]
) -> str | None:
    """Why machines of shape *spec* cannot run from a memory snapshot,
    by the queue's settings alone, or None."""
    if spec.get("ost_pi"):
        return "NVMe PI disks"
    if not keeps_mounted(cfg, spec):
        if spec.get("failover"):
            return "failover pairs (a target may be on either node)"
        return "--no-keep-mounted"
    opts = create_opts(cfg, spec["kind"])
    for opt in opts:
        for word, what in whpx_create.snapshot_opts(
            opts, _SNAPSHOT_OPTS
        ).items():
            if word in str(opt):
                return what
    return None


def uses_snapshots(cfg: dict[str, Any], spec: dict[str, Any]) -> bool:
    return (
        bool(cfg.get("snapshots")) and snapshot_shape_refusal(cfg, spec) is None
    )


def single_default(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": SINGLE,
        "vcpus": int(cfg.get("vcpus") or DEFAULT_VCPUS),
        "mem": int(
            cfg.get("mem")
            or (SINGLE_MEM_ZFS if cfg.get("zfs") else SINGLE_MEM) + kdump_mem()
        ),
        "mdts": int(cfg.get("mdt_disks") or SINGLE_MDTS),
        "osts": int(cfg.get("ost_disks") or SINGLE_OSTS),
        "mgs": 0,
        "fs2": 0,
        "nics": 1,
        "slow": int(bool(cfg.get("slow"))),
        "selinux": 0,
        "target": "",
        "variant": "",
        "ost_pi": "",
        "zfs": 0,
        "numa": 1,
        "cgroup1": 0,
        "rdma": 0,
        "disk": str(cfg["disk_size"]).strip().upper()
        if cfg.get("disk_size")
        else "",
    }


def backends(cfg: dict[str, Any], spec: dict[str, Any]) -> dict[str, str]:
    """What the MDTs, OSTs and MGT ("mdt", "ost", "mgt") of a machine of
    shape *spec* are on: its own zfs= or the queue's --zfs, and the
    shape's *_fs= over that."""
    zfs = spec.get("zfs") != -1 and (cfg.get("zfs") or spec.get("zfs"))
    base = "zfs" if zfs else "ldiskfs"
    return {r: spec.get(f"{r}_fs") or base for r in ROLE_FSTYPES}


def on_zfs(cfg: dict[str, Any], spec: dict[str, Any]) -> bool:
    """Does a machine of shape *spec* have a ZFS target?"""
    return ZFS in backends(cfg, spec).values()


def _fold_backends(cfg: dict[str, Any], out: dict[str, Any]) -> None:
    """One spelling for each set of backends, so one timing key: the
    MDTs' is the shape's (zfs=), the others' is given where it differs.
    wbcfs has no such setting, and stays in mdt_fs."""
    base = backends(cfg, {"zfs": out["zfs"]})["mdt"]
    have = backends(cfg, out)
    if out["mgs"] == "combined":
        have["mgt"] = have["mdt"]
    if have["mdt"] in (ZFS, "ldiskfs") and have["mdt"] != base:
        base = have["mdt"]
        out["zfs"] = 1 if base == ZFS else -1
    for role, fs in have.items():
        out[f"{role}_fs"] = "" if fs == base else fs
    if out["mgs"] == "combined":
        out["mgt_fs"] = ""


def _check_backends(spec: str, out: dict[str, Any], named: set[str]) -> None:
    given = {r: out[f"{r}_fs"] for r in ROLE_FSTYPES if out[f"{r}_fs"]}
    for role, fs in given.items():
        if fs not in FSTYPES:
            raise ShapeError(
                f"shape {spec!r}: {role}_fs is {', '.join(FSTYPES)}"
            )
    if "mdt" in given and ZFS in named:
        raise ShapeError(f"shape {spec!r}: give zfs or mdt_fs, not both")
    if "mgt" in given and out["mgs"] == "combined":
        raise ShapeError(f"shape {spec!r}: mgt_fs needs an MGT beside MDT0")
    if "wbcfs" in given.values() and out["failover"]:
        raise ShapeError(
            f"shape {spec!r}: wbcfs keeps a target in its node's memory: "
            f"no failover"
        )
    if given.get("mdt") == "wbcfs" and out["mgs"] == "disk":
        raise ShapeError(f"shape {spec!r}: a wbcfs MDT0 holds the MGT")


def set_zfs(spec: dict[str, Any]) -> None:
    """Give shape *spec* ZFS targets, and the memory they need."""
    spec["zfs"] = 1
    if spec["kind"] == SINGLE:
        spec["mem"] = max(int(spec["mem"]), SINGLE_MEM_ZFS + kdump_mem())


def kdump_mem() -> int:
    """KDUMP_MEM when this host boots guests with in-guest kdump, else 0."""
    return KDUMP_MEM if host_dump.site_kdump() else 0


def cluster_default(cfg: dict[str, Any]) -> dict[str, Any]:
    d = {"kind": CLUSTER, **CLUSTER_DEFAULT}
    d["mem"] += kdump_mem()
    d["slow"] = int(bool(cfg.get("slow")))
    if cfg.get("interop"):
        d["interop"] = str(cfg["interop"]["label"])
    if cfg.get("vcpus"):
        d["vcpus"] = int(cfg["vcpus"])
    if cfg.get("disk_size"):
        d["disk"] = str(cfg["disk_size"]).strip().upper()
    return d


def check_disk(spec: str, disk: Any) -> None:
    """Refuse a disk size `ltvm create --disk-size` would refuse."""
    from .vm_commands import _MAX_DISK_BYTES, _MIN_DISK_BYTES

    if (
        not _SIZE_RE.match(str(disk))
        or not _MIN_DISK_BYTES <= _disk_bytes(str(disk)) <= _MAX_DISK_BYTES
    ):
        raise ShapeError(
            f"shape {spec!r}: disk wants a size from 64M to 100G with "
            f"suffix M or G, like 3G, not {disk}"
        )


def _check_builds(spec: str, out: dict[str, Any]) -> None:
    """Check what a shape's nodes boot: target, variant and the server
    roles' own."""
    for key in ("target", "variant", *ROLE_BUILDS):
        value = str(out.get(key) or "")
        if not value:
            continue
        what = key.rpartition("_")[2]
        role = key.rpartition("_")[0]
        if not _BUILD_RE.match(value):
            raise ShapeError(f"shape {spec!r}: {key} wants a {what} name")
        if out.get("interop") and role and what != "variant":
            raise ShapeError(
                f"shape {spec!r}: an interop queue names its servers' "
                f"{what} with --server-{what}"
            )
        if problem := role_problem(out, role):
            raise ShapeError(f"shape {spec!r}: {key}: {problem}")
    if out["variant"] == SELINUX_VARIANT:
        raise ShapeError(
            f"shape {spec!r}: SELinux is selinux=1"
            + (
                " for the clients, server_variant=selinux for the servers"
                if out["kind"] == CLUSTER
                else ""
            )
        )
    if out["variant"] and out["selinux"]:
        raise ShapeError(
            f"shape {spec!r}: selinux and variant are two images; the "
            f"servers' own is server_variant"
        )
    if out["variant"] == "base":
        out["variant"] = ""


def role_problem(shape: dict[str, Any], role: str) -> str | None:
    """Why a cluster of *shape* has no node of *role* ("mds", "oss",
    "mgs") alone, or None."""
    if role in ("mds", "oss") and shape["servers"] == "combined":
        return "the MDS and OSS are one host (server_* sets it)"
    if role == "mgs" and shape["mgs"] != "separate":
        return "only mgs=separate gives the MGS a host of its own"
    return None


def parse(spec: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """A SPEC (`cluster:clients=3`) resolved against the defaults."""
    kind, _, rest = spec.partition(":")
    if kind not in KINDS:
        raise ShapeError(f"shape {spec!r}: want single or cluster first")
    out = single_default(cfg) if kind == SINGLE else cluster_default(cfg)
    for item in [w for w in rest.split(",") if w]:
        k, sep, v = item.partition("=")
        if not sep or k not in _KEYS[kind]:
            raise ShapeError(
                f"shape {spec!r}: {item!r} is not one of "
                f"{', '.join(sorted(_KEYS[kind]))} (as KEY=VALUE)"
            )
        if k in _INT:
            if not v.isdigit():
                raise ShapeError(f"shape {spec!r}: {k} wants a number")
            out[k] = int(v)
            if k in _FLAG and out[k] > 1:
                raise ShapeError(f"shape {spec!r}: {k} is 0 or 1")
        else:
            out[k] = v.upper() if k == "disk" else v
    if mode := out["ost_pi"]:
        if problem := layout_problem(mode, out["osts"]):
            raise ShapeError(f"shape {spec!r}: {problem}")
        if out.get("failover") or out.get("fs2"):
            raise ShapeError(
                f"shape {spec!r}: ost_pi excludes failover and fs2"
            )
        if out["zfs"] or out.get("ost_fs") not in (None, "", "ldiskfs"):
            raise ShapeError(f"shape {spec!r}: ost_pi needs ldiskfs targets")
    if out["rdma"] and (out["nics"] > 1 or out.get("ipv6")):
        raise ShapeError(f"shape {spec!r}: rdma excludes nics and ipv6")
    if kind == SINGLE and out["zfs"] and "mem=" not in rest:
        set_zfs(out)
    _check_builds(spec, out)
    if kind == SINGLE:
        if out["mgs"] not in (0, 1, "0", "1"):
            raise ShapeError(f"shape {spec!r}: mgs is 0 or 1 on a single VM")
        out["mgs"] = int(out["mgs"])
        if out["disk"]:
            check_disk(spec, out["disk"])
        if out["mdts"] < 1 or out["vcpus"] < 1 or out["nics"] < 1:
            raise ShapeError(f"shape {spec!r}: needs an MDT, a vCPU, a NIC")
        if not 1 <= out["numa"] <= out["vcpus"]:
            raise ShapeError(f"shape {spec!r}: numa is 1 to the vCPU count")
        return out
    if out["krb5"] and out["ssk"]:
        raise ShapeError(f"shape {spec!r}: krb5 excludes ssk")
    if out["krb5"] and out["servers"] == "combined":
        raise ShapeError(
            f"shape {spec!r}: krb5 needs the MDS and OSS on separate hosts "
            f"(sanity-krb5 fails with every server on one)"
        )
    if out["mgs"] not in ("combined", "disk", "oss", "separate"):
        raise ShapeError(
            f"shape {spec!r}: mgs is combined, disk, oss or separate"
        )
    if out["failover"] not in ("", "mds", "oss", "mds+oss"):
        raise ShapeError(f"shape {spec!r}: failover is mds, oss or mds+oss")
    if out["mdt_placement"] not in MDT_PLACEMENTS:
        raise ShapeError(
            f"shape {spec!r}: mdt_placement is {' or '.join(MDT_PLACEMENTS)}"
        )
    if out["servers"] not in ("separate", "combined"):
        raise ShapeError(f"shape {spec!r}: servers is separate or combined")
    if out["servers"] == "combined" and (
        out["mds"] != 1
        or out["oss"] != 1
        or out["mgs"] == "oss"
        or out["failover"]
    ):
        raise ShapeError(
            f"shape {spec!r}: servers=combined is one MDS and one OSS on "
            f"one host, with mgs=combined, disk or separate and no failover"
        )
    named = {w.partition("=")[0] for w in rest.split(",")}
    _check_backends(spec, out, named)
    _fold_backends(cfg, out)
    _check_run_from(spec, out)
    check_disk(spec, out["disk"])
    if out["mds"] < 1 or out["oss"] < 1 or out["clients"] < 1:
        raise ShapeError(f"shape {spec!r}: needs an MDS, an OSS, a client")
    if out["mdts"] < 1 or out["osts"] < 1 or out["vcpus"] < 1:
        raise ShapeError(f"shape {spec!r}: needs disks and a vCPU")
    return out


def shapes_from_args(
    defs: list[str], cfg: dict[str, Any], wanted: Iterable[str] = ()
) -> dict[str, dict[str, Any]]:
    """The queue's shapes: single and cluster, the PRESETS named in
    *wanted*, then --shape NAME=SPEC."""
    out = {SINGLE: single_default(cfg), CLUSTER: cluster_default(cfg)}
    for name, shape in out.items():
        if shape["disk"]:
            check_disk(name, shape["disk"])
    for name in sorted(set(wanted)):
        if name in PRESETS:
            out[name] = parse(PRESETS[name], cfg)
    for d in defs:
        name, sep, spec = d.partition("=")
        if not sep or not _NAME_RE.match(name):
            raise ShapeError(
                f"--shape wants NAME=SPEC (NAME in a-z0-9-), not {d!r}"
            )
        out[name] = parse(spec, cfg)
    return out


def fit(
    suite: str,
    name: str,
    shapes: dict[str, dict[str, Any]],
    *,
    suite_osts: bool = True,
    suite_mem: bool = True,
) -> str:
    """The shape *suite* runs on in place of shape *name*: *name* if it
    has the OSTs SUITE_OSTS asks, else a copy with them (a cluster's
    spread over its OSS hosts), added to *shapes* as `<name>-osts<N>`.
    A single-VM suite may also ask for a memory floor in SUITE_MEM."""
    want = SUITE_OSTS.get(suite, 0) if suite_osts else 0
    shape = shapes[name]
    hosts = int(shape.get("oss") or 1) if shape["kind"] == CLUSTER else 1
    per = -(-want // hosts)
    if int(shape["osts"]) < per:
        name = f"{name}-osts{per}"
        larger = {**shape, "osts": per}
        if shapes.setdefault(name, larger) != larger:
            raise ShapeError(f"shape {name} is defined, as something else")
    return (
        _fit_memory(name, SUITE_MEM.get(suite, 0), shapes)
        if suite_mem
        else name
    )


_NEED_RE = re.compile(r"^(mem|mdts|osts|numa|disk)(>=|<=)([0-9]+[MG]?)$")


def _disk_bytes(size: str) -> int:
    """A disk size (500M, 3G) in bytes, '' for create's default."""
    if not size:
        return DISK_SIZE_BYTES
    size = size.upper()
    if not _SIZE_RE.match(size):
        raise ShapeError(f"{size!r} is not a disk size like 500M or 3G")
    return int(size[:-1]) * {"M": 1 << 20, "G": 1 << 30}[size[-1]]


def _need_value(key: str, value: Any) -> int:
    return _disk_bytes(str(value)) if key == "disk" else int(value)


def parse_need(text: str) -> list[tuple[str, str, str]]:
    """A SUBTEST_NEEDS entry as (setting, '>=' or '<=', value) items,
    with a ('cluster', '=', SETTINGS) item for remote or a cluster SPEC."""
    text = text.strip()
    if text == REMOTE:
        text = REMOTE_SPEC
    if text.startswith(f"{CLUSTER}:") or text == CLUSTER:
        settings = text.partition(":")[2]
        parse(f"{CLUSTER}:{settings}", {})
        return [(CLUSTER, "=", settings)]
    out = []
    for item in [w.strip() for w in text.split(",") if w.strip()]:
        if item == REMOTE:
            out.append((CLUSTER, "=", REMOTE_SPEC.partition(":")[2]))
            continue
        if item == SSK:
            out.append((CLUSTER, "=", SSK_SPEC.partition(":")[2]))
            continue
        if item == ZFS:
            out.append((ZFS, "=", "1"))
            continue
        if item in _WORD_NEEDS:
            key, value = _WORD_NEEDS[item]
            out.append((key, "=", value))
            continue
        m = _NEED_RE.match(item)
        if not m or (m.group(1) == "disk") == m.group(3).isdigit():
            raise ShapeError(
                f"need {item!r}: want mem>=MIB, mdts>=N, osts>=N, numa>=N, "
                f"disk>=SIZE (or <= for any of them), remote, ssk, zfs, "
                f"mgs, cgroup1, rdma or a cluster SPEC"
            )
        out.append((m.group(1), m.group(2), m.group(3)))
    return out


def subtest_shape(
    suite: str,
    test: str,
    name: str,
    shapes: dict[str, dict[str, Any]],
    *,
    items: list[tuple[str, str, str]] | None = None,
    mdts: int = 0,
) -> str | None:
    """The shape a single-VM subtest's need in SUBTEST_NEEDS puts it on,
    or failing one, the *mdts* its scripts ask for (suite_mdts), added
    to *shapes* when new; None when it has none, or its shape already
    meets it.  A cluster takes only the memory and disk floors, on each
    node.  A memory floor at or above the shape's memory still gives
    *name* back, so the subtest runs in a job of its own on a fresh VM."""
    table = SUBTEST_NEEDS.get(suite, {})
    if items is None:
        items = parse_need(table.get(test, ""))
    if shapes[name]["kind"] != SINGLE:
        items = [i for i in items if i[0] in ("mem", "disk") and i[1] == ">="]
    elif not items and test not in table and 2 < mdts <= MAX_MDTS:
        items = parse_need(MDT_NEED)
    if not items:
        return None
    fit = fit_need(name, items, shapes)
    if fit is None and any(
        k == "mem"
        and op == ">="
        and int(v) + kdump_mem() >= int(shapes[name]["mem"])
        for k, op, v in items
    ):
        return name
    return fit


def memory_floor(suite: str, test: str) -> bool:
    """Does SUBTEST_NEEDS give the subtest a memory floor (mem>=)?"""
    need = SUBTEST_NEEDS.get(suite, {}).get(test)
    return need is not None and any(
        k == "mem" and op == ">=" for k, op, _ in parse_need(need)
    )


def fit_need(
    name: str,
    need: list[tuple[str, str, str]],
    shapes: dict[str, dict[str, Any]],
) -> str | None:
    """A copy of single shape *name* that meets *need*, by the name of a
    shape in *shapes* with the same settings if there is one; None when
    *name* meets it already."""
    shape = shapes[name]
    want = dict(shape)
    parts = []
    for key, op, value in need:
        if key == CLUSTER:
            continue
        if key == ZFS:
            if not want.get(ZFS):
                set_zfs(want)
                parts.append(ZFS)
            continue
        if op == "=":
            if not want.get(key):
                want[key] = 1
                parts.append(key)
            continue
        have = _need_value(key, want[key])
        bound = _need_value(key, value)
        if key == "mem":
            bound += kdump_mem()
        if (op == ">=" and have < bound) or (op == "<=" and have > bound):
            want[key] = (
                bound
                if key == "mem"
                else (int(value) if key in _INT else value.upper())
            )
            parts.append(f"{key}{value.lower()}")
    for key, _, settings in need:
        if key != CLUSTER:
            continue
        # Settings the spec leaves out come from the single VM: its
        # MDTs and OSTs go on each MDS and OSS host.
        named = {w.partition("=")[0] for w in settings.split(",") if w}
        cluster = parse(f"{CLUSTER}:{settings}", {})
        for k in (
            "vcpus",
            "mdts",
            "osts",
            "nics",
            "slow",
            "target",
            "variant",
            "disk",
            ZFS,
            RDMA,
        ):
            if k not in named and (k != "disk" or want.get("disk")):
                cluster[k] = want.get(k, 0)
        want = cluster
        if settings == REMOTE_SPEC.partition(":")[2]:
            parts.append(REMOTE)
        elif settings == SSK_SPEC.partition(":")[2]:
            parts.append(SSK)
        else:
            slug = re.sub(r"[^a-z0-9-]+", "", settings.replace(",", "-"))
            parts.append(slug or CLUSTER)
    if not parts:
        return None
    return register_shape(shapes, f"{name}-{'-'.join(parts)}", want)


def suite_env(suite: str, env: list[str]) -> list[str]:
    """*env* after the SUITE_ENV settings of *suite* it does not make."""
    have = {e.partition("=")[0] for e in env}
    return [
        e for e in SUITE_ENV.get(suite, ()) if e.partition("=")[0] not in have
    ] + env


def suite_shape(
    suite: str, shapes: dict[str, dict[str, Any]], cfg: dict[str, Any]
) -> str | None:
    """The name of the shape SUITE_SHAPE gives *suite*, added to *shapes*
    when new, or None."""
    spec = SUITE_SHAPE.get(suite)
    if spec is None:
        return None
    kind, _, settings = spec.partition(":")
    slug = re.sub(r"[^a-z0-9-]+", "", settings.lower().replace(",", "-"))
    name = f"{kind}-{slug}" if slug else kind
    return register_shape(shapes, name, parse(spec, cfg))


def register_shape(
    shapes: dict[str, dict[str, Any]], stem: str, want: dict[str, Any]
) -> str:
    """Reuse an identical shape, or add it with a unique name."""
    for other, spec in shapes.items():
        if spec == want:
            return other
    out = stem
    n = 1
    while shapes.setdefault(out, want) != want:
        n += 1
        out = f"{stem}-{n}"
    return out


def _fit_memory(
    name: str, floor: int, shapes: dict[str, dict[str, Any]]
) -> str:
    if shapes[name]["kind"] != SINGLE:
        return name
    return fit_need(name, [("mem", ">=", str(floor))], shapes) or name


def tag(shape: dict[str, Any], cfg: dict[str, Any] | None = None) -> str:
    """What keys a shape's timings: the kind, and the layout settings
    that differ from the kind's default, which for a single VM is the
    queue's own (*cfg*): '' for that VM, whose timings are the ones
    every older store holds."""
    kind = str(shape["kind"])
    base = single_default(cfg or {}) if kind == SINGLE else CLUSTER_DEFAULT
    # A queue's --slow is on every shape, and those times are not CI's.
    base = {**base, "slow": 0}
    diff = [
        f"{k}={shape[k]}"
        for k in _LAYOUT[kind]
        if str(shape.get(k, base.get(k))) != str(base.get(k))
    ]
    if kind == SINGLE and not diff:
        return ""
    return kind + (":" + ",".join(diff) if diff else "")


def store_key(fstype: str, shape_tag: str) -> str:
    return f"{fstype}@{shape_tag}" if shape_tag else fstype


def timings_key(
    shape: dict[str, Any], cfg: dict[str, Any], fstype: str = ""
) -> str:
    """Where the times of a run on *shape* are in the timing store: a
    plan looks where the runs before it put theirs.  *cfg* is the
    queue's, empty for a VM of the user's own.  *fstype* is what the run
    itself reports, for a shape that does not say."""
    if cfg.get("zfs"):
        fstype = "zfs" if on_zfs(cfg, shape) else "ldiskfs"
    elif shape.get("zfs") or shape.get("mdt_fs"):
        # Its tag has the backends.
        fstype = "ldiskfs"
    return store_key(fstype or "ldiskfs", tag(shape, cfg))


def node_specs(name: str, shape: dict[str, Any]) -> list[str]:
    """`ltvm cluster create` node specs for cluster *name*."""
    return [node.create_spec() for node in cluster_nodes(name, shape)]


def run_node(name: str, shape: dict[str, Any]) -> str:
    """The node of cluster *name* that the suites run on."""
    role = shape.get("run_from") or "c1"
    if role != "c1" and shape["servers"] == "combined":
        role = "srv"
    return f"{name}-{role}"


def _check_run_from(spec: str, out: dict[str, Any]) -> None:
    where = out["run_from"]
    if not where:
        return
    combined = out["servers"] == "combined"
    nodes = ["mds1"] if combined else []
    if not combined:
        nodes += [f"mds{i}" for i in range(1, out["mds"] + 1)]
        nodes += [f"oss{i}" for i in range(1, out["oss"] + 1)]
    if out["mgs"] == "separate":
        nodes.append("mgs")
    if where not in nodes:
        raise ShapeError(
            f"shape {spec!r}: run_from is one of its servers: "
            f"{', '.join(nodes)}"
        )
    why = None
    if out["ssk"] or out["krb5"]:
        why = "its mount is over 0@lo, which has no security flavor"
    elif out["interop"]:
        why = "an interop queue's suites are the clients' tree's"
    elif where[:3] in out["failover"].split("+"):
        why = "a failover of that node would stop the suite"
    if why:
        raise ShapeError(f"shape {spec!r}: run_from={where}: {why}")


def cluster_nodes(name: str, shape: dict[str, Any]) -> list[ClusterNode]:
    """The nodes passed to cluster create, before it adds failover partners."""
    nodes = []
    mgs = shape["mgs"]
    if mgs == "separate":
        nodes.append(ClusterNode(f"{name}-mgs", ["mgs"]))
    if shape.get("servers") == "combined":
        roles = ["mds", "oss"] if mgs == "separate" else ["mgs", "mds", "oss"]
        nodes.append(
            ClusterNode(f"{name}-srv", roles, shape["mdts"], shape["osts"])
        )
    else:
        for i in range(1, shape["mds"] + 1):
            roles = (
                ["mgs", "mds"]
                if i == 1 and mgs in ("combined", "disk")
                else ["mds"]
            )
            nodes.append(
                ClusterNode(f"{name}-mds{i}", roles, mdt_disks=shape["mdts"])
            )
        for i in range(1, shape["oss"] + 1):
            roles = ["mgs", "oss"] if i == 1 and mgs == "oss" else ["oss"]
            nodes.append(
                ClusterNode(f"{name}-oss{i}", roles, ost_disks=shape["osts"])
            )
    for node in nodes:
        node.mgt_disk = node.is_mgs and mgs == "disk"
        if shape.get("run_from") and node.name == run_node(name, shape):
            node.roles.append("client")
    for i in range(1, shape["clients"] + 1):
        nodes.append(ClusterNode(f"{name}-c{i}", ["client"]))
    return nodes


def layout_args(shape: dict[str, Any]) -> list[str]:
    """`ltvm cluster create` options for what the node specs cannot say."""
    return ["--mgt-disk"] if shape["mgs"] == "disk" else []


def server_nodes(name: str, shape: dict[str, Any]) -> list[tuple[str, str]]:
    """The nodes of cluster *name* that hold a server role, each with the
    role its build goes by: mds, oss, mgs, or server for the MDS and OSS
    on one host.  Failover partners take their primary's build, so they
    are left out."""
    out = []
    for node in cluster_nodes(name, shape):
        roles = [r for r in SERVER_ROLES if r in node.roles]
        if {"mds", "oss"} <= set(roles):
            roles = ["server"]
        if roles:
            out.append((node.name, roles[0]))
    return out


def own_build(
    shape: dict[str, Any], role: str, interop: dict[str, Any] | None = None
) -> dict[str, str]:
    """The target, kernel and variant that nodes of a server *role* have
    of their own, by the shape or an interop queue's options.  A role
    with its own target leaves out server_kernel and server_variant,
    which name things of another."""
    given = {
        **{k: shape.get(k) for k in ROLE_BUILDS},
        **{k: v for k, v in (interop or {}).items() if k in ROLE_BUILDS and v},
    }
    out = {w: given.get(f"{role}_{w}") for w in BUILD}
    for w in BUILD:
        if not out[w] and (w == "target" or not given.get(f"{role}_target")):
            out[w] = given.get(f"server_{w}")
    return {w: str(v) for w, v in out.items() if v}


def role_tree(
    interop: dict[str, Any], role: str, client_tree: str | Path
) -> Path:
    """The Lustre tree that nodes of a server *role* run in an interop
    queue."""
    return Path(
        interop.get(f"{role}_tree") or interop.get("server_tree") or client_tree
    )


def tree_nodes(
    name: str, shape: dict[str, Any], interop: dict[str, Any], client_tree: str
) -> list[tuple[str, list[str], bool]]:
    """Which nodes of cluster *name* run which tree, the clients' last,
    and whether a server is among them.  A failover partner runs its
    primary's."""
    trees = {
        node: str(role_tree(interop, role, client_tree))
        for node, role in server_nodes(name, shape)
    }
    for pair in failover_pairs(name, shape):
        partner, _, primary = pair.partition("=")
        trees[partner] = trees[primary]
    out: dict[str, list[str]] = {t: [] for t in trees.values()}
    # Last, where a server runs it too.
    out[client_tree] = out.pop(client_tree, [])
    for node in node_names(name, shape):
        out[trees.get(node, client_tree)].append(node)
    return [(t, ns, any(n in trees for n in ns)) for t, ns in out.items()]


def variant_of(shape: dict[str, Any]) -> str:
    """The image variant of a single VM or a cluster's clients."""
    if shape.get("selinux"):
        return SELINUX_VARIANT
    return str(shape.get("variant") or "base")


def guest_build(
    cfg: dict[str, Any], shape: dict[str, Any]
) -> tuple[str | None, str | None, str]:
    target = shape.get("target") or cfg.get("target")
    same = (target or DEFAULT_TARGET) == (cfg.get("target") or DEFAULT_TARGET)
    return target, cfg.get("kernel") if same else None, variant_of(shape)


def guests(
    cfg: dict[str, Any], shape: dict[str, Any]
) -> dict[str, tuple[str | None, str | None, str]]:
    """What each kind of node of a machine of *shape* boots, as (target,
    kernel, variant), None for ltvm's or the target's default: "client"
    for a single VM and a cluster's clients, then the server roles."""
    target, kernel, variant = guest_build(cfg, shape)
    out = {"client": (target, kernel, variant)}
    if shape["kind"] == SINGLE:
        return out
    # Cluster-wide, so also the servers' of the same target.
    common = str(shape.get("variant") or "base")
    for _, role in server_nodes("x", shape):
        own = own_build(shape, role, cfg.get("interop"))
        if own.get("target", target) != target:
            out[role] = (
                own["target"],
                own.get("kernel"),
                own.get("variant", "base"),
            )
        else:
            out[role] = (
                target,
                own.get("kernel", kernel),
                own.get("variant", common),
            )
    return out


def mixed_builds(cfg: dict[str, Any], shape: dict[str, Any]) -> bool:
    """Do the nodes of a machine of *shape* need more than one Lustre
    build or image?"""
    return bool(cfg.get("interop")) or any(
        shape.get(k) for k in ("selinux", *ROLE_BUILDS)
    )


def deploy_args(shape: dict[str, Any]) -> list[str]:
    """`ltvm cluster deploy` options for a cluster of *shape*."""
    out: list[str] = []
    placement = shape.get("mdt_placement") or CLUSTER_DEFAULT["mdt_placement"]
    if placement != CLUSTER_DEFAULT["mdt_placement"]:
        out += ["--mdt-placement", str(placement)]
    if shape.get("ipv6"):
        out += ["--ip-family", "ipv6"]
    return out


def backend_args(cfg: dict[str, Any], shape: dict[str, Any]) -> list[str]:
    """`ltvm cluster deploy` options for the backends of a cluster."""
    have = backends(cfg, shape)
    mdt = have.pop("mdt")
    if shape["mgs"] == "combined":
        del have["mgt"]
    own = [f"--{r}-fstype={fs}" for r, fs in have.items() if fs != mdt]
    if own or mdt == "wbcfs":
        return ["--fstype", mdt, *own]
    return ["--zfs"] if mdt == ZFS else []


def failover_pairs(name: str, shape: dict[str, Any]) -> list[str]:
    """`--failover PARTNER=PRIMARY` values."""
    out = []
    for role in [r for r in str(shape.get("failover") or "").split("+") if r]:
        for i in range(1, int(shape[role]) + 1):
            out.append(f"{name}-{role}{i}f={name}-{role}{i}")
    return out


def node_names(name: str, shape: dict[str, Any]) -> list[str]:
    """Every VM a cluster of *shape* named *name* is made of."""
    if shape["kind"] == SINGLE:
        return [name]
    nodes = [node.name for node in cluster_nodes(name, shape)]
    return nodes + [p.split("=")[0] for p in failover_pairs(name, shape)]


def size(shape: dict[str, Any]) -> tuple[int, int, int]:
    """(nodes, vCPUs, MB) the shape takes in all."""
    n = len(node_names("x", shape))
    return n, n * int(shape["vcpus"]), n * int(shape["mem"])


def nic_args(shape: dict[str, Any]) -> list[str]:
    """`--nic` options for each node of *shape*: none for one LNet
    interface (eth0), else that many tcp NICs on tcp0.  An ipv6 shape
    always has one: eth0 carries no IPv6 address."""
    n = int(shape.get("nics") or 1)
    if n > 1 or shape.get("ipv6"):
        return ["--nic", "tcp:net=tcp0"] * n
    return []


# systemd puts the memory controller on cgroup v1 with these (el9 and
# later boot on v2; systemd 256 and 257 need the last to agree).
CGROUP1_KERNEL_ARGS = (
    "systemd.unified_cgroup_hierarchy=0 "
    "systemd.legacy_systemd_cgroup_controller=1 "
    "SYSTEMD_CGROUP_ENABLE_LEGACY_FORCE=1"
)


def device_args(shape: dict[str, Any]) -> list[str]:
    """Create options for the NUMA nodes, boot arguments and RDMA device
    of a machine of *shape*."""
    out: list[str] = []
    if int(shape.get("numa") or 1) > 1:
        out.append(f"--numa-nodes={shape['numa']}")
    if shape.get("cgroup1"):
        out.append(f"--kernel-args={CGROUP1_KERNEL_ARGS}")
    if shape.get(RDMA):
        out.append("--shmrdma")
    return out


SELINUX_VARIANT = "selinux"


def build_args(
    name: str, shape: dict[str, Any], interop: dict[str, Any] | None = None
) -> list[str]:
    """Create options for what the nodes of a machine of *shape* named
    *name* boot beyond its target and kernel: the variant, and the server
    nodes' own target, kernel and variant.  selinux=1 is a cluster's
    clients alone, as in Autotest."""
    if shape["kind"] == SINGLE:
        variant = variant_of(shape)
        return ["--variant", variant] if variant != "base" else []
    out = ["--variant", shape["variant"]] if shape.get("variant") else []
    if shape.get("selinux"):
        for client in cluster_nodes(name, shape):
            if client.roles == ["client"]:
                out += ["--node-variant", f"{client.name}={SELINUX_VARIANT}"]
    for node, role in server_nodes(name, shape):
        for what, value in own_build(shape, role, interop).items():
            out += [f"--node-{what}", f"{node}={value}"]
    return out


def env(shape: dict[str, Any]) -> list[str]:
    """What a job on *shape* adds to auster's environment."""
    out = single_env(shape)
    if shape.get("ssk"):
        out.append("SHARED_KEY=true")
    return out


def single_disks(shape: dict[str, Any]) -> tuple[int, int]:
    """(MDT-slot, OST-slot) disks a single VM of *shape* is made with:
    its MDTs and OSTs, and the MGT and fs2 disks after them."""
    fs2 = int(shape.get("fs2") or 0)
    mdt = shape["mdts"] + int(shape.get("mgs") or 0) + fs2
    return mdt, shape["osts"] + 2 * fs2


def base_spec(shape: dict[str, Any]) -> dict[str, Any]:
    """The VM a base fork template of *shape* is made from: its node with
    the most disks any shape uses.  All are blank and of one size, and a
    shape takes the first single_disks() of them, so its targets have the
    device names of an ordinary VM."""
    return {
        **shape,
        "mdts": MAX_MDTS,
        "osts": BASE_OSTS,
        "mgs": 1,
        "fs2": 1,
        "slow": 0,
        "disk": "",
    }


def single_env(shape: dict[str, Any]) -> list[str]:
    """What a job on a single VM of *shape* adds to auster's
    environment.  Deploy counts every disk as a target: vda is the
    root, then the MDT-slot disks, then the OST-slot ones.  A separate
    MGT is the MDT-slot disk after the MDTs and fs2mds the one after
    that; fs2ost and fs3ost are the last two OST-slot disks.  The job
    sets the target counts back to the shape's and names those disks."""
    if shape["kind"] != SINGLE:
        return []
    mgs = int(shape.get("mgs") or 0)
    fs2 = int(shape.get("fs2") or 0)
    if not mgs and not fs2:
        return []

    def dev(n: int) -> str:
        return f"/dev/vd{chr(ord('a') + n)}"

    mdts, osts = shape["mdts"], shape["osts"]
    out = [f"MDSCOUNT={mdts}"]
    if mgs:
        out.append(f"MGSDEV={dev(mdts + 1)}")
    if fs2:
        last_mdt = single_disks(shape)[0]
        # conf-sanity can remove the device for an extra primary OST.
        out += [
            f"OSTCOUNT={osts}",
            f"ost{osts + 1}_dev=/tmp/ltvm-ost{osts + 1}",
            f"ost{osts + 2}_dev=/tmp/ltvm-ost{osts + 2}",
            f"fs2mds_DEV={dev(last_mdt)}",
            f"fs2ost_DEV={dev(last_mdt + osts + 1)}",
            f"fs3ost_DEV={dev(last_mdt + osts + 2)}",
        ]
    return out


def describe(shape: dict[str, Any]) -> str:
    n, vcpus, mem = size(shape)
    extra = f", NVMe PI {shape['ost_pi']}" if shape.get("ost_pi") else ""
    if int(shape.get("nics") or 1) > 1:
        extra += f", {shape['nics']} LNet NICs"
    if shape.get("slow"):
        extra += ", SLOW=yes"
    if shape.get("ipv6"):
        extra += ", IPv6 NIDs"
    if shape.get("selinux"):
        extra += (
            ", SELinux enforcing"
            if shape["kind"] == SINGLE
            else ", SELinux-enforcing clients"
        )
    if shape.get("ssk"):
        extra += ", SHARED_KEY=true"
    if shape.get("krb5"):
        extra += ", Kerberos"
    if int(shape.get("numa") or 1) > 1:
        extra += f", {shape['numa']} NUMA nodes"
    if shape.get("cgroup1"):
        extra += ", cgroup v1"
    if shape.get(RDMA):
        extra += ", o2ib on shmrdma"
    if shape.get("zfs"):
        extra += ", ZFS" if shape["zfs"] == 1 else ", ldiskfs"
    if shape.get("run_from"):
        extra += f", run from {shape['run_from']}"
    for role, what in (("mdt", "MDTs"), ("ost", "OSTs"), ("mgt", "MGT")):
        if shape.get(f"{role}_fs"):
            extra += f", {what} on {shape[f'{role}_fs']}"
    if shape.get("target"):
        extra += f", {shape['target']}"
    if shape.get("variant"):
        extra += f", {shape['variant']} image"
    for role, what in (
        ("server", "servers"),
        ("mds", "MDS"),
        ("oss", "OSS"),
        ("mgs", "MGS"),
    ):
        own = [str(shape.get(f"{role}_{w}") or "") for w in BUILD]
        if any(own):
            extra += f", {what} on {' '.join(filter(None, own))}"
    if shape.get("interop"):
        extra += f", interop {shape['interop']}"
    if shape["kind"] == SINGLE:
        mgt = " + MGT" if shape.get("mgs") else ""
        fs2 = " + fs2 disks" if shape.get("fs2") else ""
        return (
            f"1 VM, {vcpus} vCPU, {mem} MB, {shape['mdts']} MDT{mgt}, "
            f"{shape['osts']} OST{fs2}{extra}"
        )
    if shape.get("servers") == "combined":
        parts = [
            f"1 server x {shape['mdts']} MDT + {shape['osts']} OST",
            f"{shape['clients']} client{'s' if shape['clients'] > 1 else ''}",
        ]
    else:
        parts = [
            f"{shape['mds']} MDS x {shape['mdts']} MDT",
            f"{shape['oss']} OSS x {shape['osts']} OST",
            f"{shape['clients']} clients",
        ]
    if shape["mgs"] == "disk":
        parts.append("MGT on its own disk")
    elif shape["mgs"] != "combined":
        parts.append(f"MGS {shape['mgs']}")
    if shape.get("failover"):
        parts.append(f"failover {shape['failover']}")
    if shape["mds"] > 1 and shape.get("mdt_placement") == "consecutive":
        parts.append("MDTs consecutive")
    return f"{n} VMs ({', '.join(parts)}), {vcpus} vCPU, {mem} MB{extra}"
