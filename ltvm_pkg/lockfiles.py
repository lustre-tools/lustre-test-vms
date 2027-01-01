"""Files that ltvm processes coordinate by with flock.

``Held`` is a small JSON file whose process holds the lock on it while
it lives: a build slot (build_budget), a queue, a wait or a place in
line (queue_share, host_wait), a cluster's room (launch_hold), a disk
reservation (disk_reserve).  The kernel drops the lock with the process
however it ends, so a file whose lock can be taken is a dead process's,
which is how ``scan`` tells.

The files lie in a directory every user of the host shares
(``shared_dir``), and older ltvm processes read and write them too:

- Nothing is opened through a link, which another user may have planted.
- Every user can read a file, whatever its maker's umask.
- A file gets its name only once it is locked and written, so nobody
  takes a new one for a dead process's, or finds it empty.
- It is rewritten in place: a rename would leave the lock on the old
  inode.  A reader may then find half of it, and takes that for a file
  it cannot read; one that must not holds a lock its writers hold too
  (build slots, disk reservations).

``flocked`` holds a lock for a block of code, ``lock_file`` one in the
VM directory.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import getpass
import itertools
import json
import os
import stat
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .priv import ensure_lock_file, sudo_run

_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
# The most of a file that is read: a big cluster's names each node.
MAX_BYTES = 1 << 20
# A file still under its hidden name when this old was left by a killed
# process.
LEFTOVER_SECONDS = 60


# -- locks held for a block ----------------------------------------------


def _let_go(fd: int) -> None:
    # A child forked by another thread has a copy of fd until it execs,
    # and closing this one alone would leave it the lock.
    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


@contextlib.contextmanager
def flocked(
    fd: int, op: int = fcntl.LOCK_EX, *, waiting: str = ""
) -> Iterator[None]:
    """Take the flock on *fd*, saying *waiting* when another has it, hold
    it, and close *fd* after."""
    try:
        try:
            fcntl.flock(fd, op | fcntl.LOCK_NB if waiting else op)
        except BlockingIOError:
            print(waiting, file=sys.stderr, flush=True)
            fcntl.flock(fd, op)
        yield
    finally:
        _let_go(fd)


@contextlib.contextmanager
def lock_file(
    path: Path, op: int = fcntl.LOCK_EX, *, noninteractive: bool = False
) -> Iterator[None]:
    """Hold the flock on *path* in the VM directory, which root may own:
    it is made there for every user to lock (priv.ensure_lock_file).

    The one who holds it may remove the file.  Who waited for it then has
    the lock on a file nobody else will find, and starts again.
    """
    while True:
        ensure_lock_file(path, noninteractive=noninteractive)
        # Read only: it may be another user's, and flock asks for no more.
        try:
            # It may have been removed since.
            fd = os.open(path, _READ | os.O_CREAT, 0o666)
        except PermissionError:
            # fs.protected_regular: another user's, and there all the same.
            fd = os.open(path, _READ)
        with flocked(fd, op):
            if _is_at(fd, path):
                yield
                return


def _is_at(fd: int, path: Path) -> bool:
    """Whether *path* is still the file open as *fd*."""
    try:
        return os.path.samestat(os.fstat(fd), path.lstat())
    except FileNotFoundError:
        return False


def remove_held(path: Path) -> None:
    """Remove a lock file whose lock this process holds.

    One that only root can remove, and sudo asks for a password, stays
    for `ltvm doctor --fix`: it does no harm.
    """
    with contextlib.suppress(OSError):
        try:
            path.unlink(missing_ok=True)
        except PermissionError:
            sudo_run(
                ["rm", "-f", str(path)],
                check=False,
                quiet=True,
                noninteractive=True,
            )


def _taken(fd: int, op: int = fcntl.LOCK_SH) -> bool:
    """Whether someone else has *fd*'s file locked.  Without an answer
    (ENOLCK) it counts as locked: nothing is removed on a guess."""
    try:
        fcntl.flock(fd, op | fcntl.LOCK_NB)
    except OSError:
        return True
    return False


def is_locked(
    path: Path, op: int = fcntl.LOCK_SH, *, unknown: bool = False
) -> bool:
    """Whether a live process has *path* locked, or with LOCK_EX as *op*
    whether one has it locked shared or not.  *unknown* is the answer for
    a file that is there and cannot be opened."""
    try:
        fd = os.open(path, _READ)
    except FileNotFoundError:
        return False
    except OSError:
        return unknown
    try:
        return _taken(fd, op)
    finally:
        os.close(fd)


# -- the shared directory ------------------------------------------------


def _unusable(path: Path) -> str:
    """Why *path* cannot serve as a shared directory, or empty."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.mkdir(mode=0o700)
            # World-writable, and sticky so nobody can remove another
            # user's files.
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


@functools.cache
def shared_dir(want: Path, name: str) -> tuple[Path, str]:
    """*want*, made for every user of the host when it is missing; or,
    when it cannot be used, *name* in this user's cache and why."""
    why = _unusable(want)
    if not why:
        return want, ""
    from .host_uninstall import cache_dir

    own = cache_dir() / name
    own.mkdir(parents=True, exist_ok=True)
    return own, why


def open_shared(path: Path, flags: int = os.O_RDONLY, mode: int = 0o644) -> int:
    """Open *path* in a shared directory, not through a link, making it
    with *mode* when it is missing; with O_EXCL it has to be.

    Never O_CREAT an existing file: with fs.protected_regular that fails
    in a sticky world-writable directory for a file another user created.
    """
    flags |= os.O_NOFOLLOW | os.O_CLOEXEC
    while True:
        if not flags & os.O_EXCL:
            try:
                fd = os.open(path, flags)
                break
            except FileNotFoundError:
                pass
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, mode)
            break
        except FileExistsError:
            if flags & os.O_EXCL:
                raise
    # The umask took some of the mode.  A second link may be one another
    # user planted, to a file of this user's that is nobody else's.
    with contextlib.suppress(OSError):
        st = os.fstat(fd)
        if st.st_uid == os.getuid() and st.st_nlink == 1:
            os.fchmod(fd, mode)
    return fd


def user() -> str:
    """Who runs this process, for the others to read."""
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and os.getuid() == 0:
        return sudo_user
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return str(os.getuid())


# -- files held for a process's life -------------------------------------

_seq = itertools.count(1)


class Held:
    """A file *prefix*\\*.json in *directory* that this process holds the
    lock on until it closes it or ends.  Raises OSError, leaving no file,
    when it cannot be made."""

    def __init__(self, directory: Path, prefix: str, data: dict[str, Any]):
        name = (
            f"{prefix}{user()}-{os.getpid()}-{threading.get_ident()}-"
            f"{next(_seq)}.json"
        )
        self.path = directory / name
        new = directory / f".{name}"
        self.fd = open_shared(new, os.O_RDWR | os.O_EXCL)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX)
            self.write(data)
            new.rename(self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                new.unlink()
            os.close(self.fd)
            raise

    def write(self, data: dict[str, Any]) -> None:
        """Replace what the file says; nothing once it is closed."""
        if self.fd < 0:
            return
        text = json.dumps(data).encode()
        os.ftruncate(self.fd, 0)
        os.pwrite(self.fd, text, 0)

    def renew(self) -> None:
        """Say the holder still looks at what it waits for."""
        with contextlib.suppress(OSError):
            os.utime(self.fd)

    def close(self, *, keep: bool = False) -> None:
        """Let go of the file and remove it, or *keep* it as a dead
        process's for whoever scans with dead=True."""
        if self.fd < 0:
            return
        if not keep:
            with contextlib.suppress(OSError):
                self.path.unlink()
        _let_go(self.fd)
        self.fd = -1


@dataclass(frozen=True)
class File:
    path: Path
    held: bool  # its process lives
    renewed: float  # when its process last wrote or renewed it
    data: Any  # what it says, None when that cannot be read


def _read(fd: int) -> Any:
    try:
        return json.loads(os.read(fd, MAX_BYTES) or b"null")
    except (OSError, ValueError, RecursionError):
        return None


def scan(directory: Path, prefix: str, *, dead: bool = False) -> Iterator[File]:
    """The files *prefix*\\*.json in *directory* whose process lives, by
    name; this process's own too.  One that cannot be opened is skipped.
    A dead process's is removed when this user may, or with *dead* given
    as well, for the caller to remove or not."""
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return
    for name in names:
        new = name.startswith(f".{prefix}")
        if not ((new or name.startswith(prefix)) and name.endswith(".json")):
            continue
        path = directory / name
        try:
            fd = os.open(path, _READ)
        except OSError:
            continue
        try:
            file = File(path, _taken(fd), os.fstat(fd).st_mtime, _read(fd))
            if new:
                # Its maker may be about to lock it.
                left = time.time() - file.renewed > LEFTOVER_SECONDS
                gone = left and not file.held
            else:
                gone = not (file.held or dead)
            if gone:
                with contextlib.suppress(OSError):
                    path.unlink()
        finally:
            os.close(fd)
        if not (new or gone):
            yield file
