"""CLI layer for ``ltvm bisect``: commits / subtests / resume / status / stop over
``ltvm_pkg.bisect``."""

from __future__ import annotations

import argparse
from typing import Any

from ltvm_pkg.cli.shared_args import Subparsers
from ltvm_pkg.cli.util import EXIT_ERROR, _error
from ltvm_pkg.completion import complete_directories, complete_targets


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


# ------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------


def add_parsers(sub: Subparsers, common: argparse.ArgumentParser) -> None:
    """Register ``ltvm bisect`` and its actions."""
    bisect_parser = sub.add_parser(
        "bisect",
        parents=[common],
        help="Find the commit that broke a test, several commits a round "
        "on VMs here and on other hosts",
    )
    bisect_sub = bisect_parser.add_subparsers(
        dest="bisect_action", metavar="<action>"
    )

    _add_commits_parser(bisect_sub, common)
    _add_subtests_parser(bisect_sub, common)
    _add_runner_parsers(bisect_sub, common)

    def _bisect_no_action(args: argparse.Namespace) -> int:
        bisect_parser.print_help()
        return EXIT_ERROR

    bisect_parser.set_defaults(func=_bisect_no_action)


def _bisect_run_args(bp: argparse.ArgumentParser) -> None:
    """The options `bisect commits` and `bisect subtests` share."""
    bp.add_argument(
        "--env",
        action="append",
        default=None,
        metavar="VAR=VAL",
        help="Environment for auster (repeatable)",
    )
    bp.add_argument(
        "--iterations",
        type=int,
        default=1,
        metavar="N",
        help="Repeat the subtests N times within each run (ONLY_REPEAT); "
        "a run passes only if every iteration does, and still counts as "
        "one run (its iterations share a boot)",
    )
    bp.add_argument(
        "--repeats",
        type=int,
        default=None,
        metavar="N",
        help="Runs per commit or case (default 1, or what --fail-rate "
        "needs); they may share a VM unless each gets a fresh one",
    )
    bp.add_argument(
        "--fail-rate",
        dest="fail_rate",
        type=float,
        default=None,
        metavar="P",
        help="How often one run fails on a bad commit, or on a case "
        "holding what the subtest needs (0.5 for half the runs): a "
        "commit or case passes only after enough passing runs that a "
        "failing one would have failed with --confidence; each run gets "
        "a fresh VM",
    )
    bp.add_argument(
        "--confidence",
        type=float,
        default=0.95,
        metavar="C",
        help="For --fail-rate: the chance the answer is right (for "
        "commits, given a single regression in the range; default 0.95)",
    )
    bp.add_argument(
        "--infra-retries",
        dest="infra_retries",
        type=int,
        default=1,
        metavar="N",
        help="Runs lost to infrastructure a commit may have before it "
        "counts as could-not-tell (default 1)",
    )
    bp.add_argument(
        "--setup-fail-is-bad",
        dest="setup_fail_is_bad",
        action="store_true",
        help="bisect commits only: count a run whose auster setup failed "
        "(nothing mounted) as a failure of the commit rather than "
        "infrastructure",
    )
    _bp_target = bp.add_argument(
        "--target",
        dest="os_target",
        default=None,
        help="OS target to build for and boot (default rocky9)",
    )
    _bp_target.completer = complete_targets  # type: ignore[attr-defined]
    bp.add_argument("--kernel", default=None, help="Kernel of the target")
    bp.add_argument("--zfs", action="store_true", help="Targets on ZFS")
    bp.add_argument(
        "--configure",
        default=None,
        help="Extra configure arguments for the builds",
    )
    bp.add_argument(
        "--shape",
        default=None,
        metavar="SPEC",
        help="Machine the test runs on, as suite queue's --shape SPEC "
        "(cluster:servers=combined,clients=1); default a single VM",
    )
    bp.add_argument("--vcpus", type=int, default=None, help="vCPUs a VM")
    bp.add_argument("--mem", type=int, default=None, help="MiB a VM")
    bp.add_argument(
        "--mdt-disks",
        dest="mdt_disks",
        type=int,
        default=None,
        help="MDTs per single VM (default 2)",
    )
    bp.add_argument(
        "--ost-disks",
        dest="ost_disks",
        type=int,
        default=None,
        help="OSTs per single VM (default 4)",
    )
    bp.add_argument(
        "--disk-size",
        dest="disk_size",
        default=None,
        help="Size of each MDT and OST disk, suffix M or G",
    )
    bp.add_argument(
        "--slow",
        action="store_true",
        help="Run the slow subtests too (SLOW=yes)",
    )
    bp.add_argument(
        "--short-timeouts",
        dest="short_timeouts",
        action="store_true",
        help="suite queue's --short-timeouts",
    )
    bp.add_argument(
        "--real-nids",
        dest="real_nids",
        action="store_true",
        help="suite queue's --real-nids",
    )
    bp.add_argument(
        "--debug-logs",
        dest="debug_logs",
        action="store_true",
        help="Also collect the Lustre debug logs",
    )
    bp.add_argument(
        "--job-timeout",
        dest="job_timeout",
        type=float,
        default=None,
        metavar="MINUTES",
        help="Limit on one run; a decisive subtest still running then is a "
        "failure (default 70)",
    )
    bp.add_argument(
        "--disk-floor",
        dest="disk_floor",
        default=None,
        metavar="SIZE",
        help="suite queue's --disk-floor",
    )
    bp.add_argument(
        "--host",
        action="append",
        default=None,
        metavar="NAME[:KEY=VAL,...]",
        help="A host to run on (repeatable; default local).  local is "
        "this one; another needs ssh=USER@HOST, dir=DIR and ltvm=PATH "
        "(an ltvm with bisect), and takes port=, vms=, clusters=, "
        "builds= (at once, default 2), prefix=, repo= and seed=URL",
    )
    bp.add_argument(
        "--max-vms",
        dest="max_vms",
        type=int,
        default=2,
        metavar="N",
        help="At most this many VMs at once on a host that gives no "
        "vms= (default 2); fewer while the host lacks the room",
    )
    bp.add_argument(
        "--prefix",
        default=None,
        help="VM name prefix on a host that gives no prefix= (ltvmb)",
    )
    _bp_dir = bp.add_argument(
        "--dir",
        default=None,
        metavar="DIR",
        help="The bisect's directory (default ./ltvm-suite/bisect-<time>)",
    )
    _bp_dir.completer = complete_directories  # type: ignore[attr-defined]
    bp.add_argument(
        "--worktree-dir",
        dest="worktree_dir",
        default=None,
        metavar="DIR",
        help="Where this host's worktrees go (default: beside the checkout)",
    )
    bp.add_argument(
        "--keep-worktrees",
        dest="keep_worktrees",
        action="store_true",
        help="Leave the worktrees when done",
    )
    bp.add_argument(
        "--no-snapshots",
        dest="no_snapshots",
        action="store_true",
        help="Create, deploy and mount a VM for every fresh run, rather "
        "than restore a memory snapshot of the commit's first mount "
        "(the default where the shape and host allow it)",
    )
    bp.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Show the plan, the policy and the first round, and stop",
    )


def _add_commits_parser(
    bisect_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    bcp = bisect_sub.add_parser(
        "commits",
        parents=[common],
        help="Bisect a range of commits: N a round, each built in its own "
        "worktree and tested on its own VMs",
        description=(
            "Each round picks --ways commits that cut the range into equal "
            "parts, builds each in a worktree of its own (reused, so later "
            "builds are incremental) and runs the test on VMs made by one "
            "`ltvm suite queue` per host.  A run is pass, fail, skip, "
            "missing (no result for the subtest) or infra (says nothing); "
            "a commit is bad on a failure and good after enough passes "
            "(--repeats, or --fail-rate and --confidence).  The first "
            "round also tests the good and bad commits.  Exit 0 when one "
            "first bad commit is found, 4 when commits that could not be "
            "tested leave a range, 3 when the endpoints do not bound a "
            "regression."
        ),
    )
    bcp.add_argument(
        "--lustre-tree",
        dest="lustre_tree",
        required=True,
        metavar="DIR",
        help="Lustre git checkout holding the commits; only worktrees are "
        "added to it",
    )
    bcp.add_argument(
        "--good",
        required=True,
        metavar="REV",
        help="A commit the test passes on, on the first-parent line of --bad",
    )
    bcp.add_argument(
        "--bad",
        required=True,
        metavar="REV",
        help="A later commit the test fails on",
    )
    bcp.add_argument("--suite", default=None, help="Test suite (sanity)")
    bcp.add_argument(
        "--only",
        action="append",
        default=None,
        metavar="TESTS",
        help="Subtests to run, space-separated (repeatable)",
    )
    bcp.add_argument(
        "--judge",
        action="append",
        default=None,
        metavar="TESTS",
        help="Of --only, the subtests whose result decides (default: all); "
        "the rest only set the stage (--only '64d 64e' --judge 64e)",
    )
    bcp.add_argument(
        "--script",
        default=None,
        metavar="FILE",
        help="Instead of a suite: a bash script run in the guest on the "
        "mounted Lustre (as test-framework's subtest 1, so $MOUNT and "
        "friends are set); exit 0 passes, 125 cannot test the commit, "
        "anything else fails",
    )
    bcp.add_argument(
        "--ways",
        type=int,
        default=4,
        metavar="N",
        help="Commits tested per round (default 4)",
    )
    bcp.add_argument(
        "--no-check-ends",
        dest="no_check_ends",
        action="store_true",
        help="Take --good as good and --bad as bad without running them",
    )
    bcp.add_argument(
        "--fresh-vm",
        dest="fresh_vm",
        action="store_true",
        help="Run every run on a VM that has run nothing before",
    )
    _bisect_run_args(bcp)
    bcp.set_defaults(func=cmd_bisect_commits)


def _add_subtests_parser(
    bisect_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    bsp = bisect_sub.add_parser(
        "subtests",
        parents=[common],
        help="Find the earlier subtests a failing subtest needs (it fails "
        "after them and passes alone), several cases a round",
        description=(
            "Delta debugging over the subtests that run before --subtest: "
            "each case runs some of them and then --subtest, in the "
            "suite's order, on a VM of its own; it fails or passes on "
            "--subtest alone.  The first round checks that --subtest "
            "fails after all of them and passes alone.  Then each round "
            "cuts the set into parts and keeps one that still fails, until "
            "no single subtest can be dropped.  Runs are judged as for "
            "`bisect commits`.  Exit 0 when a set is found, 3 when there "
            "is nothing to find (it fails alone, or never after them)."
        ),
    )
    bsp.add_argument(
        "--lustre-tree",
        dest="lustre_tree",
        required=True,
        metavar="DIR",
        help="Lustre git checkout; --commit of it is built in a worktree",
    )
    bsp.add_argument(
        "--commit",
        default="HEAD",
        metavar="REV",
        help="The commit to test (default HEAD; uncommitted changes are "
        "not used)",
    )
    bsp.add_argument("--suite", required=True, help="Test suite (sanity)")
    bsp.add_argument(
        "--subtest",
        required=True,
        metavar="NAME",
        help="The subtest that fails after others (857)",
    )
    bsp.add_argument(
        "--candidates",
        action="append",
        default=None,
        metavar="TESTS",
        help="The earlier subtests to search, names or ranges A..B of the "
        "suite's order (repeatable; default every subtest before "
        "--subtest).  Those after --subtest cannot matter and are dropped",
    )
    bsp.add_argument(
        "--reuse-vm",
        dest="reuse_vm",
        action="store_true",
        help="Let a VM run more than one case (default: a fresh VM each, "
        "so nothing is left from the case before); not with --fail-rate",
    )
    _bisect_run_args(bsp)
    bsp.set_defaults(func=cmd_bisect_subtests)


def _add_runner_parsers(
    bisect_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    """Register ``ltvm bisect resume``, ``status`` and ``stop``."""
    for action, helptext, fn in (
        ("resume", "Continue a stopped bisect", cmd_bisect_resume),
        ("status", "Where a bisect stands, and its report", cmd_bisect_status),
        (
            "stop",
            "Stop a bisect's runner (its round's queues go on)",
            cmd_bisect_stop,
        ),
    ):
        bxp = bisect_sub.add_parser(action, parents=[common], help=helptext)
        _p_dir = bxp.add_argument(
            "dir", metavar="DIR", help="The bisect's directory"
        )
        _p_dir.completer = complete_directories  # type: ignore[attr-defined]
        if action == "resume":
            bxp.add_argument(
                "--ways",
                type=int,
                default=None,
                metavar="N",
                help="Commits per round from now on",
            )
        if action == "stop":
            bxp.add_argument(
                "--queues",
                action="store_true",
                help="Stop the round's queues too (their VMs are left for "
                "resume)",
            )
        bxp.set_defaults(func=fn)
