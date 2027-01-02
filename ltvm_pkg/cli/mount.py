"""``ltvm llmount`` and ``llumount``, and the same under ``ltvm cluster``.

One handler and one set of options for all four: a single VM is a cluster
of one node (vm_state.load_nodes), and lustre_mount does the work.
"""

from __future__ import annotations

import argparse
import json
import sys

from ltvm_pkg.cli.shared_args import Subparsers
from ltvm_pkg.cli.util import (
    EXIT_NOT_FOUND,
    EXIT_OK,
    _error,
    _stdout_to_stderr,
)
from ltvm_pkg.completion import complete_any, complete_clusters
from ltvm_pkg.deploy_options import MOUNT_OPTIONS, TIMEWARP_OPTIONS
from ltvm_pkg.timewarp import Timewarp
from ltvm_pkg.vm_options import add_options


def cmd_mount(args: argparse.Namespace) -> int:
    """Mount or unmount Lustre on a VM or across a cluster."""
    from ltvm_pkg.lustre_mount import ScriptFailed

    use_json = args.json
    action = "unmount" if args.cleanup else "mount"
    for option in MOUNT_OPTIONS if args.cleanup else ():
        value = getattr(args, option.name, None)
        if value or (value is False and option.spelling == "tristate"):
            (typed,) = option.words(value)
            return _error(f"{typed} has no effect with --cleanup", use_json)
    try:
        with _stdout_to_stderr(use_json):
            warp = _act(args, action)
    except ScriptFailed as e:
        if use_json:  # It has a status to report too.
            _report(args, action, e.rc)
        raise
    if use_json:
        _report(args, action, 0, warp)
    return EXIT_OK


def _report(
    args: argparse.Namespace,
    action: str,
    rc: int,
    warp: Timewarp | None = None,
) -> None:
    doc = {args.kind: args.name, "action": action, "rc": rc}
    if warp:
        doc["timewarp"] = warp.record()
    print(json.dumps(doc))


def _act(args: argparse.Namespace, action: str) -> Timewarp | None:
    from ltvm_pkg import lustre_mount
    from ltvm_pkg.vm_state import (
        ClusterNotFound,
        CommandError,
        VMNotFound,
        load_nodes,
    )

    try:
        # The plain command takes a cluster's name too, if no VM has it.
        others = ["cluster"] if args.kind == "vm" else []
        nodes = load_nodes(args.name, args.kind, *others)
    except (VMNotFound, ClusterNotFound) as e:
        raise CommandError(str(e), EXIT_NOT_FOUND) from e
    args.kind = "vm" if nodes.single else "cluster"
    warp = Timewarp.of(args, args.name)
    with lustre_mount.working_on(nodes, action):
        if args.cleanup:
            lustre_mount.unmount(nodes, args.timeout, warp)
        else:
            options = lustre_mount.MountOptions.of(args, warp)
            lustre_mount.warn_of_cluster(nodes, options.real_nids)
            lustre_mount.mount(nodes, options)
    if warp:
        print(warp.report(), file=sys.stderr)
    return warp


def add_parsers(
    sub: Subparsers, common: argparse.ArgumentParser, kind: str
) -> None:
    """Register both commands, for a *kind* of "vm" or "cluster"."""
    what, where, prefix, complete = {
        "vm": ("VM or cluster name", "inside a VM", "ltvm", complete_any),
        "cluster": (
            "Cluster name",
            "across a cluster",
            "ltvm cluster",
            complete_clusters,
        ),
    }[kind]
    # --cleanup is the older spelling of llumount, and scripts use it.
    for command in ("llmount", "llumount"):
        mounts = command == "llmount"
        sp = sub.add_parser(
            command,
            parents=[common],
            help=f"Mount (or unmount) Lustre {where}"
            if mounts
            else f"Unmount Lustre {where} (same as llmount --cleanup)",
        )
        name = sp.add_argument(
            "name", metavar="vm" if kind == "vm" else None, help=what
        )
        name.completer = complete  # type: ignore[attr-defined]
        if mounts:
            sp.add_argument(
                "--cleanup",
                action="store_true",
                help="Unmount: run llmountcleanup.sh && lustre_rmmod "
                f"(same as `{prefix} llumount`)",
            )
            add_options(sp, MOUNT_OPTIONS, whiteouts={})
        if kind == "vm":
            add_options(sp, TIMEWARP_OPTIONS)
        sp.add_argument(
            "--timeout",
            type=int,
            default=None,
            help="Time limit in seconds for the cleanup and llmount.sh "
            "together (default: 3 minutes plus 1 per target, or 3 on ZFS; "
            "300 for an unmount)"
            if mounts
            else "Time limit in seconds (default: 300)",
        )
        sp.set_defaults(func=cmd_mount, kind=kind)
        if not mounts:
            sp.set_defaults(cleanup=True)
