"""Build MOFED kernel modules against a Lustre-patched kernel.

The mofed image overlay installs MOFED userspace only -- the bundle's
prebuilt kmod RPMs pin to a stock RHEL kernel-core that won't satisfy
deps against our Lustre-patched kernel.  This module rebuilds the
kmod RPMs against the target's actual kernel build-tree (using
mlnx_add_kernel_support.sh inside the mofed builder container), and
caches them per-kernel so the image build can install them.

Output layout:
    artifacts/<target>/<arch>/kernels/<kver>/mofed-kmods/<mofed-version>/
        kmod-mlnx-ofa_kernel-<...>.rpm
        kmod-mlnx-ofa_kernel-modules-<...>.rpm
        ...
        meta.json    # input_hash, mofed_version, build_date

Inputs in the hash: kernel build-tree's kernel.release, mofed_version,
inner script bytes.  Same kernel + same mofed = cached.
"""

from __future__ import annotations

import hashlib
import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import build_timeout, module_build
from .artifact_lock import uses_artifacts
from .cross_compile import native_build_only
from .module_dir import ModuleDir, unfinish
from .paths import kver_from_build_tree
from .target_config import kernel_input_hash

if TYPE_CHECKING:
    from .target_config import TargetConfig

log = logging.getLogger(__name__)

INNER_SCRIPT = Path(__file__).parent / "mofed-kmod-build-inner.sh"


def _mofed_version(tc: TargetConfig) -> str:
    """Resolve the MOFED version for the target's variant."""
    from .target_config import DEFAULT_VARIANT

    if tc.variant_name == DEFAULT_VARIANT:
        raise ValueError(f"target {tc.name!r} is not bound to a mofed variant")
    v = tc.variant(tc.variant_name)
    ver = v.params.get("mofed_version")
    if not ver:
        raise ValueError(
            f"variant {tc.variant_name!r} has no mofed_version param"
        )
    return str(ver)


def _input_hash(kver: str, mofed_version: str, kernel_hash: str = "") -> str:
    h = hashlib.sha256()
    h.update(kver.encode())
    h.update(b"\0")
    h.update(mofed_version.encode())
    h.update(b"\0")
    # kver is the EXTRAVERSION-derived release string, which does not
    # change when a Lustre kernel patch or a kernels.config option
    # does -- but Module.symvers does.  Without the kernel's own
    # input_hash here, editing a patch rebuilt the kernel, left this
    # cache "fresh", and image_build force-installed kmods built
    # against the previous Module.symvers: mlx5_core/ib_core then fail
    # to load in the VM with symbol-version disagreement, taking
    # ko2iblnd with them.
    h.update(kernel_hash.encode())
    h.update(b"\0")
    h.update(INNER_SCRIPT.read_bytes())
    return h.hexdigest()


def _module_dir(tc: TargetConfig, kernel: str | None) -> ModuleDir:
    """Raises FileNotFoundError without a built kernel."""
    build_tree = tc.kernel_output_dir(kernel) / "build-tree"
    mofed_version = _mofed_version(tc)
    return ModuleDir(
        "MOFED",
        tc,
        kernel,
        # Not of the image: the kmods belong to the kernel and the MOFED
        # version, and outlive any image.
        ("mofed-kmods", mofed_version),
        input_hash=_input_hash(
            kver_from_build_tree(build_tree),
            mofed_version,
            kernel_input_hash(tc, kernel),
        ),
        complete=lambda d: any(d.glob("*.rpm")),
        # An older ltvm gave the kmods that sudo built to the user who
        # typed it, whoever had the kernel, and left meta.json root's.
        # They fit their kernel all the same, and take long to build.
        checked=False,
    )


def find_mofed_kmods(
    tc: TargetConfig, kernel: str | None = None
) -> Path | None:
    """The directory with up to date kmod RPMs for *kernel*, if any."""
    try:
        return _module_dir(tc, kernel).find()
    except FileNotFoundError:
        return None


@uses_artifacts("tc")
def build_mofed_kmods(
    tc: TargetConfig,
    kernel: str | None = None,
    *,
    force: bool = False,
) -> Path:
    """Build MOFED kmod RPMs against tc's kernel build-tree.

    Returns the directory containing the produced RPMs.  Idempotent:
    skips work when meta.json's input_hash matches.
    """
    from .target_config import DEFAULT_VARIANT

    if tc.variant_name == DEFAULT_VARIANT:
        raise ValueError(
            f"target {tc.name!r} is bound to the base variant -- "
            f"mofed kmods only apply to the mofed variant"
        )

    build_tree = tc.kernel_output_dir(kernel) / "build-tree"
    if not build_tree.is_dir():
        raise FileNotFoundError(
            f"Kernel build-tree not found: {build_tree} -- "
            f"run: ltvm build kernel {tc.name} --arch {tc.arch} "
            f"--kernel {build_tree.parent.name} --variant {tc.variant_name}"
        )

    if why := native_build_only("MOFED's kmods", tc.arch):
        raise RuntimeError(why)

    container_tag = tc.container_tag
    check = subprocess.run(
        ["podman", "image", "exists", container_tag],
        capture_output=True,
    )
    if check.returncode != 0:
        raise RuntimeError(
            f"Build container {container_tag!r} not found in podman storage"
        )
    return _module_dir(tc, kernel).build(
        lambda out_dir: _build_into(tc, build_tree, out_dir), force=force
    )


def _build_into(
    tc: TargetConfig, build_tree: Path, out_dir: Path
) -> dict[str, Any]:
    """Run the container build into ``out_dir``."""
    kver = kver_from_build_tree(build_tree)
    mofed_version = _mofed_version(tc)
    log.info(
        "Building MOFED kmods for %s (kernel=%s, mofed=%s)...",
        tc.name,
        kver,
        mofed_version,
    )

    def wipe() -> None:
        # dnf could pick up an old kmod for another kernel otherwise.
        unfinish(out_dir)
        for rpm in out_dir.glob("*.rpm"):
            rpm.unlink()

    ended = module_build.run(
        "mofed",
        f"{mofed_version} {kver}",
        tc.container_tag,
        # rpm's %_smp_mflags, which mlnx-ofa_kernel builds with, counts
        # the host's CPUs unless told otherwise.  Outside the inner
        # script, whose bytes are in every MOFED kmod input hash.
        "export RPM_BUILD_NCPUS=$JOBS; bash /mofed-kmod-build-inner.sh",
        [
            f"{INNER_SCRIPT}:/mofed-kmod-build-inner.sh:ro",
            f"{out_dir}:/mofed-kmods-out",
        ],
        kernel=(build_tree, "/kernel-build-tree"),
        env={"KVER": kver},
        limit=build_timeout.MOFED_KMODS,
        jobs=None,
        show=True,
        # Not before: stopping the wait must not cost the last good set.
        starting=wipe,
    )
    if ended.why:
        raise RuntimeError(f"MOFED kmod build failed ({ended.why})")

    rpms = sorted(p.name for p in out_dir.glob("*.rpm"))
    if not rpms:
        raise RuntimeError(f"MOFED kmod build produced no RPMs in {out_dir}")
    log.info(
        "MOFED kmods built: %d RPMs in %s (%.0fs)",
        len(rpms),
        out_dir,
        ended.seconds,
    )
    return {
        "target": tc.name,
        "kernel": kver,
        "mofed_version": mofed_version,
        "build_date": datetime.now(timezone.utc).isoformat(),
        "build_seconds": round(ended.seconds, 1),
        "rpms": rpms,
    }
