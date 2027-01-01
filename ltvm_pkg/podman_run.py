"""Podman subprocess wrapper that cleans up after Ctrl-C, a kill, a lost
terminal and a podman that hangs.

Long-running `podman run ...` invocations (kernel build, Lustre
build, MOFED kmod build) used to orphan their containers and the
inner `make -j28` when the user hit Ctrl-C.  The Python wrapper
died; the container and its inner build kept running for minutes,
eating cores and occasionally leaving partial files in staging.

``run_podman_with_cleanup`` wraps :func:`subprocess.run` with two
additions:

  1. ``podman run`` gets a ``--cidfile`` injected so we know the
     container id even if we never got to read stdout.
  2. SIGINT / SIGTERM / SIGHUP received by the parent interrupt every
     process in the container, as a terminal's Ctrl-C would.  After
     ``_STOP_SECONDS``, or once the container has ended,
     ``podman rm -f`` removes it, with a final ``killpg(SIGKILL)``
     belt on the podman child's process group.

The child runs in its own session via ``preexec_fn=os.setsid`` so
the terminal's process-group SIGINT doesn't auto-kill it before
we've had a chance to tell podman to tear down the container
cleanly.
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

from . import build_timeout, interrupts

log = logging.getLogger(__name__)

# podman machine on macOS occasionally drops its socket while tearing
# down a container that `podman run --rm` was waiting on.  The inner
# workload exits 0, artifacts are on disk, and then podman's own
# removal / wait API call hits EOF and the outer command returns
# non-zero (126).  We detect that shape post-hoc and let the caller
# decide whether to treat it as success.
_CLEANUP_EOF_MARKERS = (
    re.compile(r"Removing container.*EOF", re.IGNORECASE),
    re.compile(r"wait for container.*EOF", re.IGNORECASE),
)


def _stderr_matches_cleanup_eof(stderr: str) -> bool:
    """True when *stderr* looks like a podman cleanup EOF symptom.

    Matches when the text contains 'EOF' alongside either
    'Removing container' or 'wait for container'.  Robust to minor
    message drift across podman versions.
    """
    if not stderr or "EOF" not in stderr:
        return False
    return any(m.search(stderr) for m in _CLEANUP_EOF_MARKERS)


# How long podman-run gets to exit once its container is removed.
_GRACE_SECONDS = 0.5

# How long podman gets to make a container that is no longer wanted.
_CREATE_SECONDS = 5

# How long an interrupted container gets to end by itself.  An
# interrupted make deletes the targets it was writing; one killed
# outright leaves them half written, and newer than their sources.
_STOP_SECONDS = 5

# PID 1 is a shell that ignores the signals podman can send it, so
# signal the rest.  The sleep ends early with the container.
_INTERRUPT_ALL = f"kill -s INT -- -1; sleep {_STOP_SECONDS}"


# Kernel kbuild's worst observed fd usage is ~4k; 64k is a generous
# ceiling that stays under the rootless RLIMIT_NOFILE hard cap.
_NOFILE_WANT = 65536


class EndMark(NamedTuple):
    """A file that a container's script leaves at its end.  With it a
    podman that failed afterwards (cleanup_eof) is told from one that lost
    the container in the middle; what a build leaves does not tell, as the
    files of the build before can still be there."""

    dir: Path

    @property
    def mount(self) -> str:
        return f"{self.dir}:/ltvm-built"

    def after(self, script: str) -> str:
        return f"{script} && touch /ltvm-built/yes"

    @property
    def reached(self) -> bool:
        return (self.dir / "yes").exists()


@contextlib.contextmanager
def end_mark() -> Iterator[EndMark]:
    with tempfile.TemporaryDirectory(prefix="ltvm-built-") as path:
        yield EndMark(Path(path))


def _nofile_limit() -> str:
    """Return the "soft:hard" --ulimit nofile value to pass to podman.

    Clamped to this process's own hard limit: crun cannot setrlimit
    above the limit it inherits, and asking for more fails the whole
    container with "OCI permission denied".
    """
    want = _NOFILE_WANT
    try:
        import resource

        hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
        if hard != resource.RLIM_INFINITY:
            want = min(want, hard)
    except (ImportError, OSError, ValueError):
        pass
    return f"{want}:{want}"


def run_podman_with_cleanup(
    cmd: list[str],
    *,
    check: bool = False,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """``subprocess.run``-style wrapper that kills the container on signal.

    Behaves like ``subprocess.run(cmd, check=check, **kwargs)`` in
    the happy path: stdout/stderr flow to the parent's terminal by
    default, the returncode is returned, and ``check=True`` still
    raises :class:`subprocess.CalledProcessError` on non-zero exit.

    The helper only modifies ``cmd`` when it starts with
    ``["podman", "run", ...]``.  Other ``podman`` subcommands
    (``build``, ``image exists``, ``save``, etc.) are passed
    through unchanged -- they're short-lived and Ctrl-C already
    DTRT for them.

    When a SIGINT, SIGTERM or SIGHUP arrives while the child is running
    or being started, or podman is still there some time after the
    ``--timeout`` in ``cmd`` (build_timeout.host_seconds), the helper:

      1. reads the cidfile, and waits for it a moment
      2. sends SIGINT to every process in the container and gives it
         up to ``_STOP_SECONDS`` to end (best-effort)
      3. runs ``podman rm -f --time 0 <cid>``
      4. if podman is still alive after ``_GRACE_SECONDS``:
         ``killpg(SIGKILL)`` on the podman process group
      5. removes the container if podman made it only then
      6. restores the previous signal handlers and re-raises
         :class:`KeyboardInterrupt` (for SIGINT) or exits the
         process (for SIGTERM and SIGHUP)

    Previous handlers are always restored on exit via ``finally``.

    Only the main thread can have a signal handler.  Called from
    another one (a suite queue's worker), the helper does steps 1 to 5
    when the process exits with the child still running, which is how a
    Ctrl-C or a SIGTERM of that process ends.

    ``cidfile`` note: podman refuses to start if ``--cidfile``
    points at an already-existing path, so we use
    :func:`tempfile.mkstemp` then immediately unlink the empty
    file before passing the path to podman.
    """
    is_podman_run = len(cmd) >= 2 and cmd[0] == "podman" and cmd[1] == "run"

    cidfile_path: Path | None = None
    own_pids = False
    final_cmd = cmd
    if is_podman_run:
        injected: list[str] = []
        if "--cidfile" not in cmd:
            fd, tmp = tempfile.mkstemp(prefix="ltvm-cidfile-")
            os.close(fd)
            # podman refuses to start when --cidfile already exists.
            os.unlink(tmp)
            cidfile_path = Path(tmp)
            injected += ["--cidfile", str(cidfile_path)]
        if not any(c == "--ulimit" or c.startswith("--ulimit=") for c in cmd):
            # Kernel kbuild opens thousands of file descriptors walking
            # Kconfig / generated headers; podman machine on macOS
            # defaults to ~1024 and the build aborts with "Too many
            # open files.  Stop.".  Keep the bump modest so it stays
            # within rootless podman's RLIMIT_NOFILE hard cap -- raising
            # beyond that fails with "OCI permission denied" (crun
            # can't setrlimit above the container's inherited hard
            # limit).  64k is ~16x the worst observed kbuild usage and
            # comfortably below the rootless cap on macOS machines --
            # but the code asked for 524288, which is exactly the hard
            # cap systemd commonly sets, leaving no margin, and more
            # than it on hosts that set less.  Ask for 64k, and never
            # for more than this process can actually pass on.
            injected += ["--ulimit", f"nofile={_nofile_limit()}"]
        if not any(c == "--pid" or c.startswith("--pid=") for c in cmd):
            # Whatever containers.conf says: _INTERRUPT_ALL in the
            # host's PID namespace would signal the user's session.
            injected += ["--pid", "private"]
            own_pids = True
        # A container writing into a group-shared artifacts tree must
        # leave what it makes group-writable (storage.py); podman's
        # own umask would not.
        try:
            from .storage import podman_share_args

            injected += podman_share_args(cmd)
        except Exception as e:  # noqa: BLE001
            log.debug("storage sharing check skipped: %s", e)
        if injected:
            final_cmd = [cmd[0], cmd[1], *injected, *cmd[2:]]

    # Child runs in its own session so the terminal's pgrp SIGINT
    # doesn't reach it before we've had a chance to ask podman to
    # tear the container down gracefully.
    popen_kwargs = dict(kwargs)
    popen_kwargs.setdefault("start_new_session", True)

    # Tee stderr into a bounded ring buffer so we can inspect it
    # post-hoc for the podman-machine cleanup-EOF symptom (exit 126
    # after the inner workload succeeded).  Only enabled when the
    # caller hasn't asked for their own stderr handling.
    tee_thread: threading.Thread | None = None
    tee_buffer: deque[str] | None = None
    if "stderr" not in popen_kwargs and "capture_output" not in popen_kwargs:
        popen_kwargs["stderr"] = subprocess.PIPE
        tee_buffer = deque(maxlen=200)

    proc: subprocess.Popen[Any] | None = None
    signal_received: list[int] = []
    torn_down = threading.Event()

    def _read_cid() -> str | None:
        if cidfile_path is None:
            return None
        try:
            text = cidfile_path.read_text().strip()
        except OSError:
            return None
        return text or None

    def _interrupt_container(cid: str) -> None:
        """Let the container's processes stop as on a terminal's Ctrl-C.

        Another Ctrl-C ends the wait: it reaches this podman too.
        """
        if not own_pids:
            return
        try:
            subprocess.run(
                ["podman", "exec", cid, "/bin/sh", "-c", _INTERRUPT_ALL],
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=_STOP_SECONDS + 5,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    def _force_remove_container(cid: str) -> None:
        """Tear the container down through podman's own database.

        ``podman rm -f`` sends SIGKILL to the container's PID 1 and
        waits for the runtime to tear down the namespace, so it works
        even when the podman-run process is already gone and our killpg
        reached no one.  The signal handler below explains why nothing
        else is relied on.
        """
        try:
            # --time 0 skips the default 10s stop-timeout: rm -f
            # SIGKILLs PID 1 itself, so there is no graceful shutdown
            # to wait on.
            subprocess.run(
                ["podman", "rm", "-f", "--volumes", "--time", "0", cid],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                # Another Ctrl-C must not reach this one.
                start_new_session=True,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    def _tear_down() -> None:
        torn_down.set()
        # podman writes the cid as soon as it has made the container.
        # Killed just before that, it could leave one that nothing names.
        cid = _read_cid()
        deadline = time.monotonic() + _CREATE_SECONDS
        while (
            not cid
            and cidfile_path is not None
            and (proc is None or proc.poll() is None)
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
            cid = _read_cid()
        if cid:
            _interrupt_container(cid)
            # `podman rm -f --time 0` is the only reliable cleanup:
            # conmon has typically daemonized into its own session by
            # the time we run, so `killpg` on our podman-run child
            # doesn't reach it; `podman kill --signal KILL` merely asks
            # conmon to SIGKILL PID 1, which can race with an in-flight
            # runc action and leave the container alive.  `rm -f` talks
            # to podman's own DB and forcibly tears everything down.
            _force_remove_container(cid)
        if proc is not None:
            deadline = time.monotonic() + _GRACE_SECONDS
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
        if not cid and (cid := _read_cid()):
            _force_remove_container(cid)

    def _handler(signum: int, _frame: object) -> None:
        # First signal wins; subsequent ones are swallowed here so a
        # double Ctrl-C doesn't interrupt our cleanup.
        if signal_received:
            return
        signal_received.append(signum)
        log.warning(
            "Received signal %s, tearing down container...",
            signum,
        )
        if signum == signal.SIGHUP:
            interrupts.outlive_terminal()
        # Without a process it came while podman was being started, and
        # is acted on below, once that has returned.
        if proc is not None and not torn_down.is_set():
            _tear_down()

    def _at_exit() -> None:
        # Another Ctrl-C must not cut it short: this is the last chance.
        interrupts.ignore()
        _tear_down()

    previous: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for s in interrupts.SIGNALS:
            # nohup asks that a hangup be ignored
            if s != signal.SIGHUP or signal.getsignal(s) != signal.SIG_IGN:
                previous[s] = signal.signal(s, _handler)
    else:
        atexit.register(_at_exit)
    try:
        proc = subprocess.Popen(final_cmd, **popen_kwargs)
        if signal_received and not torn_down.is_set():
            _tear_down()
        proc_stderr = getattr(proc, "stderr", None)
        if tee_buffer is not None and proc_stderr is not None:
            tee_thread = threading.Thread(
                target=_tee_stderr,
                args=(proc_stderr, sys.stderr, tee_buffer),
                daemon=True,
            )
            tee_thread.start()
        try:
            limit = build_timeout.host_seconds(cmd)
            returncode = proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            log.warning("podman is still there after %d s, stopping it", limit)
            if not torn_down.is_set():
                _tear_down()
            returncode = proc.wait()
        except KeyboardInterrupt:
            # Shouldn't happen -- our handler catches SIGINT -- but
            # cover the race where the handler hasn't been installed
            # yet.  Same cleanup path.
            _handler(signal.SIGINT, None)
            returncode = proc.wait()
        if tee_thread is not None:
            tee_thread.join(timeout=1.0)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        atexit.unregister(_at_exit)
        if cidfile_path is not None:
            try:
                cidfile_path.unlink()
            except OSError:
                pass

    if signal_received:
        sig = signal_received[0]
        if sig == signal.SIGINT:
            raise KeyboardInterrupt()
        # Propagate the others by exiting with the conventional code.
        # 128 + signum matches what the shell reports.
        raise SystemExit(128 + sig)

    tail_stderr = "".join(tee_buffer) if tee_buffer is not None else ""
    cleanup_eof = returncode != 0 and _stderr_matches_cleanup_eof(tail_stderr)

    # cleanup_eof suppresses check=True's CalledProcessError -- callers
    # must inspect `result.cleanup_eof` and verify expected artifacts
    # exist before treating it as success.
    if check and returncode != 0 and not cleanup_eof:
        err = subprocess.CalledProcessError(returncode, final_cmd)
        err.stderr = tail_stderr
        raise err

    result = subprocess.CompletedProcess(
        args=final_cmd,
        returncode=returncode,
        stdout=None,
        stderr=tail_stderr if tee_buffer is not None else None,
    )
    result.cleanup_eof = cleanup_eof  # type: ignore[attr-defined]
    return result


def _tee_stderr(
    src: Any,
    dst: Any,
    ring: deque[str],
) -> None:
    """Copy *src* to *dst* while recording lines into *ring*."""
    try:
        for raw in iter(src.readline, b""):
            try:
                line = raw.decode("utf-8", errors="replace")
            except AttributeError:
                line = raw
            ring.append(line)
            try:
                dst.write(line)
                dst.flush()
            except (OSError, ValueError):
                pass
    except (OSError, ValueError):
        pass
    finally:
        try:
            src.close()
        except OSError:
            pass


def _any_foreign_owned(root: Path) -> bool:
    """True when anything under *root*, itself included, is not ours."""
    uid = os.geteuid()
    try:
        if os.lstat(root).st_uid != uid:
            return True
    except OSError:
        return False
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            try:
                if os.lstat(os.path.join(dirpath, name)).st_uid != uid:
                    return True
            except OSError:
                pass
    return False


def reclaim_ownership(root: Path) -> None:
    """Hand back what a rootless container left owned by a subuid.

    Container root is the invoking user, but a file it writes with
    another owner, as tar and ``rsync -a`` do when they keep a source
    tarball's uid, lands owned by one of the user's subordinate uids,
    and the user can then not delete entries in its directories.
    Inside ``podman unshare`` the user is uid 0, those files have their
    container uids, and other users' files are the overflow uid 65534.
    """
    # Read through a local: mypy treats a bare sys.platform test as
    # fixed for the platform it checks on, and on macOS calls the rest
    # of this function unreachable.
    host = sys.platform
    if host != "linux" or os.geteuid() == 0:
        return
    if not _any_foreign_owned(root):
        return
    cmd = [
        "podman",
        "unshare",
        "find",
        os.path.abspath(root),
        "!",
        "-uid",
        "0",
        "!",
        "-uid",
        "65534",
        "-exec",
        "chown",
        "-h",
        "0:0",
        "{}",
        "+",
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
    except OSError as e:
        log.warning("Could not reclaim ownership under %s: %s", root, e)
        return
    if r.returncode != 0:
        log.warning(
            "Could not reclaim ownership under %s: %s", root, r.stderr.strip()
        )


def _walk_all(root: Path) -> Iterator[tuple[str, str]]:
    """(parent, path) for *root* and everything under it, top down."""
    top = os.path.abspath(root)
    yield os.path.dirname(top), top
    for dirpath, dirnames, filenames in os.walk(top):
        for name in dirnames + filenames:
            yield dirpath, os.path.join(dirpath, name)


@contextlib.contextmanager
def mapped_group(root: Path) -> Iterator[None]:
    """Give *root* the user's own group for a rootless container's run.

    Rootless podman maps only the user's primary gid (to 0) and the
    subgids, so in a setgid tree shared with another group (sookie's
    ltvm, gid 1002) every file a container creates takes a gid the
    container sees as 65534.  The kernel refuses chown of an inode whose
    gid is unmapped, so ``rsync -a`` keeping a tarball's owners failed
    with EPERM on each of ~89000 files.  The shared group cannot be
    mapped in: newgidmap allows only the subgid ranges and the user's
    own gid.

    So for the run, every entry under *root* gets the user's gid and
    the directories lose setgid; afterwards each entry still the same
    inode gets back its group and setgid bit, and one created meanwhile
    gets what a setgid parent would have given it.  Call
    ``reclaim_ownership`` inside, so that the restore owns what it
    changes.  Nothing is done unless something under *root* needs it.
    """
    host = sys.platform
    if host != "linux" or os.geteuid() == 0:
        yield
        return
    gid = os.getegid()
    saved: dict[str, tuple[int, int, bool]] = {}
    needed = False
    for _, path in _walk_all(root):
        try:
            st = os.lstat(path)
        except OSError:
            continue
        setgid = stat.S_ISDIR(st.st_mode) and bool(st.st_mode & stat.S_ISGID)
        saved[path] = (st.st_ino, st.st_gid, setgid)
        needed = needed or setgid or st.st_gid != gid
    if not needed:
        yield
        return
    log.info("Giving %s group %d for the container's run", root, gid)
    failed = 0
    for path, (_, old_gid, setgid) in saved.items():
        try:
            if old_gid != gid:
                os.lchown(path, -1, gid)
            if setgid:
                os.chmod(path, os.lstat(path).st_mode & ~stat.S_ISGID & 0o7777)
        except OSError:
            failed += 1
    if failed:
        log.warning(
            "Could not change the group of %d entries under %s; a chown "
            "in the container may fail on them",
            failed,
            root,
        )
    try:
        yield
    finally:
        _restore_group(root, saved)


def _restore_group(root: Path, saved: dict[str, tuple[int, int, bool]]) -> None:
    """Undo ``mapped_group``, as a setgid tree would have it."""
    # Directory -> (gid, setgid) as restored, for its new children.
    state: dict[str, tuple[int, bool]] = {}
    failed = 0
    for parent, path in _walk_all(root):
        try:
            st = os.lstat(path)
        except OSError:
            continue
        rec = saved.get(path)
        if rec is not None and rec[0] == st.st_ino:
            want_gid, setgid = rec[1], rec[2]
        elif parent in state and state[parent][1]:
            want_gid = state[parent][0]
            setgid = stat.S_ISDIR(st.st_mode)
        else:
            want_gid, setgid = st.st_gid, False
        if stat.S_ISDIR(st.st_mode):
            state[path] = (want_gid, setgid)
        try:
            if st.st_gid != want_gid:
                os.lchown(path, -1, want_gid)
            if setgid:
                os.chmod(path, (os.lstat(path).st_mode | stat.S_ISGID) & 0o7777)
        except OSError:
            failed += 1
    if failed:
        log.warning(
            "Could not give back the shared group of %d entries under %s",
            failed,
            root,
        )


def rmtree(path: Path) -> None:
    """shutil.rmtree, reclaiming subuid-owned entries when refused.

    Directories the user owns but cannot write (a dnf --installroot
    makes its / 0555) are given u+rwx first.
    """
    try:
        shutil.rmtree(path)
    except PermissionError:
        reclaim_ownership(path)
        for d, _, _ in os.walk(path):
            with contextlib.suppress(OSError):
                mode = stat.S_IMODE(os.lstat(d).st_mode)
                if mode & 0o700 != 0o700:
                    os.chmod(d, mode | 0o700)
        shutil.rmtree(path)
