"""Build subcommands: container / kernel / image / lustre / mofed-kmods,
plus `build shell`, `build status`, and `clean`.

Helpers shared across submodules (_resolve_lustre_tree,
_gate_lustre_validation, _do_build_container) live here; other
submodules reach them via ``ltvm_pkg.cli.<name>`` so that tests
patching those attributes on ``ltvm_pkg.cli`` affect every caller
(including cmd_* in this file), matching pre-split behavior.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ltvm_pkg import build_budget
from ltvm_pkg.artifact_lock import uses_artifacts, using
from ltvm_pkg.cli.check import add_check_parser
from ltvm_pkg.cli.release import add_release_parser
from ltvm_pkg.cli.shared_args import (
    ParentParsers,
    Subparsers,
    _add_target_arg,
    add_force_removal_arg,
)
from ltvm_pkg.cli.util import (
    EXIT_ERROR,
    EXIT_OK,
    IMAGE_UNKNOWN,
    KERNEL_UNKNOWN,
    StepTimer,
    _artifact_label,
    _cli_attr,
    _container_status,
    _error,
    _load_target,
    _load_target_args,
    _output,
    _print_target_header,
    _stdout_to_stderr,
    has_recorded_components,
    resolve_arch,
    staleness_reasons,
)
from ltvm_pkg.host_setup import (
    PodmanMachineError,
    check_podman_machine_macos,
    hold_podman_usage,
    is_macos,
    podman_idle_lock,
    podman_idle_stop_delay,
    podman_usage_lock,
    schedule_idle_stop,
    should_stop_podman_machine_macos,
    stop_podman_machine_macos,
)
from ltvm_pkg.image_build import image_status
from ltvm_pkg.image_store import current_image
from ltvm_pkg.kernel_build import kernel_status
from ltvm_pkg.lustre_build import staging_path
from ltvm_pkg.paths import dir_size_bytes, format_bytes
from ltvm_pkg.release_package import load_saved_container
from ltvm_pkg.target_config import LustreMode, TargetConfig

# A kernel build writes its debug-info objects into podman's storage,
# then a ~4 GiB artifact; an image build its rootfs three times over
# (tarball, tree, ext4).
LOW_DISK_BYTES = 30 * 1024**3


def _warn_low_disk(check_store: bool = True) -> None:
    """Warn when the artifacts or podman filesystem is nearly full.

    A build that runs out of space fails late, deep in make or
    podman, with nothing pointing at the cause.  Finding podman's
    store takes a second of `podman info`; *check_store* False skips
    it for builds that write next to nothing there.
    """
    from ltvm_pkg.release_build import podman_store
    from ltvm_pkg.target_config import ARTIFACTS_DIR

    store = podman_store() if check_store else None
    roots = [ARTIFACTS_DIR] + ([store] if store else [])
    seen: set[int] = set()
    for root in roots:
        p = root
        while not p.exists() and p != p.parent:
            p = p.parent
        try:
            dev = p.stat().st_dev
            free = shutil.disk_usage(p).free
        except OSError:
            continue
        if dev in seen:
            continue
        seen.add(dev)
        if free < LOW_DISK_BYTES:
            print(
                f"WARNING: only {free / 1024**3:.1f} GiB free on the "
                f"filesystem holding {root}; a kernel or image build may "
                f"run out.  `ltvm clean` lists what can go.",
                file=sys.stderr,
            )


def _preflight_podman(use_json: bool, check_store: bool = True) -> int | None:
    """Check podman is usable; return an error code if not, else None.

    A Lustre build or a build shell writes into the tree, not into
    podman's store, so those pass *check_store* False.
    """
    try:
        with _stdout_to_stderr(use_json):
            check_podman_machine_macos()
    except PodmanMachineError as e:
        return _error(str(e), use_json)
    _warn_low_disk(check_store)
    return None


def _preflight_container(tc: TargetConfig, use_json: bool) -> int | None:
    """Return an error code if the build container is unusable, else None.

    Keeps downstream commands from burning time on SRPM downloads / Lustre
    tree parsing before discovering that podman will fail at `run`.  Build
    containers run at the host architecture even when they cross-compile for
    a different target, so a fetched container tagged for the target may be
    present but still be impossible to run locally.
    """
    from ltvm_pkg.cross_compile import normalize_arch
    from ltvm_pkg.target_config import DEFAULT_VARIANT

    tag = tc.container_tag
    command = f"ltvm build container {tc.name} --arch {tc.arch}"
    variant = tc.container_variant()
    if variant != DEFAULT_VARIANT:
        command += f" --variant {variant}"

    def inspect() -> subprocess.CompletedProcess[str]:
        # Fails for a missing image, so it doubles as `image exists`.
        return subprocess.run(
            [
                "podman",
                "image",
                "inspect",
                "--format",
                "{{.Architecture}}",
                tag,
            ],
            capture_output=True,
            text=True,
        )

    try:
        inspected = inspect()
        if inspected.returncode != 0 and load_saved_container(tc):
            inspected = inspect()
    except FileNotFoundError:
        return _error(
            "podman not found",
            use_json,
            hint="install podman or run `ltvm install` to set up the host",
        )
    if inspected.returncode != 0:
        return _error(
            f"build container {tag} not found",
            use_json,
            hint=f"Run: {command}",
        )

    actual_arch = inspected.stdout.strip()
    if not actual_arch:
        return _error(
            f"could not determine architecture for build container {tag}",
            use_json,
            hint=f"Rebuild it: {command}",
        )

    host_arch = normalize_arch(platform.machine())
    actual_arch = normalize_arch(actual_arch)
    if actual_arch != host_arch:
        return _error(
            f"build container {tag} is {actual_arch}, but this host is "
            f"{host_arch}",
            use_json,
            hint=(
                "Build containers must run natively even for cross builds. "
                f"Rebuild it: {command}"
            ),
        )
    return None


@dataclass
class _AutostopHandle:
    """Mutable flag yielded by :func:`_podman_machine_autostop`.

    Callers set ``success = True`` on the happy path so the context
    manager knows to stop the podman machine.  Any other outcome --
    exception OR an error return code -- leaves ``success`` False and
    the machine keeps running so the user can retry without a cold
    start.
    """

    success: bool = False


@contextlib.contextmanager
def _podman_machine_autostop() -> Iterator[_AutostopHandle]:
    """On macOS, stop the podman machine once idle after a successful block.

    By default the stop comes LTVM_PODMAN_IDLE_STOP seconds (1800) after
    the last ltvm used podman, from a detached waiter; 0 stops it here,
    as soon as no other ltvm holds the usage lock.

    The caller gets an :class:`_AutostopHandle` and must set
    ``handle.success = True`` before returning an OK exit code.  On any
    other outcome (exception OR unset success), the machine is left
    running so retries are fast.  No-op on non-macOS; bails out quietly
    if the podman-ps query fails or any non-ltvm container is running.
    """
    handle = _AutostopHandle()
    if not is_macos():
        yield handle
        return
    # Hold the shared usage lock (the preflight normally took it
    # already) so a concurrent ltvm invocation's auto-stop can't stop
    # the machine mid-build: in-flight `podman build`/pulls have no
    # running container for the podman-ps guard to see.
    hold_podman_usage()
    yield handle
    if not handle.success:
        return
    # LTVM_PODMAN_AUTOSTOP=0 keeps the machine up between builds: a
    # start costs ~10 s and the machine's page cache, which is most of
    # an incremental build's time.
    if os.environ.get("LTVM_PODMAN_AUTOSTOP") == "0":
        return
    try:
        # After LTVM_PODMAN_IDLE_STOP seconds unused (default 30 min),
        # not now: the next build is usually minutes away.
        if podman_idle_stop_delay() > 0:
            schedule_idle_stop()
            return
        # Exclusive through the stop, so no other ltvm can find the
        # machine running between the check and the stop.
        with podman_idle_lock() as idle:
            if idle and should_stop_podman_machine_macos():
                stop_podman_machine_macos()
    except Exception:
        pass


def _resolve_lustre_tree(
    arg_value: str | None,
) -> tuple[Path | None, str | None]:
    """Resolve --lustre-tree, defaulting to cwd.

    Returns (Path, error_string).  error_string is None on success.
    """
    from ltvm_pkg.lustre_tree import kp_root

    p = Path(arg_value).resolve() if arg_value else Path.cwd()
    if not p.is_dir():
        return None, f"Not a directory: {p}"
    kp = kp_root(p)
    if not kp.is_dir():
        return None, (
            f"{p} does not look like a Lustre tree (no lustre/kernel_patches/)"
        )
    return p, None


# ------------------------------------------------------------------
# Subcommand: build-all
# ------------------------------------------------------------------


@uses_artifacts("target_config")
def _do_build_container(target_config: TargetConfig) -> str:
    """Run podman build for the build container and write meta.

    Delegates to kernel_build._ensure_container_image so the podman
    invocation lives in exactly one place.
    """
    import tempfile

    from ltvm_pkg.kernel_build import _ensure_container_image

    with tempfile.TemporaryDirectory(prefix="ltvm-iid-") as td:
        iidfile = Path(td) / "iid"
        tag = _ensure_container_image(target_config, iidfile=iidfile)
        try:
            image_id = iidfile.read_text().strip().removeprefix("sha256:")
        except OSError:
            image_id = ""
    # Schema: see ltvm_pkg.meta_schema.ContainerMeta.
    # target/input_hash are written by TargetConfig.write_meta.  The
    # image id, from the build itself, is what publish checks the tag
    # still names: every checkout of this user shares the tag.
    if image_id:
        target_config.write_meta("container", image_tag=tag, image_id=image_id)
    else:
        print(
            f"warning: podman build wrote no image id for {tag}; "
            f"publishing this container will be refused",
            file=sys.stderr,
        )
        target_config.write_meta("container", image_tag=tag)
    return tag


def _cross_arch_warning(host: str, target: str) -> str:
    """Banner shown for cross-arch builds.

    Lists the build-tools artifacts that ``targets/common/build-tools.sh``
    skips on cross-compile so a user invoking ``ltvm build all --arch
    <other>`` knows what won't be in the resulting image.  If a tool here
    grows cross support (e.g. someone adds a cross openmpi bundle), drop
    it from this list.

    The aarch64 -> x86_64 direction additionally gets an EXPERIMENTAL
    label: artifacts build cleanly but booting them on the Mac requires
    TCG emulation (no nested virt for x86_64 on Apple Silicon HVF), which
    is slow (~10x) and surfaces guest issues that don't appear under
    KVM.  Native aarch64 -> x86_64 cross-builds on a Linux x86 host are
    not affected.
    """
    skipped = [
        "ior, mdtest -- depend on MPI; no cross-arch openmpi in the "
        "build container",
        "iozone -- linux-AMD64 Makefile mishandles cross gcc",
        "drgn -- target-arch Python C extensions can't be cross-built "
        "without a target Python toolchain",
    ]
    bullets = "\n".join(f"  - {s}" for s in skipped)
    lines = [
        "",
        f"!!  Cross-compiling: host={host} target={target}",
        "!!  These VM-image tools will be missing from the resulting image:",
        bullets,
        "!!  Install them inside the VM via dnf if needed at test time.",
    ]
    if host in ("aarch64", "arm64") and target == "x86_64":
        lines += [
            "",
            "!!  EXPERIMENTAL: aarch64 -> x86_64 path.  Artifacts build "
            "fine, but",
            "!!  booting them needs QEMU TCG emulation (Apple Silicon "
            "HVF can't",
            "!!  run x86_64 guests).  Expect ~10x slower boot, longer "
            "SSH waits",
            "!!  (LTVM_SSH_TIMEOUT=600 recommended), and occasional guest-side",
            "!!  oddities that don't appear under KVM.  Use the native aarch64",
            "!!  path for routine work.",
        ]
    return "\n".join(lines) + "\n"


def cmd_build_all(args: argparse.Namespace) -> int:
    """Build container + kernel + Lustre + image for a target.

    "all" means all four cacheable artifacts.  The Lustre staging
    is snapshotted into ``artifacts/.../kernels/<kver>/lustre-artifacts/``
    so ``ltvm target publish`` runs tree-free.
    """
    use_json = args.json
    tc, err = _load_target_args(args, use_json)
    if err is not None:
        return err
    assert tc is not None

    err = _preflight_podman(use_json)
    if err is not None:
        return err

    with _podman_machine_autostop() as autostop, ExitStack() as held:
        rc = _cmd_build_all_body(args, tc, use_json, held)
        if rc == EXIT_OK:
            autostop.success = True
        return rc


def _cmd_build_all_body(
    args: argparse.Namespace,
    tc: TargetConfig,
    use_json: bool,
    held: ExitStack,
) -> int:
    lustre_tree, err_msg = _cli_attr("_resolve_lustre_tree")(args.lustre_tree)
    if err_msg:
        return _error(
            err_msg,
            use_json,
            hint="Run from a Lustre tree, or pass "
            "--lustre-tree /path/to/lustre-release",
        )
    assert lustre_tree is not None

    # Honor the variant's kernel pin when --kernel is omitted: without
    # this, the per-step calls below fall through to tc.default_kernel
    # inside kernel_build / image_build, silently building the wrong
    # kernel for a variant pinned to a non-default (e.g. mofed-24 pinned
    # to rhel9.5 while default is rhel9.7).  Mirrors the fix applied to
    # vm_state.resolve_os_artifacts in commit 107b73b.  resolve_kernel
    # returns the pin when --kernel is None and a variant pin exists,
    # otherwise default_kernel; build_kernel / build_image both accept
    # the full cached-dir name or the short form.
    resolved_kernel = tc.resolve_kernel(getattr(args, "kernel", None))

    _cli_attr("_gate_lustre_validation")(
        tc,
        lustre_tree,
        force=args.force_compat,
        use_json=use_json,
        kernel_build_tree=tc.kernel_output_dir(kernel=resolved_kernel)
        / "build-tree",
        kernel=resolved_kernel,
    )

    if not use_json:
        from ltvm_pkg.cli.util import _lustre_tree_version, host_arch

        _print_target_header(
            tc,
            kernel=getattr(args, "kernel", None),
            variant=getattr(args, "variant", None) or "base",
            action="Building",
            lustre_version=_lustre_tree_version(lustre_tree),
        )
        if tc.arch != host_arch():
            # flush=True so the warning lands at the start of the log,
            # not at the end after Python exits and finally drains the
            # default fully-buffered stdout (which happens when stdout
            # is a file, e.g. nohup-redirected runs).
            print(_cross_arch_warning(host_arch(), tc.arch), flush=True)
        if not getattr(args, "yes", False) and sys.stdin.isatty():
            try:
                reply = input("Proceed? [Y/n]: ").strip().lower()
            except EOFError:
                reply = ""
            if reply and reply not in ("y", "yes"):
                print("aborted")
                return EXIT_ERROR

    # The kernel step checks too, but the container build comes first.
    if args.force or not tc.outputs_complete("kernel", kernel=resolved_kernel):
        try:
            build_budget.check_kernel_machine()
        except build_budget.MachineTooSmall as e:
            return _error(str(e), use_json)

    # Across the steps, not in each: a fetch between two of them would
    # pair one kernel's Lustre with another's image.
    held.enter_context(using(tc.output_dir))

    results: dict[str, Any] = {}

    # Times each step and, at the end, prints where the time went and
    # rings the terminal bell -- a full build all is tens of minutes and
    # nobody sits and watches it.
    timer = StepTimer(f"build all {args.target}", quiet=use_json)

    # 1. Container
    if not use_json:
        print(f"==> Building container for {args.target}...")
    try:
        with timer.step("container"), _stdout_to_stderr(use_json):
            _cli_attr("_do_build_container")(tc)
        results["container"] = "ok"
    except Exception as e:
        return _error(f"Container build failed: {e}", use_json)

    # 2. Kernel
    if not use_json:
        print(f"==> Building kernel {resolved_kernel} for {args.target}...")
    try:
        with timer.step("kernel"), _stdout_to_stderr(use_json):
            kmeta = _cli_attr("build_kernel")(
                tc,
                lustre_tree,
                force=args.force,
                kernel=resolved_kernel,
            )
        results["kernel"] = kmeta
    except _cli_attr("SrpmNotFoundError") as e:
        return _error(str(e), use_json)
    except Exception as e:
        return _error(f"Kernel build failed: {e}", use_json)

    # The kernel build materializes the full-versioned directory name
    # (e.g. "5.14-rhel9.7" -> "5.14-rhel9.7-5.14.0-611.13.1.el9_7").
    # build_lustre re-resolves internally, but snapshot_lustre takes the
    # name as-is and looks up staging + kernel_dir directly -- so feed
    # it the full name now that the directory exists.
    #
    # Take it from the build we just ran, not from a fresh
    # resolve_kernel(): once the target has more than one minor built,
    # resolving the short name is a guess about which dir is "latest",
    # and guessing wrong builds Lustre against a stale build-tree --
    # modules that then won't load on the kernel published beside them.
    full_kernel = str(kmeta.get("kernel_dir") or "") or tc.resolve_kernel(
        getattr(args, "kernel", None)
    )

    # 3. Lustre.  Runs BEFORE the image so its per-kernel staging is in
    # place for the image-bake step to auto-inject.  --skip-lustre stops
    # after the kernel: no Lustre build, no snapshot, and a kernel-only
    # image (steps 4 and 5 below honor it too).
    skip_lustre = bool(getattr(args, "skip_lustre", False))
    if skip_lustre and not use_json:
        print("==> Skipping Lustre build and snapshot (--skip-lustre)")
    if not skip_lustre and not use_json:
        print(f"==> Building Lustre against {full_kernel} kernel tree...")
    build_tree = tc.kernel_output_dir(kernel=full_kernel) / "build-tree"
    if not skip_lustre:
        with _stdout_to_stderr(use_json):
            zfs_src, zfs_version, zfs_err = _resolve_zfs(
                tc, args, full_kernel, use_json
            )
        if zfs_err is not None:
            return _error(zfs_err, use_json)
        results["zfs"] = zfs_version or "skipped"
        try:
            container_tag = tc.container_tag
            with timer.step("lustre"), _stdout_to_stderr(use_json):
                lmeta = _cli_attr("build_lustre")(
                    lustre_tree,
                    build_tree,
                    container_tag=container_tag,
                    target=args.target,
                    enable_server=tc.lustre_mode != LustreMode.CLIENT,
                    extra_configure=list(tc.configure_args),
                    jobs=getattr(args, "jobs", None),
                    force=args.force,
                    arch=tc.arch,
                    kernel=full_kernel,
                    variant=tc.variant_name,
                    zfs_src=zfs_src,
                    zfs_version=zfs_version,
                )
            results["lustre"] = lmeta
        except Exception as e:
            return _error(f"Lustre build failed: {e}", use_json)

        # 4. Snapshot Lustre staging into the artifacts dir so ``ltvm
        # target publish`` can bundle it without re-visiting the Lustre
        # tree.  Runs under build-all so the full artifact set lands in
        # one place.
        if not use_json:
            print("==> Snapshotting Lustre staging into artifacts...")
        try:
            with timer.step("snapshot"), _stdout_to_stderr(use_json):
                _cli_attr("snapshot_lustre")(
                    lustre_tree,
                    tc.output_dir,
                    target=args.target,
                    kernel=full_kernel,
                    arch=tc.arch,
                    variant=tc.variant_name,
                )
        except Exception as e:
            return _error(f"Lustre snapshot failed: {e}", use_json)
    else:
        results["lustre"] = "skipped"

    # 5. Image (picks up Lustre staging from step 3, unless skipped).
    if not use_json:
        print(f"==> Building image for {args.target} (kernel={full_kernel})...")
    try:
        with timer.step("image"), _stdout_to_stderr(use_json):
            _cli_attr("build_image")(
                tc,
                force=args.force,
                kernel=full_kernel,
                with_lustre=None if skip_lustre else str(lustre_tree),
            )
        results["image"] = "ok"
    except Exception as e:
        return _error(f"Image build failed: {e}", use_json)

    results["seconds"] = round(timer.elapsed, 1)
    results["step_seconds"] = {n: round(s, 1) for n, s in timer.steps}
    _output(results, use_json)
    timer.report()
    return EXIT_OK


# ------------------------------------------------------------------
# Subcommand: build-container
# ------------------------------------------------------------------


def cmd_build_container(args: argparse.Namespace) -> int:
    use_json = args.json
    tc, err = _load_target_args(args, use_json)
    if err is not None:
        return err
    assert tc is not None

    err = _preflight_podman(use_json)
    if err is not None:
        return err

    if not use_json:
        _print_target_header(
            tc,
            kernel=getattr(args, "kernel", None),
            variant=getattr(args, "variant", None) or "base",
            action="Building container",
        )

    timer = StepTimer(f"build container {args.target}", quiet=use_json)
    with _podman_machine_autostop() as autostop:
        try:
            with _stdout_to_stderr(use_json):
                tag = _cli_attr("_do_build_container")(tc)
        except Exception as e:
            return _error(f"Container build failed: {e}", use_json)

        result = {"target": args.target, "image_tag": tag}
        _output(result, use_json)
        autostop.success = True
        timer.report()
        return EXIT_OK


# ------------------------------------------------------------------
# Subcommand: build-kernel
# ------------------------------------------------------------------


def cmd_build_kernel(args: argparse.Namespace) -> int:
    use_json = args.json
    tc, err = _load_target_args(args, use_json)
    if err is not None:
        return err
    assert tc is not None

    err = _preflight_podman(use_json)
    if err is not None:
        return err

    err = _preflight_container(tc, use_json)
    if err is not None:
        return err

    timer = StepTimer(f"build kernel {args.target}", quiet=use_json)
    with _podman_machine_autostop() as autostop:
        kernel = getattr(args, "kernel", None)

        # Deb-based and kernel.org targets don't need a Lustre tree for
        # kernel builds: their source is a distro package or an upstream
        # tarball, and neither takes a Lustre patch series.
        lustre_tree = None
        if not tc.kernel_deb_source and not tc.is_upstream:
            lustre_tree, err_msg = _cli_attr("_resolve_lustre_tree")(
                args.lustre_tree
            )
            if err_msg:
                return _error(
                    err_msg,
                    use_json,
                    hint="Run from a Lustre tree, or pass "
                    "--lustre-tree /path/to/lustre-release",
                )
            assert lustre_tree is not None
            _cli_attr("_gate_lustre_validation")(
                tc,
                lustre_tree,
                force=args.force_compat,
                use_json=use_json,
                kernel=tc.resolve_kernel(kernel),
            )

        if not use_json:
            _print_target_header(
                tc,
                kernel=kernel,
                variant=getattr(args, "variant", None) or "base",
                action="Building kernel",
            )

        try:
            with _stdout_to_stderr(use_json):
                meta = _cli_attr("build_kernel")(
                    tc,
                    lustre_tree,
                    force=args.force,
                    kernel=kernel,
                )
        except _cli_attr("SrpmNotFoundError") as e:
            return _error(str(e), use_json)
        except Exception as e:
            return _error(f"Kernel build failed: {e}", use_json)

        _output(meta, use_json)
        autostop.success = True
        timer.report()
        return EXIT_OK


# ------------------------------------------------------------------
# Subcommand: build mofed-kmods
# ------------------------------------------------------------------


def _resolve_zfs(
    tc: TargetConfig,
    args: argparse.Namespace,
    kernel: str | None,
    use_json: bool,
    force: bool | None = None,
) -> tuple[Path | None, str | None, str | None]:
    """Build ZFS if this invocation asked for it.

    Returns ``(src_dir, version, error_message)``.  ``(None, None,
    None)`` means "ZFS was not requested", which is the default: --zfs
    (or --zfs-version, which implies it) is what turns it on.
    """
    source = getattr(args, "zfs_source", None)
    want = (
        bool(getattr(args, "zfs", False))
        or bool(getattr(args, "zfs_version", None))
        or bool(source)
        or (
            bool(getattr(args, "dkms", False))
            and tc.lustre_mode != LustreMode.CLIENT
            and not getattr(args, "disable_server", False)
        )
    )
    if not want:
        return None, None, None

    from ltvm_pkg.zfs_build import ZfsBuildError, ensure_zfs

    if tc.lustre_mode == LustreMode.CLIENT:
        return (
            None,
            None,
            f"target {tc.name!r} is a client target (lustre.mode: "
            f"client), so Lustre is built --disable-server and has no "
            f"OSD to give ZFS.  `ltvm build zfs {tc.name}` still works "
            f"if you want the modules themselves.",
        )
    try:
        src, _staging, version = ensure_zfs(
            tc,
            kernel,
            version=getattr(args, "zfs_version", None),
            force=bool(
                getattr(args, "force", False) if force is None else force
            ),
            jobs=getattr(args, "jobs", None),
            source=Path(source) if source else None,
        )
    except (ZfsBuildError, FileNotFoundError, ValueError) as e:
        return None, None, f"ZFS build failed: {e}"
    if not use_json:
        print(f"  zfs:   {version} ({src})")
    return src, version, None


def _resolve_lnds(
    tc: TargetConfig,
    args: argparse.Namespace,
    kernel: str | None,
    use_json: bool,
) -> tuple[dict[str, Path] | None, str | None]:
    """Prepare the dependencies of the LNDs --lnds asks for.

    Returns ``(lnd_dirs, error_message)``; ``(None, None)`` when --lnds
    was not given, which is the default.
    """
    from ltvm_pkg import lnd_deps

    try:
        lnds = lnd_deps.parse_lnds(getattr(args, "lnds", None))
    except ValueError as e:
        return None, str(e)
    if not lnds:
        return None, None
    try:
        dirs = lnd_deps.ensure(tc, kernel, lnds)
    except (lnd_deps.LndDepError, OSError) as e:
        return None, f"LND dependencies failed: {e}"
    if not use_json:
        for name, d in sorted(dirs.items()):
            print(f"  lnd:   {lnd_deps.LNDS[name]} ({d})")
    return dirs, None


def cmd_build_zfs(args: argparse.Namespace) -> int:
    use_json = args.json
    tc, err = _load_target_args(args, use_json)
    if err is not None:
        return err
    assert tc is not None

    err = _preflight_podman(use_json)
    if err is not None:
        return err

    err = _preflight_container(tc, use_json)
    if err is not None:
        return err

    from ltvm_pkg.zfs_build import (
        ZfsBuildError,
        build_zfs,
        resolve_zfs_version,
        source_label,
    )

    # No client-target gate here.  Building ZFS against a kernel is not
    # server-specific -- it is `--with-zfs` on a *Lustre* build that
    # needs --enable-server, and that gate lives in _resolve_zfs.
    source = getattr(args, "zfs_source", None)
    try:
        version = (
            source_label(Path(source))
            if source
            else resolve_zfs_version(tc, getattr(args, "zfs_version", None))
        )
    except ZfsBuildError as e:
        return _error(str(e), use_json)
    kernel = getattr(args, "kernel", None)

    if not use_json:
        _print_target_header(
            tc,
            kernel=kernel,
            variant=tc.variant_name,
            action=f"Building ZFS {version}",
        )

    timer = StepTimer(f"build zfs {args.target}", quiet=use_json)
    with _podman_machine_autostop() as autostop:
        try:
            with _stdout_to_stderr(use_json):
                out_dir = build_zfs(
                    tc,
                    kernel=kernel,
                    version=version,
                    force=getattr(args, "force", False),
                    jobs=getattr(args, "jobs", None),
                    source=Path(source) if source else None,
                )
        except (ZfsBuildError, FileNotFoundError, ValueError) as e:
            return _error(f"ZFS build failed: {e}", use_json)
        autostop.success = True

    staging = out_dir / "staging"
    modules = sorted(
        p.name for p in (staging / "lib" / "modules").rglob("*.ko*")
    )
    _output(
        {
            "target": tc.name,
            "kernel": tc.resolve_kernel(kernel),
            "zfs_version": version,
            "path": str(out_dir),
            "src": str(out_dir / "src"),
            "staging": str(staging),
            "modules": modules,
        },
        use_json,
    )
    timer.report()
    return EXIT_OK


def cmd_build_mofed_kmods(args: argparse.Namespace) -> int:
    use_json = args.json
    tc, err = _load_target_args(args, use_json)
    if err is not None:
        return err
    assert tc is not None

    err = _preflight_podman(use_json)
    if err is not None:
        return err

    from ltvm_pkg.mofed_kmod_build import build_mofed_kmods
    from ltvm_pkg.target_config import DEFAULT_VARIANT

    if tc.variant_name == DEFAULT_VARIANT:
        return _error(
            f"target {tc.name!r} is bound to base variant -- "
            f"mofed-kmods only applies to a mofed variant",
            use_json,
            hint="Pass --variant mofed-24 (or whichever mofed-* is declared)",
        )

    err = _preflight_container(tc, use_json)
    if err is not None:
        return err

    if not use_json:
        _print_target_header(
            tc,
            kernel=getattr(args, "kernel", None),
            variant=tc.variant_name,
            action="Building MOFED kmods",
        )

    timer = StepTimer(f"build mofed-kmods {args.target}", quiet=use_json)
    with _podman_machine_autostop() as autostop:
        try:
            with _stdout_to_stderr(use_json):
                out_dir = build_mofed_kmods(
                    tc,
                    kernel=getattr(args, "kernel", None),
                    force=getattr(args, "force", False),
                )
        except (FileNotFoundError, ValueError, RuntimeError) as e:
            return _error(f"MOFED kmod build failed: {e}", use_json)
        autostop.success = True

    rpms = sorted(p.name for p in out_dir.glob("*.rpm"))
    _output(
        {
            "target": tc.name,
            "variant": tc.variant_name,
            "kernel": tc.resolve_kernel(getattr(args, "kernel", None)),
            "path": str(out_dir),
            "rpms": rpms,
        },
        use_json,
    )
    timer.report()
    return EXIT_OK


# ------------------------------------------------------------------
# Subcommand: build-image
# ------------------------------------------------------------------


def cmd_build_image(args: argparse.Namespace) -> int:
    use_json = args.json
    tc, err = _load_target_args(args, use_json)
    if err is not None:
        return err
    assert tc is not None

    err = _preflight_podman(use_json)
    if err is not None:
        return err

    err = _preflight_container(tc, use_json)
    if err is not None:
        return err

    if getattr(args, "base_only", False):
        with _podman_machine_autostop() as autostop:
            try:
                with _stdout_to_stderr(use_json):
                    tag = _cli_attr("build_image_base")(tc)
            except Exception as e:
                return _error(f"Image build failed: {e}", use_json)
            _output({"target": args.target, "base_tag": tag}, use_json)
            autostop.success = True
            return EXIT_OK

    timer = StepTimer(f"build image {args.target}", quiet=use_json)
    with _podman_machine_autostop() as autostop:
        kernel = getattr(args, "kernel", None)
        resolved_kernel = tc.resolve_kernel(kernel)

        with_lustre: str | None = None
        if not args.no_lustre:
            # Resolve to an absolute path so a ``--lustre-tree ./rel`` passed
            # from a subdirectory lands on the same staging dir that
            # ``cmd_build_lustre`` writes to (which goes through
            # ``_resolve_lustre_tree`` -> ``.resolve()``).  Without this,
            # the two sides compute different staging keys and the image
            # build refuses to find staging the lustre build just produced.
            lustre_tree = (
                Path(args.lustre_tree).resolve()
                if args.lustre_tree
                else Path(os.getcwd()).resolve()
            )
            candidate = staging_path(
                lustre_tree,
                args.target,
                arch=tc.arch,
                kernel=resolved_kernel,
                variant=tc.variant_name,
            )
            build_tree = (
                tc.kernel_output_dir(kernel=resolved_kernel) / "build-tree"
            )
            if not candidate.exists():
                hint_lines = [
                    f"checked: {candidate}",
                ]
                if not args.lustre_tree:
                    hint_lines.append(
                        "(no --lustre-tree given; defaulted to cwd"
                        f" {lustre_tree})"
                    )
                hint_lines += [
                    "",
                    "build Lustre first (point at your Lustre source tree):",
                    f"  ltvm build lustre {args.target} --kernel "
                    f"{resolved_kernel} --lustre-tree /path/to/lustre-release",
                    "then re-run with the same --lustre-tree:",
                    f"  ltvm build image {args.target} --kernel "
                    f"{resolved_kernel} --lustre-tree /path/to/lustre-release",
                    "",
                    "or skip Lustre and bake a kernel-only image:",
                    f"  ltvm build image {args.target} --kernel "
                    f"{resolved_kernel} --no-lustre",
                ]
                return _error(
                    f"Lustre not built for {args.target} kernel "
                    f"{resolved_kernel}",
                    use_json,
                    hint="\n".join(hint_lines),
                )
            _cli_attr("_gate_lustre_validation")(
                tc,
                lustre_tree,
                force=args.force_compat,
                use_json=use_json,
                kernel_build_tree=build_tree,
                kernel=resolved_kernel,
            )
            with_lustre = str(lustre_tree)

        if not use_json:
            _print_target_header(
                tc,
                kernel=kernel,
                variant=getattr(args, "variant", None) or "base",
                action="Building image",
            )
            if with_lustre:
                print(f"  with_lustre: {with_lustre}")

        try:
            with _stdout_to_stderr(use_json):
                path = _cli_attr("build_image")(
                    tc,
                    force=args.force,
                    kernel=kernel,
                    with_lustre=with_lustre,
                )
        except Exception as e:
            return _error(f"Image build failed: {e}", use_json)

        result = {
            "target": args.target,
            "kernel": resolved_kernel,
            "path": str(path),
            "with_lustre": with_lustre,
        }
        _output(result, use_json)
        autostop.success = True
        timer.report()
        return EXIT_OK


# ------------------------------------------------------------------
# Subcommand: clean
# ------------------------------------------------------------------


def cmd_clean(args: argparse.Namespace) -> int:
    """Remove built artifacts for a target.

    By default wipes artifacts/<target>/<arch>/ for the target's default
    arch (x86_64).  --arch narrows to a specific arch; --all-arches
    wipes the whole artifacts/<target>/ tree.
    """
    return remove_artifacts(args)


def remove_artifacts(args: argparse.Namespace, *, ask: bool = False) -> int:
    """``target clean``, and ``target delete``, which shows what it will
    remove and asks first (*ask*).

    Refused while a VM runs on any of it and, without --force, while a
    stopped VM needs it (artifact_users).
    """
    from ltvm_pkg import build_volumes
    from ltvm_pkg.artifact_users import removal_refusal
    from ltvm_pkg.storage import archived_links
    from ltvm_pkg.target_config import ARTIFACTS_DIR

    use_json = args.json
    target = args.target
    all_arches = bool(getattr(args, "all_arches", False))
    force = bool(getattr(args, "force", False))
    arch_flag = resolve_arch(args, target)

    # Validate target exists (via TargetConfig).  We don't need to
    # instantiate an arch-specific TargetConfig for --all-arches, but
    # we still want to ensure target is known.
    tc, err = _load_target(target, use_json, arch=arch_flag)
    if err is not None:
        return err
    assert tc is not None

    if all_arches and getattr(args, "arch", None):
        return _error(
            "--arch and --all-arches are mutually exclusive", use_json
        )

    # Without --all-arches, the arch actually configured in the
    # TargetConfig (honors --arch override; defaults to x86_64).
    top = ARTIFACTS_DIR / target
    path = top if all_arches else top / tc.arch
    links = archived_links(path)
    there = os.path.lexists(path)

    if there:
        refusal = removal_refusal(path, *(r for _, r in links), force=force)
        if refusal:
            return _error(refusal, use_json)
    if ask and path.exists():
        stop = _confirm_removal(args, tc, path)
        if stop is not None:
            return stop

    # On macOS the kernels' build-tree volumes go with them; asked for
    # before the wipe, since it is the labels that say where each one
    # was copied from.  See build_volumes.
    doomed = build_volumes.kernel_volumes_under([path])

    wiped: list[dict[str, Any]] = [
        {"path": str(real), "bytes": dir_size_bytes(real), "removed": True}
        for _, real in links
    ]
    if path not in dict(links) and (there or not links):
        size = 0 if path.is_symlink() else dir_size_bytes(path)
        wiped.append({"path": str(path), "bytes": size, "removed": there})

    # One arch at a time: who holds an arch's lock exclusive waits for no
    # other (artifact_lock).
    whole = all_arches and path.is_dir() and not path.is_symlink()
    for d in sorted(path.iterdir()) if whole else [path]:
        why_not = _remove_artifact_dir(d, force)
        if why_not:
            return _error(why_not, use_json)
    if whole:
        try:
            # Not what a fetch has put there since, which needs its lock.
            path.rmdir()
        except OSError as e:
            return _error(f"Failed to remove {path}: {e}", use_json)

    volumes: list[dict[str, Any]] = []
    for v in doomed or []:
        volumes.append(
            {"name": v.name, "removed": build_volumes.remove_volume(v.name)}
        )

    result = {
        "target": target,
        "arch": None if all_arches else tc.arch,
        "all_arches": all_arches,
        "wiped": wiped,
        "volumes": volumes,
        "volumes_checked": doomed is not None,
    }

    if use_json:
        _output(result, use_json)
    else:
        total = sum(w["bytes"] for w in wiped)
        any_removed = any(w["removed"] for w in wiped)
        for w in wiped:
            if w["removed"]:
                print(f"removed {w['path']} ({format_bytes(w['bytes'])})")
            else:
                print(f"nothing to clean at {w['path']}")
        if any_removed:
            print(f"total freed: {format_bytes(total)}")
        for vol in volumes:
            if vol["removed"]:
                print(f"removed podman volume {vol['name']}")
            else:
                print(
                    f"kept podman volume {vol['name']}: a container uses it "
                    "(`ltvm clean` removes it later)"
                )
        if doomed is None:
            print(
                "podman volumes not checked: is the podman machine running? "
                "`ltvm clean` lists the ones left behind"
            )
    return EXIT_OK


def _confirm_removal(
    args: argparse.Namespace, tc: TargetConfig, path: Path
) -> int | None:
    """Show what ``target delete`` removes and ask, unless --yes.
    Returns the exit status when it is not to go on."""
    size = format_bytes(dir_size_bytes(path))
    if not args.json:
        _print_target_header(
            tc,
            kernel=getattr(args, "kernel", None),
            variant=getattr(args, "variant", None) or "base",
            action="Deleting",
        )
        print(f"  {path} ({size})")
        print(f"  total: {size}")
    if getattr(args, "yes", False):
        return None
    if args.json:
        return _error(
            "--yes required to delete in --json mode",
            args.json,
            hint=f"Would delete: {path}",
        )
    try:
        reply = input("Proceed? [y/N]: ").strip().lower()
    except EOFError:
        reply = ""
    if reply in ("y", "yes"):
        return None
    print("aborted")
    return EXIT_ERROR


def _remove_artifact_dir(d: Path, force: bool) -> str | None:
    """Remove *d*, an arch directory or something else of a target's.
    Returns why not.

    An archived arch dir is a symlink into cold storage (storage.py):
    what it points at goes too, rather than orphan the cold copy or fail
    on the link.  Of any other link only the link goes.
    """
    from ltvm_pkg.artifact_lock import replacing
    from ltvm_pkg.artifact_users import removal_refusal
    from ltvm_pkg.podman_run import rmtree as podman_rmtree
    from ltvm_pkg.storage import archived_links

    if not os.path.lexists(d):
        return None
    try:
        # Waits for a create, which records its VM before it lets go, so
        # the second look sees the VM.
        with replacing(d) if d.is_dir() else contextlib.nullcontext():
            trees = [real for _, real in archived_links(d)]
            refusal = removal_refusal(d, *trees, force=force)
            if refusal:
                return refusal
            for tree in trees:
                podman_rmtree(tree)
            if d.is_dir() and not d.is_symlink():
                podman_rmtree(d)
            else:
                d.unlink()
    except OSError as e:
        return f"Failed to remove {d}: {e}"
    return None


# ------------------------------------------------------------------
# Subcommand: build-lustre
# ------------------------------------------------------------------


def cmd_build_lustre(args: argparse.Namespace) -> int:
    use_json = args.json
    tc, err = _load_target_args(args, use_json)
    if err is not None:
        return err
    assert tc is not None

    err = _preflight_podman(use_json, check_store=False)
    if err is not None:
        return err

    err = _preflight_container(tc, use_json)
    if err is not None:
        return err

    timer = StepTimer(f"build lustre {args.target}", quiet=use_json)
    # ZFS, the LND dependencies and Lustre against one kernel build.
    with _podman_machine_autostop() as autostop, using(tc.output_dir):
        lustre_tree_arg = getattr(args, "lustre_tree_pos", None) or getattr(
            args, "lustre_tree", None
        )
        lustre_tree, err_msg = _cli_attr("_resolve_lustre_tree")(
            lustre_tree_arg
        )
        if err_msg:
            return _error(
                err_msg,
                use_json,
                hint="Pass --lustre-tree or run from a Lustre source tree",
            )
        assert lustre_tree is not None

        kernel = getattr(args, "kernel", None)
        resolved_kernel = tc.resolve_kernel(kernel)
        build_tree = tc.kernel_output_dir(kernel=resolved_kernel) / "build-tree"

        # The gate checks what --enable/--disable-server builds.
        gate_mode = None
        if getattr(args, "disable_server", False):
            gate_mode = LustreMode.CLIENT
        elif (
            getattr(args, "enable_server", False)
            and tc.lustre_mode == LustreMode.CLIENT
        ):
            gate_mode = LustreMode.SERVER_LDISKFS
        _cli_attr("_gate_lustre_validation")(
            tc,
            lustre_tree,
            force=args.force_compat,
            use_json=use_json,
            kernel_build_tree=build_tree,
            kernel=resolved_kernel,
            **({"mode": gate_mode} if gate_mode else {}),
        )

        if not build_tree.is_dir():
            return _error(
                f"Kernel build-tree not found: {build_tree}",
                use_json,
                hint=f"Run: ltvm build kernel {args.target} "
                f"--kernel {resolved_kernel}",
            )

        # Server build follows lustre.mode unless overridden
        enable_server = tc.lustre_mode != LustreMode.CLIENT
        if getattr(args, "disable_server", False):
            enable_server = False
        elif getattr(args, "enable_server", False):
            enable_server = True

        extra = list(tc.configure_args)
        if getattr(args, "configure", None):
            extra += shlex.split(args.configure)

        jobs = getattr(args, "jobs", None)

        dkms = bool(getattr(args, "dkms", False))
        if dkms:
            from ltvm_pkg import dkms_build

            if getattr(args, "compile_only", False):
                return _error(
                    "--dkms replaces the installed modules, and "
                    "--compile-only installs none",
                    use_json,
                )
            if why := dkms_build.problem(tc.os_family, str(tc.arch)):
                return _error(why, use_json)

        if not use_json:
            _print_target_header(
                tc,
                kernel=kernel,
                variant=tc.variant_name,
                action="Building Lustre",
            )
            srv = "server+client" if enable_server else "client-only"
            print(f"  scope: {srv}")

        with _stdout_to_stderr(use_json):
            zfs_src, zfs_version, zfs_err = _resolve_zfs(
                tc, args, resolved_kernel, use_json
            )
        if zfs_err is not None:
            return _error(zfs_err, use_json)
        if zfs_src is not None and not enable_server:
            return _error(
                "--zfs needs a server build, but this build is client-only",
                use_json,
                hint="Drop --disable-server, or drop --zfs",
            )

        with _stdout_to_stderr(use_json):
            lnd_dirs, lnd_err = _resolve_lnds(
                tc, args, resolved_kernel, use_json
            )
        if lnd_err is not None:
            return _error(lnd_err, use_json)

        container_tag = tc.container_tag

        try:
            with _stdout_to_stderr(use_json):
                meta = _cli_attr("build_lustre")(
                    lustre_tree,
                    build_tree,
                    container_tag=container_tag,
                    target=args.target,
                    enable_server=enable_server,
                    extra_configure=extra,
                    jobs=jobs,
                    force=getattr(args, "force", False),
                    arch=tc.arch,
                    kernel=resolved_kernel,
                    variant=tc.variant_name,
                    zfs_src=zfs_src,
                    zfs_version=zfs_version,
                    lnd_dirs=lnd_dirs,
                    compile_only=getattr(args, "compile_only", False),
                    dkms=dkms,
                )
        except Exception as e:
            return _error(f"Lustre build failed: {e}", use_json)

        _output(meta, use_json)
        autostop.success = True
        timer.report()
        return EXIT_OK


# ------------------------------------------------------------------
# Subcommand: build shell
# ------------------------------------------------------------------


def cmd_build_shell(args: argparse.Namespace) -> int:
    use_json = args.json
    tc, err = _load_target_args(args, use_json)
    if err is not None:
        return err
    assert tc is not None

    err = _preflight_podman(use_json, check_store=False)
    if err is not None:
        return err

    tag = tc.container_tag
    mount_path = Path(args.path).resolve()

    if not mount_path.is_dir():
        return _error(f"Mount path not found: {mount_path}", use_json)

    err = _preflight_container(tc, use_json)
    if err is not None:
        return err

    if not use_json:
        print(
            f"Entering build container for {args.target} "
            f"with {mount_path} mounted at /src..."
        )

    # Hold the podman usage lock for the whole session: the shell's
    # container is ltvm-tagged, which the auto-stop's podman-ps guard
    # counts as "safe to stop" -- without the lock, a build finishing
    # in another terminal would stop the machine under this shell.
    with podman_usage_lock():
        rc = subprocess.run(
            [
                "podman",
                "run",
                "--rm",
                "-it",
                # The build images set ENTRYPOINT ["/bin/bash"], so a
                # trailing `bash` command arg would run `/bin/bash bash`:
                # bash PATH-resolves the arg to the bash *binary*, tries
                # to read it as a script, and dies with "cannot execute
                # binary file".  Override the entrypoint instead (same
                # pattern as mofed_kmod_build).
                "--entrypoint",
                "bash",
                "-v",
                f"{mount_path}:/src:Z",
                "-w",
                "/src",
                tag,
            ]
        ).returncode

    return rc


# ------------------------------------------------------------------
# Subcommand: status
# ------------------------------------------------------------------


def cmd_status(args: argparse.Namespace) -> int:
    from ltvm_pkg.storage import storage_fields

    use_json = args.json
    targets = _cli_attr("list_targets")()

    if not targets:
        if use_json:
            print(json.dumps({"targets": []}))
        else:
            print("No targets configured.")
        return EXIT_OK

    # Values are either {"error": str} or the full per-target status
    # block (container/kernel dicts plus an images list), so the value
    # type has to be Any -- without the annotation mypy infers
    # dict[str, str] from the first assignment (the error branch) and
    # rejects every real row.
    all_status: dict[str, dict[str, Any]] = {}
    TargetConfig = _cli_attr("TargetConfig")
    # Honor --arch, and otherwise default to the host arch the way every
    # build/publish/validate path does via _load_target_args.  Falling
    # back to the targets.yaml arch instead made `ltvm build status`
    # report x86_64 rows on an aarch64 host -- i.e. "not built" for
    # everything the host had just built, with --arch unable to fix it.
    from ltvm_pkg.cli.util import host_arch

    status_arch = getattr(args, "arch", None) or host_arch()
    explain = bool(getattr(args, "why", False))
    for name in targets:
        try:
            tc = TargetConfig(name, arch=status_arch)
        except ValueError as exc:
            if "not available for use" in str(exc):
                continue  # planned/disabled targets stay hidden
            # Schema/validation errors must stay loud: silently
            # dropping the target here would undo the load-time
            # unknown-key validation for the main inspection command.
            all_status[name] = {"error": str(exc)}
            continue
        cs = _container_status(tc)
        ks = kernel_status(tc)
        # Images are per-(kernel, variant): build one row per built
        # kernel dir, plus the default kernel (even if nothing is built
        # yet) so the user sees "not built" instead of an empty section.
        # For each kernel, always report the base variant, then append a
        # row for every non-base variant subdir that actually has a
        # built image -- that way the `mofed-24` image shows up here
        # even when the user didn't remember to look under a subdir.
        from ltvm_pkg.target_config import DEFAULT_VARIANT

        built_kernels = tc.available_kernels()
        # Dedup while preserving order: available_kernels() returns full
        # directory names, but the default may resolve to the same full
        # name -- without dedup we'd emit that row twice (base + any
        # variants, doubled).
        kernels_to_report: list[str] = []
        seen: set[str] = set()
        for kname in [*built_kernels, tc.resolve_kernel(None)]:
            if kname and kname not in seen:
                seen.add(kname)
                kernels_to_report.append(kname)
        if not kernels_to_report:
            kernels_to_report = [tc.resolve_kernel(None)]
        declared_variants = tc.declared_variants()
        images: list[dict[str, Any]] = []
        for k in kernels_to_report:
            images.append(image_status(tc, kernel=k, variant=DEFAULT_VARIANT))
            # Non-base variants only get a row when actually built --
            # otherwise every kernel row would sprout a "mofed-24: not
            # built" line, which is noise for users who never touch MOFED.
            kernel_image_dir = tc.image_output_dir(
                kernel=k, variant=DEFAULT_VARIANT
            )
            for v in declared_variants:
                v_dir = kernel_image_dir / v
                if current_image(v_dir) is None:
                    continue
                images.append(image_status(tc, kernel=k, variant=v))
        if explain:
            # Only for artifacts actually reported stale: recomputing the
            # component digests re-reads Dockerfiles, fragments and
            # package lists, and there is nothing to explain about a
            # current one.
            _attach_reasons(tc, "container", cs)
            _attach_reasons(tc, "kernel", ks, kernel=_opt_str(ks.get("kernel")))
            for ims in images:
                _attach_reasons(
                    tc,
                    "image",
                    ims,
                    kernel=_opt_str(ims.get("kernel")),
                    variant=_opt_str(ims.get("variant")),
                )
        all_status[name] = {
            "container": cs,
            "kernel": ks,
            "images": images,
            # storage "cold": archived by `ltvm target archive`.
            **storage_fields(tc.output_dir),
        }

    if use_json:
        print(json.dumps(all_status, indent=2))
    else:
        # Table output: one row per (target, kernel, variant) image.
        hdr = (
            f"{'Target':<12} {'Container':<14} {'Kernel':<32} "
            f"{'Image-Kernel':<44} {'Variant':<10} {'Image':<14}"
        )
        print(hdr)
        print("-" * len(hdr))
        for name, st in all_status.items():
            if "error" in st:
                print(f"{name:<12} CONFIG ERROR: {st['error']}")
                continue
            c = _artifact_label(st["container"])
            k = _artifact_label(st["kernel"], KERNEL_UNKNOWN)
            for ims in st["images"]:
                i = _artifact_label(
                    ims,
                    IMAGE_UNKNOWN
                    if has_recorded_components(ims)
                    else "inputs not recorded",
                )
                image_kernel = ims.get("kernel", "")
                variant = ims.get("variant", "base")
                print(
                    f"{name:<12} {c:<14} {k:<32} "
                    f"{image_kernel:<44} {variant:<10} {i:<14}"
                )
                if explain:
                    for line in _why_lines(st["container"], "container"):
                        print(line)
                    for line in _why_lines(st["kernel"], "kernel"):
                        print(line)
                    for line in _why_lines(ims, "image"):
                        print(line)
        cold_rows = [
            (name, st["cold_path"])
            for name, st in all_status.items()
            if st.get("storage") == "cold"
        ]
        if cold_rows:
            print(
                f"\nCold (archived; `ltvm target restore <target> --arch "
                f"{status_arch}` brings one back):"
            )
            for name, path in cold_rows:
                print(f"  {name:<12} {path}")

    return EXIT_OK


def _opt_str(value: object) -> str | None:
    """Narrow a status-dict value to the str the hash helpers want.

    kernel_status is typed dict[str, object], so its "kernel" comes out
    as object even though it is always a name or absent.
    """
    return value if isinstance(value, str) and value else None


def _attach_reasons(
    tc: TargetConfig,
    artifact: str,
    status: dict[str, Any],
    kernel: str | None = None,
    variant: str | None = None,
) -> None:
    """Record why *status* is stale, in place, for --why."""
    if not status.get("built") or not status.get("stale"):
        return
    status["stale_reasons"] = staleness_reasons(
        tc, artifact, status, kernel=kernel, variant=variant
    )
    status["reasons_available"] = has_recorded_components(status)


def _why_lines(status: dict[str, Any], artifact: str) -> list[str]:
    """Render --why explanation lines for one artifact."""
    if "stale_reasons" not in status:
        return []
    reasons = status["stale_reasons"]
    if not status.get("reasons_available"):
        return [
            f"    {artifact}: stale -- built before per-input digests "
            f"were recorded, so the cause is unknown; the next build "
            f"records them"
        ]
    if not reasons:
        # The total moved but no named component did: the hash folds in
        # something the breakdown does not cover.
        return [f"    {artifact}: stale -- no single input accounts for it"]
    return [f"    {artifact}: stale -- {r}" for r in reasons]


# ------------------------------------------------------------------
# Lustre/kernel compat gate (shared with fetch, targets, deploy)
# ------------------------------------------------------------------


def _gate_lustre_validation(
    tc: TargetConfig,
    lustre_tree: Path,
    *,
    force: bool,
    kernel_build_tree: Path | None = None,
    kernel: str | None = None,
    mode: LustreMode | None = None,
    use_json: bool = False,
) -> None:
    """Run validate_target as a gate before producing Lustre artifacts.

    Behavior by status:
      ok           silent pass
      best_effort  one-line stderr warning, pass
      refuse       print message; raise SystemExit(EXIT_ERROR) unless
                   force is True (then print override line, pass)
      error        print message; raise SystemExit(EXIT_ERROR) regardless
                   of force -- parse/IO failures are not overridable

    validate_target now owns the decision for all targets, including
    deb-based ones (client-mode ubuntu lives in ChangeLog's client
    kernel lists).
    """
    result = _cli_attr("validate_target")(
        tc,
        lustre_tree,
        kernel_build_tree=kernel_build_tree,
        kernel=kernel,
        **({"mode": mode} if mode else {}),
    )
    if result.status == "ok":
        return
    if result.status == "best_effort":
        print(f"warning: [best_effort] {result.message}", file=sys.stderr)
        return
    if result.status == "refuse":
        if force:
            print(
                f"--force-compat: overriding refusal: {result.message}",
                file=sys.stderr,
            )
            return
        hint = (
            "Rerun with --force-compat to build anyway, or use a "
            "Lustre tree that supports this kernel."
        )
        if use_json:
            raise SystemExit(_error(result.message, use_json, hint=hint))
        print(f"[refuse] {result.message}", file=sys.stderr)
        print(f"  {hint}", file=sys.stderr)
        raise SystemExit(EXIT_ERROR)
    # "error": parse / IO problems.  Not force-able.
    if use_json:
        raise SystemExit(_error(result.message, use_json))
    print(f"[error] {result.message}", file=sys.stderr)
    raise SystemExit(EXIT_ERROR)


# ------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------


def add_parsers(sub: Subparsers, shared: ParentParsers) -> None:
    """Register ``ltvm build`` and its actions."""
    build_parser = sub.add_parser(
        "build",
        parents=[shared.common],
        help="Build artifacts "
        "(all/check/container/kernel/image/release/lustre/zfs/mofed-kmods/"
        "shell/status)",
    )
    build_sub = build_parser.add_subparsers(
        dest="build_action", metavar="<action>"
    )

    _add_all_parser(build_sub, shared)
    _add_container_parser(build_sub, shared)
    _add_kernel_parser(build_sub, shared)
    _add_image_parser(build_sub, shared)
    add_release_parser(build_sub, shared.common)
    _add_lustre_parser(build_sub, shared)
    add_check_parser(build_sub, shared)
    _add_shell_parser(build_sub, shared.common)
    _add_zfs_parser(build_sub, shared)
    _add_mofed_kmods_parser(build_sub, shared)
    _add_status_parser(build_sub, shared.common)

    def _build_no_action(args: argparse.Namespace) -> int:
        build_parser.print_help()
        return EXIT_ERROR

    build_parser.set_defaults(func=_build_no_action)


def _add_build_all_args(sp: argparse.ArgumentParser) -> None:
    """Attach the `build all` / `target build` argument shape.

    Factored out so both entry points share one definition --
    adding an option in one place keeps both spellings in sync.
    """
    _add_target_arg(sp, required=True)
    sp.add_argument(
        "--lustre-tree", help="Path to Lustre source tree (default: cwd)"
    )
    sp.add_argument(
        "-y",
        "--yes",
        action="store_true",
        default=False,
        help="Skip the interactive 'Proceed?' confirmation",
    )
    sp.add_argument(
        "--skip-lustre",
        action="store_true",
        default=False,
        help="Skip building Lustre against the target kernel "
        "(and skip the post-Lustre snapshot).  Useful for fast "
        "kernel-only iteration.",
    )
    sp.set_defaults(func=cmd_build_all)


def _add_all_parser(build_sub: Subparsers, shared: ParentParsers) -> None:
    bap = build_sub.add_parser(
        "all",
        parents=[
            shared.common,
            shared.kernel,
            shared.force,
            shared.force_compat,
            shared.variant,
            shared.zfs,
        ],
        help="Build container + kernel + Lustre + image from scratch",
    )
    _add_build_all_args(bap)


def _add_container_parser(build_sub: Subparsers, shared: ParentParsers) -> None:
    bcp = build_sub.add_parser(
        "container",
        parents=[shared.common, shared.variant],
        help="Build the build container for a target",
    )
    _add_target_arg(bcp, required=True)
    bcp.set_defaults(func=cmd_build_container)


def _add_kernel_parser(build_sub: Subparsers, shared: ParentParsers) -> None:
    bkp = build_sub.add_parser(
        "kernel",
        parents=[
            shared.common,
            shared.kernel,
            shared.force,
            shared.force_compat,
        ],
        help="Build the kernel for a target",
    )
    _add_target_arg(bkp, required=True)
    bkp.add_argument(
        "--lustre-tree", help="Path to Lustre source tree (default: cwd)"
    )
    bkp.set_defaults(func=cmd_build_kernel)


def _add_image_parser(build_sub: Subparsers, shared: ParentParsers) -> None:
    bip = build_sub.add_parser(
        "image",
        parents=[
            shared.common,
            shared.kernel,
            shared.force,
            shared.force_compat,
            shared.variant,
        ],
        help="Build the VM base image for a target",
    )
    _add_target_arg(bip, required=True)
    bip.add_argument(
        "--no-lustre",
        action="store_true",
        help="Do not bake Lustre modules+userland into the image, "
        "even if staging is present",
    )
    bip.add_argument(
        "--lustre-tree",
        default=None,
        metavar="PATH",
        help="Path to Lustre source tree (default: cwd) -- used to "
        "find per-kernel Lustre staging to bake into the image",
    )
    bip.add_argument(
        "--base-only",
        action="store_true",
        help="Build only the image's package layers (no kernel modules or "
        "Lustre), which podman caches for the full image build",
    )
    bip.set_defaults(func=cmd_build_image)


def _add_lustre_parser(build_sub: Subparsers, shared: ParentParsers) -> None:
    # Note: build lustre's --force has a slightly different meaning
    # ("Clean and reconfigure before building") than the shared help text,
    # but the flag behaviour is identical.
    blp = build_sub.add_parser(
        "lustre",
        parents=[
            shared.common,
            shared.kernel,
            shared.force,
            shared.force_compat,
            shared.variant,
            shared.zfs,
        ],
        help="Build a Lustre source tree against the target kernel build-tree",
    )
    _add_target_arg(blp, required=True)
    blp.add_argument(
        "--lustre-tree", help="Path to Lustre source tree (default: cwd)"
    )
    blp.add_argument(
        "--enable-server",
        action="store_true",
        default=False,
        help="Force --enable-server (default: per targets.yaml)",
    )
    blp.add_argument(
        "--disable-server",
        action="store_true",
        default=False,
        help="Force --disable-server",
    )
    blp.add_argument(
        "--configure",
        help="Extra configure arguments (quoted string), e.g. "
        "--configure --with-o2ib=no.  The = form works too.",
    )
    blp.add_argument(
        "--lnds",
        default=None,
        metavar="LIST",
        help="Also build these hardware LNDs, comma-separated: kfi "
        "(kfilnd, against HPE's kfabric, built here for the kernel), "
        "efa (efalnd, against Amazon's efa_verbs.h), or all.  "
        "The modules ship and load, but no VM can bring up either "
        "network: both need hardware.",
    )
    blp.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="Parallel jobs (default: this build's share of the host build "
        "budget)",
    )
    blp.add_argument(
        "--dkms",
        action="store_true",
        default=False,
        help="Replace the staged modules, ZFS's too, with ones dkms built "
        "from Lustre's and ZFS's DKMS packages (RHEL family targets).  "
        "Implies --zfs for a server build.",
    )
    blp.add_argument(
        "--compile-only",
        action="store_true",
        default=False,
        help="Configure and make, and stop: no `make install`, nothing "
        "staged for deploy or an image (what `build check` runs)",
    )
    blp.set_defaults(func=cmd_build_lustre)


def _add_shell_parser(
    build_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    bshp = build_sub.add_parser(
        "shell",
        parents=[common],
        help="Enter build container with source mounted",
    )
    _add_target_arg(bshp, required=True)
    bshp.add_argument(
        "path",
        nargs="?",
        default=".",
        help="Path to mount in container (default: cwd)",
    )
    bshp.set_defaults(func=cmd_build_shell)


def _add_zfs_parser(build_sub: Subparsers, shared: ParentParsers) -> None:
    bzp = build_sub.add_parser(
        "zfs",
        parents=[shared.common, shared.kernel, shared.force],
        help="Build OpenZFS against the target's kernel build-tree",
    )
    _add_target_arg(bzp, required=True)
    bzp.add_argument(
        "--zfs-version",
        default=None,
        metavar="VER",
        help="OpenZFS release to build (default: the target's "
        "zfs.version in targets.yaml)",
    )
    bzp.add_argument(
        "--zfs-source",
        dest="zfs_source",
        default=None,
        metavar="DIR",
        help="Build OpenZFS from this source tree (a git checkout, or an "
        "unpacked tree) instead of a release, as version "
        "<META version>-src-<digest of its files>",
    )
    bzp.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="Parallel jobs (default: this build's share of the host build "
        "budget)",
    )
    bzp.set_defaults(func=cmd_build_zfs)


def _add_mofed_kmods_parser(
    build_sub: Subparsers, shared: ParentParsers
) -> None:
    bmkp = build_sub.add_parser(
        "mofed-kmods",
        parents=[shared.common, shared.kernel, shared.force, shared.variant],
        help="Build MOFED kernel modules against the target's Lustre-patched kernel",
    )
    _add_target_arg(bmkp, required=True)
    bmkp.set_defaults(func=cmd_build_mofed_kmods)


def _add_status_parser(
    build_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    bstp = build_sub.add_parser(
        "status",
        parents=[common],
        help="Show build status of all targets",
    )
    bstp.add_argument(
        "--why",
        action="store_true",
        help="For each stale artifact, name the input that changed "
        "(from the per-input digests its meta.json records)",
    )
    bstp.set_defaults(func=cmd_status)


def add_target_build_parser(
    target_sub: Subparsers, shared: ParentParsers
) -> None:
    """Register ``ltvm target build``."""
    # `target build` is an alias for `build all`: same args, same
    # handler.  Both spellings are supported because users reach for
    # either one (target-first vs. verb-first) -- keep them truly
    # interchangeable by sharing the argument-attach helper above.
    tbp = target_sub.add_parser(
        "build",
        parents=[
            shared.common,
            shared.kernel,
            shared.force,
            shared.force_compat,
            shared.variant,
            shared.zfs,
        ],
        help="Build container + kernel + image from scratch "
        "(alias for `build all`)",
    )
    _add_build_all_args(tbp)


def add_target_clean_parser(
    target_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    """Register ``ltvm target clean``."""
    tcp = target_sub.add_parser(
        "clean",
        parents=[common],
        help="Remove built artifacts for a target",
    )
    _add_target_arg(tcp, required=True)
    tcp.add_argument(
        "--all-arches",
        action="store_true",
        default=False,
        help="Wipe every arch under artifacts/<target>/",
    )
    add_force_removal_arg(tcp)
    tcp.set_defaults(func=cmd_clean)
