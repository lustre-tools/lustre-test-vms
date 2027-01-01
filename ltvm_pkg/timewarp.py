"""Build and stage the opt-in clock for an existing single VM."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from . import (
    artifact_lock,
    build_timeout,
    kernel_fit,
    kernel_store,
    module_build,
    release_package,
)
from .artifact_lock import build_lock
from .host_setup import check_podman_machine_macos, is_macos
from .paths import user_cache_root
from .target_config import TargetConfig
from .vm_state import ClusterInfo, ClusterNotFound, VMInfo, accel_for

SRC = Path(__file__).resolve().parents[1] / "timewarp"
FILES = ("Kbuild", "ltvm_timewarp.c")


def tickless_args(args: str) -> str:
    for word in args.replace('"', "").split():
        key, _, value = word.partition("=")
        if key.replace("-", "_") == "ntp_tick_adj" and not re.fullmatch(
            r"[+-]?(?:0[xX])?0+", value
        ):
            raise ValueError(f"--timewarp conflicts with --kernel-args {word}")
    # A time warp guest has the host's arch, and only x86_64 has IBT.
    arm = is_macos() or platform.machine() == "aarch64"
    for required in ("nohz=on", *(() if arm else ("ibt=off",))):
        key = required.split("=")[0] + "="
        modes = [arg for arg in args.split() if arg.startswith(key)]
        if modes and modes[-1] != required:
            raise ValueError(
                f"--timewarp conflicts with --kernel-args {modes[-1]}"
            )
        if not modes:
            args = f"{args} {required}".strip()
    # A task that waits for the host to read in its page leaves the vCPU
    # idle, and the clock would skip the wait: up to 70 ms seen in a fork,
    # whose RAM is a file.  Without these faults KVM holds the vCPU itself.
    if not arm and "no-kvmapf" not in args.split():
        args = f"{args} no-kvmapf"
    return args


X86_TARGETS = (
    "rocky8",
    "rocky9",
    "rocky10",
    "debian13",
    "mainline",
    "ubuntu2604-server",
)
# aarch64 guests, under KVM or on an Apple silicon Mac under HVF.
ARM_TARGETS = ("rocky9", "rocky10")


def check_platform(target: str, arch: str) -> None:
    if is_macos():
        if target not in ARM_TARGETS or accel_for(arch) != "hvf":
            raise RuntimeError(
                "--timewarp on macOS requires an aarch64 Rocky 9/10 guest "
                "on Apple silicon"
            )
        return
    targets = {"x86_64": X86_TARGETS, "aarch64": ARM_TARGETS}
    if (
        target not in targets.get(arch, ())
        or platform.machine() != arch
        or platform.system() != "Linux"
    ):
        raise RuntimeError(
            "--timewarp requires an x86_64 Rocky 8/9/10, Debian 13, "
            "mainline or Ubuntu 26.04 server KVM guest, or an aarch64 "
            "Rocky 9/10 one"
        )


def check_guest(vm: VMInfo) -> None:
    check_platform(vm.os_id, vm.arch)
    if vm.share_disks or vm.disks_from:
        raise RuntimeError("--timewarp cannot run with shared data disks")
    for name in ClusterInfo.all_names():
        try:
            nodes = ClusterInfo.load(name).get_nodes()
        except ClusterNotFound:
            continue
        if any(n.name == vm.name for n in nodes):
            raise RuntimeError(
                f"--timewarp cannot run on a member of cluster {name}"
            )


def build(vm: VMInfo) -> Path:
    from .cli.build import _podman_machine_autostop

    kernel = Path(vm.kernel)
    tree = kernel.parent / "build-tree"
    current = kernel_store.current_kernel(kernel.parent)
    if (
        not current
        or not kernel.is_file()
        or not kernel_store._same_file(kernel.stat(), current.stat())
    ):
        raise RuntimeError(
            "--timewarp needs the current kernel's matching build tree"
        )
    release = tree / "include/config/kernel.release"
    if not release.is_file() or release.read_text().strip() != vm.kver:
        raise RuntimeError(
            f"--timewarp needs a build tree for {vm.kver} at {tree}"
        )
    # The name says which build of the kernel the module is for, so a
    # module that is there fits, and stays what a reader found.
    digest = hashlib.sha256()
    for path in (SRC / f for f in FILES):
        digest.update(path.read_bytes())
    identity = {
        "kernel": vm.kver,
        **kernel_fit.contents(kernel.parent),
        **kernel_fit.generation(kernel.parent),
    }
    digest.update(json.dumps(identity, sort_keys=True).encode())
    out = user_cache_root() / "timewarp" / digest.hexdigest()
    ko = out / "ltvm_timewarp.ko"
    with build_lock(out):
        if not ko.is_file():
            target = TargetConfig(vm.os_id, arch=vm.arch or None)
            tag = target.container_tag
            check_podman_machine_macos()
            if not release_package.container_image_id(tag) and not (
                release_package.load_saved_container(target)
            ):
                raise RuntimeError(
                    f"--timewarp needs build container {tag}; "
                    f"run ltvm build container {vm.os_id}"
                )
            out.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(dir=out) as tmp:
                for name in FILES:
                    shutil.copyfile(SRC / name, Path(tmp) / name)
                # It takes a slot and does not wait for one.  The caller
                # holds the VM's deploy lock and has the guest ready to
                # start the suite, and a place behind Lustre builds can
                # take many minutes.  Going over the budget costs one
                # compiler process for a few seconds.
                with _podman_machine_autostop() as machine:
                    why = module_build.run(
                        "timewarp",
                        vm.kver,
                        tag,
                        "make -C /kbuild M=/src modules",
                        [f"{tree}:/kbuild:ro", f"{tmp}:/src"],
                        limit=build_timeout.TIMEWARP,
                        wait=False,
                    ).why
                    machine.success = not why
                if why:
                    raise RuntimeError(f"ltvm_timewarp build failed: {why}")
                (Path(tmp) / ko.name).replace(ko)
    return ko


def payload(vm: VMInfo, script: str) -> str:
    """One launch over the suite runner's existing text ssh transport."""
    try:
        with artifact_lock.using(Path(vm.kernel)):
            module = build(vm)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as archive:
            archive.add(module, arcname=module.name)
            archive.add(SRC / "guest.py", arcname="guest.py")
            info = tarfile.TarInfo("run.sh")
            data = script.encode()
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        return base64.b64encode(buf.getvalue()).decode()
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"could not prepare --timewarp: {e}") from e
