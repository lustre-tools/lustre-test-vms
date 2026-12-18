"""CLI layer for ``ltvm bisect``: commits / subtests / resume / status / stop over
``ltvm_pkg.bisect``."""

from __future__ import annotations

import argparse
from typing import Any

from ltvm_pkg.cli.util import EXIT_ERROR, _error


def _call(name: str, args: argparse.Namespace) -> int:
    """Run a bisect handler, mapping its failures to exit codes.  Fetched
    by name at call time so tests can patch ``ltvm_pkg.bisect``."""
    from ltvm_pkg import bisect
    from ltvm_pkg.bisect_hosts import HostError

    fn: Any = getattr(bisect, name)
    try:
        return int(fn(args))
    except SystemExit as e:
        return int(e.code) if e.code is not None else EXIT_ERROR
    except (HostError, RuntimeError) as e:
        return _error(str(e), args.json)


def cmd_bisect_commits(args: argparse.Namespace) -> int:
    """Bisect a range of Lustre commits, several a round."""
    return _call("cmd_bisect_commits", args)


def cmd_bisect_resume(args: argparse.Namespace) -> int:
    """Continue a stopped bisect."""
    return _call("cmd_bisect_resume", args)


def cmd_bisect_status(args: argparse.Namespace) -> int:
    """Show where a bisect stands."""
    return _call("cmd_bisect_status", args)


def cmd_bisect_stop(args: argparse.Namespace) -> int:
    """Stop a bisect's runner."""
    return _call("cmd_bisect_stop", args)


def cmd_bisect_subtests(args: argparse.Namespace) -> int:
    """Find the earlier subtests a failing subtest needs."""
    return _call("cmd_bisect_subtests", args)
