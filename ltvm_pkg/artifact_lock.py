"""The lock between ``ltvm target fetch`` and everything that uses a
target's installed artifacts.

One lock file per target and arch covers ``artifacts/<target>/<arch>``.
Whatever reads or builds into that directory holds it shared
(:func:`using`, :func:`uses_artifacts`), builders included: they do not
hold each other off.  Fetch holds it exclusive (:func:`replacing`) while
it removes or installs files, not while it downloads.

What else moves or removes artifacts holds off a fetch too, which unpacks
below the same directory before it takes this lock: target clean and
delete with :func:`no_fetch`, and clean --apply, archive and restore with
:func:`unused`, which waits for nobody.

A build removes the images and kernels that its own supersedes, and may
not do that to one that a create has picked and no record names yet.
Both hold this lock shared, so there is another, on the directory itself:
:func:`picking` holds it, and :func:`picked` only tries it.

Order.  The exclusive holder waits for no other ltvm process, and takes
no other ltvm lock but podman_store's, as a fetch that loads its container
does, and that of a VM's record, which a restore writes to.  That rule is
what keeps this lock out of every cycle, wherever a shared holder takes
it: who holds one of those two waits for no ltvm process either.  Take it
first all the same:

    fetch lock (cli.fetch, no_fetch) or build_turn (lustre_build)
    podman usage lock (host_setup)
    this lock, of several arches in the order of their names
    the lock on the directory (picking)
    tree lock, staging_lock (lustre_build)
    the ZFS, MOFED, kfabric and shmrdma directory locks
    a build slot (build_budget), the address lock of create (vm_net)
    the podman store lock (podman_store), around single podman commands

Never hold it while a VM runs or while waiting for the user.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import functools
import inspect
import os
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import ParamSpec, TypeVar

P = ParamSpec("P")
R = TypeVar("R")

# How often a waiter says again what it is waiting for.
REPORT_SECONDS = 300.0

# The lock files this thread holds.  flock counts each open as another
# owner, so a nested exclusive request would wait for itself.
_mine = threading.local()

_warned: set[Path] = set()


def _arch_dir(path: Path) -> Path | None:
    """``artifacts/<target>/<arch>`` of *path*, or None outside."""
    from . import target_config

    root = target_config.ARTIFACTS_DIR
    # A path a staging records may have been resolved.
    for r in (root, root.resolve()):
        try:
            target, arch = Path(path).relative_to(r).parts[:2]
        except ValueError:
            continue
        return root / target / arch
    return None


def lock_path(path: Path, kind: str = "use") -> Path | None:
    """The lock file covering *path*, or None outside the artifacts."""
    d = _arch_dir(path)
    if d is None:
        return None
    return d.parent.parent / f".{kind}-{d.parent.name}-{d.name}.lock"


def open_lock(path: Path, risk: str, shared: bool = True) -> int | None:
    """Open the lock file *path*, or None when it cannot be.  *risk* is
    what going on without it means, for the warning.  *shared*: it is in
    a tree that this user may only be able to read."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o666)
    except OSError as e:
        why = e
    # Another user's file, or a read-only mount: flock needs only an fd.
    try:
        return os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        pass
    # Silent on a shared tree this user only reads: there is nothing to
    # put right, and every command would say it.
    if (
        not shared
        or why.errno not in (errno.EACCES, errno.EPERM, errno.EROFS)
        or os.access(path.parent, os.W_OK)
    ):
        warn(path, why, risk)
    return None


def warn(path: Path, e: OSError, risk: str) -> None:
    if path not in _warned:
        _warned.add(path)
        print(
            f"warning: cannot lock {path} ({e.strerror}); going on without, "
            f"so {risk} meanwhile",
            file=sys.stderr,
        )


def _holders(st: os.stat_result) -> list[str]:
    """The commands holding the lock on a file, where /proc tells."""
    ident = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
    try:
        lines = Path("/proc/locks").read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        # "1: FLOCK  ADVISORY  WRITE 1234 08:30:5678 0 EOF"; a waiter's
        # line has "->" after the number.
        f = line.split()
        if len(f) < 6 or f[1] != "FLOCK" or f[5] != ident:
            continue
        try:
            raw = Path(f"/proc/{f[4]}/cmdline").read_bytes()
        except OSError:
            raw = b""
        args = [a.decode(errors="replace") for a in raw.split(b"\0") if a]
        for i, a in enumerate(args[:3]):
            if Path(a).name == "ltvm":
                args = ["ltvm", *args[i + 1 :]]
                break
        cmd = " ".join(args)
        out.append(f"pid {f[4]}" + (f" ({cmd[:120]})" if cmd else ""))
    return sorted(set(out))


def acquire(fd: int, op: int, waiting: str) -> None:
    """flock *fd*, saying while it waits what for and who holds it."""
    try:
        fcntl.flock(fd, op | fcntl.LOCK_NB)
        return
    except BlockingIOError:
        pass

    st = os.fstat(fd)

    def say(prefix: str) -> None:
        who = ", ".join(_holders(st))
        print(
            f"  {prefix} {waiting}" + (f": {who}" if who else "") + "...",
            file=sys.stderr,
            flush=True,
        )

    done = threading.Event()

    def remind() -> None:
        while not done.wait(REPORT_SECONDS):
            say("still waiting for")

    say("waiting for")
    threading.Thread(target=remind, daemon=True).start()
    try:
        fcntl.flock(fd, op)
    finally:
        done.set()


@contextlib.contextmanager
def _hold(path: Path, op: int) -> Iterator[None]:
    lock = lock_path(path)
    what = lock.name.removeprefix(".use-").removesuffix(".lock") if lock else ""
    waiting = (
        f"a fetch of {what} to finish installing"
        if op == fcntl.LOCK_SH
        else f"what uses {what}'s artifacts, to replace them (Ctrl-C leaves "
        f"them as they are)"
    )
    held: set[Path] = _mine.__dict__.setdefault("held", set())
    if lock is None or (lock in held and op == fcntl.LOCK_SH):
        yield
        return
    if lock in held:
        raise RuntimeError(f"{lock} is already held by this thread")
    risk = "do not fetch this target"
    fd = open_lock(lock, risk)
    if fd is None:
        yield
        return
    try:
        try:
            acquire(fd, op, waiting)
        except OSError as e:
            # A file system without flock.
            warn(lock, e, risk)
        held.add(lock)
        try:
            yield
        finally:
            held.discard(lock)
    finally:
        os.close(fd)


def using(path: Path) -> contextlib.AbstractContextManager[None]:
    """Hold off a fetch while *path*, in some target's artifacts, is read
    or built into.  Does nothing for a path outside the artifacts."""
    return _hold(path, fcntl.LOCK_SH)


def replacing(path: Path) -> contextlib.AbstractContextManager[None]:
    """Wait until nothing uses the artifacts *path* is in, and hold off
    what would.  Take no other lock inside."""
    return _hold(path, fcntl.LOCK_EX)


@contextlib.contextmanager
def _at_once(fd: int | None, lock: Path, risk: str) -> Iterator[str | None]:
    """Hold *fd*'s lock exclusive unless somebody has it: yields who."""
    if fd is None:
        yield None
        return
    try:
        busy = None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            busy = ", ".join(_holders(os.fstat(fd))) or "another ltvm"
        except OSError as e:
            # A file system without flock.
            warn(lock, e, risk)
        yield busy
    finally:
        os.close(fd)


@contextlib.contextmanager
def no_fetch(path: Path) -> Iterator[str | None]:
    """Hold off a fetch of what *path* is in from its start, not only from
    its install.  Yields why not when one runs."""
    lock = lock_path(path, "fetch")
    if lock is None:
        yield None
        return
    risk = "do not fetch this target"
    with _at_once(open_lock(lock, risk), lock, risk) as busy:
        yield "a fetch is running" if busy else None


@contextlib.contextmanager
def unused(path: Path) -> Iterator[str | None]:
    """:func:`no_fetch` and :func:`replacing`, without the wait: yields
    what uses the artifacts that *path* is in, and None if it can go."""
    lock = lock_path(path)
    if lock is None:
        yield None
        return
    held: set[Path] = _mine.__dict__.setdefault("held", set())
    if lock in held:
        raise RuntimeError(f"{lock} is already held by this thread")
    risk = "do not use this target"
    with no_fetch(path) as fetch:
        if fetch:
            yield fetch
            return
        with _at_once(open_lock(lock, risk), lock, risk) as busy:
            if busy:
                yield f"in use by {busy}"
                return
            held.add(lock)
            try:
                yield None
            finally:
                held.discard(lock)


def _open_dir(path: Path) -> int | None:
    d = _arch_dir(path)
    try:
        return os.open(d, os.O_RDONLY | os.O_DIRECTORY) if d else None
    except OSError:
        return None


@contextlib.contextmanager
def picking(*paths: Path | str) -> Iterator[None]:
    """:func:`using`, for who picks images and kernels at *paths* before
    anything on disk says that they are used: builds keep them too."""
    dirs = {
        d
        for p in paths
        for q in (os.path.abspath(p), os.path.realpath(p))
        if (d := _arch_dir(Path(q))) is not None and d.is_dir()
    }
    with contextlib.ExitStack() as held:
        for d in sorted(dirs):
            held.enter_context(using(d))
            fd = _open_dir(d)
            if fd is not None:
                held.callback(os.close, fd)
                with contextlib.suppress(OSError):  # has no flock
                    # A build holds it only while it removes files.
                    fcntl.flock(fd, fcntl.LOCK_SH)
        yield


@contextlib.contextmanager
def picked(path: Path) -> Iterator[bool]:
    """Whether someone is :func:`picking` where *path* is.  If not, who
    wants to waits."""
    with _at_once(_open_dir(path), path, "create no VM") as busy:
        yield busy is not None


def uses_artifacts(
    param: str,
    hold: Callable[[Path], contextlib.AbstractContextManager[None]] = using,
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Run the function under *hold* for its argument *param*: a path, or
    a TargetConfig, which stands for its output directory."""

    def wrap(fn: Callable[P, R]) -> Callable[P, R]:
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def locked(*args: P.args, **kwargs: P.kwargs) -> R:
            arg = sig.bind(*args, **kwargs).arguments[param]
            with hold(Path(getattr(arg, "output_dir", arg))):
                return fn(*args, **kwargs)

        return locked

    return wrap


@contextlib.contextmanager
def build_lock(out: Path) -> Iterator[None]:
    """Hold off other builds into the directory *out*, as for a build or
    to copy what is in it.  The lock sits beside it.

    One that root makes goes to the owner of the directory it is in, whose
    own builds could not open it otherwise.
    """
    lock = out.parent / f".{out.name}.lock"
    risk = f"do not start another build of {out}"
    fd = open_lock(lock, risk)
    if fd is None:
        yield
        return
    try:
        mine = os.fstat(fd)
        if os.geteuid() == mine.st_uid == 0 and mine.st_nlink == 1:
            st = out.parent.stat()
            os.fchown(fd, st.st_uid, st.st_gid)
        try:
            acquire(fd, fcntl.LOCK_EX, f"another build of {out}")
        except OSError as e:
            # A file system without flock.
            warn(lock, e, risk)
        yield
    finally:
        os.close(fd)
