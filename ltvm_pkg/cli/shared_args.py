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
    complete_directories,
    complete_kernels,
    complete_targets,
    complete_variants,
)
from ltvm_pkg.nic_spec import DEFAULT_SPEED, NicSpecError, parse_speed
from ltvm_pkg.vm_state import DISK_CACHE_MODES, DISK_PREALLOC_MODES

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


def _add_disk_option_args(
    parser: argparse.ArgumentParser, every_node: bool = False
) -> None:
    """--disk-dir, --disk-cache and --disk-prealloc, for create and
    cluster create."""
    each = "  Applies to every node with its own disks." if every_node else ""
    disk_dir = parser.add_argument(
        "--disk-dir",
        dest="disk_dir",
        default=None,
        metavar="DIR",
        help="Create MDT/OST and NVMe disks in DIR (absolute, existing) "
        "instead of the overlays directory, e.g. on another filesystem." + each,
    )
    disk_dir.completer = complete_directories  # type: ignore[attr-defined]
    parser.add_argument(
        "--disk-floor",
        dest="disk_floor",
        default=None,
        metavar="SIZE",
        help="Refuse (or with --wait, wait) while the filesystem for the "
        "VM's overlay or data disks would keep less than SIZE free once "
        "the VM has grown (its root overlay and half its data disks); 0 "
        "turns the check off (default [storage] vm_free_floor in "
        "/etc/ltvm.conf, else 15G)." + each,
    )
    parser.add_argument(
        "--disk-cache",
        dest="disk_cache",
        choices=DISK_CACHE_MODES,
        default=None,
        metavar="MODE",
        help="QEMU cache= mode for the root overlay and the MDT/OST and "
        "NVMe disks: "
        + ", ".join(DISK_CACHE_MODES)
        + ".  Unset is unsafe (no host fsync on guest flushes), or "
        "/etc/ltvm.conf's [storage] disk_cache; 'none' bypasses the host "
        "page cache.  Shared failover disks are always none." + each,
    )
    parser.add_argument(
        "--disk-prealloc",
        dest="disk_prealloc",
        nargs="?",
        const="falloc",
        choices=DISK_PREALLOC_MODES,
        default=None,
        metavar="MODE",
        help="Create MDT/OST and NVMe disks fully allocated (without this "
        "option they are sparse): falloc, when no MODE is given (full when "
        "the filesystem will not), or --disk-prealloc=full to write them "
        "out.  The guest's discards then leave them allocated." + each,
    )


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


def _wait_seconds(value: str) -> int:
    """argparse type for --wait: a whole, non-negative number of seconds."""
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"not a whole number of seconds: {value!r}"
        ) from None
    if seconds < 0:
        raise argparse.ArgumentTypeError(f"cannot wait {seconds}s")
    return seconds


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


def _speed_arg(value: str) -> int:
    """--eth0-speed's value, as parse_speed reads it."""
    try:
        return parse_speed(value)
    except NicSpecError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _add_eth0_speed_arg(p: argparse.ArgumentParser, where: str = "") -> None:
    """--eth0-speed, for create and cluster create."""
    p.add_argument(
        "--eth0-speed",
        dest="eth0_speed",
        type=_speed_arg,
        default=None,
        metavar="MBPS",
        help=(
            f"Link speed the mgmt NIC (eth0) advertises{where}, in Mbps; "
            f"0 or 'none' advertises none.  Default {DEFAULT_SPEED}, "
            "from which LNet's socklnd picks conns_per_peer 4; an extra "
            "NIC takes speed= in its --nic spec."
        ),
    )


def _add_numa_dist_args(p: argparse.ArgumentParser, where: str) -> None:
    """--numa-dist and --numa-dist-file, one or the other."""
    g = p.add_mutually_exclusive_group()
    g.add_argument(
        "--numa-dist",
        dest="numa_dist",
        default=None,
        metavar="MATRIX",
        help=(
            f"NUMA distance table {where}, rows split by ';' and values "
            "by ',', e.g. '10,15,17;15,10,15;17,15,10': N x N for "
            "--numa-nodes N, 10 on the diagonal, 11-255 elsewhere, may "
            "be asymmetric.  Default: QEMU's 10 local, 20 remote."
        ),
    )
    g.add_argument(
        "--numa-dist-file",
        dest="numa_dist_file",
        default=None,
        metavar="FILE",
        help=(
            "Read the distance table from FILE, which holds the output "
            "of `numactl -H` (or only its 'node distances:' block)."
        ),
    )


@dataclass(frozen=True)
class ParentParsers:
    """The parent parsers: options that commands of several groups take,
    given to ``add_parser(parents=[...])``."""

    common: argparse.ArgumentParser
    kernel: argparse.ArgumentParser
    force: argparse.ArgumentParser
    variant: argparse.ArgumentParser
    zfs: argparse.ArgumentParser
    force_compat: argparse.ArgumentParser
    nesting: argparse.ArgumentParser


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

    # Shared --nesting and --disable-nesting, for create and cluster create
    _nesting_args = argparse.ArgumentParser(add_help=False)
    _nesting = _nesting_args.add_mutually_exclusive_group()
    _nesting.add_argument(
        "--nesting",
        action="store_true",
        help="On a Mac, give the guest nested virtualization (/dev/kvm), "
        "to run VMs of its own. Off by default there, because it makes "
        "the guest much slower. M3 or later. `ltvm vm set --nesting` "
        "changes it.",
    )
    _nesting.add_argument(
        "--disable-nesting",
        action="store_true",
        help="No nested virtualization on WHPX. On a Mac, the default.",
    )

    return ParentParsers(
        common=common,
        kernel=kernel_arg,
        force=force_arg,
        variant=variant_arg,
        zfs=zfs_arg,
        force_compat=force_compat_arg,
        nesting=_nesting_args,
    )
