"""Deploying Lustre to the nodes of a cluster, or to a single VM.

`ltvm deploy-lustre` and `ltvm cluster deploy` are both run() here.  It
decides which Lustre each node is to run (a source tree, the one that
`ltvm target fetch` unpacked, or the one in the node's image), builds a
tree whose staging is stale, checks that it fits the node's kernel, sends
it and records it, once for the nodes that share a build.  A single VM is a
cluster of one node (vm_state.load_nodes), so a check or a step added here
is there for both.  The few places that ask which of the two they have say
why.

deploy.deploy_to_vm() changes one guest, vm_cluster._configure_cluster()
makes several nodes one cluster, and lustre_mount does what comes after.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NoReturn

from . import (
    artifact_lock,
    e2fsprogs,
    fast_copy,
    local_sh,
    lustre_build,
    lustre_mount,
    setup_source,
    staging_sources,
    vm_claim,
    vm_cluster,
    vm_fork,
    zfs_build,
)
from .cli.util import _cli_attr, _stdout_to_stderr
from .deploy import (
    deploy_to_vm,
    fits_kernel,
    parse_zfs_arc_max,
    read_local_sh,
    step_timeout,
    targets_unformatted,
    unmount_clients,
)
from .deploy_options import DEPLOY_OPTIONS, IMAGE_WHITEOUTS, given
from .kernel_fit import snapshot_mismatch, staging_mismatch
from .lustre_build import _stamp_suffix, read_staging_meta
from .lustre_version import version_warning
from .paths import load_meta_safe
from .processes import die
from .target_config import TargetConfig
from .vm_state import (
    ClusterInfo,
    ClusterNode,
    CommandError,
    VMInfo,
    VMNotFound,
    load_nodes,
)


def run(name: str, kind: str, args: argparse.Namespace) -> int:
    """Deploy to *name*, a *kind* of "vm" or "cluster", as *args* ask."""
    a = given(args)
    if a.image_lustre:
        _refuse_with_image(a)
    c = load_nodes(name, kind)
    _refuse_on_a_node(c, a)
    warp = lustre_mount.before_deploy(c, a)
    tree = _Tree(None, False) if a.image_lustre else _tree(a, c)
    nodes = c.get_nodes()
    vm_claim.require_all([n.name for n in nodes], "deploy to")
    which, chosen = _chosen(c, a, nodes)
    names = sorted({n.name for n in chosen})
    try:
        # Before the build, not after it: deploy_to_vm would refuse these.
        vm_claim.require_no_deploy(names)
        for n in nodes:
            vm_claim.auto_claim(n.name, str(tree.path) if tree.first else None)
    except vm_claim.ClaimError as e:
        die(str(e))
    guests = {
        # Only a build needs its variant to be one that is still there.
        n.name: _guest(c, n.name, a, n in chosen and not a.image_lustre)
        for n in nodes
    }
    families = {name: g.os_family for name, g in guests.items()}
    os_family = vm_cluster._cluster_os_family(families)
    recorded = replace(c)
    learn(c, os_family, a)
    # Before the build too: an MGS that cannot name its NID.  A VM's stock
    # cfg/local.sh can, but for IPv6, and deploy_to_vm() asks it again.
    ip_family = a.ip_family or c.ip_family or "ipv4"
    lnet = None
    if not c.single or ip_family == "ipv6":
        lnet = vm_cluster.probe_mgs_lnet(c, ip_family)

    what = f"{'VM' if c.single else 'cluster'} {c.name!r}"
    builds: list[_Build] = []
    versions: dict[str, str] = {}
    if a.image_lustre:
        _say(
            a,
            f"=== Configuring {what} to run its images' Lustre (nothing "
            f"built or installed) ===",
        )
        hosts = {name: g.vm.ssh_host for name, g in guests.items()}
        versions = vm_cluster.image_lustre_versions(c, nodes, hosts, families)
        for n in nodes:
            roles = "+".join(n.roles)
            _say(a, f"    {n.name:<20} {versions[n.name]}  ({roles})")
    else:
        builds = _builds(a, [guests[n.name] for n in chosen], tree)
        _say(a, f"=== Deploying to {what} ===")
        for source in dict.fromkeys(b.source_name for b in builds):
            _say(a, f"    Build: {source}")
        if kept := [n.name for n in nodes if n.name not in names]:
            _say(
                a,
                f"    {which} only: {', '.join(names)}; leaving "
                f"{', '.join(kept)} as they are",
            )
    o = _options(c, a, chosen)
    _prepare(a, o, builds)

    # The deployed nodes stay locked until their cluster block and the
    # cluster's record are written: a snapshot between the two would save
    # the new Lustre under the old record.  A mount is on every node,
    # whichever were deployed to, and real NIDs are set on every node.
    everywhere = a.mount or a.real_nids is not None or a.image_lustre
    with (
        _stdout_to_stderr(a.json),
        lustre_mount.working_on(c, "deploy", None if everywhere else names),
        # One connection to each node for all of it, up to the mount.
        fast_copy.sessions(
            [guests[name].vm.ssh_host for name in names], step_timeout()
        ) as close_sessions,
    ):
        shipments = _ship(c, a, o, builds)
        if not c.single:
            vm_cluster._configure_cluster(
                c,
                nodes,
                families,
                os_family,
                fstype=o.fstype or "ldiskfs",
                fstypes=o.fstypes,
                lnet=lnet,
                ip_family=ip_family,
                ost_count=a.ost_count,
                mdt_placement=a.mdt_placement,
                prune=not a.userspace_only,
                ram_osts=a.ram_osts or 0,
                ram_ost_size_gb=a.ram_ost_size,
                ram_mdt=bool(a.ram_mdt),
                was=recorded,
            )
        _say_done(c, a, versions)
        close_sessions()
        lustre_mount.after_deploy(c, a, os_family, warp)
    if a.json:
        doc = _document(c, a, o, builds, shipments, versions)
        if warp and warp.ran:
            doc["timewarp"] = warp.record()
        print(json.dumps(doc, indent=2))
    return 0


def _say(a: argparse.Namespace, text: str) -> None:
    """Print progress, which --json leaves out."""
    if not a.json:
        print(text, flush=True)


# -- what was asked for ---------------------------------------------------


def learn(c: ClusterInfo, os_family: str, a: argparse.Namespace) -> None:
    """Give *c* the settings that its cfg/local.sh has, but for those that
    *a* changes.

    A cluster's record has them, unless its last deploy was by an ltvm that
    did not record the backend.  One that does not know `ram` leaves it
    there when it puts the OSTs in files again.  A VM's file is always
    looked at, as what somebody put there stays over a deploy.
    """
    if c.fstype and not (c.single or c.ram):
        return
    given = {
        "ost_count": a.ost_count is not None or a.ram_osts,
        "fstype": a.fstype,
        "fstypes": a.fstype,
        "ip_family": a.ip_family,
    }
    node = c.local_node().name
    try:
        text = read_local_sh(VMInfo.load(node).ssh_host, os_family)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        lustre_mount.require_up(c, [node])
        die(f"{node}: cannot tell what its last deploy set: {e}")
    local_sh.take_over(c, text, [k for k, v in given.items() if v])


def _refuse_on_a_node(c: ClusterInfo, a: argparse.Namespace) -> None:
    """Refuse the settings that a cluster's nodes share for one of them
    alone: the cluster's block in its cfg/local.sh has them."""
    for name in ("ip_family", "mdt_fstype", "ost_fstype", "mgt_fstype"):
        value = getattr(a, name)
        if value and (cluster := lustre_mount.whole(c)) is not c:
            option = f"--{name.replace('_', '-')}"
            die(
                f"{c.name} is a node of cluster {cluster.name}, and {option} "
                f"is for all of its nodes: give it with {cluster.name}, as in "
                f"`ltvm cluster deploy {cluster.name} {option} {value}`"
            )


def _refuse_with_image(a: argparse.Namespace) -> None:
    """Refuse the options that --image-lustre would have to ignore."""
    for option in DEPLOY_OPTIONS:
        value = getattr(a, option.name)
        if value in (None, False, option.default):
            continue
        if option.name in IMAGE_WHITEOUTS:
            why = IMAGE_WHITEOUTS[option.name]
            die(f"--image-lustre {why}; drop {option.flags[-1]}")
        if option.name.endswith("fstype") and value != "ldiskfs":
            die(f"--image-lustre {IMAGE_WHITEOUTS['zfs']}")


@dataclass(frozen=True)
class _Tree:
    """The source tree to deploy, or None, and whether it comes before a
    Lustre that `ltvm target fetch` unpacked."""

    path: Path | None
    first: bool


def _tree(a: argparse.Namespace, c: ClusterInfo) -> _Tree:
    """The tree that --lustre-tree names, or else the current directory if
    it is one.  Before that a VM's deploy takes the fetched Lustre, and a
    cluster's does not: each has always had its own order, and the other
    one would deploy another Lustre than the same command did before."""
    path = Path(a.lustre_tree or ".").expanduser().resolve()
    lacks = [f for f in lustre_build.TREE_MARKERS if not (path / f).exists()]
    if a.lustre_tree is None:
        return _Tree(None if lacks else path, not (lacks or c.single))
    if not path.is_dir():
        die(f"--lustre-tree: {str(path)!r} is not a directory")
    if lacks:
        die(
            f"--lustre-tree: {str(path)!r} does not look like a Lustre "
            f"source tree (missing: {', '.join(lacks)})"
        )
    return _Tree(path, True)


def _chosen(
    c: ClusterInfo, a: argparse.Namespace, nodes: list[ClusterNode]
) -> tuple[str, list[ClusterNode]]:
    """The nodes to build for and deploy to, and what --server-only,
    --client-only or --node calls them.

    The rest of the cluster keeps the Lustre it has, which is how one
    cluster runs two trees (2.15 servers under a master client): every
    node still gets the cluster's local.sh, /etc/hosts and pdsh.
    """
    named = a.only_nodes or []
    if bool(a.server_only) + bool(a.client_only) + bool(named) > 1:
        die("--server-only, --client-only and --node exclude each other")
    which, chosen = "Nodes", nodes
    if a.server_only:
        which, chosen = "Servers", [n for n in nodes if n.is_server]
    elif a.client_only:
        # A node that is also a server would lose its server build.
        pure = [n for n in nodes if n.is_client and not n.is_server]
        which, chosen = "Clients", pure
    elif named:
        if unknown := sorted(set(named) - {n.name for n in nodes}):
            die(f"cluster {c.name!r} has no node {', '.join(unknown)}")
        chosen = [n for n in nodes if n.name in named]
    if not chosen:
        die(
            f"cluster {c.name!r} has no "
            f"{'server' if a.server_only else 'client-only'} nodes to deploy to"
        )
    return which, chosen


@dataclass(frozen=True)
class _Options:
    """A deploy's options, checked against its nodes.

    *fstypes* gives the backend of each kind of target whose backend is
    not *fstype*, and *new_backends* is whether an option named any.
    *on_zfs*, whether any target's is ZFS, is None if that is not known.
    *want_zfs* is whether the Lustre has to be built with ZFS and bring it.
    """

    fstype: str
    fstypes: dict[str, str]
    new_backends: bool
    on_zfs: bool | None
    want_zfs: bool
    zfs_version: str | None
    zfs_source: str | None
    zfs_arc_max: str | None
    e2fsprogs: str | None


def _options(
    c: ClusterInfo,
    a: argparse.Namespace,
    chosen: list[ClusterNode],
) -> _Options:
    """Check *a*, with what the record keeps for the options that were not
    given."""
    if a.zfs_source and a.zfs_version:
        die("pass --zfs-version or --zfs-source, not both")
    zfs_version, zfs_source = a.zfs_version, None
    if a.zfs_source:
        zfs_source = str(Path(a.zfs_source).expanduser().resolve())
        # What a build from it records, to judge the staging by.
        zfs_version = zfs_build.source_label(Path(zfs_source))
    arc_max = a.zfs_arc_max
    if arc_max is not None:
        try:
            arc_max = parse_zfs_arc_max(arc_max)
        except ValueError as e:
            die(f"--zfs-arc-max: {e}")
    e2fs = e2fsprogs.check(a.e2fsprogs) if a.e2fsprogs else None
    # --zfs on a deploy means "run on ZFS" unless --fstype says otherwise:
    # the one case for `--zfs --fstype ldiskfs` is to have ZFS there and
    # stay on ldiskfs for now.
    ship_zfs = bool(a.zfs or a.dkms or a.zfs_version or a.zfs_source)
    if ship_zfs and a.userspace_only:
        die(
            "--zfs and --userspace-only are incompatible: a userspace-only "
            "deploy ships no kernel modules (--fstype zfs alone keeps a VM "
            "or a cluster that already has ZFS on it)"
        )
    to_servers = any(n.is_server for n in chosen)
    if ship_zfs and not to_servers:
        die(
            "--zfs ships ZFS for the servers' targets, and "
            f"{'--client-only' if a.client_only else '--node'} deploys "
            "to no server"
        )
    fstype = a.fstype
    if ship_zfs and fstype is None:
        fstype = "zfs"
    if a.image_lustre:
        fstype = "ldiskfs"
    new = bool(fstype or a.mdt_fstype or a.ost_fstype or a.mgt_fstype)
    fstype, fstypes = vm_cluster._backends(a, c, fstype)
    on_zfs = "zfs" in (fstype, *fstypes.values())
    if (
        fstypes.get("ost", fstype) != "ldiskfs" or a.ost_count or a.ram_osts
    ) and any(VMInfo.load(oss.name).ost_pi for oss in c.oss_nodes()):
        whose = "VM" if c.single else "cluster"
        die(f"--ost-pi requires ldiskfs and the {whose}'s configured OSTs")
    if a.ost_count is not None:
        if a.ost_count < 0:
            die("--ost-count must be 0 or more")
        if a.ram_osts:
            die("--ost-count and --ram-osts both set the OSTs; pass one")
    if a.ram_osts and a.ram_osts < 0:
        die("--ram-osts must be 0 or more")
    if (a.ost_count or a.ram_osts) and not c.oss_nodes():
        option = "--ram-osts" if a.ram_osts else "--ost-count"
        die(f"cluster {c.name!r} has no OSS node for {option}")
    if a.ram_osts and c.failover_partners():
        die("--ram-osts keeps an OST in its node's memory: no failover")
    return _Options(
        fstype=fstype,
        fstypes=fstypes,
        new_backends=new,
        # The cfg/local.sh of a VM that is a cluster's node is not its own.
        on_zfs=on_zfs if new or c.fstype or not c.single else None,
        # A pure client never mounts a ZFS target.
        want_zfs=ship_zfs
        or bool(on_zfs and not a.userspace_only and to_servers),
        zfs_version=zfs_version,
        zfs_source=zfs_source,
        zfs_arc_max=arc_max,
        e2fsprogs=e2fs,
    )


# -- which Lustre ---------------------------------------------------------


@dataclass(frozen=True)
class _Guest:
    """A VM and what it runs, which its Lustre has to be built for."""

    vm: VMInfo
    target: str
    # None for an old record that names no target.
    tc: TargetConfig | None

    @property
    def os_family(self) -> str:
        return self.tc.os_family if self.tc else "rhel"


def _guest(
    c: ClusterInfo, name: str, a: argparse.Namespace, with_variant: bool
) -> _Guest:
    try:
        vm = VMInfo.load(name)
    except VMNotFound as e:
        die(f"cluster {c.name!r}: cannot load node: {e}")
    target = a.target or vm.os_id
    if not target:
        return _Guest(vm, "", None)
    variant = vm.variant if with_variant else "base"
    try:
        tc = TargetConfig(target, arch=vm.arch, variant=variant)
        return _Guest(vm, target, tc)
    except ValueError as e:
        # Not another target instead: its modules would not load.
        raise CommandError(
            f"{name}: unknown target {target!r}: {e}",
            hint="Check `ltvm target list` for valid targets.",
        ) from e


@dataclass
class _Build:
    """VMs that run the same Lustre, and where that is."""

    target: str
    tc: TargetConfig
    kernel: str
    # The source tree, or the Lustre that `ltvm target fetch` unpacked, which
    # is a staging already and may be read-only.
    source: Path
    fetched: bool
    vms: list[VMInfo]
    # " for a, b", where other VMs get another one.
    which: str = ""

    @property
    def staging(self) -> Path:
        # In the tree, one for each kernel: two kernels' userland (usr/sbin
        # and the like) would overwrite each other.
        if self.fetched:
            return self.source
        vm = self.vms[0]
        return lustre_build.staging_path(
            self.source,
            self.target,
            arch=vm.arch,
            kernel=self.kernel,
            variant=vm.variant,
        )

    @property
    def source_name(self) -> str:
        if self.fetched:
            return f"the Lustre from `ltvm target fetch` for {self.kernel}"
        return str(self.source)


def _builds(
    a: argparse.Namespace, guests: list[_Guest], tree: _Tree
) -> list[_Build]:
    """The Lustre that *guests* are to run, one for each that differs.

    A cluster may mix targets (4 KiB page servers with a 16 KiB page
    client), and each VM needs modules for the kernel that it boots.
    """
    builds: dict[tuple[str, ...], _Build] = {}
    for g in guests:
        vm, tc = g.vm, g.tc
        if tc is None:
            raise CommandError(
                f"Cannot detect the target OS of VM {vm.name!r}: its record "
                f"names none",
                hint="Pass --target to deploy-lustre, or recreate it",
            )
        kernel = _kernel(a, vm, tc)
        key = (g.target, kernel, vm.arch, vm.variant)
        if key in builds:
            builds[key].vms.append(vm)
            continue
        fetched = None
        if not tree.first:
            fetched = fetched_snapshot(tc, kernel, vm.variant)
        source = fetched or tree.path
        if source is None:
            _nothing_to_deploy(vm, tc, kernel)
        builds[key] = _Build(
            g.target, tc, kernel, source, fetched is not None, [vm]
        )
    out = list(builds.values())
    for b in out:
        if len(out) > 1:
            b.which = f" for {', '.join(vm.name for vm in b.vms)}"
    return out


def _kernel(a: argparse.Namespace, vm: VMInfo, tc: TargetConfig) -> str:
    """The kernel that *vm* boots, or the target's default where its record
    does not say: modules for any other would not load."""
    booted = Path(vm.kernel).parent.name if vm.kernel else ""
    kernel = tc.resolve_kernel(booted or a.kernel)
    if booted and a.kernel and not f"{kernel}-".startswith(f"{a.kernel}-"):
        raise CommandError(
            f"{vm.name} boots kernel {kernel}, not {a.kernel}: modules for "
            f"another kernel would not load",
            hint="Drop --kernel, or create a VM with that kernel",
        )
    return kernel


def _nothing_to_deploy(vm: VMInfo, tc: TargetConfig, kernel: str) -> NoReturn:
    others = fetched_kernels(tc, vm.variant)
    bundles = (
        "the bundled Lustre from `ltvm target fetch` is for "
        f"{', '.join(others)} only"
        if others
        else "there is no bundled Lustre from `ltvm target fetch`"
    )
    raise CommandError(
        f"Nothing to deploy to {vm.name}: it boots {kernel}, {bundles}, and "
        f"no --lustre-tree was given (the current directory {Path.cwd()} is "
        f"not a Lustre source tree)",
        hint="Pass --lustre-tree <Lustre source tree> to build for this kernel"
        + (
            ", or create the VM with --kernel naming a kernel that has a "
            "bundled Lustre."
            if others
            else "."
        ),
    )


# -- building it ----------------------------------------------------------


def _prepare(a: argparse.Namespace, o: _Options, builds: list[_Build]) -> None:
    """Have in each staging what is to be sent: built, or in line with the
    tree's scripts and test files."""
    if a.userspace_only:
        _say(a, "--- Userspace-only deploy (skipping build and kernel modules)")
    unbuilt = []
    for b in builds:
        if a.userspace_only and not b.staging.is_dir():
            die(
                f"No staging for {b.target}{b.which} -- run: ltvm build "
                f"lustre {b.target} --lustre-tree {b.source} --kernel "
                f"{b.kernel}"
            )
        if b.fetched:
            continue
        if a.userspace_only or not _build_if_stale(a, o, b):
            unbuilt.append(b)
        _refresh(a, b)
    # A build says it itself.
    for tree in {b.source for b in unbuilt}:
        warn_version(tree, a.json)


def _build_if_stale(a: argparse.Namespace, o: _Options, b: _Build) -> bool:
    """Build the tree into its staging, unless what is there will do; was
    it built?"""
    # What another deploy built since needs no build of its own.
    with lustre_build.build_turn(b.staging):
        # The check compares the staging with the tree's last configure, not
        # with the flags asked for now; only the build can tell whether
        # these change anything.
        if not (a.configure or a.lnds) and staging_is_fresh(
            b.staging,
            b.source,
            tc=b.tc,
            target=b.target,
            kernel=b.kernel,
            want_zfs=o.want_zfs,
            zfs_version=o.zfs_version,
            quiet=a.json,
            want_dkms=bool(a.dkms),
        ):
            _say(a, f"--- Staging up to date{b.which}, skipping build")
            return False
        _build(a, o, b)
        return True


def _build(a: argparse.Namespace, o: _Options, b: _Build) -> None:
    """Run `ltvm build lustre` for *b*, once the tree passes."""
    # The build checks this too, but its reason is not in this command's
    # JSON.
    _cli_attr("_gate_lustre_validation")(
        b.tc,
        b.source,
        force=bool(a.force_compat),
        kernel_build_tree=b.tc.kernel_output_dir(kernel=b.kernel)
        / "build-tree",
        kernel=b.kernel,
        use_json=a.json,
    )
    _say(
        a,
        f"--- Building Lustre against {b.target} kernel tree{b.which}...",
    )
    # Under --json its output goes to stderr, still live, so that stdout
    # holds this command's document alone.
    r = subprocess.run(
        _build_command(a, o, b), stdout=sys.stderr if a.json else None
    )
    if r.returncode != 0:
        die(f"Lustre build failed (rc={r.returncode})")
    if not b.staging.is_dir() or not any(b.staging.rglob("*.ko")):
        die(
            f"Lustre build succeeded but no staging with modules for {b.target}"
        )


def _build_command(a: argparse.Namespace, o: _Options, b: _Build) -> list[str]:
    vm = b.vms[0]
    # This checkout's ltvm, not the first in PATH, which may not know the
    # target.  The VM's kernel, arch and variant always: a default would be
    # the target's, and the build would go to another staging.
    command = [*vm_cluster._ltvm(), "build", "lustre", b.target]
    command += ["--lustre-tree", str(b.source), "--kernel", b.kernel]
    command += ["--arch", vm.arch]
    if vm.variant != "base":
        command += ["--variant", vm.variant]
    if a.force_compat:
        command += ["--force-compat"]
    if a.configure:
        command += [f"--configure={a.configure}"]
    if a.lnds:
        command += ["--lnds", a.lnds]
    if o.want_zfs:
        command += ["--zfs"]
        if o.zfs_source:
            command += ["--zfs-source", o.zfs_source]
        elif o.zfs_version:
            command += ["--zfs-version", o.zfs_version]
    if a.dkms:
        command += ["--dkms"]
    if sudo_user := os.environ.get("SUDO_USER"):
        command = ["sudo", "-u", sudo_user, *command]
    return command


def _refresh(a: argparse.Namespace, b: _Build) -> None:
    """Copy scripts edited since the build into the staging."""
    # Only a refresh that copies needs the staging to itself.  Most find
    # nothing to copy, and need not wait until every deploy that streams it
    # has finished.
    with lustre_build.staging_lock(b.staging, exclusive=False):
        try:
            copies = staging_sources.needs_refresh(b.staging, b.source)
        except OSError:
            copies = True
    # A userspace-only deploy is also told what else changed.
    if not copies and not a.userspace_only:
        return
    with lustre_build.staging_lock(b.staging, exclusive=copies):
        why = refresh_staged_sources(
            b.staging,
            b.source,
            userspace_only=bool(a.userspace_only),
            quiet=a.json,
        )
    if why is not None:
        die(why)


# -- sending it -----------------------------------------------------------


@dataclass
class Shipment:
    """A Lustre that is ready to send, with its ZFS, and the VMs that get
    it."""

    vms: list[VMInfo]
    staging: Path
    # The tree or the fetched Lustre, which a VM's record names.
    source: Path
    os_family: str
    zfs: Path | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def kver(self, vm: VMInfo) -> str:
        """The kernel version that it was built for, which runs on *vm*
        only once that is restarted where it ran another."""
        return str(self.meta.get("kernel_version") or vm.kver)


def _ship(
    c: ClusterInfo, a: argparse.Namespace, o: _Options, builds: list[_Build]
) -> list[Shipment]:
    """Send every VM its build, and record it with the VM."""
    if not builds:
        return []
    # A VM keeps its settings in blocks of its own, which the deploy writes;
    # _configure_cluster() writes the one block that a cluster's nodes share.
    own: dict[str, Any] = {}
    if c.single:
        own = {
            "fstype": o.fstype if o.new_backends else None,
            "fstypes": o.fstypes,
            "ost_count": a.ost_count,
            "ram_osts": a.ram_osts or 0,
            "ram_ost_size_gb": a.ram_ost_size,
            "ram_mdt": bool(a.ram_mdt),
            "ip_family": a.ip_family,
            "lnet": True,
            "lnet_required": bool(a.mount),
        }
    with contextlib.ExitStack() as held:
        # Held to the end of the streams: other deploys of these stagings
        # may stream alongside, but none may rebuild or refresh one.
        shipments = [_shipment(c, a, o, b, held) for b in builds]
        # Read while the guests unmount: the locks keep it as it is.
        beside = held.enter_context(ThreadPoolExecutor(1))
        ids = [
            beside.submit(
                lambda s: [
                    setup_source.deployed_id(d) if d else ""
                    for d in (s.staging, s.zfs)
                ],
                s,
            )
            for s in shipments
        ]
        send(
            c,
            shipments,
            userspace_only=bool(a.userspace_only),
            on_zfs=bool(o.on_zfs),
            zfs_arc_max=o.zfs_arc_max,
            e2fs=o.e2fsprogs,
            quiet=a.json,
            **own,
        )
        stage_ids = [i.result() for i in ids]
        if stamp := os.environ.get(vm_fork.DEPLOY_STAMP):
            # Tells a fork template's builder which staging it was sent.
            last = builds[-1].staging
            Path(stamp).write_text(
                json.dumps([str(last), vm_fork.staging_id(last)])
            )
    # For an ltvm that looks for a VM's settings here to export them.
    kept: dict[str, Any] = {}
    if c.single:
        kept = {"backend": c.fstype or o.fstype, "ost_count": c.ost_count}
    for b, s, (stage_id, zfs_id) in zip(builds, shipments, stage_ids):
        source = setup_source.deployment(
            b.source,
            s.meta,
            stage_id=stage_id,
            zfs_id=zfs_id,
            bundled=b.fetched,
            userspace=bool(a.userspace_only),
            configure=a.configure,
            unsupported=bool(
                a.ram_osts
                or a.ram_mdt
                or o.e2fsprogs
                or o.zfs_source
                or o.zfs_arc_max is not None
            ),
            **kept,
        )
        record(c, s, source, quiet=a.json)
    return shipments


def _require_fit(b: _Build, meta: dict[str, Any]) -> None:
    """Refuse a fetched Lustre, which *meta* describes, that was built for
    another kernel or for another build of this one: its modules would not
    load.  A tree's staging is rebuilt instead."""
    snap = load_meta_safe(b.staging / ".ltvm-snapshot.json")
    made_for = snap.get("kernel") if isinstance(snap, dict) else None
    kdir = b.tc.kernel_output_dir(kernel=b.kernel)
    vms = ", ".join(vm.name for vm in b.vms)
    if made_for and not f"{b.kernel}-".startswith(f"{made_for}-"):
        why = f"was built for kernel {made_for}, but {vms} boots {b.kernel}"
    elif (
        # A kernel without its build tree cannot tell.
        (kdir / "build-tree" / "Module.symvers").is_file()
        and (changed := snapshot_mismatch(meta, kdir))
    ):
        why = (
            f"was built for another build of kernel {b.kernel}, which {vms} "
            f"boots: {changed}"
        )
    else:
        return
    raise CommandError(
        f"The bundled Lustre at {b.source} {why}",
        hint="Pass --lustre-tree <Lustre source tree> to build for the VM's "
        f"kernel, or get both again: `ltvm target fetch {b.target} "
        f"--replace`",
    )


def _shipment(
    c: ClusterInfo,
    a: argparse.Namespace,
    o: _Options,
    b: _Build,
    held: contextlib.ExitStack[bool | None],
) -> Shipment:
    """What *b*'s VMs are sent.  The locks that keep it as it is go into
    *held*."""
    # `ltvm target fetch` replaces a fetched Lustre, and a built ZFS, under
    # this other lock.
    held.enter_context(
        artifact_lock.using(b.staging)
        if b.fetched
        else lustre_build.staging_lock(b.staging, exclusive=False)
    )
    s = Shipment(b.vms, b.staging, b.source, b.tc.os_family)
    s.meta = read_staging_meta(b.staging) or {}
    # Which ZFS to ship is the staged build's decision, not the command
    # line's: osd_zfs.ko is linked against one ZFS build, and loads with no
    # other.
    version = s.meta.get("zfs_version")
    if a.userspace_only:
        return s
    if b.fetched:
        _require_fit(b, s.meta)
    if not version:
        if o.want_zfs:
            raise CommandError(
                "ZFS was requested but the Lustre staging being deployed "
                "was not built with it",
                hint="This happens with a bundled snapshot from `ltvm "
                "target fetch`, which is published without ZFS.  Pass "
                "--lustre-tree <source tree> to build one with it, or "
                "--fstype ldiskfs if an earlier deploy put this on ZFS.",
            )
        return s
    servers = {n.name for n in c.get_nodes() if n.is_server}
    if not o.want_zfs and servers.isdisjoint(vm.name for vm in b.vms):
        return s
    held.enter_context(artifact_lock.using(b.tc.output_dir))
    try:
        s.zfs = zfs_build.find_zfs_staging(
            b.tc, b.kernel, version, recorded=s.meta.get("zfs_dir")
        )
    except zfs_build.ZfsBuildError as e:
        if o.on_zfs is False and not o.want_zfs:
            print(f"warning: not shipping ZFS: {e}", file=sys.stderr)
            return s
        raise CommandError(
            str(e),
            hint=f"Rebuild Lustre with it: ltvm build lustre {b.target} "
            f"--lustre-tree {b.source} --kernel {b.kernel} "
            f"{zfs_build.rebuild_flag(version)} --force",
        ) from e
    _say(a, f"  Shipping ZFS {version}{b.which}")
    if note := dkms_note(s.meta):
        _say(a, note)
    return s


def send(
    c: ClusterInfo,
    shipments: list[Shipment],
    *,
    userspace_only: bool = False,
    on_zfs: bool = False,
    zfs_arc_max: str | None = None,
    e2fs: str | None = None,
    quiet: bool = False,
    **own: Any,
) -> None:
    """Send every VM its shipment, all at once.  Dies unless each has it.

    *on_zfs* is whether the servers' targets are on ZFS, which a
    userspace-only deploy does not bring.  *own* goes to deploy_to_vm() for
    a single VM, and *c* gets the settings that it has then.
    """
    servers = {n.name for n in c.get_nodes() if n.is_server}
    gets = {vm.name: s for s in shipments for vm in s.vms}
    vms = [vm for s in shipments for vm in s.vms]
    if not vms:
        return

    def one(vm: VMInfo) -> tuple[str, int, str]:
        s = gets[vm.name]
        now = deploy_to_vm(
            vm,
            s.staging,
            os_family=s.os_family,
            zfs_staging=s.zfs,
            userspace_only=userspace_only,
            need_zfs=userspace_only and on_zfs and vm.name in servers,
            zfs_arc_max=zfs_arc_max,
            **own,
        )
        if c.single:
            c.set(now)
        if e2fs:
            if s.os_family in e2fsprogs.OS_FAMILIES or c.single:
                said = f"installed {e2fsprogs.install(vm, e2fs)} from {e2fs}"
            else:
                said = "keeps its e2fsprogs (no packages)"
            if not quiet:
                print(f"  {vm.name}: {said}")
        return vm.name, 0, ""

    if c.single:
        one(vms[0])
        return
    if not userspace_only:
        # A node whose kernel these modules do not fit refuses them below,
        # with its Lustre, and so its client, left as it is.  The other
        # nodes are deployed, and force their clients off.  A single VM's
        # deploy does this itself (unload_lustre).
        with ThreadPoolExecutor(len(vms)) as pool:
            fit = pool.map(
                lambda vm: fits_kernel(vm.name, gets[vm.name].staging), vms
            )
            if all(fit):
                unmount_clients(vm.name for vm in vms)
    print(f"    Deploying to {len(vms)} nodes in parallel...")
    failed = vm_cluster._parallel_cluster_op(
        vms, one, success_verb="deployed", failure_verb="FAILED"
    )
    if failed:
        die(f"deploy failed for: {', '.join(failed)}")


def record(
    c: ClusterInfo, s: Shipment, source: str, *, quiet: bool = False
) -> None:
    """Record with each VM what it was sent, and when, and with a single VM
    its settings.  The deploy itself has succeeded, so what cannot be
    recorded is only a warning."""
    has = c.settings() if c.single else {}
    for vm in s.vms:
        try:
            vm.update_deploy(
                int(time.time()), str(s.source), s.kver(vm), source, has
            )
            continue
        except PermissionError:
            # A deploy must never prompt: an unattended deploy and test loop
            # would hang on it.
            why = (
                "the sockets dir is root-owned and sudo needs a password; the "
                "deploy itself succeeded.  Run `sudo -v` first to have it "
                "recorded"
            )
        except VMNotFound:
            why = "it was destroyed mid-deploy"
        if not quiet:
            print(
                f"  Warning: deploy metadata not recorded for {vm.name}: {why}",
                file=sys.stderr,
            )


# -- saying so ------------------------------------------------------------


def _say_done(
    c: ClusterInfo, a: argparse.Namespace, versions: dict[str, str]
) -> None:
    if a.json:
        return
    if versions:
        which = ", ".join(sorted(set(versions.values())))
        print(f"\n=== Cluster {c.name!r} runs its images' Lustre ({which}) ===")
    elif c.single:
        print(f"  Deployed Lustre to {c.name}")
    else:
        print(f"\n=== Cluster {c.name!r} deployed ===")
    if a.mount or not targets_unformatted(VMInfo.load(c.mgs_node().name)):
        return
    print(
        f"  Its targets are not formatted yet: `{c.command} llmount {c.name}` "
        f"(or llmount.sh in the VM) formats and mounts them.  A suite run "
        f"before that needs REFORMAT=yes (auster -r), or fails with "
        f'"has not been formatted with mkfs.lustre".'
    )


def _document(
    c: ClusterInfo,
    a: argparse.Namespace,
    o: _Options,
    builds: list[_Build],
    shipments: list[Shipment],
    versions: dict[str, str],
) -> dict[str, Any]:
    """What --json prints once the deploy is done."""
    whole = {
        "zfs": o.want_zfs,
        "ost_count": a.ost_count,
        "mounted": bool(a.mount),
    }
    sent = [
        {
            "target": b.target,
            "kernel": b.kernel,
            "kernel_version": s.kver(b.vms[0]),
            "build_path": str(b.source),
            "staging": str(b.staging),
            "os_family": b.tc.os_family,
        }
        for b, s in zip(builds, shipments)
    ]
    if c.single:
        return {"action": "deploy-lustre", "vm": c.name, **sent[0], **whole}
    return {
        "action": "deploy",
        "cluster": c.name,
        "builds": [
            {"nodes": [vm.name for vm in b.vms], **said}
            for b, said in zip(builds, sent)
        ],
        **({"image_lustre": versions} if versions else {}),
        **whole,
    }


# -- is a staging up to date ----------------------------------------------


def _sources_newer_than(
    src: Path, stamp: Path, *, first_only: bool
) -> list[str] | None:
    """Source files in ``src`` modified after ``stamp``; None if find failed.

    Build products, VCS dirs and ltvm's own state are skipped.
    ``first_only`` stops at the first hit, which is all a yes/no needs.
    """
    tail = ["-print", "-quit"] if first_only else ["-print"]
    r = subprocess.run(
        [
            "find",
            str(src),
            "-path",
            "*/.git",
            "-prune",
            "-o",
            "-path",
            "*/autom4te.cache",
            "-prune",
            "-o",
            "-path",
            "*/_lpb",
            "-prune",
            "-o",
            "-path",
            "*/kconftest.dir",
            "-prune",
            "-o",
            "(",
            "-name",
            "*.o",
            "-o",
            "-name",
            "*.ko",
            "-o",
            "-name",
            "*.a",
            "-o",
            "-name",
            "*.so",
            "-o",
            "-name",
            "*.so.*",
            "-o",
            "-name",
            "*.cmd",
            "-o",
            "-name",
            "*.d",
            "-o",
            "-name",
            "*.tmp_*",
            "-o",
            "-name",
            "conftest*",
            "-o",
            "-name",
            "config.log",
            "-o",
            "-name",
            "config.status",
            "-o",
            "-name",
            ".ltvm-*",
            ")",
            "-prune",
            "-o",
            "-newer",
            str(stamp),
            *tail,
        ],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        return None
    return [ln for ln in r.stdout.splitlines() if ln]


def refresh_staged_sources(
    staging: Path, tree: Path, *, userspace_only: bool, quiet: bool
) -> str | None:
    """Copy edited scripts and other verbatim sources into staging.

    Returns an error message when a staged file cannot be refreshed.
    Under --userspace-only, which never rebuilds, also warns about any
    other source changed since the build: what is compiled from it is
    not in staging.
    """
    try:
        refreshed = staging_sources.refresh(staging, tree)
    except PermissionError as e:
        import getpass

        return (
            f"staging {staging} is not writable by {getpass.getuser()}, "
            f"so edited sources cannot be copied into it ({e}).  It was "
            f"built by another user or under sudo: fix its ownership, or "
            f"remove it and rebuild as yourself with `ltvm build lustre "
            f"--lustre-tree {tree} --force`."
        )
    except OSError as e:
        return f"could not refresh staged files from {tree}: {e}"
    if refreshed and not quiet:
        print(staging_sources.describe(refreshed))

    stamp = staging / ".ltvm-staging-stamp"
    if not userspace_only or not stamp.is_file():
        return None
    covered = {
        str(tree / s)
        for s in staging_sources.source_pairs(staging, tree).values()
    }
    newer = _sources_newer_than(tree, stamp, first_only=False) or []
    # Only files git tracks: untracked logs and scratch files are not
    # something a rebuild would ship.
    tracked = staging_sources.tracked_files(tree)
    rest = sorted(
        rel
        for rel in (str(Path(p).relative_to(tree)) for p in newer)
        if str(tree / rel) not in covered
        and (tree / rel).is_file()
        and (tracked is None or rel in tracked)
    )
    if rest:
        print(
            f"warning: {len(rest)} source file(s) changed since this "
            f"staging was built, and --userspace-only does not rebuild: "
            f"{staging_sources.sample(rest)}\n"
            "  Deploy without --userspace-only to build and ship them.",
            file=sys.stderr,
        )
    return None


def _staging_matches_kernel_and_flags(
    staging: Path,
    build_path: Path,
    *,
    tc: Any,
    target: str,
    kernel: str,
    want_zfs: bool,
    zfs_version: str | None,
    quiet: bool,
    want_dkms: bool = False,
) -> bool:
    """Was this staging built against the kernel and flags in play now?

    Source-file mtimes -- the only thing this fast path used to
    consider -- cannot see either.  Rebuilding the kernel from an
    edited patch series or a changed kernels.config leaves the
    kernel directory name and kernel.release identical while
    Module.symvers changes, so `ltvm deploy-lustre` said "Staging
    up to date" and shipped modules linked against the previous
    ABI: the VM then fails `modprobe lustre` with "disagrees about
    version of symbol", or loads modules whose config.h HAVE_*
    macros were probed against the old kernel.  Changing
    configure_args in targets.yaml was equally invisible.

    build_lustre records both signals in .ltvm-staging-meta.json;
    this is the consumer that was missing.  Unknown/absent fields
    mean staging predates them -- rebuild rather than guess.
    """
    meta = read_staging_meta(staging)
    if not isinstance(meta, dict):
        return False

    # strict: a staging that records less than a build now would is
    # rebuilt rather than guessed about.
    if why := staging_mismatch(
        meta, tc.kernel_output_dir(kernel=kernel), strict=True
    ):
        if not quiet:
            print(f"  {why}")
        return False

    # A staging tree built without ZFS carries the same
    # configure_sha256 as the tree's stamp (both are the non-ZFS
    # hash), so the checks below would call it fresh and --zfs
    # would silently do nothing.  The staged build's own record of
    # which ZFS it used is the only thing that can answer this.
    staged_zfs = meta.get("zfs_version")
    if want_zfs:
        if not staged_zfs:
            if not quiet:
                print("  Staging was built without ZFS")
            return False
        if zfs_version and staged_zfs != zfs_version:
            if not quiet:
                print(
                    f"  Staging was built against ZFS {staged_zfs}, "
                    f"not {zfs_version}"
                )
            return False

    if want_dkms and not meta.get("dkms"):
        if not quiet:
            print("  Staging was built without DKMS")
        return False

    recorded_cfg = meta.get("configure_sha256")
    if not isinstance(recorded_cfg, str) or not recorded_cfg:
        return False
    cfg_stamp = build_path / f".ltvm-configure-{_stamp_suffix(target, tc.arch)}"
    if not cfg_stamp.is_file():
        return False
    if cfg_stamp.read_text().strip() != recorded_cfg:
        if not quiet:
            print("  Configure flags changed since staging was built")
        return False
    return True


def dkms_note(meta: Any) -> str | None:
    """What a deploy says when it ships modules that dkms built."""
    built = meta.get("dkms") if isinstance(meta, dict) else None
    if not built:
        return None
    pkgs = [built[k] for k in ("zfs", "package") if built.get(k)]
    return f"  Shipping DKMS modules: {', '.join(pkgs)}"


def staging_is_fresh(
    staging: Path,
    src: Path,
    *,
    tc: Any,
    target: str,
    kernel: str,
    want_zfs: bool,
    zfs_version: str | None,
    quiet: bool,
    want_dkms: bool = False,
) -> bool:
    """Check if the staging dir is newer than all source files.

    Uses an explicit `.ltvm-staging-stamp` file written at the end
    of a successful build_lustre run as the reference mtime, NOT
    the staging dir's own mtime: directory mtime only changes when
    entries are added/removed in that exact directory, so an
    in-place rewrite of an existing .ko file under
    lib/modules/.../extra/ leaves the top-level staging mtime
    unchanged and the freshness check would lie.
    """
    if not staging.is_dir():
        return False
    if not any(staging.rglob("*.ko")):
        return False
    stamp = staging / ".ltvm-staging-stamp"
    if not stamp.is_file():
        # Pre-stamp builds (or a build that crashed before writing
        # the stamp): treat as stale so we rebuild rather than
        # silently skip.
        return False
    if not _staging_matches_kernel_and_flags(
        staging,
        src,
        tc=tc,
        target=target,
        kernel=kernel,
        want_zfs=want_zfs,
        zfs_version=zfs_version,
        quiet=quiet,
        want_dkms=want_dkms,
    ):
        return False
    newer = _sources_newer_than(src, stamp, first_only=True)
    return newer == []


def fetched_snapshot(tc: Any, kernel: str, variant: str | None) -> Path | None:
    """The Lustre that `ltvm target fetch` unpacked for this kernel and
    variant.

    Identified by the .ltvm-snapshot.json marker snapshot_lustre writes;
    a non-base variant's snapshot nests under its own name.
    """
    root = tc.output_dir / "kernels" / kernel / "lustre-artifacts"
    snap = root if variant in (None, "", "base") else root / variant
    return snap if (snap / ".ltvm-snapshot.json").is_file() else None


def fetched_kernels(tc: Any, variant: str | None) -> list[str]:
    """The kernels of this target that have a bundled Lustre."""
    try:
        names = sorted(p.name for p in (tc.output_dir / "kernels").iterdir())
    except OSError:
        return []
    return [n for n in names if fetched_snapshot(tc, n, variant) is not None]


def warn_version(tree: Path, use_json: bool) -> None:
    """Say when the tree's version is unknown or older than the tree
    says it is (missing tags); the build says it when it runs."""
    if warning := version_warning(tree):
        print(warning, file=sys.stderr if use_json else sys.stdout, flush=True)
