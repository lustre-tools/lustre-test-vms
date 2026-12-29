"""``ltvm build check``: compile a Lustre tree for several targets.

The pieces are in ltvm_pkg/build_check.py; this is the plan, the run
and the report.  Each target's build is ``ltvm build lustre
--compile-only`` on its own copy of the tree, run as a child the way
``ltvm build release`` runs its builds (release_build.Runner), so its
whole output is that target's log.
"""

from __future__ import annotations

import argparse
import dataclasses
import getpass
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import Any

from ltvm_pkg import build_budget
from ltvm_pkg import build_check as bc
from ltvm_pkg import release_build as rb
from ltvm_pkg.cli.shared_args import ParentParsers, Subparsers
from ltvm_pkg.cli.util import (
    EXIT_ERROR,
    EXIT_OK,
    _error,
    _stdout_to_stderr,
    arch_for,
)

EXIT_INTERRUPTED = 130
# A build whose log stops growing for this long is stopped, as in
# `build release`.  The container's own --timeout (build_timeout) is the
# usual bound for a Lustre build; this also covers --prepare's.
STALL_SECONDS = 60 * 60
# A tree copy after a full server build is about 1.3 GiB.
TREE_BYTES = 2 * bc.GIB

_MODULES = re.compile(r"^--- Compile complete: (\d+) kernel modules", re.M)


def _raise_interrupt(signum: int, frame: Any) -> None:
    # Once: a second SIGTERM must not cut short stopping the builds.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def _work_dir(args: argparse.Namespace) -> Path:
    from ltvm_pkg.target_config import ARTIFACTS_DIR

    if args.work_dir:
        return Path(args.work_dir).resolve()
    try:
        user = getpass.getuser()
    except (KeyError, OSError):
        # a CI container's arbitrary uid has no passwd entry
        user = f"uid{os.getuid()}"
    return (ARTIFACTS_DIR / ".build-check" / user).resolve()


def _configure_args(args: argparse.Namespace) -> list[str]:
    return shlex.split(args.configure) if args.configure else []


def _child_args(
    args: argparse.Namespace, plan: bc.Plan, tree: Path, make_jobs: int
) -> list[str]:
    """The `ltvm build lustre` command line for one target."""
    argv = [
        "build",
        "lustre",
        plan.spec.target,
        "--kernel",
        str(plan.kernel),
        "--arch",
        plan.arch,
        "--lustre-tree",
        str(tree),
        "--compile-only",
        # A fresh copy configures anyway; --force also distcleans a
        # plain (non-git) tree that was copied after an in-place build.
        "--force",
        "--jobs",
        str(make_jobs),
    ]
    argv.append("--enable-server" if plan.server else "--disable-server")
    configure = _configure_args(args)
    if configure:
        argv.append("--configure=" + shlex.join(configure))
    if args.force_compat:
        argv.append("--force-compat")
    return argv


def cmd_build_check(args: argparse.Namespace) -> int:
    from ltvm_pkg.cli.build import (
        _preflight_podman,
        _resolve_lustre_tree,
    )
    from ltvm_pkg.lustre_version import git_version, read_version_file
    from ltvm_pkg.paths import usable_cpus
    from ltvm_pkg.release_package import load_saved_container

    use_json = args.json
    out = sys.stderr if use_json else sys.stdout

    def say(msg: str) -> None:
        print(msg, file=out, flush=True)

    for name, low in (("jobs", 1), ("make_jobs", 1), ("max_errors", 0)):
        value = getattr(args, name)
        if value is not None and value < low:
            return _error(
                f"--{name.replace('_', '-')} must be at least {low}", use_json
            )
    try:
        extra = _configure_args(args)
    except ValueError as e:
        return _error(f"--configure: {e}", use_json)
    if any(
        # autoconf takes -disable-server as well as --disable-server
        a.lstrip("-").split("=")[0] in ("enable-server", "disable-server")
        for a in extra
    ):
        return _error(
            "--configure: pass --enable-server or --disable-server to "
            "build check itself, so the compatibility gate and the report "
            "agree with what is built",
            use_json,
        )
    if args.enable_server and args.disable_server:
        return _error(
            "--enable-server and --disable-server contradict each other",
            use_json,
        )
    tree, err = _resolve_lustre_tree(args.lustre_tree)
    if err:
        return _error(
            err, use_json, hint="pass --lustre-tree /path/to/lustre-release"
        )
    assert tree is not None
    try:
        specs = bc.parse_specs(args.targets or [])
    except bc.BuildCheckError as e:
        return _error(
            str(e),
            use_json,
            hint="pass --targets rocky9,rocky10:6.12-rhel10.2,ubuntu2404",
        )
    # `podman machine start` (macOS) prints to stdout, which --json keeps
    # for the result.
    with _stdout_to_stderr(use_json):
        err_code = _preflight_podman(use_json, check_store=False)
    if err_code is not None:
        return err_code

    plans = bc.dedupe(
        [
            bc.resolve(
                s,
                arch_for(s.target, getattr(args, "arch", None)),
                load_saved=load_saved_container,
            )
            for s in specs
        ]
    )
    bad = [p.error for p in plans if p.error]
    if bad:
        return _error("; ".join(str(b) for b in bad), use_json)
    for p in plans:
        if args.disable_server:
            p.server = False
        elif args.enable_server:
            p.server = True

    results: dict[bc.Plan, bc.Result] = {}
    runnable = []
    for p in plans:
        if p.missing() and not args.prepare:
            hint = "; ".join(
                "ltvm " + shlex.join(c)
                for c in p.prepare_commands(tree, args.force_compat)
            )
            results[p] = bc.Result(
                p,
                bc.NOT_READY,
                message="; ".join(p.missing())
                + f" (run: {hint}, or pass --prepare)",
            )
        else:
            runnable.append(p)

    slots = bc.plan_slots(
        len(runnable),
        usable_cpus(),
        bc.mem_available(),
        jobs=args.jobs,
        make_jobs=args.make_jobs,
        max_make_jobs=build_budget.settings().max_jobs_per_build,
    )
    work = _work_dir(args)
    for opt, d in (
        ("--work-dir", work),
        ("--log-dir", Path(args.log_dir).resolve() if args.log_dir else None),
    ):
        if d is not None and (d == tree or tree in d.parents):
            return _error(
                f"{opt} {d} is inside the Lustre tree, which every target "
                f"copies",
                use_json,
                hint=f"pass a {opt} outside it",
            )
    # The pid alone can repeat across containers sharing a work dir.
    run_id = (
        time.strftime("%Y%m%d-%H%M%S")
        + f"-{os.getpid()}-{secrets.token_hex(3)}"
    )
    trees_dir = work / "trees"
    log_dir = (
        Path(args.log_dir).resolve() if args.log_dir else work / "logs" / run_id
    )
    trees_dir.mkdir(parents=True, exist_ok=True)
    run_lock = bc.run_lock(trees_dir, run_id)
    try:
        bc.prune(trees_dir, None if args.log_dir else work / "logs")
        if runnable:
            # Kept trees stay until the end; the others go as builds finish.
            trees = len(runnable) if args.keep_trees else slots.jobs
            free = shutil.disk_usage(trees_dir).free
            if free < trees * TREE_BYTES:
                return _error(
                    f"{free / bc.GIB:.1f} GiB free under {trees_dir}, and "
                    f"{trees} tree copies need about "
                    f"{trees * TREE_BYTES / bc.GIB:.0f} GiB",
                    use_json,
                    hint="pass --work-dir on a larger filesystem, or fewer --jobs",
                )
        log_dir.mkdir(parents=True, exist_ok=True)
        if args.log_dir:
            import fcntl

            log_lock = open(log_dir / ".ltvm-build-check.lock", "w")  # noqa: SIM115
            try:
                fcntl.flock(log_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return _error(
                    f"another ltvm build check is writing to --log-dir {log_dir}",
                    use_json,
                )
        # Fixed before --prepare can resolve a short kernel name to a full one.
        names = {p: p.name for p in plans}
        for p in runnable:
            # A reused --log-dir must not show an earlier run's errors.
            for suffix in (".log", ".prepare.log"):
                (log_dir / f"{names[p]}{suffix}").unlink(missing_ok=True)
        (log_dir / "summary.json").unlink(missing_ok=True)

        version, _ = git_version(tree)
        version = version or read_version_file(tree)
        say(f"Lustre tree: {tree} ({version or 'version unknown'})")
        say(f"Logs: {log_dir}")
        if runnable:
            say(
                f"Building {len(runnable)} target(s), {slots.jobs} at once, "
                f"make -j{slots.make_jobs} each"
                + (f" ({slots.note})" if slots.note else "")
            )

        runner = rb.Runner(
            # This ltvm, not REPO_ROOT's: LTVM_ROOT or an old install link
            # can name another checkout, one without --compile-only.
            ltvm=[
                sys.executable,
                str(Path(__file__).resolve().parents[2] / "ltvm"),
            ],
            arch=None,
            cpus=[None] * max(1, slots.jobs),
            say=say,
            stall_seconds=STALL_SECONDS,
            name="ltvm build check",
            # ltvm's own lines in order with the compiler's in the log
            env={"PYTHONUNBUFFERED": "1"},
        )

        def prepare(plan: bc.Plan, log: Path) -> str | None:
            """Build what the target lacks; None, or why it could not.  The
            kernel build only reads the Lustre tree (its patch series)."""
            # An earlier prepare may have built this target's container.
            fresh = bc.resolve(plan.spec, plan.arch, load_saved=None)
            for cmd in fresh.prepare_commands(tree, args.force_compat):
                if runner.stopping.is_set():
                    return "interrupted"
                say(f"{rb._clock()} {plan.spec.label}: ltvm {shlex.join(cmd)}")
                rc = runner.run(0, cmd, log)
                if rc != 0:
                    return f"--prepare: ltvm {shlex.join(cmd)} failed (rc={rc})"
            fresh = bc.resolve(plan.spec, plan.arch, load_saved=None)
            if fresh.missing():
                return "--prepare left: " + "; ".join(fresh.missing())
            plan.kernel, plan.build_tree = fresh.kernel, fresh.build_tree
            plan.container_ok = plan.kernel_ok = True
            return None

        def build(slot: int, plan: bc.Plan) -> bc.Result:
            log = log_dir / f"{names[plan]}.log"
            copy = trees_dir / f"{run_id}-{names[plan]}"
            t0 = time.monotonic()
            res = bc.Result(plan, bc.FAIL, log=log)
            created = False
            try:
                bc.copy_tree(tree, copy, version)
                created = True
                say(f"{rb._clock()} {plan.spec.label}: building")
                rc = runner.run(
                    slot, _child_args(args, plan, copy, slots.make_jobs), log
                )
                try:
                    text = log.read_text(errors="replace")
                except OSError:
                    text = ""
                if rc == 0:
                    res.status = bc.PASS
                    m = _MODULES.search(text)
                    res.modules = int(m.group(1)) if m else None
                else:
                    if runner.stopping.is_set():
                        res.status = bc.INTERRUPTED
                    elif rc == rb.STALLED:
                        res.message = (
                            f"no output for {STALL_SECONDS // 60} min; stopped"
                        )
                    res.errors = bc.extract_errors(text, args.max_errors)
                    res.message = (
                        res.message
                        or bc.ltvm_message(text)
                        or f"ltvm build lustre exited {rc}; see the log"
                    )
                return res
            except (bc.BuildCheckError, OSError, shutil.Error) as e:
                res.message = str(e)
                return res
            finally:
                res.seconds = time.monotonic() - t0
                if res.status != bc.INTERRUPTED:
                    say(
                        f"{rb._clock()} {plan.spec.label}: {res.status.upper()} "
                        f"in {bc.duration(res.seconds)}"
                    )
                if not created:
                    pass
                elif not args.keep_trees:
                    shutil.rmtree(copy, ignore_errors=True)
                elif copy.exists():
                    (copy / bc.KEEP_MARKER).touch()
                    res.tree = copy

        first: dict[tuple[str, str | None, str], bc.Plan] = {}
        old_term = signal.getsignal(signal.SIGTERM)
        old_int = signal.getsignal(signal.SIGINT)
        awake = None
        try:
            signal.signal(signal.SIGTERM, _raise_interrupt)
            # Launched in the background, SIGINT can arrive ignored, and the
            # builds would inherit that and skip their cleanup when stopped.
            if old_int is signal.SIG_IGN:
                signal.signal(signal.SIGINT, signal.default_int_handler)
            awake = rb.stay_awake()
            # Everything --prepare builds is built first, one at a time: a
            # kernel build takes every CPU, outside what the slots allow.
            for p in list(runnable):
                if not p.missing():
                    continue
                # Apart from the build's log, whose errors are the result.
                log = log_dir / f"{names[p]}.prepare.log"
                t0 = time.monotonic()
                try:
                    why = prepare(p, log)
                except KeyboardInterrupt:
                    # runner.run stopped the child on its way out
                    runner.stopping.set()
                    why = "interrupted"
                if why is None:
                    continue
                runnable.remove(p)
                if runner.stopping.is_set():
                    results[p] = bc.Result(p, bc.INTERRUPTED, log=log)
                    break
                try:
                    text = log.read_text(errors="replace")
                except OSError:
                    text = ""
                results[p] = bc.Result(
                    p,
                    bc.FAIL,
                    time.monotonic() - t0,
                    log=log,
                    message=why,
                    errors=bc.extract_errors(text, args.max_errors),
                )
            # --prepare can resolve two specs to one build (a short and a
            # full kernel name); build it once.
            for p in runnable:
                first.setdefault((p.spec.target, p.kernel, p.arch), p)
            once = list(first.values())
            if once and not runner.stopping.is_set():
                results.update(
                    rb.run_parallel(
                        once,
                        slots.jobs,
                        build,
                        runner,
                        one_per_target=False,
                        failed=lambda p, why: bc.Result(
                            p, bc.FAIL, message=why
                        ),
                    )
                )
        except KeyboardInterrupt:
            # outside prepare() and run_parallel(), which handle their own
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            runner.stop()
        finally:
            signal.signal(signal.SIGTERM, old_term)
            signal.signal(signal.SIGINT, old_int)
            if awake is not None:
                awake.terminate()
        for p in runnable:
            q = first.get((p.spec.target, p.kernel, p.arch))
            if p not in results and q is not None and q in results:
                results[p] = dataclasses.replace(results[q], plan=p)
        for p in plans:
            if p not in results:
                results[p] = bc.Result(
                    p, bc.INTERRUPTED, message="did not finish"
                )
        ordered = [results[p] for p in plans]

        passed = all(r.status == bc.PASS for r in ordered)
        summary = {
            "lustre_tree": str(tree),
            "lustre_version": version,
            "passed": passed,
            "log_dir": str(log_dir),
            "results": [r.as_dict() for r in ordered],
        }
        (log_dir / "summary.json").write_text(
            json.dumps(summary, indent=2) + "\n"
        )
        if use_json:
            print(json.dumps(summary, indent=2))
        else:
            print()
            print(bc.report(ordered))
        if runner.stopping.is_set():
            return EXIT_INTERRUPTED
        return EXIT_OK if passed else EXIT_ERROR
    finally:
        (trees_dir / f"{run_id}.lock").unlink(missing_ok=True)
        run_lock.close()


# ------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------


def add_check_parser(build_sub: Subparsers, shared: ParentParsers) -> None:
    """Register ``ltvm build check``."""
    bchk = build_sub.add_parser(
        "check",
        parents=[shared.common, shared.force_compat],
        help="Compile a Lustre tree against several targets and report "
        "pass or fail with the errors, for CI; makes no image or staging",
    )
    bchk.add_argument(
        "--targets",
        action="append",
        metavar="TARGET[:KERNEL],...",
        help="Targets to compile against, comma-separated, each with an "
        "optional kernel (default: the target's); repeatable",
    )
    bchk.add_argument(
        "--lustre-tree", help="Path to Lustre source tree (default: cwd)"
    )
    srv = bchk.add_mutually_exclusive_group()
    srv.add_argument(
        "--enable-server",
        action="store_true",
        default=False,
        help="Build server and client for every target "
        "(default: per targets.yaml lustre.mode)",
    )
    srv.add_argument(
        "--disable-server",
        action="store_true",
        default=False,
        help="Build the client only, for every target",
    )
    bchk.add_argument(
        "--configure",
        help="Extra configure arguments (quoted string), added after the "
        "target's own.  The = form works too: --configure=--with-o2ib=no",
    )
    bchk.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="Most targets to build at once (default: one per 4 CPUs; "
        "fewer when memory is short)",
    )
    bchk.add_argument(
        "--make-jobs",
        type=int,
        default=None,
        metavar="N",
        help="make -j for each build (default: the CPUs shared out)",
    )
    bchk.add_argument(
        "--prepare",
        action="store_true",
        default=False,
        help="Build a missing build container or kernel first, instead "
        "of reporting the target not ready.  Never builds an image",
    )
    bchk.add_argument(
        "--max-errors",
        type=int,
        default=10,
        metavar="N",
        help="Errors to report per target (default 10)",
    )
    bchk.add_argument(
        "--work-dir",
        metavar="DIR",
        help="Where the per-target tree copies go, and the logs unless "
        "--log-dir (default: <artifacts>/.build-check/<user>)",
    )
    bchk.add_argument(
        "--log-dir",
        metavar="DIR",
        help="Per-target build logs and summary.json "
        "(default: <work-dir>/logs/<run>)",
    )
    bchk.add_argument(
        "--keep-trees",
        action="store_true",
        default=False,
        help="Keep each target's built tree copy (default: removed "
        "once its build ends)",
    )
    bchk.set_defaults(func=cmd_build_check)
