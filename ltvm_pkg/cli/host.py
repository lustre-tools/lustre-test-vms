"""CLI layer for ``ltvm host``: what this host would admit now."""

from __future__ import annotations

import argparse


def cmd_host_capacity(args: argparse.Namespace) -> int:
    """Report the host's admittable memory, CPU and running queues."""
    from ltvm_pkg import host_capacity

    return host_capacity.cmd_host_capacity(args)
