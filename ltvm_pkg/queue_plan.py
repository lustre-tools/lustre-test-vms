"""Planning a suite queue: which subtests each suite runs and on which
shape, what the queue's build and this host cannot do, the jobs cut from
them (QueuePlanner), and the plan as --dry-run and a new queue print it.
suite_plan has the parts that know nothing of the queue.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    disk_floor,
    ltsh_queue,
    suite_changes,
    suite_fork,
    suite_needs,
    suite_nested,
    suite_plan,
    suite_schedule,
    suite_shape,
    suite_slow,
    timewarp_nodes,
)
from .processes import die
from .queue_base import (
    _fmt,
    _named_roles,
    fills_targets,
    job_setup,
    job_shape,
    random_seed,
    scripts_tree,
    suite_label,
)
from .queue_job import Job, to_json
from .queue_ops import Ops
from .queue_summary import print_exclusions
from .queue_watch import DiskWatch
from .suite_dial import dial_from_args, dial_lines
from .suite_queue import Queue
from .suite_shape import keeps_mounted, snapshot_shape_refusal
from .vm_state import EXIT_ERROR, EXIT_OK

if TYPE_CHECKING:
    from . import queue_hosts


def mark_fresh(
    jobs: list[Job],
    headers: dict[str, dict[str, suite_needs.Needs]] | None = None,
    cfg: dict[str, Any] | None = None,
) -> None:
    """Mark the single-VM jobs SUBTEST_NEEDS moved subtests with a
    memory floor to: they run on a VM that has run no other job, since
    sanity 51f ran out of memory on ZFS after 470 other subtests on the
    same VM and passed on a fresh one."""
    config = cfg or {}
    default = config.get("shapes", {}).get(
        config.get("default_shape", "single"), {}
    )
    for j in jobs:
        needs = (headers or {}).get(j.suite, {})
        tests = j.tests or []
        fills = {
            t: needs[t].fills for t in tests if t in needs and needs[t].fills
        }
        if fills:
            j.fills = fills
        if (
            j.placed
            and j.kind == suite_shape.SINGLE
            and any(
                needs[t].vm_memory > default.get("mem", 0)
                if t in needs and "memory" in needs[t].fields
                else suite_shape.memory_floor(j.suite, t)
                for t in tests
            )
        ):
            j.fresh = True


def random_order_lines(cfg: dict[str, Any]) -> list[str]:
    """The queue's random order, for the plan."""
    ro = cfg.get("random_order")
    if not ro:
        return []
    return [
        f"random order: seed {ro['seed']}, each job's subtests shuffled "
        "within the job",
        f"  replay: {ro['replay']}",
    ]


def variant_problem(cfg: dict[str, Any], shape: dict[str, Any]) -> str | None:
    """Why the machines of *shape* cannot boot: an image variant, or a
    server's own target or kernel, that is not declared or not built."""
    from .cli.util import arch_for
    from .target_config import TargetConfig
    from .vm_state import DEFAULT_TARGET, resolve_os_artifacts

    guests = suite_shape.guests(cfg, shape)
    plain = guests["client"][:2]
    for target, kernel, variant in sorted(set(guests.values()), key=str):
        if variant == "base" and (target, kernel) == plain:
            continue
        target = target or DEFAULT_TARGET
        try:
            TargetConfig(target).variant(variant)
        except (ValueError, FileNotFoundError) as e:
            return str(e)
        try:
            resolve_os_artifacts(
                target,
                arch=arch_for(target, None),
                kernel=kernel,
                variant=variant,
            )
        except FileNotFoundError:
            option = f" --variant {variant}" if variant != "base" else ""
            which = f" for {kernel}" if kernel else ""
            if kernel:
                option += f" --kernel {kernel}"
            return (
                f"{target} has no {variant} image{which}; "
                f"build it with `ltvm build image {target}{option}`"
            )
    return None


def check_variants(cfg: dict[str, Any], jobs: list[Job]) -> None:
    """Refuse, before any machine is made, a queue whose shapes cannot
    boot."""
    for name in sorted({job_shape(j) for j in jobs}):
        if problem := variant_problem(cfg, cfg["shapes"][name]):
            die(f"shape {name}: {problem}")


def own_shape(
    suite: str, shapes: dict[str, Any], cfg: dict[str, Any]
) -> str | None:
    """The shape SUITE_SHAPE gives *suite*, or None when its machines
    cannot boot: the suite then skips on the default shape, as a review
    on a host without the image should let it."""
    name = suite_shape.suite_shape(suite, shapes, cfg)
    if name is None:
        return None
    if problem := variant_problem(cfg, shapes[name]):
        print(f"note: {suite} will skip: {problem}", file=sys.stderr)
        return None
    return name


def check_rdma(cfg: dict[str, Any], jobs: list[Job]) -> None:
    """Refuse, before any machine is made, a queue with a job on an rdma
    shape this host cannot make."""
    for name in sorted({job_shape(j) for j in jobs}):
        s = cfg["shapes"][name]
        if not s.get(suite_shape.RDMA):
            continue
        guests = {g[:2] for g in suite_shape.guests(cfg, s).values()}
        for target, kernel in sorted(guests, key=str):
            if problem := rdma_shape_problem(
                {"target": target, "kernel": kernel}
            ):
                die(f"shape {name}: {problem}")


def plan_timewarp(cfg: dict[str, Any], jobs: list[Job]) -> None:
    if not cfg.get("timewarp"):
        if cfg.get("timewarp_budget") is not None:
            die("--timewarp-budget needs --timewarp")
        if cfg.get("timewarp_vcpus"):
            die("--timewarp-vcpus needs --timewarp")
        return
    if cfg.get("timewarp_vcpus") is not None and cfg["timewarp_vcpus"] < 1:
        die("--timewarp-vcpus must be at least 1")

    from .cli.util import arch_for
    from .timewarp import boot_args, check_platform
    from .vm_state import DEFAULT_TARGET

    create = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    create.add_argument("--arch")
    create.add_argument("--target")
    create.add_argument("--ost-pi")
    create.add_argument("--share-disks", action="store_true")
    create.add_argument("--disks-from")
    create.add_argument("--kernel-args", default="")
    create.add_argument("--timewarp", action=argparse.BooleanOptionalAction)
    opts, _ = create.parse_known_args(cfg.get("create_opts") or [])
    eligible = []
    if opts.timewarp is not False and not (
        opts.ost_pi or opts.share_disks or opts.disks_from
    ):
        ops = Ops(cfg, Path("."))
        for name in sorted({job_shape(j) for j in jobs}):
            spec = ops.spec(name)
            if (
                spec["kind"] != suite_shape.SINGLE
                or spec.get("ost_pi")
                or suite_shape.device_args(spec)
            ):
                continue
            target = opts.target or ops.target_of(spec) or DEFAULT_TARGET
            try:
                check_platform(target, arch_for(target, opts.arch))
                boot_args(opts.kernel_args)
            except (RuntimeError, ValueError):
                continue
            eligible.append(name)
    if eligible and cfg.get("wait_census"):
        die("--wait-census cannot be used on jobs running with --timewarp")
    cfg["timewarp_shapes"] = eligible


def plan_timewarp_only(cfg: dict[str, Any], jobs: list[Job]) -> None:
    """plan_timewarp() for a command whose jobs are all alike, which so has
    nothing else to run in ordinary time."""
    plan_timewarp(cfg, jobs)
    if not cfg.get("timewarp") or cfg["timewarp_shapes"]:
        return
    if Ops(cfg, Path(".")).is_cluster(job_shape(jobs[0])):
        die(timewarp_nodes.refusal("a cluster"))
    die(
        "--timewarp cannot run on these machines: it takes an unshared "
        "single VM without --ost-pi or --no-timewarp, of a target and an "
        "architecture that docs/TIMEWARP.md names"
    )


def _own_staging(cfg: dict[str, Any], spec: dict[str, Any]) -> Path | str:
    """The staged build a machine like *spec* gets, or why there is none."""
    from .lustre_build import staging_path

    if cfg.get("interop") or cfg.get("image_lustre"):
        return "the queue does not deploy one build of its own"
    try:
        target, variant, arts = suite_fork.artifacts(cfg, spec)
        return staging_path(
            Path(cfg["lustre_tree"]),
            target,
            arch=arts.arch,
            kernel=arts.kernel.parent.name,
            variant=variant,
        )
    except (OSError, RuntimeError, ValueError) as e:
        return str(e)


def ssk_shape_problem(cfg: dict[str, Any], spec: dict[str, Any]) -> str | None:
    """Why this queue cannot run shared keys on a machine like *spec*.
    Lustre's configure turns GSS and SSK on by itself when it finds their
    libraries, which every build container has, so a build still to be
    made counts as having them."""
    staging = _own_staging(cfg, spec)
    if isinstance(staging, str):
        return staging
    if staging.is_dir() and not (staging / "usr/sbin/lgss_sk").exists():
        return "the Lustre build has no shared key support (lgss_sk)"
    return None


def zfs_shape_problem(cfg: dict[str, Any], spec: dict[str, Any]) -> str | None:
    """Why this queue cannot give a machine like *spec* ZFS targets.  The
    build must have ZFS already, or a deploy would rebuild it mid-queue."""
    from .lustre_build import read_staging_meta

    staging = _own_staging(cfg, spec)
    if isinstance(staging, str):
        return staging
    meta = read_staging_meta(staging)
    if not isinstance(meta, dict) or not meta.get("zfs_version"):
        return "the Lustre build has no ZFS (ltvm build lustre --zfs)"
    return None


def rdma_shape_problem(cfg: dict[str, Any]) -> str | None:
    """Why this queue cannot give a machine a shmrdma device."""
    from . import shmrdma, shmrdma_req
    from .vm_state import DEFAULT_TARGET

    if cfg.get("interop"):
        return "an interop queue runs on tcp"
    target = shmrdma_req.resolve_target(
        cfg.get("target") or DEFAULT_TARGET, cfg.get("kernel")
    )
    if target.problem:
        return target.problem.splitlines()[0]
    why = shmrdma_req.refusal(
        {shmrdma_req.SHMRDMA, shmrdma_req.OWN_DAEMON}, target
    )
    if why:
        return " ".join(why.split())
    # qemu_run refuses a socket another user could replace.
    uid = os.geteuid()
    return shmrdma.replaceable(
        str(shmrdma.run_dir(uid, create=False)), {0, uid}
    )


def _legacy_subtest_shape(
    suite: str,
    test: str,
    name: str,
    cfg: dict[str, Any],
    needs: suite_needs.Needs | None,
) -> str | None:
    shapes = cfg["shapes"]
    if shapes[name].get("ost_pi"):
        return None
    if (
        not (cfg.get("zfs") or cfg.get("interop"))
        and test in suite_shape.PI_SUBTESTS.get(suite, ())
        and (needs is None or "devices" not in needs.fields)
    ):
        if suite_shape.PI not in shapes:
            shapes[suite_shape.PI] = suite_shape.parse(
                suite_shape.PRESETS[suite_shape.PI], cfg
            )
        if not shapes[suite_shape.PI].get("ost_pi"):
            raise suite_plan.PlanError("the automatic pi shape requires ost_pi")
        if shapes[name].get(suite_shape.RDMA):
            return suite_shape.register_shape(
                shapes,
                f"{suite_shape.PI}-{suite_shape.RDMA}",
                {**shapes[suite_shape.PI], suite_shape.RDMA: 1},
            )
        return suite_shape.PI
    mdts = 0
    if needs is None or "mdtcount" not in needs.fields:
        from .suite_mdts import mdt_needs

        tree = scripts_tree(cfg)
        mdts = mdt_needs(Path(tree), suite).get(test, 0) if tree else 0
    items = (
        suite_needs.legacy_items(suite, test, needs)
        if needs
        else suite_shape.parse_need(
            suite_shape.SUBTEST_NEEDS.get(suite, {}).get(test, "")
        )
    )
    if any(k == suite_shape.ZFS for k, _, _ in items) and (
        cfg.get("zfs") or cfg.get("zfs_problem")
    ):
        items = [i for i in items if i[0] != suite_shape.ZFS]
    if any(k == suite_shape.RDMA for k, _, _ in items) and cfg.get(
        "rdma_problem"
    ):
        return None
    if cfg.get("ssk_problem"):
        items = [i for i in items if i != suite_needs.SSK_ITEM]
    return suite_shape.subtest_shape(
        suite, test, name, shapes, items=items, mdts=mdts
    )


def subtest_shape(
    spec: suite_plan.SuiteSpec,
    test: str,
    cfg: dict[str, Any],
    *,
    needs: suite_needs.Needs | None = None,
    original_shape: str | None = None,
) -> str | None:
    shapes = cfg["shapes"]
    name = spec.shape or suite_shape.SINGLE
    if needs is None or not needs.fields:
        return _legacy_subtest_shape(spec.suite, test, name, cfg, None)
    fstype = next(
        (
            v.partition("=")[2]
            for v in reversed(spec.env)
            if v.startswith("FSTYPE=")
        ),
        "zfs" if cfg.get("zfs") else "ldiskfs",
    )
    # Let the framework report the skip when no machine of this queue
    # can have the backend a header asks for.
    if needs.wants_rdma and cfg.get("rdma_problem"):
        return None
    if (
        needs.fstype
        and fstype not in needs.fstype
        and (
            cfg.get("image_lustre")
            or ("zfs" in needs.fstype and cfg.get("zfs_problem"))
            or any(v.startswith("FSTYPE=") for v in spec.env)
        )
    ):
        return None
    if needs.ssk and cfg.get("ssk_problem"):
        return None

    base = suite_shape.fit(
        spec.suite,
        original_shape or name,
        shapes,
        suite_osts="ostcount" not in needs.fields,
        suite_mem="memory" not in needs.fields,
    )
    suite_memory = 0
    if (
        "memory" not in needs.fields
        and spec.suite in suite_shape.SUITE_MEM
        and shapes[base]["kind"] == suite_shape.SINGLE
    ):
        suite_memory = (
            suite_shape.SUITE_MEM[spec.suite] + suite_shape.kdump_mem()
        )
    legacy = _legacy_subtest_shape(spec.suite, test, base, cfg, needs)
    base = legacy or base
    if target := suite_needs.fit(
        spec.suite, base, needs, cfg, suite_memory=suite_memory
    ):
        return target
    if (
        legacy
        or base != name
        or (
            needs.memory
            and shapes[base]["kind"] == suite_shape.SINGLE
            and needs.memory + 128 + suite_shape.kdump_mem()
            >= shapes[base]["mem"]
        )
    ):
        return base
    return None


def fit_shapes(
    specs: list[suite_plan.SuiteSpec], cfg: dict[str, Any]
) -> list[suite_plan.SuiteSpec]:
    """Each spec on a shape with the OSTs its suite needs
    (suite_shape.fit), any new shape added to the config's."""
    out = []
    for s in specs:
        try:
            name = suite_shape.fit(
                s.suite,
                s.shape or cfg["default_shape"],
                cfg["shapes"],
                # The memory is for the suites it runs, cut out here.
                suite_mem=s.nested != "cut",
            )
        except suite_shape.ShapeError as e:
            raise suite_plan.PlanError(str(e)) from None
        out.append(s if name == s.shape else replace(s, shape=name))
    return out


def selections_from_args(
    args: argparse.Namespace, cfg: dict[str, Any] | None = None
) -> tuple[list[suite_plan.SuiteSpec], dict[str, list[suite_plan.Selection]]]:
    """The suites to queue, each with its shape and its file selection,
    and the command line's selections by suite.

    --subtests and --except-subtests apply to suites on the command line
    and refuse a suite that is not queued or a subtest it lacks.  A
    --subtests-file covers many suites: entries for suites not queued are
    ignored, unknown subtests dropped, and with no suites given every
    suite in the file with a non-empty list is queued.  A file key may
    carry the suite's environment (`sanity-sec:SHARED_KEY=true`); an
    entry for the bare suite covers its specs that have none of their
    own.

    With --subtests-key split, each suite with an entry becomes a spec
    per shape: its `single` list on the single shape, each list of its
    `shapes` ({NAME: [...]}) on that shape, and everything else of it
    (its `cluster` and `unsure` lists, and subtests in no list) on the
    cluster shape; `whole_suite_on_cluster` runs that rest, the single
    list included, whole on the cluster.  A suite with no entry, or one
    given a shape (`SUITE@NAME`), runs on that shape or the default.
    The `shapes` lists' specs are marked placed, for the summary's
    check of their skips.

    A subtest that runs another suite becomes a spec of that suite
    (cut_nested).  A split places its subtests by the inner suite's
    entry; other files select the outer subtest, not its parts.
    """
    cfg = cfg or {}
    shapes: dict[str, Any] = cfg.get("shapes") or {
        suite_shape.SINGLE: {"kind": suite_shape.SINGLE},
        suite_shape.CLUSTER: {"kind": suite_shape.CLUSTER},
    }
    default = str(cfg.get("default_shape") or suite_shape.SINGLE)
    own_shapes = not (
        cfg.get("interop") or getattr(args, "default_shape", None)
    )
    # An interop queue has no single VMs: a split's single list runs on
    # its default cluster.
    single = default if cfg.get("interop") else suite_shape.SINGLE
    split = args.subtests_key == "split"
    planned = scripts_tree(cfg)
    tree = Path(planned) if planned else None
    from_file: dict[str, suite_plan.Selection] = {}
    splits: dict[str, suite_plan.Split] = {}
    if args.subtests_file:
        path = Path(os.path.expanduser(args.subtests_file))
        if split:
            if args.subtests_except:
                raise suite_plan.PlanError(
                    "--subtests-except does not go with --subtests-key split"
                )
            splits = suite_plan.load_split_file(path, tree)
        else:
            from_file = suite_plan.load_selection_file(
                path, args.subtests_key, args.subtests_except
            )
    elif args.subtests_key or args.subtests_except:
        raise suite_plan.PlanError(
            "--subtests-key and --subtests-except go with --subtests-file"
        )
    files = {
        suite_plan.parse_spec(k).base_tag: (suite_plan.parse_spec(k), v)
        for k, v in from_file.items()
    }
    split_by = {e.spec.base_tag: e for e in splits.values()}
    given = [suite_plan.parse_spec(x) for x in args.suites or []]
    if not given:
        if not files and not split_by:
            raise suite_plan.PlanError(
                "give the suites to run, a --subtests-file, or --resume DIR"
            )
        given = [
            spec
            for spec, v in files.values()
            if v.only or (v.only is None and args.subtests_except)
        ] + [
            e.spec
            for e in split_by.values()
            if e.single or e.cluster or e.unsure or e.whole or e.shapes
        ]

    def with_shape(
        spec: suite_plan.SuiteSpec,
        shape: str,
        extra: list[suite_plan.Selection],
        placed: bool = False,
    ) -> suite_plan.SuiteSpec:
        if shape not in shapes:
            raise suite_plan.PlanError(
                f"{spec.suite}@{shape}: no such shape (give --shape "
                f"{shape}=SPEC)"
            )
        return replace(
            spec,
            shape=shape,
            kind=str(shapes[shape]["kind"]),
            extra=list(spec.extra) + extra,
            placed=placed,
        )

    only = suite_plan.parse_limits(list(args.subtests or []))
    exclude = suite_plan.parse_limits(
        list(args.except_subtests or []), "--except-subtests"
    )

    def file_entry(spec: suite_plan.SuiteSpec) -> list[suite_plan.Selection]:
        found = files.get(spec.base_tag) or files.get(spec.suite)
        return [found[1]] if found and not spec.outer else []

    def asked(suite: str) -> list[suite_plan.Selection]:
        # Strict, apart from the file's: a typo here is refused.
        if suite not in only and suite not in exclude:
            return []
        return [suite_plan.Selection(only.get(suite), exclude.get(suite, []))]

    if tree:
        given = [
            part
            for spec in given
            for part in cut_nested(
                spec, tree, asked(spec.suite) + file_entry(spec), cfg
            )
        ]
    specs: list[suite_plan.SuiteSpec] = []
    for spec in given:
        extra = file_entry(spec)
        entry = split_by.get(spec.base_tag) or split_by.get(spec.suite)
        if spec.shape is not None or entry is None:
            shape = spec.shape
            if shape is None and own_shapes:
                shape = own_shape(spec.suite, shapes, cfg)
            specs.append(with_shape(spec, shape or default, extra))
            continue
        named = [t for names in entry.shapes.values() for t in names]
        if entry.single and not entry.whole:
            specs.append(
                with_shape(
                    spec,
                    single,
                    extra
                    + [suite_plan.Selection(entry.single, [], strict=False)],
                )
            )
        for name, names in entry.shapes.items():
            specs.append(
                with_shape(
                    spec,
                    name,
                    extra + [suite_plan.Selection(names, [], strict=False)],
                    placed=True,
                )
            )
        # The rest: the complement of every other spec's list, so no
        # subtest is dropped or run twice.
        rest = named + ([] if entry.whole else entry.single)
        specs.append(
            with_shape(
                spec,
                suite_shape.CLUSTER,
                extra
                + (
                    [suite_plan.Selection(None, rest, strict=False)]
                    if rest
                    else []
                ),
            )
        )
    queued = {x.label for x in specs}
    stray = (set(only) | set(exclude)) - queued
    if stray:
        raise suite_plan.PlanError(
            f"--subtests or --except-subtests names a suite not queued: "
            f"{', '.join(sorted(stray))}"
        )
    out: dict[str, list[suite_plan.Selection]] = {}
    for name in queued:
        if sels := asked(name):
            out[name] = sels
    return specs, out


def cut_nested(
    spec: suite_plan.SuiteSpec,
    tree: Path,
    sels: list[suite_plan.Selection],
    cfg: dict[str, Any],
) -> list[suite_plan.SuiteSpec]:
    """*spec*, less its selected subtests that run another suite, then a
    spec for each suite they run (suite_nested).  A subtest that cannot
    be cut stays, and cfg["nested_whole"] says why."""
    found = suite_nested.find(tree, spec.suite)
    if not found:
        return [spec]
    listed = suite_plan.list_subtests(tree, spec.suite)
    env, tests, _ = suite_plan.narrow(spec, listed, sels)
    cut = []
    whole = False
    for n in found:
        if n.subtest not in (tests or []):
            continue
        problem = n.problem
        if n.versioned and cfg.get("interop"):
            problem = "what it runs depends on the servers' version"
        if problem:
            whole = True
            cfg.setdefault("nested_whole", {})[f"{spec.suite} {n.subtest}"] = (
                f"runs {n.suite} whole: {problem}"
            )
        else:
            cut.append(n)

    def selects(item: str, inner: str) -> bool:
        """An inner suite's own ONLY, which the user may give the outer."""
        return item.partition("=")[0] in (
            suite_nested.only_var(inner),
            suite_nested.only_var(inner, lower=True),
        )

    def without(items: list[str]) -> list[str]:
        return [e for e in items if not any(selects(e, n.suite) for n in cut)]

    out = [
        replace(
            spec,
            env=without(spec.env),
            extra=(
                [suite_plan.Selection(None, [n.subtest for n in cut])]
                if cut
                else []
            ),
            nested="whole" if whole else "cut",
        )
    ]
    for n in cut:
        given = [e for e in env if selects(e, n.suite)]
        extra = []
        if n.words is not None and not given:
            inner = suite_plan.list_subtests(tree, n.suite) or []
            extra = [
                suite_plan.Selection(suite_plan.framework_only(inner, n.words))
            ]
        out.append(
            replace(
                spec,
                suite=n.suite,
                env=without(env) + given,
                extra=extra,
                outer=(spec.suite, n.subtest),
            )
        )
    return out


def with_full(suites: list[str], zfs: bool, review: bool = False) -> list[str]:
    """*suites*, then each suite of Autotest's full groups (or, with
    *review*, of its per-patch review testing) for the backend that none
    of them runs plainly (one given with a shape counts; one given only
    with its own environment does not)."""
    have = {suite_plan.parse_spec(x).base_tag for x in suites}
    names = (
        suite_plan.review_suites(zfs) if review else suite_plan.full_suites(zfs)
    )
    return list(suites) + [s for s in names if s not in have]


def unclassified(
    args: argparse.Namespace,
    specs: list[suite_plan.SuiteSpec],
    tree: Path,
) -> dict[str, list[str]]:
    """With --subtests-key split: per suite, the subtests its entry
    lists nowhere.  They run on the cluster, the safe side, and the
    file wants them added."""
    if args.subtests_key != "split" or not args.subtests_file:
        return {}
    splits = suite_plan.load_split_file(
        Path(os.path.expanduser(args.subtests_file)), tree
    )
    by = {e.spec.base_tag: e for e in splits.values()}
    out: dict[str, list[str]] = {}
    for spec in specs:
        if (
            spec.shape != suite_shape.CLUSTER
            or spec.base_tag in out
            or spec.outer
        ):
            continue
        e = by.get(spec.base_tag) or by.get(spec.suite)
        tests = suite_plan.list_subtests(tree, spec.suite)
        if e is None or e.whole or tests is None:
            continue
        known = set(e.single) | set(e.cluster) | set(e.unsure)
        known |= {t for names in e.shapes.values() for t in names}
        left = [t for t in tests if t not in known]
        if left:
            out[spec.base_tag] = left
    return out


def must_run_from_args(
    args: argparse.Namespace, cfg: dict[str, Any]
) -> suite_plan.MustRun | None:
    """The subtests that run whatever --dial does: what the tree changed
    since --changed-since REV, with its commits' Test-Parameters ONLY
    words (suite_changes), and the --must-run lists."""
    rev = getattr(args, "changed_since", None)
    asked = getattr(args, "must_run", None) or []
    if not rev and not asked:
        return None
    wants: dict[str, dict[str, list[str]]] = {}
    req = suite_plan.MustRun(wants)
    if rev:
        try:
            ch = suite_changes.since(Path(cfg["lustre_tree"]), rev)
        except suite_changes.ChangeError as e:
            die(str(e))
        wants.update(ch.wants)
        req.helpers, req.notes = ch.helpers, ch.notes
        req.since = {"rev": rev, "base": ch.base, "head": ch.head}
    try:
        for suite, words in suite_plan.parse_limits(
            asked, "--must-run"
        ).items():
            for w in words:
                got = wants.setdefault(suite, {}).setdefault(
                    suite_plan.subtest_name(w), []
                )
                if suite_plan.ASKED not in got:
                    got.append(suite_plan.ASKED)
    except suite_plan.PlanError as e:
        die(str(e))
    return req


# Mandatory subtests the plan lists one by one before "...".
MUST_RUN_SHOWN = 40


def must_run_lines(rec: dict[str, Any]) -> list[str]:
    """The mandatory subtests and why, what of them is not in the plan,
    and the changed helpers whose callers were not made mandatory."""
    out: list[str] = []
    since = rec.get("since") or {}
    found = rec.get("subtests") or []
    head = f"mandatory: {len(found)} subtests run whatever --dial does"
    if since:
        head += f" (changes since {since['rev']}, {since['base'][:10]})"
    out.append(head)
    for f in found[:MUST_RUN_SHOWN]:
        out.append(f"  {f['suite']} {f['subtest']}: {'; '.join(f['reasons'])}")
    if len(found) > MUST_RUN_SHOWN:
        out.append(f"  ... {len(found) - MUST_RUN_SHOWN} more")
    for m in rec.get("not_planned") or []:
        out.append(
            f"  not in this plan, {m['why']}: {m['suite']} {m['name']} "
            f"({'; '.join(m['reasons'])})"
        )
    helpers = rec.get("helpers") or []
    if helpers:
        out.append(
            "changed code that is no subtest; its callers are not made "
            "mandatory:"
        )
    for h in helpers:
        users = h.get("users") or []
        shown = " ".join(users[: suite_changes.USERS_SHOWN])
        if len(users) > suite_changes.USERS_SHOWN:
            shown += " ..."
        what = h["name"] or "the script"
        out.append(
            f"  {h['file']} {what}: {h['change']}"
            + (f", used by {len(users)} subtests: {shown}" if users else "")
        )
    for n in rec.get("notes") or []:
        out.append(f"  note: {n}")
    return out


# What a machine takes to be ready for its first job, create and deploy,
# on a busy host; and the shortest job --target-minutes cuts.
MIN_CHUNK_SECONDS = 300.0


def plan_cost(
    jobs: list[Job],
    cfg: dict[str, Any],
    dial_rows: list[dict[str, Any]] | None = None,
    must_run: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The plan's estimated cost in GB-hours of guest RAM (each job's
    estimate times its shape's memory over all nodes), split into the
    subtests the dial ranked and kept, the mandatory ones, the ones
    that always run (no catch data, whole suites; all the rest without
    a dial), and each job's fixed setup (its "setup": MOUNT_JOB_SECONDS
    for a plan made before jobs carried it); in all and per shape."""
    shapes = cfg.get("shapes") or {}
    need = {
        (x["suite"], x["subtest"]) for x in (must_run or {}).get("subtests", [])
    }
    per: dict[str, dict[str, Any]] = {}
    mandatory = 0.0
    for j in jobs:
        over = job_setup(j)
        shape = job_shape(j)
        spec = shapes.get(shape) or suite_shape.single_default(cfg)
        gb = suite_shape.size(spec)[2] / 1024
        p = per.setdefault(
            shape, {"jobs": 0, "subtests": 0.0, "fixed": 0.0, "total": 0.0}
        )
        p["jobs"] += 1
        p["subtests"] += max(0.0, j.est - over) * gb / 3600
        p["fixed"] += min(over, j.est) * gb / 3600
        p["total"] += j.est * gb / 3600
        mandatory += math.fsum(
            w * gb / 3600
            for t, w in (j.weights or {}).items()
            if (suite_label(j), t) in need
            or tuple((j.outer or {}).values()) in need
        )
    subtests = math.fsum(p["subtests"] for p in per.values())
    ranked = (
        math.fsum(
            r["cost_gb_h"] or 0.0
            for r in dial_rows
            if r["decision"] in (suite_plan.KEPT, suite_plan.ROTATED_IN)
        )
        if dial_rows is not None
        else None
    )
    return {
        "unit": "GB-hours of guest RAM",
        "jobs": len(jobs),
        "total": round(math.fsum(p["total"] for p in per.values()), 3),
        "ranked": round(ranked, 3) if ranked is not None else None,
        "mandatory": round(mandatory, 3),
        "always": round(max(0.0, subtests - mandatory - (ranked or 0.0)), 3),
        "fixed": round(math.fsum(p["fixed"] for p in per.values()), 3),
        "shapes": {
            k: {
                x: round(v, 3) if isinstance(v, float) else v
                for x, v in p.items()
            }
            for k, p in per.items()
        },
    }


def cost_lines(c: dict[str, Any]) -> list[str]:
    """The plan's cost in a line or two."""
    parts = []
    if c["ranked"] is not None:
        parts.append(f"{c['ranked']:.1f} ranked and kept by the dial")
    if c["mandatory"]:
        parts.append(f"{c['mandatory']:.1f} mandatory")
    parts.append(
        f"{c['always']:.1f} "
        + ("always run" if c["ranked"] is not None else "subtests")
    )
    parts.append(f"{c['fixed']:.1f} fixed setup ({c['jobs']} jobs)")
    return [
        f"cost by ltvm's estimate: {c['total']:.1f} GB-hours of guest RAM: "
        + ", ".join(parts)
    ]


def plan_forks(
    jobs: list[Job],
    cfg: dict[str, Any],
    *,
    check: Callable[[], str | None] | None = None,
) -> str | None:
    pending = [job for job in jobs if job.state in ("pending", "assigned")]
    for job in pending:
        for key in ("fork_group", "fork_base", "fork_reason", "fork_fallback"):
            vars(job).pop(key, None)
    if not cfg.get("fork") or not pending:
        return None
    if host := (check or suite_fork.host_problem)():
        return f"Skipping mounted templates for this queue because {host}."

    specs = cfg.get("shapes") or {}
    ordinary = []
    forked = []
    for job in pending:
        shape = job_shape(job)
        spec = specs.get(shape) or suite_shape.single_default(cfg)
        # A template is saved with each target on its primary, and a fork
        # runs one job.
        reason = snapshot_shape_refusal(cfg, {**spec, "failover": ""}) or (
            "reformats targets"
            if fills_targets(job)
            else suite_fork.job_problem(cfg, spec, job)
        )
        if reason:
            job.fork_reason = reason
            ordinary.append(reason)
        else:
            job.fork_group = suite_fork.group(spec, job)
            forked.append((job, suite_fork.base_group(cfg, spec)))
    suite_fork.use_bases(forked)
    if ordinary:
        reasons = ", ".join(sorted(set(ordinary)))
        return (
            f"Skipping mounted templates for {len(ordinary)} of {len(pending)} "
            f"jobs ({reasons})."
        )
    return None


def print_plan(
    jobs: list[Job],
    cfg: dict[str, Any],
    dial: dict[str, Any] | None = None,
    must_run: dict[str, Any] | None = None,
    cost: dict[str, Any] | None = None,
    projection: dict[str, Any] | None = None,
) -> None:
    print_exclusions(
        cfg.get("header_exclusions", []),
        {suite_label(j) for j in jobs},
        verbose=bool(cfg.get("verbose_exclusions")),
    )
    ops = Ops(cfg, Path("."))
    show_start = any(job.fork_group for job in jobs)
    for j in suite_plan.deal_order(jobs):
        tests = j.tests
        span = (
            f"{len(tests)} subtests {tests[0]}..{tests[-1]}"
            if tests
            else "whole suite"
        )
        src = " ".join(f"{k}={v}" for k, v in sorted(j.sources.items()))
        shape = job_shape(j)
        clock = ""
        if cfg.get("timewarp"):
            tw_vcpus = cfg.get("timewarp_vcpus")
            clock = (
                (
                    f"  [timewarp, {tw_vcpus} vCPU]"
                    if tw_vcpus
                    else "  [timewarp]"
                )
                if ops.timewarp_for(shape)
                else "  [ordinary time]"
            )
        startup = ""
        if show_start:
            startup = "  fork when ready" if j.fork_group else "  ordinary"
        print(
            f"  {j.id:<32} est {_fmt(j.est):>7}  {span}  "
            f"{shape}  [{src}]{clock}{startup}"
        )
    shapes = cfg.get("shapes") or {}
    by: dict[str, list[Job]] = {}
    for j in jobs:
        by.setdefault(job_shape(j), []).append(j)
    for shape, js in by.items():
        spec = shapes.get(shape) or suite_shape.single_default(cfg)
        total = sum(j.est for j in js)
        gbh = ((cost or {}).get("shapes") or {}).get(shape)
        print(
            f"{shape} ({suite_shape.describe(spec)}): {len(js)} jobs, "
            f"{_fmt(total)} by estimate"
            + (f", {gbh['total']:.1f} GB-hours" if gbh else "")
        )
    if projection is not None:
        print(
            f"resource target {cfg['resource_target']:g}%: "
            f"{projection['mem_mb']} MiB, {projection['cpu']:.1f} host CPUs"
            f"; expected finish {_fmt(projection['finish_s'])}"
        )
        if not projection["mem_mb"]:
            print(
                "  no memory room sampled; the estimate assumes serial admission"
            )
        if projection.get("disk"):
            print(
                "  disk room: "
                + ", ".join(
                    f"{path} {disk_floor.fmt(size)}"
                    for path, size in projection["disk"].items()
                )
            )
        chunks = cfg.get("chunk_by_kind") or {}
        if chunks:
            print(
                "slice lengths: "
                + ", ".join(f"{k} {v:g}m" for k, v in chunks.items())
            )
        timeline = projection["timeline"]
        step = max(1, math.ceil(projection["finish_s"] / 600)) * 60
        i = 0
        for at in (
            range(0, max(1, projection["finish_s"]), step) if timeline else ()
        ):
            while i + 1 < len(timeline) and timeline[i + 1]["at_s"] <= at:
                i += 1
            print(
                f"  +{_fmt(at):>7}  "
                + ", ".join(
                    f"{shape} {n}" for shape, n in timeline[i]["shapes"].items()
                )
            )
    for line in interop_lines(cfg) + image_lustre_lines(cfg):
        print(line)
    for line in random_order_lines(cfg):
        print(line)
    for line in snapshot_lines(cfg, sorted(by)):
        print(line)
    for line in must_run_lines(must_run) if must_run else []:
        print(line)
    for line in dial_lines(dial) if dial else []:
        print(line)
    for line in cost_lines(cost) if cost else []:
        print(line)


def image_lustre_lines(cfg: dict[str, Any]) -> list[str]:
    """Which Lustre an --image-lustre queue runs, for the plan."""
    img = cfg.get("image_lustre")
    if not img:
        return []
    return [
        f"lustre: {img['version']}, the image's ({img['target']} "
        f"{img['kernel']}); no tree is deployed"
    ]


def snapshot_lines(cfg: dict[str, Any], shapes: list[str]) -> list[str]:
    """With --snapshots, which shapes start their jobs from a memory
    snapshot and which clean up and format, for the plan."""
    if not cfg.get("snapshots"):
        return []
    specs = cfg.get("shapes") or {}
    on: list[str] = []
    off: list[str] = []
    for name in shapes:
        spec = specs.get(name) or suite_shape.single_default(cfg)
        why = snapshot_shape_refusal(cfg, spec)
        if why:
            off.append(f"{name} ({why})")
        else:
            on.append(name)
    out = []
    if on:
        out.append(
            f"snapshots: {', '.join(on)} mount once per machine, save it, "
            "and restore it before each later job"
        )
    if off:
        out.append(
            f"snapshots: not for {', '.join(off)}; these clean up and "
            "format as without --snapshots"
        )
    return out


def interop_lines(cfg: dict[str, Any]) -> list[str]:
    """What an interop queue runs where, for the plan and summary."""
    io = cfg.get("interop")
    if not io:
        return []
    client = cfg.get("target") or "create's target"
    out = []
    for role, what in (
        ("server", "servers"),
        ("mds", "MDS"),
        ("oss", "OSS"),
        ("mgs", "MGS"),
    ):
        if f"{role}_version" in io:
            on = suite_shape.own_build(io, role).get("target") or client
            tree = suite_shape.role_tree(io, role, cfg["lustre_tree"])
            out.append(
                f"{what} {io[f'{role}_version'] or '?'} from {tree} on {on}"
            )
    out.append(
        f"clients {io.get('client_version') or '?'} from "
        f"{cfg['lustre_tree']} on {client}, running the suites"
    )
    return [
        ("interop: " if i == 0 else "         ") + line
        for i, line in enumerate(out)
    ]


def project_queue(q: Queue, jobs: list[Job]) -> dict[str, Any]:
    capacity = q.scheduler.capacity
    assert capacity is not None
    result = suite_schedule.project(
        [q.scheduler.scheduled_job(j) for j in jobs],
        capacity,
        capacity.packing.stagger
        if capacity.packing and capacity.packing.pooled
        else 0,
    )
    return {
        **result,
        "mem_mb": capacity.mem,
        "cpu": capacity.cpu,
        "disk": capacity.disk,
    }


def cut_for_resources(
    cut: Callable[[dict[str, float]], list[Job]],
    jobs: list[Job],
    q: Queue,
) -> list[Job]:
    """Try coarser and finer legal cuts, using one host snapshot for all."""
    cfg = q.cfg
    if cfg.get("explicit_chunk") or not jobs:
        return jobs
    projection = project_queue(q, jobs)
    capacity = q.scheduler.capacity
    assert capacity is not None
    work = [q.scheduler.scheduled_job(j) for j in jobs]
    dimensions = [
        sum(j.demand.mem * j.entry.est for j in work) / max(1, capacity.mem),
        sum(j.demand.cpu * j.entry.est for j in work) / max(1, capacity.cpu),
    ]
    dimensions.extend(
        sum(j.demand.disk_mean(path) * j.entry.est for j in work) / max(1, room)
        for path, room in capacity.disk.items()
        if room > 0
    )
    dimensions.extend(
        sum(j.entry.est for j in work if j.demand.kind == kind) / cap
        for kind, cap in capacity.caps.items()
        if cap > 0
    )
    lower = max(dimensions)
    whole = float(cfg["chunk_minutes"]) * 60
    target = float(cfg.get("target_minutes") or 0) * 60
    base = min(whole, max(MIN_CHUNK_SECONDS, (target or lower) / 2))
    proposals: list[dict[str, float]] = [{}]
    for single, cluster in (
        (base, base * 2 / 3),
        (base * 2 / 3, base / 2),
        (base / 2, base / 3),
    ):
        proposals.append(
            {
                suite_shape.SINGLE: max(MIN_CHUNK_SECONDS, single),
                suite_shape.CLUSTER: max(MIN_CHUNK_SECONDS, cluster),
            }
        )
    if not target:
        half = max(MIN_CHUNK_SECONDS, whole / 2)
        long_kinds = {j.demand.kind for j in work if j.entry.est > half}
        proposals.extend({kind: half} for kind in sorted(long_kinds))

    def cut_risk(candidate: list[Job], finish: float) -> float:
        longest = max(
            (
                float(j.est)
                for j in candidate
                if len(suite_plan.groups(j.tests or [])) > 1
            ),
            default=0.0,
        )
        return max(0.0, longest - 2 * finish / 3)

    finish = projection["finish_s"]
    trials = [(finish, cut_risk(jobs, finish), len(jobs), 0)]
    for i, limits in enumerate(proposals[1:], 1):
        candidate = cut(limits)
        finish = project_queue(q, candidate)["finish_s"]
        trials.append((finish, cut_risk(candidate, finish), len(candidate), i))
    best = min(
        trials, key=(lambda trial: (trial[0], trial[3])) if target else None
    )
    _, _, _, i = next((trial for trial in trials if trial[0] <= target), best)
    limits = proposals[i]
    if limits:
        cfg["chunk_by_kind"] = {k: round(v / 60, 1) for k, v in limits.items()}
    return cut(limits)


class QueuePlanner:
    """Cuts the jobs of a new queue.  They are cut more than once, as what
    they would run on becomes known; this holds what each cut asks about
    a suite, a subtest or a shape, and what the last one left out.

    Raises suite_plan.PlanError for what cannot be planned."""

    def __init__(self, args: argparse.Namespace, cfg: dict[str, Any]) -> None:
        self.args = args
        self.cfg = cfg
        self.tree = tree = Path(str(scripts_tree(cfg)))
        self.headers = headers = ltsh_queue.QueueHeaders(tree, cfg)
        # Subtests that will skip or are left out, for the notes.
        self.no_zfs: dict[str, None] = {}
        self.no_rdma: dict[str, None] = {}
        self.no_ssk: dict[str, None] = {}
        self.slow_out: dict[str, None] = {}
        self.stray: dict[str, list[str]] = {}
        self._slow: dict[str, list[str]] = {}
        self.specs, self.selections = selections_from_args(args, cfg)
        headers.load(self.specs)
        if not cfg.get("zfs"):
            cfg["zfs_problem"] = zfs_shape_problem(
                cfg, cfg["shapes"][suite_shape.SINGLE]
            )
        self.fitted = fitted = fit_shapes(self.specs, cfg)
        headers.original = {
            fit.tag: spec.shape or cfg["default_shape"]
            for spec, fit in zip(self.specs, fitted, strict=True)
        }
        for spec in fitted[:]:
            if (
                spec.suite in headers.problems
                and suite_plan.list_subtests(tree, spec.suite) is None
            ):
                headers.exclude(
                    spec,
                    "(suite)",
                    "\n".join(headers.problems[spec.suite]),
                    "FAIL",
                )
                fitted.remove(spec)
        self.dial = dial_from_args(args, cfg)
        self.must_run = must_run_from_args(args, cfg)

        self.store = suite_plan.TimingStore()
        # Never run: it says which machines the jobs get, and what room
        # the host has for them.
        self.planning = Queue(
            Path("."),
            {"config": cfg, "jobs": [], "vms": []},
            Ops(cfg, Path(".")),
        )
        self.rates = self.store.timewarp_rates()
        self.fork_note: str | None = None
        self.fork_problem = (
            suite_fork.host_problem() if cfg.get("fork") else None
        )

    def omit(self, spec: suite_plan.SuiteSpec, test: str) -> bool:
        cfg, headers = self.cfg, self.headers
        needs = headers.needs(spec.suite, test)
        if suite_needs.wants_rdma(spec.suite, test, needs):
            if "rdma_problem" not in cfg:
                cfg["rdma_problem"] = rdma_shape_problem(cfg)
            if cfg["rdma_problem"]:
                self.no_rdma.setdefault(f"{spec.label} {test}")
        if suite_needs.wants_ssk(spec.suite, test, needs):
            if "ssk_problem" not in cfg:
                cfg["ssk_problem"] = ssk_shape_problem(
                    cfg, cfg["shapes"][suite_shape.SINGLE]
                )
            own = cfg["shapes"][spec.shape or suite_shape.SINGLE]
            if cfg["ssk_problem"] and not own.get("ssk"):
                self.no_ssk.setdefault(f"{spec.label} {test}")
        shape = cfg["shapes"][spec.shape or cfg["default_shape"]]
        slow = not (
            cfg.get("slow") or shape.get("slow") or "SLOW=yes" in spec.env
        ) and bool(
            needs and needs.fills and test in self.slow_subtests(spec.suite)
        )
        return headers.check(spec, test, slow=slow)

    def place_subtest(
        self, spec: suite_plan.SuiteSpec, test: str
    ) -> tuple[str, str] | None:
        cfg, headers = self.cfg, self.headers
        needs = headers.needs(spec.suite, test)
        if cfg.get("zfs_problem") and suite_needs.wants_zfs(
            spec.suite, test, needs
        ):
            self.no_zfs.setdefault(f"{spec.label} {test}")
        if needs and needs.header:
            name = headers.placed[(spec.tag, test)]
            if name == spec.shape:
                return None
        else:
            name = subtest_shape(spec, test, cfg)
        if name is None:
            return None
        shapes = cfg["shapes"]
        if self.dial is not None:
            self.dial.shape_gb[name] = suite_shape.size(shapes[name])[2] / 1024
        return name, str(shapes[name]["kind"])

    def wall_factor(self, suite: str, shape: str) -> float:
        cfg, planning = self.cfg, self.planning
        if not cfg.get("timewarp") or planning.ops.is_cluster(shape):
            return 1.0
        if "timewarp_shapes" in cfg and shape not in cfg["timewarp_shapes"]:
            return 1.0
        key = planning.timewarp_key(suite, shape, planning.planned_vcpus(shape))
        profile = key.rsplit("|", 1)[0]
        values = self.rates.get(key) or [
            v
            for other, samples in self.rates.items()
            if other.rsplit("|", 1)[0] == profile
            for v in samples
        ]
        return float(statistics.median(values)) if values else 1.0

    def known_seconds(self, suite: str) -> dict[str, float]:
        """CI's times, and a header's for a subtest CI's lack."""
        ci = {} if self.args.no_ci else suite_plan.ci_means(suite)
        slow = dict.fromkeys(
            self.slow_subtests(suite), suite_slow.DEFAULT_SECONDS
        )
        return {**slow, **self.headers.durations(suite), **ci}

    def slow_subtests(self, suite: str) -> list[str]:
        if suite not in self._slow:
            needs = self.headers.suites.get(suite, {})
            self._slow[suite] = suite_slow.slow_subtests(
                self.tree,
                suite,
                "zfs" if self.cfg["zfs"] else "ldiskfs",
                [t for t, n in needs.items() if n.slow],
            )
        return self._slow[suite]

    def left_out(self, spec: suite_plan.SuiteSpec, shape: str) -> list[str]:
        """What the framework skips there for want of SLOW=yes."""
        if self.cfg["shapes"][shape].get("slow") or "SLOW=yes" in spec.env:
            return []
        return self.slow_subtests(spec.suite)

    def cut(self, limits: dict[str, float]) -> list[Job]:
        cfg, headers = self.cfg, self.headers
        result = suite_plan.plan(
            self.fitted,
            self.tree,
            cfg["chunk_minutes"] * 60,
            chunk_by_kind=limits,
            wall_factor=self.wall_factor,
            store=self.store,
            fstype="zfs" if cfg["zfs"] else "ldiskfs",
            selections=self.selections,
            ci=self.known_seconds,
            shape_keys={
                n: suite_shape.timings_key(v, cfg)
                for n, v in cfg["shapes"].items()
            },
            dial=self.dial,
            subtest_shape=self.place_subtest,
            left_out=self.left_out,
            omit=self.omit,
            fills=headers.fills,
            must_run=self.must_run,
            keeps_mount=lambda shape: keeps_mounted(cfg, cfg["shapes"][shape]),
        )
        self.slow_out.clear()
        for j in result:
            for t in j.left_out or []:
                self.slow_out.setdefault(f"{suite_label(j)} {t}")
        mark_fresh(result, headers.suites, cfg)
        self.fork_note = plan_forks(
            result, cfg, check=lambda: self.fork_problem
        )
        return result

    def plan(self) -> list[Job]:
        """The queue's jobs."""
        cfg, headers, planning = self.cfg, self.headers, self.planning
        jobs = self.cut({})
        plan_timewarp(cfg, jobs)
        if self.rates and cfg.get("timewarp_shapes"):
            jobs = self.cut({})
        planning.state["jobs"] = jobs
        planning.disk = DiskWatch(planning, disk_floor.floor_of(cfg))
        planning.forks.plan_pending(expire=False)
        planning.scheduler.refresh_resources()
        jobs = cut_for_resources(self.cut, jobs, planning)
        headers.job_checks(jobs)
        if (seed := random_seed(cfg)) is not None:
            headers.order_jobs(seed, jobs)
        self.stray = unclassified(self.args, self.specs, self.tree)
        if self.dial:
            left_by = self.dial.record.get("left_out_by", {})
            for spec in self.fitted:
                for test in left_by.get(spec.tag, ()):
                    headers.exclude(spec, test, "left out by the dial")
        if headers.exclusions:
            cfg["header_exclusions"] = headers.exclusions
        return jobs

    def print_notes(self, verbose: bool) -> None:
        """Say on stderr which subtests will not run, or run where their
        list does not say."""
        cfg = self.cfg
        for tag, left in self.stray.items():
            print(
                f"note: {tag}: {len(left)} subtests in no list of {self.args.subtests_file}, "
                f"run on the cluster"
                + (f": {' '.join(left)}" if verbose else ""),
                file=sys.stderr,
            )
        for skipped, kind, problem in (
            (self.no_zfs, "ZFS-only", cfg.get("zfs_problem")),
            (self.no_rdma, "InfiniBand", cfg.get("rdma_problem")),
            (self.no_ssk, "shared key", cfg.get("ssk_problem")),
        ):
            if skipped:
                reason = str(problem).splitlines()[0]
                print(
                    f"note: {len(skipped)} {kind} subtests will skip, {reason}"
                    + (f": {', '.join(skipped)}" if verbose else ""),
                    file=sys.stderr,
                )
        for test, why in cfg.get("nested_whole", {}).items():
            print(f"note: {test} {why}", file=sys.stderr)
        if cfg.get("timewarp") and any(
            self.planning.ops.is_cluster(job_shape(j))
            for j in self.planning.jobs()
        ):
            print(
                "note: jobs on clusters run without --timewarp: "
                f"{timewarp_nodes.WHY}",
                file=sys.stderr,
            )
        if self.slow_out:
            print(
                f"note: {len(self.slow_out)} slow subtests are left out (--slow runs them)"
                + (f": {', '.join(self.slow_out)}" if verbose else ""),
                file=sys.stderr,
            )


def check_plan(cfg: dict[str, Any], jobs: list[Job]) -> None:
    """Refuse a job on a shape that cannot run it."""
    from . import nvme_pi

    for j in jobs:
        shape = job_shape(j)
        if cfg["shapes"][shape].get("ost_pi"):
            if problem := nvme_pi.suite_problem(j.suite):
                die(problem)
            if suite_shape.on_zfs(
                cfg, cfg["shapes"][shape]
            ) or "FSTYPE=zfs" in (j.env or []):
                die(f"shape {shape}: NVMe PI requires ldiskfs")
    if cfg.get("interop"):
        lone = sorted({job_shape(j) for j in jobs if j.kind != "cluster"})
        if lone:
            die(
                f"--server-tree runs on clusters; shape {lone[0]} is a single "
                f"VM (put its suites on a cluster shape)"
            )
        for shape in sorted({job_shape(j) for j in jobs}):
            for role in _named_roles(cfg["interop"]):
                problem = suite_shape.role_problem(cfg["shapes"][shape], role)
                if problem:
                    die(f"shape {shape} has no {role} of its own: {problem}")
    if cfg["max_clusters"] == 0 and any(
        j.kind == suite_shape.CLUSTER for j in jobs
    ):
        die("cluster jobs are planned but --max-clusters is 0")


def check_must_run(
    needed: dict[str, Any] | None, exclusions: list[dict[str, str]]
) -> None:
    """Refuse a --must-run that no job runs, unless the exclusions
    already say why."""
    for m in (needed or {}).get("not_planned", []):
        if suite_plan.ASKED in m["reasons"] and not any(
            e["suite"] == m["suite"] and e["subtest"] in {m["name"], "(suite)"}
            for e in exclusions
        ):
            die(
                f"--must-run {m['suite']}={m['name']}: {m['why']}; queue the "
                "suite, or widen its selection"
            )


@dataclass
class QueuePlan:
    """A new queue as planned: what --dry-run reports, and what it starts
    from."""

    cfg: dict[str, Any]
    jobs: list[Job]
    exclusions: list[dict[str, str]]
    dial: suite_plan.Dial | None
    # The mandatory subtests (suite_plan.MustRun.record).
    needed: dict[str, Any] | None
    cost: dict[str, Any]
    projection: dict[str, Any]
    fork_note: str | None
    # By suite, the subtests a split --subtests-file does not list.
    stray: dict[str, list[str]]
    # With --host, each host's part of the jobs.
    shares: list[queue_hosts.Share] | None

    def show(self) -> None:
        from . import queue_hosts

        print_plan(
            self.jobs,
            self.cfg,
            self.dial.record if self.dial else None,
            self.needed,
            self.cost,
            None if self.shares else self.projection,
        )
        for line in queue_hosts.share_lines(self.shares or []):
            print(line)


def report_dry_run(plan: QueuePlan, use_json: bool) -> int:
    if plan.fork_note:
        print(plan.fork_note, file=sys.stderr)
    if use_json:
        out: dict[str, Any] = {
            "config": plan.cfg,
            "jobs": plan.jobs,
            "unclassified": plan.stray,
        }
        out["plan_cost"] = plan.cost
        if plan.shares is None:
            out["schedule"] = plan.projection
        else:
            out["hosts"] = {
                s.host.name: {
                    "jobs": [j.id for j in s.jobs],
                    "estimate_s": round(s.finish),
                }
                for s in plan.shares
            }
        if plan.exclusions:
            out["excluded"] = plan.exclusions
        if plan.needed:
            out["must_run"] = plan.needed
        if plan.dial:
            out["dial"] = plan.dial.record
            out["dial_table"] = plan.dial.rows
        print(json.dumps(out, indent=2, default=to_json))
    else:
        plan.show()
    return (
        EXIT_ERROR
        if any(e["status"] == "FAIL" for e in plan.exclusions)
        else EXIT_OK
    )
