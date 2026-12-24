"""Build ltvm's own guest kernel modules on first use, cached per user."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path

from . import kernel_store, release_package, shmrdma
from .host_setup import check_podman_machine_macos
from .target_config import TargetConfig
from .vm_state import VMInfo
from .zfs_build import user_cache_root


def build(
    vm: VMInfo, src: Path, files: Iterable[str], name: str, what: str
) -> Path:
    """<name>.ko for *vm*'s kernel, from *files* in *src*.

    It is built in the target's container against the kernel artifact's
    build tree.  *what* names the feature in the errors.
    """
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
            f"{what} needs the current kernel's matching build tree"
        )
    release = tree / "include/config/kernel.release"
    if not release.is_file() or release.read_text().strip() != vm.kver:
        raise RuntimeError(f"{what} needs a build tree for {vm.kver} at {tree}")
    digest = hashlib.sha256()
    for path in [
        tree / ".config",
        tree / "Module.symvers",
        *(src / f for f in files),
    ]:
        digest.update(path.read_bytes())
    digest.update(vm.kver.encode())
    out = user_cache_root() / name.removeprefix("ltvm_") / digest.hexdigest()
    ko = out / f"{name}.ko"
    with shmrdma._kmod_lock(out):
        if not ko.is_file():
            target = TargetConfig(vm.os_id, arch=vm.arch or None)
            tag = target.container_tag
            check_podman_machine_macos()
            if not release_package.container_image_id(tag) and not (
                release_package.load_saved_container(target)
            ):
                raise RuntimeError(
                    f"{what} needs build container {tag}; "
                    f"run ltvm build container {vm.os_id}"
                )
            out.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(dir=out) as tmp:
                for f in files:
                    shutil.copyfile(src / f, Path(tmp) / f)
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
                    tag,
                    "-C",
                    "/kbuild",
                    "M=/src",
                    "modules",
                ]
                with _podman_machine_autostop() as machine:
                    result = subprocess.run(
                        cmd, capture_output=True, text=True, timeout=180
                    )
                    machine.success = result.returncode == 0
                if result.returncode:
                    raise RuntimeError(
                        f"{name} build failed: {result.stdout}{result.stderr}"
                    )
                (Path(tmp) / ko.name).replace(ko)
    return ko
