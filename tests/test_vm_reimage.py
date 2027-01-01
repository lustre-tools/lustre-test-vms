"""ltvm vm reimage: a new root disk under a VM that keeps the rest."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ltvm_pkg import artifact_lock, target_config, vm_commands
from ltvm_pkg.vm_state import VMInfo


@pytest.mark.usefixtures("ordinary_user")
class TestReimage:
    @pytest.fixture(autouse=True)
    def _host(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
        from ltvm_pkg import vm_state

        for d in ("SOCKETS", "OVERLAYS"):
            (tmp_path / d).mkdir()
            monkeypatch.setattr(vm_state, d, tmp_path / d)
        monkeypatch.setattr(vm_commands, "SOCKETS", tmp_path / "SOCKETS")
        self.image = tmp_path / "rocky9.ext4"
        self.image.write_text("image")
        self.kernel = tmp_path / "5.14-rhel9.8" / "vmlinuz"
        self.kernel.parent.mkdir()
        self.kernel.write_text("kernel")
        self.vm = VMInfo(
            name="co1-oss",
            ip="10.0.0.5",
            mac="52:54:00:00:00:01",
            ost_disks=1,
            os_id="rocky8",
            kver="4.18.0",
            image="/a/rocky8.ext4",
            kernel="/a/4.18-rhel8.10/vmlinuz",
            last_deploy=5,
            build_path="/tree",
        )
        self.vm.save()
        self.vm.overlay_path.write_text("old root")
        self.disk = self.vm.disk_paths()[0]
        self.disk.write_text("targets")
        self.order: list[str] = []
        self.create_fails = False

        def checked(cmd: list[str]) -> None:
            if "create" in cmd:
                Path(cmd[-1]).write_text(f"root over {cmd[5]}")
                if self.create_fails:
                    raise SystemExit(1)
            elif cmd[0] == "mv":
                self.order.append("swap")
                Path(cmd[-2]).replace(cmd[-1])
            elif cmd[0] == "rm":
                Path(cmd[-1]).unlink()

        def resolve(args: argparse.Namespace, nics: Any) -> tuple[Any, ...]:
            assert (args.arch, args.mem) == (self.vm.arch, self.vm.mem)
            return (
                None,
                str(self.image),
                str(self.kernel),
                "5.14.0",
                args.target,
                args.variant,
            )

        def started(vms: list[VMInfo], wait: int, kept: Any) -> None:
            self.order.append(f"start {VMInfo.load(vms[0].name).os_id}")

        with (
            patch.object(vm_commands.vm_claim, "require"),
            patch.object(vm_commands, "_checked", side_effect=checked),
            patch.object(
                vm_commands, "_resolve_os_and_kernel", side_effect=resolve
            ),
            patch.object(vm_commands, "_check_root_size_fits"),
            patch.object(vm_commands, "_sync_guests"),
            patch.object(
                vm_commands,
                "kill_qemu",
                side_effect=lambda vm: self.order.append("stop"),
            ),
            patch.object(vm_commands, "_start_vms", side_effect=started),
            patch.object(vm_commands, "is_running", return_value=True),
        ):
            yield

    def _reimage(self) -> None:
        vm_commands.cmd_reimage(
            argparse.Namespace(name="co1-oss", target="rocky9", kernel=None)
        )

    def test_what_it_picks_stays(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No record names the new image and kernel yet."""
        root = tmp_path / "artifacts"
        arch = root / "rocky9" / self.vm.arch
        arch.mkdir(parents=True)
        monkeypatch.setattr(target_config, "ARTIFACTS_DIR", root)
        seen = []

        def check(*a: object) -> None:
            with artifact_lock.picked(arch) as picked:
                seen.append(picked)

        monkeypatch.setattr(vm_commands, "_check_root_size_fits", check)
        self._reimage()
        assert seen == [True]

    def test_only_the_root_disk_is_new(self) -> None:
        self._reimage()
        assert self.order == ["stop", "swap", "start rocky9"]
        vm = VMInfo.load("co1-oss")
        assert vm.overlay_path.read_text() == f"root over {self.image}"
        assert self.disk.read_text() == "targets"
        assert (vm.ip, vm.mac, vm.ost_disks) == (
            self.vm.ip,
            self.vm.mac,
            self.vm.ost_disks,
        )
        assert (vm.image, vm.kernel, vm.kver) == (
            str(self.image),
            str(self.kernel),
            "5.14.0",
        )
        # The Lustre an earlier deploy put on it went with the old root.
        assert (vm.last_deploy, vm.build_path) == (0, "")

    def test_a_failed_create_leaves_the_vm_as_it_was(self) -> None:
        self.create_fails = True
        with pytest.raises(SystemExit):
            self._reimage()
        assert self.order == []
        assert self.vm.overlay_path.read_text() == "old root"
        assert VMInfo.load("co1-oss").os_id == "rocky8"
        assert not list(self.vm.overlay_path.parent.glob(".*.new"))
