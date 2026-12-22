"""What keeps ltvm's own podman commands off each other in one image store.

``podman build`` looks for a cached layer before each step: it lists the
images in the store, then reads each one's top layer.  An image removed
between the two fails the build::

    Error: checking if cached image exists from a previous build:
    getting top layer info: layer not known

`ltvm build release` runs several builds at once, and each removes the
images it has replaced.  So a lock per user and store is held shared
around ``podman build`` and ``podman load`` (:func:`building`), and
exclusive around removals (:func:`removing`).  A removal does not wait
for a build: what it would have removed goes on a list beside the lock
(:func:`update_pending`), which the next removal and `ltvm clean` take up
(podman_gc).

The lock file is named for podman's graph root, so runs with storage of
their own (CONTAINERS_STORAGE_CONF) do not hold each other off.  When
podman does not say where that is, the answer it last gave in the same
environment stands; without one this process removes nothing.  The lock
is in the state directory, so processes with different HOME or
XDG_STATE_HOME do not share it.

Order: the last of ltvm's locks (artifact_lock lists the others).  Its
holder runs podman, takes only the list's own lock, held for the moment it
is read or written, and waits for no other ltvm process.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

from . import artifact_lock

# Only podman's own words: a build that failed for another reason would
# fail again, after as long.
LAYER_RACE = (
    "checking if cached image exists from a previous build: "
    "getting top layer info: layer not known"
)
BUSY = (
    "another ltvm is building, loading or removing podman images; try again "
    "once it is done"
)
UNKNOWN = "podman info does not say which image store this is; try again"
_RISK = "podman builds may fail if images are removed"
# What podman's choice of a store follows, besides every CONTAINERS_*.
_ENV = (
    "HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "CONTAINER_HOST",
    "CONTAINER_CONNECTION",
)


def _dir() -> Path:
    from .host_uninstall import state_dir

    return state_dir() / "podman"


def _digest(name: str) -> str:
    return hashlib.sha256(os.fsencode(name)).hexdigest()[:16]


def _replace(path: Path, text: str) -> None:
    """Write *path* whole, or leave it as it was."""
    tmp = path.with_name(
        f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp"
    )
    try:
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(os.fsencode(text))
            os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _saved(path: Path) -> str | None:
    try:
        return os.fsdecode(path.read_bytes()) or None
    except OSError:
        return None


@functools.cache
def _graph_root(*env: tuple[str, str]) -> str | None:
    """podman's graph root in the environment *env*, or None when podman
    does not say and never has.  A guess would name another lock."""
    from .release_build import ask_podman_store

    saved = _dir() / f"{_digest(repr((os.geteuid(), env)))}.root"
    last = _saved(saved)
    try:
        root = ask_podman_store()
    except RuntimeError as e:
        if last is None:
            print(
                f"warning: {e}, so ltvm cannot tell which image store this "
                f"is: it removes no podman images, and {_RISK} meanwhile",
                file=sys.stderr,
            )
        return last
    # Not on this host: the podman machine, or a remote service.
    name = "remote" if root is None else str(root.resolve())
    if name != last:
        _replace(saved, name)
    return name


def lock_path() -> Path | None:
    """The lock file for the store podman uses in this environment, or
    None when podman does not say which that is."""
    name = _graph_root(
        *sorted(
            (k, v)
            for k, v in os.environ.items()
            if k in _ENV or k.startswith("CONTAINERS_")
        )
    )
    if name is None:
        return None
    if name == "remote":
        host = [os.environ.get(v) for v in _ENV if v.startswith("CONTAINER_")]
        name = f"remote {host}"
    return _dir() / f"{_digest(name)}.lock"


@contextlib.contextmanager
def building() -> Iterator[None]:
    """Hold off image removals while podman reads the store's layers."""
    from .host_setup import hold_podman_usage

    hold_podman_usage()
    path = lock_path()
    if path is None:
        yield
        return
    fd = artifact_lock.open_lock(path, _RISK, shared=False)
    if fd is None:
        yield
        return
    try:
        try:
            artifact_lock.acquire(
                fd, fcntl.LOCK_SH, "ltvm to finish removing podman images"
            )
        except OSError as e:
            artifact_lock.warn(path, e, _RISK)
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def removing() -> Iterator[str | None]:
    """Hold off builds while an image is removed.  Yields, at once, why
    nothing may be removed now, or None when it may.  Take it for one
    image at a time: podman can need minutes for each."""
    from .host_setup import hold_podman_usage

    hold_podman_usage()
    path = lock_path()
    if path is None:
        yield UNKNOWN
        return
    fd = artifact_lock.open_lock(path, _RISK, shared=False)
    if fd is None:
        yield None
        return
    why_not = None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            why_not = BUSY
        except OSError as e:
            artifact_lock.warn(path, e, _RISK)
        yield why_not
    finally:
        os.close(fd)
        if why_not is None:
            # A build that waited has to wake up to take the lock; the
            # next removal would be there first.
            time.sleep(0.05)


def update_pending(
    add: Iterable[str] = (), drop: Iterable[str] = ()
) -> list[str]:
    """The images still to be removed from this store, by tag or id, with
    *add* put on the list and *drop* taken off.  Empty when podman does
    not say which store this is."""
    add, gone = list(add), set(drop)
    lock = lock_path()
    if lock is None:
        return []
    path = lock.with_suffix(".pending")
    if not add and not path.exists():
        return []
    # Not the list itself, which is replaced.
    fd = artifact_lock.open_lock(path.with_suffix(".pending.lock"), _RISK)
    try:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_EX)
        old = (_saved(path) or "").split()
        new = [r for r in dict.fromkeys([*old, *add]) if r not in gone]
        # A list that cannot be written still gets its images removed now,
        # if nothing holds that off.
        if new != old and fd is not None:
            _replace(path, "".join(f"{r}\n" for r in new))
    finally:
        if fd is not None:
            os.close(fd)
    return new


def any_pending() -> bool:
    """Is an image of any store still to be removed?  Asks no podman."""
    return any(_saved(p) for p in _dir().glob("*.pending"))


def _tee(fd: int, tail: bytearray) -> None:
    """Copy *fd* to stderr until it closes, keeping its end in *tail*."""
    with os.fdopen(fd, "rb", buffering=0) as src:
        while data := src.read(65536):
            tail += data
            del tail[:-8192]
            with contextlib.suppress(OSError):
                while data:
                    data = data[os.write(2, data) :]


def build(run: Callable[..., Any], cmd: list[str], **kwargs: Any) -> Any:
    """``run(cmd, **kwargs)``, a ``podman build`` whose failure raises
    CalledProcessError, with image removals held off.  Runs it once more
    if it lost a layer all the same: other podman commands take no lock.
    """
    with building():
        tail = bytearray()
        r, w = os.pipe()
        tee = threading.Thread(target=_tee, args=(r, tail), daemon=True)
        tee.start()
        try:
            return run(cmd, stderr=w, **kwargs)
        except subprocess.CalledProcessError:
            os.close(w)
            w = -1
            tee.join(5)
            if LAYER_RACE.encode() not in tail:
                raise
        finally:
            if w >= 0:
                os.close(w)
            # What a RUN step left behind may still hold the pipe.
            tee.join(5)
        print(
            "podman build lost a cached layer (an image was removed while it "
            "looked for one); running it once more",
            file=sys.stderr,
            flush=True,
        )
        return run(cmd, **kwargs)
