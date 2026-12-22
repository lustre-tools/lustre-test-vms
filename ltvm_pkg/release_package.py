"""Package, fetch, and install target artifacts.

Each (target, arch, kernel, variant) is published as a *set of zstd
tarballs* plus a JSON manifest that ties them together.  The manifest
lists every asset with its sha256 and byte-size so ``ltvm target fetch``
can verify downloads.  GitHub caps release assets at 2 GiB each, so
splitting by artifact keeps us safely under the limit -- a monolithic
tarball would exceed that for any variant carrying MOFED.

Assets per (target, arch, kernel, variant):

  manifest-<key>.json          # always published, ~1 KB
  container-<target>-<arch>[-<variant>].tar.zst  # podman save of builder
  kernel-<target>-<arch>-<kver>.tar.zst          # variant-independent
  image-<target>-<arch>-<kver>[-<variant>].tar.zst  # base.ext4 + meta
  lustre-<target>-<arch>-<kver>[-<variant>].tar.zst # optional (may be absent)

Plus, optionally and via a *separate* command (``ltvm target publish
--image``), a self-contained bootable qcow2:

  bootable-<target>-<arch>-<kver>[-<variant>].qcow2.zst

The bootable asset is not referenced by the manifest: it's a
self-service artifact for users who just want to boot the thing
without ltvm's VM runtime.

``key`` composition -- variant suffix is ``-<variant>`` for non-base,
empty string for base so pre-variant tags read naturally.  Kernel
assets deliberately omit the variant suffix because the kernel is
shared across a target's variants (see lustre_test_vms_v2-9vi).
"""

from __future__ import annotations

import errno
import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any

from . import kernel_store
from .meta_schema import require_kernel_meta
from .paths import load_meta_safe

# Compression level.  zstd -10 with --long=27 hits a sweet spot:
# about 90-95% of -19's ratio on ext4 rootfs content, at ~10x the
# throughput -- the difference between "finishes in under a minute"
# and "burns an hour on a 3 GiB image".  --long=27 unlocks a 128
# MiB window which matters a lot for the duplicate-pattern slack
# inside an ext4.
ZSTD_LEVEL = "10"
ZSTD_LONG = "27"
ZSTD_THREADS = "0"  # "0" = all cores


DEFAULT_VARIANT = "base"

# Shared with TargetConfig.resolve_kernel so the packager and the
# builder agree on which of several built kernels is the newest --
# a disagreement means publishing artifacts the build never produced.
from .target_config import (  # noqa: E402
    TargetConfig,
    kernel_dir_version_key,
    resolve_kernel_dir,
)

# Release manifest schema version.  Bump when anything about the
# published artifact layout changes -- asset names, per-variant
# scoping, compression, extraction target, kernel/module injection,
# meta.json shape, or the manifest itself.  Fetch refuses any version
# it does not explicitly recognize; there is no "we'll muddle through"
# forward-compat path.
#
# Bump history:
#   1  current layout: per-(target, arch, kernel, variant) set of
#      zstd-compressed tarballs (container + kernel + image + optional
#      lustre) plus a manifest JSON.  Image asset carries only this
#      variant's base.ext4 + meta.json; lustre-artifacts nest under a
#      variant subdir for non-base variants.
SCHEMA_VERSION = 1
SCHEMA_NAME = "ltvm-release"

# Generation of ltvm's build code, folded into every release key
# (release_tags.release_key) and recorded on built kernels and images.
# Replace it whenever a change to ltvm's build code changes what the
# artifacts contain without changing any input hash: Python that
# assembles a kernel config, lays out an image or packages a release,
# say.  Without that such a rebuild gets the same key, and so the same
# release tag, as the artifacts it differs from.  Input hashes are
# untouched by it; a kernel or image that recorded another value reads
# as stale and is rebuilt.
#
# Always a new value, never a counter: "YYYY-MM-DD-<short-reason>".
# Two pull requests replacing it then conflict on this line instead of
# merging to the same value, and the value a resolution writes matches
# neither branch's artifacts, so promote leaves them for a rebuild.
BUILD_GENERATION = "2026-11-16-keyed-releases"


def _schema_id() -> str:
    return f"{SCHEMA_NAME}/{SCHEMA_VERSION}"


def _ensure_podman() -> None:
    """Make podman usable before a fetch or publish runs it.

    On macOS this starts a stopped machine -- the idle stop leaves it
    stopped half an hour after the last build -- and holds the usage
    lock, as the build preflight does.  Taking only the lock left every
    `target fetch` after an idle stop failing `podman load` with "Cannot
    connect to Podman".
    """
    from ltvm_pkg.host_setup import check_podman_machine_macos

    check_podman_machine_macos()


def _producer_metadata() -> dict[str, str]:
    """Descriptive info about which ltvm wrote this manifest.

    Not part of the compat check -- purely for debugging ("which build
    published this?") when a release looks wrong.  Consumers MUST NOT
    key behavior off these fields; use SCHEMA_VERSION for that, and the
    manifest's top-level ``ltvm_version`` and ``ltvm_commit`` for which
    ltvm published it, which are real fields consumers may read.
    """
    from datetime import datetime, timezone

    info: dict[str, str] = {
        "built_at": datetime.now(timezone.utc).isoformat(),
    }
    # Try an in-tree build-info module first (populated at install time
    # by `sudo ./ltvm install`), then fall back to a git describe.
    try:
        # By name: the module is generated and gitignored, and mypy in a
        # tree without it reports `from . import _build_info` as an error.
        _build_info = importlib.import_module("ltvm_pkg._build_info")
        v = getattr(_build_info, "VERSION", None)
        if v:
            info["ltvm_version"] = str(v)
    except ImportError:
        pass
    if "ltvm_version" not in info:
        try:
            r = subprocess.run(
                [
                    "git",
                    "-C",
                    str(Path(__file__).parent),
                    "describe",
                    "--always",
                    "--dirty",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if r.returncode == 0 and r.stdout.strip():
                info["ltvm_version"] = r.stdout.strip()
        except FileNotFoundError:
            pass
    return info


# ---------------------------------------------------------------------------
# Key composition
# ---------------------------------------------------------------------------


def _variant_suffix(variant: str) -> str:
    """Return ``-<variant>`` or empty string when variant is base.

    Keeping the base tag free of ``-base`` makes the common case
    read naturally (e.g. ``image-rocky9-x86_64-5.14.0-611.....tar.zst``)
    and avoids invalidating the mental model of every existing user."""
    return "" if variant == DEFAULT_VARIANT else f"-{variant}"


def _container_asset_name(target: str, arch: str, variant: str) -> str:
    return f"container-{target}-{arch}{_variant_suffix(variant)}.tar.zst"


def _kernel_asset_name(target: str, arch: str, kver: str) -> str:
    # Kernel is variant-independent: same artifact serves all variants
    # of a target, so no variant suffix here.
    return f"kernel-{target}-{arch}-{kver}.tar.zst"


def _image_asset_name(target: str, arch: str, kver: str, variant: str) -> str:
    return f"image-{target}-{arch}-{kver}{_variant_suffix(variant)}.tar.zst"


def _lustre_asset_name(target: str, arch: str, kver: str, variant: str) -> str:
    return f"lustre-{target}-{arch}-{kver}{_variant_suffix(variant)}.tar.zst"


def _zfs_asset_name(target: str, arch: str, kver: str, zfs_version: str) -> str:
    # No variant suffix, for the same reason the kernel asset has none:
    # ZFS links against the kernel, which is variant-independent.  The
    # ZFS version IS in the name, because two of them can coexist under
    # one kernel and a fetcher must get the one its Lustre was built
    # against.
    return f"zfs-{target}-{arch}-{kver}-{zfs_version}.tar.zst"


def _bootable_asset_name(
    target: str, arch: str, kver: str, variant: str, ext: str = "qcow2"
) -> str:
    return (
        f"bootable-{target}-{arch}-{kver}{_variant_suffix(variant)}.{ext}.zst"
    )


def _manifest_name(target: str, arch: str, kver: str, variant: str) -> str:
    return f"manifest-{target}-{arch}-{kver}{_variant_suffix(variant)}.json"


# ---------------------------------------------------------------------------
# Compression + hashing primitives
# ---------------------------------------------------------------------------


def _sha256(path: Path, bufsize: int = 4 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(bufsize)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _check_zstd() -> None:
    """Fail fast if zstd isn't installed.  ltvm install / doctor add
    it as a prerequisite; we re-check here so the publisher gets a
    clear error instead of a subprocess FileNotFoundError."""
    import shutil

    if shutil.which("zstd") is None:
        raise RuntimeError(
            "zstd not found -- install it (e.g. `sudo dnf install zstd` "
            "or `sudo apt-get install zstd`) or run `sudo ltvm install` "
            "to pick it up alongside the other prerequisites."
        )


def _tar_create() -> tuple[list[str], dict[str, str] | None]:
    """The tar that writes a release asset, and the environment to run it in.

    macOS's bsdtar records every file's xattrs -- and APFS gives every
    file com.apple.provenance -- as AppleDouble ``._name`` entries and
    ``LIBARCHIVE.xattr`` pax headers.  GNU tar on a Linux fetcher warns
    on each of those headers, thousands per asset.  The flags are
    bsdtar's own, so it is called by path, as deploy's tar is.
    """
    from .build_volumes import BSDTAR
    from .host_setup import is_macos

    if not is_macos():
        return ["tar"], None
    return (
        [BSDTAR, "--no-mac-metadata", "--no-xattrs"],
        {**os.environ, "COPYFILE_DISABLE": "1"},
    )


def _tar_zstd(
    base_dir: Path,
    entries: list[str],
    out: Path,
    exclude: list[str] | None = None,
    dereference: bool = False,
) -> None:
    """Create ``out``.tar.zst containing *entries* relative to
    ``base_dir``.  Uses ``tar --use-compress-program`` so we get a
    single-pass pipeline with no intermediate uncompressed tarball.

    ``exclude`` paths are also relative to ``base_dir`` (tar applies
    --exclude after -C).  ``dereference`` archives what symlinks point
    at, under the link's name.
    """
    _check_zstd()
    compress_prog = f"zstd -{ZSTD_LEVEL} -T{ZSTD_THREADS} --long={ZSTD_LONG}"
    tar, env = _tar_create()
    cmd = [*tar, f"--use-compress-program={compress_prog}"]
    if dereference:
        cmd.append("-h")
    for pat in exclude or []:
        cmd += ["--exclude", pat]
    cmd += [
        "-cf",
        str(out),
        "-C",
        str(base_dir),
        *entries,
    ]
    subprocess.run(cmd, check=True, env=env)


def _declared_variant_names(target_name: str, arch: str) -> list[str]:
    """Non-base variant names declared for this target, or [].

    Used to keep a base-variant asset from swallowing the variant
    subdirectories nested inside it.  Unknown/synthetic target names
    yield [], matching _declared_default_kernel.
    """
    from .target_config import TargetConfig

    try:
        return TargetConfig(target_name, arch=arch).declared_variants()
    except (ValueError, KeyError, FileNotFoundError):
        return []


def _untar_zstd(tarball: Path, dest: Path) -> None:
    """Extract a .tar.zst into ``dest``.  ``dest`` must already exist.

    Pipes ``zstd -dc`` into ``tar -x`` rather than using GNU tar's
    ``--zstd``: BSD tar on macOS doesn't recognize ``--zstd`` (or
    ``--overwrite`` / ``--no-same-owner``).  The pipe form works on
    every host that has a tar at all.

    Fetcher always overwrites because that's the point of refetching;
    extraction runs as the invoking user (no SUDO_USER mapping
    needed) so on-disk ownership is whatever tar's default does --
    fine for an artifact tree only ltvm reads back.
    """
    _check_zstd()
    with subprocess.Popen(
        ["zstd", "-dc", str(tarball)],
        stdout=subprocess.PIPE,
    ) as p:
        try:
            subprocess.run(
                ["tar", "-xf", "-", "-C", str(dest)],
                stdin=p.stdout,
                check=True,
            )
        finally:
            if p.stdout is not None:
                p.stdout.close()
            p.wait()
        if p.returncode != 0:
            raise subprocess.CalledProcessError(
                p.returncode, ["zstd", "-dc", str(tarball)]
            )


def share_base_images(target_dir: Path) -> None:
    """Make the base images readable by every VM user.

    Published tarballs carry base.ext4 as 0600, and a QEMU running as the
    user who creates a VM opens it as a read-only backing file.
    """
    from .priv import chmod_regular

    for img in _base_images(target_dir):
        try:
            mode = img.lstat().st_mode & 0o7777
            # A chmod moves ctime, which image_store reads as a change.
            if mode & 0o044 != 0o044:
                chmod_regular(img, mode | 0o044)
        except OSError:
            pass


def _base_images(target_dir: Path) -> list[Path]:
    """Every image file under *target_dir*, current or not."""
    from .image_store import image_files

    images = target_dir / "images"
    dirs = [p for p in images.glob("*") if p.is_dir()]
    dirs += [p for p in images.glob("*/*") if p.is_dir()]
    return sorted(img for d in dirs for img in image_files(d))


def _install_fetched_images(staging: Path, output_base: Path) -> None:
    """Move an extracted image asset from *staging* into place.

    Each image goes in under a versioned name (image_store), never over
    a file an existing VM overlay may be backed by.
    """
    from .image_build import _kmod_images
    from .image_store import LEGACY, current_image, install_image

    # Per image dir: the meta.json and current image it had before.
    before: dict[Path, tuple[dict, Path | None]] = {}
    installed: dict[Path, Path] = {}
    for src in sorted(staging.rglob("*")):
        if not src.is_file() or src.is_symlink():
            continue
        rel = src.relative_to(staging)
        dest_dir = output_base / rel.parent
        dest_dir.mkdir(parents=True, exist_ok=True)
        if dest_dir not in before:
            before[dest_dir] = (
                load_meta_safe(dest_dir / "meta.json") or {},
                current_image(dest_dir),
            )
        if src.name == LEGACY:
            installed[dest_dir] = install_image(src, dest_dir)
        else:
            os.replace(src, dest_dir / src.name)
    # A fetched meta.json describes only the fetched image: carry over
    # which older image files have shmrdma.ko, for the VMs on them.
    for dest_dir, image in installed.items():
        meta_path = dest_dir / "meta.json"
        meta = load_meta_safe(meta_path)
        if meta is None:
            continue
        prev_meta, prev_image = before[dest_dir]
        has = bool(meta.get("shmrdma_kmod"))
        names = _kmod_images(prev_meta, prev_image, image, has)
        if len(names) > 1 or "shmrdma_kmod_images" in meta:
            meta["shmrdma_kmod_images"] = names
            meta_path.write_text(json.dumps(meta, indent=2) + "\n")


# What says that the artifact around it is there, and the name it is
# kept under while an install replaces that artifact.
_MARKERS = ("meta.json", ".ltvm-snapshot.json")
REPLACED = ".replaced"


# The directories below <target>/<arch> that assets go to.
_TOPS = ("container", "images", "kernels")


def staging_prefix(target: str, arch: str) -> str:
    """How the names of a fetch's temporary directories start."""
    return f".ltvm-fetch-{target}-{arch}."


def remove_stale_staging(target: str, arch: str, arch_dir: Path) -> None:
    """Remove what killed fetches of this target and arch left behind.
    Only for a caller that holds the lock against running ones."""
    for d in (arch_dir, *(arch_dir / t for t in _TOPS)):
        for left in d.glob(f"{staging_prefix(target, arch)}*"):
            shutil.rmtree(left, ignore_errors=True)


def _staging_parent(arch_dir: Path, kind: str) -> Path:
    """Where to unpack an asset: *arch_dir*, unless the directory it goes
    to is on another file system."""
    top = arch_dir / {"container": "container", "image": "images"}.get(
        kind, "kernels"
    )
    if top.is_dir() and top.stat().st_dev != arch_dir.stat().st_dev:
        return top
    return arch_dir


def _install_unpacked(staging: Path, output_base: Path) -> None:
    """Rename an unpacked asset's files from *staging* into place, over
    those already there; files the asset does not carry stay.

    The markers go aside first and come back last, so an install that
    dies partway reads as missing, not as whole.
    """
    # The asset names no directory above its artifact, so a link there
    # is followed; below, one is replaced (_move).
    src, dst = staging, output_base
    while True:
        entries = sorted(src.iterdir())
        if len(entries) != 1 or not _real_dir(entries[0]):
            break
        src, dst = entries[0], dst / entries[0].name
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not _real_dir(dst) and _move_dir(src, dst):
        return

    markers = [e.name for e in entries if e.name in _MARKERS]
    aside = []
    moved: list[Path] = []
    try:
        for name in markers:
            if (dst / name).exists():
                os.replace(dst / name, dst / (name + REPLACED))
                aside.append(name)
        for entry in entries:
            if entry.name not in markers:
                _move(entry, dst / entry.name, moved)
        for name in markers:
            _move(src / name, dst / name, moved)
    except BaseException:
        if not moved:
            for name in aside:
                os.replace(dst / (name + REPLACED), dst / name)
        raise
    for name in markers:
        (dst / (name + REPLACED)).unlink(missing_ok=True)


def _real_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _move_dir(src: Path, to: Path) -> bool:
    """Rename a directory to *to*, which is not one, in one step.  On
    another file system, make an empty *to* and return False."""
    if os.path.lexists(to):
        to.unlink()
    try:
        os.replace(src, to)
        return True
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    to.mkdir()
    shutil.copymode(src, to)
    return False


def _move(src: Path, to: Path, moved: list[Path]) -> None:
    """Move *src* to *to*, merging directories, and add to *moved* what
    was put in place."""
    if _real_dir(src):
        if _real_dir(to) or not _move_dir(src, to):
            for entry in sorted(src.iterdir()):
                _move(entry, to / entry.name, moved)
            return
    else:
        try:
            os.replace(src, to)
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
            tmp = to.with_name(f"{to.name}.ltvm-fetch")
            tmp.unlink(missing_ok=True)
            shutil.copy2(src, tmp, follow_symlinks=False)
            os.replace(tmp, to)
    moved.append(to)


def _forget_other_kernel_build(
    arch_dir: Path, kdir: Path, incoming: Path
) -> None:
    """Drop the release tags that vouch for the kernel in *kdir* when
    the one about to replace it is another build of the same version.

    Every variant of a kernel shares *kdir*, but each has an image with
    the modules of the build it was released with.
    """
    from .cli.util import release_tag_dir, release_tag_file

    new = load_meta_safe(incoming / "meta.json")
    # After an install that died: that one compared itself with the same.
    old = load_meta_safe(kdir / "meta.json") or load_meta_safe(
        kdir / f"meta.json{REPLACED}"
    )
    if new is None or old is None or new == old:
        return
    kver = str(new.get("kernel_version", ""))
    suffix = release_tag_file(arch_dir, kver, "").name
    dropped = []
    for tag in sorted(release_tag_dir(arch_dir).glob("*")):
        if tag.name.endswith(suffix):
            tag.unlink(missing_ok=True)
            dropped.append(tag.name.removesuffix(suffix))
    if dropped:
        print(
            f"warning: this release brings its own build of kernel {kver}, "
            f"and these variants fetched before were made for another: "
            f"{', '.join(dropped)}.  New VMs of theirs may fail to load "
            f"modules.  Fetching one again brings its kernel back, for every "
            f"variant: they work side by side only when published from one "
            f"kernel build.",
            file=sys.stderr,
        )


def _zstd_file(src: Path, dst: Path) -> None:
    """Compress a single file (not a directory) to ``dst``.zst.
    Used for the bootable qcow2 asset where wrapping a qcow2 in a
    tar would add no structure and just slow things down."""
    _check_zstd()
    subprocess.run(
        [
            "zstd",
            f"-{ZSTD_LEVEL}",
            f"-T{ZSTD_THREADS}",
            f"--long={ZSTD_LONG}",
            "-f",
            "-o",
            str(dst),
            str(src),
        ],
        check=True,
    )


def _unzstd_file(src: Path, dst: Path) -> None:
    _check_zstd()
    subprocess.run(
        ["zstd", "-d", "-f", "-o", str(dst), str(src)],
        check=True,
    )


# ---------------------------------------------------------------------------
# Artifact discovery
# ---------------------------------------------------------------------------


def _resolve_kernel(
    output_dir: Path,
    kernel: str | None,
    default_kernel: str | None = None,
) -> tuple[str, Path]:
    """Resolve kernel name and directory under ``output_dir/kernels``.

    Disk dirs are named ``<short>-<fullkernel>`` (e.g.
    ``5.14-rhel9.5-5.14.0-503.40.1.el9_5``); ``targets.yaml`` and most
    user-facing args use just the short prefix (``5.14-rhel9.5``).
    Either form is accepted; the match itself is done by
    target_config.resolve_kernel_dir, shared with the builder.

    With no ``kernel``, package the target's ``default_kernel`` -- the
    same kernel `ltvm build` would act on with no --kernel.  Publishing
    a non-default kernel is an explicit ``--kernel <name>``.

    Deciding that here by scanning for the newest built kernel instead
    made publish answer a different question than build: with rocky10's
    10.0 default and 10.1 also built, `ltvm build all rocky10` operated
    on 10.0 while `ltvm target publish rocky10` packaged 10.1 -- naming
    the release for a kernel the operator never asked to publish.  The
    scan survives only as the fallback for a ``target_name`` that isn't
    in targets.yaml (export_build_container accepts synthetic names),
    where there is no default to consult.
    """
    kernels_dir = output_dir / "kernels"

    explicit = kernel is not None
    if kernel is None and default_kernel is not None:
        kernel = default_kernel

    if kernel is not None:
        name = resolve_kernel_dir(kernels_dir, kernel, warn=explicit)
        # A miss returns the name unchanged, so the path we hand back
        # names what the caller asked for and the downstream "missing
        # artifacts" error stays legible.
        return name, kernels_dir / name

    if not kernels_dir.is_dir():
        raise ValueError(
            f"No kernels/ directory in {output_dir}. "
            f"Run 'ltvm build kernel <target>' to build one."
        )

    candidates = [
        d
        for d in kernels_dir.iterdir()
        if d.is_dir() and (d / "vmlinux").exists()
    ]
    if not candidates:
        raise ValueError(
            f"No kernel with vmlinux found under {kernels_dir}. "
            f"Run 'ltvm build kernel <target>' to build one."
        )
    chosen = max(candidates, key=lambda p: kernel_dir_version_key(p.name))
    return chosen.name, chosen


def _declared_default_kernel(
    target_name: str, arch: str, variant: str = DEFAULT_VARIANT
) -> str | None:
    """The kernel this (target, variant) acts on when none is given.

    Must honor the variant's kernel pin, not just the target default:
    rocky9's mofed-24 pins 5.14-rhel9.5 while the target defaults to
    5.14-rhel9.7, and `ltvm build all --variant mofed-24` builds the
    pinned one.  Naming the target default here sends the packager
    looking under a kernel the variant is forbidden to use, so
    publishing a pinned variant dies on missing artifacts.

    Returns None when ``target_name`` isn't a configured target, so the
    packager still works for the synthetic names export_build_container
    accepts.
    """
    from .target_config import TargetConfig

    try:
        return TargetConfig(
            target_name, arch=arch, variant=variant
        ).declared_kernel
    except (ValueError, KeyError, FileNotFoundError):
        return None


def _variant_paths(
    output_dir: Path, kernel_name: str, variant: str
) -> dict[str, Path]:
    """Return the on-disk paths an artifact ``set`` lives at for the
    given variant, matching TargetConfig's layout convention (base
    variant uses the pre-variant paths; non-base nests one deeper).
    """
    variant_segment = "" if variant == DEFAULT_VARIANT else f"/{variant}"
    return {
        "container_dir": Path(f"{output_dir}/container{variant_segment}"),
        "kernel_dir": output_dir / "kernels" / kernel_name,
        "image_dir": Path(
            f"{output_dir}/images/{kernel_name}{variant_segment}"
        ),
    }


# ---------------------------------------------------------------------------
# Build-container export (podman save)
# ---------------------------------------------------------------------------


_LOADED_RE = re.compile(r"^Loaded image(?:\(s\))?:\s*(.+)$", re.M)


def loaded_image_ref(output: str) -> str | None:
    """The image `podman load` reports loading: a name, for an archive
    that carries one, or the bare id, for one saved by id."""
    m = _LOADED_RE.search(output or "")
    if m is None:
        return None
    ref = m.group(1).split(",")[0].strip()
    return ref.removeprefix("sha256:") or None


def load_container_archive(archive: Path, tag: str) -> str:
    """``podman load`` a build container archive and tag what it loads
    as ``tag``, the name every caller looks the container up by.

    Archives published since the container has been exported by its id
    carry no tag; older ones carry ``tag`` itself, and tagging them
    again changes nothing.  Raises RuntimeError on failure.
    """
    try:
        load = subprocess.run(
            ["podman", "load", "-i", str(archive)],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        raise RuntimeError(
            "podman not found -- install podman to load the build container"
        )
    if load.returncode != 0:
        raise RuntimeError(
            f"podman load failed (rc={load.returncode}) for {archive}: "
            f"{load.stderr.strip()}"
        )
    ref = loaded_image_ref(load.stdout)
    if ref is None:
        raise RuntimeError(
            f"podman load of {archive} did not say which image it loaded"
        )
    tagged = subprocess.run(
        ["podman", "tag", ref, tag], capture_output=True, text=True
    )
    if tagged.returncode != 0:
        raise RuntimeError(
            f"podman tag {ref} {tag} failed (rc={tagged.returncode}): "
            f"{tagged.stderr.strip()}"
        )
    return ref


def load_saved_container(tc: TargetConfig) -> bool:
    """Load a fetched or published build container into this user's store."""
    archive = tc.container_output_dir() / "image.tar"
    if not archive.is_file():
        return False
    print(f"Loading build container from {archive}", file=sys.stderr)
    try:
        load_container_archive(archive, tc.container_tag)
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return False
    return True


def container_image_id(tag: str) -> str | None:
    """The id of the podman image ``tag`` names, or None."""
    try:
        r = subprocess.run(
            ["podman", "image", "inspect", "--format", "{{.Id}}", tag],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return None
    out = r.stdout.strip()
    return out if r.returncode == 0 and out else None


def check_build_container(
    target_name: str,
    output_dir: str | Path,
    arch: str = "x86_64",
    variant: str = DEFAULT_VARIANT,
) -> str:
    """The id of the build container this artifacts dir built, after
    checking podman's shared tag still names it; read-only.  Raises
    RuntimeError when it does not, or when the container's meta.json
    records no id (built before ltvm recorded one).

    The tag is shared by every checkout and artifacts dir of this user,
    so it can name a container another checkout built since.
    """
    from ltvm_pkg.target_config import build_container_tag

    output_dir = Path(output_dir)
    container_tag = build_container_tag(target_name, arch, variant)
    container_dir = _variant_paths(output_dir, "__unused__", variant)[
        "container_dir"
    ]
    _ensure_podman()
    try:
        check = subprocess.run(
            ["podman", "image", "exists", container_tag],
            capture_output=True,
        )
    except FileNotFoundError:
        raise RuntimeError(
            "podman not found -- install podman to package targets"
        )
    v_hint = "" if variant == DEFAULT_VARIANT else f" --variant {variant}"
    if check.returncode != 0:
        raise RuntimeError(
            f"Build container '{container_tag}' not found in podman storage.\n"
            f"  Run: ltvm build container {target_name}{v_hint}"
        )
    meta = load_meta_safe(container_dir / "meta.json") or {}
    want = meta.get("image_id")
    if not want:
        raise RuntimeError(
            f"{container_dir / 'meta.json'} does not record which podman "
            f"image the build container is (built before ltvm recorded "
            f"it), so the one tagged '{container_tag}' cannot be checked.\n"
            f"  Run: ltvm build container {target_name}{v_hint}"
        )
    got = container_image_id(container_tag)
    if got != want:
        raise RuntimeError(
            f"the podman image tagged '{container_tag}' ({got or 'unknown'}) "
            f"is not the build container {container_dir / 'meta.json'} "
            f"describes ({want}): another checkout may have built it "
            f"since.\n  Run: ltvm build container {target_name}{v_hint}"
        )
    return str(want)


def export_build_container(
    target_name: str,
    output_dir: str | Path,
    arch: str = "x86_64",
    variant: str = DEFAULT_VARIANT,
) -> Path:
    """``podman save`` the builder container to ``container[/<variant>]/image.tar``.

    The base-variant tag is ``ltvm-build-<target>[-<arch>]``; variant
    tags gain a ``-<variant>`` suffix (see target_config.build_container_tag).
    The written path follows the same base/variant split TargetConfig
    uses for all other artifacts.  Only the container
    check_build_container verifies is exported.
    """
    from ltvm_pkg.target_config import build_container_tag

    output_dir = Path(output_dir)
    container_tag = build_container_tag(target_name, arch, variant)
    container_dir = _variant_paths(output_dir, "__unused__", variant)[
        "container_dir"
    ]
    container_dir.mkdir(parents=True, exist_ok=True)
    image_tar = container_dir / "image.tar"
    want = check_build_container(target_name, output_dir, arch, variant)

    print(f"  Exporting build container '{container_tag}' -> {image_tar}")
    if image_tar.exists():
        image_tar.unlink()
    # By the id just checked, not the tag, which another checkout could
    # move meanwhile.  The archive then carries no tag, so every loader
    # tags what it loads (load_container_archive).  `podman save -o`
    # rather than a push to a docker-archive: a remote podman (a Mac's
    # podman machine) streams a save to the client and cannot push to
    # a local archive.
    r = subprocess.run(
        ["podman", "save", "-o", str(image_tar), want],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"podman save failed (rc={r.returncode}) for {container_tag} "
            f"({want}): {r.stderr.strip()}"
        )

    size_mb = image_tar.stat().st_size / (1024 * 1024)
    print(f"    Container image: {size_mb:.0f} MB")
    return image_tar


# ---------------------------------------------------------------------------
# Lustre snapshot (unchanged API, light internal cleanup)
# ---------------------------------------------------------------------------


def _lustre_commit(lustre_tree: Path) -> str | None:
    """The HEAD commit of *lustre_tree*, or None when the tree is not a
    git checkout (a copy or a ``git archive`` export)."""
    if not (lustre_tree / ".git").exists():
        return None
    try:
        r = subprocess.run(
            ["git", "-C", str(lustre_tree), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as e:
        raise RuntimeError(
            f"git not found; cannot record lustre_commit for {lustre_tree}"
        ) from e
    if r.returncode != 0:
        raise RuntimeError(
            f"git rev-parse HEAD failed for {lustre_tree} "
            f"(rc={r.returncode}): {(r.stderr or '').strip()}"
        )
    commit = r.stdout.strip()
    if not commit:
        raise RuntimeError(
            f"git rev-parse HEAD returned empty output for {lustre_tree}"
        )
    return commit


def snapshot_lustre(
    lustre_tree: str | Path,
    output_dir: str | Path,
    target: str,
    kernel: str | None = None,
    arch: str = "x86_64",
    variant: str = DEFAULT_VARIANT,
) -> Path:
    """Snapshot the Lustre staging tree into
    ``kernels/<kver>/lustre-artifacts[/<variant>]/`` so the packager
    can bundle a prebuilt Lustre alongside the kernel.  Staging comes
    from the per-tree dir written by ``ltvm build lustre``.

    For non-base variants, the snapshot nests under a ``<variant>/``
    subdir so base-variant and MOFED-variant Lustre can coexist.
    """
    from .lustre_build import staging_path

    lustre_tree = Path(lustre_tree).resolve()
    output_dir = Path(output_dir)

    kernel_name, kernel_dir = _resolve_kernel(
        output_dir, kernel, _declared_default_kernel(target, arch, variant)
    )

    staging_src = staging_path(
        lustre_tree, target, arch=arch, kernel=kernel_name, variant=variant
    )
    if not staging_src.is_dir():
        v_hint = "" if variant == DEFAULT_VARIANT else f" --variant {variant}"
        raise ValueError(
            f"No staging directory at {staging_src} -- "
            f"run `ltvm build lustre {target} --kernel {kernel_name} "
            f"--lustre-tree {lustre_tree}{v_hint}` first"
        )

    ko_files = list(staging_src.rglob("*.ko"))
    if not ko_files:
        raise ValueError(
            f"Staging dir {staging_src} has no .ko files -- "
            f"`ltvm build lustre` may have failed"
        )

    # Verify the staging modules match the target kernel via vermagic.
    # This must not be conditional on the meta being readable: guarding
    # the whole check with `if meta is not None` meant a kernel dir with
    # a missing or corrupt meta.json (interrupted build, hand-copied
    # tree) let a mismatched staging tree be snapshotted silently, and a
    # later kernel rebuild that rewrote meta.json left that stale
    # snapshot publishable.
    meta_file = kernel_dir / "meta.json"
    meta = load_meta_safe(meta_file)
    if meta is None:
        raise RuntimeError(
            f"kernel meta.json missing or unreadable at {meta_file} -- "
            f"cannot confirm the staged modules match this kernel; "
            f"rebuild the kernel"
        )
    require_kernel_meta(meta, meta_file)
    expected_kver = meta["kernel_version"]
    sample = ko_files[0]
    from .paths import read_modinfo_field

    vermagic = read_modinfo_field(sample, "vermagic")
    if not vermagic:
        raise RuntimeError(
            f"could not read vermagic from {sample}; the file "
            f"may not be a valid kernel module"
        )
    parts = vermagic.split()
    actual_kver = parts[0] if parts else ""
    if actual_kver != expected_kver:
        raise ValueError(
            f"Lustre modules built for {actual_kver} but target "
            f"kernel is {expected_kver}\n"
            f"  Rebuild: ltvm build lustre <target> --force"
        )

    dest_parent = kernel_dir / "lustre-artifacts"
    dest = dest_parent if variant == DEFAULT_VARIANT else dest_parent / variant
    print(f"  Snapshotting Lustre staging tree to {dest}")
    print(f"    Staging: {staging_src}")
    print(f"    Source:  {lustre_tree}")
    print(f"    Kernel:  {kernel_name}")
    print(f"    Variant: {variant}")
    print(f"    Modules: {len(ko_files)} .ko files")

    dest.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "rsync",
            "-a",
            "--delete",
            str(staging_src) + "/",
            str(dest) + "/",
        ],
        check=True,
    )

    lustre_commit = _lustre_commit(lustre_tree)

    # Which ZFS this Lustre was built against, if any.  build_lustre
    # records it in the staging meta, which the rsync above copied in;
    # lifting it to the snapshot is what lets package_target decide
    # whether to publish a ZFS asset without re-deriving it.
    staged_meta = load_meta_safe(dest / ".ltvm-staging-meta.json")
    zfs_version = (
        staged_meta.get("zfs_version")
        if isinstance(staged_meta, dict)
        else None
    )

    snap_meta = {
        "source": str(lustre_tree),
        "kernel": kernel_name,
        "variant": variant,
        "ko_count": len(ko_files),
        "lustre_commit": lustre_commit,
        "zfs_version": zfs_version,
    }
    (dest / ".ltvm-snapshot.json").write_text(
        json.dumps(snap_meta, indent=2) + "\n"
    )
    print(
        f"    Lustre commit: "
        f"{lustre_commit[:12] if lustre_commit else 'none (not a git checkout)'}"
    )
    if zfs_version:
        print(f"    ZFS:           {zfs_version}")
    return dest


# ---------------------------------------------------------------------------
# Packaging: emit split assets + manifest
# ---------------------------------------------------------------------------


def _snapshot_zfs_version(lustre_src: Path) -> str | None:
    """The ZFS version the snapshotted Lustre was built against.

    Prefers the snapshot meta, which snapshot_lustre writes, and falls
    back to the staging meta it copied in -- so a snapshot taken by an
    ltvm that predates the field still publishes its ZFS.
    """
    for name in (".ltvm-snapshot.json", ".ltvm-staging-meta.json"):
        meta = load_meta_safe(lustre_src / name)
        if isinstance(meta, dict):
            v = meta.get("zfs_version")
            if v:
                return str(v)
    return None


def _asset_entry(kind: str, path: Path, tar_base: Path) -> dict[str, Any]:
    """Build a manifest entry for a packaged asset."""
    stat = path.stat()
    return {
        "kind": kind,
        "name": path.name,
        "size": stat.st_size,
        "sha256": _sha256(path),
    }


def package_target(
    target_name: str,
    output_dir: str | Path,
    kernel: str | None = None,
    dest_dir: str | Path | None = None,
    arch: str = "x86_64",
    variant: str = DEFAULT_VARIANT,
    include_lustre: bool = True,
) -> dict[str, Path]:
    """Emit the split-asset release for (target, arch, kernel, variant).

    Steps:
      1. Re-export the build container with podman save so the bundled
         image.tar is fresh (mandatory -- a package without a builder
         is useless to the fetcher).
      2. Compress each asset (container / kernel / image / lustre) into
         its own ``.tar.zst`` under ``dest_dir``.
      3. Write a JSON manifest tying the assets together with sha256s
         so ``fetch_target`` can verify downloads.

    Returns a dict of ``{kind: path}`` including the manifest.  The
    ``bootable`` asset is emitted by the separate ``package_bootable``
    function because it's a standalone artifact, not part of the
    ecosystem package.
    """
    _check_zstd()
    output_dir = Path(output_dir)

    # Always re-export the container before packaging so the published
    # image.tar matches whatever is currently tagged in podman.
    export_build_container(target_name, output_dir, arch=arch, variant=variant)

    kernel_name, kernel_dir = _resolve_kernel(
        output_dir, kernel, _declared_default_kernel(target_name, arch, variant)
    )
    paths = _variant_paths(output_dir, kernel_name, variant)

    # Sanity: container/kernel/image must exist; lustre is optional.
    required = {
        "container": paths["container_dir"] / "image.tar",
        "kernel_vmlinux": kernel_dir / "vmlinux",
        "kernel_vmlinuz": kernel_dir / "vmlinuz",
        "kernel_build_tree": kernel_dir / "build-tree",
        "kernel_modules": kernel_dir / "modules",
        "image_dir": paths["image_dir"],
    }
    missing = [k for k, p in required.items() if not p.exists()]
    if missing:
        raise ValueError(
            f"missing artifacts for {target_name}/{arch}/{kernel_name}"
            f"/{variant}: {', '.join(missing)}\n"
            f"  Run: ltvm build all {target_name}"
            + (f" --variant {variant}" if variant != DEFAULT_VARIANT else "")
        )

    # Require the current image (image_store) -- mke2fs writes a temp
    # ltvm-image-XXXXXXXX.ext4 first and renames it once the build is
    # complete, but interrupted builds leave 0-byte (or stale, full-
    # size but non-renamed) temp files alongside the real image.
    # A glob("*.ext4") then picks one of those, and the published
    # release ships a broken image asset.
    #
    # This used to fall back to the first non-empty *.ext4 whenever
    # base.ext4 was missing or zero-length -- doing exactly what the
    # paragraph above warns about.  Such an asset extracted cleanly
    # and then read as "not built": `ltvm create` failed on a target
    # that had just been fetched successfully.
    from .image_store import CURRENT, current_image, is_image_name

    current = current_image(paths["image_dir"])
    if current is None or current.stat().st_size == 0:
        strays = sorted(
            p.name
            for p in paths["image_dir"].glob("*.ext4")
            if not is_image_name(p.name)
            and p.name != CURRENT
            and p.stat().st_size > 0
        )
        hint = (
            f"\n  ({', '.join(strays)} is a leftover mke2fs temp file, "
            f"not a usable image -- the build it came from did not finish)"
            if strays
            else ""
        )
        raise ValueError(
            f"no usable image in {paths['image_dir']} -- did "
            f"`ltvm build image` finish successfully?{hint}"
        )
    image_ext4 = current

    # Read version for naming.
    kmeta = load_meta_safe(kernel_dir / "meta.json")
    if kmeta is None:
        raise RuntimeError(
            f"kernel meta.json missing at {kernel_dir / 'meta.json'}"
        )
    require_kernel_meta(kmeta, kernel_dir / "meta.json")
    kver = kmeta["kernel_version"]

    if dest_dir is None:
        # Scope staging under artifacts/publish/<target>-<arch>-<variant>/
        # so two concurrent `ltvm target publish` runs for different
        # variants of the same target don't clobber each other's
        # kernel-*.tar.zst (kernel assets are variant-independent and
        # therefore share an asset name).  Keeping staging out of
        # artifacts/ itself also stops packaging litter from ending up
        # next to build artifacts.
        dest_dir = (
            output_dir.parent.parent
            / "publish"
            / f"{target_name}-{arch}-{variant}"
        )
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    # Relative-to-artifacts-root paths for tar entries so extraction
    # lands back at artifacts/<target>/<arch>/... verbatim.
    tar_base = output_dir.parent.parent  # == ARTIFACTS_DIR
    assets: dict[str, Path] = {}

    # ---- container asset ----
    # For the base variant container_dir is container/, which also
    # hosts the nested container/<variant>/ dirs -- same shape as the
    # image asset below.  Without the filter a base publish carries the
    # MOFED builder too (roughly doubling the asset), and a base fetch
    # then extracts container/<variant>/meta.json, which makes
    # `ltvm build status --variant <v>` report the variant container as
    # built when fetch only ever `podman load`ed the base one.
    cont_rel = paths["container_dir"].relative_to(tar_base)
    cont_asset = dest_dir / _container_asset_name(target_name, arch, variant)
    print(f"  [container] {cont_asset.name}")
    cont_exclude = (
        [f"{cont_rel}/{v}" for v in _declared_variant_names(target_name, arch)]
        if variant == DEFAULT_VARIANT
        else []
    )
    _tar_zstd(tar_base, [str(cont_rel)], cont_asset, exclude=cont_exclude)
    assets["container"] = cont_asset

    # ---- kernel asset (variant-independent; same bytes for all variants) ----
    kernel_rel = kernel_dir.relative_to(tar_base)
    kern_asset = dest_dir / _kernel_asset_name(target_name, arch, kver)
    # Exclude lustre-artifacts/ from the kernel asset; it gets its own.
    # tar --exclude is applied after -C, so the path is relative to the
    # content being added (``kernels/<kver>/lustre-artifacts``).
    print(f"  [kernel]    {kern_asset.name}")
    _check_zstd()
    tar, env = _tar_create()
    subprocess.run(
        [
            *tar,
            f"--use-compress-program=zstd -{ZSTD_LEVEL} -T{ZSTD_THREADS} --long={ZSTD_LONG}",
            "--exclude",
            f"{kernel_rel}/lustre-artifacts",
            # MOFED kmods are variant content living under
            # kernels/<kver>/mofed-kmods/.  The container, image and
            # lustre assets all filter their variant subdirs to stay
            # under GitHub's 2 GiB cap; this one did not, so publishing
            # the *base* release after building the mofed-24 variant
            # shipped the kmod RPMs to every base fetcher, which has no
            # MOFED userspace to use them with.
            "--exclude",
            f"{kernel_rel}/mofed-kmods",
            # ZFS is an opt-in per-build artifact living under
            # kernels/<kver>/zfs/<version>/.  It is hundreds of MB of
            # source tree plus a DESTDIR install, and a fetcher who
            # never passes --zfs has no use for it -- so it is built
            # locally on demand rather than published.
            "--exclude",
            f"{kernel_rel}/zfs",
            # The versioned links to this and earlier kernels
            # (kernel_store): the asset carries the current one as
            # vmlinuz, as it always has, and fetch versions it.
            "--exclude",
            f"{kernel_rel}/vmlinuz-*",
            "--exclude",
            f"{kernel_rel}/vmlinux-*",
            "-cf",
            str(kern_asset),
            "-C",
            str(tar_base),
            str(kernel_rel),
        ],
        check=True,
        env=env,
    )
    assets["kernel"] = kern_asset

    # ---- image asset ----
    # image_dir for base is <kernel>/ which also hosts sibling variant
    # subdirs (mofed/) and any bootable-*.qcow2 emitted by `target
    # export`.  Package only the ext4 + meta.json that belong to THIS
    # variant -- without this filter the base asset would include the
    # MOFED image and the export qcow2 and blow past GitHub's 2 GiB
    # per-asset cap.
    # The asset carries the current image as base.ext4, the name every
    # fetcher expects, whatever it is called here: tar it through a
    # tree of symlinks with -h.
    img_asset = dest_dir / _image_asset_name(target_name, arch, kver, variant)
    print(f"  [image]     {img_asset.name}")
    image_rel = paths["image_dir"].relative_to(tar_base)
    with tempfile.TemporaryDirectory(prefix="ltvm-publish-") as td:
        link_dir = Path(td) / image_rel
        link_dir.mkdir(parents=True)
        (link_dir / "base.ext4").symlink_to(image_ext4.resolve())
        image_members = [str(image_rel / "base.ext4")]
        image_meta = paths["image_dir"] / "meta.json"
        if image_meta.exists():
            (link_dir / "meta.json").symlink_to(image_meta.resolve())
            image_members.append(str(image_rel / "meta.json"))
        _tar_zstd(Path(td), image_members, img_asset, dereference=True)
    assets["image"] = img_asset

    # ---- lustre asset (optional) ----
    lustre_parent = kernel_dir / "lustre-artifacts"
    lustre_src = (
        lustre_parent if variant == DEFAULT_VARIANT else lustre_parent / variant
    )
    if (
        include_lustre
        and lustre_src.is_dir()
        and (lustre_src / ".ltvm-snapshot.json").exists()
    ):
        lustre_rel = lustre_src.relative_to(tar_base)
        lus_asset = dest_dir / _lustre_asset_name(
            target_name, arch, kver, variant
        )
        print(f"  [lustre]    {lus_asset.name}")
        # Same nesting as the container and image assets: for base,
        # lustre-artifacts/ contains lustre-artifacts/<variant>/.
        lus_exclude = (
            [
                f"{lustre_rel}/{v}"
                for v in _declared_variant_names(target_name, arch)
            ]
            if variant == DEFAULT_VARIANT
            else []
        )
        _tar_zstd(tar_base, [str(lustre_rel)], lus_asset, exclude=lus_exclude)
        assets["lustre"] = lus_asset

    # ---- zfs asset (optional) ----
    # Published only when the Lustre being published was itself built
    # with ZFS: osd_zfs.ko is linked against one specific ZFS build, so
    # the asset's job is to carry that exact one to the fetcher.  No
    # ZFS in the build, no asset -- which is what keeps ZFS off every
    # release of a target nobody builds it for.
    #
    # staging/ only, not src/.  The fetcher needs the DESTDIR tree to
    # install into a VM (48 MB compressed); src/ is only needed to
    # *build* Lustre --with-zfs, adds 180 MB, and `ltvm build zfs`
    # reproduces it in well under two minutes.  A fetched artifact
    # therefore reads as stale to `ltvm build zfs`, which is correct:
    # it has no source to configure against.
    zfs_version = (
        _snapshot_zfs_version(lustre_src) if "lustre" in assets else None
    )
    if zfs_version:
        zfs_art = kernel_dir / "zfs" / zfs_version
        zfs_staging = zfs_art / "staging"
        if zfs_staging.is_dir():
            zfs_asset = dest_dir / _zfs_asset_name(
                target_name, arch, kver, zfs_version
            )
            print(f"  [zfs]       {zfs_asset.name}")
            zfs_members = [str(zfs_staging.relative_to(tar_base))]
            zfs_meta = zfs_art / "meta.json"
            if zfs_meta.exists():
                zfs_members.append(str(zfs_meta.relative_to(tar_base)))
            _tar_zstd(tar_base, zfs_members, zfs_asset)
            assets["zfs"] = zfs_asset
        else:
            print(
                f"  [zfs]       SKIPPED: Lustre was built against ZFS "
                f"{zfs_version} but {zfs_staging} is missing"
            )
            zfs_version = None

    # ---- manifest ----
    from .release_tags import this_ltvm_commit, this_ltvm_version

    manifest = {
        "schema": _schema_id(),
        # The publishing ltvm's version and commit (release_tags), for
        # consumers to order releases by; also in the release notes.
        "ltvm_version": this_ltvm_version(),
        "ltvm_commit": this_ltvm_commit(),
        "producer": _producer_metadata(),
        "target": target_name,
        "arch": arch,
        "kernel": kernel_name,
        "kernel_version": kver,
        "variant": variant,
        "assets": [
            _asset_entry(kind, path, tar_base) for kind, path in assets.items()
        ],
    }
    if zfs_version:
        manifest["zfs_version"] = zfs_version
    # Pick up lustre_commit from the snapshot meta if present.
    if "lustre" in assets:
        snap_meta = load_meta_safe(lustre_src / ".ltvm-snapshot.json")
        if snap_meta is not None:
            manifest["lustre_commit"] = snap_meta.get("lustre_commit")

    manifest_path = dest_dir / _manifest_name(target_name, arch, kver, variant)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    assets["manifest"] = manifest_path

    total_mb = sum(p.stat().st_size for p in assets.values()) / (1024 * 1024)
    print(f"    Total published size: {total_mb:.0f} MB")

    return assets


# ---------------------------------------------------------------------------
# Bootable asset (standalone, not part of the ecosystem manifest)
# ---------------------------------------------------------------------------


def package_bootable(
    target_name: str,
    output_dir: str | Path,
    kernel: str | None = None,
    dest_dir: str | Path | None = None,
    arch: str = "x86_64",
    variant: str = DEFAULT_VARIANT,
    qcow2_path: str | Path | None = None,
) -> Path:
    """Compress a pre-built bootable qcow2 into a publishable asset.

    Caller is responsible for producing the qcow2 via
    ``ltvm target export`` first; this function only compresses +
    names the result so it uploads cleanly to a GitHub release.

    The bootable asset is deliberately *not* referenced from
    manifest-<...>.json.  It is a self-contained boot artifact for
    end-users who don't want the whole ltvm ecosystem.
    """
    _check_zstd()
    output_dir = Path(output_dir)
    kernel_name, kernel_dir = _resolve_kernel(
        output_dir, kernel, _declared_default_kernel(target_name, arch, variant)
    )
    paths = _variant_paths(output_dir, kernel_name, variant)

    if qcow2_path is None:
        qcow2_path = paths["image_dir"] / f"bootable-{kernel_name}.qcow2"
    qcow2_path = Path(qcow2_path)
    if not qcow2_path.exists():
        v_hint = "" if variant == DEFAULT_VARIANT else f" --variant {variant}"
        raise FileNotFoundError(
            f"bootable qcow2 not found at {qcow2_path}.\n"
            f"  Run: ltvm target export {target_name}{v_hint} --format qcow2"
        )

    kmeta = load_meta_safe(kernel_dir / "meta.json")
    if kmeta is None:
        raise RuntimeError(
            f"kernel meta.json missing at {kernel_dir / 'meta.json'}"
        )
    require_kernel_meta(kmeta, kernel_dir / "meta.json")
    kver = kmeta["kernel_version"]

    ext = qcow2_path.suffix.lstrip(".") or "qcow2"

    if dest_dir is None:
        dest_dir = (
            output_dir.parent.parent
            / "publish"
            / f"{target_name}-{arch}-{variant}-bootable"
        )
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    out = dest_dir / _bootable_asset_name(
        target_name, arch, kver, variant, ext=ext
    )
    print(f"  [bootable]  {out.name}")
    _zstd_file(qcow2_path, out)
    size_mb = out.stat().st_size / (1024 * 1024)
    print(
        f"    Compressed: {size_mb:.0f} MB "
        f"(from {qcow2_path.stat().st_size / (1024 * 1024):.0f} MB)"
    )
    if out.stat().st_size > 2 * 1024 * 1024 * 1024:
        print(
            f"  WARNING: {out.name} is larger than GitHub's 2 GiB asset "
            f"cap; publish will fail.  Consider re-building with a "
            f"smaller image or splitting.",
            file=sys.stderr,
        )
    return out


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


# How often the download loop re-reads the growing file to repaint.
_PROGRESS_POLL_SECONDS = 0.25

# Rate and ETA are averaged over this much recent history rather than
# the whole run: a fetch that starts on a warm CDN edge and then slows
# down should say so, not quote the average it has been beating.
_RATE_WINDOW_SECONDS = 8.0

# Our cap on one asset, set above curl's own --max-time so curl gets to
# report the timeout itself.
_DOWNLOAD_TIMEOUT = 1850


# Below these the field is dropped rather than squeezed into something
# unreadable -- a two-character bar says less than the percentage does.
_MIN_BAR_CHARS = 8
_MIN_NAME_CHARS = 12


def _mb(n: float) -> int:
    return int(round(n / (1024 * 1024)))


def _shorten(name: str, room: int) -> str:
    """Trim an asset name from the left: the kernel version and variant
    at the end are what distinguish one asset from the next."""
    if room >= len(name):
        return name
    if room <= 3:
        return name[: max(0, room)]
    return "..." + name[-(room - 3) :]


class FetchProgress:
    """One bar for the whole asset set, plus the asset in flight.

    A fetch is several hundred-MB tarballs, and curl's per-transfer bar
    could only ever answer "how far through this one file", which is the
    less useful of the two questions.  So this draws both: the object
    being downloaded on one line, the set as a whole on the next.

    On a TTY the two lines are redrawn in place.  Anywhere else -- a log
    file, CI, a pipe -- it prints one line per asset instead, because a
    redrawn bar in a log is noise.
    """

    def __init__(
        self,
        total_bytes: int,
        total_items: int,
        stream: Any = None,
    ) -> None:
        self._out = stream if stream is not None else sys.stdout
        self._total_bytes = max(total_bytes, 0)
        self._total_items = total_items
        self._tty = bool(getattr(self._out, "isatty", lambda: False)())
        self._done_bytes = 0
        self._index = 0
        self._name = ""
        self._size = 0
        self._current = 0
        self._phase = ""
        self._drawn = False
        self._samples: deque[tuple[float, int]] = deque()

    # -- item lifecycle --

    def start_item(self, kind: str, name: str, size: int) -> None:
        self._index += 1
        self._name = name
        self._size = size
        self._current = 0
        self._phase = ""
        if not self._tty:
            self._out.write(
                f"    [{self._index}/{self._total_items}] [{kind}] "
                f"{name} ({_mb(size)} MB)\n"
            )
            self._out.flush()
            return
        self._render()

    def update(self, current_bytes: int) -> None:
        """Note how much of the current asset is on disk, and repaint."""
        self._current = max(0, min(current_bytes, self._size))
        self._sample(self._done_bytes + self._current)
        self._render()

    def set_phase(self, phase: str) -> None:
        """Name what is happening to a fully-downloaded asset.

        sha256 and extraction of a multi-hundred-MB tarball are long
        enough that a bar frozen at 100% reads as a hang.
        """
        self._phase = phase
        self._current = self._size
        self._render()

    def finish_item(self) -> None:
        self._done_bytes += self._size
        self._current = 0
        self._size = 0
        self._phase = ""

    def close(self) -> None:
        """Leave the cursor on a fresh line below the bar."""
        if self._tty and self._drawn:
            self._out.write("\n")
            self._out.flush()
            self._drawn = False

    # -- rate --

    def _sample(self, total_done: int) -> None:
        now = time.monotonic()
        self._samples.append((now, total_done))
        cutoff = now - _RATE_WINDOW_SECONDS
        while len(self._samples) > 2 and self._samples[0][0] < cutoff:
            self._samples.popleft()

    def _rate(self) -> float:
        """Bytes/second over the recent window, 0 when not yet known."""
        if len(self._samples) < 2:
            return 0.0
        (t0, b0), (t1, b1) = self._samples[0], self._samples[-1]
        span = t1 - t0
        if span <= 0 or b1 <= b0:
            return 0.0
        return (b1 - b0) / span

    # -- drawing --

    def _render(self) -> None:
        if not self._tty:
            return
        width = shutil.get_terminal_size((80, 24)).columns
        # Neither line may reach the right margin: a wrapped line makes
        # the redraw's "up one line" land in the wrong place, and the
        # display starts marching down the screen.
        cap = max(1, width - 1)
        self._draw(self._item_line(width)[:cap], self._total_line(width)[:cap])

    def _item_line(self, width: int) -> str:
        head = f"  [{self._index}/{self._total_items}] "
        size_mb = _mb(self._size)
        # Fields are padded to the width they will reach, so nothing to
        # the right of the name shifts as the numbers grow.
        if self._phase:
            tails = [f"  {size_mb} MB  {self._phase}", f"  {self._phase}"]
        else:
            pct = int(self._current * 100 / self._size) if self._size else 100
            tails = [
                f"  {_mb(self._current):>{len(str(size_mb))}}/{size_mb} MB"
                f"  {pct:3d}%",
                f"  {pct:3d}%",
            ]
        for tail in tails:
            room = width - 1 - len(head) - len(tail)
            if room >= _MIN_NAME_CHARS:
                return head + _shorten(self._name, room) + tail
        return head + _shorten(self._name, width - 1 - len(head))

    def _total_line(self, width: int) -> str:
        from ltvm_pkg.cli.util import format_duration

        done = self._done_bytes + self._current
        frac = done / self._total_bytes if self._total_bytes else 1.0
        frac = max(0.0, min(1.0, frac))
        rate = self._rate()
        total_mb = _mb(self._total_bytes)
        pct = f" {int(frac * 100):3d}%"
        counts = f"  {_mb(done):>{len(str(total_mb))}}/{total_mb} MB"
        speed = (
            f"  {rate / (1024 * 1024):5.1f} MB/s" if rate else "     -- MB/s"
        )
        eta = (
            f"  eta {format_duration((self._total_bytes - done) / rate):>6}"
            if rate
            else "  eta     --"
        )
        head = "  total ["
        # Narrowest terminal wins: drop the least useful field rather
        # than let the line wrap.
        for tail in (pct + counts + speed + eta, pct + counts, pct):
            bar_width = width - 1 - len(head) - 1 - len(tail)
            if bar_width >= _MIN_BAR_CHARS:
                filled = int(round(frac * bar_width))
                fill = "#" * filled + "-" * (bar_width - filled)
                return f"{head}{fill}]{tail}"
        return f"  total{pct}"

    def _draw(self, line1: str, line2: str) -> None:
        if self._drawn:
            self._out.write("\x1b[1A")
        self._out.write(f"\r\x1b[2K{line1}\n\r\x1b[2K{line2}")
        self._out.flush()
        self._drawn = True


def _download(
    url: str,
    dest: Path,
    *,
    quiet: bool = False,
    progress: FetchProgress | None = None,
) -> None:
    """Fetch ``url`` to ``dest`` with curl; fail loudly on non-2xx.

    With ``progress``, curl is silenced and the bar is driven from the
    size of ``dest`` as it grows -- that is what lets one bar span a
    whole set of assets, which curl cannot know about.

    On KeyboardInterrupt (Ctrl+C) the partial ``dest`` file is removed
    before re-raising so a subsequent retry doesn't see a truncated
    file masquerading as a full download.
    """
    # -s silences curl's default throughput table (we print our own
    # "Fetching..." lines above); -S keeps error messages visible.
    # --progress-bar is the ###... bar for asset downloads.
    if quiet or progress is not None:
        flags = ["-fsSL"]
    else:
        flags = ["-fSL", "--progress-bar"]
    flags += [
        "--connect-timeout",
        "15",
        "--max-time",
        "1800",
        "--retry",
        "3",
        "--retry-delay",
        "5",
        "--retry-all-errors",
    ]
    cmd = ["curl", *flags, "-o", str(dest), url]
    try:
        proc = subprocess.Popen(cmd)
    except FileNotFoundError:
        raise RuntimeError("curl not found -- run `sudo ltvm install`")

    deadline = time.monotonic() + _DOWNLOAD_TIMEOUT
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                proc.kill()
                proc.wait()
                _unlink(dest)
                raise subprocess.TimeoutExpired(cmd, _DOWNLOAD_TIMEOUT)
            # Without a bar to feed there is nothing to wake up for, so
            # wait out the whole remaining budget in one call.
            slice_ = (
                min(_PROGRESS_POLL_SECONDS, left)
                if progress is not None
                else left
            )
            try:
                rc = proc.wait(timeout=slice_)
            except subprocess.TimeoutExpired:
                if progress is not None:
                    progress.update(_size_on_disk(dest))
                continue
            break
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        _unlink(dest)
        raise
    if rc != 0:
        _unlink(dest)
        raise RuntimeError(f"Download failed (rc={rc}): {url}")
    if progress is not None:
        progress.update(_size_on_disk(dest))


def _size_on_disk(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _expect_sha256(
    path: Path, expected: str, expected_size: int | None = None
) -> None:
    """Verify ``path`` matches the manifest's recorded sha256.

    When ``expected_size`` is also passed and disagrees with the file
    size on disk, append a stale-manifest hint -- the most common cause
    of this failure isn't network corruption but an asset that was
    re-uploaded out-of-band (or a partial republish) leaving the
    manifest pointing at a different upload than the one GitHub now
    serves.  Surfacing the size delta saves the user from chasing the
    sha through GitHub's UI to find the root cause.
    """
    actual = _sha256(path)
    if actual == expected:
        return
    actual_size = path.stat().st_size if path.exists() else 0
    msg = (
        f"sha256 mismatch for {path.name}\n"
        f"  expected: {expected}\n"
        f"  got:      {actual}"
    )
    if expected_size is not None and actual_size != expected_size:
        msg += (
            f"\n  size: manifest says {expected_size} bytes, "
            f"downloaded {actual_size} bytes."
            f"\n  hint: the asset was likely re-uploaded after the "
            f"manifest was published.  Ask whoever owns the release to "
            f"re-run `ltvm target publish` so the manifest's sha256 + "
            f"size are refreshed."
        )
    else:
        msg += (
            "\n  hint: size matches, so this is most likely a "
            "network corruption -- retry the fetch."
        )
    raise RuntimeError(msg)


def fetch_target(
    target_name: str,
    manifest_url: str,
    output_base: str | Path,
    arch: str = "x86_64",
    variant: str = DEFAULT_VARIANT,
) -> Path:
    """Download and extract a split-asset release.

    ``manifest_url`` points at ``manifest-<key>.json``.  Fetch reads
    the manifest, downloads each listed asset, verifies sha256, and
    extracts into ``output_base/<target>/<arch>/``.

    After extraction, the build container tar is ``podman load``-ed so
    ``ltvm build lustre`` can find it.
    """
    output_base = Path(output_base)
    output_base.mkdir(parents=True, exist_ok=True)

    print(f"  Fetching manifest from {manifest_url}...")
    with tempfile.TemporaryDirectory(prefix="ltvm-fetch-") as td_str:
        td = Path(td_str)
        manifest_path = td / "manifest.json"
        _download(manifest_url, manifest_path, quiet=True)
        manifest = json.loads(manifest_path.read_text())

        m_schema = manifest.get("schema")
        if m_schema != _schema_id():
            from .release_tags import UPDATE_HINT

            made_by = manifest.get("ltvm_version")
            by = f" (published by ltvm {made_by})" if made_by else ""
            raise RuntimeError(
                f"unrecognized manifest schema in {manifest_url}: "
                f"got {m_schema!r}, this ltvm understands {_schema_id()!r}.\n"
                f"  The release{by} needs a newer ltvm: {UPDATE_HINT}.\n"
                f"  (If this ltvm is current, the release is in a format "
                f"no longer supported: publish a fresh one.)"
            )
        if manifest.get("target") != target_name:
            raise RuntimeError(
                f"manifest target mismatch: asked for {target_name!r}, "
                f"got {manifest.get('target')!r}"
            )
        m_variant = manifest.get("variant", DEFAULT_VARIANT)
        if m_variant != variant:
            raise RuntimeError(
                f"manifest variant mismatch: asked for {variant!r}, "
                f"got {m_variant!r} -- publish + fetch must agree"
            )

        # URL prefix for assets: same directory as the manifest URL.
        url_prefix = manifest_url.rsplit("/", 1)[0] + "/"

        total_bytes = sum(a["size"] for a in manifest["assets"])
        print(
            f"  {len(manifest['assets'])} assets, "
            f"{total_bytes / (1024 * 1024):.0f} MB total"
        )

        progress = FetchProgress(total_bytes, len(manifest["assets"]))
        try:
            for asset in manifest["assets"]:
                name = asset["name"]
                sha = asset["sha256"]
                size = asset["size"]
                tarball = td / name
                progress.start_item(asset["kind"], name, size)
                _download(url_prefix + name, tarball, progress=progress)
                progress.set_phase("verifying")
                _expect_sha256(tarball, sha, expected_size=size)
                progress.set_phase("extracting")
                # Unpacked beside its destination, then renamed in: other
                # kernels and variants use the files it replaces.
                arch_dir = output_base / target_name / arch
                arch_dir.mkdir(parents=True, exist_ok=True)
                staging = Path(
                    tempfile.mkdtemp(
                        prefix=staging_prefix(target_name, arch),
                        dir=_staging_parent(arch_dir, asset["kind"]),
                    )
                )
                try:
                    _untar_zstd(tarball, staging)
                    if asset["kind"] == "image":
                        _install_fetched_images(staging, output_base)
                    elif asset["kind"] == "kernel":
                        # The fetched vmlinuz gets a versioned name of
                        # its own, beside those VMs boot (kernel_store).
                        kdir = _variant_paths(
                            arch_dir, manifest["kernel"], variant
                        )["kernel_dir"]
                        _forget_other_kernel_build(
                            arch_dir,
                            kdir,
                            staging / kdir.relative_to(output_base),
                        )
                        with kernel_store.replacing(kdir):
                            _install_unpacked(staging, output_base)
                    else:
                        _install_unpacked(staging, output_base)
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
                tarball.unlink()  # free disk eagerly on a multi-GB fetch
                progress.finish_item()
        finally:
            # Land the cursor below the bar before anything else prints,
            # including the traceback of whatever went wrong.
            progress.close()

    target_dir = output_base / target_name / arch
    if not target_dir.is_dir():
        raise RuntimeError(
            f"expected {target_dir} after extraction but not found"
        )
    share_base_images(target_dir)

    # Load the build container into podman storage.
    paths = _variant_paths(target_dir, manifest["kernel"], variant)
    container_image = paths["container_dir"] / "image.tar"
    if not container_image.exists():
        raise RuntimeError(
            f"fetched asset set missing container image at {container_image}"
        )
    print(f"    Loading build container from {container_image}")
    _ensure_podman()
    from .target_config import build_container_tag

    container_tag = build_container_tag(target_name, arch, variant)
    ref = load_container_archive(container_image, container_tag)
    print(f"    Loaded image {ref} as {container_tag}")

    return target_dir


def fetch_bootable(
    target_name: str,
    asset_url: str,
    output_base: str | Path,
    arch: str = "x86_64",
    variant: str = DEFAULT_VARIANT,
    expected_sha256: str | None = None,
) -> Path:
    """Download and decompress a single bootable qcow2 asset.

    Unlike ``fetch_target`` this does NOT load any builder container,
    touch the kernel/modules tree, or require the rest of the ltvm
    ecosystem.  It's the "just give me a bootable disk" path.
    """
    output_base = Path(output_base)
    # Land the decompressed qcow2 under the per-kernel image dir so a
    # subsequent `ltvm create --variant <v>` can find it.  We don't know
    # the kernel name from the asset alone -- the file name encodes it,
    # so parse it back out.
    name = asset_url.rsplit("/", 1)[-1]
    if not name.endswith(".zst"):
        raise ValueError(f"bootable URL should end in .zst: {asset_url}")
    decompressed_name = name[: -len(".zst")]
    # Parse kver out of the asset name.
    # bootable-<target>-<arch>-<kver>[-<variant>].<ext>
    parts = decompressed_name.split("-")
    if len(parts) < 4 or parts[0] != "bootable":
        raise ValueError(
            f"cannot parse bootable asset name: {decompressed_name!r}"
        )

    # We don't need the kver to DECOMPRESS -- just save alongside the
    # target's output dir so users have a predictable path.
    target_dir = output_base / target_name / arch
    target_dir.mkdir(parents=True, exist_ok=True)
    out_dir = target_dir / "bootable"
    out_dir.mkdir(exist_ok=True)
    dst = out_dir / decompressed_name

    print(f"  Fetching bootable asset from {asset_url}...")
    with tempfile.NamedTemporaryFile(suffix=".zst", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        _download(asset_url, tmp_path)
        if expected_sha256 is not None:
            _expect_sha256(tmp_path, expected_sha256)
        _unzstd_file(tmp_path, dst)
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass

    size_mb = dst.stat().st_size / (1024 * 1024)
    print(f"    Decompressed: {dst} ({size_mb:.0f} MB)")
    return dst
