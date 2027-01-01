"""CLI layer for ``ltvm suite``: run / status / collect / queue /
results / logs / timings / waits."""

from __future__ import annotations

import argparse
from typing import Any

from ltvm_pkg.cli.shared_args import Subparsers
from ltvm_pkg.cli.util import EXIT_ERROR, EXIT_NOT_FOUND, _emit_error, _error
from ltvm_pkg.completion import (
    complete_directories,
    complete_log_kinds,
    complete_log_nodes,
    complete_log_subtests,
    complete_log_suites,
    complete_suite_targets,
    complete_targets,
)


def _call(name: str, args: argparse.Namespace) -> int:
    """Run a suite_run handler, mapping its failures to exit codes.

    Fetched by name at call time so tests can patch
    ``ltvm_pkg.suite_run.cmd_suite_*``.
    """
    from ltvm_pkg import suite_run
    from ltvm_pkg.suite_run import TargetNotFound
    from ltvm_pkg.vm_state import VMNotFound

    fn: Any = getattr(suite_run, name)
    try:
        return int(fn(args))
    except SystemExit as e:
        return int(e.code) if e.code is not None else EXIT_ERROR
    except TargetNotFound as e:
        return _emit_error(str(e), args.json, code=EXIT_NOT_FOUND)
    except (VMNotFound, RuntimeError) as e:
        return _error(str(e), args.json)


def cmd_suite_run(args: argparse.Namespace) -> int:
    """Start a test suite on a VM or cluster, detached."""
    return _call("cmd_suite_run", args)


def cmd_suite_status(args: argparse.Namespace) -> int:
    """Show whether a suite run is going, finished or died."""
    return _call("cmd_suite_status", args)


def cmd_suite_collect(args: argparse.Namespace) -> int:
    """Copy a suite run's logs back and summarize its results."""
    return _call("cmd_suite_collect", args)


def cmd_suite_queue(args: argparse.Namespace) -> int:
    """Run suites over short-lived VMs, split by local timings."""
    return _call("cmd_suite_queue", args)


def cmd_suite_upgrade(args: argparse.Namespace) -> int:
    """Move a cluster between two Lustre builds, testing each step."""
    return _call("cmd_suite_upgrade", args)


def cmd_suite_needs(args: argparse.Namespace) -> int:
    """Show a subtest's selected shape and header checks without a VM."""
    from ltvm_pkg import suite_inspect

    return suite_inspect.command(args)


def cmd_suite_flake(args: argparse.Namespace) -> int:
    """Run a subtest until it fails and freeze the failing machine."""
    return _call("cmd_suite_flake", args)


def cmd_suite_timings(args: argparse.Namespace) -> int:
    """Show or import the local subtest timings the queue plans by."""
    return _call("cmd_suite_timings", args)


def cmd_suite_dial(args: argparse.Namespace) -> int:
    """Explain how suite queue --dial picks subtests."""
    return _call("cmd_suite_dial", args)


def cmd_suite_waits(args: argparse.Namespace) -> int:
    """Report where runs taken with --wait-census spent their time."""
    return _call("cmd_suite_waits", args)


def cmd_suite_results(args: argparse.Namespace) -> int:
    """Print what a queue or a run came to, as JSON."""
    from ltvm_pkg import results_command

    return results_command.cmd_suite_results(args)


def cmd_suite_logs(args: argparse.Namespace) -> int:
    """List or print the logs of a queue, a suite or a subtest."""
    from ltvm_pkg import results_command

    return results_command.cmd_suite_logs(args)


# ------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------


def add_parsers(sub: Subparsers, common: argparse.ArgumentParser) -> None:
    """Register ``ltvm suite`` and its actions."""
    suite_parser = sub.add_parser(
        "suite",
        parents=[common],
        help="Run Lustre test suites on VMs or clusters "
        "(run/status/collect/queue/results/logs/upgrade/needs/flake/dial/"
        "timings/waits)",
    )
    suite_sub = suite_parser.add_subparsers(
        dest="suite_action", metavar="<action>"
    )

    _add_run_parser(suite_sub, common)
    _add_status_parser(suite_sub, common)
    _add_collect_parser(suite_sub, common)
    _add_upgrade_parser(suite_sub, common)
    _add_needs_parser(suite_sub, common)
    _add_queue_parser(suite_sub, common)
    _add_flake_parser(suite_sub, common)
    _add_dial_parser(suite_sub, common)
    _add_timings_parser(suite_sub, common)
    _add_waits_parser(suite_sub, common)
    _add_results_parser(suite_sub, common)
    _add_logs_parser(suite_sub, common)

    def _suite_no_action(args: argparse.Namespace) -> int:
        suite_parser.print_help()
        return EXIT_ERROR

    suite_parser.set_defaults(func=_suite_no_action)


def _suite_target(sp: argparse.ArgumentParser) -> None:
    a = sp.add_argument(
        "target",
        help="VM or cluster name (a cluster runs on its first client)",
    )
    a.completer = complete_suite_targets  # type: ignore[attr-defined]


def _budget_seconds(value: str) -> int:
    """argparse type for --timewarp-budget: whole seconds, 0 for none."""
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"not a whole number of seconds: {value!r}"
        ) from None
    if seconds < 0:
        raise argparse.ArgumentTypeError(f"negative budget {seconds}s")
    return seconds


def _hang_minutes(text: str) -> float:
    minutes = float(text)
    if not 0 <= minutes < float("inf"):
        raise argparse.ArgumentTypeError("must be 0 (off) or more")
    return minutes


def _random_seed(text: str) -> int:
    from ltvm_pkg.random_order import parse_seed

    return parse_seed(text)


def _add_run_parser(
    suite_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    srp = suite_sub.add_parser(
        "run",
        parents=[common],
        help="Start a suite under auster, detached; prints the run id",
    )
    _suite_target(srp)
    srp.add_argument("suite", help="Suite name, as auster takes it (sanity)")
    srp.add_argument(
        "--only",
        action="append",
        default=None,
        metavar="TESTS",
        help="Subtests to run, space-separated (repeatable); "
        "ALWAYS_EXCEPT still applies",
    )
    srp.add_argument(
        "--except",
        dest="except_",
        action="append",
        default=None,
        metavar="TESTS",
        help="Subtests to skip, space-separated (repeatable)",
    )
    srp.add_argument(
        "--start-at",
        dest="start_at",
        default=None,
        metavar="TEST",
        help="First subtest to run, in script order (auster --start-at)",
    )
    srp.add_argument(
        "--stop-at",
        dest="stop_at",
        default=None,
        metavar="TEST",
        help="Last subtest to run, in script order (auster --stop-at)",
    )
    srp.add_argument(
        "--env",
        action="append",
        default=None,
        metavar="VAR=VAL",
        help="Environment for auster (repeatable), e.g. SHARED_KEY=true. "
        "ONLY, EXCEPT, START_AT and STOP_AT become the options above: "
        "auster clears them before each suite",
    )
    srp.add_argument(
        "--slow",
        action="store_true",
        help="Run the slow subtests too (auster -s, SLOW=yes); CI does not",
    )
    srp.add_argument(
        "--timewarp",
        action="store_true",
        help="Skip idle guest time during tests (single x86_64 Rocky 8/9/10, "
        "Debian 13, mainline or Ubuntu 26.04 server VMs, or aarch64 Rocky "
        "9/10 ones on arm64 Linux or a Mac; requires the "
        "kernel build tree and build container)",
    )
    srp.add_argument(
        "--timewarp-budget",
        dest="timewarp_budget",
        type=_budget_seconds,
        metavar="SECONDS",
        help="With --timewarp: guest seconds one setup, subtest or cleanup "
        "may skip before the clock returns to ordinary time (default 1800, "
        "0 for no limit)",
    )
    srp.add_argument(
        "--short-timeouts",
        dest="short_timeouts",
        action="store_true",
        help="Patch-level timeouts: ldlm_enqueue_min=20 on every node and "
        "RECOVERY_TIMEOUT=5; the recovery suites run 20-35%% faster",
    )
    srp.add_argument(
        "--real-nids",
        dest="real_nids",
        action="store_true",
        help="Send each node's traffic to itself through its LND (socklnd, "
        "o2iblnd) instead of 0@lo, so a single VM tests the network code; "
        "works with --timewarp. Fails if the deployed Lustre still uses "
        "0@lo (docs/REAL_NIDS.md)",
    )
    srp.add_argument(
        "--random-order",
        dest="random_order",
        action="store_true",
        help="Run the selected subtests (or the whole suite) in a random "
        "order; ltvm picks a seed, records it and prints the command that "
        "replays the same order",
    )
    srp.add_argument(
        "--random-seed",
        dest="random_seed",
        type=_random_seed,
        default=None,
        metavar="SEED",
        help="Random order from SEED (implies --random-order): the same "
        "seed puts the same subtests in the same order",
    )
    srp.add_argument(
        "--no-reformat",
        dest="no_reformat",
        action="store_true",
        help="Do not pass auster -r (reformat before the suite)",
    )
    srp.add_argument(
        "--wait",
        action="store_true",
        help="Wait for the suite, collect it and print the summary; "
        "exit non-zero if a subtest failed or the suite died",
    )
    srp.add_argument(
        "--timeout",
        type=int,
        default=None,
        metavar="SECONDS",
        help="With --wait, stop waiting after SECONDS (the suite keeps "
        "running)",
    )
    srp.add_argument(
        "--hang-minutes",
        dest="hang_minutes",
        type=_hang_minutes,
        default=None,
        metavar="M",
        help="With --wait, a subtest that runs for M minutes is a hang: "
        "every node's stacks and logs are saved and the wait ends, exit "
        "6, with the run left as it is.  Default: 10 times what the "
        "subtest usually takes, at least 30 minutes and at most an hour "
        "over the usual; from 5 minutes when a node's kernel reports a "
        "blocked task.  0: off",
    )
    srp.add_argument(
        "--require",
        nargs="?",
        const="pass",
        default=None,
        choices=("pass", "ran", "none"),
        help="With --wait and an explicit selection (--only, ONLY=), the "
        "run exits 5 unless every requested subtest passed (pass, the "
        "default) or ran without failing, a skip allowed (ran); a "
        "missing subtest fails both.  none only reports them",
    )
    _srp_results = srp.add_argument(
        "--results-dir",
        dest="results_dir",
        default=None,
        metavar="DIR",
        help="With --wait, collect the logs into DIR (default: "
        "./ltvm-suite/<target>/<run-id>)",
    )
    _srp_results.completer = complete_directories  # type: ignore[attr-defined]
    srp.add_argument(
        "--debug-logs",
        dest="debug_logs",
        action="store_true",
        help="With --wait, also copy the Lustre debug logs "
        "(*.debug_log.*), which are left behind by default",
    )
    _full_results(srp, "With --wait, keep")
    srp.add_argument(
        "--wait-census",
        dest="wait_census",
        action="store_true",
        help="Log every sleep the suite's shells run, and each node's "
        "CPU use once a second, for `ltvm suite waits`",
    )
    srp.set_defaults(func=cmd_suite_run)


def _full_results(
    p: argparse.ArgumentParser, keep: str, more: str = ""
) -> None:
    p.add_argument(
        "--full-results",
        dest="full_results",
        action="store_true",
        help=f"{keep} more of a failure: a failed subtest's Lustre debug "
        "logs, compressed, and of a hang or a crash each node's debug "
        "buffer, kernel log, task stacks and memory state (see "
        f"docs/CI_RESULTS.md){more}",
    )


def _add_status_parser(
    suite_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    ssp = suite_sub.add_parser(
        "status",
        parents=[common],
        help="State of a run (running / done / died), or of every run",
    )
    _suite_target(ssp)
    ssp.add_argument(
        "run_id", nargs="?", default=None, help="Run id (default: all runs)"
    )
    ssp.set_defaults(func=cmd_suite_status)


def _add_collect_parser(
    suite_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    scp = suite_sub.add_parser(
        "collect",
        parents=[common],
        help="Copy a run's logs back and summarize its results",
    )
    _suite_target(scp)
    scp.add_argument("run_id", help="Run id, as `suite run` printed it")
    _scp_dest = scp.add_argument(
        "--results-dir",
        "--dest",
        dest="results_dir",
        default=None,
        metavar="DIR",
        help="Where to put the logs (default: ./ltvm-suite/<target>/<run-id>)",
    )
    _scp_dest.completer = complete_directories  # type: ignore[attr-defined]
    scp.add_argument(
        "--debug-logs",
        dest="debug_logs",
        action="store_true",
        help="Also copy the Lustre debug logs (*.debug_log.*), which "
        "are left behind by default",
    )
    _full_results(scp, "Keep")
    scp.add_argument(
        "--timewarp",
        action="store_true",
        help="Collect a timewarp run with terminal verification",
    )
    scp.set_defaults(func=cmd_suite_collect)


def _add_upgrade_parser(
    suite_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    sup = suite_sub.add_parser(
        "upgrade",
        parents=[common],
        help="Move a cluster from one Lustre build to another and back on "
        "the same disks, testing it after each step",
        description=(
            "Make a cluster, then for each step of CHAIN move some nodes to "
            "the old or the new build, mount the file system the disks "
            "hold, check the files earlier steps wrote, write more, run the "
            "suites, and unmount.  Each step is reported apart.  A step "
            "that cannot move its nodes or mount ends the chain, and the "
            "steps after it are reported as not run.  Exits 1 unless every "
            "step passed."
        ),
    )
    sup.add_argument(
        "chain",
        help="clean (all old, all new, all old), rolling (all old; the OSS, "
        "the MDS and each client to new; then back in the opposite order), "
        "or steps as NODES=old|new,... with NODES all, servers, clients, "
        "mds, oss, client1... or some joined by + "
        "(all=old,servers=new,clients=new)",
    )
    for _side in ("old", "new"):
        _sup_tree = sup.add_argument(
            f"--{_side}",
            required=True,
            metavar="DIR",
            help=f"Lustre tree of the {_side} build",
        )
        _sup_tree.completer = complete_directories  # type: ignore[attr-defined]
        _sup_target = sup.add_argument(
            f"--{_side}-target",
            dest=f"{_side}_target",
            default=None,
            help="OS target the old build runs on (default: create's)"
            if _side == "old"
            else "OS target the new build runs on (default: --old-target); "
            "a node that changes target or kernel gets a new root disk",
        )
        _sup_target.completer = complete_targets  # type: ignore[attr-defined]
        sup.add_argument(
            f"--{_side}-kernel",
            dest=f"{_side}_kernel",
            default=None,
            help=f"Kernel of the {_side} build's target (default: "
            + (
                "the target's)"
                if _side == "old"
                else "the target's, or --old-kernel on the same target)"
            ),
        )
    sup.add_argument(
        "--suite",
        dest="suites",
        action="append",
        default=None,
        metavar="SUITE[=SUBTESTS]",
        help="Suite to run in every step, whole or the subtests given "
        "('sanity=0a 1 17'); repeatable (default: sanity for rolling, "
        "none for the others)",
    )
    sup.add_argument("--zfs", action="store_true", help="ZFS targets")
    sup.add_argument(
        "--no-fork",
        action="store_true",
        help="Boot each cluster node independently",
    )
    sup.add_argument(
        "--shape",
        default=None,
        metavar="SPEC",
        help="The cluster, as for suite queue --shape (default "
        "cluster:mdts=1,osts=7: an MDS, an OSS and two clients)",
    )
    sup.add_argument(
        "--name", default="ltvmu", help="Cluster name (default ltvmu)"
    )
    _sup_dir = sup.add_argument(
        "--dir",
        default=None,
        metavar="DIR",
        help="Where the report and logs go (default "
        "./ltvm-suite/upgrade-<time>)",
    )
    _sup_dir.completer = complete_directories  # type: ignore[attr-defined]
    sup.add_argument(
        "--keep",
        action="store_true",
        help="Leave the cluster at the end instead of destroying it",
    )
    sup.set_defaults(func=cmd_suite_upgrade)


def _add_needs_parser(
    suite_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    snp = suite_sub.add_parser(
        "needs",
        parents=[common],
        help="Inspect subtest requirements and placement",
    )
    snp.add_argument(
        "suite",
        nargs="?",
        metavar="SUITE",
        help="Suite to inspect (default: all)",
    )
    snp.add_argument(
        "subtests",
        nargs="*",
        metavar="SUBTEST",
        help="Names or ranges to inspect",
    )
    snp.add_argument(
        "--lustre-tree", required=True, metavar="DIR", help="Lustre source tree"
    )
    snp.add_argument("--zfs", action="store_true", help="Use ZFS by default")
    snp.add_argument("--target", help="OS target to inspect")
    snp.add_argument("--kernel", help="Kernel to inspect")
    snp.add_argument(
        "--parallel", action="store_true", help="Check PARALLEL=yes"
    )
    snp.set_defaults(func=cmd_suite_needs)


def _add_queue_parser(
    suite_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    sqp = suite_sub.add_parser(
        "queue",
        parents=[common],
        help="Run many suites over short-lived VMs and clusters, split "
        "by local timings",
        description=(
            "Cut each suite into contiguous jobs of about --chunk-minutes "
            "(local timings, else CI's scaled, else a flat guess), and run "
            "them on VMs and clusters admitted to a host resource target, made "
            "for the purpose: each worker makes a machine of the shape the "
            "longest pending job wants, runs the jobs of that shape, and "
            "destroys it when none is left.  A machine that crashes or "
            "hangs is remade, and its job goes on with the subtests that had "
            "not started.  No subtest is retried."
        ),
    )
    sqp.add_argument(
        "suites",
        nargs="*",
        metavar="SUITE[@SHAPE][:VAR=VAL,...]",
        help="Suites, each with optional shape and environment "
        "(sanity-krb5@cluster, sanity-sec:SHARED_KEY=true)",
    )
    sqp.add_argument(
        "--full",
        action="store_true",
        help="Also queue every suite Autotest's full groups run for the "
        "backend (bundled suite-data/full-suites.json)",
    )
    sqp.add_argument(
        "--review",
        action="store_true",
        help="Also queue every suite Autotest's review testing runs on a "
        "patch for the backend (the review lists in the bundled "
        "suite-data/full-suites.json)",
    )
    sqp.add_argument(
        "--lustre-tree",
        "--build",
        dest="lustre_tree",
        default=None,
        metavar="DIR",
        help="Built Lustre tree to deploy, as for deploy-lustre",
    )
    sqp.add_argument(
        "--image-lustre",
        dest="image_lustre",
        action="store_true",
        help="Instead of --lustre-tree: run the Lustre the target's image "
        "was built with, deploying nothing (a cluster gets `cluster deploy "
        "--image-lustre`); the plan reads the image's own test scripts",
    )
    _sqp_target = sqp.add_argument(
        "--target",
        dest="os_target",
        default=None,
        help="OS target for the VMs (default: create's)",
    )
    _sqp_target.completer = complete_targets  # type: ignore[attr-defined]
    sqp.add_argument("--kernel", default=None, help="Kernel for the VMs")
    sqp.add_argument(
        "--server-tree",
        dest="server_tree",
        action="append",
        default=None,
        metavar="[ROLE=]DIR",
        help="Interop run: the servers run this tree's Lustre and the "
        "clients --lustre-tree's, whose test scripts run the suites; every "
        "job runs on a cluster (default shape interop: one server, one "
        "client), and --max-clusters defaults to --max-vms.  mds=DIR, "
        "oss=DIR and mgs=DIR name the tree of one role's nodes "
        "(repeatable; default shape cluster); a role left out runs the "
        "plain DIR, or --lustre-tree without one",
    )
    _sqp_server_target = sqp.add_argument(
        "--server-target",
        dest="server_target",
        action="append",
        default=None,
        metavar="[ROLE=]TARGET",
        help="OS target for an interop run's servers (default: --target), "
        "or for one role's, as in --server-tree",
    )
    _sqp_server_target.completer = complete_targets  # type: ignore[attr-defined]
    sqp.add_argument(
        "--server-kernel",
        dest="server_kernel",
        action="append",
        default=None,
        metavar="[ROLE=]KERNEL",
        help="Kernel for an interop run's servers, one of --server-target's, "
        "or for one role's, as in --server-tree",
    )
    sqp.add_argument(
        "--vcpus",
        type=int,
        default=None,
        help="Per VM, single or cluster node (default 4: fewer hide races; "
        "a shape's vcpus= overrides it)",
    )
    sqp.add_argument(
        "--mem",
        type=int,
        default=None,
        help="MiB per single VM (default 1792, 2048 with --zfs; some "
        "subtests have a higher floor; a cluster node takes its shape's "
        "mem=, default 1536; 512 more each on a host with [crash] "
        "kdump = on)",
    )
    sqp.add_argument(
        "--mdt-disks",
        dest="mdt_disks",
        type=int,
        default=None,
        help="MDTs per single VM (default 2; subtests that need more, or "
        "1, get their own jobs)",
    )
    sqp.add_argument(
        "--ost-disks",
        dest="ost_disks",
        type=int,
        default=None,
        help="OSTs per single VM (default 4; subtests that need more get "
        "their own jobs)",
    )
    sqp.add_argument(
        "--disk-size",
        dest="disk_size",
        default=None,
        help="Size of each MDT and OST disk, suffix M or G (a shape's disk= "
        "overrides it)",
    )
    sqp.add_argument(
        "--root-size",
        dest="root_size",
        default=None,
        help="Root (OS) disk size per VM, suffix M or G",
    )
    sqp.add_argument(
        "--disk-cache",
        dest="disk_cache",
        default=None,
        choices=["none", "writeback", "writethrough", "directsync", "unsafe"],
        help="QEMU cache= mode for the VMs' disks, as `ltvm create "
        "--disk-cache`",
    )
    sqp.add_argument(
        "--no-ksm",
        dest="no_ksm",
        action="store_true",
        help="Keep the VMs' memory out of the host's page merging (KSM), as "
        "`ltvm create --no-ksm`",
    )
    sqp.add_argument(
        "--create-opt",
        dest="create_opt",
        action="append",
        default=None,
        metavar="OPT",
        help="Another option for ltvm create, repeatable; give it with = "
        "(--create-opt=--numa-nodes=2)",
    )
    sqp.add_argument(
        "--deploy-opt",
        dest="deploy_opt",
        action="append",
        default=None,
        metavar="OPT",
        help="Another option for deploy-lustre, repeatable, with =",
    )
    sqp.add_argument(
        "--zfs", action="store_true", help="Targets on ZFS (deploy --zfs)"
    )
    sqp.add_argument(
        "--max-vms",
        dest="max_vms",
        type=int,
        default=None,
        metavar="N",
        help="Optional cap on single VMs; "
        "with --set, the new limit for a queue that is running",
    )
    sqp.add_argument(
        "--max-clusters",
        dest="max_clusters",
        type=int,
        default=None,
        metavar="N",
        help="Optional cap on clusters; with --set, the new limit",
    )
    sqp.add_argument(
        "--resource-target",
        type=float,
        metavar="PERCENT",
        help="Percent of the host admission room in memory and CPU to aim "
        "to fill (default 85); with --set, the new target",
    )
    sqp.add_argument(
        "--disk-floor",
        dest="disk_floor",
        default=None,
        metavar="SIZE",
        help="Free space to keep on the filesystems holding the VMs' disks "
        "(the VM directory's overlays/ and any --disk-dir): a machine is "
        "made only while each keeps SIZE after it and the running machines "
        "have grown to what they are expected to hold (default [storage] "
        "vm_free_floor in /etc/ltvm.conf, else 15G)",
    )
    sqp.add_argument(
        "--shape",
        action="append",
        default=None,
        metavar="NAME=SPEC",
        help="Define or redefine a shape (repeatable): single[:k=v,...] "
        "or cluster[:k=v,...], e.g. c3=cluster:clients=3, "
        "mgt=single:mgs=1,mdts=4, fs2=single:fs2=1 (conf-sanity's second "
        "file system on disks), nis2=single:nics=2 (two LNet NICs), "
        "fo=cluster:failover=mds+oss, slow=single:slow=1 (SLOW=yes) or "
        "v6=cluster:ipv6=1 (NIDs on IPv6); "
        "cluster defaults to 1 MGS+MDS host (2 MDTs), 1 OSS host "
        "(4 OSTs), 2 clients, 4 vCPU and 1536 MB per node; ipv6 and "
        "dne-selinux-ssk are defined already, as Autotest's "
        "review-dne-ipv6 and review-dne-selinux-ssk.  With "
        "--subtests-key split the subtests file's _shapes come first",
    )
    sqp.add_argument(
        "--default-shape",
        dest="default_shape",
        default=None,
        metavar="NAME",
        help="Shape for suites given none (default single)",
    )
    sqp.add_argument(
        "--cluster-create-opt",
        dest="cluster_create_opt",
        action="append",
        default=None,
        metavar="OPT",
        help="Another option for ltvm cluster create, repeatable, with =",
    )
    sqp.add_argument(
        "--cluster-deploy-opt",
        dest="cluster_deploy_opt",
        action="append",
        default=None,
        metavar="OPT",
        help="Another option for ltvm cluster deploy, repeatable, with =",
    )
    sqp.add_argument(
        "--chunk-minutes",
        dest="chunk_minutes",
        type=float,
        default=None,
        metavar="M",
        help="Target length of one job (default 40)",
    )
    sqp.add_argument(
        "--target-minutes",
        dest="target_minutes",
        type=float,
        default=None,
        metavar="M",
        help="Try cuts up to the default chunk length (40 minutes). Choose "
        "the first projected to finish within M minutes, or the fastest cut "
        "if none meets M. Use separately from --chunk-minutes.",
    )
    sqp.add_argument(
        "--prefix",
        default=None,
        help="VM name prefix; VMs are PREFIX1, PREFIX2... (default ltvmq)",
    )
    sqp.add_argument(
        "--subtests",
        action="append",
        default=None,
        metavar="SUITE=LIST",
        help="Run only these subtests of SUITE (repeatable): names or "
        "ranges A..B of its run order, comma-separated (sanity=0a..27z,56a)",
    )
    sqp.add_argument(
        "--except-subtests",
        dest="except_subtests",
        action="append",
        default=None,
        metavar="SUITE=LIST",
        help="Run all of SUITE but these (repeatable), same form",
    )
    _sqp_file = sqp.add_argument(
        "--subtests-file",
        dest="subtests_file",
        default=None,
        metavar="FILE",
        help="JSON selections, {suite: [subtests]}, or with --subtests-key "
        "{suite: {KEY: [subtests]}}; with no suites given, queues every "
        "suite it names",
    )
    _sqp_file.completer = complete_directories  # type: ignore[attr-defined]
    sqp.add_argument(
        "--subtests-key",
        dest="subtests_key",
        default=None,
        metavar="KEY",
        help="Which list of each suite in --subtests-file (single, "
        "cluster), or split: each suite's single list on single VMs and "
        "the rest of it on clusters.  Without --subtests-file, the "
        "bundled suite-data/cluster-subsets.json",
    )
    sqp.add_argument(
        "--placed-skips-fail",
        dest="placed_skips_fail",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Count a skip of a subtest the --subtests-file's shapes "
        "lists put on a shape as an error, listed in the summary "
        "(default: on with --subtests-key split)",
    )
    sqp.add_argument(
        "--subtests-except",
        dest="subtests_except",
        action="store_true",
        help="--subtests-file lists what not to run",
    )
    sqp.add_argument(
        "--slow", action="store_true", help="Run slow subtests (auster -s)"
    )
    sqp.add_argument(
        "--timewarp",
        action="store_true",
        help="Skip idle guest time on single x86_64 Rocky 8/9/10, Debian 13, "
        "mainline or Ubuntu 26.04 server VMs, or aarch64 Rocky 9/10 ones on "
        "arm64 Linux or a Mac (requires the kernel build tree "
        "and build container). "
        "Other jobs run in ordinary time",
    )
    sqp.add_argument(
        "--timewarp-budget",
        dest="timewarp_budget",
        type=_budget_seconds,
        metavar="SECONDS",
        help="With --timewarp: guest seconds one setup, subtest or cleanup "
        "may skip before the clock returns to ordinary time (default 1800, "
        "0 for no limit)",
    )
    sqp.add_argument(
        "--timewarp-vcpus",
        dest="timewarp_vcpus",
        type=int,
        metavar="N",
        help="With --timewarp: vCPUs for the VMs of jobs that run under "
        "time warp (default --vcpus). 2 uses about a third less host CPU "
        "than 4 at nearly the same speed, but fewer vCPUs can hide races",
    )
    sqp.add_argument(
        "--short-timeouts",
        dest="short_timeouts",
        action="store_true",
        help="Patch-level timeouts for every job (see `suite run "
        "--short-timeouts`); --resume keeps it",
    )
    sqp.add_argument(
        "--real-nids",
        dest="real_nids",
        action="store_true",
        help="Run every job with each node's own NIDs instead of 0@lo (see "
        "`suite run --real-nids`); --resume keeps it",
    )
    sqp.add_argument(
        "--random-order",
        dest="random_order",
        action="store_true",
        help="Run each job's subtests in a random order (within the job: "
        "chunking, --dial and --must-run choose the subtests first); ltvm "
        "picks one seed for the queue, records it and prints the command "
        "that replays it; --resume keeps it",
    )
    sqp.add_argument(
        "--random-seed",
        dest="random_seed",
        type=_random_seed,
        default=None,
        metavar="SEED",
        help="Random order from SEED (implies --random-order)",
    )
    sqp.add_argument(
        "--no-fork",
        action="store_true",
        help="Disable mounted templates and boot every cluster node independently",
    )
    sqp.add_argument(
        "--fork",
        action="store_true",
        help="Accepted for compatibility. New queues already try to fork.",
    )
    sqp.add_argument(
        "--snapshots",
        action="store_true",
        help="Save each machine's first mount as a memory snapshot and "
        "restore it before every later job, instead of cleaning up and "
        "formatting (see docs/CLUSTER_SNAPSHOTS.md); --resume keeps it",
    )
    sqp.add_argument(
        "--no-keep-mounted",
        dest="no_keep_mounted",
        action="store_true",
        help="Clean up and reformat before every job, rather than run the "
        "next job of a suite on the Lustre its last one left mounted",
    )
    sqp.add_argument(
        "--debug-logs",
        dest="debug_logs",
        action="store_true",
        help="Also collect the Lustre debug logs",
    )
    _full_results(sqp, "Keep", "; --resume keeps it")
    sqp.add_argument(
        "--wait-census",
        dest="wait_census",
        action="store_true",
        help="Log every sleep the suite's shells run, and each node's "
        "CPU use once a second, for `ltvm suite waits`",
    )
    sqp.add_argument(
        "--job-timeout",
        dest="job_timeout",
        type=float,
        default=None,
        metavar="MINUTES",
        help="Limit on one job (default 4x its estimate, at least an hour "
        "over it); a subtest has one of its own, --hang-minutes",
    )
    sqp.add_argument(
        "--hang-minutes",
        dest="hang_minutes",
        type=_hang_minutes,
        default=None,
        metavar="M",
        help="Limit on one subtest, past which it is a hang (default: from "
        "what it usually takes, as `suite run --hang-minutes`; 0: off)",
    )
    sqp.add_argument(
        "--create-wait",
        dest="create_wait",
        type=int,
        default=1800,
        metavar="SECONDS",
        help="How long create waits for host memory (default 1800)",
    )
    sqp.add_argument(
        "--no-ci",
        dest="no_ci",
        action="store_true",
        help="Do not use the bundled CI timings (suite-data/ci-timings.json)",
    )
    sqp.add_argument(
        "--dial",
        type=int,
        default=None,
        metavar="PCT",
        help="Run the subtests with the most bugs caught per GB-hour of VM "
        "RAM, by Autotest's last year of review testing "
        "(suite-data/dial-values.json), up to PCT%% (1 to 100) of the "
        "run's GB-hours; the rest are left out of this run (Autotest still "
        "runs them on the pushed patch).  Subtests with no data always run",
    )
    sqp.add_argument(
        "--dial-rotate",
        dest="dial_rotate",
        type=int,
        default=None,
        metavar="N",
        help="With --dial, also run 1 in N of the subtests it leaves out, "
        "picked by the Lustre tree's HEAD commit, so each commit runs "
        "another slice",
    )
    sqp.add_argument(
        "--dial-key",
        dest="dial_key",
        default=None,
        metavar="TEXT",
        help="Pick --dial-rotate's slice by TEXT instead of the HEAD commit",
    )
    sqp.add_argument(
        "--dial-table",
        dest="dial_table",
        default=None,
        metavar="FILE",
        help="With --dial, also write the per-subtest table (rank, cost, "
        "value, decision) to FILE as TSV and beside it as JSON; a queue "
        "always writes it to dial-table.tsv in its directory",
    )
    sqp.add_argument(
        "--changed-since",
        dest="changed_since",
        default=None,
        metavar="REV",
        help="Make mandatory the subtests the Lustre tree changed since its "
        "merge base with REV (a changed .ltsh file, or test_ function or "
        "run_test line of a suite script; the working tree included) and "
        "those named by ONLY in the Test-Parameters of its commits; --dial "
        "ranks only the rest.  The plan says which and why, and lists "
        "changed helpers without making their callers mandatory",
    )
    sqp.add_argument(
        "--require",
        default=None,
        choices=("pass", "ran", "none"),
        help="What the mandatory subtests (--changed-since, --must-run) "
        "must do: pass (the default), or run without failing, a skip "
        "allowed (ran); none only reports them.  One that does not fails "
        "the queue (exit 5 when nothing else failed)",
    )
    sqp.add_argument(
        "--must-run",
        dest="must_run",
        action="append",
        default=[],
        metavar="SUITE=LIST",
        help="Subtests that run whatever --dial does; a group number (56) "
        "names its subtests (repeatable)",
    )
    _sqp_qdir = sqp.add_argument(
        "--queue-dir",
        dest="queue_dir",
        default=None,
        metavar="DIR",
        help="Where the queue keeps its state and results (default "
        "./ltvm-suite/queue-<date>-<time>)",
    )
    _sqp_qdir.completer = complete_directories  # type: ignore[attr-defined]
    sqp.add_argument(
        "--host",
        action="append",
        default=None,
        metavar="HOST[,KEY=VAL...]",
        help="Spread the queue over hosts (repeat for each): every suite "
        "runs whole on one of them, on VMs made there.  HOST is "
        "[user@]host[:port] with the same ltvm and the target's image, or "
        "local for this one; keys are vms=, clusters= and prefix= (that "
        "host's --max-vms, --max-clusters and --prefix), dir= (where its "
        "trees and results go) and ltvm= (its ltvm, when not on PATH).  "
        "The Lustre trees are copied there, and the results back here",
    )
    sqp.add_argument(
        "--probe-host",
        dest="probe_host",
        default=None,
        help=argparse.SUPPRESS,
    )
    _sqp_resume = sqp.add_argument(
        "--resume",
        default=None,
        metavar="DIR",
        help="Continue the queue in DIR after its runner died",
    )
    _sqp_resume.completer = complete_directories  # type: ignore[attr-defined]
    sqp.add_argument(
        "--dry-run",
        "-n",
        dest="dry_run",
        action="store_true",
        help="Print the jobs and their estimates; make no VM",
    )
    sqp.add_argument(
        "--weight",
        type=float,
        default=None,
        metavar="W",
        help="This queue's weight in sharing the host with other running "
        "queues: each gets W over the sum of their weights (default 1)",
    )
    _sqp_status = sqp.add_argument(
        "--status",
        nargs="?",
        const="",
        default=None,
        metavar="DIR",
        help="Print where the queue in DIR stands (jobs, machines, work "
        "left, finish estimate), or with no DIR every queue running on "
        "this host; --json for the scheduler's form",
    )
    _sqp_status.completer = complete_directories  # type: ignore[attr-defined]
    _sqp_set = sqp.add_argument(
        "--set",
        dest="set_dir",
        default=None,
        metavar="DIR",
        help="Change --max-vms, --max-clusters, --resource-target or --disk-floor of the queue "
        "in DIR while it runs.  A raised limit makes machines at once; a "
        "lowered one makes no new machine, lets running jobs finish and "
        "then destroys the machines over it.  With no runner, the values "
        "are saved for --resume",
    )
    _sqp_set.completer = complete_directories  # type: ignore[attr-defined]
    _sqp_stop = sqp.add_argument(
        "--stop",
        default=None,
        metavar="DIR",
        help="Stop the runner of the queue in DIR, as Ctrl-C would: runs "
        "in the guests and ltvm children making or removing machines go "
        "on, and --resume DIR follows them.  Signals only the process "
        "recorded in DIR's lock, so no pkill is needed",
    )
    _sqp_stop.completer = complete_directories  # type: ignore[attr-defined]
    sqp.set_defaults(
        func=cmd_suite_queue,
        # For --resume, which names the options that it ignores.
        option_defaults={
            a.dest: (a.option_strings[0], a.default)
            for a in sqp._actions
            if a.option_strings and a.default is not argparse.SUPPRESS
        },
    )


def _add_flake_parser(
    suite_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    sfp = suite_sub.add_parser(
        "flake",
        parents=[common],
        help="Run a subtest over and over on many VMs until it fails, "
        "and keep the failing machine frozen for debugging",
        description=(
            "Run SUITE's SUBTESTS on --workers machines made for the "
            "purpose (or --on machines already deployed), in batches of "
            "--batch iterations (auster ONLY_REPEAT, no remount between "
            "them), until the stop rule is met.  A machine that fails or "
            "crashes stops at once: its run, lctl dk, dmesg and any crash "
            "are saved, it is paused (QMP stop) and, with --dump, each "
            "node's memory is written to a vmcore.  A machine that dies or "
            "loses ssh is infrastructure trouble, counted apart and "
            "remade.  --status, --collect, --stop, --thaw and --release "
            "act on a farm's directory."
        ),
    )
    sfp.add_argument("suite", nargs="?", help="Suite (sanity)")
    sfp.add_argument(
        "subtests",
        nargs="*",
        metavar="SUBTEST",
        help="Subtests to repeat (56x, or 56x,56y); a list runs each "
        "--batch times in turn",
    )
    _sfp_tree = sfp.add_argument(
        "--lustre-tree",
        "--build",
        dest="lustre_tree",
        default=None,
        metavar="DIR",
        help="Built Lustre tree to deploy on the machines the farm makes",
    )
    _sfp_tree.completer = complete_directories  # type: ignore[attr-defined]
    sfp.add_argument(
        "--on",
        action="append",
        default=None,
        metavar="NAME",
        help="Run on this deployed VM or cluster instead of making "
        "machines (repeatable; one worker each).  Never destroyed: "
        "--release thaws it",
    )
    sfp.add_argument(
        "--workers",
        type=int,
        default=2,
        metavar="N",
        help="Machines at once (default 2); each made with create --wait, "
        "so the host memory budget applies",
    )
    sfp.add_argument(
        "--shape",
        default=None,
        metavar="SHAPE",
        help="single (default), cluster, a preset (ipv6, interop...) or a "
        "SPEC as for suite queue --shape: cluster:clients=1,servers=combined",
    )
    sfp.add_argument(
        "--failures",
        type=int,
        default=1,
        metavar="N",
        help="Stop after N reproductions over all workers (default 1); "
        "until then the others run on, and a new machine takes the place "
        "of each one frozen.  0: no failure limit",
    )
    sfp.add_argument(
        "--iterations",
        type=int,
        default=None,
        metavar="N",
        help="Stop after N iterations in total",
    )
    sfp.add_argument(
        "--time",
        type=float,
        default=None,
        metavar="MIN",
        help="Stop after MIN minutes",
    )
    sfp.add_argument(
        "--batch",
        type=int,
        default=20,
        metavar="N",
        help="Iterations per batch, as ONLY_REPEAT (default 20)",
    )
    sfp.add_argument(
        "--batch-minutes",
        dest="batch_minutes",
        type=int,
        default=10,
        metavar="M",
        help="Bound a batch to M minutes per subtest (ONLY_MINUTES, "
        "default 10)",
    )
    sfp.add_argument(
        "--hang-minutes",
        dest="hang_minutes",
        type=float,
        default=30,
        metavar="M",
        help="A batch in which no iteration ends for M minutes is a hang: "
        "a reproduction, frozen like a failure (default 30; 0: off)",
    )
    sfp.add_argument(
        "--dump",
        nargs="?",
        const="elf",
        default=None,
        choices=["elf", "kdump-zlib"],
        help="Also write each frozen node's memory to a vmcore with QMP "
        "dump-guest-memory (default format elf, which drgn and lustre-crash "
        "open directly; kdump-zlib is smaller and needs drgn --architecture)",
    )
    sfp.add_argument(
        "--no-pause",
        dest="no_pause",
        action="store_true",
        help="Leave a failing machine running instead of pausing it",
    )
    sfp.add_argument(
        "--prep",
        default=None,
        metavar="SCRIPT",
        help="A bash script run as root on every node before the first "
        "batch (install a test, set a fail_loc hook)",
    )
    sfp.add_argument(
        "--env",
        action="append",
        default=None,
        metavar="VAR=VAL",
        help="Environment for auster (repeatable)",
    )
    sfp.add_argument("--slow", action="store_true", help="SLOW=yes")
    sfp.add_argument(
        "--short-timeouts",
        dest="short_timeouts",
        action="store_true",
        help="As for suite run",
    )
    sfp.add_argument(
        "--real-nids",
        dest="real_nids",
        action="store_true",
        help="As for suite run",
    )
    sfp.add_argument(
        "--max-remakes",
        dest="max_remakes",
        type=int,
        default=2,
        metavar="N",
        help="Remake a worker's machine after infrastructure trouble up "
        "to N times (default 2)",
    )
    sfp.add_argument(
        "--confidence",
        type=float,
        default=0.95,
        help="Confidence of the rate's interval (default 0.95)",
    )
    _sfp_dir = sfp.add_argument(
        "--dir",
        default=None,
        metavar="DIR",
        help="Farm directory (default ./ltvm-suite/flake-SUITE-<time>)",
    )
    _sfp_dir.completer = complete_directories  # type: ignore[attr-defined]
    sfp.add_argument(
        "--prefix",
        default=None,
        help="Machine names: PREFIX1... or PREFIX-cl1... (default ltvmf)",
    )
    _sfp_target = sfp.add_argument(
        "--target", dest="os_target", default=None, help="OS target"
    )
    _sfp_target.completer = complete_targets  # type: ignore[attr-defined]
    sfp.add_argument("--kernel", default=None, help="Kernel for the VMs")
    sfp.add_argument(
        "--vcpus", type=int, default=None, help="As for suite queue"
    )
    sfp.add_argument("--mem", type=int, default=None, help="MiB per VM")
    sfp.add_argument(
        "--mdt-disks",
        dest="mdt_disks",
        type=int,
        default=None,
        help="MDTs per single VM (default 2)",
    )
    sfp.add_argument(
        "--ost-disks",
        dest="ost_disks",
        type=int,
        default=None,
        help="OSTs per single VM (default 4)",
    )
    sfp.add_argument(
        "--disk-size",
        dest="disk_size",
        default=None,
        help="As for suite queue",
    )
    sfp.add_argument(
        "--no-ksm",
        dest="no_ksm",
        action="store_true",
        help="As for suite queue",
    )
    sfp.add_argument(
        "--zfs", action="store_true", help="Targets on ZFS (deploy --zfs)"
    )
    sfp.add_argument(
        "--create-wait",
        dest="create_wait",
        type=int,
        default=1800,
        metavar="S",
        help="How long create waits for host memory (default 1800)",
    )
    for flag, dest in (
        ("--create-opt", "create_opt"),
        ("--deploy-opt", "deploy_opt"),
        ("--cluster-create-opt", "cluster_create_opt"),
        ("--cluster-deploy-opt", "cluster_deploy_opt"),
    ):
        sfp.add_argument(
            flag,
            dest=dest,
            action="append",
            default=None,
            metavar="OPT",
            help="As for suite queue",
        )
    for flag, what in (
        ("--status", "Print where the farm in DIR stands"),
        ("--collect", "Write and print the farm's summary.json again"),
        (
            "--stop",
            "Stop the farm in DIR: runs stop, machines go, frozen ones stay",
        ),
        ("--thaw", "QMP cont the farm's frozen machines, to ssh in"),
        ("--release", "Destroy the farm's frozen machines (thaw --on ones)"),
    ):
        a = sfp.add_argument(flag, default=None, metavar="DIR", help=what)
        a.completer = complete_directories  # type: ignore[attr-defined]
    sfp.set_defaults(func=cmd_suite_flake)


def _add_dial_parser(
    suite_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    sdp = suite_sub.add_parser(
        "dial",
        parents=[common],
        help="Explain how suite queue --dial picks subtests and where its "
        "numbers come from",
    )
    sdp.add_argument(
        "--zfs",
        action="store_true",
        help="Explain the ZFS values (default ldiskfs)",
    )
    sdp.set_defaults(func=cmd_suite_dial)


def _add_timings_parser(
    suite_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    stp = suite_sub.add_parser(
        "timings",
        parents=[common],
        help="Show or import the local subtest timings queue plans by",
    )
    stp.add_argument("suites", nargs="*", help="Suites to show (default all)")
    stp.add_argument(
        "--fs",
        choices=["ldiskfs", "zfs"],
        default="ldiskfs",
        help="Which timings (default ldiskfs)",
    )
    stp.add_argument(
        "--shape",
        default=None,
        metavar="TAG",
        help="A shape's timings, by its tag (cluster, or "
        "cluster:clients=3); default the plain single VM's",
    )
    _stp_import = stp.add_argument(
        "--import",
        dest="import_dirs",
        action="append",
        default=None,
        metavar="DIR",
        help="Add every results.yml under DIR (repeatable)",
    )
    _stp_import.completer = complete_directories  # type: ignore[attr-defined]
    stp.set_defaults(func=cmd_suite_timings)


def _results_dir(p: argparse.ArgumentParser) -> None:
    where = p.add_argument(
        "dir",
        metavar="DIR",
        help="The results directory of a suite queue or a suite run, or a "
        "copy of one",
    )
    where.completer = complete_directories  # type: ignore[attr-defined]


def _add_results_parser(
    suite_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    srp = suite_sub.add_parser(
        "results",
        parents=[common],
        help="What a queue or a run came to, its failures and their logs, "
        "as JSON (docs/CI_RESULTS.md); also while it runs",
    )
    _results_dir(srp)
    srp.add_argument(
        "--all",
        action="store_true",
        help="The whole document (results.json): every subtest, run, node "
        "and log",
    )
    srp.set_defaults(func=cmd_suite_results)


def _add_logs_parser(
    suite_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    slp = suite_sub.add_parser(
        "logs",
        parents=[common],
        help="List the logs of a queue, a suite or a subtest as JSON, "
        "search them (--grep) or print them (--print)",
    )
    _results_dir(slp)
    suite = slp.add_argument(
        "suite", nargs="?", default=None, help="Only this suite's logs"
    )
    suite.completer = complete_log_suites  # type: ignore[attr-defined]
    subtest = slp.add_argument(
        "subtest",
        nargs="?",
        default=None,
        help="Only this subtest's (64e): its own files, and its part of the "
        "suite's log and of each node's console",
    )
    subtest.completer = complete_log_subtests  # type: ignore[attr-defined]
    kind = slp.add_argument(
        "--kind",
        action="append",
        metavar="KIND",
        help="Only logs of this kind: console, suite_log, test_log, dmesg, "
        "debug_log, ... (repeatable)",
    )
    kind.completer = complete_log_kinds  # type: ignore[attr-defined]
    node = slp.add_argument("--node", default=None, help="Only this node's")
    node.completer = complete_log_nodes  # type: ignore[attr-defined]
    slp.add_argument(
        "--run",
        default=None,
        metavar="RUN",
        help="Only those of this run, one attempt of a queue's job",
    )
    slp.add_argument(
        "--id", default=None, help="The one log with this id, as listed"
    )
    slp.add_argument(
        "--grep",
        default=None,
        metavar="REGEX",
        help="The lines that match, case ignored",
    )
    slp.add_argument(
        "--print",
        action="store_true",
        help="Write the logs, or with --grep their matching lines, to "
        "stdout instead of JSON; each under a line with its id when "
        "there are several",
    )
    slp.set_defaults(func=cmd_suite_logs)


def _add_waits_parser(
    suite_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    swp = suite_sub.add_parser(
        "waits",
        parents=[common],
        help="Where runs taken with --wait-census spent their time: "
        "sleeps by call site, idle and busy time by subtest",
    )
    _swp_dirs = swp.add_argument(
        "dirs",
        nargs="+",
        metavar="DIR",
        help="Collected runs, or directories holding them (a queue's)",
    )
    _swp_dirs.completer = complete_directories  # type: ignore[attr-defined]
    _swp_src = swp.add_argument(
        "--source",
        default=None,
        metavar="DIR",
        help="The Lustre tests directory the runs used, to show and "
        "classify each call site's line",
    )
    _swp_src.completer = complete_directories  # type: ignore[attr-defined]
    swp.add_argument(
        "--idle-cpu",
        dest="idle_cpu",
        type=float,
        default=0.1,
        metavar="CPUS",
        help="A second is idle when every node used less than this many "
        "CPUs in it (default 0.1)",
    )
    swp.add_argument(
        "--top",
        type=int,
        default=25,
        metavar="N",
        help="Rows in each table (default 25)",
    )
    swp.add_argument(
        "--output",
        "-o",
        default=None,
        metavar="FILE",
        help="Also write the full report as JSON to FILE",
    )
    swp.set_defaults(func=cmd_suite_waits)
