"""Build and stage the opt-in clock for an existing single VM."""

from __future__ import annotations

import base64
import io
import platform
import re
import subprocess
import tarfile
from pathlib import Path

from . import artifact_lock, guest_kmod
from .host_setup import is_macos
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
ARM_TARGETS = ("rocky9", "rocky9-64k", "rocky10", "rocky10-64k")


def check_platform(target: str, arch: str) -> None:
    if is_macos():
        if target not in ARM_TARGETS or accel_for(arch) != "hvf":
            raise RuntimeError(
                "--timewarp on macOS requires an aarch64 Rocky 9/10 guest "
                "(64K pages too) on Apple silicon"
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
            "Rocky 9/10 one (64K pages too)"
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
    return guest_kmod.build(vm, SRC, FILES, "ltvm_timewarp", "--timewarp")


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
