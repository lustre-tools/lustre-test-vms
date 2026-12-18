"""Build and stage the opt-in clock for an existing single VM."""

from __future__ import annotations

import base64
import hashlib
import io
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from . import kernel_store, shmrdma
from .target_config import TargetConfig
from .vm_state import ClusterInfo, ClusterNotFound, VMInfo
from .zfs_build import user_cache_root

SRC = Path(__file__).resolve().parents[1] / "virtual_clock"
FILES = ("Kbuild", "ltvm_clock.c")


def tickless_args(args: str) -> str:
    for word in args.replace('"', "").split():
        key, _, value = word.partition("=")
        if key.replace("-", "_") == "ntp_tick_adj" and not re.fullmatch(
            r"[+-]?(?:0[xX])?0+", value
        ):
            raise ValueError(
                f"--virtual-clock conflicts with --kernel-args {word}"
            )
    for required in ("nohz=on", "ibt=off"):
        key = required.split("=")[0] + "="
        modes = [arg for arg in args.split() if arg.startswith(key)]
        if modes and modes[-1] != required:
            raise ValueError(
                f"--virtual-clock conflicts with --kernel-args {modes[-1]}"
            )
        if not modes:
            args = f"{args} {required}".strip()
    return args


def check_platform(target: str, arch: str) -> None:
    if (
        target not in ("rocky9", "rocky10")
        or arch != "x86_64"
        or platform.machine() != "x86_64"
        or platform.system() != "Linux"
    ):
        raise RuntimeError(
            "--virtual-clock requires an x86_64 Rocky 9 or 10 KVM guest"
        )


def check_guest(vm: VMInfo) -> None:
    check_platform(vm.os_id, vm.arch)
    if vm.share_disks or vm.disks_from:
        raise RuntimeError("--virtual-clock cannot run with shared data disks")
    for name in ClusterInfo.all_names():
        try:
            nodes = ClusterInfo.load(name).get_nodes()
        except ClusterNotFound:
            continue
        if any(n.name == vm.name for n in nodes):
            raise RuntimeError(
                f"--virtual-clock cannot run on a member of cluster {name}"
            )


def build(vm: VMInfo) -> Path:
    kernel = Path(vm.kernel)
    tree = kernel.parent / "build-tree"
    current = kernel_store.current_kernel(kernel.parent)
    if (
        not current
        or not kernel.is_file()
        or not kernel_store._same_file(kernel.stat(), current.stat())
    ):
        raise RuntimeError(
            "--virtual-clock needs the current kernel's matching build tree"
        )
    release = tree / "include/config/kernel.release"
    if not release.is_file() or release.read_text().strip() != vm.kver:
        raise RuntimeError(
            f"--virtual-clock needs a build tree for {vm.kver} at {tree}"
        )
    digest = hashlib.sha256()
    for path in [
        tree / ".config",
        tree / "Module.symvers",
        *(SRC / f for f in FILES),
    ]:
        digest.update(path.read_bytes())
    digest.update(vm.kver.encode())
    out = user_cache_root() / "virtual-clock" / digest.hexdigest()
    ko = out / "ltvm_clock.ko"
    with shmrdma._kmod_lock(out):
        if not ko.is_file():
            out.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(dir=out) as tmp:
                for name in FILES:
                    shutil.copyfile(SRC / name, Path(tmp) / name)
                cmd = [
                    "podman",
                    "run",
                    "--rm",
                    "--security-opt",
                    "label=disable",
                    "-v",
                    f"{tree}:/kbuild:ro",
                    "-v",
                    f"{tmp}:/src",
                    "--entrypoint",
                    "make",
                    TargetConfig(vm.os_id).container_tag,
                    "-C",
                    "/kbuild",
                    "M=/src",
                    "modules",
                ]
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=180
                )
                if result.returncode:
                    raise RuntimeError(
                        f"ltvm_clock build failed: {result.stdout}{result.stderr}"
                    )
                (Path(tmp) / ko.name).replace(ko)
    return ko


def payload(vm: VMInfo, script: str) -> str:
    """One launch over the suite runner's existing text ssh transport."""
    try:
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
        raise RuntimeError(f"could not prepare --virtual-clock: {e}") from e
