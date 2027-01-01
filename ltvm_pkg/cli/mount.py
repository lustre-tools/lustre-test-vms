"""``ltvm llmount`` and ``llumount``, and the same under ``ltvm cluster``.

One handler and one set of options for all four: a single VM is a cluster
of one node (vm_state.load_nodes), and lustre_mount does the work.
"""

from __future__ import annotations

import argparse
import json

from ltvm_pkg.cli.shared_args import Subparsers
from ltvm_pkg.cli.util import (
    EXIT_NOT_FOUND,
    EXIT_OK,
    _error,
    _stdout_to_stderr,
)
from ltvm_pkg.completion import complete_clusters, complete_vms
from ltvm_pkg.vm_options import Option, add_options

MOUNT_OPTIONS = (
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
)


def cmd_mount(args: argparse.Namespace) -> int:
    """Mount or unmount Lustre on a VM or across a cluster."""
    from ltvm_pkg.lustre_mount import ScriptFailed

    use_json = args.json
    action = "unmount" if args.cleanup else "mount"
    for option in MOUNT_OPTIONS if args.cleanup else ():
        if getattr(args, option.name, None):
            return _error(
                f"{option.flags[0]} has no effect with --cleanup", use_json
            )
    try:
        with _stdout_to_stderr(use_json):
            _act(args, action)
    except ScriptFailed as e:
        if use_json:  # It has a status to report too.
            _report(args, action, e.rc)
        raise
    if use_json:
        _report(args, action, 0)
    return EXIT_OK


def _report(args: argparse.Namespace, action: str, rc: int) -> None:
    print(json.dumps({args.kind: args.name, "action": action, "rc": rc}))


def _act(args: argparse.Namespace, action: str) -> None:
    from ltvm_pkg import lustre_mount
    from ltvm_pkg.vm_state import (
        ClusterNotFound,
        CommandError,
        VMNotFound,
        load_nodes,
    )

    try:
        nodes = load_nodes(args.name, args.kind)
    except (VMNotFound, ClusterNotFound) as e:
        raise CommandError(str(e), EXIT_NOT_FOUND) from e
    with lustre_mount.working_on(nodes, action):
        if args.cleanup:
            lustre_mount.unmount(nodes, args.timeout)
        else:
            lustre_mount.mount(nodes, lustre_mount.MountOptions.of(args))


def add_parsers(
    sub: Subparsers, common: argparse.ArgumentParser, kind: str
) -> None:
    """Register both commands, for a *kind* of "vm" or "cluster"."""
    what, where, prefix, complete = {
        "vm": ("VM name", "inside a VM", "ltvm", complete_vms),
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
            add_options(sp, MOUNT_OPTIONS)
        sp.add_argument(
            "--timeout",
            type=int,
            default=None,
            help="Time limit for llmount.sh in seconds (default: 3 minutes "
            "plus 1 per target, or 3 on ZFS; 300 for an unmount)"
            if mounts
            else "Time limit in seconds (default: 300)",
        )
        sp.set_defaults(func=cmd_mount, kind=kind)
        if not mounts:
            sp.set_defaults(cleanup=True)
