"""Lustre source tree build support.

Builds a Lustre tree inside the target's build container
against the ltvm kernel build-tree.  The container provides
the correct toolchain for the target OS (e.g., Rocky 9 GCC
for Rocky 9 kernel modules), enabling cross-OS builds.

The Lustre source tree and kernel build-tree are bind-mounted
into the container.  Build artifacts stay in the host's Lustre
tree, so incremental builds are fast -- make sees the same .o
files from last time.

The container image (e.g., ltvm-build-rocky9) is retained by
podman after `ltvm build container` or `ltvm build all`.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict

from . import build_budget, build_timeout, build_volumes
from .artifact_lock import uses_artifacts
from .lockfiles import flocked
from .lustre_version import (
    LustreVersion,
    check_configured,
    configure_is_stale,
    pin_version,
    refresh_configured_version,
    stale_tags_warning,
    undetermined_warning,
)
from .podman_run import run_podman_with_cleanup
from .vm_state import DEFAULT_TARGET

if TYPE_CHECKING:
    from .cross_compile import CrossInfo


def _show_configure_log(
    lustre_tree: Path, since: float = 0.0, tail_lines: int = 50
) -> bool:
    """Print the tail of Lustre's config.log to stderr if configure failed.

    Autoconf itself says "check config.log for details" on failure.
    The log lives in the bind-mounted tree, so we can read it from the
    host after the container exits.  Emits a clear banner and 50 lines
    of context.  Prints nothing, and returns False, unless the log was
    written at or after *since* and ends in a non-zero "configure:
    exit": a log from an earlier run, or from a configure that passed,
    says nothing about why make failed.
    """
    log_path = lustre_tree / "config.log"
    try:
        if log_path.stat().st_mtime < since:
            return False
        lines = log_path.read_text(errors="replace").splitlines()
    except OSError:
        return False
    status = next(
        (ln for ln in reversed(lines) if ln.startswith("configure: exit ")),
        None,
    )
    if status == "configure: exit 0":
        return False
    tail = lines[-tail_lines:]
    print(
        f"\n--- last {len(tail)} lines of {log_path} ---",
        file=sys.stderr,
    )
    for line in tail:
        print(line, file=sys.stderr)
    print(f"--- end {log_path} ---\n", file=sys.stderr)
    return True


# Written into <tree>/.git/info/exclude so the state files a build drops
# in the Lustre tree do not show up as untracked.  The marker line makes
# the append idempotent across runs.
GIT_EXCLUDE_MARKER = "# ltvm build state (added by ltvm build lustre)"
GIT_EXCLUDE_PATTERNS = ("/.ltvm-*",)


def _git_info_dir(lustre_tree: Path) -> Path | None:
    """Return <tree>'s git ``info/`` directory, or None if it has no gitdir.

    Handles the ``.git``-as-a-file form used by worktrees and submodules,
    where the real gitdir is named inside that file rather than being the
    directory itself.  A worktree's gitdir names the main repository in
    ``commondir``, and git reads ``info/`` from there, not the gitdir.
    """
    dot_git = lustre_tree / ".git"
    if dot_git.is_dir():
        return dot_git / "info"
    if dot_git.is_file():
        try:
            text = dot_git.read_text()
        except OSError:
            return None
        for line in text.splitlines():
            if line.startswith("gitdir:"):
                gitdir = Path(line.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = lustre_tree / gitdir
                try:
                    common = Path((gitdir / "commondir").read_text().strip())
                except OSError:
                    return gitdir / "info"
                if not common.is_absolute():
                    common = gitdir / common
                return common / "info"
    return None


def _register_git_exclude(lustre_tree: Path) -> None:
    """Hide ltvm's in-tree state files from ``git status`` in <tree>.

    A build drops .ltvm-build-lock, .ltvm-staging/ and several stamp
    files into the Lustre source tree.  Anything that reads the tree's
    untracked files to decide what a patch changed -- patch-watcher's
    changed-file report, or a human reading `git status` -- otherwise
    has to know that set by heart in order to filter it out, and the
    set grows whenever a new stamp is added here.

    .git/info/exclude is the right home for it: per-checkout, itself
    untracked, so this needs no Lustre patch and does not touch a
    .gitignore that a commit would pick up.

    Best effort -- a read-only or non-git tree just keeps the files
    visible, which is how it behaved before.
    """
    info_dir = _git_info_dir(lustre_tree)
    if info_dir is None:
        return
    exclude = info_dir / "exclude"
    try:
        existing = exclude.read_text() if exclude.is_file() else ""
        if GIT_EXCLUDE_MARKER in existing:
            return
        info_dir.mkdir(parents=True, exist_ok=True)
        lead = "" if existing == "" or existing.endswith("\n") else "\n"
        block = "\n".join((GIT_EXCLUDE_MARKER, *GIT_EXCLUDE_PATTERNS))
        with exclude.open("a") as fp:
            fp.write(f"{lead}{block}\n")
    except OSError:
        # Not worth failing a build over; the files are cosmetic noise.
        pass


@contextlib.contextmanager
def _tree_build_lock(lustre_tree: Path) -> Iterator[None]:
    """Serialize concurrent builds on a shared Lustre source tree.

    Two pipelines (e.g. `ltvm build all rocky9` and `ltvm build all
    rocky10`) invoked against the same ~/lustre-release both bind-
    mount the tree into a build container and run `make` against
    the same in-tree object files.  That races and produces partial
    DESTDIRs (see bd lustre_test_vms_v2-8h1 for the incident).
    Take an fcntl lock on <tree>/.ltvm-build-lock so only one
    containerized make runs per source tree at a time.
    """
    # Before the first file ltvm writes into the tree, not after: a
    # build interrupted between the two would otherwise leave the lock
    # behind with nothing excluding it.
    _register_git_exclude(lustre_tree)
    lock_path = lustre_tree / ".ltvm-build-lock"
    lock_path.touch(exist_ok=True)
    with lock_path.open("w") as fp:
        try:
            fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(
                f"waiting for lustre build lock at {lock_path} "
                f"(another ltvm build lustre/build-all is in flight)..."
            )
            t0 = time.time()
            fcntl.flock(fp, fcntl.LOCK_EX)
            print(f"  acquired after {time.time() - t0:.0f}s")
        try:
            yield
        finally:
            fcntl.flock(fp, fcntl.LOCK_UN)


# What a Lustre source tree has to contain.
TREE_MARKERS = ("configure.ac", "lustre", "lnet")


def staging_lock_path(staging: Path) -> Path:
    """The lock file for one staging dir.

    Beside it, not in it: the build's ``rm -rf /staging/*`` would
    delete it while held.
    """
    return staging.parent / f".{staging.name}.lock"


def _open_staging_lock(lock_path: Path) -> int | None:
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o666)
    except PermissionError:
        pass
    except OSError:
        return None
    # flock needs an open fd, not write access: a lock file left by root
    # (deploy under sudo) still works read-only.
    try:
        return os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None


@contextlib.contextmanager
def staging_lock(staging: Path, *, exclusive: bool) -> Iterator[None]:
    """Hold the advisory lock on one staging dir.

    Exclusive to build or refresh it, shared to stream it into VMs, so
    a deploy never tars a staging dir that another deploy of the same
    tree is rewriting.  Never take it exclusive while this process
    holds it shared: flock counts each open as a separate owner, so
    that waits forever.
    """
    fd = _open_staging_lock(staging_lock_path(staging))
    if fd is None:
        # A tree this user cannot write, whose owner never made the lock:
        # this process can only read the staging, never rewrite it.
        yield
        return
    with flocked(
        fd,
        fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH,
        waiting=f"  waiting for another ltvm deploy or build of this "
        f"Lustre tree to finish with {staging}...",
    ):
        yield


def build_turn_lock_path(staging: Path) -> Path:
    """The lock file a deploy holds while it decides on and runs a build."""
    return staging.parent / f".{staging.name}.build.lock"


@contextlib.contextmanager
def build_turn(staging: Path) -> Iterator[None]:
    """Hold one deploy's turn to check this staging and build it if stale.

    Deploys that start together all found the staging stale and each ran
    its own build, one after another under the staging lock; held across
    the check and the build, the deploys after the first find it fresh.
    A file apart from staging_lock's, which the build child takes.
    """
    fd = _open_staging_lock(build_turn_lock_path(staging))
    if fd is None:
        yield
        return
    with flocked(
        fd, waiting=f"  waiting for another deploy's build of {staging}..."
    ):
        yield


def _hash_file(path: Path) -> str | None:
    """Return hex sha256 of a file, or None if it doesn't exist."""
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _hash_staged_modules(staging: Path) -> str:
    """Digest identifying the Lustre modules currently staged.

    Cheap: stats the staged ``.ko`` files rather than reading them
    (staging runs to hundreds of MB).  Path + size + mtime changes
    whenever a build rewrites a module, which is exactly the signal
    the image cache needs.

    The kernel's Module.symvers cannot serve this purpose -- it belongs
    to the kernel build-tree and is identical across two Lustre builds
    against the same kernel, so an image keyed on it alone is never
    invalidated by a Lustre source change.
    """
    h = hashlib.sha256()
    for ko in sorted(staging.rglob("*.ko")):
        try:
            st = ko.stat()
        except OSError:
            continue
        h.update(str(ko.relative_to(staging)).encode())
        h.update(b"\0")
        h.update(f"{st.st_size}:{st.st_mtime_ns}".encode())
        h.update(b"\0")
    return h.hexdigest()


def read_staging_meta(staging: Path) -> dict | None:
    """Load staging meta, or None if missing/unparseable."""
    meta_file = staging / ".ltvm-staging-meta.json"
    if not meta_file.is_file():
        return None
    try:
        data = json.loads(meta_file.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if (staging / ".ltvm-snapshot.json").is_file():
        # Where the ZFS was on the host that published it.  Here it is
        # beside the kernel, where a fetch puts it.
        data.pop("zfs_dir", None)
    return data


def staging_path(
    lustre_tree: str | Path,
    target: str,
    arch: str = "x86_64",
    *,
    kernel: str,
    variant: str = "base",
) -> Path:
    """Return the host-side Lustre build staging directory.

    Lives **inside the user's lustre tree** at
    ``<tree>/.ltvm-staging/<target>/<arch>/<kernel>[/<variant>]/``
    rather than under the shared ltvm output dir.  This is the only
    sane layout for a multi-user host: alice's
    `~alice/lustre-release/.ltvm-staging/` cannot collide with bob's
    `~bob/lustre-release/.ltvm-staging/`, each user owns their own
    staging tree, and `rm -rf <tree>` cleans up the staging along
    with the source.

    ``kernel`` is the resolved kernel directory name (as produced by
    ``target_config.resolve_kernel``).  It is keyed at the staging
    root because DESTDIR layout installs userland files
    (``usr/sbin``, ``usr/bin``, ``etc``, etc.) into the same paths
    regardless of kver -- only ``lib/modules/<kver>/`` naturally
    co-exists.  Without per-kernel keying two sequential
    `ltvm build lustre` runs against different kernels would silently
    clobber each other's userland.

    ``variant`` gets a *sibling* directory (``<kernel>__<variant>``)
    for variants with their own build container, so a MOFED-linked
    Lustre build (``ko2iblnd`` against ``mlx_compat``) can coexist with
    a base build for the same kernel instead of clobbering it.  A
    variant that only changes the VM image builds in the base container,
    so its Lustre is the base's and it shares the base directory.
    Base-variant paths are left unchanged to match the pre-variant
    layout.

    The variant directory used to nest *inside* the base one, which
    defeated the coexistence it was there for: the build script clears
    its DESTDIR with ``rm -rf /staging/*``, and for a base build
    /staging is the parent -- so building base after a variant deleted
    the variant's whole staging tree (a 10-15 minute MOFED build), and
    lustre_status had to filter variant subdirs back out of the base
    tree's .ko count.  As siblings, neither can reach the other.
    """
    from .target_config import container_variant_for

    base = Path(lustre_tree) / ".ltvm-staging" / target / arch / kernel
    variant = container_variant_for(target, variant, arch)
    if variant == "base":
        return base
    return base.parent / f"{kernel}__{variant}"


class BuildResult(TypedDict):
    lustre_tree: str
    kernel_tree: str
    kernel_version: str
    ko_count: int
    container: str | None
    # None for a compile_only build, which installs nothing
    staging: str | None


def _kernel_release(build_tree: str | Path) -> str:
    """Read the kernel version from the build-tree.

    Reads include/config/kernel.release, which is written by the
    kernel build (kernel_build.py).  Returns "unknown" if not present.
    """
    release_file = Path(build_tree) / "include" / "config" / "kernel.release"
    if release_file.exists():
        return release_file.read_text().strip()
    return "unknown"


# Image ids _container_exists found, for the configure-cache key of the
# same build to take instead of asking podman again.
_checked_image_ids: dict[str, str] = {}


def _container_exists(tag: str) -> bool:
    """Check if a podman image exists."""
    from .podman_gc import image_id

    found = image_id(tag)
    if found:
        _checked_image_ids[tag] = found
    return found is not None


def configure_builds_modules(cfg: str) -> bool:
    """Whether a configure command line builds the kernel modules.

    ``--disable-modules`` builds the userland alone (a link check of a
    utility, say), and then the staging has no .ko to verify.  autoconf
    takes the last spelling of a flag, so a later ``--enable-modules``
    wins.
    """
    builds = True
    for word in shlex.split(cfg):
        # autoconf takes -disable-modules as well
        if word.startswith("-"):
            word = "--" + word.lstrip("-")
        if word in ("--disable-modules", "--enable-modules=no"):
            builds = False
        elif word in ("--enable-modules", "--enable-modules=yes"):
            builds = True
    return builds


def configure_stamp_hash(
    cfg: str, zfs_version: str | None = None, lnd_id: str | None = None
) -> str:
    """Identity of a configure run, for the reconfigure stamp.

    The kernel/server stamps don't capture configure flags, so a changed
    targets.yaml configure_args (or --configure) on an unchanged kernel
    would silently reuse the old config.status and the new flags would
    never take effect.

    The ZFS version is hashed separately from the command line because
    ``--with-zfs=/zfs`` is spelled identically for every version -- /zfs
    is a mount point, so switching versions leaves ``cfg``
    byte-identical.  Without it, ``--zfs-version 2.3.4`` on a tree last
    built against 2.4.0 skipped the reconfigure and compiled osd-zfs
    against 2.3.4 headers using the config.h probed against 2.4.0,
    which fails on the dmu_flags_t argument 2.4.0 added ("too many
    arguments to function 'dmu_write_by_dnode'").

    The LND dependencies (``lnd_id``, from lnd_deps.identity) are
    hashed for the same reason: /kfi and /efa are mount points too.
    """
    if not zfs_version and not lnd_id:
        # Hash the bare command line, exactly as this did before ZFS
        # existed, so adding the parameter does not invalidate the
        # stamp in every Lustre tree already on disk and cost everyone
        # one full reconfigure + rebuild per target for nothing.
        return hashlib.sha256(cfg.encode()).hexdigest()
    key = f"{cfg}\0zfs={zfs_version}" if zfs_version else cfg
    if lnd_id:
        key += f"\0lnds={lnd_id}"
    return hashlib.sha256(key.encode()).hexdigest()


# Lustre's configure costs every fresh tree 20-60s, most of it kernel
# compile probes that come out the same for the same configure script,
# flags, kernel and container.  Patch Watcher clones a fresh tree per
# run, so it paid that on every run's first build.  The configure
# cache keeps each configure's config.status, keyed on all of those,
# and a later configure with the same key replays it through
# `./config.status` (about 2s) instead.
#
# The key masks the version: autoconf bakes it into configure, and two
# commits of one branch differ in nothing else there.  The replay puts
# the new version back -- the full string everywhere, and the four
# numbers config/lustre-version.m4 derives from it -- and checks the
# result; anything that does not check out runs configure for real.
# Measured against a real configure five commits away: every Makefile
# and config.h byte-identical, libtool differing only in the build
# host's name in a comment.
#
# The cache lives in the /ccache mount, which is per target container
# and outlives the tree (a host dir, a podman volume on a Mac, or
# whatever a site mounts there).  LTVM_CONFIGURE_CACHE=0 turns it off.
CONFIGURE_CACHE_DIR = "/ccache/ltvm-configure"
CONFIGURE_CACHE_KEEP = 200


def configure_cache_key_base(
    *,
    cfg_hash: str,
    build_tree: Path,
    container_tag: str,
    target: str,
    arch: str,
) -> str | None:
    """The host's half of the configure cache key, or None for no cache.

    Covers what the replay cannot see from inside the tree: the flags
    (cfg_hash, which carries the ZFS version), the kernel's config,
    exported symbols and release, and the container image, whose
    compiler and -devel packages the userspace checks probe.  The
    container adds the version-masked configure script and libtool.
    """
    if os.environ.get("LTVM_CONFIGURE_CACHE", "1") == "0":
        return None
    from .podman_gc import image_id

    image = _checked_image_ids.pop(container_tag, None) or image_id(
        container_tag
    )
    if not image:
        return None
    h = hashlib.sha256()
    for part in (cfg_hash, target, arch, image, _kernel_release(build_tree)):
        h.update(part.encode() + b"\0")
    for name in (".config", "Module.symvers"):
        try:
            h.update((build_tree / name).read_bytes())
        except OSError:
            return None
        h.update(b"\0")
    return h.hexdigest()


def configure_cache_block(cfg: str, key_base: str | None) -> str:
    """Shell that runs configure, through the cache when *key_base* is
    given: replay a cached config.status, else configure for real and
    store its config.status.  Runs in the tree, after autogen.sh, with
    LTVER set."""
    if key_base is None:
        return cfg
    d = CONFIGURE_CACHE_DIR
    return f"""\
LTVM_CC_DIR={d}
VER=$(sed -n "s/^PACKAGE_VERSION='\\(.*\\)'$/\\1/p" configure)
KEY=
if [ -n "$VER" ] && mkdir -p "$LTVM_CC_DIR" 2>/dev/null; then
  VRE=$(printf '%s' "$VER" | sed 's/[][\\.*^$/]/\\\\&/g')
  KEY=$({{ printf '%s\\n' {key_base} "$LTVER"; sed "s/$VRE/@V@/g" configure; }} |
    sha256sum | cut -c1-32)
fi
ltvm_lv() {{
  echo "$1" | sed -re 's/([0-9]+)\\.([0-9]+)\\.([0-9]+)(\\.([0-9]+))?.*/\\1 \\2 \\3/'
}}
ltvm_lv_fix() {{
  f=$(echo "$1" | sed -re 's/([0-9]+)\\.([0-9]+)\\.([0-9]+)([-\\._][a-z]*([0-9]+))?.*/\\5/')
  echo "${{f:-0}}"
}}
# A tree that keeps the version out of config.h (LU-21490) derives FIX
# with git describe's _N_gHASH and _dirty dropped first.
ltvm_lv_fix2() {{
  ltvm_lv_fix "$(echo "$1" | sed -re 's/(_[0-9]+_g[0-9a-f]+)?(_dirty)?$//')"
}}
ltvm_d() {{
  sed -n "s/^D\\[\\"LUSTRE_$2\\"\\]=\\" \\(.*\\)\\"$/\\1/p" "$1"
}}
ltvm_replay() {{
  src=$LTVM_CC_DIR/$KEY.status
  [ -f "$src" ] || return 1
  old=$(sed -n 's/^S\\["PACKAGE_VERSION"\\]="\\(.*\\)"$/\\1/p' "$src")
  [ -n "$old" ] || return 1
  # The cached numbers must be what this derivation gives for its own
  # version, or the derivation is not Lustre's any more.
  cached="$(ltvm_d "$src" MAJOR) $(ltvm_d "$src" MINOR) $(ltvm_d "$src" PATCH) $(ltvm_d "$src" FIX)"
  fixfn=ltvm_lv_fix
  grep -qF lustre_build_version.h configure && fixfn=ltvm_lv_fix2
  [ "$cached" = "$(ltvm_lv "$old") $($fixfn "$old")" ] || return 1
  set -- $(ltvm_lv "$VER") $($fixfn "$VER")
  ore=$(printf '%s' "$old" | sed 's/[][\\.*^$/]/\\\\&/g')
  nrep=$(printf '%s' "$VER" | sed 's/[\\/&]/\\\\&/g')
  sed -e "s/$ore/$nrep/g" \\
    -e "s/^D\\[\\"LUSTRE_MAJOR\\"\\]=.*/D[\\"LUSTRE_MAJOR\\"]=\\" $1\\"/" \\
    -e "s/^D\\[\\"LUSTRE_MINOR\\"\\]=.*/D[\\"LUSTRE_MINOR\\"]=\\" $2\\"/" \\
    -e "s/^D\\[\\"LUSTRE_PATCH\\"\\]=.*/D[\\"LUSTRE_PATCH\\"]=\\" $3\\"/" \\
    -e "s/^D\\[\\"LUSTRE_FIX\\"\\]=.*/D[\\"LUSTRE_FIX\\"]=\\" $4\\"/" \\
    "$src" > config.status.ltvm || return 1
  # Any copy of the old version left over is one the sed missed.  Drop
  # the new one first: a tag's version is a prefix of its commits'.
  if [ "$old" != "$VER" ] &&
    sed "s/$VRE//g" config.status.ltvm | grep -qF "$old"; then
    return 1
  fi
  mv -f config.status.ltvm config.status && chmod +x config.status &&
    ./config.status >/dev/null &&
    {{ grep -qxF "#define VERSION \\"$VER\\"" config.h ||
      grep -qxF "#define PACKAGE_VERSION \\"$VER\\"" \\
        include/lustre_build_version.h 2>/dev/null; }}
}}
if [ -n "$KEY" ] && ltvm_replay; then
  echo "  configure: replayed cached results ($KEY)"
else
  rm -f config.status config.status.ltvm
  {cfg}
  if [ -n "$KEY" ]; then
    {{ cp config.status "$LTVM_CC_DIR/.$KEY.$$" &&
      mv -f "$LTVM_CC_DIR/.$KEY.$$" "$LTVM_CC_DIR/$KEY.status" &&
      ls -1t "$LTVM_CC_DIR"/*.status | tail -n +{CONFIGURE_CACHE_KEEP + 1} |
      xargs -r rm -f; }} || true
  fi
fi"""


def _stamp_suffix(target: str, arch: str) -> str:
    """Reconfigure-stamp suffix that captures both target and arch.

    Stamps live in the (potentially shared) Lustre source tree, so they
    MUST distinguish between two arch builds for the same target --
    otherwise switching arches on the same source tree skips autogen +
    configure and `make` runs against whatever `config.status` the
    other arch left behind, producing corrupt cross-arch artifacts.
    """
    return f"{target}-{arch}"


def _needs_reconfigure(
    lustre_tree: Path,
    build_tree: Path,
    force: bool,
    target: str = DEFAULT_TARGET,
    enable_server: bool = True,
    arch: str = "x86_64",
) -> bool:
    """Return True if configure needs to be re-run."""
    if force:
        return True

    configure_script = lustre_tree / "configure"
    config_status = lustre_tree / "config.status"

    # No configure script yet -- autogen not run
    if not configure_script.exists():
        return True

    # No config.status -- never configured
    if not config_status.exists():
        return True

    # configure is generated from configure.ac + config/*.m4 by
    # autogen.sh (aclocal -I config).  Nothing else tracks those
    # inputs, so an edited feature probe would otherwise never reach
    # config.h: the build "succeeds" against the stale configure and
    # the new HAVE_* macro silently stays undefined.
    conf_mtime = configure_script.stat().st_mtime
    autoconf_inputs = [
        lustre_tree / "configure.ac",
        lustre_tree / "autogen.sh",
        *sorted((lustre_tree / "config").glob("*.m4")),
    ]
    for src in autoconf_inputs:
        if src.exists() and src.stat().st_mtime > conf_mtime:
            print(f"  {src.name} newer than configure, reconfiguring")
            return True

    # Check if previous configure used a different kernel or server
    # flag.  Stamps are per-(target,arch) so switching targets OR
    # arches forces reconfigure even when the source tree is shared.
    suffix = _stamp_suffix(target, arch)
    stamp = lustre_tree / f".ltvm-kernel-{suffix}"
    stamp_server = lustre_tree / f".ltvm-server-{suffix}"
    if stamp.exists():
        prev = stamp.read_text().strip()
        cur = _kernel_release(build_tree)
        if prev != cur:
            print(f"  Kernel changed ({prev} -> {cur}), reconfiguring")
            return True
    else:
        return True  # no stamp = never built for this target
    # The release string survives a rebuild of the same kernel with
    # another config, but configure's probes (FS_VERITY decides whether
    # ldiskfs builds verity.c) read the config.
    kconfig = _hash_file(Path(build_tree) / ".config")
    stamp_kconfig = lustre_tree / f".ltvm-kconfig-{suffix}"
    if kconfig and (
        not stamp_kconfig.exists()
        or stamp_kconfig.read_text().strip() != kconfig
    ):
        print("  Kernel config changed, reconfiguring")
        return True
    # Nor does the config show an edited kernel patch, which can change
    # the exports the probes look for.
    symvers = _hash_file(Path(build_tree) / "Module.symvers")
    stamp_symvers = lustre_tree / f".ltvm-symvers-{suffix}"
    if symvers and (
        not stamp_symvers.exists()
        or stamp_symvers.read_text().strip() != symvers
    ):
        print("  Kernel ABI changed, reconfiguring")
        return True
    if stamp_server.exists():
        prev_server = stamp_server.read_text().strip()
        if prev_server != str(enable_server):
            print(
                f"  Server flag changed ({prev_server} -> {enable_server}), reconfiguring"
            )
            return True
    else:
        return True  # no server stamp = never built for this target

    return False


# Written into a kept cross sysroot once its packages and e2fsprogs are in.
SYSROOT_READY = ".ltvm-ready"


def cross_sysroot_dir(
    container_tag: str, host_machine: str, purpose: str = ""
) -> Path:
    """The kept cross sysroot for builds in *container_tag*: one per
    build of the container, by its image id, so a rebuilt container
    starts a new one and the old ones are removed.  One with other
    packages than Lustre's has a *purpose*."""
    from .host_uninstall import cache_dir
    from .podman_run import rmtree
    from .release_package import container_image_id

    image_id = (container_image_id(container_tag) or "").removeprefix("sha256:")
    image_id = image_id[:12] or "unknown"
    root = cache_dir() / "cross-sysroot"
    suffix = f"-{purpose}" if purpose else ""
    path = root / f"{container_tag}-{image_id}-{host_machine}{suffix}"
    if root.is_dir():
        # Exactly an image id: other containers' tags start with this one.
        mine = re.compile(
            f"{re.escape(container_tag)}-([0-9a-f]{{12}}|unknown)-"
            f"{re.escape(host_machine)}(-[a-z]+)?"
        )
        for old in root.iterdir():
            found = mine.fullmatch(old.name)
            if found and found[1] != image_id and old.is_dir():
                rmtree(old)
    path.mkdir(parents=True, exist_ok=True)
    return path


def cross_host_tools_dir(
    build_tree: Path, target: str, arch: str, host_machine: str
) -> Path:
    """Where the host programs rebuilt for *build_tree* are cached:
    one directory per kernel (by its input hash) and host arch."""
    from .host_uninstall import cache_dir

    try:
        meta = json.loads((build_tree.parent / "meta.json").read_text())
        ident = str(meta.get("input_hash") or "unhashed")
    except (OSError, ValueError):
        ident = "unhashed"
    root = cache_dir() / "cross-host-tools"
    root.mkdir(parents=True, exist_ok=True)
    return root / (
        f"{target}-{arch}-{build_tree.parent.name}-{ident}-{host_machine}"
    )


def cross_host_tools_script(
    kernel: str, host_tools_dir: Path, xinfo: CrossInfo
) -> str:
    """The container command that gives the kernel tree mounted at
    *kernel* (a ``:O`` overlay) host programs for this host, cached in
    *host_tools_dir* (mounted under /hosttools) and /ltvm-common."""
    return (
        f"bash /ltvm-common/cross-host-tools.sh {kernel} "
        f"/hosttools/{host_tools_dir.name} {xinfo.kbuild_arch} "
        f"{xinfo.triple}-"
    )


@uses_artifacts("build_tree")
def build_lustre(
    lustre_tree: str | Path,
    build_tree: str | Path,
    *,
    container_tag: str | None = None,
    target: str = DEFAULT_TARGET,
    enable_server: bool = True,
    extra_configure: list[str] | None = None,
    jobs: int | None = None,
    force: bool = False,
    arch: str = "x86_64",
    kernel: str | None = None,
    variant: str = "base",
    zfs_src: str | Path | None = None,
    zfs_version: str | None = None,
    lnd_dirs: dict[str, Path] | None = None,
    compile_only: bool = False,
    dkms: bool = False,
) -> BuildResult:
    """Build a Lustre source tree.

    Runs inside the build container when available (cross-OS
    capable).  Falls back to host build if no container.

    lustre_tree:    Path -- Lustre source directory
    build_tree:     Path -- ltvm kernel build-tree
    container_tag:  str  -- podman image tag (e.g.,
                            'ltvm-build-rocky9')
    enable_server:  bool -- pass --enable-server to configure
    extra_configure: list[str] -- additional configure args
    jobs:           int or None -- parallel jobs (None = the host
                    build budget's share, see build_budget)
    force:          bool -- force full clean + reconfigure
    zfs_src:        Path or None -- a built ZFS source tree (see
                    zfs_build).  When given it is bind-mounted at /zfs
                    and configure gets --with-zfs=/zfs, so the build
                    produces osd-zfs alongside osd-ldiskfs.
    zfs_version:    str or None -- recorded in the staging meta so
                    deploy knows which ZFS artifact to ship with it
    lnd_dirs:       {"kfi": dir, "efa": dir} or None -- the
                    lnd_deps.ensure() result for the hardware LNDs to
                    build (kfilnd, efalnd), mounted at /kfi and /efa
    compile_only:   bool -- configure and make, and stop there: no
                    `make install`, nothing written to or locked in
                    the staging dir, so no deploy or image build can
                    pick the result up (``ltvm build check``)
    dkms:           bool -- replace the staged modules with ones dkms
                    built from Lustre's DKMS packages (dkms_build)

    Raises RuntimeError on build failure.
    """
    lustre_tree = Path(lustre_tree).resolve()
    build_tree = Path(build_tree).resolve()

    if not lustre_tree.is_dir():
        raise ValueError(f"Not a directory: {lustre_tree}")
    if not (lustre_tree / "lustre" / "kernel_patches").is_dir():
        raise ValueError(f"{lustre_tree} does not look like a Lustre tree")
    if not build_tree.is_dir():
        raise ValueError(
            f"Kernel build-tree not found: {build_tree}\n"
            f"Run 'ltvm build kernel <target>' first"
        )
    if not (build_tree / "Module.symvers").exists():
        raise ValueError(
            f"Module.symvers missing from {build_tree}\n"
            f"Kernel build may be incomplete"
        )

    if zfs_src is not None:
        zfs_src = Path(zfs_src).resolve()
        if not (zfs_src / "zfs_config.h").is_file():
            raise ValueError(
                f"{zfs_src} is not a configured ZFS tree "
                f"(no zfs_config.h)\n"
                f"Run 'ltvm build zfs <target>' first"
            )
        if not enable_server:
            raise ValueError(
                "ZFS is a server backend; --with-zfs makes no sense "
                "for a client-only build"
            )

    kver = _kernel_release(build_tree)

    if not container_tag:
        raise RuntimeError(
            "No build container specified. Run: ltvm build container <target>"
        )
    if not _container_exists(container_tag):
        raise RuntimeError(
            f"Build container '{container_tag}' not found.\n"
            f"Run: ltvm build container <target>"
        )

    _, host_staging = _resolve_staging(
        lustre_tree, target, arch, kernel, kver, variant
    )
    with (
        _tree_build_lock(lustre_tree),
        contextlib.nullcontext()
        if compile_only
        else staging_lock(host_staging, exclusive=True),
    ):
        return _build_in_container(
            lustre_tree,
            build_tree,
            container_tag,
            kver,
            enable_server,
            extra_configure,
            jobs,
            force,
            arch=arch,
            target=target,
            kernel=kernel,
            variant=variant,
            zfs_src=zfs_src,
            zfs_version=zfs_version,
            lnd_dirs=lnd_dirs,
            compile_only=compile_only,
            dkms=dkms,
        )


def _resolve_staging(
    lustre_tree: Path,
    target: str,
    arch: str,
    kernel: str | None,
    kver: str,
    variant: str,
) -> tuple[str, Path]:
    """The full kernel directory name and the staging dir a build writes."""
    try:
        from .target_config import TargetConfig

        resolved_kernel = TargetConfig(target, arch=arch).resolve_kernel(kernel)
    except Exception:
        resolved_kernel = kernel or kver
    return resolved_kernel, staging_path(
        lustre_tree,
        target,
        arch=arch,
        kernel=resolved_kernel,
        variant=variant,
    )


def _kernel_changed(
    lustre_tree: Path,
    build_tree: Path,
    target: str = DEFAULT_TARGET,
    arch: str = "x86_64",
) -> bool:
    """Return True iff any `.ltvm-kernel-*` stamp in the tree names a
    kernel other than the one we're about to build against.

    Legacy, and deliberately pessimistic: it cannot distinguish "this
    tree currently holds another target's autoconf state" from "this
    tree also built another target at some point in the past", so a
    tree that has ever served two targets answers True forever.  Kept
    only as the one-shot fallback for a tree carrying no claim stamp
    yet -- see _tree_claim_changed.
    """
    cur = _kernel_release(build_tree)
    stamps = list(lustre_tree.glob(".ltvm-kernel-*"))
    if not stamps:
        return False
    for stamp in stamps:
        try:
            if stamp.read_text().strip() != cur:
                return True
        except OSError:
            continue
    return False


# One tree-wide stamp naming whoever the tree's shared autoconf state
# (config.h, config.cache, .deps, staged ldiskfs sources) currently
# belongs to.  Written inside the container immediately after the
# cleanup that establishes the claim, so it can never vouch for a
# distclean that didn't run.
CLAIM_STAMP = ".ltvm-last-build"
# Touched by a compile_only build once make has succeeded.
COMPILED_MARKER = ".ltvm-compiled"

# Holds a build's start time, in ns, until the build's own shell ends,
# whatever the result.  A time still in it means the container was
# killed.  Emptied, not deleted: that would touch the tree's directory,
# which deploy takes for an edit.
UNFINISHED_MARKER = ".ltvm-unfinished"
# In a staging: what lustre-install-inner.sh leaves when it has installed
# all that make had built, and the next build may add only what changed.
INSTALLED_MARKER = ".ltvm-installed"
INSTALL_SCRIPT = Path(__file__).parent / "lustre-install-inner.sh"
INSTALL_MOUNT = "/ltvm-install.sh"
# On a build's container: the tree it builds.
TREE_LABEL = "ltvm.lustre-tree"
_COMPILER_OUTPUT = (
    ".a", ".cmd", ".ko", ".la", ".lo", ".mod", ".o", ".so",
)  # fmt: skip


def _tree_claim(target: str, arch: str, variant: str, kver: str) -> str:
    """The identity a build claims the shared source tree for."""
    return f"{target} {arch} {variant} {kver}"


def _tree_claim_changed(
    lustre_tree: Path,
    build_tree: Path,
    target: str = DEFAULT_TARGET,
    arch: str = "x86_64",
    variant: str = "base",
) -> bool:
    """Return True iff the tree's shared autoconf state was last
    written by a build other than the one we're about to run -- which
    is what makes `make distclean` necessary.

    Autoconf state is per-tree, not per-target, because the Lustre
    source is shared.  So what matters is who wrote it LAST, not which
    targets the tree has ever built: a tree that alternates rocky9 and
    rocky10 needs a distclean on every switch, and a tree that builds
    rocky9 twice in a row needs none the second time.
    """
    want = _tree_claim(target, arch, variant, _kernel_release(build_tree))
    claim = lustre_tree / CLAIM_STAMP
    if claim.is_file():
        try:
            return claim.read_text().strip() != want
        except OSError:
            return True
    # No claim stamp: either a fresh tree (nothing to distclean) or a
    # tree last built by an ltvm predating the stamp.  Fall back to the
    # legacy sweep, which distcleans at most once -- the claim that
    # build writes answers for every run after it.
    return _kernel_changed(lustre_tree, build_tree)


def _remove_orphan_build(lustre_tree: Path) -> None:
    """Remove a build container of this tree whose ltvm was killed.

    Call with the tree's build lock held: any container still running
    then has no ltvm, and nothing would use what it builds.
    """
    label = f"{TREE_LABEL}={lustre_tree}"
    try:
        r = subprocess.run(
            ["podman", "ps", "--quiet", "--filter", f"label={label}"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if r.returncode != 0:
            raise RuntimeError(
                f"Cannot tell whether another build of {lustre_tree} is "
                f"running: {r.stderr.strip()}"
            )
        for cid in r.stdout.split():
            print(
                f"  Removing container {cid}, left by a build that was killed"
            )
            r = subprocess.run(
                ["podman", "rm", "-f", "--time", "0", cid],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if r.returncode != 0:
                raise RuntimeError(
                    f"Container {cid} is still building {lustre_tree} and "
                    f"could not be removed: {r.stderr.strip()}"
                )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(
            f"Cannot stop an earlier build of {lustre_tree}: {e}"
        ) from e


def _discard_unfinished(lustre_tree: Path) -> None:
    """Delete what the compilers wrote in a build that was killed.

    A killed make leaves files half written and newer than their
    sources: a cut .cmd stops every later make, and a cut or partly
    processed object is taken as up to date.  Nothing tells those from
    the good ones, so all that build's go.  Only files git ignores do.
    """
    from .staging_sources import _git_ls

    try:
        since_ns = int((lustre_tree / UNFINISHED_MARKER).read_text())
    except (OSError, ValueError):
        return
    ignored = _git_ls(
        lustre_tree, "--others", "--ignored", "--exclude-standard"
    )
    if ignored is None:
        print(
            "  WARNING: the last build was killed, and git could not say "
            "which files are its output, so none were deleted.  If this "
            "build fails on a damaged file, delete that file."
        )
        return
    n = 0
    kept = []
    for rel in sorted(ignored):
        if not rel.endswith(_COMPILER_OUTPUT):
            continue
        path = lustre_tree / rel
        try:
            if path.lstat().st_mtime_ns >= since_ns:
                path.unlink()
                n += 1
        except FileNotFoundError:
            pass
        except OSError as e:
            kept.append(str(e))
    if n:
        print(f"  The last build was killed; deleted {n} files it compiled")
    if kept:
        print(
            f"  WARNING: {len(kept)} files the killed build may have left "
            f"damaged could not be deleted: {kept[0]}"
        )


def _mark_unfinished(lustre_tree: Path, since_ns: int) -> None:
    marker = lustre_tree / UNFINISHED_MARKER
    try:
        try:
            marker.write_text(f"{since_ns}\n")
        except PermissionError:
            # A sudo build that failed leaves root's.
            marker.unlink()
            marker.write_text(f"{since_ns}\n")
    except OSError as e:
        print(
            f"  WARNING: if this build is killed, the next one will not "
            f"repair the tree: {e}"
        )


def _invalidate_stale_ldiskfs(lustre_tree: Path) -> None:
    """ldiskfs's `sources` stamp depends on the series file and the
    kernel headers but NOT on the individual patches under
    ldiskfs/kernel_patches/, so an edited patch never restages the
    generated ldiskfs/*.c and the build links stale code (typically
    surfacing as `modpost: "ldiskfs_<sym>" undefined`).  Drop the
    stamp when any patch is newer so make restages."""
    stamp = lustre_tree / "ldiskfs" / "sources"
    if not stamp.is_file():
        return
    try:
        stamp_m = stamp.stat().st_mtime
        for p in (lustre_tree / "ldiskfs" / "kernel_patches").rglob("*"):
            if p.is_file() and p.stat().st_mtime > stamp_m:
                print(
                    f"  ldiskfs patch {p.name} newer than staged "
                    "sources, restaging"
                )
                stamp.unlink()
                return
    except OSError:
        pass


def _sources_edited_since(lustre_tree: Path, since_ns: int) -> Iterator[str]:
    """The source files modified after *since_ns*.  Only files git tracks
    count: the build writes many others in the tree."""
    from .staging_sources import tracked_files

    for rel in sorted(tracked_files(lustre_tree) or ()):
        try:
            st = (lustre_tree / rel).lstat()
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) and st.st_mtime_ns > since_ns:
            yield rel


def _source_edited_since(lustre_tree: Path, since_ns: int) -> str | None:
    """A source file modified after *since_ns*, if any."""
    return next(_sources_edited_since(lustre_tree, since_ns), None)


def _little_to_compile(lustre_tree: Path, host_staging: Path) -> bool:
    """Whether the sources edited since *host_staging* was built come to a
    few compiles: no header or build file, which many objects depend on."""
    try:
        built = (host_staging / ".ltvm-staging-stamp").stat().st_mtime_ns
    except OSError:
        return False
    n = 0
    for rel in _sources_edited_since(lustre_tree, built):
        if rel.endswith(".c"):
            n += 1
        elif not rel.endswith((".sh", ".ltsh")) and not rel.startswith(
            "Documentation/"
        ):
            return False
    return n <= build_budget.MIN_JOBS


@contextlib.contextmanager
def _edits_outdate_output(lustre_tree: Path, since_ns: int) -> Iterator[None]:
    """Keep make from passing over a source saved during the build.

    An object whose compiler had read the old text can still be written
    after the save, so it looks up to date.  When a source was edited,
    the ignored files written since are dated back to *since_ns*, before
    the edit.  The sources' own times are left alone.
    """
    from .staging_sources import _git_ls

    try:
        yield
    finally:
        if _source_edited_since(lustre_tree, since_ns):
            ignored = ("--others", "--ignored", "--exclude-standard")
            for rel in _git_ls(lustre_tree, *ignored) or ():
                path = lustre_tree / rel
                with contextlib.suppress(OSError):
                    if path.lstat().st_mtime_ns > since_ns:
                        os.utime(
                            path,
                            ns=(since_ns, since_ns),
                            follow_symlinks=False,
                        )


def _hit_clock_skew(lustre_tree: Path, since: float) -> bool:
    """configure aborts with "newly created file is older than
    distributed files!" when the host clock steps backwards mid-run
    (WSL2 after an NTP correction, typically).  The condition is gone
    on the next run, so it is worth exactly one automatic retry.
    Only trust a config.log written by THIS build: the message
    lingers in old logs."""
    log = lustre_tree / "config.log"
    try:
        if log.stat().st_mtime < since:
            return False
        return "older than distributed files" in log.read_text(errors="ignore")
    except OSError:
        return False


# Symbols Lustre's in-kernel o2iblnd links against, from rdma_cm: a
# kernel without them (no CONFIG_INFINIBAND, or no
# CONFIG_INFINIBAND_ADDR_TRANS) fails configure --with-o2ib=yes.
_O2IB_SYMBOLS = ("rdma_destroy_id", "rdma_create_qp")


def kernel_has_o2ib(build_tree: Path) -> tuple[bool | None, str]:
    """Whether a kernel build-tree can build Lustre's ko2iblnd, and why.

    Module.symvers decides when it exists: it lists every exported
    symbol, built-in or modular, so rdma_cm's are there exactly when
    o2iblnd can link.  Without it, CONFIG_INFINIBAND and
    CONFIG_INFINIBAND_ADDR_TRANS in .config (or autoconf.h) stand in.
    An empty Module.symvers counts as none.  Returns (None, reason)
    when the tree says nothing either way.
    """
    symvers = build_tree / "Module.symvers"
    try:
        with symvers.open(errors="replace") as fp:
            lines = 0
            found: set[str] = set()
            for line in fp:
                lines += 1
                f = line.split("\t")
                if len(f) > 1 and f[1] in _O2IB_SYMBOLS:
                    found.add(f[1])
    except OSError:
        lines = 0
    if lines:
        if found:
            return (True, "rdma_cm symbols in Module.symvers")
        return (False, "no rdma_destroy_id in its Module.symvers")

    for name, prefix in (
        (".config", "CONFIG_"),
        ("include/generated/autoconf.h", "#define CONFIG_"),
    ):
        try:
            text = (build_tree / name).read_text(errors="replace")
        except OSError:
            continue
        opts = {
            line[len(prefix) :].split("=" if prefix == "CONFIG_" else " ")[0]
            for line in text.splitlines()
            if line.startswith(prefix)
        }
        ok = {"INFINIBAND", "INFINIBAND_ADDR_TRANS"} <= opts or (
            "INFINIBAND_MODULE" in opts and "INFINIBAND_ADDR_TRANS" in opts
        )
        if ok:
            return (True, f"CONFIG_INFINIBAND in {name}")
        return (False, f"no CONFIG_INFINIBAND/INFINIBAND_ADDR_TRANS in {name}")
    return (None, "no Module.symvers, .config or autoconf.h")


def _names_o2ib(extra_configure: list[str] | None) -> bool:
    """Whether a target or the user already chose an o2ib setting."""
    return any(
        a.split("=", 1)[0] in ("--with-o2ib", "--without-o2ib")
        for a in extra_configure or []
    )


def _o2ib_refusal(
    build_tree: Path, meta: dict, why: str, target: str, arch: str
) -> str:
    """Why a kernel without InfiniBand is not built --with-o2ib=no."""
    missed = [
        m for m in meta.get("config_overlay_missed") or [] if "INFINIBAND" in m
    ]
    if missed:
        cause = "the shared config overlay could not turn on " + ", ".join(
            missed
        )
    elif meta and "config_overlay_missed" not in meta:
        cause = "it was built before the shared config overlay added it"
    else:
        cause = "nothing in its target turns InfiniBand off"
    return (
        f"Kernel has no InfiniBand ({why}), and {cause}.  "
        f"Rebuild it (ltvm build kernel {target} --arch {arch} "
        f"--kernel {build_tree.parent.name}), turn InfiniBand off in the "
        f"target's kernels.config (CONFIG_INFINIBAND: n), or build without "
        f"ko2iblnd: --configure=--with-o2ib=no"
    )


def o2ib_configure_flag(
    build_tree: Path,
    extra_configure: list[str] | None,
    target: str = DEFAULT_TARGET,
    arch: str = "x86_64",
) -> str:
    """``--with-o2ib=yes``, or ``=no`` for a kernel built without
    InfiniBand on purpose.

    Every kernel gets InfiniBand from the shared config overlay, so one
    without it is stale or a missed overlay entry unless its meta.json
    records ``infiniband_opt_out``; that is refused rather than quietly
    built without ko2iblnd.  An explicit --with-o2ib or --without-o2ib
    from configure_args or --configure is appended later and wins.
    """
    if _names_o2ib(extra_configure):
        return "--with-o2ib=yes"
    has, why = kernel_has_o2ib(build_tree)
    if has is not False:
        return "--with-o2ib=yes"
    try:
        meta = json.loads((build_tree.parent / "meta.json").read_text())
    except (OSError, ValueError):
        meta = {}
    if meta.get("infiniband_opt_out"):
        print(
            f"  Kernel is built without InfiniBand ({why}): "
            f"configuring --with-o2ib=no"
        )
        return "--with-o2ib=no"
    raise RuntimeError(_o2ib_refusal(build_tree, meta, why, target, arch))


def elf_build_id(path: Path) -> str:
    """The GNU build ID in the notes of the 64-bit ELF file *path*, or "".
    Read here, as macOS hosts may have no readelf."""
    import struct

    try:
        with path.open("rb") as f:
            hdr = f.read(64)
            if len(hdr) < 64 or hdr[:4] != b"\x7fELF" or hdr[4] != 2:
                return ""
            end = "<" if hdr[5] == 1 else ">"
            (shoff,) = struct.unpack(end + "Q", hdr[40:48])
            shentsize, shnum = struct.unpack(end + "HH", hdr[58:62])
            for i in range(shnum):
                f.seek(shoff + i * shentsize)
                sh = f.read(64)
                (stype,) = struct.unpack(end + "I", sh[4:8])
                if stype != 7:  # SHT_NOTE
                    continue
                off, size = struct.unpack(end + "QQ", sh[24:40])
                f.seek(off)
                notes = f.read(min(size, 1 << 16))
                pos = 0
                while pos + 12 <= len(notes):
                    namesz, descsz, ntype = struct.unpack(
                        end + "III", notes[pos : pos + 12]
                    )
                    name = pos + 12
                    desc = name + (namesz + 3) // 4 * 4
                    if ntype == 3 and notes[name : name + namesz] == b"GNU\0":
                        return notes[desc : desc + descsz].hex()
                    pos = desc + (descsz + 3) // 4 * 4
    except (OSError, struct.error):
        return ""
    return ""


def vmlinux_id(build_tree: Path) -> str:
    """Which vmlinux the kernel of *build_tree* has, or "" for none: its
    GNU build ID, the one a guest running it shows, when it has one."""
    vmlinux = build_tree.parent / "vmlinux"
    try:
        st = vmlinux.stat()
    except OSError:
        return ""
    return elf_build_id(vmlinux) or f"{st.st_size}:{st.st_mtime_ns}"


def _config_has(build_tree: Path, option: str) -> bool:
    try:
        return f"\n{option}=y\n" in "\n" + (build_tree / ".config").read_text()
    except OSError:
        return False


def module_btf_possible(build_tree: Path) -> bool:
    """Whether a build against *build_tree* gives its modules BTF."""
    return (
        (build_tree.parent / "vmlinux").is_file()
        and (build_tree / "vmlinux").is_symlink()
        and _config_has(build_tree, "CONFIG_DEBUG_INFO_BTF_MODULES")
        and bool(elf_build_id(build_tree.parent / "vmlinux"))
    )


def _drop_vmlinux_link(build_tree: Path) -> None:
    """Remove the build tree's link to /vmlinux, if it has one."""
    link = build_tree / "vmlinux"
    try:
        if link.is_symlink() and os.readlink(link) == "/vmlinux":
            link.unlink()
    except OSError as e:
        print(f"--- WARNING: could not remove {link}: {e}")


def _vmlinux_for_btf(build_tree: Path) -> Path | None:
    """The kernel's vmlinux, for the modules' BTF, or None when they
    get none.

    Kbuild gives a module BTF only when the build tree has a vmlinux,
    which the kernel artifacts leave out.  The build tree has a link
    to /vmlinux, where the build container mounts the real one; without
    the mount it dangles and Kbuild skips BTF as before.

    A build that mounts no vmlinux removes that link.  Older kernels
    (RHEL 8's 4.18) pass ``$(wildcard vmlinux)`` to modpost, which a
    dangling link matches, and modpost then fails on the missing file.
    The kernel builds add the link whether or not the kernel can give
    modules BTF, so a locally built Rocky 8 kernel has one.
    """
    vmlinux = build_tree.parent / "vmlinux"
    # without a build ID a guest's kernel cannot be checked against it
    if (
        not vmlinux.is_file()
        or not _config_has(build_tree, "CONFIG_DEBUG_INFO_BTF_MODULES")
        or not elf_build_id(vmlinux)
    ):
        _drop_vmlinux_link(build_tree)
        return None
    link = build_tree / "vmlinux"
    if not link.is_symlink() and not link.exists():
        try:
            link.symlink_to("/vmlinux")
        except FileExistsError:
            pass
        except OSError:
            return None
    return vmlinux


def genksyms_cache_mounts(
    build_tree: Path | str, kernel_src: str, host_tools_dir: Path | None
) -> list[str]:
    """``-v`` options that put targets/common/genksyms-cache.sh in front
    of the kernel's genksyms, so a fresh tree reuses the symbol versions
    an earlier build worked out.

    Only for a native build against the build-tree itself: a cross
    build rebuilds the kernel's host tools in an overlay, and a podman
    volume (macOS) is not a host path to mount the real binary from.
    LTVM_GENKSYMS_CACHE=0 turns it off.
    """
    real = Path(build_tree) / "scripts" / "genksyms" / "genksyms"
    if (
        os.environ.get("LTVM_GENKSYMS_CACHE", "1") == "0"
        or host_tools_dir is not None
        or kernel_src != str(build_tree)
        or not real.is_file()
    ):
        return []
    from .target_config import TARGETS_DIR

    wrapper = TARGETS_DIR / "common" / "genksyms-cache.sh"
    return [
        "-v",
        f"{real}:/ltvm-genksyms.real:ro",
        "-v",
        f"{wrapper}:/kernel/scripts/genksyms/genksyms:ro",
    ]


def _verify_install(host_staging: Path, cfg: str) -> None:
    """Post-install verification.  `make install` can return rc=0 even
    when the install was partial (e.g. a failed sub-make under a
    trap, or a missing DESTDIR component silently skipped).  If we
    stamp a half-populated staging dir, `ltvm deploy` will happily
    rsync near-empty trees into the VM and fail mysteriously at
    mount time.  Assert the baseline artifacts exist before stamping:
    the .ko unless configure was told --disable-modules.
    RHEL/Rocky DESTDIR installs lay modules under extra/; Debian/Ubuntu
    puts them directly under net/ and fs/.  Accept either layout.
    """
    ko_probe = list((host_staging / "lib" / "modules").rglob("*.ko"))
    mount_lustre = None
    for candidate in (
        host_staging / "sbin" / "mount.lustre",
        host_staging / "usr" / "sbin" / "mount.lustre",
    ):
        if candidate.exists():
            mount_lustre = candidate
            break
    if not ko_probe and configure_builds_modules(cfg):
        raise RuntimeError(
            f"Lustre install verification failed: no .ko files under "
            f"{host_staging}/lib/modules/ -- `make install` may have "
            f"silently partial-failed.  Not writing stamps."
        )
    if mount_lustre is None:
        raise RuntimeError(
            f"Lustre install verification failed: mount.lustre not "
            f"found under {host_staging}/sbin or usr/sbin -- "
            f"`make install` may have silently partial-failed.  "
            f"Not writing stamps."
        )


def built_modules(lustre_tree: Path) -> list[Path]:
    """The .ko files make left in the tree, staging aside."""
    return [
        ko
        for ko in lustre_tree.rglob("*.ko")
        if ".ltvm-staging" not in ko.relative_to(lustre_tree).parts
    ]


@dataclass(frozen=True)
class _LustreOptions:
    """What Lustre is configured with, and the out-of-tree code it is
    compiled against."""

    enable_server: bool
    extra_configure: list[str] | None
    zfs_src: Path | None
    zfs_version: str | None
    # {"kfi": dir, "efa": dir}, for the hardware LNDs asked for
    lnd_dirs: dict[str, Path]

    @property
    def lnds(self) -> tuple[str, ...]:
        return tuple(sorted(self.lnd_dirs))


@dataclass(frozen=True)
class _KernelUsed:
    """The kernel a build reads, as it was when the build began."""

    kconfig_hash: str | None
    symvers_hash: str | None
    # Mounted for the modules' BTF, or None when they get none.
    vmlinux: Path | None
    # Which one that is, as vmlinux_id() has it, or "".
    vmlinux_id: str


@dataclass(frozen=True)
class _CrossBuild:
    """A build for another architecture than the container's own."""

    info: CrossInfo
    host_machine: str
    # Kept between builds; None on macOS, where the kernel tree is a
    # podman volume.
    host_tools_dir: Path | None
    sysroot_dir: Path | None


def _pin_and_report_version(lustre_tree: Path) -> LustreVersion:
    """Decide the version this build carries, and say which it is."""
    version = pin_version(lustre_tree)
    if version.source == "default":
        print(undetermined_warning(version))
    else:
        src = "git" if version.source == "git" else "LUSTRE-VERSION-FILE"
        print(f"  Lustre version: {version.version} (from {src})")
        if warning := stale_tags_warning(lustre_tree, version):
            print(warning)
    return version


def _read_kernel(build_tree: Path) -> _KernelUsed:
    """Note which kernel *build_tree* holds, and ready its vmlinux link
    (_vmlinux_for_btf)."""
    kconfig_used = _hash_file(build_tree / ".config")
    symvers_hash = _hash_file(build_tree / "Module.symvers")
    vmlinux = _vmlinux_for_btf(build_tree)
    vmlinux_used = vmlinux_id(build_tree) if vmlinux else ""
    return _KernelUsed(kconfig_used, symvers_hash, vmlinux, vmlinux_used)


def _kernel_rebuilt(used: _KernelUsed, build_tree: Path) -> bool:
    """Whether *build_tree* no longer holds the kernel a build read."""
    return (
        used.kconfig_hash != _hash_file(build_tree / ".config")
        or used.symvers_hash != _hash_file(build_tree / "Module.symvers")
        or bool(used.vmlinux_id and used.vmlinux_id != vmlinux_id(build_tree))
    )


def _relink_for_vmlinux(
    lustre_tree: Path, suffix: str, vmlinux_used: str
) -> None:
    """Delete the tree's modules when their BTF is not of this vmlinux."""
    stamp_vmlinux = lustre_tree / f".ltvm-vmlinux-{suffix}"
    # relink for a new vmlinux, or to drop BTF split against one gone
    if (vmlinux_used or stamp_vmlinux.is_file()) and (
        not stamp_vmlinux.is_file()
        or stamp_vmlinux.read_text().strip() != vmlinux_used
    ):
        # their BTF is split against vmlinux: Kbuild relinks them
        print("  Kernel vmlinux changed, relinking modules for their BTF")
        stamp_vmlinux.unlink(missing_ok=True)
        for ko in lustre_tree.rglob("*.ko"):
            if ".ltvm-staging" not in ko.parts:
                ko.unlink(missing_ok=True)


def _plan_cross_build(
    build_tree: Path, container_tag: str, target: str, arch: str
) -> _CrossBuild | None:
    """How to build for *arch* on this host, or None for a native build."""
    # Detect cross-compilation.  Symmetric in both directions so an
    # aarch64 host can cross-build x86_64 Lustre and vice versa.
    import platform

    from .cross_compile import cross_info

    host_machine = platform.machine()
    xinfo = cross_info(arch, host_machine)
    if not xinfo.crossing:
        return None
    # A kernel built on another architecture carries host programs
    # (fixdep, modpost...) that cannot run here: rebuild them in an
    # overlay of the tree, once per kernel and host (cross-host-tools.sh).
    # Not on macOS, where the tree is a podman volume, not a bind mount.
    # The cross sysroot is kept between builds the same way.
    host_tools_dir: Path | None = None
    sysroot_dir: Path | None = None
    if build_volumes.kernel_tree_mount(build_tree, container_tag) == str(
        build_tree
    ):
        host_tools_dir = cross_host_tools_dir(
            build_tree, target, arch, host_machine
        )
        sysroot_dir = cross_sysroot_dir(container_tag, host_machine)
    return _CrossBuild(xinfo, host_machine, host_tools_dir, sysroot_dir)


def _configure_line(
    o2ib: str, options: _LustreOptions, xinfo: CrossInfo | None
) -> str:
    """The ./configure command.  *xinfo* is None for a native build.

    configure_stamp_hash hashes it: any change to what this returns
    for the same build reconfigures and rebuilds every tree on disk.
    """
    from . import lnd_deps

    # --with-o2ib=yes: build the in-kernel o2iblnd (ko2iblnd.ko) against
    # the target kernel's own ib_core/rdma_cm and include/rdma/.  Softroce
    # (rxe) needs the LND for RDMA testing without hardware.  The
    # external OFED probe, which needs MOFED / rdma-core-devel headers
    # the build container lacks, is not involved.
    #
    # extra_configure is appended after this line, and autoconf takes
    # the last spelling of a flag, so a target's configure_args or
    # `--configure --with-o2ib=no` still opts out.  A kernel built
    # without InfiniBand on purpose gets --with-o2ib=no, and any other
    # kernel without it is refused (o2ib_configure_flag).
    cfg = f"./configure --with-linux=/kernel {o2ib}"
    if xinfo:
        cfg += f" --host={xinfo.triple}"
        # CROSS_CC_FLAGS / CROSS_PKG_CONFIG_* come from _cross_steps:
        # RHEL points them at /sysroot-<arch>; Debian points them at
        # the multiarch dirs.  Quote each value so spaces in CC (sysroot
        # path + flag) survive the bash heredoc unchanged.
        cfg += f' "CC={xinfo.triple}-gcc $CROSS_CC_FLAGS"'
        cfg += f" ARCH={xinfo.kbuild_arch} CROSS_COMPILE={xinfo.triple}-"
        cfg += ' "PKG_CONFIG_LIBDIR=$CROSS_PKG_CONFIG_LIBDIR"'
        cfg += ' "PKG_CONFIG_SYSROOT_DIR=$CROSS_PKG_CONFIG_SYSROOT_DIR"'
    if options.enable_server:
        cfg += " --enable-server"
    else:
        cfg += " --disable-server"
    # --with-zfs points at the tree zfs_build left configured and built
    # against this same kernel.  Lustre's LB_ZFS reads zfs_config.h and
    # module/Module.symvers from it for osd_zfs.ko, and LB_ZFS_USER
    # picks up the in-tree libspl/libzfs headers and .libs for the
    # mount_osd_zfs.so plugin.  ldiskfs is unaffected: this adds a
    # second OSD rather than replacing the first.
    if options.zfs_src is not None:
        cfg += " --with-zfs=/zfs"
    for a in lnd_deps.configure_args(options.lnds):
        cfg += f" {a}"
    if xinfo:
        # The container's mpicc builds for the host.
        cfg += " --disable-mpitests"
        cfg += " --libdir=$CROSS_LIBDIR $CROSS_CONFIGURE"
    else:
        # Lustre's MPI test programs (mdsrate, cascading_rw,
        # write_disjoint...) build only when configure finds mpicc, and EL
        # keeps it off PATH; parallel-scale and performance-sanity skip
        # without them.  Expanded in the container.
        cfg += (
            ' "--enable-mpitests=$(command -v mpicc ||'
            ' ls /usr/lib64/openmpi/bin/mpicc 2>/dev/null || echo no)"'
        )
    if options.extra_configure:
        # shlex.quote each arg so paths with spaces (e.g.
        # --with-linux="/tmp/build dir/linux") and configure flags with
        # shell metacharacters (e.g. CFLAGS='-O2 -g') survive
        # interpolation into the bash heredoc fed to `podman run -c`.
        # Plain space-join would split a quoted value into multiple
        # configure args -- or worse, a metachar in the value would be
        # re-interpreted by the container shell.
        args = options.extra_configure
        if xinfo:
            # A target's own --enable-mpitests (opensuse156 names its
            # mpicc) would win over --disable-mpitests above.
            args = [a for a in args if not a.startswith("--enable-mpitests")]
        cfg += " " + " ".join(shlex.quote(a) for a in args)
    return cfg


def _configure_flags_changed(cfg_stamp: Path, cfg_hash: str) -> bool:
    """Whether the tree's last configure ran with other flags."""
    if not cfg_stamp.exists():
        print("  No configure-flags stamp yet, reconfiguring to record one")
        return True
    if cfg_stamp.read_text().strip() != cfg_hash:
        print("  Configure flags changed, reconfiguring")
        return True
    return False


def _sysroot_lock(sysroot: str) -> str:
    """Shell that takes the sysroot's lock, up to the `exec 9>&-` each
    fill ends with."""
    # The sysroot is a kept directory (cross_sysroot_dir), shared by
    # every cross build in this container: one fills it at a time.
    return f"mkdir -p {sysroot} && exec 9>{sysroot}/.ltvm-lock && flock 9 && "


def _keep_links_inside(sysroot: str) -> str:
    return (
        # An absolute lib*.so link (EL10's libkeyutils.so) resolves
        # to the container's own host-arch library, which the cross
        # linker skips as incompatible.
        # A kept sysroot has had its links re-pointed already.
        f"for l in {sysroot}/usr/lib64/lib*.so; do "
        f't=$(readlink "$l") || continue; case "$t" in '
        f"{sysroot}/*) ;; "
        f'/*) ln -sf "{sysroot}$t" "$l" ;; esac; '
        f"done && "
    )


def _rpm_sysroot_tail(xinfo: CrossInfo, sysroot: str) -> str:
    """What Lustre needs of an rpm_sysroot besides its packages: the
    exports for configure, and the WhamCloud e2fsprogs."""
    return (
        # CC flags:
        #   --sysroot tells the linker / runtime probes where libc lives
        #   -isystem  tells the preprocessor where to find <stdio.h>
        #             etc.  Without this the EPEL gcc-x86_64-linux-gnu
        #             ships an empty default include search list, so
        #             even with --sysroot it never reaches glibc's
        #             limits.h (which is what defines PATH_MAX via
        #             linux/limits.h).
        #
        # PKG_CONFIG_LIBDIR covers both /usr/lib64/pkgconfig (RHEL
        # convention, where dnf-installed -devel packages drop their
        # .pc files) AND /usr/lib/pkgconfig (where source-built
        # autotools packages like the WhamCloud e2fsprogs default,
        # since their configure picks --libdir=${prefix}/lib).
        f'export CROSS_CC_FLAGS="--sysroot={sysroot} '
        f'-isystem {sysroot}/usr/include" '
        f'CROSS_PKG_CONFIG_LIBDIR="{sysroot}/usr/lib64/pkgconfig:'
        f"{sysroot}/usr/lib/pkgconfig:"
        f'{sysroot}/usr/share/pkgconfig" '
        f'CROSS_PKG_CONFIG_SYSROOT_DIR="{sysroot}" '
        # configure finds Kerberos under /usr and checks the library
        # path pkg-config gives against it, which here is the
        # sysroot's.
        # The distro's config.site picks lib64 for a native build but
        # skips a cross one.
        f'CROSS_LIBDIR=/usr/lib64 CROSS_CONFIGURE="--with-krb5={sysroot}/usr" && '
        # Lustre's userspace links against the WhamCloud-patched
        # ext2fs / libcom_err, which has no RHEL package -- the build
        # container builds it natively from source at container-build
        # time.  For cross-arch we have to repeat that build into the
        # cross sysroot so configure's `pkg-config ext2fs >= 1.47.3-wc2`
        # check finds the .pc file under {sysroot}/usr/lib64/pkgconfig.
        # Skip in a finished sysroot (incremental Lustre rebuilds); an
        # ext2fs.pc an interrupted fill left must not pass for one.
        # e2fsprogs's autotools default puts .pc under lib/pkgconfig
        # (not lib64) regardless of host arch.
        f"if [ ! -f {sysroot}/{SYSROOT_READY} ]; then "
        f"echo '--- Cross-building e2fsprogs into {sysroot}...' && "
        f"rm -f {sysroot}/usr/lib/pkgconfig/ext2fs.pc && "
        f"TARGET_ARCH={xinfo.target_arch} DESTDIR={sysroot} "
        f"SYSROOT={sysroot} bash /ltvm-common/build-e2fsprogs.sh "
        f"2>&1 | tail -5; "
        f"fi; "
        f"[ -f {sysroot}/usr/lib/pkgconfig/ext2fs.pc ] && "
        f"touch {sysroot}/{SYSROOT_READY}; "
        f"exec 9>&-; "
    )


class RpmPackages(NamedTuple):
    """The packages of an rpm_sysroot besides the C library, as dnf and as
    zypper name them."""

    dnf: str
    zypper: str


_LUSTRE_PACKAGES = RpmPackages(
    dnf="libmount-devel libyaml-devel "
    "libnl3-devel libaio-devel libselinux-devel zlib-devel "
    "json-c-devel keyutils-libs-devel libuuid-devel krb5-devel "
    "openssl-devel",
    zypper="libmount-devel libyaml-devel "
    "libnl3-devel libaio-devel libselinux-devel zlib-devel "
    "libjson-c-devel keyutils-devel libuuid-devel krb5-devel "
    "libopenssl-devel",
)


def rpm_sysroot(
    xinfo: CrossInfo, sysroot: str, packages: RpmPackages, then: str
) -> str:
    """Shell that installs the cross compiler and fills *sysroot*, which
    may be a kept one (cross_sysroot_dir), with *packages*, and then runs
    *then*.  That touches SYSROOT_READY in the sysroot when nothing more
    goes into it, and lets its lock go (`exec 9>&-`).  It is an `if` left
    open, for a container with another package manager."""
    return (
        "if command -v dnf &>/dev/null; then "
        + _dnf_sysroot(xinfo, sysroot, packages.dnf)
        + then
        + "elif command -v zypper &>/dev/null; then "
        + _zypper_sysroot(xinfo, sysroot, packages.zypper)
        + then
    )


def _dnf_sysroot(xinfo: CrossInfo, sysroot: str, packages: str) -> str:
    """RHEL branch: cross-gcc + binutils have no sysroot of their own.  We
    install x86_64 (or aarch64) glibc + dev libs into /sysroot-<arch>
    via `dnf --forcearch --installroot`, then point CC at it via
    --sysroot.
    """
    return (
        f"{{ command -v {xinfo.triple}-gcc >/dev/null || "
        f"dnf -y install gcc-{xinfo.triple} binutils-{xinfo.triple} "
        f"2>&1 | tail -3; }} && "
        + _sysroot_lock(sysroot)
        + f"if [ ! -f {sysroot}/{SYSROOT_READY} ]; then "
        f"RELEASE=$(rpm --eval %rhel) && "
        f"dnf --forcearch={xinfo.target_arch} --releasever=$RELEASE "
        f"--installroot={sysroot} -y "
        f"--setopt=tsflags=nodocs --setopt=install_weak_deps=False "
        f"install "
        f"glibc-devel kernel-headers libgcc {packages} "
        f"2>&1 | tail -5; fi && " + _keep_links_inside(sysroot)
    )


def _zypper_sysroot(xinfo: CrossInfo, sysroot: str, packages: str) -> str:
    """SUSE branch: as RHEL's, with zypper filling the sysroot."""
    return (
        f"zypper -n install --no-recommends cross-{xinfo.target_arch}-gcc7 "
        f"cross-{xinfo.target_arch}-binutils 2>&1 | tail -3 && "
        # zypper takes the arch from its config; ZYPP_CONF swaps it
        # for these calls only.  Leap's non-x86 trees are under
        # ports/.
        f"printf '[main]\\narch = {xinfo.target_arch}\\n' "
        f"> /tmp/zypp-{xinfo.target_arch}.conf && "
        f'VER=$(. /etc/os-release && echo "$VERSION_ID") && '
        f'Z="zypper --root {sysroot} -n --gpg-auto-import-keys" && '
        + _sysroot_lock(sysroot)
        + f"if [ ! -f {sysroot}/{SYSROOT_READY} ]; then "
        f"export ZYPP_CONF=/tmp/zypp-{xinfo.target_arch}.conf && "
        # An interrupted fill leaves its repos, and addrepo refuses them.
        f"rm -rf {sysroot}/etc/zypp/repos.d && "
        f"$Z addrepo -f http://download.opensuse.org/"
        + (
            ""
            if xinfo.target_arch == "x86_64"
            else f"ports/{xinfo.target_arch}/"
        )
        + f"distribution/leap/$VER/repo/oss/ oss >/dev/null && "
        f"$Z addrepo -f http://download.opensuse.org/update/leap/$VER/sle/ "
        f"sle-update >/dev/null && "
        f"$Z install --no-recommends "
        f"glibc-devel linux-glibc-devel {packages} "
        f"gcc7 2>&1 | tail -3 && "
        f"unset ZYPP_CONF; fi && "
        # Leap's cross gcc carries no libgcc or crt files for its
        # target; take them from the sysroot's own gcc7.
        f"G=/usr/lib64/gcc/{xinfo.target_arch}-suse-linux/7 && "
        f"for f in {sysroot}$G/crt*.o {sysroot}$G/libgcc*; do "
        f'ln -sf "$f" "$G/"; done && ' + _keep_links_inside(sysroot)
    )


def _apt_cross_setup(xinfo: CrossInfo, sysroot: str, host_machine: str) -> str:
    """Debian branch: install cross gcc AND set up multiarch for cross-arch
    -dev packages.  Debian's mirror carries every arch, so adding the
    arch is enough.  Ubuntu's does not: pin the native arch in the
    DEB822 .sources files and add one for the target arch pointing at
    ports.ubuntu.com for non-amd64 archs, or archive.ubuntu.com for
    amd64, on the container's own release (multiarch needs both
    arches' copies of a library at one version).  Multiarch -dev
    packages install under /usr/lib/<multiarch-triple>, so no separate
    sysroot is needed.
    """
    from .cross_compile import host_deb_arch

    return (
        f"apt-get update -qq && "
        f"apt-get install -y gcc-{xinfo.apt_triple} 2>&1 | tail -3 && "
        f"dpkg --add-architecture {xinfo.deb_arch} && "
        f'DISTRO=$(. /etc/os-release && echo "$ID") && '
        f'CODENAME=$(. /etc/os-release && echo "$VERSION_CODENAME") && '
        f'if [ "$DISTRO" = ubuntu ]; then '
        r"grep -rl '^Types:' /etc/apt/sources.list.d/*.sources 2>/dev/null "
        r"| xargs -I{} sed -i '/^Architectures:/d; /^Types:/a Architectures: "
        + host_deb_arch(host_machine)
        + r"' {} && "
        f'printf "Types: deb\\nURIs: %s\\nSuites: %s %s-updates %s-security'
        f'\\nComponents: main universe\\nArchitectures: %s\\n" '
        f'{xinfo.apt_sources_url} "$CODENAME" "$CODENAME" "$CODENAME" '
        f"{xinfo.deb_arch} "
        f"> /etc/apt/sources.list.d/{xinfo.deb_arch}-sources.sources; "
        f"fi && "
        f"apt-get update -qq 2>&1 | tail -3 && "
        f"apt-get install -y "
        f"libmount-dev:{xinfo.deb_arch} libyaml-dev:{xinfo.deb_arch} "
        f"libselinux1-dev:{xinfo.deb_arch} zlib1g-dev:{xinfo.deb_arch} "
        f"libnl-3-dev:{xinfo.deb_arch} libnl-genl-3-dev:{xinfo.deb_arch} "
        f"libaio-dev:{xinfo.deb_arch} libkeyutils-dev:{xinfo.deb_arch} "
        f"2>&1 | tail -5 && " + _sysroot_lock(sysroot) +
        # The WhamCloud e2fsprogs again, as for RHEL.  Debian's
        # cross gcc needs no --sysroot, so the .pc files are pointed
        # at {sysroot} instead of setting PKG_CONFIG_SYSROOT_DIR,
        # which would also move the multiarch ones.  Lustre links a
        # bare -lext2fs, so CC carries the -L that RHEL's --sysroot
        # gives it, and the lib*.so links, which e2fsprogs makes
        # absolute, must point inside {sysroot} rather than at the
        # host's own libraries.
        f"if [ ! -f {sysroot}/{SYSROOT_READY} ]; then "
        f"echo '--- Cross-building e2fsprogs into {sysroot}...' && "
        # One an interrupted fill left must not pass for this build's.
        f"rm -f {sysroot}/usr/lib/pkgconfig/ext2fs.pc && "
        f"TARGET_ARCH={xinfo.target_arch} DESTDIR={sysroot} "
        f"bash /ltvm-common/build-e2fsprogs.sh 2>&1 | tail -5 && "
        f"[ -f {sysroot}/usr/lib/pkgconfig/ext2fs.pc ] && "
        f"sed -i -E 's#^(prefix|exec_prefix|libdir|includedir)=/usr#"
        f"\\1={sysroot}/usr#' {sysroot}/usr/lib/pkgconfig/*.pc && "
        f"for l in {sysroot}/usr/lib/lib*.so; do "
        f't=$(readlink "$l") || continue; case "$t" in '
        f"{sysroot}/*) ;; "
        f'/*) ln -sf "{sysroot}$t" "$l" ;; esac; '
        f"done && touch {sysroot}/{SYSROOT_READY}; "
        f"fi; exec 9>&-; "
        f'export CROSS_CC_FLAGS="-L{sysroot}/usr/lib" '
        f'CROSS_PKG_CONFIG_LIBDIR="{sysroot}/usr/lib/pkgconfig:'
        f'/usr/lib/{xinfo.multiarch_triple}/pkgconfig" '
        f'CROSS_PKG_CONFIG_SYSROOT_DIR="" '
        f'CROSS_LIBDIR=/usr/lib CROSS_CONFIGURE=""; '
    )


def _cross_steps(cross: _CrossBuild) -> list[str]:
    """The script's steps that make a cross build possible: install the
    cross-compiler and cross-arch dev libraries, and give the kernel
    tree host programs this container can run."""
    # The shell branches export three vars used downstream by configure:
    #   CROSS_CC_FLAGS       -- extra args appended to CC (e.g. --sysroot=...)
    #   CROSS_PKG_CONFIG_LIBDIR    -- pkg-config search path for cross libs
    #   CROSS_PKG_CONFIG_SYSROOT_DIR -- pkg-config sysroot prefix (empty on Debian)
    xinfo = cross.info
    sysroot = f"/sysroot-{xinfo.target_arch}"
    steps = [
        (
            f"echo '--- Installing {xinfo.triple} cross-compiler "
            f"and dev libs...'"
        ),
        rpm_sysroot(
            xinfo,
            sysroot,
            _LUSTRE_PACKAGES,
            _rpm_sysroot_tail(xinfo, sysroot),
        )
        + "elif command -v apt-get &>/dev/null; then "
        + _apt_cross_setup(xinfo, sysroot, cross.host_machine)
        + "fi",
    ]
    if cross.host_tools_dir:
        steps.append(
            cross_host_tools_script("/kernel", cross.host_tools_dir, xinfo)
        )
    return steps


def _cleanup_steps(force: bool, need_reconf: bool) -> list[str]:
    """The script's steps that clear what an earlier build left, for a
    build that configures."""
    steps: list[str] = []
    if force:
        steps.append(
            "if [ -f Makefile ]; then make distclean 2>/dev/null || true; fi"
        )

    if need_reconf or force:
        # Remove stale .ko files from any previous build before
        # reconfiguring.  distclean only cleans dirs the current
        # Makefile knows about, so server .ko files survive a
        # client-only reconfigure (and vice versa).  .module-common.o
        # holds the vermagic, and make keeps one newer than the next
        # kernel's headers.
        #
        # Excluding .ltvm-staging is load-bearing: staging lives INSIDE
        # the Lustre tree, one directory per (target, arch, kernel), and
        # an unqualified sweep from the tree root deletes the staged
        # modules of every OTHER kernel and target too.  They are not
        # rebuilt -- the next build writes only its own staging dir --
        # so the damage surfaces much later as a deploy or publish that
        # finds a staging tree with directories and no .ko in it.
        #
        # -not -path rather than -prune: -delete turns on -depth, which
        # makes -prune a no-op.
        steps.append(
            "find . \\( -name '*.ko' -o -name '.module-common.o'"
            " -o -name '..module-common.o.cmd' \\)"
            " -not -path './.ltvm-staging/*' -delete 2>/dev/null || true"
        )
        # Remove configure residue that poisons re-runs: conftest dirs/files
        # and the parallel kconftest/lpb directories.  confdefs.h joins
        # them because autoconf deletes it from configure's own exit trap
        # -- one still on disk is the corpse of a configure that was
        # killed outright, and it is not in Lustre's .gitignore.
        steps.append(
            "rm -rf conftest conftest.c conftest.dir _lpb"
            " kconftest.dir conftest.err confdefs.h 2>/dev/null || true"
        )
        # Remove stale config/compile lock dirs (*.d directories).
        # When a previous configure was killed mid-compile, it leaves
        # behind empty .d lock dirs that the next configure spins forever
        # trying to acquire (the mkdir-based lock loop has no timeout).
        # Use rmdir so legitimate non-empty .d dirs (e.g. kbuild dependency
        # tracking) are preserved -- only empty leftovers get cleaned.
        steps.append(
            "find . -maxdepth 3 -name '*.d' -type d"
            " -not -path '*/.git/*' -exec rmdir {} + 2>/dev/null || true"
        )
    return steps


def _configure_step(
    cfg: str, cache_key: str | None, need_reconf: bool, stale_configure: bool
) -> str:
    """Run autogen.sh + configure only when needed.

    autogen.sh regenerates aclocal.m4/libtool stubs with the container's
    toolchain.  We must re-run it when:
      1. _needs_reconfigure() says so (kernel/path/configure-flags
         changed, --force)
      2. The container's libtool version changed since last autogen run
         (stamp file: .ltvm-container-libtool)

    The libtool check happens inside the container so we can compare the
    exact version the container has.

    Shell block: run autogen+configure when force-requested OR when the
    container's libtool version differs from the last autogen stamp.
    """
    force_reconf_flag = "1" if need_reconf else "0"
    # Whichever reason autogen.sh runs for, a configure generated for
    # another version must go, or it keeps the old one.
    drop_configure = (
        "  rm -rf autom4te.cache configure\n" if stale_configure else ""
    )
    return f"""\
FORCE_RECONF={force_reconf_flag}
LTVER=$(libtool --version 2>/dev/null | head -1)
STAMPED=$(cat .ltvm-container-libtool 2>/dev/null || echo '')
if [ "$FORCE_RECONF" = "1" ] || [ "$LTVER" != "$STAMPED" ]; then
  [ "$LTVER" != "$STAMPED" ] && echo "  libtool changed, re-running autogen+configure"
{drop_configure}  bash autogen.sh
{configure_cache_block(cfg, cache_key)}
  echo "$LTVER" > .ltvm-container-libtool
else
  echo "  autogen/configure up to date, skipping"
fi"""


def _make_command(
    xinfo: CrossInfo | None, args: str, program: str = "make"
) -> str:
    """`make`, or a *program* that takes make's arguments, with *args*,
    its libtool noise dropped."""
    make_cross = ""
    if xinfo:
        make_cross = f" ARCH={xinfo.kbuild_arch} CROSS_COMPILE={xinfo.triple}-"
    # LIBTOOLFLAGS=--silent quietens *some* libtool output (the per-file
    # compile banners).  It does NOT silence the "has not been installed
    # in <prefix>" warnings that fire when libtool relinks intra-tree
    # .la deps at install time -- those dominate the log (~76 lines of
    # ~3000 in a clean build).  Route stderr through an awk filter via
    # process substitution to drop that one phrase; real errors say
    # "libtool: error:" or have different prefixes and pass through.
    #
    # Process substitution (not `| awk`) so make's exit code reaches
    # the outer `set -e` directly -- pipefail interacts badly with the
    # `libtool --version | head -1` check above, which SIGPIPEs libtool
    # by design.
    #
    # The filter ignores SIGINT because an interrupted make writes there
    # before each target it deletes, and a SIGPIPE would stop it.
    libtool_silent = " LIBTOOLFLAGS=--silent"
    noise_filter = (
        " 2> >(trap '' INT; "
        "awk '!/libtool: warning: .* has not been installed/' >&2)"
    )
    return f"{program}{make_cross} {args}{libtool_silent}{noise_filter}"


def _compile_steps(
    xinfo: CrossInfo | None, compiled_token: str | None
) -> list[str]:
    """The script's steps that compile the tree.  With *compiled_token*
    they end by leaving it in COMPILED_MARKER, for a build that stops
    there."""
    steps = [
        # With the genksyms cache mounted (genksyms_cache_mounts), kbuild's
        # CPP goes through genksyms-cpp.sh, which skips the -D__GENKSYMS__
        # preprocessing of a file whose dependencies it has seen.
        (
            "GKCPP=; [ -f /ltvm-genksyms.real ] && "
            "GKCPP=CPP=/ltvm-common/genksyms-cpp.sh"
        ),
    ]
    if compiled_token:
        steps.append(f"rm -f {COMPILED_MARKER}")
    if xinfo:
        # The tools have libdir compiled in (PLUGIN_DIR), and libtool will
        # not install a library linked for another one.
        steps.append("""\
if grep -rhs --include='*.la' "^libdir='/" lnet/utils lustre/utils |
   grep -qvx "libdir='$CROSS_LIBDIR'"; then
  echo "  library directory changed, rebuilding the tools"
  make -C lnet/utils clean >/dev/null
  make -C lustre/utils clean >/dev/null
fi""")
    steps.append(_make_command(xinfo, '-j"$JOBS" $GKCPP'))
    if compiled_token:
        steps.append(f"echo {compiled_token} > {COMPILED_MARKER}")
    return steps


def _install_steps(
    xinfo: CrossInfo | None, kver: str, *, kfabric: bool, update: bool
) -> list[str]:
    """Install into /staging (bind-mounted from
    <lustre_tree>/.ltvm-staging/<target>[/<arch>]/) so build artifacts
    stay outside the autotools tree but still inside the user's lustre
    tree -- which means they're naturally per-user on a multi-user
    host with no extra namespacing.

    With *update* the staging holds this build's last install, and only
    the modules made since are copied, if nothing else changed.
    """
    from . import lnd_deps

    run = f"/bin/bash {INSTALL_MOUNT}"
    steps = [_make_command(xinfo, '-j"$JOBS"', f"{run} all")]
    if kfabric:
        # kkfilnd needs kfabric.ko to load; ship it where its own
        # `make install` puts it (INSTALL_MOD_DIR=kfabric).
        steps.append(
            f"install -D -m 644 {lnd_deps.KFI_MOUNT}/kfabric.ko "
            f"/staging/lib/modules/{kver}/extra/kfabric/kfabric.ko"
        )
    if update:
        steps = [f"if ! {run} changed; then", *steps, "fi"]
    return steps


def _build_script(
    *,
    cfg: str,
    cache_key: str | None,
    claim: str,
    force: bool,
    need_reconf: bool,
    stale_configure: bool,
    cross: _CrossBuild | None,
    compiled_token: str | None,
    kver: str,
    kfabric: bool,
    update: bool,
) -> str:
    """The shell script the build container runs.

    A build with a *compiled_token* stops after make, and mounts no
    /staging.
    """
    xinfo = cross.info if cross else None
    return "\n".join(
        [
            "set -e",
            "cd /lustre",
            # An unwritable marker must not become the build's exit status.
            f"trap '{{ : > {UNFINISHED_MARKER}; }} 2>/dev/null || :' EXIT",
            *(_cross_steps(cross) if cross else []),
            *_cleanup_steps(force, need_reconf),
            # Claim the tree for this build, in the container and before make,
            # so the stamp only ever appears on the far side of the cleanup it
            # vouches for.  Writing it on the host success path instead would
            # mean every failed build distcleans the next one -- exactly the
            # edit-compile-fix loop where a full rebuild hurts most.
            f"printf '%s\\n' {shlex.quote(claim)} > {CLAIM_STAMP}",
            _configure_step(cfg, cache_key, need_reconf, stale_configure),
            *_compile_steps(xinfo, compiled_token),
            *(
                []
                if compiled_token
                else _install_steps(xinfo, kver, kfabric=kfabric, update=update)
            ),
        ]
    )


def _sudo_user() -> str | None:
    """The user who ran ltvm through sudo, or None without sudo."""
    user = os.environ.get("SUDO_USER")
    return user if user and os.getuid() == 0 else None


def _make_staging(
    host_staging: Path, lustre_tree: Path, sudo_user: str | None
) -> None:
    """Ensure the staging directory exists on the host before mounting."""
    host_staging.mkdir(parents=True, exist_ok=True)
    # When invoked via sudo, chown the staging dir to the real user so
    # the user can read their own modules and `rm -rf` their tree
    # without sudo.  The container side runs as root inside the
    # container and writes to the bind mount, but the host-side dir
    # we just created is owned by whoever ran ltvm.
    if sudo_user:
        try:
            import pwd

            pw = pwd.getpwnam(sudo_user)
            os.chown(host_staging, pw.pw_uid, pw.pw_gid)
            # Also chown all parent dirs we may have just created up to
            # (but not including) the lustre tree root.
            tree_root = lustre_tree.resolve()
            cur = host_staging.parent
            while cur != tree_root and cur != cur.parent:
                try:
                    st = cur.stat()
                    if st.st_uid == 0:
                        os.chown(cur, pw.pw_uid, pw.pw_gid)
                except OSError:
                    break
                cur = cur.parent
        except (KeyError, OSError):
            # SUDO_USER not in passwd or chown failed -- leave the dir
            # root-owned; the user can fix it manually if needed.  Don't
            # block the build over chown.
            pass


def _make_ccache_dir(lustre_tree: Path, container_tag: str) -> Path:
    """Use a persistent ccache directory so incremental container
    builds benefit from cached compilations across runs.  Used to
    be a podman named volume; switched to a host bind-mount because
    rootless podman on macOS (podman machine 5.x) creates volumes
    with a uid mapping that leaves /ccache itself unreadable to
    container-root.  Sharing the same naming convention as the
    kernel-build ccache so a target's runs accumulate in one tree.
    """
    ccache_dir = (
        lustre_tree.parent
        / ".ltvm-ccache"
        / container_tag.removeprefix("ltvm-build-")
    )
    ccache_dir.mkdir(parents=True, exist_ok=True)
    return ccache_dir


def _input_mounts(
    build_tree: Path,
    kernel_src: str,
    options: _LustreOptions,
    vmlinux: Path | None,
    host_tools_dir: Path | None,
) -> list[str]:
    """``-v`` options for the read-only inputs only some builds have."""
    from . import lnd_deps

    mounts: list[str] = []
    if options.zfs_src is not None:
        # Read-only: configure reads headers and Module.symvers out of
        # it and must not write into a shared artifact that other Lustre
        # trees also build against.
        mounts += ["-v", f"{options.zfs_src}:/zfs:ro"]
    if vmlinux is not None:
        mounts += ["-v", f"{vmlinux}:/vmlinux:ro"]
    mounts += genksyms_cache_mounts(build_tree, kernel_src, host_tools_dir)
    if "kfi" in options.lnd_dirs:
        mounts += ["-v", f"{options.lnd_dirs['kfi']}:{lnd_deps.KFI_MOUNT}:ro"]
    if "efa" in options.lnd_dirs:
        mounts += ["-v", f"{options.lnd_dirs['efa']}:{lnd_deps.EFA_MOUNT}:ro"]
    return mounts


def _podman_argv(
    lustre_tree: Path,
    container_tag: str,
    script: str,
    *,
    timeout: int,
    kernel_src: str,
    ccache_src: str,
    ccache_is_volume: bool,
    host_staging: Path | None,
    cross: _CrossBuild | None,
    input_mounts: list[str],
    small: bool,
) -> list[str]:
    """The ``podman run`` that runs *script* on *lustre_tree*.

    Everything after the image tag is the container's own command line,
    so every option comes before it.
    """
    # Cross-builds need access to common build helpers (build-e2fsprogs.sh
    # is run in the cross sysroot to produce x86_64/aarch64 ext2fs.pc that
    # Lustre's configure can find).  Bind read-only since we never write.
    from .target_config import TARGETS_DIR

    host_tools_dir = cross.host_tools_dir if cross else None
    return [
        "podman",
        "run",
        "--rm",
        "--security-opt",
        "label=disable",
        "--label",
        f"{TREE_LABEL}={lustre_tree}",
        *build_timeout.podman_args(timeout),
        "-v",
        f"{lustre_tree}:/lustre",
        "-v",
        f"{kernel_src}:/kernel:{'O' if host_tools_dir else 'ro'}",
        *(
            ["-v", f"{host_tools_dir.parent}:/hosttools"]
            if host_tools_dir
            else []
        ),
        *(
            ["-v", f"{cross.sysroot_dir}:/sysroot-{cross.info.target_arch}"]
            if cross and cross.sysroot_dir
            else []
        ),
        *(
            [
                "-v",
                f"{host_staging}:/staging",
                "-v",
                f"{INSTALL_SCRIPT}:{INSTALL_MOUNT}:ro",
            ]
            if host_staging
            else []
        ),
        "-v",
        f"{ccache_src}:/ccache",
        *(
            # The volume is ltvm's to bound (build_volumes.CCACHE_MAXSIZE);
            # a host ccache dir keeps whatever the image or user set.
            ["-e", f"CCACHE_MAXSIZE={build_volumes.CCACHE_MAXSIZE}"]
            if ccache_is_volume
            else []
        ),
        # An edited file misses, and depend mode then spares it the
        # preprocessor run that looks for the same code under another
        # path or version, which a tree's first build needs.
        *(["-e", "CCACHE_DEPEND=1"] if small else []),
        "-v",
        f"{TARGETS_DIR / 'common'}:/ltvm-common:ro",
        *input_mounts,
        container_tag,
        "-c",
        script,
    ]


def _output_finished(
    lustre_tree: Path,
    host_staging: Path | None,
    compiled_token: str,
    attempt_start: float,
) -> bool:
    """Whether the attempt begun at *attempt_start* got its output on
    disk, whatever podman's exit status says."""
    if host_staging is None:
        try:
            done = (lustre_tree / COMPILED_MARKER).read_text().strip()
        except OSError:
            done = ""
        return done == compiled_token
    # installed by this attempt, not left from an earlier build
    marker = host_staging / INSTALLED_MARKER
    if marker.is_file() and marker.stat().st_mtime >= attempt_start:
        return True
    modules = host_staging / "lib" / "modules"
    return modules.is_dir() and any(
        ko.stat().st_mtime >= attempt_start for ko in modules.rglob("*.ko")
    )


def _failure_reason(
    lustre_tree: Path,
    returncode: int,
    timeout: int,
    attempt_start: float,
    build_slot: build_budget.Slot,
) -> str:
    """Why the container failed, or "" when its own output says it."""
    why = build_timeout.explain(timeout, time.time() - attempt_start)
    if not why and not _show_configure_log(lustre_tree, attempt_start):
        if returncode == 255:
            why = (
                "255 is podman's own status, not the build's: podman "
                "failed or the container was stopped from outside "
                "(see podman's messages above)"
            )
    if returncode == build_budget.OOM_EXIT:
        why = build_slot.out_of_memory()
    return why


def _run_build(
    cmd: list[str],
    lustre_tree: Path,
    host_staging: Path | None,
    *,
    compiled_token: str,
    jobs: int | None,
    timeout: int,
    sources_read: int,
    small: bool,
) -> None:
    """Run the build container in a host build slot; RuntimeError when
    the build failed.

    Run podman as whoever ltvm itself runs as: do NOT drop privileges
    to SUDO_USER here.

    Earlier versions did `sudo -u $SUDO_USER podman run ...` so the
    files left in the bind-mounted source tree were owned by the real
    user.  That worked in the single-user model where each user had
    their own rootless podman storage holding the build container,
    but it breaks the multi-user model: when ltvm is invoked via
    sudo the build container lives in root's podman storage (placed
    there by `sudo ltvm fetch`).  Dropping to admin would point
    podman at admin's empty storage, the container would not be
    found, and podman would attempt a short-name pull from a remote
    registry and die with "short-name resolution enforced but cannot
    prompt".

    The trade-off is that autotools writes (Makefile, config.status,
    .deps/, *.ko in the source tree under ldiskfs/, lnet/, lustre/)
    land owned by root on the host because the container's root maps
    to host root in rootful podman.  We chown the whole tree back to
    SUDO_USER after the build so the user can git pull, edit, and
    rerun the build without sudo if they want.
    """

    def run_container(argv: list[str]) -> subprocess.CompletedProcess[Any]:
        # Here because the slot runs a killed build again by itself.
        _discard_unfinished(lustre_tree)
        _mark_unfinished(lustre_tree, sources_read)
        return run_podman_with_cleanup(argv)

    with (
        _edits_outdate_output(lustre_tree, sources_read),
        build_budget.slot(
            "lustre", what=str(lustre_tree), want=jobs, small=small
        ) as build_slot,
    ):
        print(f"--- Building in container (j{build_slot.jobs})...", flush=True)
        build_start = time.time()
        skew_retried = False
        while True:
            attempt_start = time.time()
            r = build_slot.run(cmd, run_container)
            if r.returncode == 0:
                break
            has_output = _output_finished(
                lustre_tree, host_staging, compiled_token, attempt_start
            )
            if getattr(r, "cleanup_eof", False) and has_output:
                print(
                    f"--- WARNING: Lustre build finished but podman cleanup "
                    f"exited {r.returncode} with an EOF (macOS podman-machine "
                    f"socket drop).  Artifacts are on disk; treating as success."
                )
                break
            if not skew_retried and _hit_clock_skew(lustre_tree, build_start):
                skew_retried = True
                print(
                    "--- configure hit clock skew (newly created file is "
                    "older than distributed files) -- the host clock likely "
                    "stepped backwards mid-run; retrying once"
                )
                continue
            why = _failure_reason(
                lustre_tree, r.returncode, timeout, attempt_start, build_slot
            )
            raise RuntimeError(
                f"Container build failed (rc={r.returncode})"
                + (f": {why}" if why else "")
            )


def _give_tree_to(sudo_user: str, lustre_tree: Path) -> None:
    """Chown the lustre tree back to the real user after the build.

    The container's root mapped to host root in the bind mount, so
    autotools left a trail of root-owned files (Makefile,
    config.status, .deps/, intermediate .o/.ko, etc.) inside the
    tree.  Without this fix the user can't `git pull`, can't edit,
    and can't even `rm -rf` their own checkout.  Best-effort: if
    SUDO_USER isn't set or chown fails for any reason, we leave the
    tree as-is rather than failing the build.
    """
    try:
        import pwd

        pw = pwd.getpwnam(sudo_user)
        subprocess.run(
            [
                "chown",
                "-R",
                f"{pw.pw_uid}:{pw.pw_gid}",
                str(lustre_tree),
            ],
            check=False,
        )
    except (KeyError, OSError):
        pass


def _write_stamp(stamp: Path, value: str | None) -> None:
    """Record *value* in *stamp*, or remove it when there is none."""
    if value:
        stamp.write_text(value + "\n")
    else:
        stamp.unlink(missing_ok=True)


def _stamp_tree(
    lustre_tree: Path,
    build_tree: Path,
    suffix: str,
    kver: str,
    kernel_used: _KernelUsed,
    *,
    enable_server: bool,
    cfg_hash: str,
    host_staging: Path | None,
) -> None:
    """Record per-(target, arch) stamps on the host filesystem so a
    subsequent build for the OTHER arch sees them as missing and
    forces a fresh autogen+configure pass.

    Raises RuntimeError, with nothing left that vouches for the build,
    when the kernel was rebuilt under it.
    """
    (lustre_tree / f".ltvm-kernel-{suffix}").write_text(kver + "\n")
    stamp_kconfig = lustre_tree / f".ltvm-kconfig-{suffix}"
    stamp_symvers = lustre_tree / f".ltvm-symvers-{suffix}"
    stamp_vmlinux = lustre_tree / f".ltvm-vmlinux-{suffix}"
    if _kernel_rebuilt(kernel_used, build_tree):
        stamp_kconfig.unlink(missing_ok=True)
        stamp_symvers.unlink(missing_ok=True)
        stamp_vmlinux.unlink(missing_ok=True)
        if host_staging is not None:
            # it was installed over: nothing may ship or take it as fresh
            (host_staging / ".ltvm-staging-meta.json").unlink(missing_ok=True)
            (host_staging / ".ltvm-staging-stamp").unlink(missing_ok=True)
            shutil.rmtree(host_staging / "lib" / "modules", ignore_errors=True)
        raise RuntimeError(
            f"The kernel at {build_tree} was rebuilt during this build; "
            f"build again"
        )
    _write_stamp(stamp_kconfig, kernel_used.kconfig_hash)
    _write_stamp(stamp_symvers, kernel_used.symvers_hash)
    _write_stamp(stamp_vmlinux, kernel_used.vmlinux_id)
    (lustre_tree / f".ltvm-server-{suffix}").write_text(
        str(enable_server) + "\n"
    )
    (lustre_tree / f".ltvm-configure-{suffix}").write_text(cfg_hash + "\n")


def _finish_compile_only(
    lustre_tree: Path, version: LustreVersion, cfg: str
) -> int:
    """Report a build that stopped after make; how many modules it made."""
    for line in check_configured(lustre_tree, version):
        print(line)
    n_ko = len(built_modules(lustre_tree))
    if not n_ko and configure_builds_modules(cfg):
        raise RuntimeError(
            "Lustre compile check failed: make succeeded but built "
            "no kernel modules"
        )
    print(f"--- Compile complete: {n_ko} kernel modules, nothing installed")
    return n_ko


def _stamp_staging(
    host_staging: Path, lustre_tree: Path, kver: str, sources_read: int
) -> str | None:
    """Drop a build stamp at the staging root.  cmd_deploy uses it as
    the reference mtime for the source-tree freshness check, so an
    in-place rewrite of an existing .ko file under
    lib/modules/.../extra/ (which doesn't update the staging dir's
    own mtime) still gets a fresh "newer than this" comparison.

    A source saved while the build ran may have missed its compile, so
    the stamp must then be older than it.  Returns that source, if any.
    """
    stamp = host_staging / ".ltvm-staging-stamp"
    stamp.write_text(kver + "\n")
    if edited := _source_edited_since(lustre_tree, sources_read):
        print(
            f"  {edited} was saved during the build; the next deploy rebuilds"
        )
        os.utime(stamp, ns=(sources_read, sources_read))
        # its output was dated back: the next build installs everything
        (host_staging / INSTALLED_MARKER).unlink(missing_ok=True)
    return edited


def _staging_meta(
    *,
    kver: str,
    resolved_kernel: str,
    target: str,
    arch: str,
    kernel_used: _KernelUsed,
    lustre_hash: str,
    setup_source: dict[str, str] | None,
    options: _LustreOptions,
    version: LustreVersion,
    cfg_hash: str,
    dkms_built: dict[str, object] | None,
) -> dict[str, object]:
    """Per-kernel meta so build-image --with-lustre can invalidate its
    cache when a rebuilt Lustre lands new modules.  Two separate
    signals, because they answer different questions:
      module_symvers_sha256 -- the *kernel's* ABI.  Changes when the
        kernel is rebuilt (e.g. an edited kernel patch).
      lustre_modules_sha256 -- the *Lustre* modules just staged.
        Changes when Lustre source is rebuilt against an unchanged
        kernel, which the symvers hash cannot see.
    """
    from . import lnd_deps

    symvers_hash = kernel_used.symvers_hash
    zfs_src, zfs_version = options.zfs_src, options.zfs_version
    lnds = options.lnds
    return {
        "kernel_version": kver,
        "kernel_name": resolved_kernel,
        "target": target,
        "arch": arch,
        "module_symvers_sha256": symvers_hash,
        # The kernel config configure probed, and the vmlinux the
        # modules' BTF is split against.
        "kernel_config_sha256": kernel_used.kconfig_hash or "",
        "kernel_vmlinux_id": kernel_used.vmlinux_id,
        "lustre_modules_sha256": lustre_hash,
        "setup_source": setup_source,
        "setup_configure": options.extra_configure or [],
        "setup_version": version.version,
        # What this staging was configured with.  cmd_deploy's
        # fast path compares these before deciding it can skip the
        # build; without them its only input was source-file
        # mtimes, so a rebuilt kernel or changed configure flags
        # silently shipped the previous build's modules.
        "configure_sha256": cfg_hash,
        "enable_server": options.enable_server,
        # Which ZFS this Lustre was built against, or None.
        # deploy-lustre reads it to decide whether to ship the
        # matching ZFS artifact alongside these modules -- osd_zfs.ko
        # and mount_osd_zfs.so are useless in a VM without it.
        "zfs_version": zfs_version,
        # The ZFS artifact it was linked against: the shared one or,
        # for a user who cannot write that, their own copy.
        "zfs_dir": str(Path(zfs_src).parent) if zfs_src else None,
        # The hardware LNDs built (--lnds), and their pinned deps.
        **({"lnds": lnd_deps.identity(lnds)} if lnds else {}),
        # The packages the modules came from (--dkms).
        **({"dkms": dkms_built} if dkms_built else {}),
    }


def _staging_is_last_install(
    host_staging: Path,
    kver: str,
    kernel_used: _KernelUsed,
    cfg_hash: str,
) -> bool:
    """Whether *host_staging* holds what this same build of the tree last
    installed, so that only what make has rebuilt since is missing.  Never
    for a tree that lustre-install-inner.sh does not know (2.17.0 and
    before), which leaves no marker; LTVM_INSTALL_CHANGED=0 turns it off."""
    if (
        os.environ.get("LTVM_INSTALL_CHANGED", "1") == "0"
        or not (host_staging / INSTALLED_MARKER).is_file()
    ):
        return False
    meta = read_staging_meta(host_staging) or {}
    return (
        (host_staging / ".ltvm-staging-stamp").is_file()
        and not meta.get("dkms")
        and meta.get("kernel_version") == kver
        and meta.get("module_symvers_sha256") == kernel_used.symvers_hash
        and meta.get("kernel_config_sha256") == (kernel_used.kconfig_hash or "")
        and meta.get("kernel_vmlinux_id") == kernel_used.vmlinux_id
        and meta.get("configure_sha256") == cfg_hash
    )


def _record_sources(host_staging: Path, lustre_tree: Path) -> None:
    """Record which source each verbatim-installed file came from, so
    deploy can catch a script edited after this install (see
    staging_sources).  Where the record of an earlier install is still
    there, only modules were installed, and the other files are brought
    up to date here."""
    from .staging_sources import (
        describe,
        read_manifest,
        refresh,
        write_manifest,
    )

    if read_manifest(host_staging) is not None:
        try:
            refreshed = refresh(host_staging, lustre_tree)
        except OSError as e:
            raise RuntimeError(
                f"Cannot bring {host_staging} up to date with the tree: {e}"
            ) from e
        if refreshed:
            print(describe(refreshed))
        return
    try:
        write_manifest(host_staging, lustre_tree)
    except OSError as e:
        print(f"--- WARNING: could not record staged sources: {e}")


def _build_in_container(
    lustre_tree: Path,
    build_tree: Path,
    container_tag: str,
    kver: str,
    enable_server: bool,
    extra_configure: list[str] | None,
    jobs: int | None,
    force: bool,
    arch: str = "x86_64",
    target: str = DEFAULT_TARGET,
    kernel: str | None = None,
    variant: str = "base",
    zfs_src: Path | None = None,
    zfs_version: str | None = None,
    lnd_dirs: dict[str, Path] | None = None,
    compile_only: bool = False,
    dkms: bool = False,
) -> BuildResult:
    """Build Lustre inside the build container.

    Mount layout:
      /lustre  -- Lustre source (read-write, build here)
      /kernel  -- kernel build-tree (read-only)
      /zfs     -- built ZFS source tree (read-only, only with --zfs)
      /kfi     -- built kfabric tree (read-only, only with --lnds kfi)
      /efa     -- efa_verbs.h (read-only, only with --lnds efa)
    """
    from . import lnd_deps

    options = _LustreOptions(
        enable_server, extra_configure, zfs_src, zfs_version, lnd_dirs or {}
    )
    suffix = _stamp_suffix(target, arch)
    _remove_orphan_build(lustre_tree)
    print(f"  Container: {container_tag}")
    print(f"  Lustre:    {lustre_tree}")
    print(f"  Kernel:    {build_tree}")
    print(f"  Version:   {kver}")
    version = _pin_and_report_version(lustre_tree)
    kernel_used = _read_kernel(build_tree)
    _relink_for_vmlinux(lustre_tree, suffix, kernel_used.vmlinux_id)

    # Check for cross-target kernel mismatch BEFORE asking
    # _needs_reconfigure.  _needs_reconfigure only inspects THIS
    # target's stamp: if it matches the current kernel, it says "skip
    # reconfigure" -- but config.h in the (shared) Lustre source tree
    # may have been written by a different target's build against a
    # different kernel, so its autoconf-driven HAVE_* macros are wrong
    # for us.  The claim stamp says who wrote that state last, which is
    # exactly the question, so use it as the cross-target safety net.
    if not force and _tree_claim_changed(
        lustre_tree, build_tree, target=target, arch=arch, variant=variant
    ):
        print("  Tree last built for another target/kernel, distcleaning")
        force = True

    need_reconf = _needs_reconfigure(
        lustre_tree,
        build_tree,
        force,
        target=target,
        enable_server=enable_server,
        arch=arch,
    )
    _invalidate_stale_ldiskfs(lustre_tree)

    cross = _plan_cross_build(build_tree, container_tag, target, arch)
    # Build the configure command line before the script's cleanup steps:
    # the flag-change check can flip need_reconf, and the cleanup keyed
    # on it must see the final value (a flag-only reconfigure needs the
    # same stale-.ko / conftest / lock-dir cleanup as any other).
    o2ib = o2ib_configure_flag(build_tree, extra_configure, target, arch)
    cfg = _configure_line(o2ib, options, cross.info if cross else None)
    cfg_hash = configure_stamp_hash(
        cfg, zfs_version, lnd_deps.identity(options.lnds)
    )
    cfg_stamp = lustre_tree / f".ltvm-configure-{suffix}"
    if not need_reconf:
        need_reconf = _configure_flags_changed(cfg_stamp, cfg_hash)
    if not need_reconf and not force:
        # configure is skipped, so it will not bring the version along
        need_reconf = refresh_configured_version(lustre_tree, version)
    # After the refresh, which touches sources itself.
    from .setup_source import identify

    setup_source = identify(lustre_tree)
    sources_read = time.time_ns()
    if need_reconf:
        # Drop the stamp before any run that will reconfigure: if the
        # build dies between configure and the success-path stamp
        # write, a stale stamp would otherwise vouch for a
        # config.status generated with DIFFERENT flags (change flags
        # -> build fails after configure -> revert flags -> stamp
        # matches again while config.status still carries the failed
        # run's flags).
        cfg_stamp.unlink(missing_ok=True)

    stale_configure = configure_is_stale(lustre_tree, version)
    # Cross builds install their sysroot in the run, and a ZFS build's
    # probes read a tree the key does not cover: both configure for real.
    cache_key = (
        None
        if cross or zfs_src is not None
        else configure_cache_key_base(
            cfg_hash=cfg_hash,
            build_tree=build_tree,
            container_tag=container_tag,
            target=target,
            arch=arch,
        )
    )
    # arch + kernel are both folded into the path so cross-arch and
    # cross-kernel builds for the same target don't clobber each
    # other's .ko files OR the userland portion (usr/sbin, etc.) that
    # has no per-kver discriminator inside the DESTDIR layout.
    # Always resolve to the full kernel directory name (e.g.
    # "5.14-rhel9.5" -> "5.14-rhel9.5-5.14.0-503.40.1.el9_5") so the
    # staging path matches what other commands (build-image, deploy)
    # compute via TargetConfig.resolve_kernel(kernel).
    resolved_kernel, staging_dir = _resolve_staging(
        lustre_tree, target, arch, kernel, kver, variant
    )
    # None for a compile-only build, which mounts and writes no staging.
    host_staging = None if compile_only else staging_dir
    update = (
        host_staging is not None
        and not (force or need_reconf or dkms)
        and _staging_is_last_install(host_staging, kver, kernel_used, cfg_hash)
    )
    small = update and _little_to_compile(lustre_tree, staging_dir)
    # This build's own token: a marker an earlier build left, or one
    # dated ahead by a clock that moved, is not this build's success.
    compiled_token = secrets.token_hex(8)
    script = _build_script(
        cfg=cfg,
        cache_key=cache_key,
        claim=_tree_claim(target, arch, variant, kver),
        force=force,
        need_reconf=need_reconf,
        stale_configure=stale_configure,
        cross=cross,
        compiled_token=compiled_token if compile_only else None,
        kver=kver,
        kfabric="kfi" in options.lnds,
        update=update,
    )
    sudo_user = _sudo_user()
    if host_staging is not None:
        _make_staging(host_staging, lustre_tree, sudo_user)

    ccache_dir = _make_ccache_dir(lustre_tree, container_tag)
    # Without a limit a hung autoconf or mkdir lock loop blocks the
    # whole `ltvm build lustre` forever instead of failing cleanly; the
    # limit must still clear a first full build on a busy host.
    timeout = build_timeout.seconds(build_timeout.LUSTRE)
    # On macOS the kernel build-tree and ccache come from podman volumes
    # on the machine's own disk instead of virtiofs; elsewhere these are
    # the bind mounts unchanged.  See build_volumes.
    kernel_src = build_volumes.kernel_tree_mount(build_tree, container_tag)
    ccache_src = build_volumes.ccache_mount(container_tag, ccache_dir)
    cmd = _podman_argv(
        lustre_tree,
        container_tag,
        script,
        timeout=timeout,
        kernel_src=kernel_src,
        ccache_src=ccache_src,
        ccache_is_volume=ccache_src != str(ccache_dir),
        host_staging=host_staging,
        cross=cross,
        input_mounts=_input_mounts(
            build_tree,
            kernel_src,
            options,
            kernel_used.vmlinux,
            cross.host_tools_dir if cross else None,
        ),
        small=small,
    )
    _run_build(
        cmd,
        lustre_tree,
        host_staging,
        compiled_token=compiled_token,
        jobs=jobs,
        timeout=timeout,
        sources_read=sources_read,
        small=small,
    )
    if sudo_user:
        _give_tree_to(sudo_user, lustre_tree)

    dkms_built: dict[str, object] | None = None
    if host_staging is not None:
        _verify_install(host_staging, cfg)
        if dkms:
            from . import dkms_build

            dkms_built = dkms_build.build(
                lustre_tree,
                build_tree,
                host_staging,
                container_tag=container_tag,
                kver=kver,
                enable_server=enable_server,
                zfs_src=zfs_src,
                jobs=jobs,
                version=version.version,
            )

    _stamp_tree(
        lustre_tree,
        build_tree,
        suffix,
        kver,
        kernel_used,
        enable_server=enable_server,
        cfg_hash=cfg_hash,
        host_staging=host_staging,
    )
    if host_staging is None:
        ko_count = _finish_compile_only(lustre_tree, version, cfg)
    else:
        edited = _stamp_staging(host_staging, lustre_tree, kver, sources_read)
        meta = _staging_meta(
            kver=kver,
            resolved_kernel=resolved_kernel,
            target=target,
            arch=arch,
            kernel_used=kernel_used,
            lustre_hash=_hash_staged_modules(host_staging),
            setup_source=None if edited else setup_source,
            options=options,
            version=version,
            cfg_hash=cfg_hash,
            dkms_built=dkms_built,
        )
        (host_staging / ".ltvm-staging-meta.json").write_text(
            json.dumps(meta, indent=2) + "\n"
        )
        _record_sources(host_staging, lustre_tree)
        for line in check_configured(lustre_tree, version):
            print(line)
        ko_count = len(list(host_staging.rglob("*.ko")))
        print(f"--- Build complete: {ko_count} kernel modules")

    return {
        "lustre_tree": str(lustre_tree),
        "kernel_tree": str(build_tree),
        "kernel_version": kver,
        "ko_count": ko_count,
        "container": container_tag,
        "staging": str(host_staging) if host_staging else None,
    }
