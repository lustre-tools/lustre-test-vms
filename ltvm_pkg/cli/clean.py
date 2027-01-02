"""ltvm clean -- smart pruner for stale per-target artifacts.

Distinct from ``ltvm target clean`` (the per-target wipe-it-all hammer
in build.py): this command walks artifacts/<target>/<arch>/{kernels,
images}/, identifies superseded kernel builds, off-list (no longer in
targets.yaml ``kernels.available``) kernel groups, orphan images
(no matching kernel), superseded image files (image_store) and what a
killed fetch left half unpacked, and previews them.  Default is dry-run;
pass ``--apply`` to actually delete.

Always preserved (unless --force):
  - The target's default kernel (latest within its short-prefix group).
  - Any variant-pinned kernel (latest within its short-prefix group).

Always preserved, --force or not: any image file a VM overlay on this
host is backed by, the current image of every image directory, any
kernel a VM on this host boots, and any prebuilt kernel
(target_config.is_prebuilt_kernel), which ltvm cannot make again.

A full scan (no target named) also offers the dead ltvm podman images
(podman_gc.dead_tags) and this user's suite queue templates and saved
boots unused for --template-days (fork_cache, saved_boot), and lists VMs
left stopped for --idle-days, which it never removes.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ltvm_pkg import (
    artifact_lock,
    artifact_users,
    build_volumes,
    module_dir,
    podman_gc,
    podman_store,
)
from ltvm_pkg.cli.shared_args import Subparsers
from ltvm_pkg.cli.util import (
    EXIT_ERROR,
    EXIT_OK,
    _error,
)
from ltvm_pkg.completion import complete_targets
from ltvm_pkg.paths import (
    dir_size_bytes,
    format_bytes,
    load_meta_safe,
    under,
)
from ltvm_pkg.podman_run import rmtree as podman_rmtree
from ltvm_pkg.target_config import is_prebuilt_kernel, kernel_dir_version_key

if TYPE_CHECKING:
    from ltvm_pkg.fork_cache import Cache


@dataclass
class _Candidate:
    target: str
    arch: str
    kind: str  # "kernel" | "kernel-file" | "image" | ...
    path: Path
    bytes: int
    reason: str
    age_days: float | None = None


@dataclass
class _TargetReport:
    target: str
    arch: str
    candidates: list[_Candidate] = field(default_factory=list)
    skipped: int = 0  # known-but-protected entries (informational only)
    # What fetches unpacked and may still use, and why it stays.
    fetch_kept: list[tuple[Path, str]] = field(default_factory=list)


def _meta_built_at(meta_path: Path) -> datetime | None:
    """Read built_at / build_date from a meta.json, return tz-aware UTC."""
    meta = load_meta_safe(meta_path)
    if not isinstance(meta, dict):
        return None
    for key in ("built_at", "build_date"):
        v = meta.get(key)
        if isinstance(v, str):
            try:
                dt = datetime.fromisoformat(v)
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
    return None


def _entry_age_days(path: Path) -> float | None:
    """Return age in days for an artifact dir.

    Prefers meta.json's recorded build time; falls back to the dir's
    mtime so age filtering still works for legacy entries that pre-date
    the meta.json build_at field.
    """
    dt = _meta_built_at(path / "meta.json")
    if dt is None:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        dt = datetime.fromtimestamp(mtime, tz=timezone.utc)
    delta = datetime.now(tz=timezone.utc) - dt
    return delta.total_seconds() / 86400.0


def _short_prefix(full_dirname: str, declared_shorts: list[str]) -> str:
    """Map a kernel directory name to its declared short prefix.

    Mirrors TargetConfig._short_kernel_name: prefer the longest declared
    short that matches the directory name (either exactly or as a
    ``<short>-`` prefix).  Falls back to the dirname itself when no
    declared short matches -- those entries are off-list.
    """
    matches = [
        s
        for s in declared_shorts
        if full_dirname == s or full_dirname.startswith(s + "-")
    ]
    if not matches:
        return full_dirname
    return max(matches, key=len)


def _file_age_days(path: Path) -> float | None:
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    dt = datetime.fromtimestamp(mtime, tz=timezone.utc)
    return (datetime.now(tz=timezone.utc) - dt).total_seconds() / 86400.0


@contextlib.contextmanager
def _no_fetch_running(target: str, arch: str) -> Iterator[str | None]:
    """Hold off fetches of this target and arch (cli.fetch._fetch_lock).

    Yields why not when one is running, or when there is no way to tell.
    """
    from ltvm_pkg.target_config import ARTIFACTS_DIR

    d = ARTIFACTS_DIR / target / arch
    lock = artifact_lock.lock_path(d, "fetch")
    # Not created here: a fetch that could not make it runs without it.
    if lock is None or not os.access(lock, os.R_OK):
        yield (
            f"cannot tell whether a fetch is running, without {lock}; the "
            f"next fetch of {target} ({arch}) removes it"
        )
        return
    with artifact_lock.no_fetch(d) as busy:
        yield busy


def _scan_target(
    target: str,
    arch: str,
    *,
    keep: int,
    older_than_days: float | None,
    force: bool,
    users: artifact_users.Users | None = None,
) -> _TargetReport | None:
    """Walk artifacts/<target>/<arch>/{kernels,images} and produce a
    report.  Returns None when the target/arch dir doesn't exist.

    *users* is artifact_users.scan(), made here when not given.
    """
    from ltvm_pkg import kernel_store
    from ltvm_pkg.image_store import current_image, image_files
    from ltvm_pkg.target_config import ARTIFACTS_DIR, DEFAULT_VARIANT

    arch_dir = ARTIFACTS_DIR / target / arch
    if not arch_dir.exists():
        return None

    report = _TargetReport(target=target, arch=arch)

    # ---- Killed fetches: what they had unpacked ----
    from ltvm_pkg.release_package import STAGING, staging_dirs

    with _no_fetch_running(target, arch) as busy:
        left = staging_dirs(target, arch, arch_dir)
    if busy:
        report.fetch_kept = [(d, busy) for d in left]
        left = []
    for d in left:
        age = _entry_age_days(d)
        if older_than_days is not None and (
            age is None or age < older_than_days
        ):
            continue
        report.candidates.append(
            _Candidate(
                target=target,
                arch=arch,
                kind="fetch-temp",
                path=d,
                bytes=dir_size_bytes(d),
                reason="left by a fetch that was killed",
                age_days=age,
            )
        )

    if users is None:
        users = artifact_users.scan()

    # Resolve declared shorts + protected shorts (default + variant pins)
    # from a TargetConfig.  If the target was removed from yaml, fall
    # back to "everything off-list" so the user can sweep it.
    declared_shorts: list[str] = []
    protected_shorts: set[str] = set()
    try:
        from ltvm_pkg.target_config import TargetConfig

        tc = TargetConfig(target, arch=arch)
        declared_shorts = list(tc.declared_kernels())
        protected_shorts.add(tc.default_kernel)
        for v in tc._variants.values():
            if v.pinned_kernel:
                protected_shorts.add(v.pinned_kernel)
    except ValueError as exc:
        if "Unknown target" in str(exc):
            # Target gone from yaml -> no protection, all groups
            # off-list, sweepable.
            pass
        else:
            # Present in yaml but failed to load (e.g. a schema
            # validation error).  Treating that like "gone" would strip
            # the default-kernel/variant-pin protection and offer
            # protected artifacts for deletion -- skip the target
            # entirely instead.
            print(
                f"  WARNING: skipping {target}/{arch}: targets.yaml "
                f"entry failed to load: {exc}",
                file=sys.stderr,
            )
            return None
    except Exception as exc:
        # Unexpected load failure: same conservative skip.
        print(
            f"  WARNING: skipping {target}/{arch}: targets.yaml "
            f"entry failed to load: {exc}",
            file=sys.stderr,
        )
        return None

    # ---- Kernels: group by short prefix, decide what's prunable ----
    kernels_dir = arch_dir / "kernels"
    on_disk_kernel_dirs: list[Path] = []
    if kernels_dir.exists():
        on_disk_kernel_dirs = sorted(
            d
            for d in kernels_dir.iterdir()
            if d.is_dir() and not d.name.startswith(STAGING)
        )

    groups: dict[str, list[Path]] = {}
    for d in on_disk_kernel_dirs:
        # Nor does it count toward --keep, which is for ltvm's builds.
        if is_prebuilt_kernel(d):
            report.skipped += 1
            continue
        prefix = _short_prefix(d.name, declared_shorts)
        groups.setdefault(prefix, []).append(d)

    # Track which kernel dir-names are scheduled for removal so we can
    # cascade their per-kernel images.
    pruned_kernel_names: set[str] = set()

    for prefix, dirs in groups.items():
        # Version order, as TargetConfig.resolve_kernel picks "latest":
        # as strings, 553.155.1 sorts below 553.89.1.
        dirs_sorted = sorted(dirs, key=lambda p: kernel_dir_version_key(p.name))
        on_list = prefix in declared_shorts
        is_protected_group = prefix in protected_shorts

        if on_list:
            # Keep the N most recent in this group, mark the rest
            # superseded.  --keep 0 sweeps the whole group (still
            # blocked from touching protected groups unless --force).
            kept_count = (
                max(keep, 1) if is_protected_group and not force else keep
            )
            if kept_count > 0:
                doomed = (
                    dirs_sorted[:-kept_count]
                    if kept_count <= len(dirs_sorted)
                    else []
                )
            else:
                doomed = list(dirs_sorted)
            report.skipped += len(dirs_sorted) - len(doomed)
            reason = f"superseded within group {prefix!r}"
        else:
            # Off-list: every entry in the group is a removal candidate
            # (--keep doesn't preserve off-list groups by design; that's
            # the point of dropping the short from kernels.available).
            doomed = list(dirs_sorted)
            reason = f"off-list group {prefix!r} (not in kernels.available)"

        # Protected guard: never sweep the very last entry of a
        # protected group unless --force.
        if is_protected_group and not force and dirs_sorted:
            latest = dirs_sorted[-1]
            doomed = [d for d in doomed if d != latest]

        for d in doomed:
            if users.keeps(d):
                report.skipped += 1
                continue
            age = _entry_age_days(d)
            if older_than_days is not None and (
                age is None or age < older_than_days
            ):
                continue
            report.candidates.append(
                _Candidate(
                    target=target,
                    arch=arch,
                    kind="kernel",
                    path=d,
                    bytes=dir_size_bytes(d),
                    reason=reason,
                    age_days=age,
                )
            )
            pruned_kernel_names.add(d.name)

    # ---- Kernel files: versioned vmlinuz a rebuild superseded ----
    # Within the kernel dirs that stay; only those no VM records, by
    # path or by identity (kernel_store).
    for d in on_disk_kernel_dirs:
        if d.name in pruned_kernel_names:
            continue
        for f in kernel_store.superseded(d, users):
            age = _file_age_days(f)
            if older_than_days is not None and (
                age is None or age < older_than_days
            ):
                continue
            report.candidates.append(
                _Candidate(
                    target=target,
                    arch=arch,
                    kind="kernel-file",
                    path=f,
                    bytes=f.stat().st_size,
                    reason="superseded kernel; no VM boots it",
                    age_days=age,
                )
            )

    # ---- Images: cascade with kernel removals + flag orphans ----
    images_dir = arch_dir / "images"
    if images_dir.exists():
        # Survival is decided per-image below, from the kernel dir
        # each image is named after: kernel_alive_on_disk and
        # kernel_pruned together say the same thing a precomputed
        # "surviving kernels" set used to.
        for kdir in sorted(images_dir.iterdir()):
            if not kdir.is_dir() or kdir.name.startswith(STAGING):
                continue
            kernel_alive_on_disk = (kernels_dir / kdir.name).is_dir()
            kernel_pruned = kdir.name in pruned_kernel_names
            kernel_orphan = not kernel_alive_on_disk

            # Iterate the base image and any variant subdirs as
            # independently prunable units.
            image_dirs: list[tuple[str, Path]] = []
            base_meta = kdir / "meta.json"
            if base_meta.exists() or image_files(kdir):
                image_dirs.append((DEFAULT_VARIANT, kdir))
            for sub in sorted(kdir.iterdir()):
                if sub.is_dir():
                    image_dirs.append((sub.name, sub))

            for variant_name, idir in image_dirs:
                if kernel_orphan:
                    reason = f"orphan image (no kernel for {kdir.name!r})"
                elif kernel_pruned:
                    reason = f"image of pruned kernel {kdir.name!r}"
                else:
                    # Kernel survives: only the image files a rebuild
                    # superseded, and only once no overlay uses them.
                    current = current_image(idir)
                    if current is None:
                        continue
                    for f in image_files(idir):
                        if f == current:
                            continue
                        if users.keeps(f):
                            report.skipped += 1
                            continue
                        age = _file_age_days(f)
                        if older_than_days is not None and (
                            age is None or age < older_than_days
                        ):
                            continue
                        report.candidates.append(
                            _Candidate(
                                target=target,
                                arch=arch,
                                kind=f"image-file[{variant_name}]",
                                path=f,
                                bytes=f.stat().st_size,
                                reason="superseded image; no VM overlay "
                                "is backed by it",
                                age_days=age,
                            )
                        )
                    continue

                # rmtree of the base dir takes its variant subdirs too.
                if users.keeps(idir):
                    report.skipped += 1
                    continue

                # Age filter: only kick the image out if the image
                # itself qualifies.  Otherwise we'd silently bypass the
                # filter via the kernel-side cascade.
                age = _entry_age_days(idir)
                if older_than_days is not None and (
                    age is None or age < older_than_days
                ):
                    continue

                report.candidates.append(
                    _Candidate(
                        target=target,
                        arch=arch,
                        kind=f"image[{variant_name}]",
                        path=idir,
                        bytes=dir_size_bytes(idir),
                        reason=reason,
                        age_days=age,
                    )
                )

    return report


def _scan_old_fetches(older_than_days: float | None) -> _TargetReport:
    """Images half unpacked by the fetches of an older ltvm.

    Those took no lock, so what one wrote to within a day stays.
    """
    from ltvm_pkg.target_config import ARTIFACTS_DIR

    report = _TargetReport(target="*", arch="*")
    for d in sorted(ARTIFACTS_DIR.glob(".ltvm-fetch-image-*")):
        try:
            # ctime: tar sets the mtime of what it unpacks.
            last = max(p.lstat().st_ctime for p in (d, *d.rglob("*")))
        except OSError:
            continue
        age = (datetime.now(tz=timezone.utc).timestamp() - last) / 86400.0
        if age < 1:
            report.fetch_kept.append(
                (d, "written to within a day: an older ltvm may be fetching")
            )
            continue
        if older_than_days is not None and age < older_than_days:
            continue
        report.candidates.append(
            _Candidate(
                target="*",
                arch="*",
                kind="fetch-temp-image",
                path=d,
                bytes=dir_size_bytes(d),
                reason="left by a fetch that was killed",
                age_days=age,
            )
        )
    return report


def _fork_sources() -> dict[str, tuple[Cache, str]]:
    """Where this user has what VMs are forked from, by the kind that the
    report gives it, and how it calls that."""
    from ltvm_pkg.fork_cache import Cache
    from ltvm_pkg.saved_boot import Store

    sources: dict[str, tuple[Cache, str]] = {
        "fork-template": (Cache(), "suite queue template")
    }
    try:
        sources["saved-boot"] = (Store(), "saved boot")
    except OSError as e:
        print(f"Saved boots are left alone: {e}", file=sys.stderr)
    return sources


def _scan_fork_sources(days: float) -> _TargetReport:
    """This user's suite queue templates and saved boots that nothing has
    forked for *days*.

    A queue and a create remove those whose inputs changed and keep the
    rest under a limit, but only when they run, so the last ones stay for
    good.
    """
    return _TargetReport(
        target="*",
        arch="*",
        candidates=[
            _Candidate(
                target="*",
                arch="*",
                kind=kind,
                path=t.path,
                bytes=t.bytes,
                reason=f"{what} unused for {days:g}+ days",
                age_days=t.age_days,
            )
            for kind, (cache, what) in _fork_sources().items()
            for t in cache.unused(days)
        ],
    )


def _allocated_bytes(paths: list[Path]) -> int:
    total = 0
    for p in paths:
        try:
            total += p.stat().st_blocks * 512
        except OSError:
            pass
    return total


def _idle_vms(idle_days: float) -> list[dict[str, Any]]:
    """Stopped VMs nothing has booted, deployed to or written for *idle_days*.

    Listed for the user to decide on, never removed: a VM is state, and
    an idle one may be kept on purpose.
    """
    from ltvm_pkg import vm_state
    from ltvm_pkg.qemu_run import is_running

    clusters = vm_state.clusters_of_vms()
    now = datetime.now(tz=timezone.utc).timestamp()
    idle: list[dict[str, Any]] = []
    for name in vm_state.VMInfo.all_names():
        try:
            vm = vm_state.VMInfo.load(name)
        except (vm_state.VMNotFound, ValueError, OSError):
            continue
        if is_running(vm):
            continue
        files = [
            vm.overlay_path,
            *sorted(vm_state.OVERLAYS.glob(f"{name}-disk*.img")),
            *(vm.disk_paths() if vm.disk_dir else []),
            *vm.nvme_paths(),
        ]
        last = max(vm.created, vm.last_boot, vm.last_deploy)
        for f in files:
            try:
                last = max(last, int(f.stat().st_mtime))
            except OSError:
                pass
        days = (now - last) / 86400.0
        if days < idle_days:
            continue
        idle.append(
            {
                "name": name,
                "idle_days": round(days, 1),
                "bytes": _allocated_bytes(files),
                "cluster": clusters.get(name),
            }
        )
    return idle


def _print_idle_vms(idle: list[dict[str, Any]], idle_days: float) -> None:
    from ltvm_pkg import vm_state

    total = sum(v["bytes"] for v in idle)
    print(
        f"VMs stopped and untouched for {idle_days:g}+ days "
        f"({format_bytes(total)} of disk; clean never removes a VM):"
    )
    for v in sorted(idle, key=lambda v: -v["idle_days"]):
        where = f"  cluster {v['cluster']}" if v["cluster"] else ""
        print(
            f"  {v['name']:<24} {v['idle_days']:>5.0f}d "
            f"{format_bytes(v['bytes']):>10}{where}"
        )
    idle_names = {v["name"] for v in idle}
    whole: list[str] = []
    for cname in sorted({v["cluster"] for v in idle if v["cluster"]}):
        try:
            members = {
                n.name for n in vm_state.ClusterInfo.load(cname).get_nodes()
            }
        except Exception:
            continue
        if members <= idle_names:
            whole.append(cname)
    singles = [
        v["name"] for v in idle if not v["cluster"] or v["cluster"] not in whole
    ]
    for cname in whole:
        print(f"  remove: ltvm cluster destroy {cname}")
    if singles:
        print(f"  remove: ltvm destroy {' '.join(sorted(singles))}")


def _arches_for_target(target: str, arch_flag: str | None) -> list[str]:
    """Return the list of arches to scan for a target.

    --arch overrides the search.  Otherwise we scan every arch that
    actually has a directory under artifacts/<target>/, so a host that's
    built both x86_64 and aarch64 prunes both in one pass.
    """
    from ltvm_pkg.target_config import ARTIFACTS_DIR

    if arch_flag:
        return [arch_flag]
    target_dir = ARTIFACTS_DIR / target
    if not target_dir.exists():
        return []
    return sorted(d.name for d in target_dir.iterdir() if d.is_dir())


@dataclass
class _VolumeReport:
    prune: list[dict[str, Any]] = field(default_factory=list)
    keep: list[dict[str, Any]] = field(default_factory=list)
    checked: bool = True
    # The build trees of those whose kernel this run is to remove, by name.
    going: dict[str, str] = field(default_factory=dict)


def _volume_report(
    target_arg: str | None, deleting: list[Path], user_zfs: bool
) -> _VolumeReport:
    """What macOS build volumes `ltvm clean` would remove, and keeps."""
    from ltvm_pkg.target_config import ARTIFACTS_DIR

    rep = _VolumeReport()
    if user_zfs or not build_volumes.is_macos():
        return rep
    scope = [ARTIFACTS_DIR / target_arg] if target_arg else None
    dead = build_volumes.dead_kernel_volumes(scope)
    going = build_volumes.kernel_volumes_under(deleting)
    vols = build_volumes.list_volumes()
    if dead is None or going is None or vols is None:
        rep.checked = False
        return rep
    sizes = build_volumes.volume_sizes() if vols else {}
    seen: set[str] = set()
    for v, why in dead:
        seen.add(v.name)
        rep.prune.append(
            {"name": v.name, "bytes": sizes.get(v.name), "reason": why}
        )
    for v in going:
        if v.name not in seen:
            seen.add(v.name)
            rep.going[v.name] = v.build_tree or ""
            rep.prune.append(
                {
                    "name": v.name,
                    "bytes": sizes.get(v.name),
                    "reason": "its kernel is removed in this run",
                }
            )
    for v in vols:
        if v.kind == "ccache" and (
            target_arg is None
            or target_arg in v.name.removeprefix(build_volumes.CCACHE_PREFIX)
        ):
            rep.keep.append(
                {
                    "name": v.name,
                    "bytes": sizes.get(v.name),
                    "reason": f"ccache, capped at {build_volumes.CCACHE_MAXSIZE}",
                }
            )
    return rep


def _podman_counts(images: list[str], volumes: list[str]) -> str:
    parts = []
    if images or not volumes:
        parts.append(
            f"{len(images)} podman image{'' if len(images) == 1 else 's'}"
        )
    if volumes:
        parts.append(
            f"{len(volumes)} podman volume{'' if len(volumes) == 1 else 's'}"
        )
    return " and ".join(parts)


def _print_volumes(rep: _VolumeReport) -> None:
    def size(b: int | None) -> str:
        return format_bytes(b) if b is not None else "?"

    if not rep.checked:
        print(
            "Build volumes: not checked -- podman could not be asked "
            "(is the podman machine running?)"
        )
        print()
        return
    if rep.prune:
        print("Kernel build-tree volumes to remove (macOS):")
        for v in rep.prune:
            print(f"  {v['name']:<60} {size(v['bytes']):>10}  {v['reason']}")
        print()
    if rep.keep:
        print("Build volumes kept (macOS):")
        for v in rep.keep:
            print(f"  {v['name']:<60} {size(v['bytes']):>10}  {v['reason']}")
        print()


def _scan_user_modules(kind: str, target_arg: str | None) -> _TargetReport:
    """This user's own builds of *kind*, one of module_dir.KINDS, whose
    kernel is gone from artifacts.

    A user who cannot write the shared kernel artifacts builds into
    ~/.cache/ltvm; a ZFS there is ~900 MB, and nothing else removes one
    when its kernel is pruned.
    """
    from ltvm_pkg.paths import user_cache_root
    from ltvm_pkg.target_config import ARTIFACTS_DIR

    report = _TargetReport(target=target_arg or "*", arch="*")
    root = user_cache_root() / kind
    if not root.is_dir():
        return report
    for tdir in sorted(p for p in root.iterdir() if p.is_dir()):
        if target_arg and tdir.name != target_arg:
            continue
        for adir in sorted(p for p in tdir.iterdir() if p.is_dir()):
            for kdir in sorted(p for p in adir.iterdir() if p.is_dir()):
                kernel = ARTIFACTS_DIR / tdir.name / adir.name / "kernels"
                if (kernel / kdir.name).is_dir():
                    continue
                report.candidates.append(
                    _Candidate(
                        target=tdir.name,
                        arch=adir.name,
                        kind=f"user-{kind}",
                        path=kdir,
                        bytes=dir_size_bytes(kdir),
                        reason=f"kernel {kdir.name} is no longer in "
                        f"{ARTIFACTS_DIR}",
                        age_days=_entry_age_days(kdir),
                    )
                )
    return report


def cmd_prune(args: argparse.Namespace) -> int:
    """Smart prune of stale per-target artifacts (top-level ``ltvm clean``)."""
    use_json = args.json
    apply = bool(getattr(args, "apply", False))
    keep = int(getattr(args, "keep", 1))
    if keep < 0:
        return _error("--keep must be >= 0", use_json)
    older_than = getattr(args, "older_than", None)
    older_than_days: float | None = None
    if older_than is not None:
        try:
            older_than_days = float(older_than)
        except ValueError:
            return _error(
                f"--older-than must be a number of days, got {older_than!r}",
                use_json,
            )
        if older_than_days < 0:
            return _error("--older-than must be >= 0", use_json)
    force = bool(getattr(args, "force", False))
    arch_flag = getattr(args, "arch", None)
    target_arg = getattr(args, "target", None)

    from ltvm_pkg.target_config import list_targets

    if target_arg:
        targets = [target_arg]
    else:
        targets = list(list_targets())

    template_days = max(
        float(getattr(args, "template_days", 7)), older_than_days or 0
    )
    reports: list[_TargetReport] = []
    if getattr(args, "user_zfs", False):
        # Only this user's cache: a slot user on a shared host has no
        # business pruning the shared artifacts, and cannot anyway.
        targets = []
        reports += [_scan_user_modules(k, target_arg) for k in module_dir.KINDS]

    users = artifact_users.scan() if targets else artifact_users.Users()
    for what in users.unreadable:
        print(
            f"  WARNING: keeping every image and kernel: cannot read {what}",
            file=sys.stderr,
        )
    for t in targets:
        for a in _arches_for_target(t, arch_flag):
            r = _scan_target(
                t,
                a,
                keep=keep,
                older_than_days=older_than_days,
                force=force,
                users=users,
            )
            if r is not None:
                reports.append(r)

    # Their names do not say which target and arch they are of.
    if targets and not target_arg and not arch_flag:
        reports.append(_scan_old_fetches(older_than_days))
        reports.append(_scan_fork_sources(template_days))

    all_candidates = [c for r in reports for c in r.candidates]
    fetch_kept = [k for r in reports for k in r.fetch_kept]
    total_bytes = sum(c.bytes for c in all_candidates)

    # Host-wide extras, only on a full scan of the shared artifacts.
    full_scan = not target_arg and not getattr(args, "user_zfs", False)
    podman_dead: list[tuple[podman_gc.TagInfo, str]] = []
    idle: list[dict[str, Any]] = []
    idle_days = float(getattr(args, "idle_days", 14))
    if full_scan:
        if shutil.which("podman"):
            now = datetime.now(tz=timezone.utc).timestamp()
            podman_dead = [
                (t, why)
                for t, why in podman_gc.dead_tags()
                if older_than_days is None
                or (now - t.created) / 86400.0 >= older_than_days
            ]
        idle = _idle_vms(idle_days)

    # macOS build volumes: the kernel volumes nothing serves any more
    # (within the target named, if one is) and those of the kernels this
    # run deletes -- a copy should not outlive what it copies.  ccache
    # is shown, never pruned: it is a live cache with its own cap.
    volumes = _volume_report(
        target_arg,
        [c.path for c in all_candidates],
        getattr(args, "user_zfs", False),
    )

    # ---- Apply phase ----
    # Sort deepest-first so a base-variant kdir that contains nested
    # variant subdirs has the variant subdirs removed first; the
    # ancestor's rmtree still no-ops cleanly when the dir is already
    # empty.  Any candidate whose path was already swept by a parent
    # rmtree (or never existed) is recorded as removed -- the user
    # wanted it gone, and it is gone.
    removed: list[_Candidate] = []
    apply_errors: list[tuple[Path, str]] = []

    def remove(c: _Candidate) -> None:
        with artifact_lock.unused(c.path) as busy:
            if busy:
                raise OSError(busy)
            # Sizing a large tree takes a while: a VM may be new.
            if c.kind.startswith(
                ("kernel", "image")
            ) and artifact_users.scan().keeps(c.path):
                raise OSError("a VM has started to use it")
            if c.path.is_dir() and not c.path.is_symlink():
                podman_rmtree(c.path)
            else:
                c.path.unlink()

    if apply and all_candidates:
        sources = _fork_sources()
        ordered = sorted(
            all_candidates, key=lambda c: len(c.path.parts), reverse=True
        )
        for c in ordered:
            if not c.path.exists():
                removed.append(c)
                continue
            try:
                if c.kind == "fetch-temp":
                    # One may have started since the scan.
                    with _no_fetch_running(c.target, c.arch) as busy:
                        if busy:
                            raise OSError(busy)
                        podman_rmtree(c.path)
                elif c.kind in sources:
                    cache, _ = sources[c.kind]
                    if busy := cache.remove_unused(c.path, template_days):
                        raise OSError(busy)
                else:
                    remove(c)
                removed.append(c)
            except OSError as e:
                apply_errors.append((c.path, str(e)))
    if full_scan:
        from ltvm_pkg import whpx_report

        copies, errors = whpx_report.prune(
            apply=apply, older_than_days=older_than_days or 0
        )
        all_candidates += copies
        total_bytes += sum(c.bytes for c in copies)
        apply_errors += errors
        if apply:
            removed += [c for c in copies if c.path not in dict(errors)]
    removed_podman: list[str] = []
    removed_volumes: list[str] = []
    if apply:
        for t, _why in podman_dead:
            with podman_store.removing() as why_not:
                if why_not:
                    apply_errors.append((Path(t.label), why_not))
                elif podman_gc.remove_tag(t.tag):
                    removed_podman.append(t.tag)
                else:
                    apply_errors.append(
                        (
                            Path(t.label),
                            "podman rmi refused (a container uses it?)",
                        )
                    )
        stayed = [c.path.resolve() for c in all_candidates if c.path.exists()]
        for v in volumes.prune:
            tree = volumes.going.get(v["name"])
            if tree and any(under(tree, p) for p in stayed):
                continue
            if build_volumes.remove_volume(v["name"]):
                removed_volumes.append(v["name"])
            else:
                apply_errors.append(
                    (
                        Path(v["name"]),
                        "podman volume rm refused: a container uses it",
                    )
                )

    # ---- Output ----
    payload: dict[str, Any] = {
        "applied": apply,
        "candidates": [
            {
                "target": c.target,
                "arch": c.arch,
                "kind": c.kind,
                "path": str(c.path),
                "bytes": c.bytes,
                "reason": c.reason,
                "age_days": c.age_days,
            }
            for c in all_candidates
        ],
        "fetch_temp_kept": [
            {"path": str(p), "reason": why} for p, why in fetch_kept
        ],
        "removed": [str(c.path) for c in removed],
        "errors": [{"path": str(p), "error": msg} for p, msg in apply_errors],
        "total_bytes": total_bytes,
        "podman_images": [
            {
                "tag": t.tag,
                "bytes": t.size,
                "reason": why,
                "age_days": round(
                    (datetime.now(tz=timezone.utc).timestamp() - t.created)
                    / 86400.0,
                    1,
                ),
            }
            for t, why in podman_dead
        ],
        "podman_volumes": volumes.prune,
        "podman_volumes_kept": volumes.keep,
        "podman_volumes_checked": volumes.checked,
        "removed_podman": removed_podman,
        "removed_volumes": removed_volumes,
        "idle_vms": idle,
    }

    if use_json:
        print(json.dumps(payload, indent=2))
        return EXIT_ERROR if apply_errors else EXIT_OK

    if idle:
        _print_idle_vms(idle, idle_days)
        print()

    if podman_dead:
        print("Dead ltvm podman images (sizes include layers they share):")
        for t, why in podman_dead:
            print(f"  {t.label:<44} {format_bytes(t.size):>10}  {why}")
        print()

    _print_volumes(volumes)

    if fetch_kept:
        print("What a fetch unpacked, kept:")
        for p, why in fetch_kept:
            print(f"  {p}\n    -> {why}")
        print()

    if not all_candidates:
        for p, msg in apply_errors:
            print(f"  {p}: {msg}", file=sys.stderr)
        if not podman_dead and not volumes.prune:
            print(
                "Nothing else to prune." if fetch_kept else "Nothing to prune."
            )
        elif apply:
            print(f"Removed {_podman_counts(removed_podman, removed_volumes)}.")
        else:
            print("Re-run with --apply to remove them.")
        return EXIT_ERROR if apply_errors else EXIT_OK

    # Human table
    hdr = (
        f"{'target':<10} {'arch':<8} {'kind':<18} "
        f"{'age':>6} {'size':>10}  path / reason"
    )
    print(hdr)
    print("-" * len(hdr))
    for c in all_candidates:
        age = f"{c.age_days:.0f}d" if c.age_days is not None else "?"
        print(
            f"{c.target:<10} {c.arch:<8} {c.kind:<18} "
            f"{age:>6} {format_bytes(c.bytes):>10}  {c.path}"
        )
        print(f"{'':<10} {'':<8} {'':<18} {'':>6} {'':>10}    -> {c.reason}")

    print()
    if apply:
        if apply_errors:
            print(
                f"Removed {len(removed)} of {len(all_candidates)} entries; "
                f"{len(apply_errors)} failed:"
            )
            for p, msg in apply_errors:
                print(f"  {p}: {msg}")
        else:
            print(
                f"Removed {len(removed)} entries, "
                f"freed {format_bytes(total_bytes)}"
                + (
                    f", and {_podman_counts(removed_podman, removed_volumes)}."
                    if removed_podman or removed_volumes
                    else "."
                )
            )
        return EXIT_ERROR if apply_errors else EXIT_OK

    print(
        f"Would free {format_bytes(total_bytes)} across "
        f"{len(all_candidates)} entries.  Re-run with --apply to remove."
    )
    return EXIT_OK


# ------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------


def add_parsers(sub: Subparsers, common: argparse.ArgumentParser) -> None:
    """Register ``ltvm clean`` (smart prune of stale per-target
    artifacts)."""
    # Distinct from `target clean`, which wipes a single target's whole
    # arch dir.  This walks artifacts/ and prunes superseded kernels,
    # off-list groups, and orphan images.  Default is dry-run.
    sp = sub.add_parser(
        "clean",
        parents=[common],
        help="Prune stale artifacts and Windows store copies (default: dry-run)",
    )
    _clean_target = sp.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Limit to one target (default: scan every target)",
    )
    _clean_target.completer = complete_targets  # type: ignore[attr-defined]
    sp.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Actually delete (default is dry-run preview)",
    )
    sp.add_argument(
        "--keep",
        type=int,
        default=1,
        metavar="N",
        help="Keep N most recent kernel builds per declared "
        "kernels.available group (default: 1)",
    )
    sp.add_argument(
        "--older-than",
        dest="older_than",
        default=None,
        metavar="DAYS",
        help="Only consider entries older than DAYS days",
    )
    sp.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Allow pruning the latest entry of a default-kernel or "
        "variant-pinned group",
    )
    sp.add_argument(
        "--user-zfs",
        dest="user_zfs",
        action="store_true",
        default=False,
        help="Instead prune this user's own builds of ZFS (~900 MB each), "
        "MOFED's kmods, kfabric and shmrdma.ko in ~/.cache/ltvm, for "
        "kernels no longer in artifacts",
    )
    sp.add_argument(
        "--idle-days",
        dest="idle_days",
        type=float,
        default=14,
        metavar="DAYS",
        help="List VMs stopped and untouched this long (default: 14); "
        "they are listed, never removed",
    )
    sp.add_argument(
        "--template-days",
        dest="template_days",
        type=float,
        default=7,
        metavar="DAYS",
        help="Prune this user's suite queue templates and saved boots "
        "that no VM has started from for this long (default: 7)",
    )
    sp.set_defaults(func=cmd_prune)
