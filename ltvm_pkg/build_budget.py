"""The host-wide budget Lustre, ZFS, MOFED and kernel build containers share.

One build sized itself from the whole host: one make job per CPU,
capped by MemAvailable at ``job_mb`` a job.  Fifty builds started
together each read the same MemAvailable and each picked the same
large -j, and nothing limited a container's memory, so they could take
the host down together, as one -j128 build did on Sookie.

Every build container now takes a slot first.  A slot is a file in a
directory every ltvm process and every user on the host shares
(``[build] slots`` in /etc/ltvm.conf, default /var/tmp/ltvm-build-slots).
Its holder keeps an flock on it for the life of the build, so a dead
holder frees its slot without anyone cleaning up: a file whose lock can
be taken is ignored.  Admission happens under a second lock in the same
directory, so two builds cannot both count the same free room.

A build is granted a number of make jobs and a memory charge of
``base + jobs * job_mb``:

- jobs: its fair share of ``max_jobs`` (default: the CPUs this process
  may use, or under `ltvm build release` those of all its slots) among
  the builds running and waiting, no more than the jobs free and
  ``max_jobs_per_build`` (default: ``max_jobs`` when that is set, else
  the CPUs this process may use);
- memory: MemAvailable less ``reserve`` less the charges of the builds
  already running must hold the charge.  Running builds are counted at
  their whole charge even though some of it is already out of
  MemAvailable: the count errs towards fewer builds at once, never
  towards more than fit.

A build that is alone always runs, at least -j1.  Otherwise one that
cannot get ``min_jobs`` waits in line (host_wait), saying for what.  An
explicit -j (--jobs, LTVM_KERNEL_JOBS) is granted as given and waits
until it fits.

The container gets ``--memory`` at its charge, no swap, so a build that
outgrows it is killed rather than the host; a build killed that way
(exit 137) is run once more, at half the jobs and up to twice the
limit, as far as the host has it free: one process alone (pahole) can
outgrow a limit that fewer jobs do not change.  JOBS and OMP_NUM_THREADS
are set in the container: the build scripts read JOBS, and coreutils
nproc follows OMP_NUM_THREADS, which keeps Lustre configure's parallel
kernel probes (TEST_JOBS, $(nproc) by default) inside the grant too.
"""

from __future__ import annotations

import configparser
import contextlib
import errno
import fcntl
import getpass
import json
import math
import os
import re
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import host_wait, site_config

SLOTS_ENV = "LTVM_BUILD_SLOTS"
DEFAULT_SLOTS = Path("/var/tmp/ltvm-build-slots")
ADMIT_LOCK = ".admit"
# How many CPUs the pinned slots of a release run have between them;
# each build in it sees only its own slot's.
RUN_CPUS_ENV = "LTVM_BUILD_RUN_CPUS"

# What one make job may peak at; a Lustre, ZFS or kernel compile job
# takes a few hundred MB.
JOB_MB = 512
PAHOLE_MB = 6144
# What a build needs beside its jobs: make, configure, the final links,
# and for a kernel the vmlinux link and its BTF.
BASE_MB = {"lustre": 1024, "zfs": 1024, "kernel": PAHOLE_MB}
# The smallest share a build starts with while other builds run.
MIN_JOBS = 4
# A kernel build's charge at MIN_JOBS, which is also what macOS uses: the
# memory `ltvm install` gives the podman machine.
KERNEL_BUILD_MB = BASE_MB["kernel"] + MIN_JOBS * JOB_MB
# Kept free for the rest of the host: 10% of MemTotal, 1 to 4 GiB.
RESERVE_PERCENT = 10
RESERVE_FLOOR_MB = 1024
RESERVE_CAP_MB = 4096

# How long a new build waits, registered, before it first asks for
# jobs: builds started together then see each other and share, rather
# than the first taking the whole host.
SETTLE_SECONDS = 1.0
# How often a waiting build looks again, and how often it says it is
# still waiting.
POLL_SECONDS = 5.0
REPORT_SECONDS = 600.0

# Exit status of a build container killed by SIGKILL, which is what the
# OOM killer sends; OOM_WRAP turns a build that failed after one of its
# processes was OOM-killed into the same status.
OOM_EXIT = 137

# The build images' entrypoint is /bin/bash; this runs the same command
# under a parent that reports an OOM kill anywhere in its cgroup (the
# container's), since the kernel usually kills one cc1, after which
# make fails with 2.  Counted before and after, so a cgroup that saw
# kills before the build does not condemn it.
OOM_WRAP = (
    "f=/sys/fs/cgroup$(sed -n 's/^0:://p' /proc/self/cgroup)/memory.events; "
    "kills() { sed -n 's/^oom_kill //p' \"$f\" 2>/dev/null; }; "
    'before=$(kills); /bin/bash "$@"; rc=$?; '
    'if [ $rc -ne 0 ] && [ "$(kills)" != "$before" ]; then '
    "echo 'ltvm: a process in this build was killed for lack of memory' >&2; "
    f"exit {OOM_EXIT}; fi; exit $rc"
)
OOM_ENTRYPOINT = json.dumps(["/bin/bash", "-c", OOM_WRAP, "ltvm-build"])

_RESERVE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(%|[mMgG](?:i?[bB])?)?")

_warned: set[str] = set()


def _warn(problem: str) -> None:
    if problem not in _warned:
        _warned.add(problem)
        print(f"warning: {problem}", file=sys.stderr)


@dataclass(frozen=True)
class Settings:
    max_jobs: int
    max_jobs_per_build: int
    min_jobs: int
    job_mb: int
    reserve_mb: int
    memory_limit: bool
    slots: Path


@dataclass(frozen=True)
class Holder:
    """A build that holds a slot, or waits for one (jobs 0)."""

    jobs: int
    mem_mb: int
    pid: int = 0
    user: str = ""
    kind: str = ""
    what: str = ""
    since: float = 0.0
    waiting: bool = False


@dataclass(frozen=True)
class Grant:
    jobs: int
    mem_mb: int


def _meminfo() -> dict[str, int]:
    """MemTotal and MemAvailable in MiB; empty where there is no /proc."""
    out: dict[str, int] = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    out[key] = int(rest.split()[0]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return out


def _usable_cpus() -> int:
    from .paths import usable_cpus

    return usable_cpus()


def _run_cpus() -> int:
    """RUN_CPUS_ENV, or 0 when no release run set it."""
    try:
        return max(0, int(os.environ.get(RUN_CPUS_ENV, "")))
    except ValueError:
        return 0


def _positive(parser: configparser.ConfigParser, key: str) -> int | None:
    raw = parser.get("build", key, fallback="").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value > 0:
        return value
    _warn(
        f"ignoring [build] {key} in {site_config.path()}: {raw!r} is not "
        f"a whole number > 0"
    )
    return None


def _reserve(raw: str, total_mb: int | None) -> int | None:
    match = _RESERVE_RE.fullmatch(raw)
    if match is None:
        return None
    number, unit = float(match.group(1)), (match.group(2) or "").lower()
    if unit == "%":
        return None if total_mb is None else int(total_mb * number / 100)
    if unit.startswith("g"):
        return int(number * 1024)
    return int(number)


def settings() -> Settings:
    """The budget, from /etc/ltvm.conf's ``[build]`` and the host.

    A malformed setting warns once and takes its default.
    """
    # No interpolation: a reserve is written "10%".
    site = site_config.path()
    try:
        parser = site_config.load(interpolation=False)
    except configparser.Error as e:
        _warn(f"ignoring [build] in {site}: {e}")
        parser = configparser.ConfigParser(interpolation=None)

    configured = _positive(parser, "max_jobs")
    usable = _usable_cpus()
    max_jobs = configured or max(usable, _run_cpus())
    per_build = min(
        max_jobs,
        _positive(parser, "max_jobs_per_build") or configured or usable,
    )
    min_jobs = min(per_build, _positive(parser, "min_jobs") or MIN_JOBS)
    job_mb = _positive(parser, "job_mb") or JOB_MB

    total = _meminfo().get("MemTotal")
    reserve = None
    raw = parser.get("build", "reserve", fallback="").strip()
    if raw:
        reserve = _reserve(raw, total)
        if reserve is None:
            _warn(
                f"ignoring [build] reserve in {site}: {raw!r} is not MiB, "
                f"NM, NG or N%"
            )
    if reserve is None:
        reserve = min(
            RESERVE_CAP_MB,
            max(RESERVE_FLOOR_MB, (total or 0) * RESERVE_PERCENT // 100),
        )

    limit = True
    raw = parser.get("build", "memory_limit", fallback="").strip().lower()
    if raw in ("off", "no", "false", "0"):
        limit = False
    elif raw not in ("", "on", "yes", "true", "1"):
        _warn(f"ignoring [build] memory_limit in {site}: {raw!r} is not on/off")

    env = os.environ.get(SLOTS_ENV, "").strip()
    raw = parser.get("build", "slots", fallback="").strip()
    slots = Path(env or raw or DEFAULT_SLOTS)

    return Settings(
        max_jobs=max_jobs,
        max_jobs_per_build=per_build,
        min_jobs=min_jobs,
        job_mb=job_mb,
        reserve_mb=reserve,
        memory_limit=limit,
        slots=slots,
    )


def plan(
    s: Settings,
    *,
    base_mb: int,
    avail_mb: int | None,
    others: list[Holder],
    want: int | None = None,
    first: Grant | None = None,
) -> Grant | None:
    """What a build may start with now, or None to wait.

    *others* are the other live slots, running and waiting; *avail_mb*
    is MemAvailable (None where it cannot be read: CPUs only).  *first*
    is what the first build in line waits for, and is left for it.
    """
    running = [h for h in others if not h.waiting]
    alone = not running and first is None
    held = first or Grant(0, 0)
    cpu_free = s.max_jobs - sum(h.jobs for h in running) - held.jobs
    if avail_mb is None:
        mem_jobs = s.max_jobs
    else:
        room = avail_mb - s.reserve_mb - sum(h.mem_mb for h in running)
        room -= held.mem_mb
        mem_jobs = (room - base_mb) // s.job_mb

    if want is not None:
        if alone or want <= min(cpu_free, mem_jobs):
            return Grant(want, base_mb + want * s.job_mb)
        return None

    share = max(s.min_jobs, s.max_jobs // (len(others) + 1))
    cap = min(s.max_jobs_per_build, share)
    jobs = min(cap, cpu_free, mem_jobs)
    if alone:
        jobs = max(1, jobs)
    elif jobs < s.min_jobs:
        return None
    return Grant(jobs, base_mb + jobs * s.job_mb)


def why_waiting(
    s: Settings,
    *,
    base_mb: int,
    avail_mb: int | None,
    others: list[Holder],
    want: int | None,
    first: host_wait.Place | None = None,
) -> str:
    """One paragraph saying what a waiting build waits for."""
    running = [h for h in others if not h.waiting]
    waiting = len(others) - len(running)
    jobs = sum(h.jobs for h in running)
    need = want or s.min_jobs
    parts = [
        f"waiting for a build slot: {len(running)} build(s) hold "
        f"{jobs} of the host's {s.max_jobs} make jobs"
    ]
    if avail_mb is not None:
        mem = sum(h.mem_mb for h in running)
        parts.append(
            f" and {mem} MB of memory ({avail_mb} MB available, "
            f"{s.reserve_mb} MB kept in reserve)"
        )
    parts.append(
        f"; this build needs {need} job(s) and {base_mb + need * s.job_mb} MB"
    )
    if waiting:
        parts.append(f"; {waiting} other build(s) also wait")
    if first is not None:
        parts.append(f"; first in line is {first.describe()}")
    lines = ["".join(parts) + "."]
    now = time.time()
    for h in sorted(running, key=lambda h: h.since)[:6]:
        age = int(now - h.since) // 60 if h.since else 0
        lines.append(
            f"  {h.user or '?'} {h.kind} {h.what} -j{h.jobs} "
            f"({h.mem_mb} MB, {age} min, pid {h.pid})"
        )
    lines.append(
        f"  [build] max_jobs, max_jobs_per_build, min_jobs, job_mb and "
        f"reserve in {site_config.path()} set the budget; slots are in "
        f"{s.slots}"
    )
    return "\n".join(lines)


def _wanted(place: host_wait.Place | None) -> Grant | None:
    if place is None:
        return None
    return Grant(
        _clamp(place.want.get("jobs"), 1 << 16),
        _clamp(place.want.get("mem_mb"), 1 << 30),
    )


# -- the slot directory -------------------------------------------------


def _user_slots() -> Path:
    from .host_uninstall import cache_dir

    return cache_dir() / "build-slots"


def _usable_dir(path: Path) -> str:
    """Why *path* cannot serve as the slot directory, or empty."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.mkdir(mode=0o700)
            # Every user's builds share it: world-writable, sticky so
            # none can remove another's slot.
            path.chmod(0o1777)
        except FileExistsError:
            pass
        except OSError as e:
            return f"cannot create it: {e.strerror}"
        st = path.lstat()
    if not stat.S_ISDIR(st.st_mode):
        return "it is not a directory"
    if not os.access(path, os.W_OK | os.X_OK):
        return "it is not writable by this user"
    return ""


_dir_cache: dict[Path, Path] = {}


def slots_dir(s: Settings) -> Path:
    """The slot directory to use: the configured one, or a per-user one
    (budgeting this user's builds only) when it cannot be used."""
    if s.slots in _dir_cache:
        return _dir_cache[s.slots]
    why = _usable_dir(s.slots)
    chosen = s.slots
    if why:
        chosen = _user_slots()
        _warn(
            f"build slots at {s.slots} cannot be used ({why}); budgeting "
            f"this user's builds only, in {chosen}.  Set [build] slots in "
            f"{site_config.path()} to a directory every ltvm user can write"
        )
        chosen.mkdir(parents=True, exist_ok=True)
    _dir_cache[s.slots] = chosen
    return chosen


def _open_shared(path: Path, flags: int) -> int:
    """Open or create a file in the slot directory without following a
    link, and leave it readable by every user.

    Never O_CREAT an existing file: with fs.protected_regular that fails
    in a sticky world-writable directory for a file another user created.
    """
    flags |= os.O_NOFOLLOW | os.O_CLOEXEC
    while True:
        if not flags & os.O_EXCL:
            try:
                fd = os.open(path, flags & ~os.O_CREAT)
                break
            except FileNotFoundError:
                pass
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
            break
        except FileExistsError:
            if flags & os.O_EXCL:
                raise
    with contextlib.suppress(OSError):
        if os.fstat(fd).st_uid == os.getuid():
            os.fchmod(fd, 0o644)
    return fd


@contextlib.contextmanager
def _admission(directory: Path) -> Iterator[None]:
    fd = _open_shared(directory / ADMIT_LOCK, os.O_RDONLY | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _clamp(value: Any, top: int) -> int:
    try:
        return max(0, min(top, int(value)))
    except (TypeError, ValueError, OverflowError):
        return 0


def live_slots(directory: Path, own: Path | None = None) -> list[Holder]:
    """The slots in *directory* whose holder is alive (its lock is held).

    A slot whose lock can be taken belongs to a process that is gone:
    it is skipped, and removed when this user may remove it.
    """
    out: list[Holder] = []
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        path = directory / name
        if own is not None and path == own:
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
            else:
                with contextlib.suppress(OSError):
                    path.unlink()
                continue
            try:
                data = json.loads(os.read(fd, 65536) or b"{}")
            except ValueError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            out.append(
                Holder(
                    jobs=_clamp(data.get("jobs"), 1 << 16),
                    mem_mb=_clamp(data.get("mem_mb"), 1 << 30),
                    pid=_clamp(data.get("pid"), 1 << 31),
                    user=str(data.get("user", ""))[:64],
                    kind=str(data.get("kind", ""))[:16],
                    what=str(data.get("what", ""))[:200],
                    since=float(_clamp(data.get("since"), 1 << 40)),
                    waiting=bool(data.get("waiting", False)),
                )
            )
        finally:
            os.close(fd)
    return out


def _user() -> str:
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and os.getuid() == 0:
        return sudo_user
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return str(os.getuid())


_seq_lock = threading.Lock()
_seq = [0]


def _new_slot(directory: Path) -> tuple[Path, int]:
    with _seq_lock:
        _seq[0] += 1
        n = _seq[0]
    path = (
        directory / f"{_user()}-{os.getpid()}-{threading.get_ident()}-{n}.json"
    )
    fd = _open_shared(path, os.O_RDWR | os.O_CREAT | os.O_EXCL)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return path, fd


def _write_slot(fd: int, holder: Holder) -> None:
    data = json.dumps(
        {
            "jobs": holder.jobs,
            "mem_mb": holder.mem_mb,
            "pid": holder.pid,
            "user": holder.user,
            "kind": holder.kind,
            "what": holder.what,
            "since": holder.since,
            "waiting": holder.waiting,
        }
    ).encode()
    os.ftruncate(fd, 0)
    os.pwrite(fd, data, 0)


@dataclass
class Slot:
    """A granted slot: the jobs and memory a build container may use."""

    kind: str
    jobs: int
    mem_mb: int
    memory_limit: bool
    oom_retried: bool = False
    # Charges this slot with (jobs, MB), or less memory when the host has
    # less free, and returns the MB charged.
    recharge: Callable[[int, int], int] | None = None

    def command(self, cmd: list[str]) -> list[str]:
        """*cmd*, a ``podman run`` argv, with this slot's job count,
        memory limit and OOM reporting."""
        return container_command(
            cmd, self.jobs, self.mem_mb if self.memory_limit else None
        )

    def out_of_memory(self) -> str:
        """Why a build that exited OOM_EXIT failed."""
        limit = (
            f"its {self.mem_mb} MB memory limit"
            if self.memory_limit
            else "memory"
        )
        unlimited = (
            ", or set [build] memory_limit = off to build without a limit"
            if self.memory_limit
            else ""
        )
        # `ltvm build kernel` and `build mofed-kmods` have no --jobs.
        jobs = {
            "kernel": ", or set a smaller LTVM_KERNEL_JOBS",
            "mofed": "",
        }.get(self.kind, ", or give a smaller --jobs")
        return (
            f"the build ran out of {limit} at -j{self.jobs}; raise [build] "
            f"job_mb, or lower max_jobs_per_build, in "
            f"{site_config.path()}{jobs}{unlimited}"
        )

    def run(
        self,
        cmd: list[str],
        runner: Callable[[list[str]], Any],
    ) -> Any:
        """Run *cmd* through *runner* (run_podman_with_cleanup).  The
        first run that runs out of memory is run again at half the
        jobs, and up to twice the memory limit when it has one; later
        runs keep both."""
        r = runner(self.command(cmd))
        if getattr(r, "returncode", 0) != OOM_EXIT or self.oom_retried:
            return r
        lower = max(1, self.jobs // 2)
        mem_mb = self.mem_mb
        if self.memory_limit and self.recharge is not None:
            mem_mb = self.recharge(lower, 2 * self.mem_mb)
        if lower == self.jobs and mem_mb == self.mem_mb:
            return r
        self.oom_retried = True
        what = (
            f"its {self.mem_mb} MB memory limit"
            if self.memory_limit
            else "memory"
        )
        print(
            f"--- The {self.kind} build ran out of {what} at -j{self.jobs} "
            f"(exit {OOM_EXIT}); retrying once at -j{lower}"
            + (f" with {mem_mb} MB" if mem_mb != self.mem_mb else ""),
            flush=True,
        )
        self.jobs, self.mem_mb = lower, mem_mb
        return runner(self.command(cmd))


_SET_ENV = ("JOBS", "OMP_NUM_THREADS", "LTVM_OWNER_ID")
# A suite queue's owner id: its watcher may freeze or kill only the
# build containers that carry it (mem_pool.build_owner).
_QUEUE_OWNER = "suite-queue:"


def container_command(
    cmd: list[str], jobs: int, mem_mb: int | None
) -> list[str]:
    """*cmd*, a ``podman run`` argv, with JOBS, OMP_NUM_THREADS, the
    OOM-reporting entrypoint, given *mem_mb* a memory limit with no
    swap, and under a suite queue its LTVM_OWNER_ID, all put in right
    after ``podman run``.

    Any ``--entrypoint`` and ``-e JOBS=``/``-e OMP_NUM_THREADS=``/
    ``-e LTVM_OWNER_ID=`` pair *cmd* carries is dropped, so these win.
    """
    kept: list[str] = []
    args = cmd[2:]
    i = 0
    while i < len(args):
        a = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if a == "--entrypoint" or (
            a == "-e" and nxt.split("=", 1)[0] in _SET_ENV
        ):
            i += 2
            continue
        kept.append(a)
        i += 1
    added = ["--entrypoint", OOM_ENTRYPOINT]
    if mem_mb is not None:
        added += ["--memory", f"{mem_mb}m", "--memory-swap", f"{mem_mb}m"]
    added += ["-e", f"JOBS={jobs}", "-e", f"OMP_NUM_THREADS={jobs}"]
    owner = os.environ.get("LTVM_OWNER_ID", "")
    if owner.startswith(_QUEUE_OWNER):
        added += ["-e", f"LTVM_OWNER_ID={owner}"]
    return [*cmd[:2], *added, *kept]


def _podman_host() -> dict[str, Any]:
    """``podman info``'s host section; empty when it cannot be read."""
    try:
        r = subprocess.run(
            ["podman", "info", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        host = json.loads(r.stdout).get("host") if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        host = None
    return host if isinstance(host, dict) else {}


def _free_mb(s: Settings, others: list[Holder]) -> int | None:
    """Memory no build has a claim on, less the reserve.  Without a
    MemAvailable (macOS), out of all the podman machine has."""
    avail = _meminfo().get("MemAvailable")
    if avail is None:
        avail = _clamp(_podman_host().get("memTotal"), 1 << 50) // (1 << 20)
        if not avail:
            return None
    held = sum(h.mem_mb for h in others if not h.waiting)
    return avail - s.reserve_mb - held


class MachineTooSmall(RuntimeError):
    """The macOS podman machine cannot hold a kernel build."""


def check_kernel_machine() -> None:
    """Say so before a kernel build that the macOS podman machine is too
    small for.  Raises MachineTooSmall when pahole alone would not fit,
    unless ``[build] memory_limit = off``.  Does nothing on Linux."""
    from . import host_setup

    small = host_setup.small_podman_machine()
    if small is None:
        return
    if small.memory < PAHOLE_MB and settings().memory_limit:
        raise MachineTooSmall(
            f"{small.problem()}\n{small.advice()}\n"
            f"To build in it as it is, set [build] memory_limit = off in "
            f"{site_config.path()}."
        )
    _warn(f"{small.problem()}, so it may run out\n{small.advice()}")


_limits: list[bool] = []


def podman_limits_memory() -> bool:
    """Whether podman here can put a memory limit on a container: its
    cgroups must be v2 with the memory controller (rootless podman on
    cgroup v1 cannot).  Asked once per process."""
    if not _limits:
        ok = "memory" in (_podman_host().get("cgroupControllers") or [])
        if not ok:
            _warn(
                "build containers run without a memory limit: podman here "
                "has no memory cgroup controller"
            )
        _limits.append(ok)
    return _limits[0]


@contextlib.contextmanager
def slot(kind: str, what: str = "", want: int | None = None) -> Iterator[Slot]:
    """Take a host build slot for one *kind* build ("lustre", "zfs",
    "mofed", "kernel") of *what*, waiting until the budget has room; free it on
    exit.  *want* is an explicit -j, granted as given."""
    s = settings()
    base = BASE_MB.get(kind, BASE_MB["lustre"])
    directory = slots_dir(s)
    me = Holder(
        jobs=0,
        mem_mb=0,
        pid=os.getpid(),
        user=_user(),
        kind=kind,
        what=what,
        since=time.time(),
        waiting=True,
    )
    path: Path | None = None
    fd = -1
    line = host_wait.Wait(
        "build", f"{kind} build {what}".rstrip(), math.inf, POLL_SECONDS
    )
    need = want or s.min_jobs

    def recharge(jobs: int, mem_mb: int) -> int:
        nonlocal me
        with _admission(directory):
            free = _free_mb(s, live_slots(directory, own=path))
            mem_mb = max(me.mem_mb, min(mem_mb, free or 0))
            me = replace(me, jobs=jobs, mem_mb=mem_mb)
            _write_slot(fd, me)
        return mem_mb

    try:
        with _admission(directory):
            path, fd = _new_slot(directory)
            _write_slot(fd, me)
        time.sleep(SETTLE_SECONDS)
        while True:
            with _admission(directory):
                others = live_slots(directory, own=path)
                avail = _meminfo().get("MemAvailable")
                first = line.first(lambda w: w.get("slots") == str(directory))
                grant = plan(
                    s,
                    base_mb=base,
                    avail_mb=avail,
                    others=others,
                    want=want,
                    first=_wanted(first),
                )
                if grant is not None:
                    me = replace(
                        me,
                        jobs=grant.jobs,
                        mem_mb=grant.mem_mb,
                        since=time.time(),
                        waiting=False,
                    )
                    _write_slot(fd, me)
                    break
            line.again(
                "",
                {
                    "slots": str(directory),
                    "jobs": need,
                    "mem_mb": base + need * s.job_mb,
                },
                say=why_waiting(
                    s,
                    base_mb=base,
                    avail_mb=avail,
                    others=others,
                    want=want,
                    first=first,
                ),
                say_every=REPORT_SECONDS,
                out=sys.stdout,
            )
        line.leave()
        limit = s.memory_limit and podman_limits_memory()
        running = sum(1 for h in others if not h.waiting)
        print(
            f"--- Build slot: -j{grant.jobs}"
            + (f", {grant.mem_mb} MB memory limit" if limit else "")
            + f" ({running} other build(s) running"
            + (f", waited {line.elapsed():.0f}s" if line.waited else "")
            + ")",
            flush=True,
        )
        yield Slot(kind, grant.jobs, grant.mem_mb, limit, recharge=recharge)
    finally:
        line.leave()
        if path is not None:
            with contextlib.suppress(OSError):
                path.unlink()
        if fd >= 0:
            os.close(fd)
