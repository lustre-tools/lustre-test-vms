"""Kernel build system for ltvm.

Downloads a kernel SRPM, applies Lustre patches and microvm config,
and builds inside a podman container.  Outputs vmlinux, vmlinuz,
a full build tree (for Lustre module builds), and meta.json.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from . import build_budget, kernel_store, podman_store
from .artifact_lock import uses_artifacts
from .cross_compile import host_podman_platform
from .lustre_build import elf_build_id
from .lustre_tree import kp_configs, kp_patches, kp_series, kp_targets
from .paths import load_meta_safe
from .podman_gc import Superseded
from .podman_run import (
    mapped_group,
    reclaim_ownership,
    run_podman_with_cleanup,
)
from .target_config import TARGETS_DIR, is_prebuilt_kernel


def archive_outgoing_vmlinux(kernel_out: Path) -> str | None:
    """Preserve the vmlinux a rebuild is about to overwrite.

    Kernel artifact directories are keyed on kernel VERSION, which is
    the identity releases and `ltvm fetch` refer to, so a rebuild of
    the same version lands in the same directory and replaces
    vmlinux in place.  Any VM still running the previous build then
    has a kernel whose debug binary no longer exists, and its vmcores
    cannot be resolved: drgn matches on the GNU build ID, which
    changes on every rebuild even when the version string does not.

    Keep the outgoing one as vmlinux-<build id> so those dumps stay
    analysable.

    Returns the archived build ID, or None if there was nothing to
    keep.
    """
    current = kernel_out / "vmlinux"
    if not current.exists():
        return None
    build_id = elf_build_id(current)
    if not build_id:
        return None

    archived = kernel_out / f"vmlinux-{build_id}"
    if archived.exists():
        # already kept from an earlier rebuild of this same build
        current.unlink()
    else:
        current.rename(archived)
        log.info("kept previous vmlinux as %s", archived.name)
    return build_id


def _prune_archived_vmlinux(kernel_out: Path, keep: int) -> None:
    # prune oldest archives beyond `keep`
    olds = sorted(
        kernel_out.glob("vmlinux-*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for stale in olds[keep:]:
        try:
            stale.unlink()
            log.info("pruned old vmlinux %s", stale.name)
        except OSError:
            pass


@contextmanager
def keeping_outgoing_vmlinux(kernel_out: Path, keep: int = 1) -> Iterator[None]:
    """Around a build that writes ``kernel_out/vmlinux``.

    On success the outgoing vmlinux is kept beside the new one, unless
    they are the same, and only the newest `keep` archives stay so this
    cannot grow without bound (a vmlinux is a few hundred MB).  On
    failure it is vmlinux again, and no archive is pruned.
    """
    build_id = archive_outgoing_vmlinux(kernel_out)
    try:
        yield
    except BaseException:
        if build_id:
            try:
                os.replace(
                    kernel_out / f"vmlinux-{build_id}", kernel_out / "vmlinux"
                )
            except OSError as exc:
                log.warning("could not put vmlinux back: %s", exc)
        raise
    if build_id and elf_build_id(kernel_out / "vmlinux") == build_id:
        (kernel_out / f"vmlinux-{build_id}").unlink(missing_ok=True)
    _prune_archived_vmlinux(kernel_out, keep)


if TYPE_CHECKING:
    from .target_config import TargetConfig

log = logging.getLogger(__name__)


def _kernel_build_jobs() -> int | None:
    """An explicit make -j for a kernel build, or None for the host
    build budget's share (build_budget).

    LTVM_KERNEL_JOBS overrides everything when set.  Otherwise on
    macOS we cap at 4: podman machine defaults to 2 GB RAM and 4
    vCPUs, and a kernel C compile peaks around 250 MB per job, so 8
    parallel gcc invocations OOM-kill the build with exit 137.
    """
    env = os.environ.get("LTVM_KERNEL_JOBS")
    if env:
        try:
            n = int(env)
            if n > 0:
                return n
        except ValueError:
            pass
    import sys as _sys

    from .paths import usable_cpus

    if _sys.platform == "darwin":
        return min(usable_cpus(), 4)
    return None


INNER_SCRIPT = Path(__file__).parent / "kernel-build-inner.sh"
INNER_SCRIPT_DEB = Path(__file__).parent / "kernel-build-inner-deb.sh"
INNER_SCRIPT_UPSTREAM = Path(__file__).parent / "kernel-build-inner-upstream.sh"
INNER_SCRIPT_SUSE = Path(__file__).parent / "kernel-build-inner-suse.sh"


def _kernel_outputs_complete(kernel_out: Path) -> bool:
    """Return True when a kernel build's expected outputs are on disk.

    Checked: vmlinux, vmlinuz, build-tree/.config, and at least one
    .ko under modules/.
    """
    if not (kernel_out / "vmlinux").exists():
        return False
    if not (kernel_out / "vmlinuz").exists():
        return False
    if not (kernel_out / "build-tree" / ".config").exists():
        return False
    modules_dir = kernel_out / "modules"
    return (
        modules_dir.is_dir()
        and next(modules_dir.rglob("*.ko"), None) is not None
    )


def _run_kernel_podman(
    container_cmd: list[str],
    kernel_out: Path,
    *,
    jobs: int | None = None,
    what: str = "",
) -> None:
    """Run a kernel-build podman container in a host build slot
    (build_budget), tolerating cleanup EOF.

    When podman exits non-zero after the inner build succeeded (macOS
    podman-machine socket drops during container removal), we treat
    the build as a success if the expected kernel outputs are on disk.
    Genuine failures still propagate as ``CalledProcessError``.
    """
    # In a setgid tree shared with another group, rsync -a's chown of
    # what it creates fails unless /output has the user's own group.
    with (
        build_budget.slot(
            "kernel", what=what or kernel_out.name, want=jobs
        ) as slot,
        mapped_group(kernel_out),
    ):
        try:
            r = slot.run(container_cmd, run_podman_with_cleanup)
        finally:
            # tar and rsync -a keep a source tarball's owners, which
            # land in build-tree/ as the user's subuids.
            reclaim_ownership(kernel_out)
    if r.returncode == 0:
        return
    if getattr(r, "cleanup_eof", False) and _kernel_outputs_complete(
        kernel_out
    ):
        log.warning(
            "Kernel build finished but podman cleanup exited %d with an "
            "EOF (macOS podman-machine socket drop).  Artifacts are on "
            "disk; treating as success.",
            r.returncode,
        )
        return
    if r.returncode == build_budget.OOM_EXIT:
        log.error("Kernel build failed: %s", slot.out_of_memory())
    raise subprocess.CalledProcessError(r.returncode, container_cmd)


# ------------------------------------------------------------------
# Lustre target file parsing
# ------------------------------------------------------------------


def parse_lustre_target(
    lustre_tree: str | Path, lustre_target: str
) -> dict[str, str]:
    """Parse a Lustre .target file for SRPM version info.

    Returns dict with keys: lnxmaj, lnxrel, srpm, series.

    Thin wrapper around :func:`lustre_compat.parse_target_in` --
    that module owns the authoritative parser; this function
    preserves the dict shape the rest of kernel_build.py expects.
    Historically this function always constructed the SRPM name
    as ``kernel-<lnxmaj>-<lnxrel>.src.rpm`` regardless of what the
    .target file said, so we preserve that behavior here.
    """
    from .lustre_compat import parse_target_in

    # parse_target_in raises FileNotFoundError / ValueError itself.
    # It prefers .target.in (the tracked file) and falls back to the
    # generated .target; lustre_inputs_hash matches that order.
    targets_dir = kp_targets(lustre_tree)
    plain = targets_dir / f"{lustre_target}.target"
    dotin = targets_dir / f"{lustre_target}.target.in"
    if not plain.exists() and not dotin.exists():
        raise FileNotFoundError(
            f"Lustre target file not found: {targets_dir}/"
            f"{lustre_target}.target[.in]"
        )

    ti = parse_target_in(Path(lustre_tree), lustre_target)
    return {
        "lnxmaj": ti.lnxmaj,
        "lnxrel": ti.lnxrel,
        "srpm": f"kernel-{ti.lnxmaj}-{ti.lnxrel}.src.rpm",
        "series": ti.SERIES,
    }


def _resolve_available_srpm(
    target_info: dict[str, str],
    srpm_url: str,
    lustre_target: str,
) -> dict[str, str]:
    """Auto-fall-back to the latest published kernel SRPM if the
    declared one is missing.

    Lustre's per-target ``.target.in`` files often pin the exact
    kernel build RHEL/Lustre tested against, but Rocky publishes new
    ``.elN_M`` point releases on its own cadence and removes older
    ones from ``/pub`` once a newer one ships.  The result is
    ``ltvm build kernel rocky9`` failing with a 404 on a clean
    workstation: Lustre's target.in says
    ``kernel-5.14.0-611.42.1.el9_7.src.rpm`` but Rocky only carries
    ``kernel-5.14.0-611.47.1.el9_7.src.rpm`` today.

    For server kernels the LNet/Lustre patches are series-stable
    across point releases (we re-apply them with a small fuzz inside
    the build), so substituting Rocky's latest ``.elN_M`` SRPM is
    almost always correct.  Probe the parent index, and if the
    declared SRPM is missing but a sibling matches the same
    ``.elN_M`` suffix, swap in the latest one and let the user know.

    Cheap to do unconditionally: one HTTP HEAD on the declared URL,
    plus one GET on the parent index when that 404s.  No network
    egress at all when the declared SRPM is present.
    """
    declared_srpm = target_info["srpm"]
    declared_url = f"{srpm_url}/{declared_srpm}"
    is_404 = _url_returns_404(declared_url)
    if is_404 is False:
        # Reachable (200) or non-404 status: trust the declared SRPM.
        return target_info
    if is_404 is None:
        # Network error / offline: leave it; download_srpm's normal
        # error handling will print a useful message if we really
        # can't reach Rocky.
        return target_info
    # Declared URL is 404.  Try the vault fallback before giving up
    # on the original.
    for url in _srpm_fallback_urls(srpm_url, declared_srpm):
        if _url_returns_404(url) is False:
            return target_info
    # Probe for a sibling SRPM with the same .elN_M suffix.
    latest = _probe_latest_rocky_srpm(srpm_url, declared_srpm)
    if not latest:
        # Try the vault parent too -- same series might live there.
        for url in _srpm_fallback_urls(srpm_url, declared_srpm):
            parent = url.rsplit("/", 1)[0]
            latest = _probe_latest_rocky_srpm(parent, declared_srpm)
            if latest:
                break
    if not latest or latest == declared_srpm:
        return target_info
    # Convert "kernel-<lnxmaj>-<lnxrel>.src.rpm" -> override format
    # "<lnxmaj>-<lnxrel>".
    m = re.match(r"^kernel-([\d.]+)-(.*)\.src\.rpm$", latest)
    if not m:
        return target_info
    new_version = f"{m.group(1)}-{m.group(2)}"
    log.warning(
        "Lustre target.in pins kernel SRPM %s but Rocky has only "
        "published %s.  Falling back to the latest published SRPM; "
        "Lustre patches will be re-applied with fuzz.  Pin a "
        "specific srpm_version in targets.yaml if you need strict "
        "matching.",
        declared_srpm,
        latest,
    )
    return apply_srpm_override(target_info, new_version, lustre_target)


def apply_srpm_override(
    target_info: dict[str, str],
    srpm_version: str | None,
    lustre_target: str,
) -> dict[str, str]:
    """Apply a per-kernel srpm_version override to parsed .target info.

    ``srpm_version`` format: ``"<lnxmaj>-<lnxrel>"`` (e.g. ``"6.12.0-55.41.1.el10_0"``).
    Returns a new dict with lnxmaj/lnxrel/srpm replaced.  When
    ``srpm_version`` is None/empty, returns ``target_info`` unchanged.
    """
    if not srpm_version:
        return target_info
    if "-" not in srpm_version:
        raise ValueError(
            f"kernel {lustre_target!r}: srpm_version override "
            f"{srpm_version!r} must be '<lnxmaj>-<lnxrel>'"
        )
    new_lnxmaj, new_lnxrel = srpm_version.split("-", 1)
    declared = f"{target_info['lnxmaj']}-{target_info['lnxrel']}"
    log.info(
        "Kernel SRPM override: using %s instead of %s",
        srpm_version,
        declared,
    )
    result = dict(target_info)
    result["lnxmaj"] = new_lnxmaj
    result["lnxrel"] = new_lnxrel
    result["srpm"] = f"kernel-{new_lnxmaj}-{new_lnxrel}.src.rpm"
    return result


def _shell_var(text: str, name: str) -> str | None:
    """Extract a simple VAR=value or VAR="value" assignment.

    Handles literal values and simple ${var} expansions by
    substituting previously parsed variables from the same file.
    """
    # Match the value (allow $ for shell expansions)
    m = re.search(rf'^{name}=["\']?([^"\'\n]+?)["\']?\s*$', text, re.MULTILINE)
    if not m:
        return None
    val = m.group(1).strip()
    # If value contains ${...}, substitute from other vars in the file
    if "${" in val:

        def _sub(match: re.Match[str]) -> str:
            ref = match.group(1)
            resolved = _shell_var(text, ref)
            return resolved if resolved is not None else match.group(0)

        val = re.sub(r"\$\{(\w+)\}", _sub, val)
    return val


# ------------------------------------------------------------------
# Lustre patch/config resolution
# ------------------------------------------------------------------


class LustreFiles(TypedDict):
    config: Path | None
    series_file: Path
    patches: list[Path]


def resolve_lustre_files(
    lustre_tree: str | Path,
    lustre_target: str,
    target_info: dict[str, str],
    arch: str = "x86_64",
) -> LustreFiles:
    """Locate kernel config, series file, and patch files.

    Returns dict with keys: config, series_file, patches (list).
    """
    # Kernel config -- arch-specific name (Lustre uses x86_64 / aarch64).
    config_glob = (
        f"kernel-{target_info['lnxmaj']}-{lustre_target}-{arch}.config"
    )
    _config = kp_configs(lustre_tree) / config_glob
    # No Lustre-provided config -- will extract from SRPM at build time
    config_path: Path | None = _config if _config.exists() else None

    # Series file.  A declared-but-absent series must fail loud: with
    # patches=[] the build runs to completion and produces an
    # *unpatched* kernel that ltvm then records as a good Lustre server
    # kernel (no ldiskfs patches, and with no matching kernel_configs/
    # entry it also falls back to the stock SRPM config).  This is
    # reachable -- several .target.in files still name series files
    # Lustre has since deleted, and _suggestion happily points users at
    # them.
    series_name = target_info["series"]
    series_file = kp_series(lustre_tree) / series_name
    if not series_name or not series_file.is_file():
        raise FileNotFoundError(
            f"Lustre target {lustre_target!r} declares series "
            f"{series_name or '<empty>'!r}, but {series_file} does not "
            f"exist.  Building would silently produce an unpatched "
            f"kernel; pick a target whose series file this tree still "
            f"ships."
        )
    patches = []
    if series_file.exists():
        for line in series_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            patch_path = kp_patches(lustre_tree) / line
            if not patch_path.exists():
                raise FileNotFoundError(f"Patch not found: {patch_path}")
            patches.append(patch_path)

    return {
        "config": config_path,
        "series_file": series_file,
        "patches": patches,
    }


def lustre_inputs_hash(
    lustre_tree: str | Path,
    lustre_target: str,
    lustre_files: LustreFiles,
) -> bytes:
    """Hash the Lustre-side inputs that affect a kernel build.

    target_config.input_hash() doesn't have access to the Lustre tree,
    so it can't fold these in itself.  Instead, callers compute this
    digest and pass it through ``input_hash(extra=...)`` /
    ``is_stale(extra_hash=...)`` / ``write_meta(extra_hash=...)``.

    Inputs hashed:
      - the .target file (lnxmaj/lnxrel/series/SRPM URL)
      - the series file
      - every patch in the series, in series order
      - the Lustre kernel config (when one exists for this target/arch)

    Editing any of these in place must invalidate the cached vmlinux,
    or `is_stale` returns False and the rebuild the user is iterating
    on gets silently skipped -- exactly the workflow this tool exists
    for.
    """
    h = hashlib.sha256()

    targets_dir = kp_targets(lustre_tree)
    # Same precedence as parse_target_in(), which is what the build
    # actually reads.  Hashing the other one is wrong in both
    # directions once a configured tree has both files: .target is
    # generated and gitignored, so editing the tracked .target.in to
    # pin a different lnxrel changes nothing the hash can see (the
    # rebuild is silently skipped), while .target embeds a
    # git-describe LUSTRE_VERSION that changes on every unrelated
    # Lustre commit (forcing a full kernel rebuild that changes
    # nothing).
    for name in (f"{lustre_target}.target.in", f"{lustre_target}.target"):
        tf = targets_dir / name
        if tf.exists():
            h.update(tf.read_bytes())
            break

    series_file = lustre_files["series_file"]
    if series_file.exists():
        h.update(series_file.read_bytes())

    # Patches are already in series order from resolve_lustre_files
    for patch in lustre_files["patches"]:
        if patch.is_file():
            h.update(patch.read_bytes())

    config = lustre_files["config"]
    if config is not None and config.is_file():
        h.update(config.read_bytes())

    return h.digest()


# ------------------------------------------------------------------
# SRPM download
# ------------------------------------------------------------------


def download_srpm(srpm_name: str, cache_dir: str | Path, base_url: str) -> Path:
    """Download a kernel SRPM if not already cached.

    base_url: per-target SRPM base URL from targets.yaml (srpm_url field).
    Returns Path to the downloaded file.
    """
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / srpm_name

    if cached.exists() and cached.stat().st_size > 0:
        log.info("Using cached SRPM: %s", cached)
        return cached
    if cached.exists():
        # Zero-length: a download interrupted by a full disk or a
        # killed process.  Reused forever, it failed opaquely inside
        # the container at `rpm2cpio | cpio` (whose stderr is
        # discarded) and surfaced as "No linux source tarball in
        # SRPM".  upstream_kernel.download_tarball already guards this.
        log.warning("Discarding zero-length cached SRPM: %s", cached)
        cached.unlink()

    urls = [f"{base_url}/{srpm_name}"] + _srpm_fallback_urls(
        base_url, srpm_name
    )

    # Download to a per-pid temp file in the same directory and rename on
    # success.  A previous interrupted curl could otherwise leave a
    # truncated `cached` file that the next run silently re-uses,
    # causing rpm2cpio to fail with an opaque error inside the
    # container build.  Using a unique tempfile name (not f".{srpm_name}.partial")
    # also keeps two concurrent build-kernel runs from clobbering each other's
    # download.
    import tempfile

    fd, tmp_str = tempfile.mkstemp(
        dir=str(cache_dir), prefix=f".{srpm_name}.", suffix=".partial"
    )
    os.close(fd)
    tmp = Path(tmp_str)
    try:
        last_err: Exception | None = None
        for url in urls:
            log.info("Downloading SRPM: %s", url)
            try:
                subprocess.run(
                    ["curl", "-fSL", "--progress-bar", "-o", str(tmp), url],
                    check=True,
                )
                break
            except subprocess.CalledProcessError as e:
                last_err = e
                log.info("  not found at %s", url)
        else:
            assert last_err is not None
            raise last_err
        # mkstemp gives 0600; the cache is shared between users
        os.chmod(tmp, 0o644)
        tmp.rename(cached)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise

    return cached


_ROCKY_PUB_RE = re.compile(r"^(https?://[^/]+)/pub/rocky/(\d+)/(.*)$")
_EL_MINOR_RE = re.compile(r"\.el(\d+)_(\d+)\.src\.rpm$")


def _srpm_fallback_urls(base_url: str, srpm_name: str) -> list[str]:
    """Derive vault fallback URLs for an SRPM when the primary 404s.

    Rocky only keeps the current minor at /pub/rocky/<major>/; older
    minors move to /vault/rocky/<major>.<minor>/.  We detect this from
    the SRPM's ``.elN_M.src.rpm`` suffix and the base URL's shape.
    """
    pub = _ROCKY_PUB_RE.match(base_url)
    minor = _EL_MINOR_RE.search(srpm_name)
    if not pub or not minor:
        return []
    host, major, rest = pub.group(1), pub.group(2), pub.group(3)
    if minor.group(1) != major:
        return []
    vault_base = f"{host}/vault/rocky/{major}.{minor.group(2)}/{rest}"
    urls = [f"{vault_base}/{srpm_name}"]
    # Vaults up to 8.4 predate the first-letter Packages/<x>/ layout:
    # SRPMs sit directly under Packages/.  Also try the flat variant so
    # e.g. vault/rocky/8.4/.../Packages/kernel-*.src.rpm resolves.
    parent, _, letter = rest.rpartition("/")
    if parent and len(letter) == 1:
        urls.append(
            f"{host}/vault/rocky/{major}.{minor.group(2)}/{parent}/{srpm_name}"
        )
    return urls


# ------------------------------------------------------------------
# SRPM-not-found diagnostics
# ------------------------------------------------------------------


class SrpmNotFoundError(RuntimeError):
    """Raised when every candidate SRPM URL returns 404.

    Carries enough context for a user-friendly multi-line error:
    the requested SRPM, a guess at the latest matching SRPM published
    by the repo (None if offline/unprobeable), the Lustre target
    family name, and the list of siblings we found in the tree.
    """

    def __init__(
        self,
        srpm_name: str,
        latest_available: str | None,
        lustre_target: str,
        family: str,
        siblings: list[str],
        target_name: str,
        lustre_tree: str | Path | None,
    ) -> None:
        self.srpm_name = srpm_name
        self.latest_available = latest_available
        self.lustre_target = lustre_target
        self.family = family
        self.siblings = siblings
        self.target_name = target_name
        self.lustre_tree = lustre_tree
        super().__init__(self._format())

    def _format(self) -> str:
        lines = [f"kernel SRPM {self.srpm_name} not found in Rocky repos", ""]
        if self.latest_available:
            lines += [
                "  Rocky may lag behind RHEL on kernel rebuilds. The latest",
                "  matching SRPM currently published by Rocky appears to be:",
                f"    {self.latest_available}",
            ]
        else:
            lines += [
                "  Rocky may lag behind RHEL on kernel rebuilds, or the",
                "  repo directory could not be probed (offline?).",
            ]
        suggestion = self._suggestion()
        if suggestion:
            tree = (
                str(self.lustre_tree)
                if self.lustre_tree
                else "/path/to/lustre-release"
            )
            lines += [
                "",
                "hint: Try an older Lustre target that Rocky has caught up on:",
                f"  ltvm build kernel {self.target_name} "
                f"--kernel {suggestion} --lustre-tree {tree}",
            ]
        if self.siblings:
            lines += [
                "",
                f"Available Lustre {self.family} targets:",
                "  " + "  ".join(self.siblings),
            ]
        return "\n".join(lines)

    def _suggestion(self) -> str | None:
        """Pick a sibling target to suggest in the hint line."""
        if not self.siblings:
            return None
        if self.lustre_target in self.siblings:
            i = self.siblings.index(self.lustre_target)
            if i > 0:
                return self.siblings[i - 1]
        return self.siblings[0]


def _url_returns_404(url: str, timeout: float = 5.0) -> bool | None:
    """True if HEAD returns 404, False if any other HTTP status, None on
    network/transport error (treat as 'unknown -- probably offline')."""
    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            _ = resp.status
        return False
    except urllib.error.HTTPError as e:
        return e.code == 404
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def _probe_latest_rocky_srpm(
    parent_url: str, srpm_name: str, timeout: float = 5.0
) -> str | None:
    """Scrape the parent directory's HTML index for the highest version
    of kernel-<major>-*.el<N>_<M>.src.rpm.  Returns None on any error."""
    import urllib.error
    import urllib.request

    m = re.match(r"^(kernel-[\d.]+)-.*\.(el\d+_\d+)\.src\.rpm$", srpm_name)
    if not m:
        return None
    prefix, elver = m.group(1), m.group(2)
    pattern = re.compile(
        rf'href="({re.escape(prefix)}-[^"]*?\.{re.escape(elver)}\.src\.rpm)"'
    )
    try:
        with urllib.request.urlopen(parent_url + "/", timeout=timeout) as resp:  # noqa: S310
            html = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError):
        return None
    names = sorted(set(pattern.findall(html)), key=_srpm_version_key)
    return names[-1] if names else None


def _srpm_version_key(name: str) -> tuple:
    """Sort key for kernel-<maj>-<rel>.elN_M.src.rpm: numeric tuples."""
    m = re.match(r"^kernel-([\d.]+)-([\d.]+)\.el\d+_\d+\.src\.rpm$", name)
    if not m:
        return ((), ())
    maj = tuple(int(x) for x in m.group(1).split(".") if x.isdigit())
    rel = tuple(int(x) for x in m.group(2).split(".") if x.isdigit())
    return (maj, rel)


def _list_lustre_kernel_targets(
    lustre_tree: str | Path, family: str
) -> list[str]:
    """List Lustre kernel targets matching the given family (e.g. 'rhel9').

    Returns sorted short names like '5.14-rhel9.0' ... '5.14-rhel9.7'.
    """
    targets_dir = kp_targets(lustre_tree)
    if not targets_dir.is_dir():
        return []
    found: set[str] = set()
    for p in targets_dir.iterdir():
        name = p.name
        for suffix in (".target", ".target.in"):
            if name.endswith(suffix):
                short = name[: -len(suffix)]
                # Only include entries shaped like <ver>-<family>.<minor>
                m = re.match(rf"^[\d.]+-{re.escape(family)}\.[\d.]+$", short)
                if m:
                    found.add(short)
                break
    return sorted(found, key=_lustre_target_key)


def _lustre_target_key(name: str) -> tuple:
    """Sort key that orders '5.14-rhel9.2' before '5.14-rhel9.10'."""
    m = re.match(r"^([\d.]+)-([a-z]+\d+)\.([\d.]+)$", name)
    if not m:
        return ((), (), ())
    ver = tuple(int(x) for x in m.group(1).split(".") if x.isdigit())
    minor = tuple(int(x) for x in m.group(3).split(".") if x.isdigit())
    return (ver, m.group(2), minor)


def _lustre_target_family(lustre_target: str) -> str | None:
    """Extract the family from a short target name: '5.14-rhel9.7' -> 'rhel9'."""
    m = re.match(r"^[\d.]+-([a-z]+\d+)\.[\d.]+$", lustre_target)
    return m.group(1) if m else None


def diagnose_srpm_not_found(
    srpm_name: str,
    base_url: str,
    target_name: str,
    lustre_target: str,
    lustre_tree: str | Path | None,
) -> SrpmNotFoundError | None:
    """Decide whether a download_srpm failure is really a 404 across all
    candidates, and if so build a SrpmNotFoundError with helpful context.

    Returns None when at least one candidate URL is reachable but not
    404 (something else went wrong) or when every candidate looks like
    a network/transport failure (likely offline) -- in the offline case
    we still want to produce the friendly error, so we return one with
    ``latest_available=None``.
    """
    urls = [f"{base_url}/{srpm_name}"] + _srpm_fallback_urls(
        base_url, srpm_name
    )
    statuses = [_url_returns_404(u) for u in urls]
    any_not_404 = any(s is False for s in statuses)
    if any_not_404:
        return None
    all_offline = all(s is None for s in statuses)

    latest: str | None = None
    if not all_offline:
        for url, status in zip(urls, statuses):
            if status is True:
                parent = url.rsplit("/", 1)[0]
                latest = _probe_latest_rocky_srpm(parent, srpm_name)
                if latest:
                    break

    family = _lustre_target_family(lustre_target) or ""
    siblings = (
        _list_lustre_kernel_targets(lustre_tree, family)
        if lustre_tree and family
        else []
    )
    return SrpmNotFoundError(
        srpm_name=srpm_name,
        latest_available=latest,
        lustre_target=lustre_target,
        family=family,
        siblings=siblings,
        target_name=target_name,
        lustre_tree=lustre_tree,
    )


# ------------------------------------------------------------------
# Container build
# ------------------------------------------------------------------


def _ccache_volume(target_config: TargetConfig) -> str:
    """Return the ccache mount source, arch-qualified.

    Was a named podman volume, now a host bind-mount path under the
    target's output_dir.  Rationale: rootless podman on macOS
    (podman machine 5.x) creates fresh volumes whose root dir is
    inaccessible to container-root, and there's no obvious knob to
    fix that -- mkdir /ccache/tmp fails with "Permission denied"
    immediately and every gcc invocation through the ccache wrapper
    aborts the build.  Bind-mounting an ordinary host directory side-
    steps the volume-uid-namespace dance: the host fs perms already
    match the user's uid, and rootless podman maps that to root in
    the container so writes Just Work.

    Same arch isolation as before -- a same-target/different-arch
    cross build doesn't share object files with the native build.
    """
    arch = target_config.arch
    suffix = "" if not arch or arch == "x86_64" else f"-{arch}"
    cache_dir = target_config.output_dir / f"ccache{suffix}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return str(cache_dir)


def _ensure_kernel_builder(target_config: TargetConfig) -> str:
    """Build (if needed) and name the container a kernel is built in:
    always the base variant's.  A kernel is shared by every variant (its
    directory and input hash ignore the variant), so building it in a
    variant's container under ``build all --variant`` would make the
    shared kernel depend on which variant happened to build it last."""
    from .target_config import DEFAULT_VARIANT, TargetConfig

    if target_config.variant_name == DEFAULT_VARIANT:
        return _ensure_container_image(target_config)
    return _ensure_container_image(
        TargetConfig(target_config.name, arch=target_config.arch)
    )


def _ensure_container_image(
    target_config: TargetConfig, iidfile: Path | None = None
) -> str:
    """Build the container image if needed.

    For non-base variants, first ensures the base container exists
    and then builds a variant container ``FROM`` it with the variant's
    container_overlay Dockerfile applied.  Base and variant containers
    have distinct tags (see build_container_tag) so both can coexist
    on the host.  Returns the (possibly variant-suffixed) tag.

    ``iidfile`` receives the id of the image returned, from the build
    itself (``podman build --iidfile``): the tag is shared by every
    checkout of a user, so inspecting it afterwards can name another's.
    Each build writes it, so the last one, the image returned, wins.
    """
    target_config.note_build_inputs("container")
    iid_args = ["--iidfile", str(iidfile)] if iidfile is not None else []
    from .target_config import DEFAULT_VARIANT, build_container_tag

    arch = target_config.arch
    variant = target_config.variant_name

    # Base container -- always built first, even when the caller asked
    # for a variant, since the variant Dockerfile does `FROM <base>`.
    base_tag = build_container_tag(target_config.name, arch, DEFAULT_VARIANT)
    base_dockerfile = target_config.target_dir / "container.Dockerfile"

    # Build the container as the HOST arch, not the target.  The kernel
    # build uses a cross toolchain installed in the image; running the
    # container emulated (target arch on a cross host) would be ~10x
    # slower and bypass the cross-compile path entirely, because
    # uname -m inside qemu-user reports the target and the shared
    # cross-compile-env.sh sees CROSSING=0.
    platform = host_podman_platform()

    log.info("Building container image: %s", base_tag)
    cmd = [
        "podman",
        "build",
        "--platform",
        platform,
        "-t",
        base_tag,
        *iid_args,
        "--build-arg",
        f"BASE_IMAGE={target_config.container_image}",
    ]
    if target_config.kernel_deb_source:
        cmd += [
            "--build-arg",
            f"KERNEL_DEB_SOURCE={target_config.kernel_deb_source}",
        ]
    cmd += [
        "-f",
        str(base_dockerfile),
        str(TARGETS_DIR),
    ]
    superseded = Superseded()
    superseded.note(base_tag)
    podman_store.build(subprocess.run, cmd, check=True)

    if variant == DEFAULT_VARIANT:
        superseded.drop()
        return base_tag

    v = target_config.variant(variant)
    overlay = v.container_overlay
    if overlay is None:
        # Image-only variant: it builds in the base container.
        superseded.drop()
        return base_tag
    if not overlay.exists():
        raise RuntimeError(
            f"variant {variant!r}: container_overlay is declared but "
            f"missing (checked {overlay})"
        )
    variant_tag = target_config.container_tag  # variant-suffixed

    log.info("Building variant container %s (overlay=%s)", variant_tag, overlay)
    # Build arg BASE_TAG lets the overlay Dockerfile say
    # `ARG BASE_TAG` + `FROM ${BASE_TAG}` so the parent image is wired
    # at build time instead of hardcoded.  Variant params are also
    # surfaced as --build-arg VARIANT_<KEY>=value for overlay use
    # (e.g. VARIANT_MOFED_VERSION).
    v_cmd = [
        "podman",
        "build",
        "--platform",
        platform,
        "-t",
        variant_tag,
        *iid_args,
        "--build-arg",
        f"BASE_TAG={base_tag}",
    ]
    for key, val in sorted(v.params.items()):
        v_cmd += ["--build-arg", f"VARIANT_{key.upper()}={val}"]
    # The MOFED overlay Dockerfiles build their bundle URL from
    # MOFED_ARCH, which nothing ever set -- so an aarch64 variant build
    # passed --platform linux/arm64 and then downloaded the x86_64
    # MLNX_OFED tarball.  mofed_distro is surfaced as a variant param;
    # the arch is ltvm's own, so pass it explicitly.
    v_cmd += ["--build-arg", f"MOFED_ARCH={target_config.arch}"]
    v_cmd += ["-f", str(overlay), str(TARGETS_DIR)]
    superseded.note(variant_tag)
    podman_store.build(subprocess.run, v_cmd, check=True)
    superseded.drop()

    return variant_tag


# ------------------------------------------------------------------
# Config fragment assembly
# ------------------------------------------------------------------


def _config_key(line: str) -> str | None:
    """The symbol a fragment line sets, or None for a comment or blank."""
    line = line.strip()
    if not line.startswith("CONFIG_") or "=" not in line:
        return None
    return line.split("=", 1)[0]


def _build_config_fragment(target_config: TargetConfig) -> str:
    """Assemble the merged config fragment (common + arch + target).

    These are the values the build forces.  A symbol the target whites
    out (``null`` in kernels.config) is left out of the shared files.

    Returns the fragment text.
    """
    lines: list[str] = []
    whiteouts = target_config.kernel_config_whiteouts

    # The shared fragments, from the checkout also for a local target
    targets_dir = target_config.targets_dir
    common = targets_dir / "common" / "kernel-config.fragment"
    # Arch-specific fragment (e.g. kernel-config-aarch64.fragment)
    arch_frag = (
        targets_dir / "common" / f"kernel-config-{target_config.arch}.fragment"
    )
    for frag in (common, arch_frag):
        if frag.exists():
            lines.extend(
                line
                for line in frag.read_text().splitlines()
                if _config_key(line) not in whiteouts
            )

    # Per-target overrides from kernel.conf [config]
    for key, val in target_config.kernel_config_overrides.items():
        lines.append(f"{key}={val}")

    return "\n".join(lines) + "\n"


def _build_config_overlay(target_config: TargetConfig) -> str:
    """The shared overlay this target's kernel takes, best effort.

    targets/common/kernel-config.overlay, less every symbol the forced
    fragment sets and every symbol the target whites out.
    """
    overlay = target_config.targets_dir / "common" / "kernel-config.overlay"
    if not overlay.exists():
        return ""
    drop = set(target_config.kernel_config_whiteouts)
    drop.update(
        key
        for key in map(
            _config_key, _build_config_fragment(target_config).splitlines()
        )
        if key
    )
    return "".join(
        line.strip() + "\n"
        for line in overlay.read_text().splitlines()
        if (key := _config_key(line)) and key not in drop
    )


# What Lustre's ko2iblnd needs from the kernel (rdma_cm).
_INFINIBAND_SYMBOLS = ("CONFIG_INFINIBAND", "CONFIG_INFINIBAND_ADDR_TRANS")


def infiniband_opt_out(target_config: TargetConfig) -> bool:
    """Whether this target's kernel goes without InfiniBand on purpose.

    True when the forced fragment or kernels.config turns
    CONFIG_INFINIBAND or CONFIG_INFINIBAND_ADDR_TRANS off, or
    kernels.config whites one out, leaving it to the kernel's own
    config.  Recorded in meta.json; the Lustre build configures
    --with-o2ib=no for a kernel without InfiniBand only when it is set.
    """
    if target_config.kernel_config_whiteouts & set(_INFINIBAND_SYMBOLS):
        return True
    for line in _build_config_fragment(target_config).splitlines():
        line = line.strip()
        if _config_key(line) in _INFINIBAND_SYMBOLS and line.endswith("=n"):
            return True
        if any(line == f"# {s} is not set" for s in _INFINIBAND_SYMBOLS):
            return True
    return False


def _stage_config_inputs(target_config: TargetConfig, staging: Path) -> None:
    """Write the config fragment and overlay, and the shared shell
    helpers every inner build script sources, into the staging dir."""
    (staging / "config.fragment").write_text(
        _build_config_fragment(target_config)
    )
    (staging / "config.overlay").write_text(
        _build_config_overlay(target_config)
    )
    for name in (
        "cross-compile-env.sh",
        "kernel-config-overlay.sh",
        "kernel-build-common.sh",
    ):
        shutil.copy2(TARGETS_DIR / "common" / name, staging / name)


# ------------------------------------------------------------------
# Main build entry point
# ------------------------------------------------------------------


@uses_artifacts("target_config")
def build_kernel(
    target_config: TargetConfig,
    lustre_tree: str | Path | None,
    force: bool = False,
    kernel: str | None = None,
) -> dict[str, object]:
    """Build a kernel for the given target.

    Dispatches to the kernel.org tarball path for upstream targets
    (kernel_upstream set), the deb-based path for debian-family targets
    (kernel_deb_source set), or the SRPM-based path for RHEL-family.

    Args:
        target_config: TargetConfig instance
        lustre_tree: Path to a Lustre source tree (not needed for deb targets)
        force: Build even if inputs haven't changed
        kernel: Lustre target name to build (defaults to target_config.default_kernel)

    Returns:
        dict with build metadata
    """
    if kernel:
        kdir = target_config.output_dir / "kernels" / kernel
        if is_prebuilt_kernel(kdir):
            log.info("%s is a prebuilt kernel: nothing to build", kernel)
            meta = load_meta_safe(kdir / "meta.json") or {}
            return {**meta, "kernel_dir": kernel}

    if target_config.is_upstream:
        return _build_kernel_upstream(target_config, force=force, kernel=kernel)

    if target_config.kernel_deb_source:
        return _build_kernel_deb(target_config, force=force, kernel=kernel)

    if lustre_tree is None:
        raise ValueError(
            "lustre_tree is required for SRPM and SUSE kernel builds"
        )

    if target_config.kernel_suse_source:
        return _build_kernel_suse(
            target_config, lustre_tree, force=force, kernel=kernel
        )

    return _build_kernel_srpm(
        target_config, lustre_tree, force=force, kernel=kernel
    )


def _finalize_kernel_build(
    target_config: TargetConfig,
    kernel_out: Path,
    full_name: str,
    lustre_target: str,
    patches_applied: int,
    ib_opt_out: bool,
    extra_meta: dict[str, Any],
    extra_hash: bytes = b"",
) -> dict[str, object]:
    """Shared tail of the kernel build: verify outputs, read kernel.release,
    log sizes, write meta.json.  Returns the meta dict."""
    vmlinux = kernel_out / "vmlinux"
    vmlinuz = kernel_out / "vmlinuz"
    if not vmlinux.exists():
        raise RuntimeError("Build failed: vmlinux not found in output")
    if not vmlinuz.exists():
        raise RuntimeError("Build failed: vmlinuz not found in output")

    kr_file = kernel_out / "build-tree" / "include/config/kernel.release"
    if not kr_file.exists():
        # Do not fall back to a placeholder.  meta_schema._require only
        # tests truthiness, so "unknown" sailed through
        # require_kernel_meta and became the kernel_version that names
        # every release asset: kernel-rocky9-x86_64-unknown.tar.zst and
        # a release tag to match -- a published release named for a
        # kernel version that does not exist.
        raise RuntimeError(
            f"Build failed: no kernel.release at {kr_file} -- "
            f"the kernel build did not complete"
        )
    krelease = kr_file.read_text().strip()
    if not krelease:
        raise RuntimeError(f"Build failed: {kr_file} is empty")

    kernel_build_id = elf_build_id(vmlinux) or None
    vmlinux_size = vmlinux.stat().st_size
    vmlinuz_size = vmlinuz.stat().st_size
    log.info("vmlinux: %.1f MB", vmlinux_size / 1e6)
    log.info("vmlinuz: %.1f MB", vmlinuz_size / 1e6)
    log.info("Kernel version: %s", krelease)

    # kernel-config-overlay.sh's list of overlay entries this kernel's
    # config would not take.
    missed_file = kernel_out / "config-overlay-missed"
    overlay_missed = (
        missed_file.read_text().splitlines() if missed_file.exists() else []
    )
    if overlay_missed:
        log.warning(
            "Shared config overlay entries this kernel did not take:\n  %s",
            "\n  ".join(overlay_missed),
        )

    # Schema: see ltvm_pkg.meta_schema.KernelMeta.
    # target/input_hash are written by TargetConfig.write_meta.
    meta: dict[str, Any] = {
        "kernel_version": krelease,
        "lustre_target": lustre_target,
        # The directory this build landed in.  Callers that chain off a
        # kernel build (build all -> lustre -> image) must use this
        # rather than re-resolving the short name against the kernels/
        # dir: once a second minor is present, that lookup is a guess.
        "kernel_dir": full_name,
        "patches_applied": patches_applied,
        "vmlinux_bytes": vmlinux_size,
        "vmlinuz_bytes": vmlinuz_size,
        # GNU build ID of this vmlinux.  The kernel directory is keyed
        # on the kernel VERSION, so a rebuild overwrites vmlinux in
        # place and any VM still running the previous build now has a
        # kernel whose binary is gone.  Recording the build ID lets
        # crash-collect tell whether the vmlinux on disk actually
        # matches the vmcore it is about to be paired with.
        "kernel_build_id": kernel_build_id,
        "config_overlay_missed": overlay_missed,
        "infiniband_opt_out": ib_opt_out,
        "built_at": datetime.now(timezone.utc).isoformat(),
        **extra_meta,
    }
    # Hash against the same kernel key is_stale() uses (the declared
    # short name), while the meta file itself lands in the full-name
    # output dir.  Without hash_kernel these two disagree for any
    # kernel not declared in targets.yaml.
    target_config.write_meta(
        "kernel",
        kernel=full_name,
        hash_kernel=lustre_target,
        extra_hash=extra_hash,
        **meta,
    )
    log.info("Kernel build complete")
    return meta


def _build_kernel_upstream(
    target_config: TargetConfig,
    force: bool = False,
    kernel: str | None = None,
) -> dict[str, object]:
    """Build a vanilla kernel.org kernel from a source tarball.

    ``kernel`` is a spec, not a version: "latest", "stable", "6.18" and
    "7.2.3" are all accepted (see ltvm_pkg.upstream_kernel).  Moving
    specs are resolved here, at build time, and the version they landed
    on is folded into the staleness hash -- otherwise "latest" would
    keep reusing the vmlinux it built the first time long after Linus
    had tagged something newer.
    """
    from . import upstream_kernel as uk

    spec = target_config._short_kernel_name(
        kernel or target_config.default_kernel
    )
    cfg = target_config.kernel_upstream or {}
    releases_url = str(cfg.get("releases_url", uk.RELEASES_URL))

    rel = uk.resolve(spec, uk.fetch_releases(releases_url))
    log.info("Kernel spec %r resolves to upstream %s", spec, rel.version)

    # The resolved version has to reach the staleness hash: two builds
    # of the spec "latest" are different kernels if Linus tagged in
    # between, and nothing else in the hash would say so.
    extra_hash = f"upstream:{rel.version}".encode()

    if not force and not target_config.is_stale(
        "kernel", kernel=spec, extra_hash=extra_hash
    ):
        log.info("Kernel is up to date (use force=True to rebuild)")
        return kernel_status(target_config, kernel=spec, extra_hash=extra_hash)
    build_budget.check_kernel_machine()

    # <spec>-<version>, matching the <short>-<full> convention the rest
    # of ltvm resolves against, so `latest` and `6.18` keep separate
    # directories even when they resolve to the same release.
    full_name = f"{spec}-{rel.version}"
    log.info("Kernel output directory: kernels/%s", full_name)

    cache_dir = target_config.output_dir / "cache"
    tarball = uk.download_tarball(rel, cache_dir)

    target_config.note_build_inputs(
        "kernel", kernel=spec, extra_hash=extra_hash
    )
    ib_opt_out = infiniband_opt_out(target_config)
    image_tag = _ensure_kernel_builder(target_config)

    kernel_out = target_config.output_dir / "kernels" / full_name
    kernel_out.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="ltvm-kbuild-") as staging_str:
        staging = Path(staging_str)
        _stage_config_inputs(target_config, staging)
        shutil.copy2(
            INNER_SCRIPT_UPSTREAM, staging / "kernel-build-inner-upstream.sh"
        )
        os.chmod(staging / "kernel-build-inner-upstream.sh", 0o755)

        jobs = _kernel_build_jobs()
        container_cmd = [
            "podman",
            "run",
            "--rm",
            "-v",
            f"{staging}:/input/staging:ro,Z",
            "-v",
            f"{tarball.parent}:/input/cache:ro,Z",
            "-v",
            f"{kernel_out}:/output:Z",
            "-v",
            f"{_ccache_volume(target_config)}:/ccache:Z",
            "-e",
            f"KERNEL_TARBALL={tarball.name}",
            "-e",
            f"KERNEL_VERSION={rel.version}",
            "-e",
            f"TARGET_ARCH={target_config.arch}",
            image_tag,
            "-c",
            "/input/staging/kernel-build-inner-upstream.sh",
        ]

        log.info(
            "Starting upstream kernel build in container (linux %s)...",
            rel.version,
        )
        # The inner script's cp would write through to the vmlinuz
        # inode VMs boot; it gets a new file instead (kernel_store).
        with (
            keeping_outgoing_vmlinux(kernel_out),
            kernel_store.replacing(kernel_out),
        ):
            _run_kernel_podman(
                container_cmd, kernel_out, jobs=jobs, what=full_name
            )

    return _finalize_kernel_build(
        target_config,
        kernel_out,
        full_name,
        spec,
        patches_applied=0,
        ib_opt_out=ib_opt_out,
        extra_meta={
            "upstream_version": rel.version,
            "upstream_source": rel.source,
            "upstream_spec": spec,
            "upstream_moniker": rel.moniker,
        },
        extra_hash=extra_hash,
    )


def _build_kernel_deb(
    target_config: TargetConfig,
    force: bool = False,
    kernel: str | None = None,
) -> dict[str, object]:
    """Build a kernel from a deb linux-source package.

    The build container already has the kernel source installed via apt.
    We extract it, apply the microvm config fragment, and build.
    No Lustre kernel patches or .target file needed -- this is for
    client-only targets where we build against the stock distro kernel.
    """
    # Normalise full -> short form (see _build_kernel_srpm for rationale).
    lustre_target = target_config._short_kernel_name(
        kernel or target_config.default_kernel
    )
    deb_source = target_config.kernel_deb_source
    assert deb_source is not None

    # Staleness check
    if not force and not target_config.is_stale("kernel", kernel=lustre_target):
        log.info("Kernel is up to date (use force=True to rebuild)")
        return kernel_status(target_config, kernel=kernel)
    build_budget.check_kernel_machine()

    # For deb targets, output dir is just the target name (no SRPM version)
    full_name = lustre_target
    log.info("Kernel output directory: kernels/%s", full_name)

    target_config.note_build_inputs("kernel", kernel=lustre_target)
    ib_opt_out = infiniband_opt_out(target_config)
    # Ensure container image
    image_tag = _ensure_kernel_builder(target_config)

    # Prepare output directory
    kernel_out = target_config.output_dir / "kernels" / full_name
    kernel_out.mkdir(parents=True, exist_ok=True)

    # Prepare staging area with config fragment (no patches/SRPM)
    with tempfile.TemporaryDirectory(prefix="ltvm-kbuild-") as staging_str:
        staging = Path(staging_str)

        # Empty patches dir and series (no patches for stock kernel)
        (staging / "patches").mkdir()
        (staging / "series").write_text("")

        _stage_config_inputs(target_config, staging)

        shutil.copy2(INNER_SCRIPT_DEB, staging / "kernel-build-inner-deb.sh")
        os.chmod(staging / "kernel-build-inner-deb.sh", 0o755)

        # Run build in container
        jobs = _kernel_build_jobs()
        container_cmd = [
            "podman",
            "run",
            "--rm",
            "-v",
            f"{staging}:/input/staging:ro,Z",
            "-v",
            f"{kernel_out}:/output:Z",
            "-v",
            f"{_ccache_volume(target_config)}:/ccache:Z",
            "-e",
            f"KERNEL_DEB_SOURCE={deb_source}",
            "-e",
            f"TARGET_ARCH={target_config.arch}",
            image_tag,
            "-c",
            "/input/staging/kernel-build-inner-deb.sh",
        ]

        log.info("Starting deb kernel build in container (%s)...", deb_source)
        # The inner script's cp would write through to the vmlinuz
        # inode VMs boot; it gets a new file instead (kernel_store).
        with (
            keeping_outgoing_vmlinux(kernel_out),
            kernel_store.replacing(kernel_out),
        ):
            _run_kernel_podman(
                container_cmd, kernel_out, jobs=jobs, what=full_name
            )

    abi = deb_abi(deb_source)
    if abi is not None:
        _mark_ubuntu_abi(kernel_out / "build-tree", abi)

    return _finalize_kernel_build(
        target_config,
        kernel_out,
        full_name,
        lustre_target,
        patches_applied=0,
        ib_opt_out=ib_opt_out,
        extra_meta={"deb_source": deb_source},
    )


def deb_abi(deb_source: str) -> str | None:
    """The Ubuntu ABI of a pinned kernel source package, else None.

    ``linux-source-7.0.0=7.0.0-14.14`` is upload 14 of ABI 14.  An
    unpinned package (the client targets) has none.
    """
    m = re.fullmatch(r"[^=]+=\d+(?:\.\d+)*-(\d+)\.\d+.*", deb_source)
    return m.group(1) if m else None


def _mark_ubuntu_abi(build_tree: Path, abi: str) -> None:
    """Make a pinned Ubuntu kernel's build-tree read as Ubuntu's.

    Lustre's configure takes a kernel for Ubuntu's only when
    include/generated/utsrelease.h defines UTS_UBUNTU_RELEASE_ABI,
    which Ubuntu's packaging writes and a plain kbuild from
    linux-source does not; then it picks the ldiskfs series from the
    release's ABI field (``7.0.0-14-lustre``: 14, from the target's
    CONFIG_LOCALVERSION).  Without the line the kernel reads as vanilla
    and Lustre builds a different series (ldiskfs-7.0-ml, not
    ldiskfs-7.0.0-14-ubuntu26).  External module builds do not
    regenerate the file, so adding the line here is enough.
    """
    uts = build_tree / "include" / "generated" / "utsrelease.h"
    release = (build_tree / "kernel-version").read_text().strip()
    fields = release.split("-")
    if len(fields) < 2 or fields[1] != abi:
        raise RuntimeError(
            f"kernel release {release!r} does not carry Ubuntu ABI {abi} "
            f"as its second field; set CONFIG_LOCALVERSION to "
            f'"-{abi}-<flavour>" in the target\'s kernels.config'
        )
    text = uts.read_text()
    if "UTS_UBUNTU_RELEASE_ABI" not in text:
        uts.write_text(text + f"#define UTS_UBUNTU_RELEASE_ABI {abi}\n")


def parse_suse_target(
    lustre_tree: str | Path, lustre_target: str
) -> dict[str, str]:
    """Read a SLES .target file: kernel version, SUSE release, series.

    Returns dict with keys: version ("6.4.0"), release
    ("150700.53.66") and series (the file name, or "" for none).
    SLES targets split the version as lnxmaj="6.4" lnxmin=".0", and
    most name no series: Lustre puts no patches on a SLES kernel.
    """
    targets_dir = kp_targets(lustre_tree)
    for name in (f"{lustre_target}.target.in", f"{lustre_target}.target"):
        path = targets_dir / name
        if path.exists():
            break
    else:
        raise FileNotFoundError(
            f"Lustre target file not found: {targets_dir}/"
            f"{lustre_target}.target[.in]"
        )
    text = path.read_text()
    lnxmaj = _shell_var(text, "lnxmaj")
    lnxrel = _shell_var(text, "lnxrel")
    if not lnxmaj or not lnxrel:
        raise ValueError(f"Cannot parse lnxmaj/lnxrel from {path}")
    return {
        "version": lnxmaj + (_shell_var(text, "lnxmin") or ""),
        "release": lnxrel,
        "series": _shell_var(text, "SERIES") or "",
    }


def suse_tag(version: str, release: str) -> str:
    """The tag SUSE/kernel and SUSE/kernel-source give a released kernel."""
    return f"rpm-{version}-{release}"


def _download(url: str, cached: Path) -> Path:
    """Fetch ``url`` to ``cached`` unless a non-empty copy is there.

    Through a temp file renamed on success, as download_srpm does, so
    an interrupted download never leaves a truncated file to reuse.
    """
    if cached.exists() and cached.stat().st_size > 0:
        log.info("Using cached %s", cached)
        return cached
    cached.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(
        dir=str(cached.parent), prefix=f".{cached.name}.", suffix=".partial"
    )
    os.close(fd)
    tmp = Path(tmp_str)
    log.info("Downloading %s", url)
    try:
        subprocess.run(
            ["curl", "-fSL", "--progress-bar", "-o", str(tmp), url],
            check=True,
        )
        if tmp.stat().st_size == 0:
            raise RuntimeError(f"downloaded an empty file from {url}")
        # mkstemp gives 0600; the cache is shared between users
        os.chmod(tmp, 0o644)
        tmp.rename(cached)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"could not download {url}: {exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)
    return cached


def suse_source_urls(base: str, tag: str, arch: str) -> tuple[str, str]:
    """Where a SUSE kernel's source tree and config are published.

    ``base`` is the GitHub organisation from targets.yaml.  SUSE/kernel
    is the expanded source -- the vanilla tree with series.conf already
    applied, one tag per released kernel -- and SUSE/kernel-source,
    tagged the same, holds the patches and the configs.
    """
    base = base.rstrip("/")
    suse_arch = {"x86_64": "x86_64", "aarch64": "arm64"}.get(arch)
    if suse_arch is None:
        raise ValueError(f"no SUSE kernel config for arch {arch!r}")
    return (
        f"{base}/kernel/archive/refs/tags/{tag}.tar.gz",
        f"{base}/kernel-source/raw/{tag}/config/{suse_arch}/default",
    )


def _move_usr_lib_modules(kernel_out: Path) -> None:
    """Put a modules_install tree at modules/lib/modules, where ltvm reads it.

    Kernels from 6.11 install modules under the kmod's
    ``module_directory`` when pkg-config names one, and a build
    container with a merged /usr (Leap 16: /usr/lib/modules) moves them
    to modules/usr/lib/modules.  Done here rather than in the inner
    script, whose bytes are in every SUSE kernel's input hash.  An image
    copies the tree to /lib/modules, which on such a distro is the same
    directory.
    """
    usr = kernel_out / "modules" / "usr" / "lib" / "modules"
    if not usr.is_dir():
        return
    lib = kernel_out / "modules" / "lib" / "modules"
    if lib.exists():
        shutil.rmtree(lib)
    lib.parent.mkdir(parents=True, exist_ok=True)
    usr.rename(lib)
    for d in (usr.parent, usr.parent.parent):
        try:
            d.rmdir()
        except OSError:
            break


def _build_kernel_suse(
    target_config: TargetConfig,
    lustre_tree: str | Path,
    force: bool = False,
    kernel: str | None = None,
) -> dict[str, object]:
    """Build a SLES kernel from SUSE's published source for its release.

    The tag is ``rpm-<version>-<release>``, from the lnxmaj/lnxmin and
    lnxrel the Lustre .target pins; a kernels.available entry's
    ``srpm_version: <version>-<release>`` picks another release.
    """
    lustre_tree = Path(lustre_tree)
    lustre_target = target_config._short_kernel_name(
        kernel or target_config.default_kernel
    )
    base = target_config.kernel_suse_source
    assert base is not None

    info = parse_suse_target(lustre_tree, lustre_target)
    override = target_config.kernel_overrides(lustre_target).get("srpm_version")
    if override:
        if "-" not in override:
            raise ValueError(
                f"kernel {lustre_target!r}: srpm_version override "
                f"{override!r} must be '<version>-<release>'"
            )
        info["version"], info["release"] = override.split("-", 1)
    tag = suse_tag(info["version"], info["release"])
    log.info("SUSE kernel: %s", tag)

    lustre_files: LustreFiles
    if info["series"]:
        lustre_files = resolve_lustre_files(
            lustre_tree,
            lustre_target,
            {"lnxmaj": info["version"], "series": info["series"]},
            arch=target_config.arch,
        )
    else:
        lustre_files = {
            "config": None,
            "series_file": kp_series(lustre_tree) / f"{lustre_target}.series",
            "patches": [],
        }
    lustre_patches = lustre_files["patches"]
    log.info("Lustre patches to apply: %d", len(lustre_patches))

    extra_hash = lustre_inputs_hash(lustre_tree, lustre_target, lustre_files)
    extra_hash += b"suse:" + tag.encode()

    if not force and not target_config.is_stale(
        "kernel", kernel=lustre_target, extra_hash=extra_hash
    ):
        log.info("Kernel is up to date (use force=True to rebuild)")
        return kernel_status(
            target_config, kernel=kernel, extra_hash=extra_hash
        )
    build_budget.check_kernel_machine()

    full_name = f"{lustre_target}-{info['version']}-{info['release']}"
    log.info("Kernel output directory: kernels/%s", full_name)

    cache_dir = target_config.output_dir / "cache"
    tree_url, config_url = suse_source_urls(base, tag, target_config.arch)
    tree = _download(tree_url, cache_dir / f"suse-kernel-{tag}.tar.gz")
    config = _download(
        config_url, cache_dir / f"suse-config-{tag}-{target_config.arch}"
    )

    target_config.note_build_inputs(
        "kernel", kernel=lustre_target, extra_hash=extra_hash
    )
    ib_opt_out = infiniband_opt_out(target_config)
    image_tag = _ensure_kernel_builder(target_config)

    kernel_out = target_config.output_dir / "kernels" / full_name
    kernel_out.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="ltvm-kbuild-") as staging_str:
        staging = Path(staging_str)
        patches_dir = staging / "patches"
        patches_dir.mkdir()
        for p in lustre_patches:
            shutil.copy2(p, patches_dir / p.name)
        (staging / "series").write_text(
            "".join(f"{p.name}\n" for p in lustre_patches)
        )
        shutil.copy2(config, staging / "kernel.config")
        _stage_config_inputs(target_config, staging)
        shutil.copy2(INNER_SCRIPT_SUSE, staging / "kernel-build-inner-suse.sh")
        os.chmod(staging / "kernel-build-inner-suse.sh", 0o755)

        jobs = _kernel_build_jobs()
        container_cmd = [
            "podman",
            "run",
            "--rm",
            "-v",
            f"{staging}:/input/staging:ro,Z",
            "-v",
            f"{tree}:/input/kernel.tar.gz:ro,Z",
            "-v",
            f"{kernel_out}:/output:Z",
            "-v",
            f"{_ccache_volume(target_config)}:/ccache:Z",
            "-e",
            f"KERNEL_RELEASE={info['release']}",
            "-e",
            f"TARGET_ARCH={target_config.arch}",
            image_tag,
            "-c",
            "/input/staging/kernel-build-inner-suse.sh",
        ]

        log.info("Starting SUSE kernel build in container...")
        # The inner script's cp would write through to the vmlinuz
        # inode VMs boot; it gets a new file instead (kernel_store).
        with (
            keeping_outgoing_vmlinux(kernel_out),
            kernel_store.replacing(kernel_out),
        ):
            _run_kernel_podman(
                container_cmd, kernel_out, jobs=jobs, what=full_name
            )
    _move_usr_lib_modules(kernel_out)

    return _finalize_kernel_build(
        target_config,
        kernel_out,
        full_name,
        lustre_target,
        patches_applied=len(lustre_patches),
        ib_opt_out=ib_opt_out,
        extra_meta={"suse_tag": tag, "suse_source": tree_url},
        extra_hash=extra_hash,
    )


def _build_kernel_srpm(
    target_config: TargetConfig,
    lustre_tree: str | Path,
    force: bool = False,
    kernel: str | None = None,
) -> dict[str, object]:
    """Build a kernel from a distro SRPM with Lustre patches.

    This is the original RHEL/SLES build path.
    """
    lustre_tree = Path(lustre_tree)
    # Normalise to the short form ("5.14-rhel9.7") since
    # parse_lustre_target + the series/config lookups below are all
    # keyed on the short name.  Callers may legitimately pass either
    # form (e.g. resolve_kernel returns the full cached dir name once
    # a build exists).
    lustre_target = target_config._short_kernel_name(
        kernel or target_config.default_kernel
    )

    # Resolve Lustre patches/config FIRST so we can fold them into the
    # staleness check.  Without this, editing a patch in place doesn't
    # invalidate the cached vmlinuz and `is_stale` returns False --
    # silently skipping the rebuild the user is iterating on (the
    # primary use case this tool exists for).
    target_info = parse_lustre_target(lustre_tree, lustre_target)
    overrides = target_config.kernel_overrides(lustre_target)
    target_info = apply_srpm_override(
        target_info, overrides.get("srpm_version"), lustre_target
    )
    if target_config.srpm_url and not overrides.get("srpm_version"):
        # Static srpm_version (when present) wins over the auto-probe
        # so a user can pin to a specific known-good version.
        target_info = _resolve_available_srpm(
            target_info, target_config.srpm_url, lustre_target
        )
    log.info("Kernel SRPM: %s", target_info["srpm"])

    lustre_files = resolve_lustre_files(
        lustre_tree, lustre_target, target_info, arch=target_config.arch
    )
    lustre_config = lustre_files["config"]
    lustre_patches = lustre_files["patches"]
    assert isinstance(lustre_patches, list)
    if lustre_config is not None:
        log.info("Kernel config: %s", lustre_config)
    else:
        log.info("No Lustre kernel config -- will extract from SRPM")
    log.info("Patches to apply: %d", len(lustre_patches))

    extra_hash = lustre_inputs_hash(lustre_tree, lustre_target, lustre_files)

    # Fold in the SRPM actually resolved for this build.  When the
    # version declared in <target>.target.in has been retired from
    # Rocky's mirrors, _resolve_available_srpm() silently substitutes
    # the latest published .elN_M -- which changes lnxmaj/lnxrel, the
    # output directory name and the kernel that gets built, but
    # reached neither hash input.  So after upstream retired the
    # fallback in turn, the next run resolved a *newer* SRPM, read the
    # older directory's meta, found the hash unchanged and reported
    # "Kernel is up to date" -- never building the kernel it had just
    # told the user it was falling back to.  _build_kernel_upstream
    # already folds its resolved version in for the same reason.
    srpm_key = str(target_info.get("srpm", ""))
    if srpm_key:
        extra_hash += b"srpm:" + srpm_key.encode()

    # Staleness check (now folds in the resolved Lustre inputs)
    if not force and not target_config.is_stale(
        "kernel", kernel=lustre_target, extra_hash=extra_hash
    ):
        log.info("Kernel is up to date (use force=True to rebuild)")
        return kernel_status(
            target_config, kernel=kernel, extra_hash=extra_hash
        )
    build_budget.check_kernel_machine()

    # Compute the full output directory name: <lustre_target>-<lnxmaj>-<lnxrel>
    # e.g. 5.14-rhel9.7-5.14.0-611.13.1.el9_7_lustre
    full_name = (
        f"{lustre_target}-{target_info['lnxmaj']}-{target_info['lnxrel']}"
    )
    log.info("Kernel output directory: kernels/%s", full_name)

    # Download SRPM
    srpm_url = target_config.srpm_url
    if not srpm_url:
        raise ValueError(
            f"Target {target_config.name!r} has no srpm_url configured "
            f"in targets.yaml -- cannot download kernel SRPM"
        )
    cache_dir = target_config.output_dir / "cache"
    try:
        srpm_path = download_srpm(target_info["srpm"], cache_dir, srpm_url)
    except subprocess.CalledProcessError:
        diag = diagnose_srpm_not_found(
            target_info["srpm"],
            srpm_url,
            target_config.name,
            lustre_target,
            lustre_tree,
        )
        if diag is not None:
            raise diag from None
        raise

    target_config.note_build_inputs(
        "kernel", kernel=lustre_target, extra_hash=extra_hash
    )
    ib_opt_out = infiniband_opt_out(target_config)
    # Ensure container image
    image_tag = _ensure_kernel_builder(target_config)

    # Prepare output directory (use full name)
    kernel_out = target_config.output_dir / "kernels" / full_name
    kernel_out.mkdir(parents=True, exist_ok=True)

    # Prepare staging area with patches and config
    with tempfile.TemporaryDirectory(prefix="ltvm-kbuild-") as staging_str:
        staging = Path(staging_str)

        # Copy patches
        patches_dir = staging / "patches"
        patches_dir.mkdir()
        for p in lustre_patches:
            shutil.copy2(p, patches_dir / p.name)

        # Write series file (just filenames)
        series_list = staging / "series"
        series_list.write_text("\n".join(p.name for p in lustre_patches) + "\n")

        # Copy kernel config (empty sentinel if extracting from SRPM)
        if lustre_config is not None:
            shutil.copy2(lustre_config, staging / "kernel.config")
        else:
            (staging / "kernel.config").write_text("")

        _stage_config_inputs(target_config, staging)

        shutil.copy2(INNER_SCRIPT, staging / "kernel-build-inner.sh")
        os.chmod(staging / "kernel-build-inner.sh", 0o755)

        # Run build in container
        jobs = _kernel_build_jobs()
        container_cmd = [
            "podman",
            "run",
            "--rm",
            "-v",
            f"{srpm_path}:/input/kernel.src.rpm:ro,Z",
            "-v",
            f"{staging}:/input/staging:ro,Z",
            "-v",
            f"{kernel_out}:/output:Z",
            "-v",
            f"{_ccache_volume(target_config)}:/ccache:Z",
            "-e",
            f"LNXMAJ={target_info['lnxmaj']}",
            "-e",
            f"LNXREL={target_info['lnxrel']}",
            "-e",
            f"TARGET_ARCH={target_config.arch}",
            image_tag,
            "-c",
            "/input/staging/kernel-build-inner.sh",
        ]

        log.info("Starting kernel build in container...")
        # The inner script's cp would write through to the vmlinuz
        # inode VMs boot; it gets a new file instead (kernel_store).
        with (
            keeping_outgoing_vmlinux(kernel_out),
            kernel_store.replacing(kernel_out),
        ):
            _run_kernel_podman(
                container_cmd, kernel_out, jobs=jobs, what=full_name
            )

    # extra_hash MUST match what was used in the is_stale check above,
    # otherwise the persisted hash and the next-run input_hash diverge
    # and rebuild loops forever.
    return _finalize_kernel_build(
        target_config,
        kernel_out,
        full_name,
        lustre_target,
        patches_applied=len(lustre_patches),
        ib_opt_out=ib_opt_out,
        extra_meta={
            "srpm": target_info["srpm"],
            "lnxmaj": target_info["lnxmaj"],
            "lnxrel": target_info["lnxrel"],
        },
        extra_hash=extra_hash,
    )


# ------------------------------------------------------------------
# Status query
# ------------------------------------------------------------------


def kernel_status(
    target_config: TargetConfig,
    kernel: str | None = None,
    extra_hash: bytes = b"",
) -> dict[str, object]:
    """Return kernel build status for a target.

    Args:
        target_config: TargetConfig instance
        kernel: Lustre target name to query (defaults to target_config.default_kernel)
        extra_hash: Lustre-inputs hash from kernel_build's caller, when
            available.  ``cmd_status`` doesn't have a Lustre tree on hand
            so it can't recompute the Lustre-inputs portion of the
            staleness hash; in that case we omit the staleness check
            entirely (meta.json existing == build was successful) rather
            than always reporting stale, which would defeat the round 17
            extra_hash plumbing the moment status is run on a non-stale
            kernel.

    Returns dict with version, build date, staleness, etc.
    """
    resolved = kernel or target_config.default_kernel
    meta_file = target_config.kernel_output_dir(kernel=resolved) / "meta.json"
    meta = load_meta_safe(meta_file)
    if meta is None:
        return {
            "built": False,
            "stale": True,
        }

    # When the caller has the Lustre-inputs hash, use it -- this is the
    # accurate staleness check from kernel_build's early-return paths.
    # Otherwise (cmd_status), we cannot honestly compute staleness
    # without the Lustre tree on hand: the round 17 input_hash now
    # depends on per-patch bytes that target_config can't see.  The
    # other inputs' digests still answer for themselves: one that moved
    # is a definite "stale".  Otherwise return a tristate (built=True,
    # stale=None) so callers can show "?" instead of either always-stale
    # (round 17 regression) or always-not-stale (round 18
    # over-correction).
    from .target_config import generation_mismatch

    stale: bool | None
    if extra_hash:
        stale = target_config.is_stale(
            "kernel", kernel=resolved, extra_hash=extra_hash
        )
    elif generation_mismatch(meta) or target_config.moved_inputs(
        "kernel", meta, kernel=resolved
    ):
        stale = True
    else:
        stale = None
    return {
        "built": True,
        "stale": stale,
        **meta,
    }
