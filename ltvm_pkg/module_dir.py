"""Where the modules that ltvm builds against a kernel are kept.

ZFS, MOFED's kmods, kfabric and shmrdma.ko are built outside the kernel's
tree, for one build of one kernel.  Each has a :class:`ModuleDir`, which
says where a build of it is, whether that one can be used, and who may
build a new one there:

    artifacts/<target>/<arch>/kernels/<kver>/<kind>/...    shared
    $XDG_CACHE_HOME/ltvm/<kind>/<target>/<arch>/<kver>/... this user's

Only the owner of the kernel artifact builds into the shared one, and it
is used only while nobody else could have written it.  Anyone else builds
their own, unless the shared one is up to date.

A directory is complete once it has a meta.json, which is written last.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import kernel_fit
from .artifact_lock import build_lock
from .paths import load_meta_safe, user_cache_root

if TYPE_CHECKING:
    from .target_config import TargetConfig

META = "meta.json"

# The first directory of each kind, which is its alone.  `ltvm clean
# --user-zfs` goes through those in the user's cache.
KINDS = ("zfs", "mofed-kmods", "lnds", "shmrdma")


def shared_dir(tc: TargetConfig, kernel: str | None, *path: str) -> Path:
    """The directory *path*, of one of KINDS, in the kernel's artifact."""
    return tc.kernel_output_dir(kernel).joinpath(*path)


def user_dir(tc: TargetConfig, kernel: str | None, *path: str) -> Path:
    """The same for a user who may not build into the artifact."""
    kind, *rest = path
    kver = tc.kernel_output_dir(kernel).name
    return user_cache_root().joinpath(kind, tc.name, str(tc.arch), kver, *rest)


@dataclass(frozen=True)
class ModuleDir:
    """One module, or set of them, built for *kernel*."""

    # What messages call it.
    what: str
    tc: TargetConfig
    kernel: str | None
    # Its directory in the kernel's: one of KINDS, and what tells two
    # builds of that kind apart, such as the ZFS version.
    path: tuple[str, ...]
    # The digest of all that goes into the build, which meta.json records.
    input_hash: str
    # Whether a directory has the files that its users read: a build that
    # failed can leave a matching meta.json over none.
    complete: Callable[[Path], bool]
    # Whether the shared one is refused when somebody else could have
    # written it.
    checked: bool = True
    # Whether its owner goes on with a shared one that others could write,
    # once they no longer can.  Otherwise it is built again.
    adopt: bool = False
    # A file as old as the build, for a kind whose meta.json has not
    # always said which build of the kernel it is for.
    dated_by: str | None = None

    def __post_init__(self) -> None:
        assert self.path[0] in KINDS

    @property
    def kdir(self) -> Path:
        return self.tc.kernel_output_dir(self.kernel)

    @property
    def shared(self) -> Path:
        return shared_dir(self.tc, self.kernel, *self.path)

    @property
    def user(self) -> Path:
        return user_dir(self.tc, self.kernel, *self.path)

    def fresh(self, d: Path) -> bool:
        """Whether *d* has a finished build for the kernel as it is now."""
        meta = load_meta_safe(d / META)
        if not isinstance(meta, dict):
            return False
        if meta.get("input_hash") != self.input_hash or not self.complete(d):
            return False
        built = (d / self.dated_by).stat().st_mtime if self.dated_by else None
        return not kernel_fit.mismatch(meta, self.kdir, built=built)

    def find(self) -> Path | None:
        """An up to date build: the shared one, else this user's."""
        if self.fresh(self.shared):
            why = self._refused(self.shared)
            if why is None:
                return self.shared
            _say(
                f"warning: ignoring the shared {self.what} in {self.shared}: {why}"
            )
        return self.user if self.fresh(self.user) else None

    def build(
        self, make: Callable[[Path], dict[str, Any]], *, force: bool = False
    ) -> Path:
        """An up to date build, by *make* if there is none or with *force*.

        *make* builds into the directory it is given, which may hold an
        older build, and returns what meta.json is to record of it.  It
        calls :func:`unfinish` before it changes what that build left.
        """
        ours = may_build(self.shared, self.kdir)
        if ours and self.fresh(self.shared) and self._refused(self.shared):
            # Older versions of ltvm left what they built with sudo root's.
            with contextlib.suppress(OSError), build_lock(self.shared):
                make_trusted(self.shared, self.kdir, modes=self.adopt)
        if not force and (found := self.find()):
            return found
        if ours:
            try:
                return self._build_in(self.shared, make, force)
            except OSError as e:
                if not (
                    isinstance(e, PermissionError) or e.errno == errno.EROFS
                ):
                    raise
                why = f"cannot build in {self.shared} ({e})"
        else:
            why = f"{self.kdir} belongs to another user"
        _say(f"  {self.what}: {why}; building into {self.user}")
        return self._build_in(self.user, make, force)

    def _build_in(
        self, out: Path, make: Callable[[Path], dict[str, Any]], force: bool
    ) -> Path:
        # Before the build: the kernel cannot change during it, but a
        # record must not claim more than the build was given.
        marks = kernel_fit.marks(self.kdir)
        with build_lock(out):
            refused = self._refused(out)
            # The build this one waited for may have done the work.
            if not force and not refused and self.fresh(out):
                return out
            if refused and out.exists():
                # Anything left of another owner's would keep the new
                # build from being used as well.
                shutil.rmtree(out)
            try:
                out.mkdir(parents=True, exist_ok=True)
                record = make(out)
                write_meta(
                    out, {**record, "input_hash": self.input_hash, **marks}
                )
            finally:
                # Also after a build that failed: what it left must not be
                # writable to the group, or root's.
                shared = out == self.shared
                make_trusted(
                    out, self.kdir if shared else user_cache_root().parent
                )
        return out

    def _refused(self, d: Path) -> str | None:
        if d != self.shared or not self.checked:
            return None
        return untrusted(d, self.kdir)


def unfinish(d: Path) -> None:
    """Make *d* hold no finished build, before its files change: one that
    is then cut short must not have a meta.json that vouches for it."""
    (d / META).unlink(missing_ok=True)


def write_meta(d: Path, record: dict[str, Any]) -> None:
    fd, tmp = tempfile.mkstemp(dir=d, prefix=f".{META}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(record, indent=2) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, d / META)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _say(msg: str) -> None:
    print(msg, file=sys.stderr)


def untrusted(out_dir: Path, kdir: Path) -> str | None:
    """Why a build in the shared artifacts must not be used, or None.

    It has to belong to the kernel artifact's owner and be writable by
    nobody the kernel dir itself does not let write: otherwise another
    user of a shared host built or can rewrite the modules everyone
    else would load.
    """
    try:
        kst = kdir.stat()
    except OSError as e:
        return f"cannot stat {kdir}: {e}"
    extra = ~kst.st_mode & 0o022

    def entries() -> Iterator[Path]:
        yield out_dir.parent
        for dirpath, _dirnames, filenames in os.walk(out_dir):
            yield Path(dirpath)
            for f in filenames:
                yield Path(dirpath) / f

    for p in entries():
        try:
            st = p.lstat()
        except OSError:
            continue
        if st.st_uid != kst.st_uid:
            return (
                f"{p} is not owned by the artifacts' owner (uid {kst.st_uid})"
            )
        if not stat.S_ISLNK(st.st_mode) and st.st_mode & extra:
            return f"{p} is writable by group or others"
    return None


def may_build(shared_dir: Path, kdir: Path) -> bool:
    """May this user build into ``shared_dir``?

    Only the kernel artifact's owner (or root) does, and only over a
    directory it owns.  access() is not the test: on a shared host
    a directory can be group-writable through a default ACL, and a
    group member building there would then own what every other user
    loads.
    """
    euid = os.geteuid()
    if euid == 0:
        # It hands over what it builds (make_trusted), which is no use
        # in a directory of somebody else's.
        try:
            st = shared_dir.parent.lstat()
        except FileNotFoundError:
            return True
        return stat.S_ISDIR(st.st_mode) and st.st_uid in (
            0,
            kdir.stat().st_uid,
        )
    for p in (kdir, shared_dir.parent, shared_dir):
        try:
            st = p.lstat()
        except FileNotFoundError:
            continue
        if st.st_uid != euid or stat.S_ISLNK(st.st_mode):
            return False
    return True


def make_trusted(out_dir: Path, like: Path, *, modes: bool = True) -> None:
    """Give the build in ``out_dir``, whose lock the caller holds, what
    :func:`untrusted` asks for: the owner of ``like``, a directory above
    it (the kernel's, or the one the user's cache is in), and no
    group/other write bits that ``like`` lacks.

    Under sudo all that a build makes is root's, and so are the
    directories it had to create.  Only root's files change hands: one
    that another user put there stays that user's, and untrusted.  The
    other versions beside it are left alone, and so is a file with a
    second name, which may be another store's: it stays untrusted, and
    the next build replaces it.

    A kernel artifact that other users may only read keeps its modules
    that way too.  The directories a build creates would otherwise take the
    shared tree's default ACL (group rwx on a multi-user host), letting
    any group member rewrite modules every other user then loads.
    ``modes=False`` leaves the bits, and with them the sign that others
    could have written an old build.
    """
    st = like.stat()
    strip = ~st.st_mode & 0o022 if modes else 0
    owner = (st.st_uid, st.st_gid) if os.geteuid() == 0 != st.st_uid else None

    def fix(name: str, fd: int) -> None:
        # By directory fd: the new owner can move what was already handed
        # over, and a path could lead out of the tree by then.  NFS may
        # not let root give files away.
        with contextlib.suppress(OSError):
            f = os.lstat(name, dir_fd=fd)
            if not stat.S_ISDIR(f.st_mode) and f.st_nlink > 1:
                return
            if f.st_mode & strip and not stat.S_ISLNK(f.st_mode):
                os.chmod(name, f.st_mode & 0o7777 & ~strip, dir_fd=fd)
            if owner and f.st_uid == 0:
                os.chown(name, *owner, dir_fd=fd, follow_symlinks=False)

    made = [(p, ".") for p in out_dir.parents if like in p.parents]
    for d, name in [*made, (out_dir.parent, f".{out_dir.name}.lock")]:
        with contextlib.suppress(OSError):
            dir_fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fix(name, dir_fd)
            finally:
                os.close(dir_fd)
    with contextlib.suppress(FileNotFoundError):  # the build failed early
        for _path, _dirnames, filenames, dir_fd in os.fwalk(out_dir):
            for name in (".", *filenames):
                fix(name, dir_fd)
