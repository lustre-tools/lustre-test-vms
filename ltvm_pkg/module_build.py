"""The container of a small kernel module that another command needs.

kfabric (``build lustre --lnds kfi``), shmrdma.ko (``build image``) and
ltvm_timewarp.ko (``suite run --timewarp``) are compiled against a kernel
on the way to something else.  :func:`run` is their container: it takes a
build slot, it is removed on a Ctrl-C or a kill, it has a time limit, and
what it prints is shown only when it fails.

The ZFS, MOFED and DKMS builds start theirs from the same parts
(build_budget, podman_run, build_timeout) and show what they print.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time

from . import build_budget, build_timeout
from .podman_run import run_podman_with_cleanup

_TAIL_LINES = 20


def run(
    what: str,
    kver: str,
    image: str,
    script: str,
    mounts: list[str],
    *,
    limit: int = build_timeout.MODULE,
    jobs: int | None = 1,
    wait: bool = True,
) -> str:
    """Run *script* in *image*; "" when it succeeds, else why it failed.

    *mounts* are ``-v`` values and *limit* the seconds it may take unless
    the user set another.  *jobs* is 1 for a script whose make has no -j:
    with a share of the host it would keep other builds waiting for CPUs
    that it leaves idle.  None asks for a share.  *wait* is
    build_budget.slot's.
    """
    timeout = build_timeout.seconds(limit)
    cmd = ["podman", "run", "--rm", "--security-opt", "label=disable"]
    cmd += build_timeout.podman_args(timeout)
    for mount in mounts:
        cmd += ["-v", mount]
    # The slot runs it under bash, and adds the entrypoint.
    cmd += [image, "-c", script]
    with (
        tempfile.TemporaryFile() as log,
        # stderr: with `suite run` stdout carries only the run id.
        build_budget.slot(
            what, what=kver, want=jobs, wait=wait, out=sys.stderr
        ) as slot,
    ):
        start = time.monotonic()
        r = slot.run(
            cmd,
            lambda argv: run_podman_with_cleanup(
                argv, stdout=log, stderr=subprocess.STDOUT
            ),
        )
        if r.returncode == 0:
            return ""
        why = build_timeout.explain(timeout, time.monotonic() - start)
        if r.returncode == build_budget.OOM_EXIT:
            why = slot.out_of_memory()
        log.seek(0)
        lines = log.read().decode(errors="replace").splitlines()
    lines = lines[-_TAIL_LINES:] + ([why] if why else [])
    return "\n".join(lines) or f"exit status {r.returncode}"
