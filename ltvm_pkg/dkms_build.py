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

import shutil
import tempfile
from pathlib import Path

from . import build_timeout, module_build
from .cross_compile import native_build_only

INNER_SCRIPT = Path(__file__).parent / "dkms-build-inner.sh"
RESULT = ".ltvm-dkms"


def problem(os_family: str, arch: str) -> str | None:
    """Why a target cannot be built with --dkms, or None."""
    if os_family != "rhel":
        return (
            f"--dkms builds Lustre's DKMS RPMs, for RHEL family targets "
            f"only (this one is {os_family})"
        )
    return native_build_only("Lustre's DKMS packages", arch)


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
    try:
        src = work / "src"
        copy_tree(lustre_tree, src, version)
        print(f"--- Building the {module} modules with DKMS...", flush=True)
        why = module_build.run(
            "lustre",
            f"{lustre_tree} (dkms)",
            container_tag,
            "bash /dkms-build-inner.sh",
            [
                f"{INNER_SCRIPT}:/dkms-build-inner.sh:ro",
                f"{src}:/lustre-src",
                f"{staging}:/staging",
                *([f"{zfs_src}:/zfs:ro"] if zfs_src else []),
            ],
            kernel=(build_tree, "/kernel"),
            env={"KVER": kver, "MODULE": module},
            limit=build_timeout.LUSTRE,
            jobs=jobs,
            show=True,
        ).why
        if why:
            raise RuntimeError(f"DKMS build failed ({why})")
        return parse_result(result.read_text())
    finally:
        result.unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)
