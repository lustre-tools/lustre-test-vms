"""VM base image builder.

Builds a QEMU microvm root filesystem image for a given target
by building a container image (Dockerfile) and exporting it to
raw ext4.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import podman_store, priv
from .artifact_lock import uses_artifacts
from .image_store import current_image, install_image, prune_superseded
from .paths import load_meta_safe
from .podman_gc import Superseded, discard, final_image_tag
from .podman_run import run_podman_with_cleanup
from .target_config import TARGETS_DIR

if TYPE_CHECKING:
    from .target_config import TargetConfig

log = logging.getLogger(__name__)

# Image sizing: computed dynamically from the extracted rootfs tree.
# We measure actual bytes used (du -sb) and add a 20% fudge plus a
# 128 MiB floor so ext4 metadata (inode tables, journal, group descs)
# always fits.  resize2fs -M then shrinks to minimum; the qcow2 overlay
# is resized to 8G at VM creation and rc.local expands ext4 to fill.
_IMAGE_SIZE_FUDGE = 1.2
_IMAGE_SIZE_FLOOR_MB = 512
_IMAGE_SIZE_HEADROOM_MB = 128


def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Run a command, logging it and raising on failure."""
    log.info("Running: %s", " ".join(str(c) for c in cmd))
    return subprocess.run(
        cmd,
        check=True,
        capture_output=kwargs.pop("capture_output", True),
        text=kwargs.pop("text", True),
        **kwargs,
    )


def _e2fs(tool: str) -> str:
    """Return the path to run an e2fsprogs tool.

    Debian installs e2fsprogs in /usr/sbin, and the PATH of a normal
    user there has no sbin directory.
    """
    return priv.which(tool) or tool


def _check_mke2fs() -> None:
    """Verify mke2fs and fakeroot are installed up-front."""
    missing = [t for t in ("mke2fs", "fakeroot") if priv.which(t) is None]
    if missing:
        raise RuntimeError(
            f"missing host tool(s): {', '.join(missing)} -- "
            f"install e2fsprogs and fakeroot, or run `sudo ltvm install`"
        )
    # -d support was added in e2fsprogs 1.43 (2016)
    result = subprocess.run(
        [_e2fs("mke2fs"), "-V"], capture_output=True, text=True
    )
    version_str = result.stderr + result.stdout
    if "mke2fs" not in version_str:
        raise RuntimeError("mke2fs not functional; reinstall e2fsprogs")


def _container_image_tag(target_config: TargetConfig) -> str:
    if target_config.arch != "x86_64":
        return f"ltvm-image-{target_config.name}-{target_config.arch}"
    return f"ltvm-image-{target_config.name}"


def _is_cross_build(target_config: TargetConfig) -> bool:
    """True if the target arch differs from the host.

    Normalises both sides through ``cross_compile.normalize_arch`` so
    Apple Silicon (``platform.machine() == 'arm64'``) is correctly
    treated as native when the target arch is ``aarch64``.
    """
    import platform

    from .cross_compile import normalize_arch

    return normalize_arch(target_config.arch) != normalize_arch(
        platform.machine()
    )


def _podman_platform(target_config: TargetConfig) -> list[str]:
    """Return the --platform flag for the image build: the target's.

    Native builds pass it too.  A cross build of another target from
    the same base image re-tags that image as the other arch, and
    without the flag the next native build ran on it under emulation
    with only a warning, producing an image of the wrong arch; with
    it, podman pulls the right one back.

    Unlike kernel_build (which flips to host arch so its cross
    toolchain runs natively), the image build needs a target-arch
    rootfs: the package manager inside pulls packages for whatever
    platform the container image was resolved as.  Running the image
    container as host arch would install host-arch binaries into the
    ext4, which then fails to boot on the target.

    Switching to a host-native builder + dnf/apt --forcearch install
    into a target-arch sysroot is the clean fix but is non-trivial
    across distros; tracked as a follow-up to bead s3f.  Until then
    image cross-builds pay the emulation tax (mitigated in part by
    `_prebuild_tools_native`, which cross-builds IOR/iozone/e2fsprogs
    natively and COPYs them into the emulated image build).
    """
    from .cross_compile import podman_platform_for

    return ["--platform", podman_platform_for(target_config.arch)]


def _dockerfile_referenced_target_dirs(dockerfile: Path) -> set[str]:
    """Top-level targets/ subdirs a Dockerfile COPYs from.

    Used to assemble a cross-build context: a target's image.Dockerfile
    may legitimately read a sibling target's package list rather than
    duplicating it.
    """
    dirs: set[str] = set()
    try:
        text = dockerfile.read_text()
    except OSError:
        return dirs
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.upper().startswith("COPY "):
            continue
        for tok in stripped.split()[1:]:
            if tok.startswith("--") or tok.startswith("/"):
                continue
            head = tok.split("/", 1)
            if len(head) == 2 and head[0] not in ("", ".", ".."):
                dirs.add(head[0])
    return dirs


def _prebuild_tools_native(
    target_config: TargetConfig,
    output_dir: Path,
    e2fsprogs: bool = True,
) -> None:
    """Cross-compile IOR, iozone, pjdfstest, e2fsprogs using the
    host-native build container + cross-compiler.

    This avoids compiling under QEMU user-mode emulation by running
    the cross-compiler natively. The output goes to *output_dir* and
    is injected into the emulated image build via COPY.  ``e2fsprogs``
    False leaves it out, for an image that installs Whamcloud's
    packages instead.
    """
    # We deliberately want the NATIVE (host-arch) build container, not
    # the cross-compile one.  Build the tag from the *host* arch, not
    # an "unsuffixed == native" assumption: an aarch64 host has its
    # native container tagged ltvm-build-<name>-aarch64 (created by
    # _ensure_container_image with default_arch=x86_64), and the
    # unsuffixed tag does not exist there.
    import platform as _platform

    from .cross_compile import normalize_arch

    arch = target_config.arch
    host_arch = normalize_arch(_platform.machine())
    if host_arch == "x86_64":
        build_tag = f"ltvm-build-{target_config.name}"
    else:
        build_tag = f"ltvm-build-{target_config.name}-{host_arch}"

    # The scripts clone into it (FlameGraph) and fail on a previous
    # build's leftovers.
    shutil.rmtree(output_dir, ignore_errors=True)
    output_dir.mkdir(parents=True)

    # Ensure the native build container exists, for the host's arch
    # (build it if missing).  A target-arch image build pulls the base
    # image for that arch under the same tag, so a build without
    # --platform can make this container from it, and run it emulated:
    # it then compiles nothing for the target, as it is not crossing.
    from .cross_compile import podman_platform_for

    host_platform = podman_platform_for(host_arch)
    r = subprocess.run(
        [
            "podman",
            "image",
            "inspect",
            "--format",
            "{{.Architecture}}",
            build_tag,
        ],
        capture_output=True,
        text=True,
    )
    have = r.stdout.strip() if r.returncode == 0 else None
    if have != host_platform.split("/")[1]:
        if have:
            log.info(
                "Rebuilding %s: it is a %s image, not the host's",
                build_tag,
                have,
            )
        log.info("Building native container %s for cross-compile...", build_tag)
        build_dockerfile = target_config.target_dir / "container.Dockerfile"
        cmd = [
            "podman",
            "build",
            "--platform",
            host_platform,
            "-t",
            build_tag,
            "--build-arg",
            f"BASE_IMAGE={target_config.container_image}",
        ]
        # Match kernel_build._ensure_container_image's build args.
        # Omitting KERNEL_DEB_SOURCE left ubuntu2404's Dockerfile on
        # its hardcoded default (linux-source-6.8.0) rather than the
        # value targets.yaml configures, so this fallback container
        # built against a different kernel source than the real one.
        if target_config.kernel_deb_source:
            cmd += [
                "--build-arg",
                f"KERNEL_DEB_SOURCE={target_config.kernel_deb_source}",
            ]
        cmd += ["-f", str(build_dockerfile), str(TARGETS_DIR)]
        podman_store.build(subprocess.run, cmd, check=True)

    log.info(
        "Pre-building tools natively for %s (cross-compile in %s)...",
        arch,
        build_tag,
    )

    # On RHEL the cross gcc-<arch>-linux-gnu ships with no sysroot at
    # all (no glibc, no headers), so build-e2fsprogs.sh's configure step
    # would fail "C compiler cannot create executables".  Install a
    # cross sysroot first via dnf --forcearch + --installroot, then
    # point both scripts at it via SYSROOT.  glibc-devel is required
    # for crt*.o / libc.so / headers; kernel-headers provides
    # <linux/limits.h> (PATH_MAX); libuuid-devel is needed for
    # e2fsprogs's lib/ext2fs/blkid.
    # set -e / pipefail, because neither failure below is otherwise
    # visible: `bash build-tools.sh` is not the last command, so its
    # exit status was discarded entirely (only build-e2fsprogs.sh could
    # fail the check=True), and the `dnf ... | tail -3` pipeline exits 0
    # on a failed install.  build-tools.sh creates $PREFIX/bin early, so
    # a failure partway through (drgn, FlameGraph, pjdfstest) left
    # _prebuilt/usr/local/ present but partial -- the COPY then
    # succeeded and the image shipped silently missing test tools, with
    # the build reported green.  lustre_build's container script has
    # had `set -e` all along.
    script = (
        "set -e\n"
        "set -o pipefail\n"
        f"export TARGET_ARCH={arch} DESTDIR=/output\n"
        "if command -v dnf >/dev/null; then\n"
        f"  RELEASE=$(rpm --eval %rhel) && SYSROOT=/sysroot-{arch} && "
        f"dnf --forcearch={arch} --releasever=$RELEASE --installroot=$SYSROOT "
        f"-y --setopt=tsflags=nodocs --setopt=install_weak_deps=False "
        f"install glibc-devel kernel-headers libgcc libuuid-devel "
        f"2>&1 | tail -3 && export SYSROOT\n"
        # Leap: an aarch64 sysroot from the ports tree, plus the target
        # libgcc and crt files its cross gcc7 lacks (see lustre_build).
        "elif command -v zypper >/dev/null; then\n"
        # The native container is reused when it exists, so it may
        # predate the cross toolchain its Dockerfile now installs.
        f"  zypper -n install --no-recommends cross-{arch}-gcc7 "
        f"cross-{arch}-binutils >/dev/null && "
        f"for t in /usr/bin/{arch}-suse-linux-*; do "
        f'ln -sf "$t" "/usr/bin/{arch}-linux-gnu-${{t##*/{arch}-suse-linux-}}"; '
        "done && "
        f"SYSROOT=/sysroot-{arch} && "
        f"printf '[main]\\narch = {arch}\\n' > /tmp/zypp-{arch}.conf && "
        'VER=$(. /etc/os-release && echo "$VERSION_ID") && '
        f'Z="env ZYPP_CONF=/tmp/zypp-{arch}.conf zypper --root $SYSROOT -n '
        f'--gpg-auto-import-keys" && '
        "$Z addrepo -f http://download.opensuse.org/"
        + ("" if arch == "x86_64" else f"ports/{arch}/")
        + "distribution/leap/$VER/repo/oss/ oss >/dev/null && "
        "$Z addrepo -f http://download.opensuse.org/update/leap/$VER/sle/ "
        "sle-update >/dev/null && "
        "$Z install --no-recommends glibc-devel linux-glibc-devel "
        "libuuid-devel gcc7 2>&1 | tail -3 && "
        f"G=/usr/lib64/gcc/{arch}-suse-linux/7 && "
        "for f in $SYSROOT$G/crt*.o $SYSROOT$G/libgcc*; do "
        'ln -sf "$f" "$G/"; done && '
        "for l in $SYSROOT/usr/lib64/lib*.so; do "
        't=$(readlink "$l") || continue; case "$t" in '
        '/*) ln -sf "$SYSROOT$t" "$l" ;; esac; done && export SYSROOT\n'
        "fi\n"
        "bash /input/build-tools.sh\n"
        + ("bash /input/build-e2fsprogs.sh\n" if e2fsprogs else "")
    )

    common_dir = TARGETS_DIR / "common"
    cmd = [
        "podman",
        "run",
        "--rm",
        "-v",
        # z, not Z: parallel prebuilds share this directory
        f"{common_dir}:/input:ro,z",
        "-v",
        f"{output_dir}:/output:Z",
        build_tag,
        "-c",
        script,
    ]
    # Not check=True: the wrapper lets a cleanup EOF through, and
    # nothing here checks the tools came out whole.
    r = run_podman_with_cleanup(cmd)
    if r.returncode != 0:
        raise subprocess.CalledProcessError(r.returncode, cmd)
    _drop_internal_blkid(output_dir)
    log.info("Pre-built tools at %s", output_dir)


# e2fsprogs builds its own libblkid and libuuid when configure finds
# none, as in a RHEL or Leap cross sysroot, along with the tools
# util-linux also ships.
_LIB_DIRS = ("lib", "lib64", "usr/lib", "usr/lib64")
_INTERNAL_LIBS = {
    "blkid": (
        "usr/lib*/pkgconfig/blkid.pc",
        "usr/include/blkid",
        "sbin/blkid",
        "sbin/findfs",
        "sbin/fsck",
        "usr/share/man/man3/libblkid.3",
        "usr/share/man/man8/blkid.8",
        "usr/share/man/man8/findfs.8",
        "usr/share/man/man8/fsck.8",
    ),
    "uuid": (
        "usr/lib*/pkgconfig/uuid.pc",
        "usr/include/uuid",
        "usr/bin/uuidgen",
        "usr/share/man/man3/uuid*.3",
        "usr/share/man/man1/uuidgen.1",
    ),
}


def _drop_internal_blkid(prebuilt: Path) -> None:
    """Remove e2fsprogs' own libblkid and libuuid, and their tools, from
    a prebuild.

    They carry no symbol versions, and copied into the image they shadow
    util-linux's: systemd's libmount then fails to find
    blkid_probe_lookup_value and init dies at boot.
    """
    for name, extra in _INTERNAL_LIBS.items():
        if not any(
            p for d in _LIB_DIRS for p in (prebuilt / d).glob(f"lib{name}.so.*")
        ):
            continue
        patterns = [f"{d}/lib{name}.*" for d in _LIB_DIRS] + list(extra)
        for pattern in patterns:
            for path in prebuilt.glob(pattern):
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()


_INSTALL_E2FSPROGS_RE = re.compile(
    r"^RUN\s.*bash /tmp/install-e2fsprogs-wc\.sh", re.MULTILINE
)


def installs_e2fsprogs_packages(text: str) -> bool:
    """Whether an image Dockerfile installs Whamcloud's e2fsprogs
    packages (install-e2fsprogs-wc.sh) rather than building them."""
    return bool(_INSTALL_E2FSPROGS_RE.search(text))


def cross_patch_dockerfile(
    text: str, prebuilt: Path, libdir: str = "/usr/lib/"
) -> str:
    """Swap an image Dockerfile's tool builds for COPYs of ``prebuilt``.

    The RUN that calls build-tools.sh or build-e2fsprogs.sh gets the
    COPYs in front of it and ``true`` in place of the call, so whatever
    else that RUN does (ubuntu2604's gnu17 wrapper, its e2fsprogs
    ld.so.conf) still happens.  Every top-level directory the prebuild
    installed is copied: e2fsprogs puts its libraries and mke2fs under
    lib/ and sbin/, build-tools.sh puts compilebench under opt/.

    ``libdir`` is where the image's own libext2fs lives, which the
    patched one must replace: /usr/lib64 on RHEL and SUSE, where a
    native build installs it and ld.so looks, and nothing else does.

    An image that installs Whamcloud's e2fsprogs packages has no
    build-e2fsprogs.sh RUN; the package install runs emulated as is.
    """
    copies = {
        "build-tools.sh": ["usr/local", "opt"],
        "build-e2fsprogs.sh": ["usr", "lib", "lib64", "sbin", "etc"],
    }
    # lib/ and sbin/ land under /usr: every target is merged-/usr, and
    # COPY onto the /lib symlink itself is not something to rely on.
    # lib64/ is where a site config that sets lib64 (Leap's) puts them.
    dest = {"lib": libdir, "lib64": libdir, "sbin": "/usr/sbin/"}
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    found = dict.fromkeys(copies, False)
    while i < len(lines):
        j = i
        while lines[j].rstrip().endswith("\\") and j + 1 < len(lines):
            j += 1
        instr = "".join(lines[i : j + 1])
        for script, dirs in copies.items():
            call = re.compile(
                r"bash /tmp/" + re.escape(script) + r"[^\\&;|\n]*"
            )
            if not (instr.startswith("RUN ") and call.search(instr)):
                continue
            found[script] = True
            for d in dirs:
                if (prebuilt / d).is_dir():
                    out.append(
                        f"COPY _prebuilt/{d}/ {dest.get(d, '/' + d + '/')}\n"
                    )
            instr = call.sub("true ", instr)
        out.append(instr)
        i = j + 1
    if installs_e2fsprogs_packages(text):
        found["build-e2fsprogs.sh"] = True
    for script, ok in found.items():
        if not ok:
            raise RuntimeError(
                f"Cross-build Dockerfile patching failed: no RUN calls "
                f"bash /tmp/{script}.  Has the Dockerfile changed?"
            )
    return "".join(out)


def mofed_kmods_hash(kmods_dir: Path) -> bytes:
    """Bytes the MOFED kmods in ``kmods_dir`` add to an image's input
    hash: the RPMs' names and sizes, so the image rebuilds when the kmod
    set changes (a mofed_version bump, say)."""
    h = hashlib.sha256()
    for rpm in sorted(kmods_dir.glob("*.rpm")):
        h.update(rpm.name.encode())
        h.update(b"\0")
        h.update(str(rpm.stat().st_size).encode())
        h.update(b"\0")
    return h.digest()


def _lustre_staging_hash_input(staging: Path) -> bytes:
    """Return bytes to fold into the image input hash when --with-lustre
    is active.

    Folds two recorded digests: the kernel's Module.symvers (kernel ABI)
    and the staged Lustre modules themselves.  Both are needed --
    symvers alone is identical across two Lustre builds against one
    kernel, so an image keyed on it is never rebuilt after a Lustre
    source change and silently keeps the previous modules baked in.

    Staging meta MUST exist for any modern build; the old rglob+sha256
    fallback over the entire staging tree was multi-GB-expensive and
    has been removed.
    """
    from .lustre_build import read_staging_meta

    meta = read_staging_meta(staging)
    if not meta or not isinstance(meta.get("module_symvers_sha256"), str):
        raise FileNotFoundError(
            f"missing or invalid .ltvm-staging-meta.json under {staging}; "
            "run `ltvm build-lustre` to regenerate staging meta"
        )
    lustre_hash = meta.get("lustre_modules_sha256")
    if not isinstance(lustre_hash, str):
        # Written by older ltvm, before the Lustre-content digest
        # existed.  Refuse rather than fall back to symvers-only, which
        # is precisely the combination that skips the rebuild.
        raise FileNotFoundError(
            f".ltvm-staging-meta.json under {staging} predates the Lustre "
            "module digest; re-run `ltvm build lustre` to regenerate it"
        )
    return b"|".join(
        [
            b"with-lustre:",
            b"symvers:",
            meta["module_symvers_sha256"].encode(),
            b"lustre:",
            lustre_hash.encode(),
        ]
    )


def _is_macos_build_host() -> bool:
    import sys as _sys

    return _sys.platform == "darwin"


def _stage_subtree(
    src: Path,
    inject_dir: Path,
    name: str,
    target_path: str,
) -> str:
    """Copy *src* into the build context and return one Dockerfile line
    that places it at *target_path* inside the image.

    On Linux: directory copy + ``COPY <name>/ <target_path>``.
    On macOS: tar.gz the tree once and emit ``ADD <name>.tar.gz <target_path>``
    so podman's copier only ``listxattr``s the single archive.

    Why the macOS detour:
    podman build's COPY ingests every file in the build context and
    calls ``listxattr`` on each.  On the macOS->podman-machine
    virtiofs path that returns ENOMEM ("cannot allocate memory") on
    some Lustre .ko modules and aborts the build.  And we can't strip
    the offending xattr -- ``com.apple.provenance`` is system-protected
    on APFS and cannot be deleted, even by root.  Bundling into a tar
    sidesteps the per-file scan: the archive itself gets one listxattr
    call and its contents are extracted by ADD inside the build
    container, never crossing virtiofs as individual files.
    """
    if _is_macos_build_host():
        archive = inject_dir / f"{name}.tar.gz"
        # tar from inside src so the archive's paths are relative to
        # src's contents, not src itself.  podman's `ADD <tar> <dest>/`
        # extracts paths verbatim into dest, so a tar of `./foo` would
        # land at `<dest>/foo` -- we want `<dest>/<contents>`.
        #
        # COPYFILE_DISABLE=1 stops BSD tar from emitting AppleDouble
        # sidecars (./_foo) for every file that has macOS xattrs.
        # APFS auto-attaches com.apple.provenance to every file, so
        # without this every .ko in the archive gets a phantom ._.ko
        # next to it; on the Linux side those land as real files and
        # depmod chokes ("Exec format error"), and modules fail to
        # load with "Unknown symbol" because depmod can't build the
        # dependency graph.
        #
        # --uid/--gid 0 --numeric-owner forces every entry (including
        # the top-level "./") to root.  Otherwise BSD tar records the
        # host user's uid/gid, and podman's `ADD` extraction tries to
        # lchown the destination to that raw host uid -- which isn't
        # mapped in the rootless podman-machine user namespace, so it
        # fails with "lchown: invalid argument" (bites hosts whose uid
        # falls outside the machine's subuid range, e.g. LDAP uids).
        env = {**os.environ, "COPYFILE_DISABLE": "1"}
        subprocess.run(
            [
                "tar",
                "--numeric-owner",
                "--uid",
                "0",
                "--gid",
                "0",
                "-C",
                str(src),
                "-czf",
                str(archive),
                ".",
            ],
            env=env,
            check=True,
        )
        return f"ADD {archive.name} {target_path}"
    dest = inject_dir / name
    shutil.copytree(src, dest, symlinks=False)
    return f"COPY {name}/ {target_path}"


def _iterdir(d: Path) -> list[Path]:
    """``d.iterdir()`` as a list, empty when *d* is not a directory."""
    return list(d.iterdir()) if d.is_dir() else []


def _lustre_inject_lines(
    staging: Path,
    inject_dir: Path,
    kver: str,
    os_family: str,
) -> list[str]:
    """Stage Lustre module + userland subtrees from *staging* into
    *inject_dir* and return the Dockerfile lines that COPY them into
    the image.

    Uses tar-in / tar-out to transplant whole subdirectories into the
    inject context so the Dockerfile stays free of shell
    interpolation -- each COPY source is a fixed pathname and the
    file layout on the host decides what ends up in the image.

    Layout produced in *inject_dir*:
      lustre-extra/            -> /lib/modules/<kver>/extra/
      lustre-mod-<subdir>/     -> /lib/modules/<kver>/<subdir>/
      lustre-userland-usr/     -> /usr/
      lustre-userland-etc/     -> /etc/
    Only the subtrees that actually exist in staging are copied.

    Raises if *staging* holds no Lustre module under
    ``lib/modules/<kver>/``.  This used to COPY ``extra/`` and
    nothing else, with no ``else`` -- so a DESTDIR that laid modules
    anywhere else produced a green build whose image shipped the
    Lustre userland, a ``depmod -a``, and a meta.json naming a
    ``lustre_version`` read from *staging*, with zero Lustre .ko in
    it.  The caller's pre-check doesn't catch that: it only asks for
    ``any(rglob("*.ko"))`` anywhere under staging.  This is the Lustre
    half of the contract the kernel side's ``has_modules`` guard
    enforces.
    """
    lines: list[str] = []

    # Every module subdirectory, not just extra/: RHEL/Rocky DESTDIR
    # installs lay them under extra/, and lustre_build's own install
    # verification accepts Debian/Ubuntu putting them directly under
    # net/ and fs/.  Each is staged separately rather than copying
    # lib/modules/<kver>/ wholesale, so a modules.dep or modules.alias
    # left in staging by `make install` cannot overwrite the one the
    # image's own depmod pass produced.
    modules_root = staging / "lib" / "modules" / kver
    staged_any = False
    for sub in sorted(p for p in _iterdir(modules_root) if p.is_dir()):
        if not any(sub.rglob("*.ko")) and not any(sub.rglob("*.ko.*")):
            continue
        name = (
            "lustre-extra" if sub.name == "extra" else f"lustre-mod-{sub.name}"
        )
        lines.append(
            _stage_subtree(
                sub,
                inject_dir,
                name,
                f"/lib/modules/{kver}/{sub.name}/",
            )
        )
        staged_any = True
    if not staged_any:
        raise FileNotFoundError(
            f"No Lustre modules under {modules_root} -- the Lustre "
            f"staging for kernel {kver} is missing or was built "
            f"against a different kernel.\n"
            f"  run: ltvm build lustre <target> --kernel <kernel> "
            f"--lustre-tree <tree> --force"
        )

    # Userland subtrees.  /usr/ is the usual catch-all (sbin, bin,
    # lib64, share all live under it) so we stage it as one subtree
    # instead of four fragile COPYs.  etc/ is separate because it
    # sits outside /usr.  Debian's Lustre DESTDIR has the same layout
    # -- DESTDIR install is OS-agnostic; the only OS-specific bit is
    # whether /usr/lib or /usr/lib64 gets populated, which the COPY
    # transplants faithfully either way.
    # sbin/ holds mount.lustre (the mount(8) helper that registers the
    # Lustre filesystem type).  Without it, `mount -t lustre` fails
    # with "unknown filesystem type 'lustre'" even though the modules
    # loaded fine.  DESTDIR installs it to the top-level sbin/, not
    # usr/sbin/.
    for rel in ("usr", "etc", "sbin"):
        src = staging / rel
        if src.is_dir():
            lines.append(
                _stage_subtree(
                    src,
                    inject_dir,
                    f"lustre-userland-{rel}",
                    f"/{rel}/",
                )
            )

    # A second depmod after Lustre modules land.  Without this,
    # `modprobe lustre` inside the VM fails -- the earlier depmod
    # (run after kernel modules) didn't see /lib/modules/<k>/extra/.
    lines.append(f"RUN depmod -a {kver}")
    # Some distros' mount(8) wants mount.lustre_tgt; symlink if
    # missing.  os_family is accepted for future per-family tweaks
    # but currently all our targets share this invocation.
    _ = os_family
    lines.append(
        "RUN ln -sf mount.lustre /usr/sbin/mount.lustre_tgt 2>/dev/null || true"
    )
    return lines


def _image_stamp_lines(
    target_config: TargetConfig,
    inject_dir: Path,
    kernel_name: str,
    kver: str | None,
) -> list[str]:
    """Bake this image's ltvm identity into /etc/ltvm-image.json.

    ltvm can end up running *inside* the machine it built -- an ltvm
    VM, or a cloud node booted from `ltvm target export --format gce`
    -- where `ltvm make-install` has to know which target's build
    container to build Lustre in.  /etc/os-release can't answer that
    (it can't tell rocky9 from rocky9-64k, and says nothing about the
    variant or kernel), so the answer is written down at build time.

    Emitted as a COPY from the inject context rather than a `printf`
    in a RUN line: JSON inside a shell string is exactly the
    interpolation this codebase avoids.
    """
    from .local_install import IMAGE_STAMP_SCHEMA

    stamp = {
        "schema": IMAGE_STAMP_SCHEMA,
        "target": target_config.name,
        "arch": target_config.arch,
        "variant": target_config.variant_name,
        "kernel": kernel_name,
        "kernel_version": kver or "",
        "os_family": target_config.os_family,
        "built": int(time.time()),
    }
    (inject_dir / "ltvm-image.json").write_text(
        json.dumps(stamp, indent=2) + "\n"
    )
    return ["COPY ltvm-image.json /etc/ltvm-image.json"]


def _kdump_inject_lines(
    kdir: Path,
    inject_dir: Path,
    kver: str | None,
    os_family: str,
) -> list[str]:
    """Return the Dockerfile lines that bake kdump boot artifacts into
    the image, copying the needed source files into *inject_dir*.

    Baking vmlinuz + initramfs at image-build time means VM boot can
    skip the per-boot scp + dracut that used to run in
    _seed_kdump_boot (~10-20s savings).  If only vmlinux is available
    (no bzImage), copy it as /boot/vmlinuz-<kver> and let the runtime
    fallback build the initramfs.
    """
    if not kver:
        return []

    vmlinuz_src = kdir / "vmlinuz"
    if vmlinuz_src.exists():
        shutil.copy2(vmlinuz_src, inject_dir / "vmlinuz")
        lines = [f"COPY vmlinuz /boot/vmlinuz-{kver}"]
        if os_family == "debian":
            kconfig_src = kdir / "build-tree" / ".config"
            if kconfig_src.exists():
                shutil.copy2(kconfig_src, inject_dir / "kconfig")
                lines.append(f"COPY kconfig /boot/config-{kver}")
            lines.append(
                "RUN rm -f /usr/share/initramfs-tools/hooks/dhcpcd && "
                f"update-initramfs -c -k {kver} && "
                "mkdir -p /var/lib/kdump && "
                f"cp /boot/initrd.img-{kver} "
                f"/var/lib/kdump/initrd.img-{kver} && "
                f"ln -sf /boot/vmlinuz-{kver} /var/lib/kdump/vmlinuz"
            )
        elif os_family == "suse":
            # SUSE's kdump loads /boot/vmlinuz.  Its initrd is not baked:
            # mkdumprd records the root filesystem it runs on, which here
            # is the build container's overlay, and the capture kernel
            # then cannot mount /dev/vda to save the dump.  kdump.service
            # builds it on the VM's first boot.
            lines.append(f"RUN ln -sf vmlinuz-{kver} /boot/vmlinuz")
        else:
            lines.append(
                f"RUN dracut --kver {kver} --force "
                f"--no-hostonly --no-hostonly-cmdline "
                f"/boot/initramfs-{kver}.img {kver}"
            )
        return lines

    vmlinux_src = kdir / "vmlinux"
    if vmlinux_src.exists():
        shutil.copy2(vmlinux_src, inject_dir / "vmlinuz")
        log.warning(
            "No vmlinuz for %s; skipping baked kdump initramfs -- "
            "runtime fallback will handle it",
            kver,
        )
        return [f"COPY vmlinuz /boot/vmlinuz-{kver}"]

    return []


def _build_base_layers(
    target_config: TargetConfig, out_dir: Path, superseded: Superseded
) -> str:
    """Build the image's package layers: the target's image.Dockerfile,
    then its variant overlay if any.  Returns the tag to layer the
    kernel modules and Lustre on.  Needs no kernel or Lustre.
    """
    tag = _container_image_tag(target_config)
    dockerfile = target_config.target_dir / "image.Dockerfile"
    if not dockerfile.exists():
        raise FileNotFoundError(
            f"No image.Dockerfile for target {target_config.name}"
        )

    # ── Step 1: Build container image ──
    cross = _is_cross_build(target_config)
    platform_args = _podman_platform(target_config)
    effective_dockerfile = dockerfile
    prebuilt_dir: Path | None = None

    if cross:
        # Cross-build: compile tools natively, then inject into the
        # emulated image build (avoids slow compilation under QEMU).
        prebuilt_dir = out_dir / "_prebuilt"
        text = dockerfile.read_text()
        _prebuild_tools_native(
            target_config,
            prebuilt_dir,
            e2fsprogs=not installs_e2fsprogs_packages(text),
        )

        patched = cross_patch_dockerfile(
            text,
            prebuilt_dir,
            libdir="/usr/lib64/"
            if target_config.os_family in ("rhel", "suse")
            else "/usr/lib/",
        )

        # Write patched Dockerfile next to the original
        effective_dockerfile = out_dir / "image.Dockerfile.cross"
        effective_dockerfile.write_text(patched)
        log.info(
            "Using patched Dockerfile for cross-build: %s", effective_dockerfile
        )

        # Build context needs the prebuilt dir AND the targets/ content.
        # Podman doesn't follow symlinks outside the context, so we
        # hard-copy the target dirs into the build context.
        build_context = out_dir
        # Copy this target's dir, common/, and any *sibling* target dir
        # its Dockerfile COPYs from.  rocky9-64k's image.Dockerfile
        # reads rocky9/packages-os.txt and mainline's reads rocky10/'s
        # -- and since both targets are cross-built on an ordinary
        # host, every build of them died at
        # "COPY rocky9/packages-os.txt: no such file or directory".
        needed = {"common", target_config.name}
        needed |= _dockerfile_referenced_target_dirs(effective_dockerfile)
        for name in sorted(needed):
            src = (
                target_config.target_dir
                if name == target_config.name
                else TARGETS_DIR / name
            )
            if not src.is_dir():
                continue
            dest = build_context / name
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(src, dest)
        # out_dir also holds the previous base.ext4 (often 1-3 GB) and
        # _prebuilt/, all of which podman would otherwise tar up and
        # ship to the daemon before running the first instruction.
        (build_context / ".containerignore").write_text(
            "base.ext4\n"
            "*.ext4\n"
            "meta.json\n"
            "bootable-*\n"
            "disk.raw\n"
            "*.tar.gz\n"
            "*.tar.zst\n"
            "_inject/\n"
        )
    else:
        build_context = TARGETS_DIR

    log.info("Building container image %s ...", tag)
    superseded.note(tag)
    podman_store.build(
        _run,
        [
            "podman",
            "build",
            *platform_args,
            "--build-arg",
            f"BASE_IMAGE={target_config.container_image}",
            "-t",
            tag,
            "-f",
            str(effective_dockerfile),
            str(build_context),
        ],
        capture_output=False,
    )

    # ── Step 1a: Apply variant image overlay (e.g. MOFED) ──
    # Sits between the base image build and the kernel-module inject
    # step so MOFED lands in the rootfs before `depmod -a` runs (which
    # might pick up MOFED kmods too, depending on what the overlay
    # installs).  Kernel build-tree is exposed at /kernel-build-tree
    # in the context for overlays that need --kernel-sources.
    from .target_config import DEFAULT_VARIANT

    variant_name = target_config.variant_name
    if variant_name != DEFAULT_VARIANT:
        v = target_config.variant(variant_name)
        if v.image_overlay is None or not v.image_overlay.exists():
            raise RuntimeError(
                f"variant {variant_name!r}: image_overlay is required "
                f"but missing (checked {v.image_overlay})"
            )
        overlay_tag = f"{tag}-{variant_name}"
        log.info(
            "Applying variant image overlay %s -> %s",
            v.image_overlay,
            overlay_tag,
        )
        v_cmd = [
            "podman",
            "build",
            *platform_args,
            "--build-arg",
            f"BASE_IMAGE_TAG={tag}",
            "-t",
            overlay_tag,
        ]
        for key, val in sorted(v.params.items()):
            v_cmd += ["--build-arg", f"VARIANT_{key.upper()}={val}"]
        # The MOFED overlay Dockerfiles build their bundle URL from
        # MOFED_ARCH, which nothing ever set -- so an aarch64 variant
        # build passed --platform linux/arm64 and then downloaded the
        # x86_64 MLNX_OFED tarball.  mofed_distro is surfaced as a
        # variant param; the arch is ltvm's own, so pass it explicitly.
        v_cmd += ["--build-arg", f"MOFED_ARCH={target_config.arch}"]
        v_cmd += ["-f", str(v.image_overlay), str(TARGETS_DIR)]
        superseded.note(overlay_tag)
        podman_store.build(_run, v_cmd, capture_output=False)
        tag = overlay_tag  # downstream stages layer on top of the overlay
    return tag


def build_image_base(target_config: TargetConfig) -> str:
    """Build only an image's package layers, which podman caches for the
    full image build.  A package that no longer installs fails here, in
    minutes, rather than after a kernel build.
    """
    out_dir = target_config.image_output_dir(None)
    out_dir.mkdir(parents=True, exist_ok=True)
    superseded = Superseded()
    tag = _build_base_layers(target_config, out_dir, superseded)
    superseded.drop()
    return tag


@uses_artifacts("target_config")
def build_image(
    target_config: TargetConfig,
    force: bool = False,
    kernel: str | None = None,
    with_lustre: str | Path | None = None,
) -> Path:
    """Build a VM base image for the given target.

    Steps:
      1. Build container image via podman build
      2. Export container filesystem to raw ext4
      3. Write meta.json

    Args:
        target_config: TargetConfig instance
        force: rebuild even if inputs unchanged
        kernel: kernel name (short or full) whose modules to bake in;
                defaults to the target's default kernel
        with_lustre: optional path to a Lustre source tree whose
                per-kernel staging should be baked into the image
                alongside the kernel modules.  Requires a prior
                `ltvm build lustre <target> --kernel <k>`.
    """
    _check_mke2fs()

    kernel_name = target_config.resolve_kernel(kernel)

    # MOFED variant: ensure per-kernel kmod RPMs exist (auto-build if
    # not).  Their hash folds into the image hash so changing kernel or
    # mofed_version invalidates the image.
    from .target_config import DEFAULT_VARIANT

    mofed_kmods_dir: Path | None = None
    mofed_kmods_hash_input: bytes = b""
    if target_config.variant_name != DEFAULT_VARIANT and target_config.variant(
        target_config.variant_name
    ).params.get("mofed_version"):
        from .mofed_kmod_build import (
            build_mofed_kmods,
        )
        from .mofed_kmod_build import (
            is_stale as _mofed_is_stale,
        )
        from .mofed_kmod_build import (
            mofed_kmod_dir as _mofed_kmod_dir,
        )

        mofed_kmods_dir = _mofed_kmod_dir(target_config, kernel)
        if (
            force
            or _mofed_is_stale(target_config, kernel)
            or not any(mofed_kmods_dir.glob("*.rpm"))
        ):
            log.info("MOFED kmods missing or stale -- building first...")
            mofed_kmods_dir = build_mofed_kmods(
                target_config,
                kernel=kernel,
                force=force,
            )
        mofed_kmods_hash_input = mofed_kmods_hash(mofed_kmods_dir)

    lustre_staging: Path | None = None
    lustre_hash_input: bytes = b""
    if with_lustre is not None:
        from .lustre_build import staging_path as _staging_path

        lustre_tree = Path(with_lustre).resolve()
        lustre_staging = _staging_path(
            lustre_tree,
            target_config.name,
            arch=target_config.arch,
            kernel=kernel_name,
            variant=target_config.variant_name,
        )
        if not lustre_staging.is_dir() or not any(lustre_staging.rglob("*.ko")):
            raise FileNotFoundError(
                f"No Lustre staging at {lustre_staging} -- "
                f"run: ltvm build lustre {target_config.name} "
                f"--kernel {kernel_name} --lustre-tree {lustre_tree}"
            )
        from .lustre_build import read_staging_meta, staging_fits_vmlinux

        if not staging_fits_vmlinux(
            read_staging_meta(lustre_staging) or {},
            target_config.kernel_output_dir(kernel=kernel) / "build-tree",
        ):
            raise FileNotFoundError(
                f"The Lustre staging at {lustre_staging} was built against "
                f"another build of this kernel -- run: ltvm build lustre "
                f"{target_config.name} --kernel {kernel_name} --lustre-tree "
                f"{lustre_tree}"
            )
        lustre_hash_input = _lustre_staging_hash_input(lustre_staging)

    combined_extra_hash = lustre_hash_input + mofed_kmods_hash_input
    out_dir = target_config.image_output_dir(kernel)
    if not force and not target_config.is_stale(
        "image", kernel=kernel, extra_hash=combined_extra_hash
    ):
        current = current_image(out_dir)
        if current is not None:
            log.info(
                "Image for %s (kernel=%s) is up to date, skipping (use force=True to rebuild)",
                target_config.name,
                kernel_name,
            )
            return current

    target_config.note_build_inputs(
        "image", kernel=kernel, extra_hash=combined_extra_hash
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.monotonic()

    # ── Step 1: Build container image (+ variant overlay) ──
    superseded = Superseded()
    tag = _build_base_layers(target_config, out_dir, superseded)

    mofed_rpms: list[str] | None = None
    shmrdma_kmod = False
    p2pmem_kmod = False

    # ── Step 1b: Add kernel modules + Lustre via a second Dockerfile stage ──
    # resolve_kernel never raises -- it returns the short name if no
    # built directory exists yet.  The actual "no kernel built yet"
    # case is detected below by checking has_modules / has_lustre.
    final_tag = tag

    if kernel_name is not None:
        kdir = target_config.output_dir / "kernels" / kernel_name
        modules_dir = kdir / "modules"
        # Read the exact kernel release string the modules were built for
        # so the injected `depmod -a <kver>` is deterministic instead of
        # globbing /lib/modules.
        kver_file = (
            kdir / "build-tree" / "include" / "config" / "kernel.release"
        )
        kver = kver_file.read_text().strip() if kver_file.exists() else None
        # Lustre staging now lives per-tree under <lustre_tree>/.ltvm-staging,
        # so build_image can no longer auto-inject Lustre from a global
        # location it owns.  Maintainers who want to bake Lustre into the
        # image should run `ltvm build lustre` then deploy via
        # `ltvm deploy-lustre --build`, or rely on `ltvm fetch` which carries
        # prebuilt Lustre in the package via lustre-artifacts/.  We keep
        # injecting kernel modules because those live deterministically
        # next to the kernel build output, not in a per-user tree.
        has_modules = (modules_dir / "lib" / "modules").is_dir()

        # has_modules gates the whole second-stage inject block below:
        # the Lustre payload, the /etc/ltvm-image.json identity stamp
        # and the baked kdump kernel all ride along with it.  So when
        # the kernel dir has no modules/ (a failed or half-cleaned
        # kernel build) the build used to *succeed*, quietly emitting a
        # rootfs with no kernel modules, no stamp and no Lustre -- and
        # then write meta.json claiming with_lustre=<path> and a
        # lustre_version read from the staging tree rather than the
        # image.  The pre-check above validates the Lustre side; this
        # is the kernel side of the same contract.
        if not has_modules:
            raise FileNotFoundError(
                f"No kernel modules at {modules_dir / 'lib' / 'modules'} -- "
                f"the kernel build for {target_config.name} "
                f"(kernel={kernel_name}) is missing or incomplete.\n"
                f"  run: ltvm build kernel {target_config.name} "
                f"--kernel {kernel_name} --force"
            )

        if has_modules:
            # Build a context dir with the files to inject
            inject_dir = out_dir / "_inject"
            if inject_dir.exists():
                shutil.rmtree(inject_dir)
            inject_dir.mkdir()

            # Write a tiny Dockerfile
            lines = [f"FROM {tag}"]
            if has_modules:
                log.info("Including kernel modules")
                # Copy modules into inject context, clean symlinks.
                # On macOS we then re-archive into modules.tar.gz to
                # dodge the podman virtiofs listxattr ENOMEM bug (see
                # _stage_subtree).  We can't share _stage_subtree here
                # because we need the build/source symlink filter.
                mod_dest = inject_dir / "modules"
                shutil.copytree(
                    str(modules_dir / "lib" / "modules"),
                    str(mod_dest),
                    symlinks=False,
                    ignore=shutil.ignore_patterns("build", "source"),
                )
                if _is_macos_build_host():
                    archive = inject_dir / "modules.tar.gz"
                    # See _stage_subtree: tar from inside the dir so
                    # ADD lands the contents directly at the target,
                    # and COPYFILE_DISABLE=1 keeps BSD tar from
                    # emitting AppleDouble ._* sidecars.
                    # --uid/--gid 0 --numeric-owner: force root ownership
                    # so ADD's extraction doesn't lchown to the unmapped
                    # host uid in the rootless userns (see _stage_subtree).
                    env = {**os.environ, "COPYFILE_DISABLE": "1"}
                    subprocess.run(
                        [
                            "tar",
                            "--numeric-owner",
                            "--uid",
                            "0",
                            "--gid",
                            "0",
                            "-C",
                            str(mod_dest),
                            "-czf",
                            str(archive),
                            ".",
                        ],
                        env=env,
                        check=True,
                    )
                    shutil.rmtree(mod_dest)

            kdump_lines = _kdump_inject_lines(
                kdir, inject_dir, kver, target_config.os_family
            )
            stamp_lines = _image_stamp_lines(
                target_config, inject_dir, kernel_name, kver
            )
            lustre_lines: list[str] = []
            if lustre_staging is not None:
                if not kver:
                    raise RuntimeError(
                        "--with-lustre requires a resolved kernel "
                        "release (kernel.release missing from build-tree)"
                    )
                lustre_lines = _lustre_inject_lines(
                    lustre_staging,
                    inject_dir,
                    kver,
                    target_config.os_family,
                )
            # Lustre auto-inject was here.  It looked at a global
            # staging dir and silently baked whatever was there into the
            # image.  That doesn't work in the multi-user model where
            # staging is per-tree, and was foot-gunny in single-user mode
            # too (a stale build_lustre run would silently leak into
            # every subsequent build_image).  Maintainers who need
            # baked-in Lustre should snapshot it via `ltvm package`,
            # which puts it in lustre-artifacts/ for the fetcher to use.
            mod_archive = inject_dir / "modules.tar.gz"
            mod_dir = inject_dir / "modules"
            if mod_archive.exists():
                lines.append("ADD modules.tar.gz /lib/modules/")
            elif mod_dir.is_dir() and any(mod_dir.iterdir()):
                lines.append("COPY modules/ /lib/modules/")
            # MOFED kmod RPMs (when present) install BEFORE depmod so
            # the resulting modules.dep includes mlnx-ofa_kernel kmods.
            # These provide MOFED's mlx5_core / ib_core / rdma_cm symbol
            # versions, which Lustre's ko2iblnd was linked against in
            # the build container.
            if mofed_kmods_dir is not None:
                from .mofed_kmod_build import is_stale as _kmods_stale
                from .mofed_kmod_build import kmod_dir_lock

                kmod_dest = inject_dir / "mofed-kmods"
                kmod_dest.mkdir(exist_ok=True)
                with kmod_dir_lock(mofed_kmods_dir):
                    # Another build may have failed since they were built
                    # or found fresh above.
                    if _kmods_stale(target_config, kernel):
                        raise RuntimeError(
                            f"the MOFED kmods in {mofed_kmods_dir} changed "
                            f"during the image build and are incomplete or "
                            f"out of date; run it again"
                        )
                    for rpm in mofed_kmods_dir.glob("*.rpm"):
                        shutil.copy2(rpm, kmod_dest / rpm.name)
                mofed_rpms = sorted(p.name for p in kmod_dest.iterdir())
                log.info("Including %d MOFED kmod RPMs", len(mofed_rpms))
                lines.append("COPY mofed-kmods/ /tmp/mofed-kmods/")
                # --nodeps because the kmod RPMs Require kernel-core =
                # <stock-rhel-version>, which our Lustre-patched kernel
                # doesn't provide via rpmdb.  The actual ABI match is
                # enforced by the kver we built them against.
                lines.append(
                    "RUN rpm -ivh --nodeps --force /tmp/mofed-kmods/*.rpm "
                    "&& rm -rf /tmp/mofed-kmods"
                )
            if kver:
                shm_lines = _shmrdma_lines(
                    target_config,
                    kernel,
                    kver,
                    inject_dir,
                    mofed=mofed_rpms is not None,
                )
                lines.extend(shm_lines)
                shmrdma_kmod = bool(shm_lines)
                from .shmrdma import P2PMEM_KO

                p2pmem_kmod = any(P2PMEM_KO in ln for ln in shm_lines)
                lines.append(f"RUN ldconfig && depmod -a {kver}")
            else:
                # No kernel.release file available; fall back to whatever
                # /lib/modules contains.  Sorted -V picks the highest.
                lines.append(
                    "RUN ldconfig && depmod -a "
                    "$(ls /lib/modules/ | sort -V | tail -1)"
                )
            lines.append(
                "RUN ln -sf mount.lustre /usr/sbin/mount.lustre_tgt 2>/dev/null || true"
            )
            lines.extend(kdump_lines)
            lines.extend(stamp_lines)
            lines.extend(lustre_lines)

            inject_dockerfile = inject_dir / "Dockerfile"
            inject_dockerfile.write_text("\n".join(lines) + "\n")

            # Per build: another build of this target, for another
            # kernel or artifacts dir, shares every other tag.
            final_tag = final_image_tag(tag)
            log.info("Building final image with kernel modules...")
            podman_store.build(
                _run,
                [
                    "podman",
                    "build",
                    "-t",
                    final_tag,
                    "-f",
                    str(inject_dockerfile),
                    str(inject_dir),
                ],
                capture_output=False,
            )
            # Clean up inject dir
            shutil.rmtree(inject_dir, ignore_errors=True)

    # ── Step 2: Export to ext4 ──
    # If the export fails, the injected image (when we built one)
    # would otherwise leak as a podman layer on every retry.  Wrap
    # so we can rmi it on failure.  On success it goes once the
    # package manifest below has been read from it.
    prev_image = current_image(out_dir)
    prev_meta = load_meta_safe(out_dir / "meta.json") or {}
    log.info("Exporting container to ext4 ...")
    try:
        image_path = _export_to_ext4(final_tag, out_dir)
    except BaseException:
        if final_tag != tag:
            discard(final_tag)
        raise

    elapsed = time.monotonic() - t0

    # ── Step 3: Collect metadata ──
    size_mb = image_path.stat().st_size / (1024 * 1024)
    # Query the tag that was actually exported.  Using the pre-inject
    # `tag` omitted everything the final stage installs -- notably the
    # MOFED kmod RPMs -- so meta.json's package list under-reported
    # what shipped in the image.  final_tag == tag when no second
    # stage ran.
    pkg_manifest = _get_package_manifest(final_tag, target_config.os_family)

    lustre_version: str | None = None
    if lustre_staging is not None:
        # Prefer lustre.ko: some LNet modules (ko2iblnd.ko, etc.) carry
        # a legacy baked-in MODULE_VERSION like "2.8.0 (in-kernel)" from
        # the in-tree-Lustre days, which has nothing to do with the
        # version we just built.  A blind rglob pick would hit one of
        # those first and write garbage to meta.  Walk a priority
        # list of canonical module names and use the first that yields
        # a sensible version string.
        from .paths import read_modinfo_field

        candidates = ("lustre.ko", "libcfs.ko", "obdclass.ko", "ptlrpc.ko")
        for cand in candidates:
            ko = next(lustre_staging.rglob(cand), None)
            if ko is None:
                continue
            # Not `v`: that name is bound to a Variant earlier in this
            # function, and mypy scopes a name to one type per function.
            modver = (read_modinfo_field(ko, "version") or "").strip()
            # Guard against the legacy "in-kernel" stub even if a future
            # refactor lets it leak back in under a preferred name.
            if modver and "in-kernel" not in modver:
                lustre_version = modver
                break

    # Schema: see ltvm_pkg.meta_schema.ImageMeta.
    # target/input_hash are written by TargetConfig.write_meta.
    target_config.write_meta(
        "image",
        kernel=kernel,
        extra_hash=combined_extra_hash,
        build_date=datetime.now(timezone.utc).isoformat(),
        with_lustre=str(Path(with_lustre).resolve())
        if with_lustre is not None
        else None,
        lustre_version=lustre_version,
        mofed_kmods=mofed_rpms,
        shmrdma_kmod=shmrdma_kmod,
        # its driver binds a device tagged shmrdma@IFNAME (--nic shmrdma)
        shmrdma_nic_tags=shmrdma_kmod,
        shmrdma_limits=shmrdma_kmod,
        # ltvm_p2pmem.ko, for --p2pmem
        p2pmem_kmod=p2pmem_kmod,
        shmrdma_kmod_images=_kmod_images(
            prev_meta, prev_image, image_path, shmrdma_kmod
        ),
        build_seconds=round(elapsed, 1),
        image_size_mb=round(size_mb, 1),
        packages=pkg_manifest,
        kernel_name=kernel_name,
    )

    if final_tag != tag:
        discard(final_tag)
    superseded.drop()
    freed = prune_superseded(out_dir)
    if freed:
        log.info(
            "Removed superseded image files no VM uses (%.0f MiB)",
            freed / (1024 * 1024),
        )

    log.info("Image built: %s (%.0f MiB, %.0fs)", image_path, size_mb, elapsed)
    return image_path


def _shmrdma_lines(
    target_config: TargetConfig,
    kernel: str | None,
    kver: str,
    inject_dir: Path,
    mofed: bool,
) -> list[str]:
    """Dockerfile lines baking the shmrdma guest driver into the image,
    staged in *inject_dir*; none when it is left out.

    Not over MOFED's kmods: they replace the ib_core it is built
    against.
    """
    if mofed:
        log.warning(
            "shmrdma.ko is left out of this image: MOFED's kmods replace "
            "the in-tree ib_core it is built against, so create --shmrdma "
            "will refuse it"
        )
        return []
    from .shmrdma import (
        GUEST_FILES,
        MODPROBE_CONF,
        P2PMEM_KO,
        PROVIDER_DIR,
        PROVIDER_FILES,
        SRC_DIR,
        build_kmod,
    )

    shm_ko = build_kmod(target_config, kernel, kver)
    if shm_ko is None:
        return []
    shm_dest = inject_dir / "shmrdma"
    shm_dest.mkdir(exist_ok=True)
    shutil.copy2(shm_ko, shm_dest / "shmrdma.ko")
    (shm_dest / "shmrdma.conf").write_text(MODPROBE_CONF)
    lines = [
        f"COPY shmrdma/shmrdma.ko /lib/modules/{kver}/extra/",
        "COPY shmrdma/shmrdma.conf /etc/modprobe.d/shmrdma.conf",
    ]
    p2p_ko = shm_ko.parent / P2PMEM_KO
    if p2p_ko.is_file():
        shutil.copy2(p2p_ko, shm_dest / P2PMEM_KO)
        lines.append(f"COPY shmrdma/{P2PMEM_KO} /lib/modules/{kver}/extra/")
    # rc.local runs the boot hook for fc_shmrdma=1.
    names = []
    for rel in GUEST_FILES:
        name = Path(rel).name
        shutil.copy2(SRC_DIR / rel, shm_dest / name)
        names.append(f"/usr/local/sbin/{name}")
        lines.append(f"COPY shmrdma/{name} /usr/local/sbin/{name}")
    lines.append(f"RUN chmod 0755 {' '.join(names)}")
    # The verbs provider: without it (no network, an rdma-core it does
    # not build against) the device still serves kernel users.  Its
    # sources stay, for a rebuild after the guest updates rdma-core.
    prov = shm_dest / "provider"
    prov.mkdir(exist_ok=True)
    for rel in PROVIDER_FILES:
        shutil.copy2(SRC_DIR / rel, prov / Path(rel).name)
    # Never from the layer cache: one that installed nothing (GitHub
    # unreachable) would stay so.  It follows this kernel's module, so
    # no other image shares the layer anyway.
    lines += [
        f"COPY shmrdma/provider {PROVIDER_DIR}",
        f"RUN : build {time.time_ns()}; "
        f"bash {PROVIDER_DIR}/build-provider.sh {PROVIDER_DIR} || "
        "echo 'shmrdma provider: not installed; the device serves kernel "
        "users only'",
    ]
    return lines


def _compute_image_size_mb_from_tar(tarball: Path) -> int:
    """Return the ext4 image size (MiB) needed to hold *tarball*.

    The uncompressed tar payload is a tight upper bound on rootfs
    bytes.  We add a 20% fudge for ext4 metadata (inode tables,
    journal, group descriptors), tack on a 128 MiB headroom for small
    trees, and clamp up to a 512 MiB floor.  resize2fs -M then shrinks
    whatever we over-allocate back to minimum.
    """
    tar_bytes = tarball.stat().st_size
    mb = (
        int(tar_bytes * _IMAGE_SIZE_FUDGE / (1024 * 1024))
        + _IMAGE_SIZE_HEADROOM_MB
    )
    return max(mb, _IMAGE_SIZE_FLOOR_MB)


def _kmod_images(
    prev_meta: dict[str, Any],
    prev_image: Path | None,
    image_path: Path,
    has_kmod: bool,
) -> dict[str, bool]:
    """Which image files in the directory have shmrdma.ko, by file name.

    VMs keep the versioned image they were created on, so the newest
    build's ``shmrdma_kmod`` does not describe theirs.
    """
    out_dir = image_path.parent
    known = prev_meta.get("shmrdma_kmod_images")
    names = {
        k: bool(v)
        for k, v in (known.items() if isinstance(known, dict) else ())
        if (out_dir / k).is_file()
    }
    if prev_image is not None and "shmrdma_kmod" in prev_meta:
        names.setdefault(prev_image.name, bool(prev_meta["shmrdma_kmod"]))
    names[image_path.name] = has_kmod
    return names


# Run in the finished image: every path's SELinux label under the
# image's own policy, as "path\0label\0" records, or nothing when the
# image does not turn SELinux on (or cannot look labels up, and so
# relabels at first boot).  The same lookup restorecon makes.
_SELINUX_LABELS_SH = """\
[ -r /etc/selinux/config ] && . /etc/selinux/config
case "$SELINUX" in enforcing|permissive) ;; *) exit 0 ;; esac
[ -r "/etc/selinux/$SELINUXTYPE/contexts/files/file_contexts" ] || exit 0
python3 -c "import selinux" 2>/dev/null || exit 0
exec python3 -c "$1"
"""
_SELINUX_LABELS_PY = """\
import os, sys
import selinux
h = selinux.selabel_open(selinux.SELABEL_CTX_FILE, None, 0)
out = sys.stdout.buffer
def emit(p):
    try:
        ctx = selinux.selabel_lookup_raw(h, p, os.lstat(p).st_mode)[1]
    except OSError:
        return
    if ctx:
        out.write(p.encode() + b"\\0" + ctx.encode() + b"\\0")
emit("/")
for top in sorted(os.listdir("/")):
    p = "/" + top
    emit(p)
    if p in ("/proc", "/sys", "/dev") or os.path.islink(p):
        continue
    for root, dirs, files in os.walk(p):
        for name in dirs + files:
            emit(os.path.join(root, name))
for p in ("/dev/pts", "/dev/shm", "/dev/mqueue"):
    emit(p)
"""
# Run under the extract's fakeroot, which keeps the labels for mke2fs -d
# to write into the image.  The image is labelled, so its first boot
# need not relabel it.
_SELINUX_APPLY_PY = """\
import os, sys
root, path = sys.argv[1].encode(), sys.argv[2]
with open(path, "rb") as f:
    data = f.read().split(b"\\0")
for p, ctx in zip(data[0::2], data[1::2]):
    try:
        os.setxattr(
            root + p, "security.selinux", ctx + b"\\0", follow_symlinks=False
        )
    except FileNotFoundError:
        pass
try:
    os.unlink(root + b"/.autorelabel")
except FileNotFoundError:
    pass
"""


def _selinux_labels(container_tag: str, dest: Path) -> Path | None:
    """Write *container_tag*'s SELinux label map to *dest*: None when
    the image leaves SELinux off, as every image but a selinux
    variant's does."""
    with dest.open("wb") as fp:
        r = subprocess.run(
            [
                "podman",
                "run",
                "--rm",
                "--network=none",
                container_tag,
                "sh",
                "-c",
                _SELINUX_LABELS_SH,
                "sh",
                _SELINUX_LABELS_PY,
            ],
            stdout=fp,
            stderr=subprocess.PIPE,
        )
    if r.returncode != 0:
        raise RuntimeError(
            f"could not read the SELinux labels of {container_tag} "
            f"(rc={r.returncode}): "
            f"{r.stderr.decode(errors='replace').strip()}"
        )
    if dest.stat().st_size == 0:
        dest.unlink()
        return None
    return dest


def _export_to_ext4(
    container_tag: str,
    out_dir: Path,
) -> Path:
    """Export a container image to a new ext4 image in *out_dir*, rootless.

    The image is installed under a versioned name and made current
    (image_store); the path returned is the versioned one.

    1. podman create + podman export to a tarball
    2. fakeroot tar -x into a tmpdir (preserves uid=0 on-disk)
    3. fakeroot mke2fs -d <tmpdir> -E root_owner=0:0 into a sized image
    4. e2fsck + resize2fs -M to shrink

    Runs entirely as the invoking user -- no mount/losetup needed.
    fakeroot wraps tar+mke2fs so the extracted tree records uid=0 (via
    LD_PRELOAD) and mke2fs -d reads those faked stats when populating
    the image; -E root_owner=0:0 additionally pins the root inode.
    """
    container_id: str | None = None
    tmpdir: str | None = None
    tmpfile: str | None = None

    try:
        result = _run(["podman", "create", container_tag])
        container_id = result.stdout.strip()
        log.info("Container: %s", container_id[:12])

        tmpdir = tempfile.mkdtemp(prefix="ltvm-rootfs-")
        rootfs = Path(tmpdir) / "rootfs"
        rootfs.mkdir()
        tarball = Path(tmpdir) / "rootfs.tar"

        out_dir.mkdir(parents=True, exist_ok=True)
        tmp_f = tempfile.NamedTemporaryFile(
            suffix=".ext4",
            prefix="ltvm-image-",
            dir=str(out_dir),
            delete=False,
        )
        tmpfile = tmp_f.name
        tmp_f.close()

        log.info("Exporting container filesystem to tarball...")
        with tarball.open("wb") as fp:
            subprocess.run(
                ["podman", "export", container_id],
                stdout=fp,
                check=True,
            )

        log.info("Extracting rootfs tarball...")
        # tar --exclude=dev/* skips device nodes we can't mknod as user;
        # we recreate the pseudo-fs mountpoints dev/{pts,shm,mqueue}.
        # `chmod -R u+rX` heals unreadable files left by container
        # post-install scripts (gshadow lands as 0000) so mke2fs -d can
        # ingest them.  Earlier we used `find ! -readable -exec chmod
        # u+r` but BSD find on macOS doesn't have -readable, so the
        # find call errored out and the chmod never ran -- mke2fs then
        # tripped on gshadow.  `chmod -R u+rX` is portable: u+r adds
        # user-read on every entry; the capital X adds user-execute
        # only on directories (and on files that already have any
        # exec bit), so we don't accidentally mark plain data files
        # executable.
        #
        # The macOS and Linux branches below each build their own
        # variant of that script; the notes above apply to both.
        # -O ^metadata_csum,^dir_index in each works around two
        # distinct e2fsprogs 1.46.5 bugs in `mke2fs -d`; both are
        # re-enabled via tune2fs + e2fsck -D after the populate, so the
        # final image has htree and checksums like a normal ext4 fs.
        size_mb = _compute_image_size_mb_from_tar(tarball)
        if _is_macos_build_host():
            # fakeroot's DYLD interposition does not survive
            # `bash -c <script>` on macOS Sonoma -- SIP strips DYLD_*
            # vars when re-exec'ing through any system-protected
            # binary, and brew bash forks lose them too.  The result is
            # mke2fs -d sees the actual host uid/gid (501:20) and
            # writes them into every inode, which trips sshd's
            # "/usr/share/empty.sshd must be owned by root" check at
            # first boot.  Run the whole extract+mke2fs flow inside a
            # Linux container instead, where the process runs as real
            # uid 0 and mke2fs -d records uid 0 directly -- no
            # fakeroot needed.
            #
            # We can't use a host-volume mount: podman machine on macOS
            # serves them via virtiofs, which delegates permission
            # checks back to the host UID, so container-root can't
            # write into 0000-mode dirs that tar extracts (Rocky's
            # /usr/tmp, /var/run etc. have such perms).  Instead we
            # stream the tarball in via stdin and the resulting ext4
            # back out via stdout, keeping all the rootfs work inside
            # the container's native overlay storage.  The worker is
            # the same image we just built (it ships e2fsprogs since
            # we're building a server target), so no extra image pull.
            in_container_script = (
                "set -e; "
                "cat > /tmp/rootfs.tar; "
                "ROOTFS=/tmp/rootfs; "
                "mkdir -p $ROOTFS; "
                "tar -C $ROOTFS -xpf /tmp/rootfs.tar --exclude=dev/*; "
                "mkdir -p $ROOTFS/dev/pts $ROOTFS/dev/shm "
                "$ROOTFS/dev/mqueue; "
                "chmod -R u+rX $ROOTFS; "
                "mke2fs -t ext4 -b 4096 -L rootfs -E root_owner=0:0 "
                "-O ^metadata_csum,^dir_index "
                f"-d $ROOTFS /tmp/out.ext4 {size_mb}M >&2; "
                "cat /tmp/out.ext4"
            )
            with open(str(tarball), "rb") as fin, open(tmpfile, "wb") as fout:
                # The worker runs in the podman machine, beyond a signal
                # to this process group: the wrapper removes it.  Any
                # nonzero exit fails, a cleanup EOF included, since the
                # image it streamed may be short.
                worker = [
                    "podman",
                    "run",
                    "--rm",
                    "-i",
                    container_tag,
                    "bash",
                    "-c",
                    in_container_script,
                ]
                r = run_podman_with_cleanup(worker, stdin=fin, stdout=fout)
                if r.returncode != 0:
                    raise subprocess.CalledProcessError(r.returncode, worker)
        else:
            # Linux host: run with fakeroot directly.  An image with
            # SELinux on is labelled here, under the same fakeroot, so
            # mke2fs -d writes the labels (macOS images relabel at first
            # boot instead).
            labels = _selinux_labels(
                container_tag, Path(tmpdir) / "selinux-labels"
            )
            label_step = ""
            if labels is not None:
                log.info("Labelling the rootfs for SELinux...")
                label_step = (
                    f"{shlex.quote(sys.executable)} -c "
                    f"{shlex.quote(_SELINUX_APPLY_PY)} "
                    f"{shlex.quote(str(rootfs))} "
                    f"{shlex.quote(str(labels))}; "
                )
            host_extract_script = (
                f"set -e; "
                f"tar -C {shlex.quote(str(rootfs))} -xpf "
                f"{shlex.quote(str(tarball))} --exclude=dev/*; "
                f"mkdir -p {shlex.quote(str(rootfs))}/dev/pts "
                f"{shlex.quote(str(rootfs))}/dev/shm "
                f"{shlex.quote(str(rootfs))}/dev/mqueue; "
                f"chmod -R u+rX {shlex.quote(str(rootfs))}; "
                f"{label_step}"
                f"{shlex.quote(_e2fs('mke2fs'))} -t ext4 -b 4096 "
                f"-L rootfs -E root_owner=0:0 "
                f"-O ^metadata_csum,^dir_index "
                f"-d {shlex.quote(str(rootfs))} "
                f"{shlex.quote(tmpfile)} {size_mb}M"
            )
            _run(
                ["fakeroot", "bash", "-c", host_extract_script],
                capture_output=False,
            )

        subprocess.run(
            ["podman", "rm", "-f", container_id], capture_output=True
        )
        container_id = None

        r_fsck = subprocess.run(
            [_e2fs("e2fsck"), "-fy", tmpfile], capture_output=True
        )
        # e2fsck exit codes: 0 = clean, 1 = errors corrected (both OK),
        # 2+ = errors remain or operational failure.
        if r_fsck.returncode > 1:
            raise RuntimeError(
                f"e2fsck failed (rc={r_fsck.returncode}): "
                f"{r_fsck.stderr.decode(errors='replace').strip()}"
            )
        _run([_e2fs("resize2fs"), "-M", tmpfile])
        # Re-enable metadata_csum and dir_index that were skipped during
        # populate to work around e2fsprogs 1.46.5 bugs.  e2fsck -D
        # rebuilds htree indexes over the linear dirs we just wrote.
        _run([_e2fs("tune2fs"), "-O", "metadata_csum,dir_index", tmpfile])
        # Check this one too.  It is the pass that actually builds the
        # htree indexes and checksums tune2fs just enabled, and it runs
        # on a filesystem resize2fs -M has already shrunk to minimum --
        # so `-D`'s directory rebuild can genuinely run out of free
        # blocks.  Discarding the status shipped a filesystem with the
        # feature flags set and the reorganisation half-done as a good
        # image.  Same 0/1-are-fine convention as the check above.
        r_fsck2 = subprocess.run(
            [_e2fs("e2fsck"), "-fyD", tmpfile], capture_output=True
        )
        if r_fsck2.returncode > 1:
            raise RuntimeError(
                f"e2fsck -D failed (rc={r_fsck2.returncode}) after "
                f"re-enabling metadata_csum/dir_index: "
                f"{r_fsck2.stderr.decode(errors='replace').strip()}"
            )

        # A VM's QEMU, running as whoever created it, opens this as its
        # read-only backing file.
        os.chmod(tmpfile, 0o644)
        image_path = install_image(Path(tmpfile), out_dir)
        tmpfile = None

        return image_path

    finally:
        if container_id:
            subprocess.run(
                ["podman", "rm", "-f", container_id], capture_output=True
            )
        if tmpdir and os.path.exists(tmpdir):
            shutil.rmtree(tmpdir, ignore_errors=True)
        if tmpfile and os.path.exists(tmpfile):
            os.unlink(tmpfile)


def _get_package_manifest(
    container_tag: str, os_family: str = "rhel"
) -> list[str]:
    """Get installed package list from the container image."""
    if os_family == "debian":
        result = _run(
            [
                "podman",
                "run",
                "--rm",
                container_tag,
                "dpkg-query",
                "-W",
                "-f",
                "${Package} ${Version} ${Architecture}\n",
            ]
        )
    else:
        result = _run(
            [
                "podman",
                "run",
                "--rm",
                container_tag,
                "rpm",
                "-qa",
                "--queryformat",
                "%{NAME}-%{VERSION}-%{RELEASE}.%{ARCH}\\n",
            ]
        )
    packages = sorted(result.stdout.strip().splitlines())
    return packages


# The image's extra bytes -- baked Lustre or MOFED kmods -- are what
# status cannot reconstruct.  Every other component is fair game.
_IMAGE_UNCHECKABLE = ("extra-inputs",)


def _stale_by_components(
    target_config: TargetConfig,
    meta: dict[str, Any],
    kernel: str | None,
    variant_name: str,
) -> bool | None:
    """Staleness from the per-input digests alone, or None if unknown.

    True when a recomputable input has moved since the image was built,
    None when they all match (the unanswerable extra bytes could still
    differ) or when the image predates these digests.

    Without this an image baked with Lustre was never stale in any
    circumstance: one built before a packages-os.txt change kept being
    handed to every new VM, with `build status` saying only "built (?)"
    and nothing pointing at the package the VMs were missing.
    """
    from .target_config import generation_mismatch

    if generation_mismatch(meta):
        return True
    stored = meta.get("input_components")
    if not isinstance(stored, dict) or not stored:
        return None
    try:
        current = target_config.input_components(
            "image", kernel=kernel, variant=variant_name
        )
    except Exception as e:  # noqa: BLE001
        # Staleness reporting must never be what breaks `build status`.
        log.debug("cannot recompute image components: %s", e)
        return None
    for name, digest in current.items():
        if name in _IMAGE_UNCHECKABLE:
            continue
        if name not in stored or stored[name] != digest:
            return True
    for name in stored:
        if name not in _IMAGE_UNCHECKABLE and name not in current:
            return True
    return None


def image_status(
    target_config: TargetConfig,
    kernel: str | None = None,
    variant: str | None = None,
) -> dict[str, bool | str | float | None]:
    """Return status dict for the target's image artifact for a kernel.

    ``variant`` defaults to the variant this TargetConfig is bound to;
    pass an explicit name to inspect a sibling variant's image without
    constructing a second TargetConfig.

    Keys:
        built: bool -- whether an image exists
        build_date: str or None -- ISO timestamp
        stale: bool -- whether inputs have changed
        size_mb: float or None -- image file size
        path: str or None -- path to the current image file
        kernel: str -- resolved kernel name this image is paired with
        variant: str -- variant name this image belongs to
    """

    variant_name = target_config.variant_name if variant is None else variant
    kernel_name = target_config.resolve_kernel(kernel)
    out_dir = target_config.image_output_dir(kernel, variant=variant_name)
    image_path = current_image(out_dir)
    meta_path = out_dir / "meta.json"

    if image_path is None:
        return {
            "built": False,
            "build_date": None,
            "stale": True,
            "size_mb": None,
            "path": None,
            "kernel": kernel_name,
            "variant": variant_name,
        }

    meta = load_meta_safe(meta_path) or {}

    size_mb = image_path.stat().st_size / (1024 * 1024)
    # build_image folds Lustre staging bytes (and MOFED kmod RPMs) into
    # the persisted input_hash via extra_hash.  Status can't recompute
    # those without the Lustre tree / kmod context on hand, so the hash
    # as a whole can't answer for such an image -- recomputing without
    # the extra bytes would report every one of them as permanently
    # stale.  The per-input digests still answer for every *other*
    # input, so consult those before giving up: a moved package list or
    # Dockerfile is a definite "stale" even here.  Only when they all
    # match do we fall back to the tristate kernel_status uses
    # (built=True, stale=None).
    stale: bool | None
    if meta.get("with_lustre") or meta.get("mofed_kmods"):
        stale = _stale_by_components(target_config, meta, kernel, variant_name)
    else:
        stale = target_config.is_stale(
            "image", kernel=kernel, variant=variant_name
        )

    return {
        "built": True,
        "build_date": meta.get("build_date"),
        "stale": stale,
        "size_mb": round(size_mb, 1),
        "path": str(image_path),
        "kernel": kernel_name,
        "variant": variant_name,
        # Named individually rather than **meta: an image's meta carries
        # its whole rpm list, which nothing downstream of status wants.
        # Without this `build status --why` could never explain an image,
        # reporting every one as built before digests were recorded.
        "input_components": meta.get("input_components"),
        "build_generation": meta.get("build_generation"),
    }
