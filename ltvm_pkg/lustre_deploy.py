"""Which Lustre a deploy ships, and whether its staging is up to date.

For `ltvm deploy-lustre`, `ltvm cluster deploy` and the fork queue.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

from . import staging_sources
from .kernel_fit import staging_mismatch
from .lustre_build import _stamp_suffix, read_staging_meta
from .lustre_version import version_warning


def _sources_newer_than(
    src: Path, stamp: Path, *, first_only: bool
) -> list[str] | None:
    """Source files in ``src`` modified after ``stamp``; None if find failed.

    Build products, VCS dirs and ltvm's own state are skipped.
    ``first_only`` stops at the first hit, which is all a yes/no needs.
    """
    tail = ["-print", "-quit"] if first_only else ["-print"]
    r = subprocess.run(
        [
            "find",
            str(src),
            "-path",
            "*/.git",
            "-prune",
            "-o",
            "-path",
            "*/autom4te.cache",
            "-prune",
            "-o",
            "-path",
            "*/_lpb",
            "-prune",
            "-o",
            "-path",
            "*/kconftest.dir",
            "-prune",
            "-o",
            "(",
            "-name",
            "*.o",
            "-o",
            "-name",
            "*.ko",
            "-o",
            "-name",
            "*.a",
            "-o",
            "-name",
            "*.so",
            "-o",
            "-name",
            "*.so.*",
            "-o",
            "-name",
            "*.cmd",
            "-o",
            "-name",
            "*.d",
            "-o",
            "-name",
            "*.tmp_*",
            "-o",
            "-name",
            "conftest*",
            "-o",
            "-name",
            "config.log",
            "-o",
            "-name",
            "config.status",
            "-o",
            "-name",
            ".ltvm-*",
            ")",
            "-prune",
            "-o",
            "-newer",
            str(stamp),
            *tail,
        ],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        return None
    return [ln for ln in r.stdout.splitlines() if ln]


def refresh_staged_sources(
    staging: Path, tree: Path, *, userspace_only: bool, quiet: bool
) -> str | None:
    """Copy edited scripts and other verbatim sources into staging.

    Returns an error message when a staged file cannot be refreshed.
    Under --userspace-only, which never rebuilds, also warns about any
    other source changed since the build: what is compiled from it is
    not in staging.
    """
    try:
        refreshed = staging_sources.refresh(staging, tree)
    except PermissionError as e:
        import getpass

        return (
            f"staging {staging} is not writable by {getpass.getuser()}, "
            f"so edited sources cannot be copied into it ({e}).  It was "
            f"built by another user or under sudo: fix its ownership, or "
            f"remove it and rebuild as yourself with `ltvm build lustre "
            f"--lustre-tree {tree} --force`."
        )
    except OSError as e:
        return f"could not refresh staged files from {tree}: {e}"
    if refreshed and not quiet:
        print(staging_sources.describe(refreshed))

    stamp = staging / ".ltvm-staging-stamp"
    if not userspace_only or not stamp.is_file():
        return None
    covered = {
        str(tree / s)
        for s in staging_sources.source_pairs(staging, tree).values()
    }
    newer = _sources_newer_than(tree, stamp, first_only=False) or []
    # Only files git tracks: untracked logs and scratch files are not
    # something a rebuild would ship.
    tracked = staging_sources.tracked_files(tree)
    rest = sorted(
        rel
        for rel in (str(Path(p).relative_to(tree)) for p in newer)
        if str(tree / rel) not in covered
        and (tree / rel).is_file()
        and (tracked is None or rel in tracked)
    )
    if rest:
        print(
            f"warning: {len(rest)} source file(s) changed since this "
            f"staging was built, and --userspace-only does not rebuild: "
            f"{staging_sources.sample(rest)}\n"
            "  Deploy without --userspace-only to build and ship them.",
            file=sys.stderr,
        )
    return None


def _staging_matches_kernel_and_flags(
    staging: Path,
    build_path: Path,
    *,
    tc: Any,
    target: str,
    kernel: str,
    want_zfs: bool,
    zfs_version: str | None,
    quiet: bool,
    want_dkms: bool = False,
) -> bool:
    """Was this staging built against the kernel and flags in play now?

    Source-file mtimes -- the only thing this fast path used to
    consider -- cannot see either.  Rebuilding the kernel from an
    edited patch series or a changed kernels.config leaves the
    kernel directory name and kernel.release identical while
    Module.symvers changes, so `ltvm deploy-lustre` said "Staging
    up to date" and shipped modules linked against the previous
    ABI: the VM then fails `modprobe lustre` with "disagrees about
    version of symbol", or loads modules whose config.h HAVE_*
    macros were probed against the old kernel.  Changing
    configure_args in targets.yaml was equally invisible.

    build_lustre records both signals in .ltvm-staging-meta.json;
    this is the consumer that was missing.  Unknown/absent fields
    mean staging predates them -- rebuild rather than guess.
    """
    meta = read_staging_meta(staging)
    if not isinstance(meta, dict):
        return False

    # strict: a staging that records less than a build now would is
    # rebuilt rather than guessed about.
    if why := staging_mismatch(
        meta, tc.kernel_output_dir(kernel=kernel), strict=True
    ):
        if not quiet:
            print(f"  {why}")
        return False

    # A staging tree built without ZFS carries the same
    # configure_sha256 as the tree's stamp (both are the non-ZFS
    # hash), so the checks below would call it fresh and --zfs
    # would silently do nothing.  The staged build's own record of
    # which ZFS it used is the only thing that can answer this.
    staged_zfs = meta.get("zfs_version")
    if want_zfs:
        if not staged_zfs:
            if not quiet:
                print("  Staging was built without ZFS")
            return False
        if zfs_version and staged_zfs != zfs_version:
            if not quiet:
                print(
                    f"  Staging was built against ZFS {staged_zfs}, "
                    f"not {zfs_version}"
                )
            return False

    if want_dkms and not meta.get("dkms"):
        if not quiet:
            print("  Staging was built without DKMS")
        return False

    recorded_cfg = meta.get("configure_sha256")
    if not isinstance(recorded_cfg, str) or not recorded_cfg:
        return False
    cfg_stamp = build_path / f".ltvm-configure-{_stamp_suffix(target, tc.arch)}"
    if not cfg_stamp.is_file():
        return False
    if cfg_stamp.read_text().strip() != recorded_cfg:
        if not quiet:
            print("  Configure flags changed since staging was built")
        return False
    return True


def dkms_note(meta: Any) -> str | None:
    """What a deploy says when it ships modules that dkms built."""
    built = meta.get("dkms") if isinstance(meta, dict) else None
    if not built:
        return None
    pkgs = [built[k] for k in ("zfs", "package") if built.get(k)]
    return f"  Shipping DKMS modules: {', '.join(pkgs)}"


def staging_is_fresh(
    staging: Path,
    src: Path,
    *,
    tc: Any,
    target: str,
    kernel: str,
    want_zfs: bool,
    zfs_version: str | None,
    quiet: bool,
    want_dkms: bool = False,
) -> bool:
    """Check if the staging dir is newer than all source files.

    Uses an explicit `.ltvm-staging-stamp` file written at the end
    of a successful build_lustre run as the reference mtime, NOT
    the staging dir's own mtime: directory mtime only changes when
    entries are added/removed in that exact directory, so an
    in-place rewrite of an existing .ko file under
    lib/modules/.../extra/ leaves the top-level staging mtime
    unchanged and the freshness check would lie.
    """
    if not staging.is_dir():
        return False
    if not any(staging.rglob("*.ko")):
        return False
    stamp = staging / ".ltvm-staging-stamp"
    if not stamp.is_file():
        # Pre-stamp builds (or a build that crashed before writing
        # the stamp): treat as stale so we rebuild rather than
        # silently skip.
        return False
    if not _staging_matches_kernel_and_flags(
        staging,
        src,
        tc=tc,
        target=target,
        kernel=kernel,
        want_zfs=want_zfs,
        zfs_version=zfs_version,
        quiet=quiet,
        want_dkms=want_dkms,
    ):
        return False
    newer = _sources_newer_than(src, stamp, first_only=True)
    return newer == []


def fetched_snapshot(tc: Any, kernel: str, variant: str | None) -> Path | None:
    """The Lustre that `ltvm fetch` unpacked for this kernel and variant.

    Identified by the .ltvm-snapshot.json marker snapshot_lustre writes;
    a non-base variant's snapshot nests under its own name.
    """
    root = tc.output_dir / "kernels" / kernel / "lustre-artifacts"
    snap = root if variant in (None, "", "base") else root / variant
    return snap if (snap / ".ltvm-snapshot.json").is_file() else None


def fetched_kernels(tc: Any, variant: str | None) -> list[str]:
    """The kernels of this target that have a bundled Lustre."""
    try:
        names = sorted(p.name for p in (tc.output_dir / "kernels").iterdir())
    except OSError:
        return []
    return [n for n in names if fetched_snapshot(tc, n, variant) is not None]


def warn_version(tree: Path, use_json: bool) -> None:
    """Say when the tree's version is unknown or older than the tree
    says it is (missing tags); the build says it when it runs."""
    if warning := version_warning(tree):
        print(warning, file=sys.stderr if use_json else sys.stdout, flush=True)
