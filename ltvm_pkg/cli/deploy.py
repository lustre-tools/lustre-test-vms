"""``ltvm deploy-lustre``: its options.  lustre_deploy does the work, for
this command and for ``ltvm cluster deploy``.
"""

from __future__ import annotations

import argparse

from ltvm_pkg.cli.shared_args import (
    _TARGET_FLAG_DEST,
    ParentParsers,
    Subparsers,
)
from ltvm_pkg.cli.util import run_handler
from ltvm_pkg.completion import complete_targets, complete_vms
from ltvm_pkg.deploy_options import DEPLOY_OPTIONS, VM_WHITEOUTS
from ltvm_pkg.vm_options import add_options


def cmd_deploy(args: argparse.Namespace) -> int:
    """Build and deploy Lustre to a VM, and mount it with --mount."""

    def deploy(args: argparse.Namespace) -> int:
        from ltvm_pkg.lustre_deploy import run

        return run(args.vm, "vm", args)

    return run_handler(deploy, args, args.json)


def add_deploy_parser(sub: Subparsers, shared: ParentParsers) -> None:
    """Register ``ltvm deploy-lustre``."""
    sp = sub.add_parser(
        "deploy-lustre",
        parents=[shared.common],
        help="Deploy Lustre to a VM",
    )
    _dep_vm = sp.add_argument("vm", help="VM name")
    _dep_vm.completer = complete_vms  # type: ignore[attr-defined]
    # Optional positional target; also accepts --target.
    _dep_target = sp.add_argument(
        "target",
        nargs="?",
        default=None,
        help="OS target for kernel modules (default: auto-detect from VM); "
        "also accepts --target",
    )
    _dep_target.completer = complete_targets  # type: ignore[attr-defined]
    sp.add_argument(
        "--lustre-tree",
        "--build",
        default=None,
        help="Path to Lustre source tree "
        "(default: bundled fetch output, else cwd)",
    )
    add_options(sp, DEPLOY_OPTIONS, whiteouts=VM_WHITEOUTS)
    _dep_tflag = sp.add_argument(
        "--target",
        dest=_TARGET_FLAG_DEST,
        default=None,
        help=argparse.SUPPRESS,
    )
    _dep_tflag.completer = complete_targets  # type: ignore[attr-defined]
    sp.set_defaults(func=cmd_deploy)
