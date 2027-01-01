"""The `ltvm suite queue` command: its options as the queue's config, the
start of a new queue, --resume, and the run to its end.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import (
    disk_floor,
    fork_idle,
    interrupts,
    ltsh_placement,
    queue_base,
    queue_share,
    random_order,
    sizes,
    suite_plan,
    suite_require,
    suite_results,
    suite_run,
    suite_schedule,
    suite_shape,
)
from .qemu_run import die
from .queue_base import (
    LOG,
    STATE,
    SUMMARY,
    _lock,
    _named_roles,
    control_values,
    job_shape,
    stop_child,
)
from .queue_control import cmd_queue_set, cmd_queue_status, cmd_queue_stop
from .queue_job import read_state
from .queue_ops import Ops
from .queue_plan import (
    QueuePlan,
    QueuePlanner,
    check_must_run,
    check_plan,
    check_rdma,
    check_variants,
    plan_cost,
    plan_forks,
    project_queue,
    report_dry_run,
    with_full,
)
from .queue_summary import print_summary, queue_exit, summarize
from .queue_watch import DiskWatch, QueueWatch
from .suite_dial import DIAL_TABLE, write_dial_table
from .suite_queue import Queue
from .suite_run import Unreachable
from .vm_state import DISK_CACHE_MODES, EXIT_ERROR

DEFAULT_CHUNK_MINUTES = 40.0
DEFAULT_PREFIX = "ltvmq"


def prepare_resume(q: Queue) -> None:
    """Put the state of a dead runner right: an assigned job back to
    pending; a running job followed if its VM is still the queue's and
    the run is there, or the VM does not answer (it may be in kdump, and
    following it saves the crash); else pending again (not counted as an
    attempt); and every other VM of the queue it left destroyed."""
    for rec in q.state["vms"]:
        child = rec.pop("child", None)
        if child and stop_child(child):
            q.log(
                f"{rec['name']}: stopped the last runner's ltvm "
                f"(process group {child['pid']})"
            )
    keep: set[str] = set()
    adopted_clock = False
    for job in q.jobs():
        if job.state == "assigned":
            job.state, job.vm = "pending", None
        elif job.state == "running":
            vm = job.vm
            att = job.attempts[-1] if job.attempts else None
            # The last runner judged this attempt and died before it
            # settled the job.
            judged = att.get("verdict") if att else None
            if judged and job.max_attempts == 1:
                q.settle_judged(job)
                q.log(f"{job.id}: its attempt ended {judged}")
                continue
            alive = False
            if vm and att and q.ops.owned(vm, q.shape_of(vm)):
                if att.get("paused_at") is not None:
                    # The last runner's watcher paused it and died.
                    if not q.ops.resume(vm, q.shape_of(vm)):
                        die(
                            f"{vm}: could not resume the previous runner's paused guest"
                        )
                    att.pop("paused_at", None)
                    q.log(f"{vm}: resumed after the last runner")
                try:
                    st = q.ops.status(vm, att["run_id"])
                except Unreachable:
                    alive = True
                else:
                    alive = st is not None
                    if st is not None and st.state == "done":
                        att["seen_done"] = {"rc": st.rc}
                        if st.rebooted:
                            att["rebooted"] = list(st.rebooted)
            if alive and vm:
                if att is not None and att.get("timewarp_requested"):
                    att["clock_stop_requested"] = True
                    adopted_clock = True
                    q.log(
                        f"{vm}: stopping adopted timewarp run {att['run_id']}"
                    )
                keep.add(vm)
                continue
            if judged:
                q.settle_judged(job)
                q.log(f"{job.id}: its attempt ended {judged}")
                continue
            if att:
                job.attempts.pop()
            job.state, job.vm = "pending", None
            q.log(f"{job.id}: its VM or run is gone; pending again")
    if not q.save() and adopted_clock:
        print(
            "warning: adopted timewarp stop intent was not saved; "
            "the resumed queue will stop the run",
            file=sys.stderr,
            flush=True,
        )
    for rec in list(q.state["vms"]):
        if rec["destroyed"] is None and rec["name"] not in keep:
            shape = str(rec.get("shape") or "single")
            if q.ops.owned(rec["name"], shape):
                if rec.get("crash_error"):
                    die(
                        f"{rec['name']}: save the dump and destroy the VM before resuming"
                    )
                q.log(f"{rec['name']}: left by the last runner; destroying")
                q.machines.tear_down(rec["name"], shape)
            elif q.ops.exists(rec["name"], shape):
                rec["destroyed"] = rec.get("up") or rec["created"]
                rec["result"] = "not ours"
            else:
                rec["destroyed"] = rec.get("up") or rec["created"]
                rec["result"] = "gone"
    q.save()


class _Stopped(KeyboardInterrupt):
    """SIGTERM to the runner (`--stop`), or its terminal is gone: handled
    as a Ctrl-C is.  Says which."""


def _on_stop(signum: int, frame: Any) -> None:
    if signum == signal.SIGHUP:
        interrupts.outlive_terminal()
        raise _Stopped("the loss of its terminal")
    raise _Stopped("`ltvm suite queue --stop`")


@contextlib.contextmanager
def stoppable() -> Iterator[None]:
    """Raise _Stopped at a SIGTERM or a hangup."""
    old = {signal.SIGTERM: signal.signal(signal.SIGTERM, _on_stop)}
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:  # nohup
        old[signal.SIGHUP] = signal.signal(signal.SIGHUP, _on_stop)
    try:
        yield
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)


def _weight_arg(value: float | None) -> float:
    if value is None:
        return 1.0
    if not (queue_share.MIN_WEIGHT <= value <= queue_share.MAX_WEIGHT):
        die(
            f"--weight must be from {queue_share.MIN_WEIGHT:g} to "
            f"{queue_share.MAX_WEIGHT:g}"
        )
    return float(value)


def _disk_floor_arg(value: str) -> str:
    try:
        disk_floor.parse_size(value)
    except disk_floor.SizeError as e:
        die(f"--disk-floor: {e}")
    return str(value)


def _root_size_arg(value: str | None) -> str | None:
    """Refuse what `ltvm create --root-size` would refuse, before there
    is a queue whose creates all fail.  Empty is its default."""
    if value and value.strip():
        try:
            sizes.disk(value, sizes.ROOT_MIN)
        except sizes.SizeError as e:
            die(f"--root-size: {e}")
    return value


def default_qdir() -> Path:
    return suite_run.results_root() / time.strftime("queue-%Y%m%d-%H%M%S")


# What --image-lustre cannot go with: each needs a tree or ships
# something into the machines.
_IMAGE_LUSTRE_EXCLUDES = (
    ("--lustre-tree", "lustre_tree"),
    ("--server-tree", "server_tree"),
    ("--zfs", "zfs"),
    ("--deploy-opt", "deploy_opt"),
    ("--changed-since", "changed_since"),
)


def image_lustre_from_args(args: argparse.Namespace) -> dict[str, Any]:
    """The Lustre in the image the queue's machines boot, with a copy
    of its test scripts to plan from (read from the image, no VM).
    Dies when that image has no Lustre."""
    from .cli.util import arch_for
    from .image_store import current_image
    from .target_config import TargetConfig
    from .vm_state import DEFAULT_TARGET, lustre_libdir

    for flag, dest in _IMAGE_LUSTRE_EXCLUDES:
        if getattr(args, dest, None):
            die(f"--image-lustre runs the image's Lustre; drop {flag}")
    target = args.os_target or DEFAULT_TARGET
    try:
        tc = TargetConfig(target, arch=arch_for(target))
        image_dir = tc.image_output_dir(args.kernel)
    except ValueError as e:
        die(f"--image-lustre: {e}")
    image = current_image(image_dir)
    meta = {}
    with contextlib.suppress(OSError, ValueError):
        meta = json.loads((image_dir / "meta.json").read_text())
    version = meta.get("lustre_version") if isinstance(meta, dict) else None
    if image is None or not version:
        die(
            f"--image-lustre: the {target} image in {image_dir} has no "
            f"Lustre; fetch one that does: ltvm target fetch {target}"
        )
    real = image.resolve()
    key = hashlib.sha256(str(real).encode()).hexdigest()[:16]
    root = suite_run.state_root() / "image-scripts" / key
    tests = root / "lustre" / "tests"
    if not (tests / "test-framework.sh").is_file():
        debugfs = ltsh_placement.debugfs()
        if debugfs is None:
            die(
                "--image-lustre reads the image's test scripts with debugfs "
                "(e2fsprogs), which is not installed"
            )
        tmp = root.with_name(f".{key}.{os.getpid()}")
        shutil.rmtree(tmp, ignore_errors=True)
        (tmp / "lustre").mkdir(parents=True)
        # rdump keeps the directory's name, tests.  It cannot chown as a
        # user and says so on stderr, which is harmless here.
        src = f"{lustre_libdir(tc.os_family)}/tests"
        subprocess.run(
            [debugfs, "-R", f"rdump {src} {tmp / 'lustre'}", str(real)],
            capture_output=True,
            timeout=300,
        )
        if not (tmp / "lustre" / "tests" / "test-framework.sh").is_file():
            shutil.rmtree(tmp, ignore_errors=True)
            die(f"--image-lustre: {real} has no {src}/test-framework.sh")
        shutil.rmtree(root, ignore_errors=True)
        tmp.rename(root)
    return {
        "version": version,
        "target": target,
        "kernel": image_dir.name,
        "image": str(real),
        "scripts": str(root),
    }


def random_order_config(args: argparse.Namespace) -> dict[str, Any]:
    """The config's random_order (seed, and the command that replays the
    queue), or nothing for file order."""
    seed = random_order.from_args(args)
    if seed is None:
        return {}
    replay = random_order.replay_command(
        sys.argv[1:],
        seed,
        drop=("--queue-dir",),
        drop_flags=("--dry-run", "-n"),
    )
    return {"random_order": {"seed": seed, "replay": replay}}


def _resolve_create_options(cfg: dict[str, Any]) -> None:
    """Apply resource overrides before sizing, partitioning and fork selection."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--mem", "--me", type=int)
    parser.add_argument("--vcpus", "--vcpu", "--vcp", "--vc", type=int)
    parser.add_argument("--disk-size", "--disk-s", "--disk-si", "--disk-siz")
    parser.add_argument("--root-size")
    parser.add_argument("--disk-cache", choices=DISK_CACHE_MODES)
    for kind, key in (
        (suite_shape.SINGLE, "create_opts"),
        (suite_shape.CLUSTER, "cluster_create_opts"),
    ):
        options = cfg.get(key) or []
        if not options:
            continue
        for word in options:
            flag = word.partition("=")[0]
            if flag.startswith("--ow") and "--owner-id".startswith(flag):
                die(f"{flag}: the queue sets its own VM owner")
        overrides, rest = parser.parse_known_args(options)
        cfg[key] = rest
        if overrides.disk_size is not None:
            overrides.disk_size = overrides.disk_size.strip().upper()
            try:
                suite_shape.check_disk(kind, overrides.disk_size)
            except suite_shape.ShapeError as e:
                die(str(e))
        _root_size_arg(overrides.root_size)
        if not cfg.get("shapes"):
            cfg["shapes"] = {
                suite_shape.SINGLE: suite_shape.single_default(cfg)
            }
        for shape in cfg["shapes"].values():
            if shape["kind"] != kind:
                continue
            for field in ("mem", "vcpus"):
                value = getattr(overrides, field)
                if value is not None:
                    if value < 1:
                        die(f"--{field} must be positive")
                    shape[field] = value
            if overrides.disk_size is not None:
                shape["disk"] = overrides.disk_size
            for key in ("root_size", "disk_cache"):
                if (value := getattr(overrides, key)) is not None:
                    shape[key] = value
    if cfg.get("image_lustre"):
        for name, shape in (cfg.get("shapes") or {}).items():
            if set(suite_shape.backends(cfg, shape).values()) != {"ldiskfs"}:
                die(f"--image-lustre requires ldiskfs targets (shape {name})")


def config_from_args(args: argparse.Namespace) -> dict[str, Any]:
    image_lustre = (
        image_lustre_from_args(args)
        if getattr(args, "image_lustre", False)
        else None
    )
    tree = (
        None
        if image_lustre
        else Path(os.path.abspath(os.path.expanduser(args.lustre_tree)))
    )
    prefix = args.prefix or DEFAULT_PREFIX
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", prefix):
        die(f"bad --prefix {prefix!r}: use letters, digits and ._-")
    max_vms = args.max_vms
    if max_vms is not None and max_vms < 1:
        die("--max-vms must be at least 1")
    interop = interop_from_args(args, tree) if tree else None
    max_clusters = getattr(args, "max_clusters", None)
    if max_clusters is None:
        # An interop queue runs on clusters alone, so it takes the
        # machines --max-vms would have had.
        max_clusters = max_vms if interop else None
    if max_clusters is not None and max_clusters < 0:
        die("--max-clusters must be 0 or more")
    target = getattr(args, "target_minutes", None)
    if target is not None and (not math.isfinite(target) or target <= 0):
        die("--target-minutes must be more than 0")
    resource = resource_target_arg(getattr(args, "resource_target", None))
    explicit_chunk = args.chunk_minutes is not None
    if args.chunk_minutes is None:
        args.chunk_minutes = DEFAULT_CHUNK_MINUTES
    elif target is not None:
        die("give --chunk-minutes or --target-minutes, not both")
    if not math.isfinite(args.chunk_minutes) or args.chunk_minutes <= 0:
        die("--chunk-minutes must be more than 0")
    placed = getattr(args, "placed_skips_fail", None)
    if placed is None:
        placed = getattr(args, "subtests_key", None) == "split"
    cfg = {
        "lustre_tree": str(tree) if tree else None,
        "image_lustre": image_lustre,
        "target": args.os_target,
        "kernel": args.kernel,
        "vcpus": args.vcpus,
        "mem": args.mem,
        "mdt_disks": args.mdt_disks,
        "ost_disks": args.ost_disks,
        "disk_size": args.disk_size,
        "root_size": _root_size_arg(args.root_size),
        "disk_cache": args.disk_cache,
        "no_ksm": args.no_ksm,
        "create_opts": list(args.create_opt or []),
        "deploy_opts": list(args.deploy_opt or []),
        "zfs": args.zfs,
        "max_vms": max_vms,
        "resource_target": resource
        if resource is not None
        else suite_schedule.DEFAULT_TARGET,
        "explicit_chunk": explicit_chunk,
        "chunk_minutes": args.chunk_minutes,
        "target_minutes": target,
        "prefix": prefix,
        "slow": args.slow,
        "keep_mounted": not getattr(args, "no_keep_mounted", False),
        "debug_logs": args.debug_logs,
        "full_results": bool(getattr(args, "full_results", False)),
        "short_timeouts": bool(getattr(args, "short_timeouts", False)),
        "real_nids": bool(getattr(args, "real_nids", False)),
        "snapshots": bool(getattr(args, "snapshots", False)),
        "fork": not getattr(args, "no_fork", False),
        **({"timewarp": True} if getattr(args, "timewarp", False) else {}),
        **(
            {"timewarp_budget": args.timewarp_budget}
            if getattr(args, "timewarp_budget", None) is not None
            else {}
        ),
        **(
            {"timewarp_vcpus": args.timewarp_vcpus}
            if getattr(args, "timewarp_vcpus", None)
            else {}
        ),
        **random_order_config(args),
        "wait_census": bool(getattr(args, "wait_census", False)),
        "job_timeout": args.job_timeout,
        "hang_minutes": getattr(args, "hang_minutes", None),
        "create_wait": args.create_wait,
        "max_clusters": max_clusters,
        "placed_skips_fail": bool(placed),
        "require": getattr(args, "require", None) or suite_require.DEFAULT_MODE,
        "weight": _weight_arg(getattr(args, "weight", None)),
        "disk_floor": (
            None
            if getattr(args, "disk_floor", None) is None
            else _disk_floor_arg(args.disk_floor)
        ),
        "cluster_create_opts": list(
            getattr(args, "cluster_create_opt", None) or []
        ),
        "cluster_deploy_opts": list(
            getattr(args, "cluster_deploy_opt", None) or []
        ),
    }
    if interop:
        cfg["interop"] = interop
    default = getattr(args, "default_shape", None)
    if not default:
        default = suite_shape.INTEROP if interop else suite_shape.SINGLE
        if interop and _named_roles(interop):
            default = suite_shape.CLUSTER
    flags = list(getattr(args, "shape", None) or [])
    defs: list[str] = []
    if getattr(args, "subtests_key", None) == "split" and getattr(
        args, "subtests_file", None
    ):
        # The file's shapes, less those a --shape redefines.
        given = {d.partition("=")[0] for d in flags}
        try:
            defs = [
                f"{k}={v}"
                for k, v in suite_plan.load_file_shapes(
                    Path(os.path.expanduser(args.subtests_file))
                ).items()
                if k not in given
            ]
        except suite_plan.PlanError as e:
            die(str(e))
    try:
        cfg["shapes"] = suite_shape.shapes_from_args(
            defs + flags, cfg, _named_shapes(args) | {default}
        )
    except suite_shape.ShapeError as e:
        die(str(e))
    _resolve_create_options(cfg)
    if default not in cfg["shapes"]:
        die(f"--default-shape {default}: no such shape")
    if interop and cfg["shapes"][default]["kind"] != suite_shape.CLUSTER:
        die(
            f"--server-tree runs on clusters; --default-shape {default} is not one"
        )
    cfg["default_shape"] = default
    return cfg


def _by_role(args: argparse.Namespace, what: str) -> dict[str, str]:
    """`--server-WHAT [ROLE=]VALUE` as {"server_WHAT": VALUE} and, for a
    role's own, {"mds_WHAT": VALUE}."""
    out: dict[str, str] = {}
    for text in getattr(args, f"server_{what}", None) or []:
        role, eq, value = text.partition("=")
        if not eq or role not in suite_shape.SERVER_ROLES:
            role, value = "server", text
        if not value or f"{role}_{what}" in out:
            die(f"--server-{what} {text}: one value for each role")
        out[f"{role}_{what}"] = value
    return out


def interop_from_args(
    args: argparse.Namespace, client_tree: Path
) -> dict[str, Any] | None:
    """An interop queue's servers, from --server-tree, --server-target
    and --server-kernel, with every tree's version; None without
    --server-tree.  The clients are the queue's own (--lustre-tree,
    --target, --kernel): their test scripts run every suite, as in
    Autotest's interop testing."""
    from .lustre_version import release_of, tree_version

    trees = _by_role(args, "tree")
    builds = {**_by_role(args, "target"), **_by_role(args, "kernel")}
    if not trees:
        if builds:
            die("--server-target and --server-kernel go with --server-tree")
        return None
    for key, given in trees.items():
        tree = Path(os.path.abspath(os.path.expanduser(given)))
        if not tree.is_dir():
            die(f"--server-tree {tree}: no such directory")
        trees[key] = str(tree)
    if set(trees.values()) == {str(client_tree)}:
        die("--server-tree is --lustre-tree; an interop run wants two trees")
    out: dict[str, Any] = {
        "server_target": None,
        "server_kernel": None,
        **trees,
        **builds,
        "client_version": tree_version(client_tree),
    }
    own = [r for r in suite_shape.SERVER_ROLES if f"{r}_tree" in trees]
    if own:
        # Every role is named, so the label says what each one runs.
        own = [r for r in suite_shape.SERVER_ROLES if r != "mgs" or r in own]
    for role in own or ["server"]:
        out[f"{role}_version"] = tree_version(
            suite_shape.role_tree(out, role, client_tree)
        )
    # What keys the timings: releases, not builds, so the next commit on
    # any side still finds them.
    names = [(r, f"{r}_version") for r in own] or [("s", "server_version")]
    out["label"] = "-".join(
        f"{name}{release_of(out[key]) or 'unknown'}"
        for name, key in [*names, ("c", "client_version")]
    )
    return out


def _named_shapes(args: argparse.Namespace) -> set[str]:
    """The shapes the suites on the command line name (`SUITE@NAME`)."""
    out = set()
    for text in getattr(args, "suites", None) or []:
        try:
            shape = suite_plan.parse_spec(text).shape
        except suite_plan.PlanError:
            continue
        if shape:
            out.add(shape)
    return out


def resource_target_arg(value: float | None) -> float | None:
    try:
        return control_values({"resource_target": value}).get("resource_target")
    except ValueError as e:
        die(f"--resource-target: {e}")


def refuse_new_plan(args: argparse.Namespace) -> None:
    """--resume takes nothing that would plan the queue anew."""
    if (
        args.suites
        or getattr(args, "full", False)
        or getattr(args, "review", False)
    ):
        die("--resume continues a queue; give no suites with it")
    if getattr(args, "dial", None) is not None:
        die("--resume keeps the queue's own dial; give no --dial with it")
    if getattr(args, "random_order", False) or (
        getattr(args, "random_seed", None) is not None
    ):
        die(
            "--resume keeps the queue's own order; give no "
            "--random-order or --random-seed with it"
        )
    if getattr(args, "changed_since", None) or getattr(args, "must_run", None):
        die(
            "--resume keeps the queue's own plan; give no "
            "--changed-since or --must-run with it"
        )
    if getattr(args, "dry_run", False):
        die(
            "--resume runs the queue; give no --dry-run with it "
            f"(--status {args.resume} shows what is left)"
        )


def note_ignored(args: argparse.Namespace, cfg: dict[str, Any]) -> None:
    """Name the options that were given and that --resume does nothing
    with, unless they say what the queue (*cfg*) has."""
    taken = {"resume", *(dest for _flag, dest in _RESUME_CHANGES)}
    ignored = [
        flag
        for dest, (flag, default) in getattr(
            args, "option_defaults", {}
        ).items()
        if dest not in taken
        and getattr(args, dest) not in (default, cfg.get(dest))
    ]
    if ignored:
        print(
            "note: --resume keeps the queue's own settings; ignoring "
            + ", ".join(ignored),
            file=sys.stderr,
            flush=True,
        )


def change_resumed(args: argparse.Namespace, cfg: dict[str, Any]) -> None:
    """Put what --resume may change into the queue's config, and refuse
    the other settings unless they are the queue's own."""
    if getattr(args, "snapshots", False) and not cfg.get("snapshots"):
        die("--resume keeps the queue's own --snapshots setting")
    if getattr(args, "no_fork", False):
        cfg["fork"] = False
    if getattr(args, "full_results", False):
        cfg["full_results"] = True
    if getattr(args, "timewarp", False) and not cfg.get("timewarp"):
        die("--resume keeps the queue's own --timewarp setting")
    budget = getattr(args, "timewarp_budget", None)
    if budget is not None and budget != cfg.get(
        "timewarp_budget", suite_run.TIMEWARP_BUDGET
    ):
        die("--resume keeps the queue's own --timewarp-budget setting")
    tw_vcpus = getattr(args, "timewarp_vcpus", None)
    if tw_vcpus and tw_vcpus != cfg.get("timewarp_vcpus"):
        die("--resume keeps the queue's own --timewarp-vcpus setting")
    if args.max_vms is not None:
        cfg["max_vms"] = args.max_vms
    if getattr(args, "max_clusters", None) is not None:
        cfg["max_clusters"] = args.max_clusters
    if (
        resource := resource_target_arg(getattr(args, "resource_target", None))
    ) is not None:
        cfg["resource_target"] = resource
    if getattr(args, "placed_skips_fail", None) is not None:
        cfg["placed_skips_fail"] = args.placed_skips_fail
    if getattr(args, "require", None) is not None:
        cfg["require"] = args.require
    if getattr(args, "weight", None) is not None:
        cfg["weight"] = _weight_arg(args.weight)
    if getattr(args, "disk_floor", None) is not None:
        cfg["disk_floor"] = _disk_floor_arg(args.disk_floor)
    if getattr(args, "hang_minutes", None) is not None:
        cfg["hang_minutes"] = args.hang_minutes


def resume_queue(args: argparse.Namespace) -> int:
    from . import queue_hosts

    refuse_new_plan(args)
    if queue_hosts.is_spread(args.resume):
        for flag, dest in _RESUME_CHANGES:
            value = getattr(args, dest, None)
            if value is not None and value is not False:
                die(
                    f"{flag}: this queue runs on several hosts; change "
                    f"its limits with --set {args.resume}, and give "
                    "--resume alone"
                )
        note_ignored(args, {})
        return queue_hosts.resume(args.resume, args.json)
    qdir = Path(os.path.abspath(os.path.expanduser(args.resume)))
    try:
        saved = read_state(qdir / STATE)
    except (OSError, ValueError) as e:
        die(f"cannot read {qdir / STATE}: {e}")
    _resolve_create_options(saved["config"])
    shapes = saved["config"].get("shapes") or {}
    for name in sorted({job_shape(j) for j in saved["jobs"]}):
        if disk := shapes.get(name, {}).get("disk"):
            try:
                suite_shape.check_disk(name, disk)
            except suite_shape.ShapeError as e:
                die(f"cannot resume {qdir}: {e}")
    change_resumed(args, saved["config"])
    note_ignored(args, saved["config"])
    # Written before the resource scheduler, or by the bisect of such an
    # ltvm on another host.  Its jobs, runs and caps mean the same here.
    old = "resource_target" not in saved["config"]
    if old:
        saved["config"]["resource_target"] = suite_schedule.DEFAULT_TARGET
    held = _lock(qdir)
    q = Queue(qdir, saved, Ops(saved["config"], qdir), args.json)
    q.log(f"resuming {qdir}")
    if old:
        q.log(
            "an older ltvm's queue: it now starts machines as the host has "
            f"room, --resource-target {suite_schedule.DEFAULT_TARGET:g}, "
            "within its --max-vms and --max-clusters"
        )
    if saved["config"].get("snapshots"):
        from .mem_snapshot import host_problems

        problems = host_problems()
        if problems:
            # A queue another tool wrote (ltvm bisect on a remote
            # host) asks for snapshots without knowing the host.
            saved["config"]["snapshots"] = False
            q.log(
                f"snapshots: off ({problems[0]}); machines clean up and format"
            )
    prepare_resume(q)
    if note := plan_forks(saved["jobs"], saved["config"]):
        q.log(note)
    return _run(q, held)


def start_queue(
    args: argparse.Namespace, plan: QueuePlan, found: dict[str, dict[str, Any]]
) -> int:
    """Make the planned queue's directory and run it, on this host or, as
    *found* describes them, on others."""
    from . import queue_hosts

    cfg, jobs, dial, shares = plan.cfg, plan.jobs, plan.dial, plan.shares
    if shares is None:
        check_variants(cfg, jobs)
        check_rdma(cfg, jobs)
    if shares is None and jobs and cfg.get("snapshots"):
        from .mem_snapshot import host_problems

        problems = host_problems()
        if problems:
            die(f"--snapshots: {problems[0]}")

    qdir = (
        Path(os.path.abspath(os.path.expanduser(args.queue_dir)))
        if args.queue_dir
        else default_qdir()
    )
    if (qdir / STATE).exists():
        die(f"{qdir} already holds a queue; continue it with --resume {qdir}")
    qdir.mkdir(parents=True, exist_ok=True)
    if dial:
        dial.record["table"] = str(
            write_dial_table(dial.rows, qdir / DIAL_TABLE)
        )
    cfg["owner"] = f"suite-queue:{qdir}"
    state: dict[str, Any] = {
        "version": 1,
        "config": cfg,
        "jobs": jobs,
        "vms": [],
        "schedule": plan.projection,
        "started": queue_base.now(),
        "finished": None,
    }
    if dial and dial.record:
        state["dial"] = dial.record
    if plan.needed:
        state["must_run"] = plan.needed
    if shares is not None:
        del state["schedule"]
        write_exclusions(qdir, plan.exclusions)
        if not args.json:
            plan.show()
        return queue_hosts.start(shares, found, state, qdir, args.json)
    ops = Ops(cfg, qdir)
    q = Queue(qdir, state, ops, args.json)
    taken = machines_in_the_way(q)
    if taken:
        die(
            f"VM or cluster {taken[0]} exists already; give another "
            f"--prefix, or destroy it ({' '.join(taken)})"
        )
    held = _lock(qdir)
    q.save()
    write_exclusions(qdir, plan.exclusions)
    if not args.json:
        plan.show()
    q.log(f"queue in {qdir}")
    if plan.fork_note:
        q.log(plan.fork_note)
    return _run(q, held)


def cmd_suite_queue(args: argparse.Namespace) -> int:
    from . import queue_hosts

    use_json = args.json
    if getattr(args, "probe_host", None):
        return queue_hosts.answer_probe(args.probe_host)
    if getattr(args, "status", None) is not None:
        return cmd_queue_status(args.status, use_json)
    if getattr(args, "host", None) and (
        args.resume
        or getattr(args, "stop", None)
        or getattr(args, "set_dir", None)
    ):
        die("a queue keeps the hosts it was started with; drop --host")
    for flag, value in (
        ("--stop", getattr(args, "stop", None)),
        ("--set", getattr(args, "set_dir", None)),
    ):
        if value and (args.suites or args.resume):
            die(
                f"{flag} acts on a queue that exists; give no suites or --resume"
            )
    if getattr(args, "stop", None):
        return cmd_queue_stop(args.stop, getattr(args, "stop_wait", 60))
    if getattr(args, "set_dir", None):
        return cmd_queue_set(args)
    if args.resume:
        return resume_queue(args)

    if getattr(args, "subtests_key", None) and not args.subtests_file:
        args.subtests_file = str(suite_plan.SUITE_DATA / "cluster-subsets.json")
    if not args.lustre_tree and not getattr(args, "image_lustre", False):
        die("--lustre-tree is required, or --image-lustre to run the image's")
    if getattr(args, "full", False) and getattr(args, "review", False):
        die("--full and --review are two suite lists; give one")
    if getattr(args, "full", False) or getattr(args, "review", False):
        try:
            args.suites = with_full(
                args.suites or [],
                bool(args.zfs),
                review=bool(getattr(args, "review", False)),
            )
        except suite_plan.PlanError as e:
            die(str(e))
    cfg = config_from_args(args)
    try:
        planner = QueuePlanner(args, cfg)
        jobs = planner.plan()
    except suite_plan.PlanError as e:
        die(str(e))
    headers, dial = planner.headers, planner.dial
    if not jobs and not headers.exclusions:
        die("the selections leave no subtest to run")
    verbose = bool(getattr(args, "verbose", False))
    if verbose:
        cfg["verbose_exclusions"] = True
    headers.report(verbose=verbose)
    check_plan(cfg, jobs)
    planner.print_notes(verbose)
    needed = planner.must_run.record if planner.must_run else None
    check_must_run(needed, headers.exclusions)
    cost = plan_cost(jobs, cfg, dial.rows if dial else None, needed)
    projection = project_queue(planner.planning, jobs)
    shares, found = (
        queue_hosts.plan(args.host, cfg, jobs, planner.planning)
        if getattr(args, "host", None)
        else (None, {})
    )
    planner.planning.forks.close()
    table = getattr(args, "dial_table", None)
    if dial and table:
        dial.record["table"] = str(write_dial_table(dial.rows, Path(table)))
    plan = QueuePlan(
        cfg=cfg,
        jobs=jobs,
        exclusions=headers.exclusions,
        dial=dial,
        needed=needed,
        cost=cost,
        projection=projection,
        fork_note=planner.fork_note,
        stray=planner.stray,
        shares=shares,
    )
    if args.dry_run:
        return report_dry_run(plan, use_json)
    return start_queue(args, plan, found)


# What --resume may change of a queue of this host.
_RESUME_CHANGES = (
    ("--max-vms", "max_vms"),
    ("--max-clusters", "max_clusters"),
    ("--resource-target", "resource_target"),
    ("--disk-floor", "disk_floor"),
    ("--weight", "weight"),
    ("--hang-minutes", "hang_minutes"),
    ("--no-fork", "no_fork"),
    ("--require", "require"),
    ("--placed-skips-fail", "placed_skips_fail"),
    ("--snapshots", "snapshots"),
    ("--full-results", "full_results"),
    ("--timewarp", "timewarp"),
    ("--timewarp-budget", "timewarp_budget"),
    ("--timewarp-vcpus", "timewarp_vcpus"),
)


def write_exclusions(qdir: Path, rows: list[dict[str, Any]]) -> None:
    if rows:
        (qdir / "pre-run-results.json").write_text(
            json.dumps(rows, indent=2) + "\n"
        )


def machines_in_the_way(q: Queue) -> list[str]:
    """The names the queue would give its machines that are taken."""
    used = {job_shape(j) for j in q.jobs()}
    taken = []
    for kind in suite_shape.KINDS:
        kinds = [x for x in used if q.kind_of(x) == kind]
        for i in range(1, q.max_of(kind) + 1 if kinds else 1):
            name = q.machine_name(kind, i)
            if any(q.ops.exists(name, x) for x in kinds):
                taken.append(name)
    return taken


def _run(q: Queue, held: Any) -> int:
    try:
        with stoppable():
            return _run_held(q)
    finally:
        held.close()


def publish(
    files: queue_base.RunnerFiles, saved: bool, summary: dict[str, Any]
) -> bool:
    """Write summary.json, by which another host knows that the queue has
    ended.  Not unless its state is *saved*: what that host copies back
    must have the end too.  False, and it says so, when the disk has no
    room for both, which leaves the queue to --resume."""
    if saved and files.write(SUMMARY, json.dumps(summary, indent=1)):
        return True
    print(
        f"error: no room in {files.directory} for how the queue ended.  "
        "Free some, and write it with: ltvm suite queue --resume "
        f"{files.directory}",
        file=sys.stderr,
    )
    return False


def _run_held(q: Queue) -> int:
    # It is there only when the queue has ended.
    (q.qdir / suite_results.FILE).unlink(missing_ok=True)
    q.disk = DiskWatch.for_queue(q)
    q.disk.start()
    q.watch = QueueWatch.for_queue(q)
    if q.watch is not None:
        q.watch.start()
        # Other queues on the host share it with this one from now.
        q.registration = queue_share.register(
            q.ops.owner,
            q.qdir,
            float(q.cfg.get("weight") or 1.0),
            q.cfg.get("target_minutes"),
        )
    try:
        if q.jobs():
            q.run()
    except KeyboardInterrupt as e:
        if isinstance(e, _Stopped):
            q.log(f"stopped by {e}")
        if q.watch is not None:
            q.watch.stop()
        q.disk.stop()
        q.stop()
        live = [r for r in q.state["vms"] if r["destroyed"] is None]
        vms = [
            r["name"]
            for r in live
            if q.kind_of(str(r.get("shape") or "single")) != "cluster"
        ]
        clusters = [r["name"] for r in live if r["name"] not in vms]
        children = [str(r["child"]["pid"]) for r in live if r.get("child")]
        give_up = []
        if children:
            give_up.append(f"kill -- -{' -'.join(children)}")
        if vms:
            give_up.append(f"ltvm destroy {' '.join(vms)}")
        if clusters:
            give_up.append(f"ltvm cluster destroy {' '.join(clusters)}")
        msg = (
            "stopped.  Runs in the guests go on, and ltvm children "
            "making or removing machines; --resume stops those.  "
            f"Continue with: ltvm suite queue --resume {q.qdir}"
            + (f"\n  or give up: {'; '.join(give_up)}" if give_up else "")
        )
        print(f"\n{msg}", file=sys.stderr)
        try:
            with open(q.qdir / LOG, "a") as f:
                f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
        except OSError:
            pass
        return EXIT_ERROR
    finally:
        if q.registration is not None:
            q.registration.close()
        if q.watch is not None:
            q.watch.stop()
        q.disk.stop()
        q.forks.close()
        fork_idle.schedule(q.forks.cache)
    with q.lock:
        q.state["finished"] = queue_base.now()
        saved = q.save()
    summary = summarize(q.qdir, q.state)
    published = publish(q.files, saved, summary)
    if published:
        suite_results.write(q.qdir)
    if q.use_json:
        print(json.dumps(summary, indent=2))
    else:
        print_summary(summary)
    return queue_exit(summary) if published else EXIT_ERROR
