"""`ltvm suite upgrade`: move a cluster between two Lustre builds, step by
step, on the same disks, and test it after each step.

A chain is an ordered list of steps on one cluster.  Each step moves
some of the nodes to one of the two builds (--old, --new: a tree, an OS
target and a kernel), mounts the file system the disks already hold, and
tests it.  Two chains have names, after Autotest's:

    clean     every node old, then every node new, then every node old
    rolling   every node old, then the OSS, the MDS and each client moved
              to the new build in turn, then back in the opposite order

and `NODES=BUILD,...` spells any other (parse_chain).

It is a command of its own and not a kind of `suite queue` job because
the queue's jobs are independent: it reorders them, retries them, and
remakes a machine that breaks, and each of those would lose the disks a
chain is about.  It does use the queue's pieces: a shape for the
cluster, and Ops to create it, run ltvm and log what it prints.

A step goes: move the nodes (`ltvm vm reimage` when the build's target or
kernel is another one, then `cluster deploy --node`), mount (`cluster
llmount`, with --no-format after the first step), check that each node
runs its build's version, check the files earlier steps wrote and write
more (upgrade-files.sh), run the suites (`suite run --no-reformat`), and
unmount.  A step whose move or mount fails ends the chain: the later
steps are "not run", with that step as the reason.  A failed check or
suite fails its step and the chain goes on.

No step runs writeconf: Autotest's upgrade steps mount without one, and a
reimaged VM keeps its addresses, so the servers' NIDs do not change.

The directory holds upgrade.json (the report, rewritten as the chain
goes), vms/<machine>.log (what each ltvm command printed), files/ (the
records upgrade-files.sh made) and <step>/<suite>/ (what `suite collect`
makes).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import signal
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import deploy, lustre_mount, suite_shape
from .cli.util import EXIT_ERROR, EXIT_OK, split_json_error
from .lustre_build import staging_path
from .lustre_version import tree_version
from .queue_base import stop_child, write_whole
from .queue_ops import NotOurs, Ops
from .suite_run import Unreachable, _ssh
from .vm_cluster import _cluster_staging_fresh
from .vm_state import ClusterInfo, resolve_os_artifacts

STATE = "upgrade.json"
FILES_SCRIPT = Path(__file__).parent / "upgrade-files.sh"
SHAPE = "upgrade"
# Autotest's upgrade sessions: one MDT, seven OSTs, two clients.
DEFAULT_SHAPE = "cluster:mdts=1,osts=7"
# The shape settings a chain carries through its steps.
CARRIED = frozenset(
    "kind mds oss clients mdts osts vcpus mem disk mgs failover "
    "mdt_placement servers nics zfs".split()
)
OLD, NEW = "old", "new"
PASSED, FAILED, NOT_RUN = "passed", "failed", "not run"
# Autotest's longest step took 6 hours; a suite past this is hung.
SUITE_TIMEOUT = 8 * 3600
FILES_TIMEOUT = 900


class ChainError(ValueError):
    pass


class StepFailed(RuntimeError):
    """The cluster is not in the state the next step needs."""


@dataclass
class Build:
    """What a node is moved to: a Lustre tree on an OS target's kernel."""

    tree: str
    version: str
    target: str
    kernel: str
    arch: str

    @property
    def os(self) -> tuple[str, str]:
        return self.target, self.kernel

    def describe(self) -> str:
        return f"{self.version} on {self.target} {self.kernel} ({self.tree})"


@dataclass
class Step:
    name: str
    nodes: list[str]
    build: str
    status: str = NOT_RUN
    reason: str = ""
    seconds: int = 0
    versions: dict[str, str] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)
    suites: list[dict[str, Any]] = field(default_factory=list)

    def fail(self, reason: str) -> None:
        self.status = FAILED
        self.reason = f"{self.reason}; {reason}" if self.reason else reason


def node_groups(name: str, shape: dict[str, Any]) -> dict[str, list[str]]:
    """What NODES in a chain may name: all, servers, clients, mds (the
    MGS with it), oss, and client1, client2...  A failover partner goes
    with its primary."""
    groups: dict[str, list[str]] = {
        k: [] for k in ("all", "servers", "clients", "mds", "oss")
    }
    partner = {
        primary: extra
        for extra, primary in (
            p.split("=") for p in suite_shape.failover_pairs(name, shape)
        )
    }
    for primary_node in suite_shape.cluster_nodes(name, shape):
        node = primary_node.name
        nodes = [node] + ([partner[node]] if node in partner else [])
        groups["all"] += nodes
        if primary_node.roles == ["client"]:
            groups["clients"] += nodes
            groups[f"client{len(groups['clients'])}"] = nodes
            continue
        groups["servers"] += nodes
        if primary_node.is_mds or primary_node.is_mgs:
            groups["mds"] += nodes
        if primary_node.is_oss:
            groups["oss"] += nodes
    return groups


def parse_chain(text: str, groups: dict[str, list[str]]) -> list[Step]:
    """The steps of a named chain, or of `NODES=BUILD,...`: NODES a group
    of node_groups, or several joined by +, and BUILD old or new.  The
    first step places every node."""
    clients = [g for g in groups if re.fullmatch(r"client\d+", g)]
    if text == "clean":
        spelled = [
            ("clean-upgrade-init", "all", OLD),
            ("clean-upgrade", "all", NEW),
            ("clean-downgrade", "all", OLD),
        ]
    elif text == "rolling":
        if set(groups["mds"]) & set(groups["oss"]):
            raise ChainError("a rolling chain needs the MDS and OSS apart")
        order = ["oss", "mds", *clients]
        spelled = [
            ("rolling-upgrade-init", "all", OLD),
            *((f"rolling-upgrade-{g}", g, NEW) for g in order),
            *((f"rolling-downgrade-{g}", g, OLD) for g in reversed(order)),
        ]
    else:
        spelled = []
        for i, item in enumerate(text.split(","), 1):
            who, _, build = item.partition("=")
            if build not in (OLD, NEW):
                raise ChainError(
                    f"{item!r}: a chain is clean, rolling or "
                    f"NODES=old|new,... (all=old,oss=new)"
                )
            spelled.append((f"{i}-{who}-{build}", who, build))
        if spelled[0][1] != "all":
            raise ChainError("a chain's first step places all the nodes")
    steps = []
    for name, who, build in spelled:
        nodes: list[str] = []
        for g in who.split("+"):
            if g not in groups:
                raise ChainError(
                    f"no nodes {g!r}: use {', '.join(groups)}, or some of "
                    f"them joined by +"
                )
            nodes += [n for n in groups[g] if n not in nodes]
        steps.append(Step(name, nodes, build))
    return steps


def parse_shape(spec: str, zfs: bool) -> dict[str, Any]:
    shape = suite_shape.parse(spec, {"zfs": zfs})
    if shape["kind"] != suite_shape.CLUSTER:
        raise ChainError("--shape: a chain runs on a cluster")
    if zfs:
        suite_shape.set_zfs(shape)
    plain = suite_shape.parse(suite_shape.CLUSTER, {})
    other = [
        k for k, v in shape.items() if k not in CARRIED and v != plain.get(k)
    ]
    if other:
        raise ChainError(
            f"--shape: a chain does not carry {', '.join(sorted(other))} "
            f"from step to step"
        )
    return shape


def parse_suite(text: str) -> tuple[str, str]:
    """`sanity` or `sanity=0a 1 17` as the suite and its subtests."""
    suite, _, only = text.partition("=")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", suite):
        raise ChainError(f"bad suite {text!r}: want SUITE or SUITE=SUBTESTS")
    return suite, " ".join(only.replace(",", " ").split())


def same_version(want: str, have: str) -> bool:
    """/sys/fs/lustre/version against a tree's version, whose separators
    a build may change (2.17.90-1-gabc, 2.17.90_1_gabc)."""
    return re.sub(r"[-_]", ".", want) == re.sub(r"[-_]", ".", have)


class Chain:
    def __init__(
        self,
        name: str,
        steps: list[Step],
        builds: dict[str, Build],
        shape: dict[str, Any],
        suites: list[tuple[str, str]],
        out: Path,
        *,
        say: Callable[[str], None] = print,
        fork: bool = True,
    ) -> None:
        self.name = name
        self.steps = steps
        self.builds = builds
        self.shape = shape
        self.suites = suites
        self.out = out
        self.say = say
        first = builds[steps[0].build]
        self.ops = Ops(
            {
                "fork": fork,
                "target": first.target,
                "kernel": first.kernel,
                "shapes": {SHAPE: shape},
                "owner": os.environ.get("LTVM_OWNER_ID")
                or f"suite-upgrade:{out}",
            },
            out,
        )
        # The last ltvm run for each machine, for an interrupt to end.
        self.children: dict[str, dict[str, Any]] = {}
        self.ops.on_child = self._note_child
        # The build each node runs, by name.
        self.on: dict[str, str] = {}
        # The records of the files written so far, by set.
        self.records: dict[str, Path] = {}

    # -- running ltvm -------------------------------------------------

    def _note_child(self, machine: str, child: dict[str, Any] | None) -> None:
        if child:
            self.children[machine] = child

    def interrupt(self) -> None:
        """End what is running: each ltvm has a session of its own, which
        a Ctrl-C here does not reach."""
        for child in self.children.values():
            stop_child(child)

    def ltvm(
        self,
        args: list[str],
        timeout: float,
        *,
        machine: str = "",
        env: dict[str, str] | None = None,
        out: list[str] | None = None,
    ) -> str:
        """Run `ltvm ARGS`; "" or why it failed."""
        machine = machine or self.name
        log = self.out / "vms" / f"{machine}.log"
        start = log.stat().st_size if log.exists() else 0
        if self.ops._ltvm(machine, args, timeout, env, out):
            return ""
        return f"ltvm {' '.join(args[:2])}: {self._why(log, start)}"

    @staticmethod
    def _why(log: Path, start: int) -> str:
        """The error a command left in its log, and the log."""
        try:
            with open(log, "rb") as f:
                f.seek(start)
                text = f.read().decode(errors="replace")
        except OSError:
            text = ""
        text, error = split_json_error(text)
        if error:
            return f"error: {error} (see {log})"
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        errors = [ln for ln in lines if ln.lower().startswith("error:")]
        last = (errors or [ln for ln in lines if ln[0] != "("] or ["failed"])[
            -1
        ]
        return f"{last} (see {log})"

    def must(self, *args: Any, **kwargs: Any) -> None:
        if why := self.ltvm(*args, **kwargs):
            raise StepFailed(why)

    # -- the parts of a step ------------------------------------------

    def move(self, step: Step) -> None:
        """Put step.build on step.nodes."""
        build = self.builds[step.build]
        first = not self.on
        if first:
            try:
                created = self.ops.create_owned(self.name, SHAPE)
            except NotOurs as e:
                raise StepFailed(
                    f"{self.name}: cannot verify cluster ownership"
                ) from e
            if not created:
                raise StepFailed(
                    "cluster create: "
                    + self._why(self.out / "vms" / f"{self.name}.log", 0)
                )
        else:
            other_os = [
                n for n in step.nodes if self.builds[self.on[n]].os != build.os
            ]
            self.reimage(other_os, build)
        self.must(
            ["cluster", "deploy", self.name, "--lustre-tree", build.tree]
            + [a for n in step.nodes for a in ("--node", n)]
            + (suite_shape.deploy_args(self.shape) if first else [])
            + (["--zfs"] if first and self.shape["zfs"] else []),
            3600,
            env={deploy.STRIP_MODULES: "1"},
        )
        self.on.update(dict.fromkeys(step.nodes, step.build))

    def reimage(self, nodes: list[str], build: Build) -> None:
        if not nodes:
            return
        argv = ["--target", build.target, "--kernel", build.kernel]

        def one(node: str) -> str:
            # A ZFS server's pools have multihost on, and do not import
            # without a hostid, which test-framework sets as it formats.
            try:
                r = _ssh(node, "[ ! -s /etc/hostid ] || base64 /etc/hostid")
                if r.returncode:
                    return f"{node}: cannot read /etc/hostid"
                hostid = r.stdout
                why = self.ltvm(
                    ["vm", "reimage", node, *argv], 1200, machine=node
                )
                if why or not hostid:
                    return why
                r = _ssh(node, "base64 -d > /etc/hostid", stdin=hostid)
                return f"{node}: cannot set /etc/hostid" * bool(r.returncode)
            except Unreachable as e:
                return str(e)

        with ThreadPoolExecutor(max_workers=len(nodes)) as pool:
            failed = [why for why in pool.map(one, nodes) if why]
        if failed:
            raise StepFailed("; ".join(failed))

    def mount(self, *, no_format: bool) -> None:
        targets = self.shape["mdts"] * self.shape["mds"]
        targets += self.shape["osts"] * self.shape["oss"]
        # llmount works out the same limit from the guest.  It also takes
        # down what is mounted, and sweeps each node.
        limit = lustre_mount.llmount_timeout(
            targets, zfs=bool(self.shape["zfs"])
        )
        self.must(
            ["cluster", "llmount", self.name]
            + (["--no-format"] if no_format else []),
            2 * limit + 600,
        )

    def check_versions(self, step: Step) -> None:
        """Each node runs the Lustre of the build it was moved to."""
        for node, build in self.on.items():
            try:
                r = _ssh(node, "cat /sys/fs/lustre/version")
                have = r.stdout.strip() if r.returncode == 0 else ""
            except Unreachable as e:
                raise StepFailed(str(e)) from None
            step.versions[node] = have or "none"
            want = self.builds[build].version
            if not have or not same_version(want, have):
                raise StepFailed(
                    f"{node} runs Lustre {have or '(not loaded)'}, not {want}"
                )

    def files_script(
        self, node: str, action: str, name: str, record: str = ""
    ) -> tuple[bool, str, str]:
        script = "/root/ltvm-upgrade-files"
        try:
            r = _ssh(node, f"cat > {script}", stdin=FILES_SCRIPT.read_text())
            if r.returncode == 0:
                r = _ssh(
                    node,
                    f"bash {script} {action} {name}",
                    stdin=record,
                    timeout=FILES_TIMEOUT,
                )
        except Unreachable as e:
            return False, "", str(e)
        return r.returncode == 0, r.stdout, r.stderr.strip()

    def check_files(self, step: Step) -> None:
        """Every client reads back what every earlier step wrote; then
        each writes a set of its own for the later steps."""
        clients = [n.name for n in ClusterInfo.load(self.name).client_nodes()]
        files = self.out / "files"
        files.mkdir(exist_ok=True)
        differ = []
        for client in clients:
            for name, path in self.records.items():
                ok, out, err = self.files_script(
                    client, "verify", name, path.read_text()
                )
                key = f"{name} read by {client}"
                step.files[key] = PASSED if ok else FAILED
                if not ok:
                    diff = files / f"{step.name}.{client}.{name}.diff"
                    diff.write_text(f"{out}{err}\n")
                    differ.append(f"{name} on {client}")
        if differ:
            step.fail(
                f"files differ: {', '.join(differ)} "
                f"(see {files}/{step.name}.*.diff)"
            )
        for client in clients:
            name = f"{step.name}.{client}"
            ok, out, err = self.files_script(client, "create", name)
            step.files[f"{name} written"] = PASSED if ok else FAILED
            if ok:
                self.records[name] = files / name
                self.records[name].write_text(out)
            else:
                step.fail(f"could not write files on {client}: {err}")

    def run_suite(self, step: Step, suite: str, only: str) -> None:
        dest = self.out / step.name / suite
        result: list[str] = []
        why = self.ltvm(
            ["suite", "run", self.name, suite]
            + (["--only", only] if only else [])
            + ["--no-reformat", "--wait", "--json", "--require", "none"]
            + ["--timeout", str(SUITE_TIMEOUT), "--results-dir", str(dest)],
            SUITE_TIMEOUT + 1800,
            # Mixed versions must not teach the queue's planner.
            env={"LTVM_SUITE_TIMINGS": str(self.out / "timings.json")},
            out=result,
        )
        try:
            data = json.loads(result[0])
        except (IndexError, ValueError):
            data = {}
        counts = data.get("counts") or {}
        row: dict[str, Any] = {
            "suite": suite,
            "only": only,
            "status": FAILED if why else PASSED,
            "counts": counts,
            "failures": [
                {k: f.get(k) for k in ("name", "status", "error")}
                for f in data.get("failures") or []
            ],
            "unfinished": [u["name"] for u in data.get("unfinished") or []],
            "results": str(dest),
        }
        step.suites.append(row)
        if not data:
            step.fail(f"{suite}: {why or 'no result'}")
            state = "running"
        else:
            state = str((data.get("status") or {}).get("state"))
            names = [f["name"] for f in row["failures"]] + row["unfinished"]
            if why:
                step.fail(f"{suite}: {', '.join(names) or f'ended {state}'}")
            elif not counts.get("PASS"):
                row["status"] = FAILED
                step.fail(f"{suite}: no subtest passed")
        # A wait cut short leaves the suite running.
        if state == "running" or data.get("cut_short"):
            raise StepFailed(f"{suite} may still be running")

    def unmount(self) -> str:
        # A suite may have crashed a node and left it down.
        return self.ltvm(["cluster", "start", self.name], 1800) or self.ltvm(
            ["cluster", "llumount", self.name, "--timeout", "900"], 1200
        )

    # -- the chain ----------------------------------------------------

    def run_step(self, step: Step) -> None:
        first = not self.on
        step.status = PASSED
        self.move(step)
        self.say(f"  {', '.join(step.nodes)} moved")
        self.mount(no_format=not first)
        self.check_versions(step)
        self.say("  mounted: " + _versions(step))
        self.check_files(step)
        for suite, only in self.suites:
            self.run_suite(step, suite, only)
            self.say(f"  {_suite_line(step.suites[-1])}")
        if why := self.unmount():
            step.fail(why)

    def build(self) -> None:
        """Build both trees before the first VM: a tree that does not
        build would otherwise show hours into the chain."""
        for key in dict.fromkeys(s.build for s in self.steps):
            build = self.builds[key]
            if self.is_built(build):
                self.say(f"{key}: {build.describe()}, built")
                continue
            self.say(f"{key}: building {build.describe()}")
            argv = ["build", "lustre", build.target, "--kernel", build.kernel]
            argv += ["--lustre-tree", build.tree]
            argv += ["--zfs"] if self.shape["zfs"] else []
            if why := self.ltvm(argv, 7200):
                raise StepFailed(why)

    def is_built(self, build: Build) -> bool:
        """Would `cluster deploy` ship the build as it stands?"""
        with contextlib.redirect_stdout(sys.stderr):
            return _cluster_staging_fresh(
                staging_path(
                    build.tree,
                    build.target,
                    build.arch,
                    kernel=build.kernel,
                ),
                Path(build.tree),
                target=build.target,
                kernel_name=build.kernel,
                arch=build.arch,
                variant="base",
                want_zfs=bool(self.shape["zfs"]),
                zfs_version=None,
                zfs_source=None,
                configure=None,
            )

    def run(self) -> bool:
        """Run the steps; True when every one passed."""
        self.save()
        stop = ""
        try:
            self.build()
        except StepFailed as e:
            stop = str(e)
        for step in self.steps:
            if stop:
                step.reason = stop
                continue
            self.say(
                f"{step.name}: {', '.join(step.nodes)} to "
                f"{self.builds[step.build].version}"
            )
            t0 = time.monotonic()
            try:
                self.run_step(step)
            except (StepFailed, OSError) as e:
                step.fail(str(e))
                stop = f"{step.name} failed: {e}"
            step.seconds = round(time.monotonic() - t0)
            self.say(f"  {step.status}" + (step.reason and f": {step.reason}"))
            self.save()
        return self.save() and all(s.status == PASSED for s in self.steps)

    def report(self) -> dict[str, Any]:
        return {
            "cluster": self.name,
            "builds": {k: asdict(b) for k, b in self.builds.items()},
            "fstype": "zfs" if self.shape["zfs"] else "ldiskfs",
            "shape": self.shape,
            "dir": str(self.out),
            "steps": [asdict(s) for s in self.steps],
        }

    def save(self) -> bool:
        """A full disk does not end the chain: the report is printed too."""
        path = self.out / STATE
        try:
            write_whole(path, json.dumps(self.report(), indent=1) + "\n")
        except OSError as e:
            self.say(f"cannot write {path}: {e.strerror}")
            return False
        return True


def _versions(step: Step) -> str:
    return ", ".join(f"{n} {v}" for n, v in step.versions.items())


def _suite_line(row: dict[str, Any]) -> str:
    c = row["counts"]
    bad = sum(n for s, n in c.items() if s not in ("PASS", "SKIP"))
    return (
        f"{row['suite']}: {c.get('PASS', 0)} pass, {bad} fail, "
        f"{c.get('SKIP', 0)} skip"
    )


def print_report(report: dict[str, Any]) -> None:
    width = max(len(s["name"]) for s in report["steps"])
    shown = ""
    print(f"\n{report['cluster']} on {report['fstype']}, {report['dir']}")
    for s in report["steps"]:
        what = [_suite_line(row) for row in s["suites"]]
        if s["files"]:
            good = sum(v == PASSED for v in s["files"].values())
            what.insert(0, f"files {good}/{len(s['files'])}")
        took = f"{s['seconds'] // 60}m{s['seconds'] % 60:02d}s"
        print(
            f"  {s['name']:{width}}  {s['status']:7}  {took:>7}  "
            f"{'; '.join(what)}"
        )
        # The same reason for every step not run: once is enough.
        if s["reason"] and s["reason"] != shown:
            print(f"  {'':{width}}    {s['reason']}")
        shown = s["reason"]


def _build(tree: str, target: str, kernel: str | None, flag: str) -> Build:
    from .cli.util import arch_for

    path = Path(tree).expanduser().resolve()
    if not (path / "lustre").is_dir():
        raise ChainError(f"--{flag} {tree}: not a Lustre tree")
    version = tree_version(path)
    if not version:
        raise ChainError(f"--{flag} {tree}: cannot tell its version")
    arch = arch_for(target, None)
    arts = resolve_os_artifacts(target, arch=arch, kernel=kernel)
    return Build(str(path), version, target, arts.kernel.parent.name, arch)


def command(args: argparse.Namespace) -> int:
    from .qemu_run import die
    from .vm_state import DEFAULT_TARGET

    name = args.name
    try:
        shape = parse_shape(args.shape or DEFAULT_SHAPE, args.zfs)
        steps = parse_chain(args.chain, node_groups(name, shape))
        suites = [parse_suite(s) for s in args.suites or []]
        if not suites and args.chain == "rolling":
            suites = [("sanity", "")]
        old_target = args.old_target or DEFAULT_TARGET
        new_target = args.new_target or old_target
        new_kernel = args.new_kernel
        if new_kernel is None and new_target == old_target:
            new_kernel = args.old_kernel
        builds = {
            OLD: _build(args.old, old_target, args.old_kernel, OLD),
            NEW: _build(args.new, new_target, new_kernel, NEW),
        }
    except (ValueError, FileNotFoundError) as e:
        die(str(e))
    out = Path(
        os.path.abspath(
            os.path.expanduser(
                args.dir or time.strftime("ltvm-suite/upgrade-%Y%m%d-%H%M%S")
            )
        )
    )
    if (out / STATE).exists():
        die(f"{out} already holds a chain")
    use_json = bool(getattr(args, "json", False))

    def say(msg: str) -> None:
        print(msg, file=sys.stderr if use_json else sys.stdout, flush=True)

    chain = Chain(
        name,
        steps,
        builds,
        shape,
        suites,
        out,
        say=say,
        fork=not getattr(args, "no_fork", False),
    )
    if chain.ops.exists(name, SHAPE):
        die(f"{name}: the cluster, or a VM of its names, already exists")
    out.mkdir(parents=True, exist_ok=True)
    say(f"results in {out}")
    old_term = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        ok = chain.run()
    except KeyboardInterrupt:
        chain.interrupt()
        raise
    finally:
        signal.signal(signal.SIGTERM, old_term)
        if args.keep:
            say(f"kept: ltvm cluster destroy {name}")
        elif chain.ops.owned(name, SHAPE):
            if error := chain.ops.retire(name, SHAPE, out / "vms" / name):
                say(f"{name}: {error}")
                ok = False
    if use_json:
        print(json.dumps(chain.report(), indent=2))
    else:
        print_report(chain.report())
    return EXIT_OK if ok else EXIT_ERROR
