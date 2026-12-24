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

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from . import build_budget, build_timeout
from .artifact_lock import uses_artifacts
from .paths import load_meta_safe
from .podman_run import run_podman_with_cleanup

if TYPE_CHECKING:
    from .target_config import TargetConfig

log = logging.getLogger(__name__)

INNER_SCRIPT = Path(__file__).parent / "mofed-kmod-build-inner.sh"
# Written beside the RPMs once the inner script has succeeded.
BUILT_MARKER = ".ltvm-built"
LOCK_NAME = ".ltvm-lock"


def mofed_kmod_dir(tc: TargetConfig, kernel: str | None = None) -> Path:
    """Return the per-kernel mofed-kmods cache directory.

    Keyed under the kernel dir (not the image dir) because the kmods
    are a property of (kernel build-tree, mofed_version) and outlive
    any particular image rebuild.  Variant subdir lets a future
    non-default mofed variant (e.g. a different MOFED version override)
    coexist with the standard one.
    """
    mofed_version = _mofed_version(tc)
    return tc.kernel_output_dir(kernel) / "mofed-kmods" / mofed_version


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


def _kver_from_build_tree(build_tree: Path) -> str:
    kver_file = build_tree / "include" / "config" / "kernel.release"
    if not kver_file.is_file():
        raise FileNotFoundError(
            f"kernel.release missing under {build_tree} -- "
            f"build the kernel first"
        )
    return kver_file.read_text().strip()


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


def _kernel_input_hash(tc: TargetConfig, kernel: str | None) -> str:
    """The kernel artifact's recorded input_hash, or "" if unbuilt."""
    meta = load_meta_safe(tc.meta_path("kernel", kernel))
    if meta is None:
        return ""
    h = meta.get("input_hash")
    return h if isinstance(h, str) else ""


def _kernel_marks(tc: TargetConfig, kernel: str | None) -> dict[str, object]:
    """What these modules record of the kernel they are built against."""
    from .target_config import kernel_abi_marks

    return kernel_abi_marks(load_meta_safe(tc.meta_path("kernel", kernel)))


def is_stale(tc: TargetConfig, kernel: str | None = None) -> bool:
    out_dir = mofed_kmod_dir(tc, kernel)
    meta = load_meta_safe(out_dir / "meta.json")
    if meta is None:
        return True
    build_tree = tc.kernel_output_dir(kernel) / "build-tree"
    try:
        kver = _kver_from_build_tree(build_tree)
    except FileNotFoundError:
        return True
    expected = _input_hash(
        kver, _mofed_version(tc), _kernel_input_hash(tc, kernel)
    )
    if meta.get("input_hash") != expected:
        return True
    from .target_config import kernel_abi_mismatch

    # A BUILD_GENERATION change rebuilds the kernel with its input_hash
    # unchanged; the kmods must follow it.
    if kernel_abi_mismatch(
        meta, load_meta_safe(tc.meta_path("kernel", kernel))
    ):
        return True
    # The RPMs can be gone from under a matching meta.json; the hash
    # alone would report "up to date" over an empty directory and hand
    # the caller no RPMs while exiting 0.
    return not any(out_dir.glob("*.rpm"))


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

    container_tag = tc.container_tag
    check = subprocess.run(
        ["podman", "image", "exists", container_tag],
        capture_output=True,
    )
    if check.returncode != 0:
        raise RuntimeError(
            f"Build container {container_tag!r} not found in podman storage"
        )

    kver = _kver_from_build_tree(build_tree)
    mofed_version = _mofed_version(tc)

    out_dir = mofed_kmod_dir(tc, kernel)
    if not force and not is_stale(tc, kernel):
        log.info(
            "MOFED kmods for %s (kernel=%s, mofed=%s) are up to date",
            tc.name,
            kver,
            mofed_version,
        )
        return out_dir

    out_dir.mkdir(parents=True, exist_ok=True)
    with kmod_dir_lock(out_dir):
        # The build this one waited for may have done the work.
        if force or is_stale(tc, kernel):
            _locked_build(tc, kernel, out_dir)
    return out_dir


@contextlib.contextmanager
def kmod_dir_lock(out_dir: Path) -> Iterator[None]:
    """Hold the lock on one kmod dir, to build it or to copy its RPMs.

    In the directory, not beside it as for ZFS: a build under sudo gives
    only the directory itself back to the user.  Goes on without the
    lock where there can be none.
    """
    fd = -1
    try:
        try:
            # Read only: the lock file may be another user's.
            fd = os.open(out_dir / LOCK_NAME, os.O_RDONLY | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(
                    f"  MOFED: waiting for another build of {out_dir}...",
                    file=sys.stderr,
                )
                fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as e:
            log.warning("cannot lock %s, going on without: %s", out_dir, e)
        yield
    finally:
        if fd >= 0:
            os.close(fd)


def _locked_build(tc: TargetConfig, kernel: str | None, out_dir: Path) -> None:
    """Run the container build into ``out_dir``, under its lock."""
    build_tree = tc.kernel_output_dir(kernel) / "build-tree"
    container_tag = tc.container_tag
    kver = _kver_from_build_tree(build_tree)
    mofed_version = _mofed_version(tc)
    expected_hash = _input_hash(
        kver, mofed_version, _kernel_input_hash(tc, kernel)
    )

    log.info(
        "Building MOFED kmods for %s (kernel=%s, mofed=%s)...",
        tc.name,
        kver,
        mofed_version,
    )

    # Bind-mount the inner script + the kernel build-tree + the output
    # directory.  Run as bash because the inner script uses bash-isms.
    timeout = build_timeout.seconds(build_timeout.MOFED_KMODS)
    cmd = [
        "podman",
        "run",
        "--rm",
        "--security-opt",
        "label=disable",
        *build_timeout.podman_args(timeout),
        "-e",
        f"KVER={kver}",
        "-v",
        f"{INNER_SCRIPT}:/mofed-kmod-build-inner.sh:ro",
        "-v",
        f"{build_tree}:/kernel-build-tree:ro",
        "-v",
        f"{out_dir}:/mofed-kmods-out",
        "--entrypoint",
        "bash",
        container_tag,
        # rpm's %_smp_mflags, which mlnx-ofa_kernel builds with, counts
        # the host's CPUs unless told otherwise.  Outside the inner
        # script, whose bytes are in every MOFED kmod input hash.
        "-c",
        "export RPM_BUILD_NCPUS=$JOBS; bash /mofed-kmod-build-inner.sh"
        f" && touch /mofed-kmods-out/{BUILT_MARKER}",
    ]
    marker = out_dir / BUILT_MARKER
    with build_budget.slot("mofed", what=f"{mofed_version} {kver}") as slot:
        # Only once the wait is over: stopping it must not cost the last
        # good set.  meta.json first: a build cut short must not leave
        # it vouching for part of a set.
        (out_dir / "meta.json").unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        # Wipe stale RPMs from a prior incompatible build before we drop
        # new ones in -- otherwise dnf could pick up an old kmod for a
        # mismatched kernel.
        for rpm in out_dir.glob("*.rpm"):
            rpm.unlink()
        t0 = time.monotonic()
        r = slot.run(cmd, run_podman_with_cleanup)
    if r.returncode != 0:
        if getattr(r, "cleanup_eof", False) and marker.exists():
            log.warning(
                "MOFED kmod build finished but podman cleanup exited %d "
                "with an EOF (macOS podman-machine socket drop).  RPMs "
                "are on disk; treating as success.",
                r.returncode,
            )
        else:
            why = build_timeout.explain(timeout, time.monotonic() - t0)
            if r.returncode == build_budget.OOM_EXIT:
                why = slot.out_of_memory()
            raise RuntimeError(
                f"MOFED kmod build failed (rc={r.returncode})"
                + (f": {why}" if why else "")
            )

    rpms = sorted(p.name for p in out_dir.glob("*.rpm"))
    if not rpms:
        raise RuntimeError(f"MOFED kmod build produced no RPMs in {out_dir}")

    # Chown RPMs back to the invoking user when running under sudo, so
    # later non-sudo `ltvm build status` / cleanup commands can read
    # and remove them.  Same pattern as lustre_build.
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and os.getuid() == 0:
        try:
            import pwd

            pw = pwd.getpwnam(sudo_user)
            subprocess.run(
                ["chown", "-R", f"{pw.pw_uid}:{pw.pw_gid}", str(out_dir)],
                check=False,
            )
            # The next MOFED version's directory goes in it.
            if os.stat(out_dir.parent).st_uid == 0:
                subprocess.run(
                    ["chown", f"{pw.pw_uid}:{pw.pw_gid}", str(out_dir.parent)],
                    check=False,
                )
        except (KeyError, OSError):
            pass

    elapsed = round(time.monotonic() - t0, 1)
    meta = {
        "target": tc.name,
        "kernel": kver,
        "mofed_version": mofed_version,
        "input_hash": expected_hash,
        "build_date": datetime.now(timezone.utc).isoformat(),
        "build_seconds": elapsed,
        "rpms": rpms,
        **_kernel_marks(tc, kernel),
    }
    _atomic_write_json(out_dir / "meta.json", meta)
    log.info(
        "MOFED kmods built: %d RPMs in %s (%.0fs)",
        len(rpms),
        out_dir,
        elapsed,
    )


def _atomic_write_json(path: Path, payload: dict) -> None:
    text = json.dumps(payload, indent=2) + "\n"
    fd, tmp_str = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}."
    )
    tmp = Path(tmp_str)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()
