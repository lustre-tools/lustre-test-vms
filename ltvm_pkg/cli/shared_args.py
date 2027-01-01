"""Argument-parser pieces that several command groups share.

Each ``ltvm_pkg/cli`` module registers the parsers of its own commands
beside their ``cmd_*`` handlers, and ``build_parser`` in ``ltvm`` calls
those in turn.  What more than one group needs is here: the parent parsers
for ``parents=``, the arguments some commands have in common, and their
argparse types.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Any, TypeAlias

from ltvm_pkg.completion import (
    complete_kernels,
    complete_targets,
    complete_variants,
)
from ltvm_pkg.vm_options import _wait_seconds

# What add_subparsers() returns: where a command, or a group's action,
# is registered.
Subparsers: TypeAlias = "argparse._SubParsersAction[argparse.ArgumentParser]"

# Dest used for the --target flag on subcommands that ALSO accept a
# positional target.  We don't write to `args.target` directly from
# --target so that both sources can be reconciled (and a conflict
# detected) after argparse completes.  See _reconcile_target_args()
# in `ltvm`.
_TARGET_FLAG_DEST = "_target_flag"

# Set by a subcommand whose trailing positionals may have options among
# them: the dest that parse_cli(), in `ltvm`, appends leftover
# words to.
_EXTRA_POSITIONALS_DEST = "_extra_positionals"


def add_force_removal_arg(subparser: argparse.ArgumentParser) -> None:
    """--force of the commands that remove a target's local artifacts."""
    subparser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Remove local artifacts even though stopped VMs use them: "
        "those VMs can never be started again.  Never under a running VM.",
    )


def _add_target_arg(
    subparser: argparse.ArgumentParser,
    *,
    required: bool = False,
    positional_name: str = "target",
) -> None:
    """Attach both a positional target and a --target flag.

    Both are optional at parse time (nargs="?" / default=None); the
    cli.py reconciler enforces presence/conflict after parsing.  The
    --target flag help text is suppressed to keep --help output clean
    --the positional form is the primary, documented spelling.
    """
    help_text = "OS target (e.g. rocky9); also accepts --target"
    if required:
        help_text += " (required)"
    pos = subparser.add_argument(
        positional_name,
        nargs="?",
        default=None,
        help=help_text,
    )
    pos.completer = complete_targets  # type: ignore[attr-defined]
    flag = subparser.add_argument(
        "--target",
        dest=_TARGET_FLAG_DEST,
        default=None,
        help=argparse.SUPPRESS,
    )
    flag.completer = complete_targets  # type: ignore[attr-defined]


def _add_ignored_confirm_flags(sp: argparse.ArgumentParser) -> None:
    """--force/--yes for a destroy, which never prompts.

    They change nothing; accepting them saves the retry a habitual
    `--force` or `--yes` would otherwise cost.
    """
    sp.add_argument(
        "--force",
        "-f",
        "--yes",
        "-y",
        dest="force",
        action="store_true",
        help="Accepted and ignored: destroy never asks for confirmation",
    )


def _mem_floor_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--disk-floor",
        dest="disk_floor",
        default=None,
        metavar="SIZE",
        help="With a memory snapshot, refuse it when the snapshot "
        "directory's filesystem would keep less than SIZE free after it "
        "(default [storage] vm_free_floor in /etc/ltvm.conf, else 15G; 0 "
        "turns the check off)",
    )


def _mem_wait_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--wait",
        type=_wait_seconds,
        default=0,
        metavar="SECONDS",
        help="With a memory snapshot, when the host's VM memory budget is "
        "full, wait up to SECONDS for room to start each node that was not "
        "running (default: 0)",
    )


# --no-update is taken before the subcommand and after it.  SUPPRESS,
# not a False default: a subparser's default would overwrite the
# top-level parser's True in the shared namespace.
_NO_UPDATE_ARGS = ("--no-update",)
_NO_UPDATE_KWARGS: dict[str, Any] = {
    "action": "store_true",
    "default": argparse.SUPPRESS,
    "help": "Skip the self-update check for this run, even in auto mode "
    "(or set LTVM_NO_UPDATE=1)",
}


@dataclass(frozen=True)
class ParentParsers:
    """The parent parsers: options that commands of several groups take,
    given to ``add_parser(parents=[...])``."""

    common: argparse.ArgumentParser
    kernel: argparse.ArgumentParser
    force: argparse.ArgumentParser
    variant: argparse.ArgumentParser
    zfs: argparse.ArgumentParser
    lustre: argparse.ArgumentParser
    force_compat: argparse.ArgumentParser


def shared_parents() -> ParentParsers:
    # Common flags accepted by all subcommands
    common = argparse.ArgumentParser(add_help=False)
    # These are accepted by a command group and by its actions alike,
    # so they default to SUPPRESS: a subparser's default would overwrite
    # the group's value (`build --arch aarch64 lustre` built x86_64).
    # _LtvmParser fills the real defaults in afterwards.
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Machine-readable JSON output",
    )
    common.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Enable verbose logging",
    )
    common.add_argument(*_NO_UPDATE_ARGS, **_NO_UPDATE_KWARGS)
    common.add_argument(
        "--arch",
        default=argparse.SUPPRESS,
        help="Target CPU architecture override (e.g. aarch64). "
        "Defaults to the arch the target declares, else this host's.",
    )

    # Shared --kernel flag for subcommands that operate on
    # a specific kernel version within a target
    kernel_arg = argparse.ArgumentParser(add_help=False)
    _kernel_action = kernel_arg.add_argument(
        "--kernel",
        default=None,
        help="Kernel version (default: from targets.yaml)",
    )
    _kernel_action.completer = complete_kernels  # type: ignore[attr-defined]

    # Shared --force flag for build subcommands
    force_arg = argparse.ArgumentParser(add_help=False)
    force_arg.add_argument(
        "--force",
        action="store_true",
        help="Rebuild even if inputs unchanged",
    )

    # Shared --variant flag for build subcommands that operate on a
    # target's variant artifacts (e.g. MOFED).  Default 'base' is the
    # pre-variant behavior.
    variant_arg = argparse.ArgumentParser(add_help=False)
    _variant_action = variant_arg.add_argument(
        "--variant",
        default="base",
        metavar="NAME",
        help="Target variant to build (default: base). "
        "E.g. 'mofed' to layer MOFED on top of the base.",
    )
    _variant_action.completer = complete_variants  # type: ignore[attr-defined]
    variant_arg.add_argument(
        "--mofed-version",
        default=None,
        metavar="VER",
        help="Override mofed_version param for the mofed variant. "
        "Folds into the variant's input hash.",
    )

    # Shared ZFS flags.  ZFS is a per-build option, not a property of a
    # target: it is built between the kernel and Lustre and installed
    # into the VM at deploy time, so nothing about a target's
    # container, kernel or image artifacts depends on it.
    zfs_arg = argparse.ArgumentParser(add_help=False)
    zfs_arg.add_argument(
        "--zfs",
        action="store_true",
        default=False,
        help="Build ZFS against this kernel and build Lustre "
        "--with-zfs, producing osd-zfs alongside osd-ldiskfs",
    )
    zfs_arg.add_argument(
        "--zfs-version",
        default=None,
        metavar="VER",
        help="OpenZFS release to use (default: the target's zfs.version "
        "in targets.yaml).  Implies --zfs.",
    )
    zfs_arg.add_argument(
        "--zfs-source",
        dest="zfs_source",
        default=None,
        metavar="DIR",
        help="Build OpenZFS from this source tree (a git checkout, or an "
        "unpacked tree) instead of a release, as version "
        "<META version>-src-<digest of its files>.  Implies --zfs.",
    )

    # How a Lustre tree is built, for every command that does it in a
    # build container (cli.build._build_lustre_as_asked).
    lustre_arg = argparse.ArgumentParser(add_help=False)
    lustre_arg.add_argument(
        "--enable-server",
        action="store_true",
        default=False,
        help="Force --enable-server (default: per targets.yaml)",
    )
    lustre_arg.add_argument(
        "--disable-server",
        action="store_true",
        default=False,
        help="Force --disable-server",
    )
    lustre_arg.add_argument(
        "--configure",
        help="Extra configure arguments (quoted string), e.g. "
        "--configure --with-o2ib=no.  The = form works too.",
    )
    lustre_arg.add_argument(
        "--lnds",
        default=None,
        metavar="LIST",
        help="Also build these hardware LNDs, comma-separated: kfi "
        "(kfilnd, against HPE's kfabric, built here for the kernel), "
        "efa (efalnd, against Amazon's efa_verbs.h), or all.  "
        "The modules ship and load, but no VM can bring up either "
        "network: both need hardware.",
    )
    lustre_arg.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=None,
        help="Parallel jobs for Lustre, and for ZFS (default: this build's "
        "share of the host build budget)",
    )
    lustre_arg.add_argument(
        "--dkms",
        action="store_true",
        default=False,
        help="Replace the staged modules, ZFS's too, with ones dkms built "
        "from Lustre's and ZFS's DKMS packages (RHEL family targets).  "
        "Implies --zfs for a server build.",
    )

    # Shared --force-compat flag for subcommands that gate on Lustre-tree
    # compatibility (build + deploy paths).  'refuse' status is bypassed
    # when set; hard errors (parse/IO) are never bypassed.
    force_compat_arg = argparse.ArgumentParser(add_help=False)
    force_compat_arg.add_argument(
        "--force-compat",
        action="store_true",
        help=(
            "Override a Lustre-tree compatibility refusal (not errors).  "
            "Only affects paths that actually invoke the compat gate: "
            "build commands always, and deploy-lustre only when it "
            "rebuilds from source (not bundled snapshots or "
            "--userspace-only, which rely on prior-vetted artifacts)."
        ),
    )

    return ParentParsers(
        common=common,
        kernel=kernel_arg,
        force=force_arg,
        variant=variant_arg,
        zfs=zfs_arg,
        lustre=lustre_arg,
        force_compat=force_compat_arg,
    )
