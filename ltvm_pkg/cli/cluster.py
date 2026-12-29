"""CLI layer for ``ltvm cluster``: create / destroy / start / stop /
deploy / llmount / status / failover / failback / exec / list / ssh over
``ltvm_pkg.vm_cluster``.

One thin wrapper per action, each reaching the matching vm_cluster
handler through a ``_call`` adapter that turns SystemExit into an int
exit code and reports a missing or corrupt cluster as an error rather
than a traceback.

These used to be one ``cmd_cluster`` that hand-parsed
``argparse.REMAINDER`` -- a while-loop per action matching flag names by
string, with its own "unknown argument" errors and a hand-maintained
list of valid flags in the hint.  The parser owns all of that now (see
``add_parsers`` below), which is why these are short.
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from ltvm_pkg.cli.shared_args import (
    _EXTRA_POSITIONALS_DEST,
    ParentParsers,
    Subparsers,
    _add_disk_option_args,
    _add_eth0_speed_arg,
    _add_ignored_confirm_flags,
    _add_numa_dist_args,
    _wait_seconds,
)
from ltvm_pkg.cli.snapshot import add_snapshot_parsers
from ltvm_pkg.cli.util import (
    EXIT_ERROR,
    EXIT_OK,
    _error,
    _json_errors,
    _qemu_ns,
    _stdout_to_stderr,
)
from ltvm_pkg.completion import (
    complete_cluster_members,
    complete_cluster_specs,
    complete_clusters,
    complete_directories,
    complete_targets,
    complete_vms,
    complete_zfs_versions,
)
from ltvm_pkg.deploy import FSTYPES
from ltvm_pkg.vm_state import MDT_PLACEMENTS, ClusterNotFound


def _require_root(*a: Any, **kw: Any) -> int | None:
    """Thunk to ltvm_pkg.cli._require_root so tests patching it on
    the package attribute still gate cluster subcommands."""
    import ltvm_pkg.cli as _cli

    return _cli._require_root(*a, **kw)


def _call(fn: Any, ns: argparse.Namespace, use_json: bool) -> int:
    """Run a vm_cluster handler, mapping its failures to exit codes.

    Every action but `list` calls ClusterInfo.load(), which raises
    ClusterNotFound for a mistyped name and RuntimeError for a corrupt
    .cluster file.  Without this, `ltvm cluster status co99-nope`
    answered a typo with a Python traceback.  Mirrors _vm_call's
    VMNotFound handling in cli/vm.py.
    """
    # The handlers read args.json, which _qemu_ns does not carry over.
    ns.json = use_json
    try:
        with _json_errors(use_json):
            fn(ns)
        return EXIT_OK
    except SystemExit as e:
        return int(e.code) if e.code is not None else EXIT_ERROR
    except (ClusterNotFound, RuntimeError) as e:
        return _error(str(e), use_json)


def _handler(name: str) -> Any:
    """Fetch a vm_cluster handler by name at call time.

    Imported lazily, and by name, so tests can patch
    ``ltvm_pkg.vm_cluster.cmd_cluster_*`` and have the replacement seen
    here.
    """
    from ltvm_pkg import vm_cluster

    return getattr(vm_cluster, name)


def _cluster_privileges(use_json: bool, *, drop: bool) -> int | None:
    """Clusters need root unless the host runs VMs unprivileged.

    Under sudo, a create continues as the user who typed it (see
    cli.util._vm_privileges); a destroy stays root.
    """
    from ltvm_pkg import rootless

    if os.geteuid() == 0:
        if drop:
            rootless.drop_to_sudo_user()
        return None
    if rootless.ready():
        return None
    return _require_root(use_json)


def cmd_cluster_create(args: argparse.Namespace) -> int:
    """Create a cluster from node specs."""
    use_json = args.json

    if args.shmrdma and args.shmrdma != "auto":
        from ltvm_pkg.nic_spec import socket_path_problem
        from ltvm_pkg.vm_commands import shmrdma_socket_message

        problem = socket_path_problem(args.shmrdma)
        if problem:
            return _error(
                shmrdma_socket_message(args.shmrdma, problem), use_json
            )

    if args.p2pmem:
        from ltvm_pkg.p2pmem import P2PMemError, parse

        try:
            parse(args.p2pmem)
        except P2PMemError as e:
            return _error(str(e), use_json)

    image_lustre = bool(getattr(args, "image_lustre", False))
    mount = bool(getattr(args, "mount", False))
    if mount and not image_lustre:
        return _error(
            "--mount goes with --image-lustre; to mount a tree's Lustre, "
            "give it to `ltvm cluster deploy --build <tree> --mount`",
            use_json,
        )

    # A dry run only reads, so it must not demand root: prompting for a
    # password nothing will spend is the surest way to stop people using
    # it.
    if not args.dry_run:
        err = _cluster_privileges(use_json, drop=True)
        if err is not None:
            return err

    # `specs` holds an optional OS target followed by the node specs.
    # A node spec always contains ':' (roles:name[:disks]) and a target
    # never does, which is what makes the split unambiguous -- see the
    # parser for why argparse cannot express it as two positionals.
    specs = list(args.specs)
    pos_target: str | None = None
    if specs and ":" not in specs[0]:
        pos_target = specs.pop(0)
        if not specs:
            return _error(
                "cluster create requires at least one node spec",
                use_json,
                hint="ltvm cluster create <name> [TARGET] "
                "<roles:vm[:disks[:osts]]> ...",
            )

    nodes = specs
    bad = [s for s in nodes if ":" not in s]
    if bad:
        return _error(
            f"not a node spec: {bad[0]!r}; give per-node targets with "
            f"--node-target VM=TARGET",
            use_json,
            hint="ltvm cluster create <name> [TARGET] "
            "<roles:vm[:disks[:osts]]> ... [--node-target VM=TARGET]",
        )

    # --node-target VM=TARGET gives one node its own target, so a cluster
    # can mix them, e.g. 4 KiB-page servers with a 16 KiB-page client;
    # --node-kernel VM=KERNEL its own kernel, --node-variant VM=VARIANT
    # its own variant.  None means the cluster's.
    names = [s.split(":")[1] for s in nodes]
    per_node: dict[str, dict[str, str]] = {}
    for flag, what, items in (
        ("--node-target", "TARGET", args.node_target),
        ("--node-kernel", "KERNEL", args.node_kernel),
        ("--node-variant", "VARIANT", getattr(args, "node_variant", None)),
    ):
        given: dict[str, str] = {}
        for item in items or []:
            vm, sep, value = item.partition("=")
            if not sep or not vm or not value:
                return _error(f"{flag} {item!r}: expected VM={what}", use_json)
            if vm not in names:
                return _error(
                    f"{flag} {item!r}: no node {vm!r} in the node specs",
                    use_json,
                )
            if vm in given and given[vm] != value:
                return _error(
                    f"{flag} gives {vm!r} two values: "
                    f"{given[vm]!r} and {value!r}",
                    use_json,
                )
            given[vm] = value
        per_node[flag] = given
    node_targets: list[str | None] = [
        per_node["--node-target"].get(n) for n in names
    ]
    node_kernels: list[str | None] = [
        per_node["--node-kernel"].get(n) for n in names
    ]
    node_variants: list[str | None] = [
        per_node["--node-variant"].get(n) for n in names
    ]

    # --node-host VM=HOST runs one node on another host; --node-nic
    # VM=SPEC gives one node an extra NIC, and may repeat for a node.
    node_hosts: dict[str, str] = {}
    for item in getattr(args, "node_host", None) or []:
        vm, sep, host = item.partition("=")
        if not sep or not vm or not host:
            return _error(f"--node-host {item!r}: expected VM=HOST", use_json)
        if vm not in names:
            return _error(
                f"--node-host {item!r}: no node {vm!r} in the node specs",
                use_json,
            )
        if node_hosts.get(vm, host) != host:
            return _error(f"--node-host gives {vm!r} two hosts", use_json)
        node_hosts[vm] = host
    if host := getattr(args, "host", None):
        node_hosts = {n: node_hosts.get(n, host) for n in names}
    # "local" is this host, for a node that is not to go on --host.
    node_hosts = {n: h for n, h in node_hosts.items() if h != "local"}
    node_nics: dict[str, list[str]] = {}
    for item in getattr(args, "node_nic", None) or []:
        vm, sep, spec = item.partition("=")
        if not sep or not vm or not spec:
            return _error(f"--node-nic {item!r}: expected VM=SPEC", use_json)
        if vm not in names:
            return _error(
                f"--node-nic {item!r}: no node {vm!r} in the node specs",
                use_json,
            )
        node_nics.setdefault(vm, []).append(spec)

    # --failover PARTNER=PRIMARY: PARTNER is a new node, so it is not
    # among the spec names; vm_cluster checks the rest.
    failover: dict[str, str] = {}
    for item in getattr(args, "failover", None) or []:
        partner, sep, primary = item.partition("=")
        if not sep or not partner or not primary:
            return _error(
                f"--failover {item!r}: expected PARTNER=PRIMARY", use_json
            )
        if partner in failover:
            return _error(f"--failover names {partner!r} twice", use_json)
        failover[partner] = primary

    flag_target = args.target
    if (
        pos_target is not None
        and flag_target is not None
        and pos_target != flag_target
    ):
        return _error(
            f"--target {flag_target!r} conflicts with positional "
            f"target {pos_target!r}; pass only one",
            use_json,
        )

    return _call(
        _handler("cmd_cluster_create"),
        _qemu_ns(
            name=args.name,
            nodes=nodes,
            node_targets=node_targets,
            node_kernels=node_kernels,
            node_variants=node_variants,
            node_hosts=node_hosts,
            node_nics=node_nics,
            cluster_subnet=getattr(args, "cluster_subnet", None),
            failover=failover,
            mgt_disk=getattr(args, "mgt_disk", False),
            vcpus=args.vcpus,
            # mem=None means "let cmd_create resolve the target's
            # default_mem" (rocky10 needs 4096), rather than silently
            # overriding it with a cluster-wide number.
            mem=args.mem,
            # vm_cluster reads the target as `os`.
            os=pos_target if pos_target is not None else flag_target,
            arch=args.arch,
            kernel=args.kernel,
            variant=args.variant,
            disk_size=args.disk_size,
            root_size=args.root_size,
            disk_dir=args.disk_dir,
            disk_floor=getattr(args, "disk_floor", None),
            disk_cache=args.disk_cache,
            disk_prealloc=args.disk_prealloc,
            ost_pi=getattr(args, "ost_pi", None),
            client_nvme=getattr(args, "client_nvme", None),
            node_nvme=getattr(args, "node_nvme", None),
            eth0_speed=args.eth0_speed,
            backend=getattr(args, "backend", None),
            nic=list(args.nic or []),
            kernel_args=args.kernel_args,
            disable_nesting=getattr(args, "disable_nesting", False),
            nesting=getattr(args, "nesting", False),
            numa_nodes=args.numa_nodes,
            no_ksm=getattr(args, "no_ksm", False),
            no_fork=getattr(args, "no_fork", False),
            numa_dist=args.numa_dist,
            numa_dist_file=args.numa_dist_file,
            shmrdma=args.shmrdma,
            host_node=args.host_node,
            pin=getattr(args, "pin", None),
            l3_bind=getattr(args, "l3_bind", None),
            page_reporting=getattr(args, "page_reporting", None),
            guest_reclaim=getattr(args, "guest_reclaim", None),
            kdump=getattr(args, "kdump", None),
            p2pmem=args.p2pmem,
            owner_id=args.owner_id,
            dry_run=args.dry_run,
            wait=args.wait,
            image_lustre=image_lustre,
            mount=mount,
        ),
        use_json,
    )


def cmd_cluster_destroy(args: argparse.Namespace) -> int:
    """Destroy clusters and every node in them."""
    use_json = args.json
    err = _cluster_privileges(use_json, drop=False)
    if err is not None:
        return err
    return _call(
        _handler("cmd_cluster_destroy"), _qemu_ns(names=args.names), use_json
    )


def _node_names(names: list[str]) -> list[str]:
    """Every node of the named clusters, in cluster order."""
    from ltvm_pkg.vm_state import ClusterInfo

    return [n.name for c in names for n in ClusterInfo.load(c).get_nodes()]


def cmd_cluster_start(args: argparse.Namespace) -> int:
    """Start every node of the named clusters, as `ltvm start` would."""
    try:
        nodes = _node_names(args.names)
    except (ClusterNotFound, RuntimeError) as e:
        return _error(str(e), args.json)
    from ltvm_pkg import vm_claim

    vm_claim.require_all(nodes, "start")
    from ltvm_pkg import remote_host
    from ltvm_pkg.cli.vm import cmd_vm_start

    nodes, by_host = remote_host.remote_nodes(nodes)
    failed = remote_host.on_hosts("start", by_host, wait=args.wait or 0)
    rc = (
        cmd_vm_start(
            _qemu_ns(names=nodes, wait=args.wait, json=args.json, together=True)
        )
        if nodes
        else 0
    )
    if failed:
        return _error(
            f"not started on their hosts: {', '.join(failed)}", args.json
        )
    return rc


def cmd_cluster_stop(args: argparse.Namespace) -> int:
    """Stop every node of the named clusters, as `ltvm stop` would."""
    try:
        nodes = _node_names(args.names)
    except (ClusterNotFound, RuntimeError) as e:
        return _error(str(e), args.json)
    from ltvm_pkg import vm_claim

    vm_claim.require_all(nodes, "stop")
    from ltvm_pkg import remote_host
    from ltvm_pkg.cli.vm import cmd_vm_stop

    nodes, by_host = remote_host.remote_nodes(nodes)
    force = ("--force",) if getattr(args, "force", False) else ()
    failed = remote_host.on_hosts("stop", by_host, *force)
    rc = (
        cmd_vm_stop(
            _qemu_ns(
                names=nodes, json=args.json, force=getattr(args, "force", False)
            )
        )
        if nodes
        else 0
    )
    if failed:
        return _error(
            f"not stopped on their hosts: {', '.join(failed)}", args.json
        )
    return rc


def cmd_cluster_deploy(args: argparse.Namespace) -> int:
    """Build and deploy Lustre to every node in a cluster, or to its
    servers, its pure clients or the named nodes only."""
    use_json = args.json
    only_nodes = getattr(args, "only_nodes", None)
    if args.server_only and args.client_only:
        return _error(
            "--server-only and --client-only exclude each other", use_json
        )
    return _call(
        _handler("cmd_cluster_deploy"),
        _qemu_ns(
            name=args.name,
            lustre_source=args.lustre_source,
            image_lustre=getattr(args, "image_lustre", False),
            mount=args.mount,
            mount_timeout=args.mount_timeout,
            server_only=args.server_only,
            client_only=args.client_only,
            only_nodes=only_nodes,
            userspace_only=args.userspace_only,
            force_compat=args.force_compat,
            configure=args.configure,
            zfs=args.zfs,
            zfs_version=args.zfs_version,
            zfs_source=getattr(args, "zfs_source", None),
            dkms=getattr(args, "dkms", False),
            e2fsprogs=getattr(args, "e2fsprogs", None),
            zfs_arc_max=getattr(args, "zfs_arc_max", None),
            fstype=args.fstype,
            mdt_fstype=getattr(args, "mdt_fstype", None),
            ost_fstype=getattr(args, "ost_fstype", None),
            mgt_fstype=getattr(args, "mgt_fstype", None),
            ip_family=args.ip_family,
            ost_count=args.ost_count,
            mdt_placement=args.mdt_placement,
        ),
        use_json,
    )


def cmd_cluster_llmount(args: argparse.Namespace) -> int:
    """Mount or unmount Lustre across a cluster."""
    use_json = args.json
    if args.cleanup and args.server_only:
        return _error("--server-only has no effect with --cleanup", use_json)
    no_format = getattr(args, "no_format", False)
    if args.cleanup and no_format:
        return _error("--no-format has no effect with --cleanup", use_json)
    with _stdout_to_stderr(use_json):
        rc = _call(
            _handler("cmd_cluster_llmount"),
            _qemu_ns(
                name=args.name,
                cleanup=args.cleanup,
                server_only=args.server_only,
                timeout=args.timeout,
                no_format=no_format,
            ),
            use_json,
        )
    if use_json and rc == EXIT_OK:
        action = "unmount" if args.cleanup else "mount"
        print(json.dumps({"cluster": args.name, "action": action, "rc": rc}))
    return rc


def cmd_cluster_krb5(args: argparse.Namespace) -> int:
    """Set up Kerberos across a cluster, for sanity-krb5."""
    use_json = args.json
    return _call(
        _handler("cmd_cluster_krb5"),
        _qemu_ns(name=args.name, realm=args.realm, timeout=args.timeout),
        use_json,
    )


def cmd_cluster_status(args: argparse.Namespace) -> int:
    """Show a cluster's nodes and their state."""
    use_json = args.json
    return _call(
        _handler("cmd_cluster_status"),
        _qemu_ns(name=args.name, wait_recovery=args.wait_recovery),
        use_json,
    )


def cmd_cluster_failover(args: argparse.Namespace) -> int:
    """Move a server's targets to its failover partner."""
    use_json = args.json
    return _call(
        _handler("cmd_cluster_failover"),
        _qemu_ns(
            name=args.name,
            node=args.node,
            how=args.how,
            hold=args.hold,
            timeout=args.timeout,
        ),
        use_json,
    )


def cmd_cluster_failback(args: argparse.Namespace) -> int:
    """Move a server's targets back from its failover partner."""
    use_json = args.json
    return _call(
        _handler("cmd_cluster_failback"),
        _qemu_ns(name=args.name, node=args.node, timeout=args.timeout),
        use_json,
    )


def cmd_cluster_exec(args: argparse.Namespace) -> int:
    """Run a command on every node holding a role, or on one node."""
    use_json = args.json
    if not args.exec_command:
        return _error(
            "cluster exec requires a command to run",
            use_json,
            hint="ltvm cluster exec <name> <role> '<cmd>'",
        )
    return _call(
        _handler("cmd_cluster_exec"),
        _qemu_ns(
            name=args.name,
            target=args.target,
            command=list(args.exec_command),
            timeout=args.timeout,
            json=use_json,
        ),
        use_json,
    )


def cmd_cluster_list(args: argparse.Namespace) -> int:
    """List all clusters."""
    return _call(_handler("cmd_cluster_list"), _qemu_ns(), args.json)


def cmd_cluster_ssh(args: argparse.Namespace) -> int:
    """Open an interactive ssh session on one node of a cluster."""
    use_json = args.json
    return _call(
        _handler("cmd_cluster_ssh"),
        _qemu_ns(
            name=args.name,
            target=args.target,
            command=list(args.exec_command or []),
        ),
        use_json,
    )


# ------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------


def add_parsers(sub: Subparsers, shared: ParentParsers) -> None:
    """Register ``ltvm cluster`` and its actions."""
    # Real subparsers, one per action.  This was a `choices` positional
    # plus argparse.REMAINDER, with each action's flags parsed by hand in
    # cli/cluster.py -- which meant `ltvm cluster create --help` printed
    # an error instead of help, `--vcpus=4` was rejected as an unknown
    # argument because only the space-separated form was anticipated, and
    # tab completion could offer nothing past a cluster name because
    # argparse knew nothing about what followed.
    cluster_parser = sub.add_parser(
        "cluster",
        parents=[shared.common],
        help="Cluster management (create/destroy/...)",
    )
    cluster_sub = cluster_parser.add_subparsers(
        dest="cluster_action", metavar="<action>"
    )

    _add_create_parser(cluster_sub, shared)
    _add_destroy_parser(cluster_sub, shared.common)
    _add_start_stop_parsers(cluster_sub, shared.common)
    _add_deploy_parser(cluster_sub, shared.common)
    _add_llmount_parsers(cluster_sub, shared.common)
    _add_krb5_parser(cluster_sub, shared.common)
    _add_status_parser(cluster_sub, shared.common)
    add_snapshot_parsers(cluster_sub, shared.common)
    _add_failover_parsers(cluster_sub, shared.common)
    _add_exec_parser(cluster_sub, shared.common)
    _add_list_parser(cluster_sub, shared.common)
    _add_ssh_parser(cluster_sub, shared.common)

    def _cluster_no_action(args: argparse.Namespace) -> int:
        cluster_parser.print_help()
        return EXIT_ERROR

    cluster_parser.set_defaults(func=_cluster_no_action)


def _add_create_parser(cluster_sub: Subparsers, shared: ParentParsers) -> None:
    ccp = cluster_sub.add_parser(
        "create",
        parents=[shared.common, shared.nesting],
        help="Create a cluster from node specs",
    )
    ccp.add_argument("name", help="Cluster name (e.g. co2)")
    # One nargs="+" rather than an optional TARGET positional followed by
    # the specs: argparse assigns by count, so `co2 mgs+mds:a:1 oss:b:3`
    # would hand the first spec to an optional TARGET.  A node spec
    # always contains ':' and a target never does, so the handler splits
    # them -- the same rule the old parser used, applied after argparse
    # rather than instead of it.
    #
    # argparse matches positionals in contiguous runs, so an option
    # *between* two specs ends the run and the rest come back as
    # unrecognized; parse_cli() appends those to the specs
    # (_EXTRA_POSITIONALS_DEST names where they go).
    ccp.set_defaults(**{_EXTRA_POSITIONALS_DEST: "specs"})
    _ccp_specs = ccp.add_argument(
        "specs",
        nargs="+",
        metavar="[TARGET] ROLES:VM[:DISKS[:OSTS]]",
        help="Optional OS target, then one or more node specs "
        "(e.g. rocky9 mgs+mds:co2-mds:1 oss:co2-oss:3); a node with "
        "both mds and oss takes DISKS MDTs and OSTS OSTs "
        "(mgs+mds+oss:co2-srv:2:4), or DISKS of each",
    )
    _ccp_specs.completer = complete_cluster_specs  # type: ignore[attr-defined]
    _ccp_target = ccp.add_argument(
        "--target",
        default=None,
        help="OS target for every node; also accepts the positional form",
    )
    _ccp_target.completer = complete_targets  # type: ignore[attr-defined]
    ccp.add_argument(
        "--node-target",
        dest="node_target",
        action="append",
        default=None,
        metavar="VM=TARGET",
        help="OS target for one node instead of --target, e.g. "
        "co7-c16k=rocky10-16k for 4K servers with a 16K client; that "
        "node boots its target's default kernel (or its --node-kernel) "
        "and base variant. Repeat for more nodes.",
    )
    ccp.add_argument(
        "--host",
        default=None,
        metavar="HOST",
        help="Run every node on HOST, but those --node-host puts "
        "elsewhere (VM=local for this host). A cluster whole on one host "
        "needs no NIC on a shared network",
    )
    ccp.add_argument(
        "--node-host",
        dest="node_host",
        action="append",
        default=None,
        metavar="VM=HOST",
        help="Run one node on another host: HOST is an ssh destination "
        "(host or user@host) where the same ltvm is installed, which "
        "creates the VM there; this host builds, deploys and runs the "
        "cluster, reaching the node through HOST.  Each node needs one "
        "NIC on a network the hosts share: a VF of its host's HCA "
        "(--node-nic VM=passthrough:BDF, LNet o2ib), or a NIC on the "
        "hosts' own Ethernet (--nic tcp:lan=IFACE, LNet tcp), or, to "
        "mix them, a lan= NIC on every node and a VF on the servers "
        "and the InfiniBand clients.  Repeat for more nodes.",
    )
    ccp.add_argument(
        "--node-nic",
        dest="node_nic",
        action="append",
        default=None,
        metavar="VM=SPEC",
        help="An extra NIC for one node, besides --nic, in --nic's "
        "syntax, e.g. co1-s1=passthrough:0000:02:00.1 for a VF of its "
        "host's HCA. Repeat for more NICs or nodes.",
    )
    ccp.add_argument(
        "--cluster-subnet",
        dest="cluster_subnet",
        default=None,
        metavar="CIDR",
        help="With --node-host: the IPv4 subnet the nodes' links to "
        "the other hosts (InfiniBand or lan=) get their addresses "
        "from, in node order (default 10.199.0.0/24).  On a shared "
        "Ethernet, pick one no other machine there uses.  A cluster "
        "mixing InfiniBand and Ethernet takes its InfiniBand addresses "
        "from the next subnet of the same size (10.199.1.0/24).",
    )
    ccp.add_argument(
        "--failover",
        dest="failover",
        action="append",
        default=None,
        metavar="PARTNER=PRIMARY",
        help="Add a failover partner PARTNER for the server PRIMARY: a "
        "new node that attaches PRIMARY's disks (shared, MMP-protected "
        "on ldiskfs) and is written into local.sh as the failover host "
        "of each of PRIMARY's targets, so `fail mds1` moves MDT0 to it. "
        "Repeat for more pairs.",
    )
    ccp.add_argument(
        "--mgt-disk",
        dest="mgt_disk",
        action="store_true",
        help="Give the MGS that shares its host with an MDS (mgs+mds) an "
        "MGT on a disk of its own, instead of MDT0 holding it",
    )
    ccp.add_argument(
        "--node-kernel",
        dest="node_kernel",
        action="append",
        default=None,
        metavar="VM=KERNEL",
        help="Kernel one node boots instead of --kernel, one of its own "
        "target's, e.g. co8-c=6.4-sles15sp6 with --node-target "
        "co8-c=opensuse156. Repeat for more nodes.",
    )
    ccp.add_argument(
        "--node-variant",
        dest="node_variant",
        action="append",
        default=None,
        metavar="VM=VARIANT",
        help="Variant one node boots instead of --variant, one of its own "
        "target's, e.g. co9-c1=selinux for an SELinux-enforcing client "
        "with servers on the base image. Repeat for more nodes.",
    )
    ccp.add_argument(
        "--kernel",
        default=None,
        help="Kernel every node boots (default: the target's); "
        "`cluster deploy` then builds Lustre for it",
    )
    ccp.add_argument(
        "--variant",
        default="base",
        help="Target variant every node boots (default: base). E.g. 'mofed'.",
    )
    ccp.add_argument(
        "--vcpus", type=int, default=2, help="vCPUs per node (default: 2)"
    )
    ccp.add_argument(
        "--mem",
        type=int,
        default=None,
        help="Memory per node in MB (default: the target's default_mem)",
    )
    ccp.add_argument(
        "--disk-size",
        dest="disk_size",
        default=None,
        help="Per-disk size with suffix M or G (e.g. 500M, 2G)",
    )
    ccp.add_argument(
        "--ost-pi",
        choices=("512", "4096", "mixed"),
        help="Put every OSS's ldiskfs OST disks on NVMe with T10 PI. "
        "Same intervals as create --ost-pi.",
    )
    ccp.add_argument(
        "--client-nvme",
        action="append",
        metavar="SIZE",
        help="Add a local NVMe drive to every node with the client role. "
        "Repeat for more drives. Same size syntax as create --nvme.",
    )
    ccp.add_argument(
        "--node-nvme",
        action="append",
        metavar="VM=SIZE",
        help="Add a local NVMe drive to the named node, in addition to "
        "any drives from --client-nvme. Repeat for more drives.",
    )
    ccp.add_argument(
        "--root-size",
        dest="root_size",
        default=None,
        help="Root (OS) disk size per node, suffix M or G (e.g. 16G)",
    )
    _add_disk_option_args(ccp, every_node=True)
    ccp.add_argument(
        "-N",
        "--nic",
        action="append",
        default=None,
        metavar="TYPE[:KEY=VALUE,...]",
        help="Extra NIC applied to every node; repeat for multiple. "
        "Same syntax as `ltvm create --nic`.",
    )
    _add_eth0_speed_arg(ccp, " on every node")
    ccp.add_argument(
        "--numa-nodes",
        dest="numa_nodes",
        type=int,
        default=0,
        metavar="N",
        help="Simulated NUMA nodes on every node, as "
        "`ltvm create --numa-nodes`",
    )
    _add_numa_dist_args(ccp, "for every node")
    ccp.add_argument(
        "--backend",
        choices=["native", "whpx"],
        default=None,
        help=(
            "How the nodes run. whpx uses Windows QEMU on the "
            "Windows Hypervisor Platform from WSL2. The default is "
            "/etc/ltvm.conf's [whpx] default, else native. See docs/WHPX.md."
        ),
    )
    ccp.add_argument(
        "--no-fork",
        action="store_true",
        help="Boot every node independently, even when nodes can share a boot",
    )
    ccp.add_argument(
        "--no-ksm",
        dest="no_ksm",
        action="store_true",
        help="Keep every node's memory out of the host's page merging "
        "(KSM), as `ltvm create --no-ksm`",
    )
    ccp.add_argument(
        "--host-node",
        dest="host_node",
        type=int,
        default=-1,
        metavar="N",
        help="Bind every node to host NUMA node N, as "
        "`ltvm create --host-node`",
    )
    ccp.add_argument(
        "--guest-reclaim",
        dest="guest_reclaim",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Guest memory reclaim on every node, as "
        "`ltvm create --guest-reclaim`",
    )
    ccp.add_argument(
        "--kdump",
        dest="kdump",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="In-guest kdump on every node, as `ltvm create --kdump`",
    )
    ccp.add_argument(
        "--page-reporting",
        dest="page_reporting",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Free page reporting on every node, as "
        "`ltvm create --page-reporting`",
    )
    ccp.add_argument(
        "--pin",
        dest="pin",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Pin every node's vCPUs to host cores of their own, as "
        "`ltvm create --pin`",
    )
    ccp.add_argument(
        "--l3-bind",
        dest="l3_bind",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Bind each node's QEMU to one L3 cache group, as "
        "`ltvm create --l3-bind`",
    )
    ccp.add_argument(
        "--shmrdma",
        dest="shmrdma",
        nargs="?",
        const="auto",
        default="",
        metavar="SOCKET",
        help="A shmrdma device on every node, with LNet on o2ib over it, "
        "as `ltvm create --shmrdma`",
    )
    ccp.add_argument(
        "--p2pmem",
        dest="p2pmem",
        default="",
        metavar="SIZE[:near=NIC]",
        help="P2PDMA memory on every client node, as `ltvm create --p2pmem`",
    )
    ccp.add_argument(
        "--kernel-args",
        dest="kernel_args",
        default=None,
        metavar="ARGS",
        help="Extra kernel command-line arguments for every node, as "
        "`ltvm create --kernel-args`",
    )
    ccp.add_argument(
        "--owner",
        "--owner-id",
        dest="owner_id",
        default=None,
        metavar="ID",
        help="Opaque lifecycle owner/session ID, applied to every node",
    )
    ccp.add_argument(
        "--image-lustre",
        dest="image_lustre",
        action="store_true",
        help="Then configure the cluster to run its images' Lustre, with "
        "no tree or build: `ltvm cluster deploy NAME --image-lustre`",
    )
    ccp.add_argument(
        "--mount",
        action="store_true",
        help="With --image-lustre, mount Lustre too",
    )
    ccp.add_argument(
        "--dry-run",
        "-n",
        dest="dry_run",
        action="store_true",
        help="Print the node plan and create nothing.  Needs no root.",
    )
    ccp.add_argument(
        "--wait",
        type=_wait_seconds,
        default=0,
        metavar="SECONDS",
        help=(
            "When the host has no room for a node (memory, CPU or disk "
            "space), the node waits up to SECONDS for it instead of failing "
            "at once (default: 0)"
        ),
    )
    ccp.set_defaults(func=cmd_cluster_create)


def _add_destroy_parser(
    cluster_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    cdp = cluster_sub.add_parser(
        "destroy",
        parents=[common],
        help="Destroy one or more clusters and every node in them",
    )
    _cdp_names = cdp.add_argument("names", nargs="+", help="Cluster name(s)")
    _cdp_names.completer = complete_clusters  # type: ignore[attr-defined]
    _add_ignored_confirm_flags(cdp)
    cdp.set_defaults(func=cmd_cluster_destroy)


def _add_start_stop_parsers(
    cluster_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    cstartp = cluster_sub.add_parser(
        "start",
        parents=[common],
        help="Start every node of one or more stopped clusters",
    )
    _cstartp_names = cstartp.add_argument(
        "names", nargs="+", help="Cluster name(s)"
    )
    _cstartp_names.completer = complete_clusters  # type: ignore[attr-defined]
    cstartp.add_argument(
        "--wait",
        type=_wait_seconds,
        default=0,
        metavar="SECONDS",
        help=(
            "When the host has no room for the VM (memory or CPU), wait up "
            "to SECONDS for it instead of failing at once (default: 0)"
        ),
    )
    cstartp.set_defaults(func=cmd_cluster_start)

    cstopp = cluster_sub.add_parser(
        "stop",
        parents=[common],
        help="Stop every node of one or more running clusters",
    )
    _cstopp_names = cstopp.add_argument(
        "names", nargs="+", help="Cluster name(s)"
    )
    _cstopp_names.completer = complete_clusters  # type: ignore[attr-defined]
    cstopp.add_argument(
        "--force",
        action="store_true",
        help="Cut the power without first flushing each node's root "
        "filesystem over ssh",
    )
    cstopp.set_defaults(func=cmd_cluster_stop)


def _add_deploy_parser(
    cluster_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    from ltvm_pkg.vm_cluster import IP_FAMILIES

    cdpl = cluster_sub.add_parser(
        "deploy",
        parents=[common],
        help="Build and deploy Lustre to every node in a cluster",
    )
    _cdpl_name = cdpl.add_argument("name", help="Cluster name")
    _cdpl_name.completer = complete_clusters  # type: ignore[attr-defined]
    _cdpl_build = cdpl.add_argument(
        "--build",
        "--lustre-tree",
        dest="lustre_source",
        default=None,
        help="Lustre source tree to build and deploy (default: cwd)",
    )
    _cdpl_build.completer = complete_directories  # type: ignore[attr-defined]
    cdpl.add_argument(
        "--image-lustre",
        dest="image_lustre",
        action="store_true",
        help="Build and install nothing: run the Lustre each node's image "
        "was built with (a fetched image's packaged Lustre), and only make "
        "the nodes one cluster (hosts, pdsh, cfg/local.sh).  ldiskfs only",
    )
    cdpl.add_argument(
        "--mount", action="store_true", help="Mount Lustre after deploying"
    )
    cdpl.add_argument(
        "--mount-timeout",
        dest="mount_timeout",
        type=int,
        default=None,
        metavar="SECONDS",
        help="Time limit for llmount.sh under --mount (default: 3 "
        "minutes plus 1 per target, 3 per target on ZFS)",
    )
    cdpl.add_argument(
        "--server-only",
        dest="server_only",
        action="store_true",
        help="Build for and deploy to the server nodes (MGS, MDS, OSS) "
        "only, leaving pure clients as they are; with --mount, mount the "
        "servers only.  With --client-only, puts two Lustre trees on one "
        "cluster, e.g. 2.15 servers and a master client",
    )
    cdpl.add_argument(
        "--client-only",
        dest="client_only",
        action="store_true",
        help="Build for and deploy to the pure client nodes only, leaving "
        "the servers as they are",
    )
    _cdpl_node = cdpl.add_argument(
        "--node",
        dest="only_nodes",
        action="append",
        default=None,
        metavar="VM",
        help="Build for and deploy to this node only (repeatable), leaving "
        "the rest as they are",
    )
    _cdpl_node.completer = complete_vms  # type: ignore[attr-defined]
    cdpl.add_argument(
        "--userspace-only",
        dest="userspace_only",
        action="store_true",
        help="Deploy only userspace (tools, tests) from the existing "
        "staging, without building -- skip kernel modules and depmod",
    )
    cdpl.add_argument(
        "--force-compat",
        dest="force_compat",
        action="store_true",
        help="Override a Lustre-tree compatibility refusal (not errors)",
    )
    cdpl.add_argument(
        "--configure",
        help="Extra configure arguments for the build, as for `build "
        "lustre` (e.g. --configure=--enable-crypto)",
    )
    cdpl.add_argument(
        "--zfs",
        action="store_true",
        help="Ship ZFS and run the cluster on it (implies --fstype zfs)",
    )
    _cdpl_zfsv = cdpl.add_argument(
        "--zfs-version",
        dest="zfs_version",
        default=None,
        metavar="VER",
        help="OpenZFS release to use (implies --zfs)",
    )
    _cdpl_zfsv.completer = complete_zfs_versions  # type: ignore[attr-defined]
    cdpl.add_argument(
        "--zfs-source",
        dest="zfs_source",
        default=None,
        metavar="DIR",
        help="Build OpenZFS from this source tree instead of a release, "
        "and ship it (implies --zfs)",
    )
    cdpl.add_argument(
        "--dkms",
        action="store_true",
        help="Ship modules that dkms built from Lustre's and ZFS's DKMS "
        "packages (implies --zfs)",
    )
    cdpl.add_argument(
        "--zfs-arc-max",
        dest="zfs_arc_max",
        default=None,
        metavar="SIZE",
        help="Cap on the ZFS ARC of each ZFS node: auto (default: a "
        "quarter of the node's memory, at least 640M), off, a size or "
        "a share of memory (30%%), as for deploy-lustre",
    )
    cdpl.add_argument(
        "--e2fsprogs",
        default=None,
        metavar="BUILD",
        help="Install this e2fsprogs over the image's own on every node "
        "with RPM packages, as for deploy-lustre: a directory of RPMs, a "
        "release (1.47.4-wc2), a Jenkins build (e2fsprogs-reviews/1612) or "
        "a URL",
    )
    cdpl.add_argument(
        "--fstype",
        choices=FSTYPES,
        default=None,
        help="OSD backend written into the cluster's cfg/local.sh "
        "(default: the backend of the last deploy, else ldiskfs).  wbcfs "
        "is Lustre's experimental in-memory one: a target is empty again "
        "after each mount",
    )
    for _role, _what in (("mdt", "MDTs"), ("ost", "OSTs"), ("mgt", "MGT")):
        cdpl.add_argument(
            f"--{_role}-fstype",
            dest=f"{_role}_fstype",
            choices=FSTYPES,
            default=None,
            help=f"OSD backend of the {_what} where it is not --fstype's, "
            f"e.g. --fstype ldiskfs --ost-fstype zfs.  Kept by later deploys "
            f"until one gives --fstype or --zfs",
        )
    cdpl.add_argument(
        "--ip-family",
        dest="ip_family",
        choices=list(IP_FAMILIES),
        default=None,
        help="Address family of the cluster's NIDs; ipv6 needs a tcp "
        "extra NIC (default: the family of the last deploy, else ipv4)",
    )
    cdpl.add_argument(
        "--ost-count",
        dest="ost_count",
        type=int,
        default=None,
        metavar="N",
        help="Run N OSTs; those past the OSS disks are file-backed, "
        "spread over the OSS nodes.  Kept by later deploys; 0 goes back "
        "to one OST per disk.",
    )
    cdpl.add_argument(
        "--mdt-placement",
        dest="mdt_placement",
        choices=list(MDT_PLACEMENTS),
        default=None,
        help="How MDTs go across MDS hosts: round-robin as Autotest does "
        "(mds1 and mds3 on the first of two hosts, mds2 and mds4 on the "
        "second), or consecutive (each host's MDTs in a run).  Kept by "
        "later deploys; default round-robin.",
    )
    cdpl.set_defaults(func=cmd_cluster_deploy)


def _add_llmount_parsers(
    cluster_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    """Register ``ltvm cluster llmount`` and ``llumount``."""
    cllm = cluster_sub.add_parser(
        "llmount",
        parents=[common],
        help="Mount (or unmount) Lustre across a cluster",
    )
    _cllm_name = cllm.add_argument("name", help="Cluster name")
    _cllm_name.completer = complete_clusters  # type: ignore[attr-defined]
    cllm.add_argument(
        "--cleanup",
        action="store_true",
        help="Unmount: run llmountcleanup.sh && lustre_rmmod "
        "(same as `ltvm cluster llumount`)",
    )
    cllm.add_argument(
        "--server-only",
        dest="server_only",
        action="store_true",
        help="Mount the servers only, no clients",
    )
    cllm.add_argument(
        "--no-format",
        dest="no_format",
        action="store_true",
        help="Mount the file system the disks already hold, without "
        "formatting them",
    )
    cllm.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Command timeout in seconds (default: 300)",
    )
    cllm.set_defaults(func=cmd_cluster_llmount)

    cllum = cluster_sub.add_parser(
        "llumount",
        parents=[common],
        help="Unmount Lustre across a cluster (same as llmount --cleanup)",
    )
    _cllum_name = cllum.add_argument("name", help="Cluster name")
    _cllum_name.completer = complete_clusters  # type: ignore[attr-defined]
    cllum.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Command timeout in seconds (default: 300)",
    )
    cllum.set_defaults(
        func=cmd_cluster_llmount, cleanup=True, server_only=False
    )


def _add_krb5_parser(
    cluster_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    ckp = cluster_sub.add_parser(
        "krb5",
        parents=[common],
        help="Set up Kerberos on every node (KDC on the MDS), for sanity-krb5",
    )
    _ckp_name = ckp.add_argument("name", help="Cluster name")
    _ckp_name.completer = complete_clusters  # type: ignore[attr-defined]
    ckp.add_argument(
        "--realm",
        default="LTVM.TEST",
        help="Kerberos realm (default: LTVM.TEST)",
    )
    ckp.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="Per-step timeout in seconds (default: 600)",
    )
    ckp.set_defaults(func=cmd_cluster_krb5)


def _add_status_parser(
    cluster_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    csp = cluster_sub.add_parser(
        "status", parents=[common], help="Show a cluster's nodes and state"
    )
    _csp_name = csp.add_argument("name", help="Cluster name")
    _csp_name.completer = complete_clusters  # type: ignore[attr-defined]
    csp.add_argument(
        "--wait-recovery",
        type=int,
        metavar="SECS",
        help="Wait up to SECS for the cluster to be ready after a "
        "failover: every target mounted once and out of recovery, every "
        "client and MDT import FULL or IDLE, and no node unreachable "
        "but a failed primary whose partner holds its targets.  Exit 1, "
        "with what blocked it and when, if it is not",
    )
    csp.set_defaults(func=cmd_cluster_status)


def _add_failover_parsers(
    cluster_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    """Register ``ltvm cluster failover`` and ``failback``."""
    cfop = cluster_sub.add_parser(
        "failover",
        parents=[common],
        help="Fault a server and mount its targets on its failover partner",
        description="Take NODE down by --how, then mount its targets on "
        "its partner through the test framework (run on the first "
        "client).  Returns once the mounts finish or fail; it does not "
        "wait for recovery: `cluster status` shows it.",
    )
    _cfop_name = cfop.add_argument("name", help="Cluster name")
    _cfop_name.completer = complete_clusters  # type: ignore[attr-defined]
    _cfop_node = cfop.add_argument("node", help="The primary server")
    _cfop_node.completer = complete_cluster_members  # type: ignore[attr-defined]
    from ltvm_pkg.cluster_failover import HOWS

    cfop.add_argument(
        "--how",
        choices=list(HOWS),
        default="umount",
        help="How the primary goes down: "
        + "; ".join(f"{k}: {v}" for k, v in HOWS.items())
        + " (default: umount)",
    )
    cfop.add_argument(
        "--hold",
        action="store_true",
        help="freeze/split-brain: leave the primary frozen or cut off; "
        "`cluster failback` restores it",
    )
    cfop.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="Timeout for the mounts, in seconds (default: 600)",
    )
    cfop.set_defaults(func=cmd_cluster_failover)

    cfbp = cluster_sub.add_parser(
        "failback",
        parents=[common],
        help="Restore a failed-over server and move its targets back",
        description="Start NODE, resume it, or restore its link, as "
        "`cluster failover` left it; then move its targets back from "
        "the partner.  It does not wait for recovery.",
    )
    _cfbp_name = cfbp.add_argument("name", help="Cluster name")
    _cfbp_name.completer = complete_clusters  # type: ignore[attr-defined]
    _cfbp_node = cfbp.add_argument("node", help="The primary server")
    _cfbp_node.completer = complete_cluster_members  # type: ignore[attr-defined]
    cfbp.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="Timeout for the boot and for the mounts, in seconds "
        "(default: 600)",
    )
    cfbp.set_defaults(func=cmd_cluster_failback)


def _add_exec_parser(
    cluster_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    cep = cluster_sub.add_parser(
        "exec",
        parents=[common],
        help="Run a command on every node holding a role (or on one node)",
    )
    _cep_name = cep.add_argument("name", help="Cluster name")
    _cep_name.completer = complete_clusters  # type: ignore[attr-defined]
    _cep_target = cep.add_argument(
        "target", help="Role (mgs/mds/oss/client) or a single node name"
    )
    _cep_target.completer = complete_cluster_members  # type: ignore[attr-defined]
    cep.add_argument(
        "--timeout",
        type=int,
        default=120,
        help="Per-node command timeout in seconds (default: 120).  Must "
        "come before the role -- everything after it is the command.",
    )
    # REMAINDER so the command keeps its own flags verbatim: `cluster
    # exec co2 oss lctl dl -t` must not have -t parsed as one of ours.
    # The cost is that ltvm's own flags have to precede the role, the
    # same bargain ssh and sudo make.  The dest must not be `command`,
    # which the top-level subparsers own.
    cep.add_argument(
        "exec_command",
        nargs=argparse.REMAINDER,
        metavar="COMMAND...",
        help="Command to run; everything after the role is passed "
        "through untouched, flags included",
    )
    cep.set_defaults(func=cmd_cluster_exec)


def _add_list_parser(
    cluster_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    clp = cluster_sub.add_parser(
        "list", parents=[common], help="List all clusters"
    )
    clp.set_defaults(func=cmd_cluster_list)


def _add_ssh_parser(
    cluster_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    cssh = cluster_sub.add_parser(
        "ssh",
        parents=[common],
        help="Open an interactive ssh session on one node of a cluster",
    )
    _cssh_name = cssh.add_argument("name", help="Cluster name")
    _cssh_name.completer = complete_clusters  # type: ignore[attr-defined]
    _cssh_target = cssh.add_argument(
        "target", help="Role (first node holding it) or a node name"
    )
    _cssh_target.completer = complete_cluster_members  # type: ignore[attr-defined]
    # Not `command`: that dest belongs to the top-level subparsers.
    cssh.add_argument(
        "exec_command",
        nargs=argparse.REMAINDER,
        metavar="COMMAND...",
        help="Optional command to run instead of an interactive shell; "
        "everything after the target is passed through untouched, so "
        "ltvm's own flags have to precede the target",
    )
    cssh.set_defaults(func=cmd_cluster_ssh)
