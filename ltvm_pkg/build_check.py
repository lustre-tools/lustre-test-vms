"""``ltvm build check``: compile a Lustre tree against several targets.

For the build stage of CI.  Each target builds its own copy of the
tree with ``ltvm build lustre --compile-only`` (configure and make, no
``make install``, nothing staged), in parallel, and the result is a
pass or fail per target with the first errors pulled out of its log.
No image, package or staging is produced, so nothing a later deploy or
image build reads is touched.

The CLI side (plan, run, report) is ltvm_pkg/cli/check.py; this module
holds the parts that do not need argparse.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

GIB = 1024**3
MIB = 1024**2

# What one Lustre build holds at its peak, for bounding how many run at
# once: a base for configure, make and the container, and a share per
# parallel compile (cc1 on the larger llite and ldiskfs files).
BUILD_BASE_BYTES = 1 * GIB
BUILD_PER_JOB_BYTES = 256 * MIB
# Never fewer make jobs per build than this when sharing out CPUs.
MIN_MAKE_JOBS = 2
# Default slots: one build per this many CPUs.
CPUS_PER_SLOT = 4


class BuildCheckError(Exception):
    """A problem with the request itself, before any target builds."""


@dataclass(frozen=True)
class Spec:
    """One target to compile against: TARGET[:KERNEL]."""

    target: str
    kernel: str | None = None

    @property
    def label(self) -> str:
        return f"{self.target}:{self.kernel}" if self.kernel else self.target


def dedupe(plans: list[Plan]) -> list[Plan]:
    """Drop plans naming a build an earlier one already does (``rocky9``
    and ``rocky9:<its default kernel>``): they would share a tree copy
    and a log."""
    out: list[Plan] = []
    for p in plans:
        if p.error or not any(
            (q.spec.target, q.kernel, q.arch)
            == (p.spec.target, p.kernel, p.arch)
            for q in out
        ):
            out.append(p)
    return out


def parse_specs(values: list[str]) -> list[Spec]:
    """``--targets`` values, each a comma-separated list of
    TARGET[:KERNEL], in order, without repeats."""
    out: list[Spec] = []
    for value in values:
        for word in value.split(","):
            word = word.strip()
            if not word:
                continue
            target, _, kernel = word.partition(":")
            if not target:
                raise BuildCheckError(f"no target in {word!r}")
            spec = Spec(target, kernel or None)
            if spec not in out:
                out.append(spec)
    if not out:
        raise BuildCheckError("no targets given")
    return out


@dataclass(eq=False)
class Plan:
    """A spec resolved against targets.yaml and what is on this host."""

    spec: Spec
    arch: str
    kernel: str | None = None
    build_tree: Path | None = None
    container_tag: str | None = None
    container_ok: bool = False
    kernel_ok: bool = False
    # What targets.yaml's lustre.mode builds: server and client, or
    # client only.  --enable-server or --disable-server overrides it.
    server: bool = True
    # A build tree without Module.symvers: an interrupted kernel build,
    # which `build kernel` takes as current unless forced.
    kernel_partial: bool = False
    # Set when the spec cannot be resolved at all (unknown target or
    # kernel): no --prepare can help.
    error: str | None = None

    @property
    def target(self) -> str:
        return self.spec.target

    @property
    def name(self) -> str:
        """File-safe name for the log and the tree copy."""
        parts = [self.spec.target, self.kernel or self.spec.kernel or "default"]
        return re.sub(
            r"[^A-Za-z0-9._-]", "_", "-".join(parts) + f"-{self.arch}"
        )

    def missing(self) -> list[str]:
        """What this host lacks for the build, in words."""
        out = []
        if not self.container_ok:
            out.append(f"build container {self.container_tag} is not built")
        if not self.kernel_ok and self.kernel_partial:
            out.append(
                f"kernel {self.kernel} build tree at {self.build_tree} "
                f"has no Module.symvers"
            )
        elif not self.kernel_ok:
            out.append(
                f"kernel {self.kernel} has no build tree at {self.build_tree}"
            )
        return out

    def prepare_commands(
        self, lustre_tree: Path, force_compat: bool = False
    ) -> list[list[str]]:
        """The ltvm commands that build what is missing (never an image)."""
        arch = ["--arch", self.arch]
        cmds = []
        if not self.container_ok:
            cmds.append(["build", "container", self.spec.target, *arch])
        if not self.kernel_ok and self.kernel:
            # The kernel as asked for, not the directory it resolved
            # to: `build kernel` resolves it against the Lustre tree.
            kernel = ["--kernel", self.spec.kernel] if self.spec.kernel else []
            cmds.append(
                [
                    "build",
                    "kernel",
                    self.spec.target,
                    *kernel,
                    *arch,
                    "--lustre-tree",
                    str(lustre_tree),
                    *(["--force"] if self.kernel_partial else []),
                    *(["--force-compat"] if force_compat else []),
                ]
            )
        return cmds


def container_present(tag: str) -> bool:
    try:
        r = subprocess.run(
            ["podman", "image", "exists", tag],
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    return r.returncode == 0


def _complete_sibling(plan: Plan, short: str | None) -> None:
    """For a short kernel name whose newest build is incomplete (an
    interrupted build), take the newest complete one instead."""
    from .target_config import matching_kernel_dirs

    if not short or plan.kernel == short or plan.build_tree is None:
        return
    kernels = plan.build_tree.parent.parent
    for name in matching_kernel_dirs(kernels, short):
        tree = kernels / name / "build-tree"
        if (tree / "Module.symvers").is_file():
            plan.kernel, plan.build_tree, plan.kernel_ok = name, tree, True
            return


def resolve(
    spec: Spec,
    arch: str,
    load_saved: Callable[[Any], bool] | None = None,
) -> Plan:
    """Look a spec up in targets.yaml and on disk.

    *load_saved* loads a build container saved in artifacts into this
    user's podman storage (a fetched or published one), and says
    whether it did.
    """
    from .target_config import LustreMode, TargetConfig

    plan = Plan(spec, arch)
    try:
        tc = TargetConfig(spec.target, arch=arch)
        plan.kernel = tc.resolve_kernel(spec.kernel)
        plan.build_tree = (
            tc.kernel_output_dir(kernel=plan.kernel) / "build-tree"
        )
        plan.container_tag = tc.container_tag
        plan.server = tc.lustre_mode != LustreMode.CLIENT
    except Exception as e:  # noqa: BLE001 -- any targets.yaml lookup error
        plan.error = f"{spec.label}: {e}"
        return plan
    plan.kernel_ok = (plan.build_tree / "Module.symvers").is_file()
    if not plan.kernel_ok:
        _complete_sibling(
            plan, spec.kernel or getattr(tc, "default_kernel", None)
        )
    plan.kernel_partial = not plan.kernel_ok and plan.build_tree.is_dir()
    # An upstream target takes any kernel.org version, declared or not.
    if not plan.kernel_ok and spec.kernel and not tc.is_upstream:
        declared = tc.declared_kernels()
        if not any(
            plan.kernel == d or plan.kernel.startswith(f"{d}-")
            for d in declared
        ):
            plan.error = (
                f"{spec.label}: kernel {spec.kernel} is neither built here "
                f"nor declared for {spec.target} "
                f"(declared: {', '.join(declared)})"
            )
            return plan
    plan.container_ok = container_present(plan.container_tag)
    if not plan.container_ok and load_saved is not None:
        plan.container_ok = load_saved(tc)
    return plan


# ------------------------------------------------------------------
# Tree copies
# ------------------------------------------------------------------


def _tracked_and_new(src: Path) -> list[bytes]:
    """Files git would build from: tracked, plus untracked but not
    ignored, as they are in the working tree.  Build output is ignored,
    and ltvm's own state is skipped."""
    r = subprocess.run(
        [
            "git",
            "-c",
            "safe.directory=*",
            "-C",
            str(src),
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ],
        capture_output=True,
        check=False,
    )
    if r.returncode != 0:
        raise BuildCheckError(
            f"git ls-files failed in {src}: "
            f"{r.stderr.decode(errors='replace').strip()}"
        )
    names = []
    seen = set()
    for name in r.stdout.split(b"\0"):
        # A file deleted in the working tree is still listed as cached.
        if (
            not name
            or name in seen
            or name.split(b"/")[0].startswith(b".ltvm-")
            or not os.path.lexists(src / os.fsdecode(name))
        ):
            continue
        seen.add(name)
        names.append(name)
    return names


def copy_tree(src: Path, dst: Path, version: str | None = None) -> str:
    """Copy a Lustre tree's sources to *dst* for one target's build.

    A git checkout copies what ``git ls-files`` lists, so uncommitted
    edits come along and no earlier build's output does, and the
    version git describes is written to LUSTRE-VERSION-FILE (the copy
    has no .git to describe).  Any other tree is copied whole, less
    ltvm's state; the build runs with --force, which distcleans one
    that was built in place.  *version*, when given, is the one written
    (so every target's copy has the version the run reported).  Returns
    "git" or "plain".
    """
    dst.mkdir(parents=True)
    try:
        return _copy_into(src, dst, version)
    except BaseException:
        shutil.rmtree(dst, ignore_errors=True)
        raise


def _copy_into(src: Path, dst: Path, version: str | None) -> str:
    from .lustre_version import VERSION_FILE, git_version, read_version_file

    if not (src / ".git").exists():
        shutil.copytree(
            src,
            dst,
            symlinks=True,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(".ltvm-*", ".git"),
        )
        # copytree gives it the source's mtime, which prune() reads
        os.utime(dst)
        return "plain"
    names = _tracked_and_new(src)
    listing = dst.parent / f"{dst.name}.files"
    try:
        listing.write_bytes(b"".join(n + b"\0" for n in names))
        r = subprocess.run(
            [
                "bash",
                "-c",
                'set -o pipefail; tar -C "$1" --null --no-recursion -T "$2" '
                '-cf - | tar -C "$3" -xf -',
                "copy",
                str(src),
                str(listing),
                str(dst),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        listing.unlink(missing_ok=True)
    if r.returncode != 0:
        raise BuildCheckError(
            f"copying {src} to {dst} failed: {r.stderr.strip()}"
        )
    if version is None:
        version, _ = git_version(src)
    if version is None:
        version = read_version_file(src)
    if version is not None:
        (dst / VERSION_FILE).write_text(f"LUSTRE_VERSION = {version}\n")
    return "git"


# Left in a tree copy that --keep-trees kept, so no later run prunes it.
KEEP_MARKER = ".ltvm-build-check-keep"
# Runs whose logs are kept in the default log location.
KEEP_RUNS = 20
# Tree copies and logs younger than this are never pruned, nor those of
# a run still holding its lock.
PRUNE_AGE = 12 * 3600


_RUN_ID = re.compile(r"^(\d{8}-\d{6}-\d+-[0-9a-f]+)(?:$|[-.])")


def run_lock(trees_dir: Path, run_id: str) -> Any:
    """Hold this run's lock for its life, so no other run's prune()
    takes its tree copies or logs however long the build lasts."""
    import fcntl

    f = open(trees_dir / f"{run_id}.lock", "w")  # noqa: SIM115
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def _running(trees_dir: Path, run_id: str) -> bool:
    import fcntl

    try:
        with open(trees_dir / f"{run_id}.lock") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except OSError:
        pass
    return False


def prune(
    trees_dir: Path, logs_dir: Path | None, now: float | None = None
) -> None:
    """Remove tree copies a run left behind (one killed outright cannot
    clean up) unless kept on purpose, and all but the newest KEEP_RUNS
    runs' logs: only for runs that have ended and are older than
    PRUNE_AGE."""
    import time

    cutoff = (time.time() if now is None else now) - PRUNE_AGE

    def stale(p: Path) -> bool:
        m = _RUN_ID.match(p.name)
        if m is None:
            return False
        try:
            if p.lstat().st_mtime >= cutoff:
                return False
        except OSError:
            return False
        return not _running(trees_dir, m.group(1))

    for p in trees_dir.glob("*"):
        if not stale(p):
            continue
        if p.is_dir() and not p.is_symlink():
            if not (p / KEEP_MARKER).exists():
                shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
    if logs_dir is None:
        return
    runs = sorted(
        (d for d in logs_dir.glob("*") if d.is_dir() and _RUN_ID.match(d.name)),
        key=lambda d: d.name,
    )
    for d in runs[:-KEEP_RUNS]:
        if stale(d):
            shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------
# Concurrency
# ------------------------------------------------------------------


def _stat_field(path: Path, name: str) -> int:
    try:
        for line in path.read_text().splitlines():
            key, _, value = line.partition(" ")
            if key == name:
                return int(value)
    except (OSError, ValueError):
        pass
    return 0


def _cgroup_headroom(
    root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
) -> int | None:
    """What this process's cgroup (v2) may still use, the least over it
    and its parents that have a memory limit: a CI job in a limited
    cgroup sees the host's MemAvailable."""
    try:
        rel = next(
            (
                line[3:]
                for line in proc_cgroup.read_text().splitlines()
                if line.startswith("0::")
            ),
            "/",
        )
    except OSError:
        rel = "/"
    d = root / rel.strip().lstrip("/")
    room: int | None = None
    while True:
        try:
            limit = (d / "memory.max").read_text().strip()
            if limit.isdigit():
                used = int((d / "memory.current").read_text().strip())
                # page cache the kernel would reclaim is not in use
                used -= _stat_field(d / "memory.stat", "inactive_file")
                left = max(0, int(limit) - used)
                room = left if room is None else min(room, left)
        except (OSError, ValueError):
            pass
        if d == root or root not in d.parents:
            return room
        d = d.parent


def mem_available() -> int | None:
    """MemAvailable from /proc/meminfo, less if the cgroup's memory
    limit leaves less, or None where there is no figure."""
    avail = None
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    avail = int(line.split()[1]) * 1024
                    break
    except (OSError, ValueError, IndexError):
        pass
    if avail is None:
        return None
    room = _cgroup_headroom()
    return avail if room is None else min(avail, room)


def build_bytes(make_jobs: int) -> int:
    return BUILD_BASE_BYTES + BUILD_PER_JOB_BYTES * make_jobs


@dataclass(frozen=True)
class Slots:
    jobs: int  # builds at once
    make_jobs: int  # make -j for each
    note: str = ""  # why fewer than asked, if so


def plan_slots(
    builds: int,
    cpus: int,
    mem: int | None,
    jobs: int | None = None,
    make_jobs: int | None = None,
    max_make_jobs: int | None = None,
) -> Slots:
    """How many builds to run at once, and make -j for each.

    Asked-for values are upper bounds.  By default one build per
    CPUS_PER_SLOT CPUs, the CPUs shared out among them, and fewer
    builds when MemAvailable cannot hold them all at their peak.
    ``max_make_jobs`` caps the default only: an explicit -j is granted
    past the host build budget's per-build cap.
    """
    if builds <= 0:
        return Slots(0, make_jobs or MIN_MAKE_JOBS)
    note = ""
    if jobs:
        n = min(builds, jobs)
    elif mem is None:
        # macOS: the builds share the podman machine, whose memory this
        # cannot see, as `build release` does.
        n = 1
        note = "one at a time: no memory figure here; --jobs to change"
    else:
        n = min(builds, max(1, cpus // CPUS_PER_SLOT))
    n = max(1, n)

    def per_build(k: int) -> int:
        if make_jobs:
            return make_jobs
        share = max(MIN_MAKE_JOBS, cpus // k)
        return min(share, max_make_jobs) if max_make_jobs else share

    if mem is not None:
        want = n
        while n > 1 and n * build_bytes(per_build(n)) > mem:
            n -= 1
        if n < want:
            note = (
                f"{n} at once, not {want}: "
                f"{mem / GIB:.1f} GiB of memory available"
            )
    mj = per_build(n)
    if mem is not None and make_jobs is None:
        while mj > 1 and build_bytes(mj) > mem:
            mj -= 1
    return Slots(n, mj, note)


# ------------------------------------------------------------------
# Errors out of a build log
# ------------------------------------------------------------------

# file:line[:col]: [fatal ]error: message, as gcc and clang print them.
_CC_ERROR = re.compile(
    r"^(?P<file>[^\s:][^:]*?):(?P<line>\d+):(?:(?P<col>\d+):)?\s+"
    r"(?:fatal )?error:\s*(?P<msg>.*)$"
)
_LD_ERROR = re.compile(
    r"(?:undefined reference to|multiple definition of|"
    r"ld(?:\.\w+)?: cannot find|"
    r"(?:^|/)ld(?:\.\w+)?: .*(?:recompile with|relocation .* against))"
)
_MODPOST = re.compile(r"^ERROR: modpost: (?P<msg>.*)$")
# The compiler's own errors without a location (a bad option, say)
_CC_DRIVER = re.compile(
    r"^(?:cc1|cc1plus|gcc|g\+\+|clang|[\w.-]+-gcc): (?:fatal )?error: (?P<msg>.*)$"
)
_CONFIGURE = re.compile(r"^configure: error: (?P<msg>.*)$")
_GATE = re.compile(r"^\[(?:refuse|error)\] (?P<msg>.*)$")
_MAKE = re.compile(r"^make(?:\[\d+\])?: \*\*\* .*Error \d+")
# ltvm's own last word on a failure (cli/util.py _emit_error)
_LTVM_ERROR = re.compile(r"^error: (?P<msg>.*)$")
# _show_configure_log quotes the end of config.log, which is full of
# the errors of probes meant to fail.
_QUOTE_START = re.compile(r"^--- last \d+ lines of .*config\.log ---$")
_QUOTE_END = re.compile(r"^--- end .*config\.log ---$")

# The tree's mount point in the build container, taken off paths.
_MOUNT_PATH = re.compile(r"(?<![\w/.-])/lustre/")


@dataclass
class BuildError:
    kind: str  # compile, link, modpost, configure, compat, make
    text: str  # the line, with the container's /lustre/ taken off paths
    file: str | None = None
    line: int | None = None
    message: str | None = None

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"kind": self.kind, "text": self.text}
        if self.file is not None:
            d["file"] = self.file
            d["line"] = self.line
        if self.message is not None:
            d["message"] = self.message
        return d


def extract_errors(log_text: str, limit: int = 10) -> list[BuildError]:
    """The first *limit* distinct errors in a build log, in order.

    Compiler, linker, modpost, configure and compatibility-gate errors
    are taken as they appear.  make's own "*** Error" lines only say
    which target failed, so one is kept only when nothing else was.
    Errors in conftest files and in the config.log tail that ltvm
    quotes after a failed configure are probes, not the build's.
    """
    if limit <= 0:
        return []
    found: list[BuildError] = []
    seen: set[str] = set()
    make_line: str | None = None
    quoting = False
    for raw in log_text.splitlines():
        line = raw.rstrip()
        if _QUOTE_START.match(line):
            quoting = True
            continue
        if quoting:
            quoting = not _QUOTE_END.match(line)
            continue
        line = _MOUNT_PATH.sub("", line)
        err: BuildError | None = None
        m = _CC_ERROR.match(line)
        if m:
            if "conftest" in m.group("file"):
                continue
            err = BuildError(
                "compile",
                line,
                file=m.group("file"),
                line=int(m.group("line")),
                message=m.group("msg"),
            )
        elif _LD_ERROR.search(line) and "conftest" not in line:
            err = BuildError("link", line)
        elif m := _CC_DRIVER.match(line):
            err = BuildError("compile", line, message=m.group("msg"))
        elif m := _MODPOST.match(line):
            err = BuildError("modpost", line, message=m.group("msg"))
        elif m := _CONFIGURE.match(line):
            err = BuildError("configure", line, message=m.group("msg"))
        elif m := _GATE.match(line):
            err = BuildError("compat", line, message=m.group("msg"))
        elif make_line is None and _MAKE.match(line):
            make_line = line
        if err is None or err.text in seen:
            continue
        seen.add(err.text)
        found.append(err)
        if len(found) >= limit:
            break
    if not found and make_line is not None:
        found.append(BuildError("make", make_line))
    return found


def ltvm_message(log_text: str) -> str | None:
    """The last ``error:`` line ltvm itself printed, if any."""
    msg = None
    for line in log_text.splitlines():
        m = _LTVM_ERROR.match(line.rstrip())
        if m:
            msg = m.group("msg")
    return msg


# ------------------------------------------------------------------
# Results
# ------------------------------------------------------------------

PASS = "pass"
FAIL = "fail"
NOT_READY = "not-ready"
INTERRUPTED = "interrupted"


@dataclass
class Result:
    plan: Plan
    status: str
    seconds: float = 0.0
    log: Path | None = None
    message: str | None = None
    errors: list[BuildError] = field(default_factory=list)
    # make's .ko count, for a pass
    modules: int | None = None
    # The tree copy, when kept (--keep-trees)
    tree: Path | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "target": self.plan.spec.target,
            "kernel": self.plan.kernel or self.plan.spec.kernel,
            "arch": self.plan.arch,
            "server": self.plan.server,
            "status": self.status,
            "seconds": round(self.seconds, 1),
            "log": str(self.log) if self.log else None,
            "message": self.message,
            "errors": [e.as_dict() for e in self.errors],
            "modules": self.modules,
            "tree": str(self.tree) if self.tree else None,
        }


def duration(s: float) -> str:
    if s <= 0:
        return "-"
    m, sec = divmod(int(round(s)), 60)
    return f"{m}m{sec:02d}s" if m else f"{sec}s"


def report(results: list[Result]) -> str:
    """The plain-text summary: a table, then each failure's errors."""
    rows = [
        (
            r.plan.spec.target,
            r.plan.kernel or r.plan.spec.kernel or "-",
            r.plan.arch,
            "server" if r.plan.server else "client",
            r.status.upper(),
            duration(r.seconds),
        )
        for r in results
    ]
    head = ("TARGET", "KERNEL", "ARCH", "BUILD", "RESULT", "TIME")
    widths = [max(len(x[i]) for x in [head, *rows]) for i in range(len(head))]
    lines = [
        "  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip()
        for row in [head, *rows]
    ]
    for r in results:
        if r.status == PASS:
            continue
        lines.append("")
        lines.append(f"{r.plan.spec.label} ({r.plan.arch}): {r.status}")
        if r.message:
            lines.append(f"  {r.message}")
        for e in r.errors:
            lines.append(f"  {e.text}")
        if r.log:
            lines.append(f"  log: {r.log}")
        if r.tree:
            lines.append(f"  tree: {r.tree}")
    return "\n".join(lines)
