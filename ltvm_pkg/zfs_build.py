"""Build OpenZFS against an ltvm-built kernel.

ZFS sits between the kernel and Lustre: it is entirely out-of-tree, so
it consumes the kernel build-tree (headers, .config, Module.symvers)
and changes nothing about it.  Nothing here touches the kernel or the
VM base image -- which is what lets ZFS be a per-build option rather
than a property of a target's artifacts.

Output layout:
    artifacts/<target>/<arch>/kernels/<kver>/zfs/<version>/
        src/         configured+built source tree (Lustre's --with-zfs)
        staging/     `make install DESTDIR=` tree (deploy-lustre)
        meta.json    input_hash, zfs_version, build_date

A user who cannot write the kernel artifact -- a slot user on a host
whose artifacts another account owns -- builds into the same layout
under ``$XDG_CACHE_HOME/ltvm/zfs/<target>/<arch>/<kver>/<version>/``
instead.  A fresh build in the shared place is always preferred, so
prebuilding it there as the artifacts' owner saves every user the build.

Inputs in the hash: the kernel's release string AND its recorded
input_hash (kmods link against Module.symvers, which changes when a
kernel patch or config option does without changing kernel.release),
the ZFS version, and the inner script's bytes.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from . import build_budget, build_timeout, kernel_fit
from .artifact_lock import uses_artifacts
from .lockfiles import flocked
from .paths import kver_from_build_tree, load_meta_safe
from .podman_run import run_podman_with_cleanup
from .target_config import kernel_input_hash

if TYPE_CHECKING:
    from .target_config import TargetConfig

log = logging.getLogger(__name__)

INNER_SCRIPT = Path(__file__).parent / "zfs-build-inner.sh"
# Written into the source tree once the inner script has succeeded.
BUILT_MARKER = ".ltvm-built"

# What lustre/ChangeLog's newest entry lists under "Recommended ZFS
# version".  Only the fallback: a target may name its own under a
# `zfs: {version: ...}` block in targets.yaml, and --zfs-version
# overrides both.
DEFAULT_ZFS_VERSION = "2.4.4"

_RELEASE_URL = (
    "https://github.com/openzfs/zfs/releases/download/"
    "zfs-{ver}/zfs-{ver}.tar.gz"
)

# Families the inner script knows how to install build deps for and
# knows where the distro puts libraries.  Anything else fails here,
# next to the reason, rather than inside the container on a missing
# package manager.
_SUPPORTED_OS_FAMILIES = ("rhel", "debian")


class ZfsBuildError(RuntimeError):
    """A ZFS build (or its prerequisites) failed."""


def zfs_dir(tc: TargetConfig, kernel: str | None, version: str) -> Path:
    """Per-(kernel, version) ZFS artifact directory in the shared artifacts.

    Keyed under the kernel dir, like mofed-kmods: the modules are a
    property of (kernel build-tree, ZFS version) and are unaffected by
    image or container rebuilds.  Not variant-scoped -- ZFS links
    against the kernel, which is itself variant-independent.
    """
    return tc.kernel_output_dir(kernel) / "zfs" / version


def user_cache_root() -> Path:
    """This user's ltvm cache, for what the shared artifacts cannot hold."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "ltvm"


def user_zfs_dir(tc: TargetConfig, kernel: str | None, version: str) -> Path:
    """The per-user fallback for :func:`zfs_dir`."""
    kdir = tc.kernel_output_dir(kernel)
    return (
        user_cache_root() / "zfs" / tc.name / str(tc.arch) / kdir.name / version
    )


def zfs_src_dir(tc: TargetConfig, kernel: str | None, version: str) -> Path:
    """The built ZFS source tree, for Lustre's ``--with-zfs``."""
    return zfs_dir(tc, kernel, version) / "src"


def zfs_staging_dir(tc: TargetConfig, kernel: str | None, version: str) -> Path:
    """The DESTDIR install tree, for deploying into a VM."""
    return zfs_dir(tc, kernel, version) / "staging"


def _incomplete(out_dir: Path, version: str) -> str | None:
    """Why ``out_dir`` holds no finished ZFS ``version`` build, or None.

    meta.json is written last, so without it the tree is a build that
    failed, was interrupted or is still running.
    """
    meta = load_meta_safe(out_dir / "meta.json")
    if meta is None:
        return "it has no meta.json (the build failed or is still running)"
    built = meta.get("zfs_version")
    if built is not None and built != version:
        return f"it holds ZFS {built}, not {version}"
    if not any((out_dir / "staging" / "lib" / "modules").rglob("zfs.ko*")):
        return "its staging has no zfs.ko"
    return None


def _untrusted(out_dir: Path, kdir: Path) -> str | None:
    """Why a ZFS tree in the shared artifacts must not be used, or None.

    It has to belong to the kernel artifact's owner and be writable by
    nobody the kernel dir itself does not let write: otherwise another
    user of a shared host built or can rewrite the modules everyone
    else would load.
    """
    try:
        kst = kdir.stat()
    except OSError as e:
        return f"cannot stat {kdir}: {e}"
    extra = ~kst.st_mode & 0o022

    def entries() -> Iterator[Path]:
        yield out_dir.parent
        for dirpath, _dirnames, filenames in os.walk(out_dir):
            yield Path(dirpath)
            for f in filenames:
                yield Path(dirpath) / f

    for p in entries():
        try:
            st = p.lstat()
        except OSError:
            continue
        if st.st_uid != kst.st_uid:
            return (
                f"{p} is not owned by the artifacts' owner (uid {kst.st_uid})"
            )
        if not stat.S_ISLNK(st.st_mode) and st.st_mode & extra:
            return f"{p} is writable by group or others"
    return None


def find_zfs_staging(
    tc: TargetConfig,
    kernel: str | None,
    version: str,
    recorded: object = None,
) -> Path:
    """The ZFS staging tree to ship alongside a Lustre build.

    ``recorded`` is the artifact directory the Lustre build used (its
    staging meta's ``zfs_dir``): osd_zfs.ko is linked against that one,
    so it is the only candidate, and anything wrong with it is an error.
    Staging from before the record existed takes the shared artifact,
    then this user's.  Raises ZfsBuildError when there is nothing
    complete to ship.
    """
    kdir = tc.kernel_output_dir(kernel)
    shared = zfs_dir(tc, kernel, version)
    if isinstance(recorded, str) and recorded:
        d = Path(recorded)
        why = _incomplete(d, version)
        if why is None and d == shared:
            why = _untrusted(d, kdir)
        if why is not None:
            raise ZfsBuildError(
                f"Lustre staging was built against the ZFS in {d}, but {why}"
            )
        return d / "staging"
    if _incomplete(shared, version) is None:
        why = _untrusted(shared, kdir)
        if why is None:
            return shared / "staging"
        _warn(f"ignoring the shared ZFS in {shared}: {why}")
    user = user_zfs_dir(tc, kernel, version)
    if _incomplete(user, version) is None:
        return user / "staging"
    raise ZfsBuildError(
        f"no complete ZFS {version} build in {shared} or {user}"
    )


def _warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def _shared_is_ours(shared_dir: Path, kdir: Path) -> bool:
    """May this user build into ``shared_dir``?

    Only the kernel artifact's owner (or root) does, and only over a
    ``zfs/`` tree it owns.  access() is not the test: on a shared host
    a directory can be group-writable through a default ACL, and a
    group member building there would then own what every other user
    loads.
    """
    euid = os.geteuid()
    if euid == 0:
        # It hands over what it builds (_make_trusted), which is no use
        # in a directory of somebody else's.
        try:
            st = shared_dir.parent.lstat()
        except FileNotFoundError:
            return True
        return stat.S_ISDIR(st.st_mode) and st.st_uid in (
            0,
            kdir.stat().st_uid,
        )
    for p in (kdir, shared_dir.parent, shared_dir):
        try:
            st = p.lstat()
        except FileNotFoundError:
            continue
        if st.st_uid != euid or stat.S_ISLNK(st.st_mode):
            return False
    return True


SOURCE_TAG = "-src-"


def source_files(src: Path) -> list[str]:
    """The files of an OpenZFS source tree, relative to it.

    In a git checkout, what git would commit (tracked, and untracked
    but not ignored), so build output left in the tree is not taken for
    source; otherwise everything but ``.git``.
    """
    src = Path(src)
    if (src / ".git").exists():
        r = subprocess.run(
            [
                "git",
                "-C",
                str(src),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
        )
        if r.returncode == 0:
            names = r.stdout.decode(errors="surrogateescape").split("\0")
            return sorted(n for n in names if n and os.path.lexists(src / n))
    out = []
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        rel = Path(dirpath).relative_to(src)
        out += [str(rel / f) if str(rel) != "." else f for f in filenames]
    return sorted(out)


def source_label(src: Path) -> str:
    """The version an OpenZFS source tree builds under.

    Its META version and a digest of its files, so the same tree is
    built once and any edit builds anew: ``2.4.99-src-1a2b3c4d5e6f``.
    """
    src = Path(src).expanduser().resolve()
    if not (src / "META").is_file() or not (src / "module").is_dir():
        raise ZfsBuildError(
            f"--zfs-source {src} is not an OpenZFS source tree (no META "
            f"or module/)"
        )
    base = "custom"
    for line in (src / "META").read_text(errors="replace").splitlines():
        key, _, val = line.partition(":")
        if key.strip() == "Version" and val.strip():
            base = val.strip()
            break
    h = hashlib.sha256()
    for rel in source_files(src):
        p = src / rel
        h.update(rel.encode(errors="surrogateescape") + b"\0")
        if p.is_symlink():
            h.update(b"L" + os.readlink(p).encode(errors="surrogateescape"))
        elif p.is_file():
            h.update(b"F%o\0" % (p.stat().st_mode & 0o111))
            with p.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
        h.update(b"\0")
    return f"{base}{SOURCE_TAG}{h.hexdigest()[:12]}"


def _copy_source(src: Path, dest: Path) -> None:
    """Copy an OpenZFS source tree's files into a fresh ``dest``."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    for rel in source_files(src):
        s, d = src / rel, dest / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        if s.is_symlink():
            os.symlink(os.readlink(s), d)
        elif s.is_file():
            shutil.copy2(s, d)


def rebuild_flag(version: str) -> str:
    """The build flag that makes ``version`` again, for hints."""
    if SOURCE_TAG in version:
        return "--zfs-source <the OpenZFS tree it was built from>"
    return f"--zfs-version {version}"


def resolve_zfs_version(tc: TargetConfig, override: str | None = None) -> str:
    """Pick the ZFS version: CLI override, then targets.yaml, then default."""
    if override:
        return str(override)
    return tc.zfs_version or DEFAULT_ZFS_VERSION


def tarball_cache_dir() -> Path:
    """Where release tarballs are cached.

    Global rather than per-target/arch: the tarball is architecture-
    and distro-independent source, and `ltvm target clean <t>` should
    not force a re-download for every other target.
    """
    from .target_config import ARTIFACTS_DIR

    return ARTIFACTS_DIR / "cache" / "zfs"


def user_tarball_cache_dir() -> Path:
    """Tarball cache for a user who cannot write the shared one."""
    return user_cache_root() / "cache" / "zfs"


def _input_hash(kver: str, version: str, kernel_hash: str) -> str:
    h = hashlib.sha256()
    for part in (kver, version, kernel_hash):
        h.update(part.encode())
        h.update(b"\0")
    h.update(INNER_SCRIPT.read_bytes())
    return h.hexdigest()


def is_stale(
    tc: TargetConfig,
    kernel: str | None = None,
    version: str | None = None,
    out_dir: Path | None = None,
) -> bool:
    """Does the ZFS artifact (shared, unless ``out_dir``) need (re)building?"""
    ver = resolve_zfs_version(tc, version)
    if out_dir is None:
        out_dir = zfs_dir(tc, kernel, ver)
    meta = load_meta_safe(out_dir / "meta.json")
    if meta is None:
        return True
    build_tree = tc.kernel_output_dir(kernel) / "build-tree"
    try:
        kver = kver_from_build_tree(build_tree)
    except FileNotFoundError:
        return True
    expected = _input_hash(kver, ver, kernel_input_hash(tc, kernel))
    if meta.get("input_hash") != expected:
        return True
    # A BUILD_GENERATION change rebuilds the kernel with its input_hash
    # unchanged; the modules must follow it.
    if kernel_fit.mismatch(meta, tc.kernel_output_dir(kernel)):
        return True
    # A failed or half-deleted build can leave the matching meta.json
    # over an empty tree, which the hash alone would call fresh.  Probe
    # what the two consumers actually read.
    src = out_dir / "src"
    staging = out_dir / "staging"
    if not (src / "zfs_config.h").is_file():
        return True
    if not (src / "module" / "Module.symvers").is_file():
        return True
    return not any((staging / "lib" / "modules").rglob("zfs.ko*"))


def fresh_zfs_dir(
    tc: TargetConfig, kernel: str | None, version: str
) -> Path | None:
    """The up-to-date ZFS artifact for this kernel: shared, else the user's.

    A shared one that another user could have written is skipped, with a
    warning.
    """
    shared = zfs_dir(tc, kernel, version)
    if not is_stale(tc, kernel, version, out_dir=shared):
        why = _untrusted(shared, tc.kernel_output_dir(kernel))
        if why is None:
            return shared
        _warn(f"ignoring the shared ZFS in {shared}: {why}")
    user = user_zfs_dir(tc, kernel, version)
    if not is_stale(tc, kernel, version, out_dir=user):
        return user
    return None


# sha256 of each release tarball ltvm pins, from the digests GitHub
# publishes for the release assets (and the signed zfs-<ver>.sha256.asc).
# Other versions take their sum from that .sha256.asc.
_PINNED_SHA256 = {
    "2.4.4": "2a3c70d55a37cc71618a95a60e81ad66530201eb118d37741dc92efcf848c8b1",
    "2.4.0": "7bdf13de0a71d95554c0e3e47d5e8f50786c30d4f4b63b7c593b1d11af75c9ee",
    "2.3.4": "9ec397cf360133161a1180035f3e7d6962186ed2b3457953a28d45aa883fa495",
}

_SUMS_URL = (
    "https://github.com/openzfs/zfs/releases/download/"
    "zfs-{ver}/zfs-{ver}.sha256.asc"
)


def expected_sha256(version: str) -> str:
    """The release tarball's sha256: pinned, else the release's own list.

    A fetched sum is kept in this user's cache, not the shared one,
    which any group member can write.
    """
    if version in _PINNED_SHA256:
        return _PINNED_SHA256[version]
    saved = user_cache_root() / "zfs-sums" / f"zfs-{version}.sha256"
    try:
        text = saved.read_text().strip()
        if len(text) == 64:
            return text
    except OSError:
        pass
    url = _SUMS_URL.format(ver=version)
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:
            body = str(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, OSError) as e:
        raise ZfsBuildError(
            f"No pinned checksum for ZFS {version}, and fetching {url} "
            f"failed: {e}"
        ) from e
    want = f"zfs-{version}.tar.gz"
    for line in body.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == want:
            digest = parts[0].lower()
            if len(digest) == 64 and all(
                c in "0123456789abcdef" for c in digest
            ):
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_text(digest + "\n")
                return digest
    raise ZfsBuildError(f"No sha256 for {want} in {url}")


def _sha256_of(fp: BinaryIO) -> str:
    h = hashlib.sha256()
    for chunk in iter(lambda: fp.read(1 << 20), b""):
        h.update(chunk)
    return h.hexdigest()


def _matches(tarball: Path, want: str) -> bool:
    try:
        with tarball.open("rb") as f:
            return _sha256_of(f) == want
    except OSError:
        return False


def _dir_writable(path: Path) -> bool:
    for p in (path, *path.parents):
        if p.exists():
            return os.access(p, os.W_OK | os.X_OK)
    return False


def fetch_tarball(version: str, dest_dir: Path | None = None) -> Path:
    """Download the OpenZFS release tarball, or reuse a cached copy.

    Either way the result matches :func:`expected_sha256`; a cached copy
    that does not is ignored.  _unpack checks it again as it reads it.
    """
    want = expected_sha256(version)
    name = f"zfs-{version}.tar.gz"
    if dest_dir is not None:
        caches = [dest_dir]
    else:
        caches = [tarball_cache_dir(), user_tarball_cache_dir()]
    for c in caches:
        t = c / name
        if t.is_file():
            if _matches(t, want):
                log.info("Using cached ZFS tarball %s", t)
                return t
            _warn(f"ignoring {t}: its sha256 is not the release's")
    cache = next((c for c in caches if _dir_writable(c)), caches[-1])
    cache.mkdir(parents=True, exist_ok=True)
    tarball = cache / name

    url = _RELEASE_URL.format(ver=version)
    log.info("Downloading %s", url)
    # Download to a temp name in the same directory and rename, so an
    # interrupted transfer can never be picked up as a cached tarball
    # by the next run.
    fd, tmp_str = tempfile.mkstemp(dir=str(cache), prefix=f".zfs-{version}.")
    tmp = Path(tmp_str)
    os.close(fd)
    try:
        with (
            urllib.request.urlopen(url, timeout=120) as resp,
            tmp.open("wb") as out,
        ):
            shutil.copyfileobj(resp, out)
        if tmp.stat().st_size == 0:
            raise ZfsBuildError(f"Downloaded an empty tarball from {url}")
        if not _matches(tmp, want):
            raise ZfsBuildError(
                f"{url} does not match the release sha256 {want}"
            )
        # mkstemp gives 0600; the cache is shared, and the next user to
        # build this version should reuse the download rather than be
        # unable to read it.
        os.chmod(tmp, 0o644)
        tmp.replace(tarball)
    except urllib.error.HTTPError as e:
        tmp.unlink(missing_ok=True)
        if e.code == 404:
            raise ZfsBuildError(
                f"No OpenZFS release {version!r} at {url} (HTTP 404).  "
                f"Check the version against "
                f"https://github.com/openzfs/zfs/releases"
            ) from e
        raise ZfsBuildError(f"Download of {url} failed: {e}") from e
    except (urllib.error.URLError, OSError) as e:
        tmp.unlink(missing_ok=True)
        raise ZfsBuildError(f"Download of {url} failed: {e}") from e
    except ZfsBuildError:
        tmp.unlink(missing_ok=True)
        raise
    return tarball


# Python 3.12 has the tarfile data filter, and so do 3.10.12 and 3.11.4.
# Debian 12 has Python 3.11.2, which does not.
_HAS_DATA_FILTER = hasattr(tarfile, "data_filter")


def _leaves(path: str, links: set[str]) -> bool:
    """Tell if ``path``, relative to the extraction root, can leave it.

    ``links`` holds the symlinks of the archive.  A path through one of
    them goes where that symlink points, so the check refuses such a path.
    """
    if path.startswith("/"):
        return True
    stack: list[str] = []
    for part in path.split("/"):
        if "/".join(stack) in links:
            return True
        if part == "..":
            if not stack:
                return True
            stack.pop()
        elif part not in ("", "."):
            stack.append(part)
    return False


def _extract(tf: tarfile.TarFile, dest: Path) -> None:
    """Extract ``tf`` into ``dest``, and refuse a member that leaves it.

    Do not trust a downloaded archive to stay in its directory.  The
    data filter keeps each member inside ``dest``.  Without the filter,
    the checks here refuse an absolute path, a ../ escape, a link that
    points outside ``dest``, and a special file.  As the filter does,
    they drop the owner and the mode bits that root would restore.
    """
    if _HAS_DATA_FILTER:
        tf.extractall(dest, filter="data")
        return
    members = tf.getmembers()
    links = {os.path.normpath(m.name) for m in members if m.issym()}
    for m in members:
        if not (m.isreg() or m.isdir() or m.issym() or m.islnk()):
            raise ZfsBuildError(f"archive member {m.name} is a special file")
        target = None
        if m.issym():
            target = os.path.join(os.path.dirname(m.name), m.linkname)
        elif m.islnk():
            target = m.linkname
        if _leaves(m.name, links) or (target and _leaves(target, links)):
            raise ZfsBuildError(
                f"archive member {m.name} leaves the extraction directory"
            )
        m.uid, m.gid, m.uname, m.gname = os.getuid(), os.getgid(), "", ""
        m.mode = (m.mode & 0o755) | (0o700 if m.isdir() else 0o600)
    tf.extractall(dest, members=members)


def _unpack(
    tarball: Path, version: str, src_dir: Path, sha256: str | None = None
) -> None:
    """Unpack the tarball so its contents land directly in ``src_dir``.

    With ``sha256``, the bytes are checked and then extracted through
    the same open file, so a cache entry replaced in between is not
    what gets built.
    """
    if src_dir.exists():
        shutil.rmtree(src_dir)
    src_dir.parent.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(dir=str(src_dir.parent)) as td,
        tarball.open("rb") as raw,
    ):
        tmp = Path(td)
        if sha256 is not None:
            if _sha256_of(raw) != sha256:
                raise ZfsBuildError(
                    f"{tarball} does not match the release sha256 {sha256}"
                )
            raw.seek(0)
        with tarfile.open(fileobj=raw, mode="r:gz") as tf:
            _extract(tf, tmp)
        inner = tmp / f"zfs-{version}"
        if not inner.is_dir():
            # Tolerate a differently-named top directory (e.g. an rc
            # tag) as long as there is exactly one.
            entries = [p for p in tmp.iterdir() if p.is_dir()]
            if len(entries) != 1:
                raise ZfsBuildError(
                    f"Unexpected layout in {tarball.name}: expected one "
                    f"top-level directory, found {len(entries)}"
                )
            inner = entries[0]
        inner.rename(src_dir)


@uses_artifacts("tc")
def build_zfs(
    tc: TargetConfig,
    kernel: str | None = None,
    *,
    version: str | None = None,
    force: bool = False,
    jobs: int | None = None,
    source: Path | None = None,
) -> Path:
    """Build ZFS against tc's kernel build-tree.

    Returns the artifact directory (holding ``src/`` and ``staging/``).
    Idempotent: skips the work when meta.json's input_hash matches and
    both consumers' outputs are present.

    ``source`` builds an OpenZFS tree of the user's (a git checkout with
    a fix, say) instead of a release, under source_label()'s version.
    """
    ver = source_label(source) if source else resolve_zfs_version(tc, version)

    if tc.os_family not in _SUPPORTED_OS_FAMILIES:
        raise ZfsBuildError(
            f"target {tc.name!r} is os_family {tc.os_family!r}; ZFS builds "
            f"are only wired up for {'/'.join(_SUPPORTED_OS_FAMILIES)} "
            f"build containers"
        )

    # Refused up front, for the same reason an unsupported os_family is:
    # nothing in this module or in zfs-build-inner.sh cross-compiles.
    # The script passes no ARCH / CROSS_COMPILE / --host and never
    # sources targets/common/cross-compile-env.sh, which both kernel
    # inner scripts do, while the container itself runs as the HOST
    # (kernel_build._ensure_container_image -> host_podman_platform).
    # So a cross-arch request would configure ZFS with the host gcc
    # against a foreign kernel build-tree and fail somewhere inside the
    # container -- and `--arch` is advertised by every build command.
    import platform as _platform

    from .cross_compile import normalize_arch

    host_arch = normalize_arch(_platform.machine())
    if normalize_arch(tc.arch) != host_arch:
        raise ZfsBuildError(
            f"cannot build ZFS for {tc.arch} on a {host_arch} host: the "
            f"ZFS build has no cross-compile path (unlike the kernel and "
            f"Lustre builds).\n"
            f"  Build it on a native {tc.arch} host, or drop --zfs for "
            f"this arch."
        )

    build_tree = tc.kernel_output_dir(kernel) / "build-tree"
    if not build_tree.is_dir():
        raise FileNotFoundError(
            f"Kernel build-tree not found: {build_tree} -- "
            f"run: ltvm build kernel {tc.name}"
        )

    container_tag = tc.container_tag
    check = subprocess.run(
        ["podman", "image", "exists", container_tag], capture_output=True
    )
    if check.returncode != 0:
        raise ZfsBuildError(
            f"Build container {container_tag!r} not found in podman "
            f"storage -- run: ltvm build container {tc.name}"
        )

    kver = kver_from_build_tree(build_tree)
    expected_hash = _input_hash(kver, ver, kernel_input_hash(tc, kernel))

    shared_dir = zfs_dir(tc, kernel, ver)
    user_dir = user_zfs_dir(tc, kernel, ver)
    kdir = tc.kernel_output_dir(kernel)
    # Only the kernel artifact's owner builds into it; anyone else gets
    # a build of their own, however the directory modes read.
    ours = _shared_is_ours(shared_dir, kdir)
    if ours and shared_dir.is_dir() and _untrusted(shared_dir, kdir):
        with _build_lock(shared_dir):
            _make_trusted(shared_dir, kdir)
    if not force:
        fresh = fresh_zfs_dir(tc, kernel, ver)
        if fresh is not None:
            log.info(
                "ZFS %s for %s (kernel=%s) is up to date in %s",
                ver,
                tc.name,
                kver,
                fresh,
            )
            return fresh

    tarball = (
        Path(source).expanduser().resolve() if source else fetch_tarball(ver)
    )
    if not ours:
        print(
            f"  ZFS: {kdir} belongs to another user; building into {user_dir}",
            file=sys.stderr,
        )
        return _locked_build(
            tc, kernel, kver, ver, expected_hash, tarball, user_dir, force, jobs
        )
    try:
        return _locked_build(
            tc,
            kernel,
            kver,
            ver,
            expected_hash,
            tarball,
            shared_dir,
            force,
            jobs,
        )
    except PermissionError as e:
        print(
            f"  ZFS: cannot build in {shared_dir} ({e}); building into "
            f"{user_dir}",
            file=sys.stderr,
        )
        return _locked_build(
            tc, kernel, kver, ver, expected_hash, tarball, user_dir, force, jobs
        )


@contextlib.contextmanager
def _build_lock(out_dir: Path) -> Iterator[None]:
    """Serialize builds into one ZFS dir; the lock sits beside it."""
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    lock = out_dir.parent / f".{out_dir.name}.lock"
    with flocked(
        os.open(lock, os.O_WRONLY | os.O_CREAT, 0o666),
        waiting=f"  ZFS: waiting for another build of {out_dir}...",
    ):
        yield


def _locked_build(
    tc: TargetConfig,
    kernel: str | None,
    kver: str,
    ver: str,
    expected_hash: str,
    tarball: Path,
    out_dir: Path,
    force: bool,
    jobs: int | None,
) -> Path:
    """Build ZFS into ``out_dir`` under its lock, unless a build that
    finished while this one waited already made it fresh."""
    shared = out_dir == zfs_dir(tc, kernel, ver)
    kdir = tc.kernel_output_dir(kernel)
    with _build_lock(out_dir):
        trusted = not shared or _untrusted(out_dir, kdir) is None
        if (
            not force
            and trusted
            and not is_stale(tc, kernel, ver, out_dir=out_dir)
        ):
            return out_dir
        if not trusted and out_dir.exists():
            # Anything left of another owner's would keep the new build
            # from being used as well.
            shutil.rmtree(out_dir)
        try:
            _prepare_out_dir(tarball, ver, out_dir)
            _run_build(
                tc,
                kernel,
                kver,
                ver,
                expected_hash,
                out_dir,
                jobs,
                source=str(tarball) if tarball.is_dir() else "",
            )
        finally:
            # Also after a failed build: its half-made tree must not be
            # left writable to the group, or root's.
            _make_trusted(out_dir, kdir if shared else user_cache_root().parent)
    return out_dir


def _run_build(
    tc: TargetConfig,
    kernel: str | None,
    kver: str,
    ver: str,
    expected_hash: str,
    out_dir: Path,
    jobs: int | None,
    source: str = "",
) -> None:
    """Run the container build into a prepared ``out_dir``; write meta."""
    src_dir = out_dir / "src"
    staging_dir = out_dir / "staging"
    build_tree = tc.kernel_output_dir(kernel) / "build-tree"

    log.info("Building ZFS %s for %s (kernel=%s)...", ver, tc.name, kver)

    # A wedged configure fails rather than hanging the command.
    timeout = build_timeout.seconds(build_timeout.ZFS)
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
        f"{INNER_SCRIPT}:/zfs-build-inner.sh:ro",
        "-v",
        f"{build_tree}:/kernel:ro",
        "-v",
        f"{src_dir}:/zfs-src",
        "-v",
        f"{staging_dir}:/zfs-staging",
        "--entrypoint",
        "bash",
        tc.container_tag,
    ]
    # A --zfs-source tree may bring one along.
    marker = src_dir / BUILT_MARKER
    marker.unlink(missing_ok=True)
    # Outside zfs-build-inner.sh, whose bytes are in every ZFS
    # artifact's input hash.
    script = f"bash /zfs-build-inner.sh && touch /zfs-src/{BUILT_MARKER}"
    if not (src_dir / "configure").is_file():
        # A git checkout, not a release: generate configure first.
        script = f"cd /zfs-src && ./autogen.sh && {script}"
    cmd += ["-c", script]
    with build_budget.slot("zfs", what=f"{ver} {kver}", want=jobs) as slot:
        t0 = time.monotonic()
        r = slot.run(cmd, run_podman_with_cleanup)
    if getattr(r, "cleanup_eof", False) and marker.exists():
        log.warning(
            "ZFS build finished but podman cleanup exited %d with an EOF "
            "(macOS podman-machine socket drop).  Artifacts are on disk; "
            "treating as success.",
            r.returncode,
        )
    elif r.returncode != 0:
        why = build_timeout.explain(timeout, time.monotonic() - t0)
        if r.returncode == build_budget.OOM_EXIT:
            why = slot.out_of_memory()
        raise ZfsBuildError(
            f"ZFS {ver} build failed (rc={r.returncode})"
            + (f": {why}" if why else "")
        )

    elapsed = round(time.monotonic() - t0, 1)
    kmods = sorted(
        p.name for p in (staging_dir / "lib" / "modules").rglob("*.ko*")
    )
    meta = {
        "target": tc.name,
        "arch": tc.arch,
        "kernel": kver,
        "zfs_version": ver,
        "input_hash": expected_hash,
        **({"zfs_source": source} if source else {}),
        "build_date": datetime.now(timezone.utc).isoformat(),
        "build_seconds": elapsed,
        "modules": kmods,
        **kernel_fit.marks(tc.kernel_output_dir(kernel)),
    }
    _atomic_write_json(out_dir / "meta.json", meta)
    log.info(
        "ZFS %s built: %d modules in %s (%.0fs)",
        ver,
        len(kmods),
        out_dir,
        elapsed,
    )


def _make_trusted(out_dir: Path, like: Path, *, modes: bool = True) -> None:
    """Give the build in ``out_dir``, whose lock the caller holds, what
    :func:`_untrusted` asks for: the owner of ``like``, a directory above
    it (the kernel's, or the one the user's cache is in), and no
    group/other write bits that ``like`` lacks.

    Under sudo all that a build makes is root's, and so are the
    directories it had to create.  Only root's files change hands: one
    that another user put there stays that user's, and untrusted.  The
    other versions beside it are left alone, and so is a file with a
    second name, which may be another store's: it stays untrusted, and
    the next build replaces it.

    A kernel artifact that other users may only read keeps its ZFS that
    way too.  The directories a build creates would otherwise take the
    shared tree's default ACL (group rwx on a multi-user host), letting
    any group member rewrite modules every other user then loads.
    ``modes=False`` leaves the bits, and with them the sign that others
    could have written an old build.
    """
    st = like.stat()
    strip = ~st.st_mode & 0o022 if modes else 0
    owner = (st.st_uid, st.st_gid) if os.geteuid() == 0 != st.st_uid else None

    def fix(name: str, fd: int) -> None:
        # By directory fd: the new owner can move what was already handed
        # over, and a path could lead out of the tree by then.  NFS may
        # not let root give files away.
        with contextlib.suppress(OSError):
            f = os.lstat(name, dir_fd=fd)
            if not stat.S_ISDIR(f.st_mode) and f.st_nlink > 1:
                return
            if f.st_mode & strip and not stat.S_ISLNK(f.st_mode):
                os.chmod(name, f.st_mode & 0o7777 & ~strip, dir_fd=fd)
            if owner and f.st_uid == 0:
                os.chown(name, *owner, dir_fd=fd, follow_symlinks=False)

    made = [(p, ".") for p in out_dir.parents if like in p.parents]
    for d, name in [*made, (out_dir.parent, f".{out_dir.name}.lock")]:
        with contextlib.suppress(OSError):
            dir_fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fix(name, dir_fd)
            finally:
                os.close(dir_fd)
    with contextlib.suppress(FileNotFoundError):  # the build failed early
        for _path, _dirnames, filenames, dir_fd in os.fwalk(out_dir):
            for name in (".", *filenames):
                fix(name, dir_fd)


def _prepare_out_dir(tarball: Path, version: str, out_dir: Path) -> None:
    """Unpack a fresh source tree and empty staging under ``out_dir``.

    ``tarball`` is a release tarball, or for a --zfs-source build the
    user's source directory, whose files are copied.
    """
    staging_dir = out_dir / "staging"
    # Drop any stale meta before the build: if the build dies partway,
    # the next run must see a stale artifact rather than a meta.json
    # vouching for a half-built tree.
    (out_dir / "meta.json").unlink(missing_ok=True)
    # Unpack fresh: the tree carries a configure cache keyed to the
    # kernel it was configured against, and reaching here at all means
    # something in the input hash moved.
    if tarball.is_dir():
        _copy_source(tarball, out_dir / "src")
    else:
        _unpack(tarball, version, out_dir / "src", expected_sha256(version))
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)


def ensure_zfs(
    tc: TargetConfig,
    kernel: str | None = None,
    *,
    version: str | None = None,
    force: bool = False,
    jobs: int | None = None,
    source: Path | None = None,
) -> tuple[Path, Path, str]:
    """Build ZFS if stale; return (src_dir, staging_dir, version)."""
    ver = source_label(source) if source else resolve_zfs_version(tc, version)
    out_dir = None if force else fresh_zfs_dir(tc, kernel, ver)
    if out_dir is None:
        out_dir = build_zfs(
            tc, kernel, version=ver, force=force, jobs=jobs, source=source
        )
    return out_dir / "src", out_dir / "staging", ver


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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
