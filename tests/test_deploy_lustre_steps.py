"""cmd_deploy step by step: what each one refuses, prints and holds.

test_deploy.py covers the common paths; these pin the rarer ones, and
the order of the locks around the build, the refresh and the stream.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from ltvm_pkg import (
    artifact_lock,
    e2fsprogs,
    lustre_build,
    lustre_deploy,
    staging_sources,
    vm_claim,
    vm_fork,
    zfs_build,
)
from ltvm_pkg import cli as cli_mod
from ltvm_pkg.cli import deploy as cli_deploy
from ltvm_pkg.vm_state import VMInfo, VMNotFound
from tests.test_deploy import _make_vm, _setup_lustre_tree

VM = "co1-steps"
KERNEL = "5.14-rhel9.7"


class Deploy:
    """cmd_deploy with the build, the guest and the locks recorded."""

    def __init__(self, root: Path, mp: pytest.MonkeyPatch) -> None:
        self.mp = mp
        self.events: list[str] = []
        self.kernels = root / "artifacts" / "kernels"
        self.tree = root / "lustre-release"
        _setup_lustre_tree(self.tree)
        self.fresh = True
        self.built_modules = True
        self.meta: dict[str, Any] = {"kernel_version": "5.14.0-staged"}
        self.build_cmd: list[str] = []
        self.sent: dict[str, Any] = {}

        mp.delenv("SUDO_USER", raising=False)
        mp.setattr("ltvm_pkg.vm_state.SOCKETS", root)
        self.vm = _make_vm(name=VM, ip="10.0.0.50")
        self.vm.os_id = "rocky9"
        self.vm.save()

        self.tc = MagicMock()
        self.tc.os_family = "rhel"
        self.tc.arch = "x86_64"
        self.tc.output_dir = root / "artifacts"
        self.tc.resolve_kernel.side_effect = lambda k: k or KERNEL
        self.tc.kernel_output_dir.side_effect = lambda kernel: (
            self.kernels / kernel
        )
        self.target_config = MagicMock(return_value=self.tc)

        mp.setattr(lustre_deploy, "TargetConfig", self.target_config)
        mp.setattr(cli_mod, "_gate_lustre_validation", self._gate)
        mp.setattr(lustre_deploy, "deploy_to_vm", self._deploy_to_vm)
        mp.setattr(lustre_deploy, "targets_unformatted", lambda vm: False)
        mp.setattr(subprocess, "run", self._build)
        mp.setattr(lustre_deploy, "staging_is_fresh", self._staging_is_fresh)
        mp.setattr(lustre_deploy, "warn_version", lambda *a: None)
        mp.setattr(lustre_deploy, "refresh_staged_sources", self._refresh)
        mp.setattr(lustre_deploy, "read_staging_meta", lambda s: self.meta)
        mp.setattr(staging_sources, "needs_refresh", self._needs_refresh)
        mp.setattr(lustre_build, "build_turn", self._lock("build turn"))
        mp.setattr(artifact_lock, "using", self._lock("artifacts"))
        mp.setattr(lustre_build, "staging_lock", self._staging_lock)

    @property
    def staging(self) -> Path:
        return lustre_build.staging_path(
            self.tree,
            "rocky9",
            arch=self.vm.arch,
            kernel=KERNEL,
            variant=self.vm.variant,
        )

    def _lock(self, name: str) -> Callable[..., Any]:
        @contextlib.contextmanager
        def lock(*a: Any) -> Iterator[None]:
            self.events.append(f"+{name}")
            try:
                yield
            finally:
                self.events.append(f"-{name}")

        return lock

    def _staging_lock(self, staging: Path, *, exclusive: bool) -> Any:
        return self._lock("exclusive" if exclusive else "shared")()

    def _staging_is_fresh(self, *a: Any, **kw: Any) -> bool:
        self.events.append("check")
        return self.fresh

    def _gate(self, *a: Any, **kw: Any) -> None:
        self.events.append("gate")

    def _build(self, cmd: list[str], **kw: Any) -> Any:
        self.events.append("build")
        self.build_cmd = cmd
        self.build_stdout = kw["stdout"]
        self.staging.mkdir(parents=True)
        if self.built_modules:
            (self.staging / "lustre.ko").write_text("")
        return SimpleNamespace(returncode=0)

    def _needs_refresh(self, *a: Any) -> bool:
        self.events.append("compare")
        return False

    def _refresh(self, *a: Any, **kw: Any) -> None:
        self.events.append("refresh")

    def _deploy_to_vm(
        self, vm: VMInfo, staging: Path, **kw: Any
    ) -> dict[str, Any]:
        self.events.append("stream")
        self.sent = {"staging": staging, **kw}
        return {}

    def bundle(self) -> Path:
        """A Lustre that `ltvm fetch` unpacked for the VM's kernel."""
        snap = self.kernels / KERNEL / "lustre-artifacts"
        snap.mkdir(parents=True)
        (snap / ".ltvm-snapshot.json").write_text("{}")
        return snap

    def __call__(self, **flags: Any) -> int:
        args = argparse.Namespace(
            **{
                "vm": VM,
                "lustre_tree": str(self.tree),
                "mount": False,
                "json": False,
                "force_compat": False,
                **flags,
            }
        )
        return cli_deploy.cmd_deploy(args)


@pytest.fixture
def deploy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Deploy:
    return Deploy(tmp_path, monkeypatch)


def _raise(e: Exception) -> Callable[..., Any]:
    def fn(*a: Any, **kw: Any) -> Any:
        raise e

    return fn


# ── refusals before anything is built ────────────────────


def test_a_vm_claimed_meanwhile_is_refused(
    deploy: Deploy, capsys: pytest.CaptureFixture[str]
) -> None:
    held = vm_claim.ClaimHeld("co1-steps is claimed by s1")
    deploy.mp.setattr(vm_claim, "auto_claim", _raise(held))
    assert deploy() == 1
    assert capsys.readouterr() == ("", f"error: {held}\n")
    deploy.target_config.assert_not_called()


@pytest.mark.parametrize(
    ("ost_pi", "flags", "error"),
    [
        (
            "",
            {"zfs_version": "2.4.0", "zfs_source": "/src/zfs"},
            "pass --zfs-version or --zfs-source, not both",
        ),
        (
            "",
            {"zfs_source": "/no/such/tree"},
            "--zfs-source /no/such/tree is not an OpenZFS source tree (no "
            "META or module/)",
        ),
        (
            "",
            {"zfs_arc_max": "lots"},
            "--zfs-arc-max: zfs_arc_max 'lots': give auto, off, a "
            "percentage (30%) or a size (768M, 1G)",
        ),
        ("", {"e2fsprogs": "/no/such/rpms"}, "no such e2fsprogs"),
        (
            "",
            {"zfs": True, "userspace_only": True},
            "--zfs and --userspace-only are incompatible: a userspace-only "
            "deploy ships no kernel modules (--fstype zfs alone keeps a VM "
            "or a cluster that already has ZFS on it)",
        ),
        *(
            (
                "crc",
                flags,
                "--ost-pi requires ldiskfs and the VM's configured OSTs",
            )
            for flags in ({"zfs": True}, {"ram_osts": 2}, {"ost_count": 1})
        ),
    ],
)
def test_options_refused(
    deploy: Deploy,
    capsys: pytest.CaptureFixture[str],
    ost_pi: str,
    flags: dict[str, Any],
    error: str,
) -> None:
    deploy.mp.setattr(
        e2fsprogs, "check", _raise(e2fsprogs.E2fsprogsError(error))
    )
    deploy.vm.ost_pi = ost_pi
    deploy.vm.save()
    assert deploy(json=True, **flags) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert json.loads(err) == {"error": error}
    assert deploy.events == []


# ── what the deploy ships ────────────────────────────────


def test_an_explicit_target_is_not_detected(
    deploy: Deploy, capsys: pytest.CaptureFixture[str]
) -> None:
    deploy.vm.os_id = ""
    deploy.vm.save()
    assert deploy(target="rocky9") == 0
    assert "Auto-detected" not in capsys.readouterr().out
    assert deploy.target_config.call_args.args == ("rocky9",)


def test_arc_max_and_e2fsprogs_reach_the_vm(
    deploy: Deploy, capsys: pytest.CaptureFixture[str]
) -> None:
    deploy.mp.setattr(e2fsprogs, "check", lambda s: f"/abs/{s}")

    def install(vm: VMInfo, source: str) -> str:
        deploy.events.append(f"install {source}")
        return "1.47.3-wc1"

    deploy.mp.setattr(e2fsprogs, "install", install)
    assert deploy(zfs_arc_max=" 030% ", e2fsprogs="rpms") == 0
    assert deploy.sent["zfs_arc_max"] == "30%"
    out = capsys.readouterr().out
    assert f"  {VM}: installed 1.47.3-wc1 from /abs/rpms\n" in out
    # Under the lock still, and after the stream.
    assert deploy.events[-4:] == [
        "+shared",
        "stream",
        "install /abs/rpms",
        "-shared",
    ]
    record = json.loads(VMInfo.load(VM).setup_source)
    assert record["unsupported"] is True

    assert deploy(json=True, e2fsprogs="rpms") == 0
    assert json.loads(capsys.readouterr().out)["mounted"] is False


def test_userspace_only_is_quiet_under_json(
    deploy: Deploy, capsys: pytest.CaptureFixture[str]
) -> None:
    deploy.staging.mkdir(parents=True)
    assert deploy(userspace_only=True, json=True) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["staging"] == str(deploy.staging)
    assert err == ""
    assert "check" not in deploy.events and "gate" not in deploy.events


# ── the build it runs ────────────────────────────────────


def test_the_build_gets_everything_the_vm_and_flags_say(
    deploy: Deploy,
) -> None:
    deploy.mp.setenv("SUDO_USER", "alice")
    deploy.vm.variant = "mofed-24"
    deploy.vm.kernel = f"/a/kernels/{KERNEL}/vmlinuz"
    deploy.vm.save()
    deploy.meta["zfs_version"] = "2.3.4"
    deploy.mp.setattr(zfs_build, "find_zfs_staging", lambda *a, **k: None)
    rc = deploy(
        json=True,
        configure="--enable-x --with-y",
        lnds="o2ib",
        dkms=True,
        zfs_version="2.3.4",
        force_compat=True,
    )
    assert rc == 0
    assert deploy.build_cmd == [
        "sudo",
        "-u",
        "alice",
        sys.executable,
        str(Path(cli_deploy.__file__).resolve().parents[2] / "ltvm"),
        "build",
        "lustre",
        "rocky9",
        "--lustre-tree",
        str(deploy.tree),
        "--kernel",
        KERNEL,
        "--arch",
        "x86_64",
        "--variant",
        "mofed-24",
        "--force-compat",
        "--configure=--enable-x --with-y",
        "--lnds",
        "o2ib",
        "--zfs",
        "--zfs-version",
        "2.3.4",
        "--dkms",
    ]
    assert deploy.build_stdout.fileno() == sys.stderr.fileno()


def test_a_kernel_path_without_a_directory_is_the_targets_default(
    deploy: Deploy,
) -> None:
    deploy.fresh = False
    deploy.vm.kernel = "vmlinuz"
    deploy.vm.save()
    assert deploy() == 0
    at = deploy.build_cmd.index("--kernel")
    assert deploy.build_cmd[at + 1] == KERNEL
    assert deploy.build_stdout is None


def test_a_build_that_stages_no_modules_is_an_error(
    deploy: Deploy, capsys: pytest.CaptureFixture[str]
) -> None:
    deploy.fresh = deploy.built_modules = False
    assert deploy(json=True) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert json.loads(err) == {
        "error": "Lustre build succeeded but no staging with modules for rocky9"
    }
    # The turn is given back, and nothing after it runs.
    assert deploy.events == [
        "+build turn",
        "check",
        "gate",
        "build",
        "-build turn",
    ]


# ── locks ────────────────────────────────────────────────


def test_locks_of_a_deploy_that_builds_with_zfs(deploy: Deploy) -> None:
    """None is held while the build child runs, which takes the staging
    lock itself, and both stay held to the end of the stream."""
    deploy.fresh = False
    deploy.meta["zfs_version"] = "2.4.0"

    def find(*a: Any, **kw: Any) -> Path:
        deploy.events.append("find zfs")
        return deploy.tree

    deploy.mp.setattr(zfs_build, "find_zfs_staging", find)
    assert deploy() == 0
    assert deploy.events == [
        "+build turn",
        "check",
        "gate",
        "build",
        "-build turn",
        "+shared",
        "compare",
        "-shared",
        "+shared",
        "+artifacts",
        "find zfs",
        "stream",
        "-artifacts",
        "-shared",
    ]


def test_locks_of_a_bundled_deploy(deploy: Deploy) -> None:
    """What fetch replaces is under its lock alone; nothing is refreshed."""
    snap = deploy.bundle()
    assert deploy(lustre_tree=None) == 0
    assert deploy.sent["staging"] == snap
    assert deploy.events == ["+artifacts", "stream", "-artifacts"]


def test_a_staging_that_cannot_be_compared_is_refreshed_alone(
    deploy: Deploy,
) -> None:
    deploy.mp.setattr(
        staging_sources, "needs_refresh", _raise(OSError("stale handle"))
    )
    assert deploy() == 0
    at = deploy.events.index("refresh")
    assert deploy.events[at - 1 : at + 2] == [
        "+exclusive",
        "refresh",
        "-exclusive",
    ]


# ── ZFS ──────────────────────────────────────────────────


def test_a_missing_zfs_build_names_the_rebuild(
    deploy: Deploy, capsys: pytest.CaptureFixture[str]
) -> None:
    deploy.meta["zfs_version"] = "2.4.0"
    deploy.mp.setattr(
        zfs_build,
        "find_zfs_staging",
        _raise(zfs_build.ZfsBuildError("no zfs.ko in /x")),
    )
    assert deploy(json=True) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert json.loads(err) == {
        "error": "no zfs.ko in /x",
        "hint": f"Rebuild Lustre with it: ltvm build lustre rocky9 "
        f"--lustre-tree {deploy.tree} --kernel {KERNEL} --zfs-version "
        f"2.4.0 --force",
    }
    assert deploy.events[-3:] == ["+artifacts", "-artifacts", "-shared"]


def test_a_dkms_staging_says_what_it_ships(
    deploy: Deploy, capsys: pytest.CaptureFixture[str]
) -> None:
    deploy.meta |= {
        "zfs_version": "2.4.0",
        "dkms": {"zfs": "zfs-dkms-2.4.0", "package": "lustre-zfs-dkms-2.17"},
    }
    deploy.mp.setattr(
        zfs_build, "find_zfs_staging", lambda *a, **k: deploy.tree
    )
    assert deploy() == 0
    assert (
        "  Shipping ZFS 2.4.0\n"
        "  Shipping DKMS modules: zfs-dkms-2.4.0, lustre-zfs-dkms-2.17\n"
    ) in capsys.readouterr().out


def test_zfs_from_a_bundle_without_it_is_refused(
    deploy: Deploy, capsys: pytest.CaptureFixture[str]
) -> None:
    deploy.bundle()
    assert deploy(lustre_tree=None, zfs=True) == 1
    assert (
        "error: ZFS was requested but the Lustre staging being deployed was "
        "not built with it\n"
        "hint: This happens with a bundled snapshot"
    ) in capsys.readouterr().err
    assert deploy.events == ["+artifacts", "-artifacts"]


# ── after the stream ─────────────────────────────────────


def test_a_fork_queue_is_told_what_was_deployed(
    deploy: Deploy, tmp_path: Path
) -> None:
    deploy.vm.fork_ram = "/dev/shm/ram"
    deploy.vm.save()
    deploy.mp.setattr(vm_fork, "staging_id", lambda s: "id-1")
    deploy.mp.delenv(vm_fork.DEPLOY_STAMP, raising=False)
    assert deploy() == 0
    stamp = tmp_path / "stamp"
    deploy.mp.setenv(vm_fork.DEPLOY_STAMP, str(stamp))
    assert deploy() == 0
    assert json.loads(stamp.read_text()) == [str(deploy.staging), "id-1"]


@pytest.mark.parametrize(
    ("e", "warning"),
    [
        (PermissionError("sudo"), "deploy metadata not recorded"),
        (VMNotFound(VM), f"{VM}: it was destroyed mid-deploy"),
    ],
)
def test_a_deploy_that_cannot_be_recorded_still_succeeds(
    deploy: Deploy,
    capsys: pytest.CaptureFixture[str],
    e: Exception,
    warning: str,
) -> None:
    deploy.mp.setattr(VMInfo, "update_deploy", _raise(e))
    assert deploy() == 0
    out, err = capsys.readouterr()
    assert out.endswith(f"  Deployed Lustre to {VM}\n")
    assert warning in err
    assert deploy(json=True) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["mounted"] is False
    assert err == ""


def test_unformatted_targets_are_pointed_out(
    deploy: Deploy, capsys: pytest.CaptureFixture[str]
) -> None:
    deploy.mp.setattr(lustre_deploy, "targets_unformatted", lambda vm: True)
    assert deploy() == 0
    assert f"`ltvm llmount {VM}`" in capsys.readouterr().out
