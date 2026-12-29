"""CLI layer for memory snapshots: ``ltvm cluster snapshot|restore`` and
``ltvm vm snapshot|restore --memory`` over ``ltvm_pkg.mem_snapshot``."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from ltvm_pkg.cli.shared_args import Subparsers, _mem_floor_arg, _mem_wait_arg
from ltvm_pkg.cli.util import (
    EXIT_OK,
    _claim_error,
    _error,
    _output,
    _vm_privileges,
    _vms_root_nic,
)
from ltvm_pkg.completion import complete_clusters, complete_mem_snapshot_tags


def _quiet(use_json: bool) -> Any:
    """Progress lines go to stderr under --json, so stdout stays JSON."""
    if use_json:
        return lambda msg: print(msg, file=sys.stderr)
    return print


def _floor(args: argparse.Namespace) -> int:
    from ltvm_pkg import disk_floor

    return disk_floor.floor_of(
        {"disk_floor": getattr(args, "disk_floor", None)}
    )


def _cluster_vms(name: str) -> tuple[Any, list[Any]]:
    from ltvm_pkg.vm_state import ClusterInfo, VMInfo

    cluster = ClusterInfo.load(name)
    away = [n.name for n in cluster.get_nodes() if n.host]
    if away:
        # The nodes stop and go on as one, over QMP sockets on one host.
        raise RuntimeError(
            f"cluster {name} spans hosts ({', '.join(away)} elsewhere): "
            f"its nodes cannot be saved or restored together"
        )
    return cluster, [VMInfo.load(n.name) for n in cluster.get_nodes()]


def _list(kind: str, name: str, use_json: bool) -> int:
    from ltvm_pkg import mem_snapshot

    snaps = mem_snapshot.list_snapshots(kind, name)
    _output(
        snaps if use_json else mem_snapshot.format_list(name, snaps), use_json
    )
    return EXIT_OK


def _delete(kind: str, name: str, tag: str, use_json: bool) -> int:
    from ltvm_pkg import mem_snapshot

    mem_snapshot.delete(kind, name, tag)
    _output(
        {"deleted": tag, "name": name}
        if use_json
        else f"memory snapshot '{tag}' of {name} deleted",
        use_json,
    )
    return EXIT_OK


def _create(
    kind: str,
    name: str,
    tag: str | None,
    vms: list[Any],
    cluster: Any,
    args: argparse.Namespace,
) -> int:
    from ltvm_pkg import mem_snapshot

    use_json = args.json
    manifest = mem_snapshot.create(
        kind,
        name,
        vms,
        tag or mem_snapshot.default_tag(),
        cluster=cluster,
        floor=_floor(args),
        log=_quiet(use_json),
    )
    if use_json:
        _output(
            {
                "tag": manifest["tag"],
                "name": name,
                "nodes": sorted(manifest["nodes"]),
                "bytes": manifest["bytes"],
                "timings": manifest["timings"],
            },
            use_json,
        )
    return EXIT_OK


def _restore(
    kind: str,
    name: str,
    tag: str,
    vms: list[Any],
    cluster: Any,
    args: argparse.Namespace,
) -> int:
    from ltvm_pkg import mem_snapshot

    use_json = args.json
    names = [vm.name for vm in vms]
    err = _vm_privileges(
        "ltvm restore needs root for tap setup",
        use_json,
        root_nic=_vms_root_nic(names),
    )
    if err is not None:
        return err
    manifest = mem_snapshot.load_manifest(kind, name, tag)
    timings = mem_snapshot.restore(
        manifest,
        vms,
        cluster=cluster,
        wait_seconds=getattr(args, "wait", 0) or 0,
        log=_quiet(use_json),
    )
    if use_json:
        _output({"tag": tag, "name": name, "timings": timings}, use_json)
    return EXIT_OK


def _guard(fn: Any, use_json: bool) -> int:
    from ltvm_pkg.mem_snapshot import SnapshotError
    from ltvm_pkg.vm_state import ClusterNotFound, VMNotFound

    try:
        return int(fn())
    except SnapshotError as e:
        return _error(str(e), use_json)
    except (ClusterNotFound, VMNotFound, RuntimeError) as e:
        return _error(str(e), use_json)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 1


def cmd_cluster_snapshot(args: argparse.Namespace) -> int:
    """Save a running cluster whole, list its snapshots, or delete one."""
    from ltvm_pkg.mem_snapshot import CLUSTER

    use_json = args.json

    def go() -> int:
        if args.list:
            return _list(CLUSTER, args.name, use_json)
        if args.delete:
            # The snapshot's own nodes, which may have gone since.
            from ltvm_pkg.vm_state import ClusterInfo

            names = [n.name for n in ClusterInfo.load(args.name).get_nodes()]
            err = _claim_error(names, "delete a snapshot of", use_json)
            return err or _delete(CLUSTER, args.name, args.delete, use_json)
        cluster, vms = _cluster_vms(args.name)
        names = [vm.name for vm in vms]
        err = _claim_error(names, "snapshot", use_json)
        return err or _create(CLUSTER, args.name, args.tag, vms, cluster, args)

    return _guard(go, use_json)


def cmd_cluster_restore(args: argparse.Namespace) -> int:
    """Restore a cluster to a memory snapshot, or list them."""
    from ltvm_pkg.mem_snapshot import CLUSTER

    use_json = args.json

    def go() -> int:
        if not args.tag:
            return _list(CLUSTER, args.name, use_json)
        cluster, vms = _cluster_vms(args.name)
        err = _claim_error([vm.name for vm in vms], "restore", use_json)
        return err or _restore(CLUSTER, args.name, args.tag, vms, cluster, args)

    return _guard(go, use_json)


def cmd_vm_snapshot_memory(args: argparse.Namespace) -> int:
    """`vm snapshot --memory`: the same for one VM."""
    from ltvm_pkg.mem_snapshot import VM
    from ltvm_pkg.vm_state import VMInfo

    use_json = args.json

    def go() -> int:
        if getattr(args, "list", False):
            return _list(VM, args.name, use_json)
        if args.delete:
            err = _claim_error([args.name], "delete a snapshot of", use_json)
            return err or _delete(VM, args.name, args.delete, use_json)
        vm = VMInfo.load(args.name)
        err = _claim_error([vm.name], "snapshot", use_json)
        return err or _create(VM, vm.name, args.tag, [vm], None, args)

    return _guard(go, use_json)


def cmd_vm_restore_memory(args: argparse.Namespace) -> int:
    """`vm restore --memory`: the same for one VM."""
    from ltvm_pkg.mem_snapshot import VM
    from ltvm_pkg.vm_state import VMInfo

    use_json = args.json

    def go() -> int:
        if not args.tag:
            return _list(VM, args.name, use_json)
        vm = VMInfo.load(args.name)
        err = _claim_error([vm.name], "restore", use_json)
        return err or _restore(VM, vm.name, args.tag, [vm], None, args)

    return _guard(go, use_json)


# ------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------


def add_snapshot_parsers(
    cluster_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    """Register ``ltvm cluster snapshot`` and ``restore``."""
    csnp = cluster_sub.add_parser(
        "snapshot",
        parents=[common],
        help="Save a running cluster whole (RAM, devices, disks), list "
        "its snapshots, or delete one",
        description="Pause every node, save each one's RAM, device state "
        "and disks, and resume them.  `cluster restore` brings the cluster "
        "back to that moment, as often as wanted.  See "
        "docs/CLUSTER_SNAPSHOTS.md.",
    )
    _csnp_name = csnp.add_argument("name", help="Cluster name")
    _csnp_name.completer = complete_clusters  # type: ignore[attr-defined]
    csnp.add_argument(
        "tag",
        nargs="?",
        default=None,
        help="Snapshot tag (default: snap-<date>-<time>)",
    )
    csnp.add_argument(
        "--list", action="store_true", help="List the cluster's snapshots"
    )
    _csnp_delete = csnp.add_argument(
        "--delete",
        metavar="TAG",
        default=None,
        help="Delete the named snapshot instead of creating one",
    )
    _csnp_delete.completer = complete_mem_snapshot_tags  # type: ignore[attr-defined]
    _mem_floor_arg(csnp)
    csnp.set_defaults(func=cmd_cluster_snapshot)

    crsp = cluster_sub.add_parser(
        "restore",
        parents=[common],
        help="Restore a cluster to a snapshot (or list them if no tag)",
    )
    _crsp_name = crsp.add_argument("name", help="Cluster name")
    _crsp_name.completer = complete_clusters  # type: ignore[attr-defined]
    _crsp_tag = crsp.add_argument(
        "tag",
        nargs="?",
        default=None,
        help="Snapshot tag to restore (omit to list snapshots)",
    )
    _crsp_tag.completer = complete_mem_snapshot_tags  # type: ignore[attr-defined]
    _mem_wait_arg(crsp)
    crsp.set_defaults(func=cmd_cluster_restore)
