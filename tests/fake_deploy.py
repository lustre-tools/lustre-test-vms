"""`ltvm cluster deploy` with its host and its guests faked, for the tests
of what reaches them."""

from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from ltvm_pkg import lustre_build, vm_cluster, zfs_build
from ltvm_pkg import lustre_deploy as ld
from ltvm_pkg.vm_state import ClusterInfo, VMInfo


class Target:
    """A TargetConfig that is right for any target."""

    os_family = "rhel"

    def __init__(
        self, name: str = "rocky9", arch: str = "x86_64", variant: str = "base"
    ) -> None:
        self.name, self.arch, self.variant = name, arch, variant
        self.output_dir = Path("/nonexistent", name, arch)

    def resolve_kernel(self, kernel: str | None) -> str:
        return kernel or "default"

    def kernel_output_dir(self, kernel: str) -> Path:
        return self.output_dir / "kernels" / kernel


def node(kernel: str = "k", **kw: Any) -> VMInfo:
    """The record of a VM that boots *kernel*."""
    given = {"name": "", "ip": "10.0.0.5", "os_id": "rocky9", **kw}
    return VMInfo(kernel=f"/a/kernels/{kernel}/vmlinuz", **given)


def lustre_tree(path: Path) -> Path:
    """Make *path* pass for a Lustre source tree."""
    for name in lustre_build.TREE_MARKERS:
        if not (path / name).exists():
            (path / name).mkdir(parents=True)
    return path


def staging_of(build: list[str]) -> Path:
    """Where an `ltvm build lustre` command puts what it builds."""
    said = dict(zip(build, build[1:]))
    return lustre_build.staging_path(
        said["--lustre-tree"],
        said["lustre"],
        arch=said["--arch"],
        kernel=said["--kernel"],
        variant=said.get("--variant", "base"),
    )


def build(cmd: list[str]) -> None:
    """Leave behind what that command does, as far as a deploy looks."""
    staging = staging_of(cmd)
    staging.mkdir(parents=True, exist_ok=True)
    (staging / "lustre.ko").touch()
    meta = {"zfs_version": "2.4.0"} if "--zfs" in cmd else {}
    (staging / ".ltvm-staging-meta.json").write_text(json.dumps(meta))


@contextlib.contextmanager
def faked(
    cluster: ClusterInfo,
    vms: VMInfo | Mapping[str, VMInfo],
    *,
    target: Any = Target,
    on_build: Callable[[list[str]], Any] = build,
) -> Iterator[SimpleNamespace]:
    """Run deploys of *cluster* against fakes.  Yields them: the `builds`
    run, what was `sent` (deploy_to_vm), `find_zfs`, `probe`, `plan` (the
    OST files), `local_sh` and `written`."""
    real_run = subprocess.run
    builds: list[list[str]] = []

    def load(name: str) -> VMInfo:
        vm = vms if isinstance(vms, VMInfo) else vms[name]
        return replace(vm, name=name)

    def run(cmd: list[str], *a: Any, **kw: Any) -> Any:
        if "build" not in cmd:  # find, git
            return real_run(cmd, *a, **kw)
        builds.append(cmd)
        on_build(cmd)
        return SimpleNamespace(returncode=0)

    def write(name: str, *a: Any) -> tuple[str, int, str]:
        return name, 0, ""

    vc = vm_cluster
    with (
        patch.object(ClusterInfo, "load", return_value=cluster),
        patch.object(ClusterInfo, "save") as save,
        patch.object(VMInfo, "load", side_effect=load),
        patch.object(VMInfo, "update_deploy"),
        patch.object(ld, "TargetConfig", side_effect=target),
        patch("ltvm_pkg.cli._gate_lustre_validation"),
        patch.object(subprocess, "run", side_effect=run),
        patch.object(ld, "deploy_to_vm", return_value={}) as sent,
        patch.object(ld, "fits_kernel"),
        patch.object(
            zfs_build, "find_zfs_staging", return_value=None
        ) as find_zfs,
        patch.object(vc, "probe_mgs_lnet") as probe,
        patch.object(vc, "plan_ost_files") as plan,
        patch.object(vc, "generate_local_sh", return_value="") as local_sh,
        patch.object(vc, "_write_cluster_local_sh", side_effect=write) as wrote,
        patch.object(vc, "_distribute_cluster_hosts", return_value=[]),
    ):
        yield SimpleNamespace(
            builds=builds,
            save=save,
            sent=sent,
            find_zfs=find_zfs,
            probe=probe,
            plan=plan,
            local_sh=local_sh,
            written=wrote,
        )


def deploy(name: str, tree: Path, **given: Any) -> None:
    """`ltvm cluster deploy` of a tree, with the options *given*."""
    args = {"name": name, "lustre_source": str(lustre_tree(tree))}
    vm_cluster.cmd_cluster_deploy(
        argparse.Namespace(**{**args, "mount": False, **given})
    )


def nodes(sent: MagicMock) -> list[str]:
    """The nodes that Lustre was sent to."""
    return sorted(c.args[0].name for c in sent.call_args_list)
