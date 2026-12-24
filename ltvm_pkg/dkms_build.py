"""Lustre's modules built from its DKMS packages (``--dkms``).

A step at the end of a Lustre build: dkms-build-inner.sh makes the DKMS
packages from the same sources, has dkms build them for the target's
kernel, and puts the modules in the staging tree in place of the ones
make built.  Userspace, the test files and the test modules stay the
ordinary build's, as on a node that installs lustre and lustre-all-dkms.

With ZFS the package is lustre-all-dkms and ZFS's own modules come from
zfs-dkms.  They go into the Lustre staging, which a deploy ships over
the ZFS artifact, so that artifact is shared as before.
"""

from __future__ import annotations

import platform
import shutil
import tempfile
import time
from pathlib import Path

from . import build_budget, build_timeout
from .podman_run import run_podman_with_cleanup

INNER_SCRIPT = Path(__file__).parent / "dkms-build-inner.sh"
RESULT = ".ltvm-dkms"


def problem(os_family: str, arch: str) -> str | None:
    """Why a target cannot be built with --dkms, or None."""
    from .cross_compile import normalize_arch

    if os_family != "rhel":
        return (
            f"--dkms builds Lustre's DKMS RPMs, for RHEL family targets "
            f"only (this one is {os_family})"
        )
    host = normalize_arch(platform.machine())
    if normalize_arch(arch) != host:
        return f"--dkms cannot build for {arch} on a {host} host"
    return None


def parse_result(text: str) -> dict[str, object]:
    """The inner script's record of what it built."""
    out: dict[str, object] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key] = value.split() if key == "modules" else value
    return out


def build(
    lustre_tree: Path,
    build_tree: Path,
    staging: Path,
    *,
    container_tag: str,
    kver: str,
    enable_server: bool,
    zfs_src: Path | None,
    jobs: int | None,
    version: str | None = None,
) -> dict[str, object]:
    """Replace *staging*'s modules with DKMS built ones; what was built."""
    from .build_check import copy_tree

    if enable_server and zfs_src is None:
        raise RuntimeError("--dkms needs --zfs for a server build")
    module = "lustre-all" if enable_server else "lustre-client"
    result = staging / RESULT
    result.unlink(missing_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".dkms-", dir=staging.parent))
    timeout = build_timeout.seconds(build_timeout.LUSTRE)
    try:
        src = work / "src"
        copy_tree(lustre_tree, src, version)
        cmd = [
            "podman",
            "run",
            "--rm",
            "--security-opt",
            "label=disable",
            *build_timeout.podman_args(timeout),
            "-e",
            f"KVER={kver}",
            "-e",
            f"MODULE={module}",
            "-v",
            f"{INNER_SCRIPT}:/dkms-build-inner.sh:ro",
            "-v",
            f"{build_tree}:/kernel:ro",
            "-v",
            f"{src}:/lustre-src",
            "-v",
            f"{staging}:/staging",
            *(["-v", f"{zfs_src}:/zfs:ro"] if zfs_src else []),
            "--entrypoint",
            "bash",
            container_tag,
            "-c",
            "bash /dkms-build-inner.sh",
        ]
        print(f"--- Building the {module} modules with DKMS...", flush=True)
        with build_budget.slot(
            "lustre", what=f"{lustre_tree} (dkms)", want=jobs
        ) as slot:
            t0 = time.monotonic()
            r = slot.run(cmd, run_podman_with_cleanup)
        if r.returncode != 0:
            why = build_timeout.explain(timeout, time.monotonic() - t0)
            if r.returncode == build_budget.OOM_EXIT:
                why = slot.out_of_memory()
            raise RuntimeError(
                f"DKMS build failed (rc={r.returncode})"
                + (f": {why}" if why else "")
            )
        return parse_result(result.read_text())
    finally:
        result.unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)
