"""The container that a module for an ltvm kernel is built in.

ZFS, MOFED's kmods, Lustre's DKMS packages, kfabric, shmrdma.ko and
ltvm_timewarp.ko are compiled outside the kernel's tree, against one that
ltvm built.  :func:`run` is the container of each: it takes a build slot,
it has a time limit, it is removed on a Ctrl-C or a kill, and it knows a
build that finished from one that podman on macOS lost in the middle.

Where the results are kept is module_dir's.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from . import build_budget, build_timeout, build_volumes
from .podman_run import _stderr_matches_cleanup_eof, run_podman_with_cleanup

log = logging.getLogger(__name__)

_TAIL_LINES = 20


class Ended(NamedTuple):
    """How a build ended."""

    # Why it failed, "" when it did not.
    why: str
    # How long it ran, without the wait for its slot.
    seconds: float


def run(
    kind: str,
    what: str,
    image: str,
    script: str,
    mounts: list[str],
    *,
    kernel: tuple[Path, str] | None = None,
    env: dict[str, str] | None = None,
    limit: int = build_timeout.MODULE,
    jobs: int | None = 1,
    wait: bool = True,
    show: bool = False,
    starting: Callable[[], None] = lambda: None,
) -> Ended:
    """Run *script* in *image* to build *what*, a *kind* for
    build_budget.slot.

    *mounts* are ``-v`` values.  *kernel* is a kernel build tree and where
    the container sees it, read only: on macOS through a copy on the
    podman machine's own disk (build_volumes).  A build of a few files is
    done before such a copy is, and has the tree among its *mounts*.

    *limit* is the seconds it may take unless the user set another.  *jobs*
    is 1 for a script whose make has no -j: with a share of the host it
    would keep other builds waiting for CPUs that it leaves idle.  None
    asks for a share.  *wait* is build_budget.slot's.

    With *show* the user sees what it prints; without, the reason for a
    failure has the end of it.  *starting* is called once the wait for the
    slot is over.
    """
    timeout = build_timeout.seconds(limit)
    cmd = ["podman", "run", "--rm", "--security-opt", "label=disable"]
    cmd += build_timeout.podman_args(timeout)
    for name, value in (env or {}).items():
        cmd += ["-e", f"{name}={value}"]
    if kernel is not None:
        tree, at = kernel
        source = build_volumes.kernel_tree_mount(tree, image)
        mounts = [f"{source}:{at}:ro", *mounts]
    with (
        tempfile.TemporaryDirectory(prefix="ltvm-built-") as done,
        tempfile.TemporaryFile() as output,
        # stderr: with `suite run` stdout carries only the run id.
        build_budget.slot(
            kind,
            what=what,
            want=jobs,
            wait=wait,
            out=None if show else sys.stderr,
        ) as slot,
    ):
        for mount in [*mounts, f"{done}:/ltvm-built"]:
            cmd += ["-v", mount]
        # The slot runs it under bash, and adds the entrypoint.
        cmd += [image, "-c", f"{script} && touch /ltvm-built/yes"]
        to: dict[str, Any] = {}
        if not show:
            to = {"stdout": output, "stderr": subprocess.STDOUT}
        starting()
        start = time.monotonic()
        r = slot.run(cmd, lambda argv: run_podman_with_cleanup(argv, **to))
        seconds = time.monotonic() - start
        if r.returncode == 0:
            return Ended("", seconds)
        output.seek(0)
        text = output.read().decode(errors="replace")
        eof = getattr(r, "cleanup_eof", False) or _stderr_matches_cleanup_eof(
            text
        )
        if eof and (Path(done) / "yes").exists():
            log.warning(
                "The %s build finished but podman cleanup exited %d with an "
                "EOF (macOS podman-machine socket drop); treating it as a "
                "success.",
                kind,
                r.returncode,
            )
            return Ended("", seconds)
        why = build_timeout.explain(timeout, seconds)
        if r.returncode == build_budget.OOM_EXIT:
            why = slot.out_of_memory()
    status = f"rc={r.returncode}" + (f": {why}" if why else "")
    lines = text.splitlines()[-_TAIL_LINES:]
    return Ended("\n".join([*lines, status]), seconds)
