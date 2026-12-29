"""CLI layer for ``ltvm host``: what this host would admit now."""

from __future__ import annotations

import argparse

from ltvm_pkg.cli.shared_args import Subparsers
from ltvm_pkg.cli.util import EXIT_ERROR


def cmd_host_capacity(args: argparse.Namespace) -> int:
    """Report the host's admittable memory, CPU and running queues."""
    from ltvm_pkg import host_capacity

    return host_capacity.cmd_host_capacity(args)


# ------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------


def add_parsers(sub: Subparsers, common: argparse.ArgumentParser) -> None:
    """Register ``ltvm host``: what this host would admit now, for a
    scheduler."""
    host_parser = sub.add_parser(
        "host",
        help="What this host would admit now",
    )
    host_sub = host_parser.add_subparsers(
        dest="host_command", metavar="<subcommand>"
    )
    hcp = host_sub.add_parser(
        "capacity",
        parents=[common],
        help="Admittable memory and CPU now, and the running suite "
        "queues' shares",
        description=(
            "Read the host the way pooled admission does and report the "
            "memory it would admit now (and what holds the rest), KSM, "
            "CPU headroom, how many more VMs of --mem and --vcpus it "
            "would admit, and each running suite queue's weight, share "
            "and use.  --json gives stable keys for a scheduler."
        ),
    )
    hcp.add_argument(
        "--mem",
        type=int,
        default=1792,
        help="MiB per VM for the admit counts (default 1792, the suite "
        "queue's single VM)",
    )
    hcp.add_argument(
        "--vcpus",
        type=int,
        default=4,
        help="vCPUs per VM for the admit counts (default 4)",
    )
    hcp.set_defaults(func=cmd_host_capacity)

    def _host_no_action(args: argparse.Namespace) -> int:
        host_parser.print_help()
        return EXIT_ERROR

    host_parser.set_defaults(func=_host_no_action)
