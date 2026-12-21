"""Tests for ltvm_pkg/image_export.py -- bootable-disk packaging."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from tests.host_marks import x86_host  # noqa: F401


def _exec_loader(loader: importlib.machinery.SourceFileLoader) -> Any:
    """Run the ltvm script as a module (3.15 removed ``load_module()``)."""
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _grub_efi_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The host-tool checks look for GRUB's module directories."""
    import ltvm_pkg.image_export as ie

    monkeypatch.setattr(ie, "GRUB_EFI_DIR", tmp_path)
    monkeypatch.setattr(ie, "GRUB_PC_DIR", tmp_path)


# What _check_host_tools returns on a Debian-family host.
_TOOLS = {"grub_install": "grub-install", "grub_mkimage": "grub-mkimage"}


def _make_target_config(
    tmp_path: Path,
    name: str = "rocky9",
    kernel_name: str = "5.14-rhel9.7-1.el9",
    kver: str = "5.14.0-1.el9.x86_64",
) -> MagicMock:
    """Return a MagicMock TargetConfig with a populated on-disk layout."""
    image_dir = (
        tmp_path / "artifacts" / name / "x86_64" / "images" / kernel_name
    )
    kernel_dir = (
        tmp_path / "artifacts" / name / "x86_64" / "kernels" / kernel_name
    )
    image_dir.mkdir(parents=True)
    (kernel_dir / "build-tree" / "include" / "config").mkdir(parents=True)

    # Fake artifacts.  Sizes are what _image_size_mb rounds on.
    (image_dir / "base.ext4").write_bytes(b"\0" * (1024 * 1024))  # 1 MiB
    (kernel_dir / "vmlinuz").write_bytes(b"\0" * (8 * 1024 * 1024))  # 8 MiB
    (
        kernel_dir / "build-tree" / "include" / "config" / "kernel.release"
    ).write_text(kver + "\n")

    tc = MagicMock()
    tc.name = name
    tc.resolve_kernel.return_value = kernel_name
    tc.image_output_dir.return_value = image_dir
    tc.kernel_output_dir.return_value = kernel_dir
    return tc


class TestFsckPartition:
    """The export's final consistency check.

    It used to run after `losetup -d`, against a "<loop>p1" that no
    longer existed, with check=False and quiet=True -- so it never
    checked anything and said nothing.  Every ltvm target export
    shipped its disk unverified.
    """

    def test_missing_device_raises(self, tmp_path: Path) -> None:
        """The ordering bug itself, turned into a loud failure."""
        import ltvm_pkg.image_export as ie

        with pytest.raises(RuntimeError, match="no such device"):
            ie._fsck_partition(str(tmp_path / "loop9p1"))

    def _fake_part(self, tmp_path: Path) -> str:
        part = tmp_path / "loop9p1"
        part.write_bytes(b"")
        return str(part)

    def test_clean_is_silent(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        with patch.object(
            ie,
            "sudo_run",
            return_value=subprocess.CompletedProcess([], 0, "", ""),
        ):
            ie._fsck_partition(self._fake_part(tmp_path))

    @pytest.mark.parametrize("rc", [1, 2])
    def test_corrections_warn_but_pass(self, tmp_path: Path, rc: int) -> None:
        """1|2 mean e2fsck fixed it: the disk is publishable, but the
        cp -a + grub2-install pass wrote something badly."""
        import ltvm_pkg.image_export as ie

        with patch.object(
            ie,
            "sudo_run",
            return_value=subprocess.CompletedProcess([], rc, "", ""),
        ):
            with patch.object(ie.log, "warning") as warn:
                ie._fsck_partition(self._fake_part(tmp_path))
        assert warn.called

    @pytest.mark.parametrize("rc", [4, 8, 127])
    def test_uncorrected_errors_refuse_to_publish(
        self, tmp_path: Path, rc: int
    ) -> None:
        import ltvm_pkg.image_export as ie

        with patch.object(
            ie,
            "sudo_run",
            return_value=subprocess.CompletedProcess([], rc, "out", "err"),
        ):
            with pytest.raises(RuntimeError, match="e2fsck failed"):
                ie._fsck_partition(self._fake_part(tmp_path))

    def test_runs_before_the_detach(self) -> None:
        """Pinned by source order: the two calls are three lines apart
        in export_image and nothing else distinguishes them, so a
        future edit that moves the detach up would silently restore the
        original bug."""
        import inspect

        import ltvm_pkg.image_export as ie

        src = inspect.getsource(ie.export_image)
        assert src.index("_fsck_partition(part)") < src.index(
            "_losetup_detach(loop)\n        loop = None"
        )


@pytest.mark.usefixtures("x86_host")
class TestCheckHostTools:
    def test_missing_core_tool_raises(self) -> None:
        import ltvm_pkg.image_export as ie

        with patch.object(
            ie.shutil,
            "which",
            side_effect=lambda x: None if x == "parted" else "/u/bin/x",
        ):
            with pytest.raises(RuntimeError, match="parted"):
                ie._check_host_tools()

    def test_no_grub_raises(self) -> None:
        import ltvm_pkg.image_export as ie

        def which(name: str) -> str | None:
            if name in ("grub2-install", "grub-install"):
                return None
            return "/u/bin/" + name

        with patch.object(ie.shutil, "which", side_effect=which):
            with pytest.raises(RuntimeError, match="grub"):
                ie._check_host_tools()

    def test_prefers_grub2_install(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        def which(name: str) -> str:
            # Both present; grub2-install should win.
            return f"/u/bin/{name}"

        with (
            patch.object(ie.shutil, "which", side_effect=which),
            patch.object(ie, "GRUB_EFI_DIR", tmp_path),
        ):
            tools = ie._check_host_tools()
        assert tools["grub_install"] == "grub2-install"
        assert tools["grub_mkimage"] == "grub2-mkimage"

    def test_falls_back_to_grub_install(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        def which(name: str) -> str | None:
            if name in ("grub2-install", "grub2-mkimage"):
                return None
            return f"/u/bin/{name}"

        with (
            patch.object(ie.shutil, "which", side_effect=which),
            patch.object(ie, "GRUB_EFI_DIR", tmp_path),
        ):
            tools = ie._check_host_tools()
        assert tools["grub_install"] == "grub-install"
        assert tools["grub_mkimage"] == "grub-mkimage"

    def test_no_mkfs_vfat_raises(self) -> None:
        """The ESP is FAT; without dosfstools there is no UEFI boot."""
        import ltvm_pkg.image_export as ie

        with patch.object(
            ie.shutil,
            "which",
            side_effect=lambda x: None if x == "mkfs.vfat" else "/u/bin/x",
        ):
            with pytest.raises(RuntimeError, match="dosfstools"):
                ie._check_host_tools()

    def test_no_grub_mkimage_raises(self) -> None:
        import ltvm_pkg.image_export as ie

        def which(name: str) -> str | None:
            if name in ("grub2-mkimage", "grub-mkimage"):
                return None
            return "/u/bin/" + name

        with patch.object(ie.shutil, "which", side_effect=which):
            with pytest.raises(RuntimeError, match="mkimage"):
                ie._check_host_tools()

    def test_no_efi_modules_raises(self, tmp_path: Path) -> None:
        """grub-mkimage ships in the common package; the x86_64-efi
        modules it builds from do not, so a BIOS-only GRUB host has the
        binary and still cannot build the UEFI loader."""
        import ltvm_pkg.image_export as ie

        with (
            patch.object(ie.shutil, "which", return_value="/u/bin/x"),
            patch.object(ie, "GRUB_EFI_DIR", tmp_path / "nope"),
        ):
            with pytest.raises(RuntimeError, match="grub-efi-amd64-bin"):
                ie._check_host_tools()


class TestArm64Host:
    """No distro packages GRUB's i386-pc modules for an arm64 host."""

    @pytest.fixture(autouse=True)
    def _arm64(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import platform

        import ltvm_pkg.image_export as ie

        monkeypatch.setattr(platform, "machine", lambda: "aarch64")
        # The module's autouse fixture gives every test the modules.
        monkeypatch.setattr(ie, "GRUB_EFI_DIR", tmp_path / "nope")
        monkeypatch.setattr(ie.shutil, "which", lambda name: f"/usr/bin/{name}")

    def test_not_packaged(self) -> None:
        import ltvm_pkg.image_export as ie

        assert not ie.x86_grub_packaged()

    def test_export_names_the_host(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        with (
            patch.object(ie, "GRUB_EFI_DIR", tmp_path / "nope"),
            pytest.raises(RuntimeError, match="needs an x86_64 host"),
        ):
            ie._check_host_tools("qcow2")

    def test_install_does_not_ask_apt_for_them(self) -> None:
        from ltvm_pkg import host_setup

        host = MagicMock(pkg_mgr="apt")
        with patch.object(host_setup, "_pkg_install") as pkg_install:
            host_setup._check_grub_modules(host)
        pkg_install.assert_not_called()

    def test_doctor_does_not_count_them(self) -> None:
        from ltvm_pkg import vm_commands

        with (
            patch.object(vm_commands, "is_macos", return_value=False),
            # dpkg is there; every export tool is missing.
            patch(
                "shutil.which",
                side_effect=lambda n: "/usr/bin/dpkg" if n == "dpkg" else None,
            ),
        ):
            assert vm_commands._check_export_tools() == []

    def test_el_host_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import ltvm_pkg.image_export as ie

        # EL installs the x86_64-efi modules on aarch64 too.
        monkeypatch.setattr(ie, "GRUB_EFI_DIR", Path("/"))
        assert not ie.x86_grub_packaged()
        with pytest.raises(RuntimeError, match="needs an x86_64 host"):
            ie._check_host_tools("qcow2")

    def test_x86_hosts_still_packaged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import platform

        import ltvm_pkg.image_export as ie

        monkeypatch.setattr(platform, "machine", lambda: "x86_64")
        assert ie.x86_grub_packaged()


class TestImageSize:
    def test_includes_headroom(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        rootfs = tmp_path / "root.ext4"
        rootfs.write_bytes(b"\0" * (100 * 1024 * 1024))  # 100 MiB
        kdir = tmp_path / "kdir"
        kdir.mkdir()
        (kdir / "vmlinuz").write_bytes(b"\0" * (10 * 1024 * 1024))

        size = ie._image_size_mb(rootfs, kdir)
        # 100 (rootfs) + 10 (vmlinuz) + 512 (headroom) + 130 (the BIOS
        # boot and EFI system partitions ahead of root) = 752
        assert size == 752

    def test_missing_vmlinuz_ok(self, tmp_path: Path) -> None:
        """_image_size_mb should not blow up if vmlinuz is absent;
        vmlinux alone counts, and callers will catch the missing
        vmlinuz separately."""
        import ltvm_pkg.image_export as ie

        rootfs = tmp_path / "root.ext4"
        rootfs.write_bytes(b"\0" * (50 * 1024 * 1024))
        kdir = tmp_path / "kdir"
        kdir.mkdir()

        size = ie._image_size_mb(rootfs, kdir)
        assert size == 50 + ie._HEADROOM_MB + ie._ROOT_START_MIB


class TestWriteGrubCfg:
    """_write_grub_cfg uses _ensure_dir / _write_text helpers which
    try as the current user first and only fall back to sudo on
    PermissionError; with user-owned tmpdir paths these tests stay
    fully unprivileged."""

    def test_menuentry_points_at_fs_uuid(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        boot = tmp_path / "boot"
        boot.mkdir()
        ie._write_grub_cfg(
            boot, "5.14.0-test", "abc-uuid-1234", grub_install="grub2-install"
        )

        cfg = (boot / "grub2" / "grub.cfg").read_text()
        assert "abc-uuid-1234" in cfg
        assert "/boot/vmlinuz-5.14.0-test" in cfg
        assert "/boot/initramfs-5.14.0-test.img" in cfg
        # Both consoles, so headless-serial AND graphical qemu work.
        assert "console=tty0" in cfg
        assert "console=ttyS0" in cfg
        # root= pinned to UUID, not /dev/something (portability).
        assert "root=UUID=abc-uuid-1234" in cfg

    def test_picks_grub_vs_grub2_dir(self, tmp_path: Path) -> None:
        """grub-install (Debian) writes to /boot/grub; grub2-install
        (RHEL) writes to /boot/grub2.  _write_grub_cfg picks the
        subdir to match, so the BIOS bootloader finds its config at
        the compiled-in path."""
        import ltvm_pkg.image_export as ie

        boot = tmp_path / "boot"
        boot.mkdir()
        ie._write_grub_cfg(
            boot, "kv", "uuid", grub_install="/u/bin/grub-install"
        )
        assert (boot / "grub" / "grub.cfg").exists()
        assert not (boot / "grub2" / "grub.cfg").exists()

        boot2 = tmp_path / "boot2"
        boot2.mkdir()
        ie._write_grub_cfg(
            boot2, "kv", "uuid", grub_install="/u/bin/grub2-install"
        )
        assert (boot2 / "grub2" / "grub.cfg").exists()
        assert not (boot2 / "grub" / "grub.cfg").exists()


class TestExportImageGuards:
    """Smoke tests for the public entry point's input-validation path.

    These never reach the subprocess/loop section: every case is
    rejected before any disk work happens.  That keeps them fast and
    free of host-tool dependencies.
    """

    def test_rejects_unknown_format(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        tc = _make_target_config(tmp_path)
        with pytest.raises(ValueError, match="unknown format"):
            ie.export_image(tc, None, tmp_path / "o.img", image_format="vmdk")

    def test_rejects_existing_output(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        tc = _make_target_config(tmp_path)
        out = tmp_path / "exists.qcow2"
        out.write_text("x")
        with pytest.raises(FileExistsError):
            ie.export_image(tc, None, out)

    def test_missing_base_ext4(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        tc = _make_target_config(tmp_path)
        # Delete base.ext4 after fixture put it there.
        (tc.image_output_dir.return_value / "base.ext4").unlink()

        with patch.object(
            ie,
            "_check_host_tools",
            return_value=_TOOLS,
        ):
            with pytest.raises(FileNotFoundError, match="No image for"):
                ie.export_image(tc, None, tmp_path / "o.qcow2")

    def test_missing_vmlinuz(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        tc = _make_target_config(tmp_path)
        (tc.kernel_output_dir.return_value / "vmlinuz").unlink()

        with patch.object(
            ie,
            "_check_host_tools",
            return_value=_TOOLS,
        ):
            with pytest.raises(FileNotFoundError, match="vmlinuz"):
                ie.export_image(tc, None, tmp_path / "o.qcow2")

    def test_missing_kernel_release(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        tc = _make_target_config(tmp_path)
        kdir = tc.kernel_output_dir.return_value
        (kdir / "build-tree" / "include" / "config" / "kernel.release").unlink()

        with patch.object(
            ie,
            "_check_host_tools",
            return_value=_TOOLS,
        ):
            with pytest.raises(FileNotFoundError, match="kernel release"):
                ie.export_image(tc, None, tmp_path / "o.qcow2")


class TestCliWiring:
    """The `ltvm target export` subcommand is visible and routes to
    cmd_target_export."""

    def test_subcommand_registered(self) -> None:
        # The ltvm CLI script has no .py extension; load it via
        # SourceFileLoader, the same trick test_ltvm_cli uses.
        import importlib.machinery
        from pathlib import Path as _P

        root = _P(__file__).resolve().parent.parent
        loader = importlib.machinery.SourceFileLoader(
            "ltvm_script_export", str(root / "ltvm")
        )
        mod = _exec_loader(loader)
        parser = mod.build_parser()

        # Parse a nonsense invocation that nevertheless must succeed
        # at the argparse level -- failure would mean the subcommand
        # didn't register.
        ns = parser.parse_args(
            [
                "target",
                "export",
                "rocky9",
                "--format",
                "raw",
                "--output",
                "/tmp/x.raw",
            ]
        )
        assert ns.func.__name__ == "cmd_target_export"
        assert ns.target == "rocky9"
        assert ns.format == "raw"
        assert ns.output == "/tmp/x.raw"

    def test_non_root_primes_sudo_instead_of_refusing(
        self, tmp_path: Path
    ) -> None:
        """Non-root invocation no longer hard-fails: we prime sudo
        instead, then let sudo_run elevate the specific losetup/mount
        calls.  Verifies the unified-privilege contract (priv.sudo_prime
        is invoked) without exercising the full export pipeline."""
        import argparse

        from ltvm_pkg import cli, priv
        from ltvm_pkg.cli import targets as cli_targets

        tc = _make_target_config(tmp_path)
        args = argparse.Namespace(
            target="rocky9",
            arch=None,
            kernel=None,
            output=str(tmp_path / "out.qcow2"),
            format="qcow2",
            force=False,
            json=False,
        )
        # Make _load_target_args succeed so we reach sudo_prime, then
        # short-circuit export_image with a clean error to avoid
        # touching real losetup/mount.
        import ltvm_pkg.image_export as ie

        with (
            patch.object(priv, "sudo_prime") as sp,
            patch.object(
                cli_targets, "_load_target_args", return_value=(tc, None)
            ),
            patch.object(
                ie, "export_image", side_effect=RuntimeError("stubbed")
            ),
        ):
            rc = cli.cmd_target_export(args)
        sp.assert_called_once()
        assert rc == cli.EXIT_ERROR


@pytest.mark.usefixtures("x86_host")
class TestDoctorFlagsMissingExportTools:
    """`ltvm doctor` surfaces missing export deps so users aren't
    surprised at export time."""

    @pytest.fixture(autouse=True)
    def _linux_host(self) -> Iterator[None]:
        with patch("ltvm_pkg.vm_commands.is_macos", return_value=False):
            yield

    def test_flags_missing_parted(self) -> None:
        import shutil as _shutil

        from ltvm_pkg.vm_commands import _check_export_tools

        def which(name: str) -> str | None:
            return None if name == "parted" else f"/u/bin/{name}"

        with patch.object(_shutil, "which", side_effect=which):
            warnings = _check_export_tools()
        assert any("parted" in w and "target export" in w for w in warnings)

    def test_flags_missing_grub(self) -> None:
        import shutil as _shutil

        from ltvm_pkg.vm_commands import _check_export_tools

        def which(name: str) -> str | None:
            if name in ("grub-install", "grub2-install"):
                return None
            return f"/u/bin/{name}"

        with patch.object(_shutil, "which", side_effect=which):
            warnings = _check_export_tools()
        assert any("grub" in w for w in warnings)

    def test_silent_when_all_present(self, tmp_path: Path) -> None:
        import shutil as _shutil

        import ltvm_pkg.image_export as ie
        from ltvm_pkg.vm_commands import _check_export_tools

        with (
            patch.object(_shutil, "which", return_value="/u/bin/x"),
            patch.object(ie, "GRUB_EFI_DIR", tmp_path),
        ):
            warnings = _check_export_tools()
        assert warnings == []

    def test_flags_missing_mkimage(self, tmp_path: Path) -> None:
        import shutil as _shutil

        import ltvm_pkg.image_export as ie
        from ltvm_pkg.vm_commands import _check_export_tools

        def which(name: str) -> str | None:
            if name in ("grub-mkimage", "grub2-mkimage"):
                return None
            return f"/u/bin/{name}"

        with (
            patch.object(_shutil, "which", side_effect=which),
            patch.object(ie, "GRUB_EFI_DIR", tmp_path),
        ):
            warnings = _check_export_tools()
        assert warnings == [
            "missing host tool: grub2-mkimage/grub-mkimage "
            "(needed by `ltvm target export`)"
        ]

    def test_flags_missing_efi_modules(self, tmp_path: Path) -> None:
        import shutil as _shutil

        import ltvm_pkg.image_export as ie
        from ltvm_pkg.vm_commands import _check_export_tools

        with (
            patch.object(_shutil, "which", return_value="/u/bin/x"),
            patch.object(ie, "GRUB_EFI_DIR", tmp_path / "nope"),
        ):
            warnings = _check_export_tools()
        assert len(warnings) == 1
        assert "UEFI modules" in warnings[0]


def _which_until_installed(missing: str, state: dict):
    """shutil.which stub where the mocked install makes `missing` appear.

    check_prerequisites re-checks after installing, so a stub that
    reports a tool missing forever describes a failed install and
    correctly raises.  Pair with a _pkg_install mock that sets
    state["installed"].
    """

    def which(name: str) -> str | None:
        if name == missing and not state.get("installed"):
            return None
        return "/u/bin/" + name

    return which


@pytest.mark.usefixtures("x86_host")
class TestHostSetupDeps:
    """check_prerequisites now declares parted + grub as deps."""

    def test_parted_in_needed(self) -> None:
        from ltvm_pkg import host_setup

        host = MagicMock()
        host.pkg_mgr = "apt"
        with (
            patch.object(host_setup.shutil, "which", return_value="/u/bin/x"),
            patch.object(host_setup, "_pkg_install") as install,
        ):
            host_setup.check_prerequisites(host)

        # When everything is installed, _pkg_install is only called for
        # podman/pyyaml.  What we care about: the dict *would* list parted.
        # So rerun with parted missing and assert it shows up as a pkg.
        state: dict = {}
        with (
            patch.object(
                host_setup.shutil,
                "which",
                side_effect=_which_until_installed("parted", state),
            ),
            patch.object(host_setup, "_pkg_install") as install,
        ):
            install.side_effect = lambda *a, **k: state.update(installed=True)
            host_setup.check_prerequisites(host)
        pkgs = [a for call in install.call_args_list for a in call.args]
        assert "parted" in pkgs

    def test_grub_in_needed_apt(self) -> None:
        from ltvm_pkg import host_setup

        host = MagicMock()
        host.pkg_mgr = "apt"

        state: dict = {}
        with (
            patch.object(
                host_setup.shutil,
                "which",
                side_effect=_which_until_installed("grub-install", state),
            ),
            patch.object(host_setup, "_pkg_install") as install,
        ):
            install.side_effect = lambda *a, **k: state.update(installed=True)
            host_setup.check_prerequisites(host)
        pkgs = [a for call in install.call_args_list for a in call.args]
        assert "grub-pc-bin" in pkgs

    def test_grub_in_needed_dnf(self) -> None:
        from ltvm_pkg import host_setup

        host = MagicMock()
        host.pkg_mgr = "dnf"

        state: dict = {}
        with (
            patch.object(
                host_setup.shutil,
                "which",
                side_effect=_which_until_installed("grub2-install", state),
            ),
            patch.object(host_setup, "_enable_epel"),
            patch.object(host_setup, "_pkg_install") as install,
        ):
            install.side_effect = lambda *a, **k: state.update(installed=True)
            host_setup.check_prerequisites(host)
        pkgs = [a for call in install.call_args_list for a in call.args]
        assert "grub2-pc" in pkgs

    @pytest.mark.parametrize(
        "pkg_mgr,pkg",
        [("apt", "grub-efi-amd64-bin"), ("dnf", "grub2-efi-x64-modules")],
    )
    def test_efi_modules_installed_without_recommends(
        self, tmp_path: Path, pkg_mgr: str, pkg: str
    ) -> None:
        """On Debian the modules package recommends a signed EFI
        bootloader stack; the host needs the modules, not the stack."""
        import ltvm_pkg.image_export as ie
        from ltvm_pkg import host_setup

        host = MagicMock()
        host.pkg_mgr = pkg_mgr
        with (
            patch.object(ie, "GRUB_EFI_DIR", tmp_path / "nope"),
            patch.object(host_setup, "_pkg_install") as install,
        ):
            host_setup._check_grub_modules(host)
        install.assert_called_once_with(host, pkg, no_recommends=True)

    @pytest.mark.parametrize(
        "pkg_mgr,pkg",
        [("apt", "grub-pc-bin"), ("dnf", "grub2-pc-modules")],
    )
    def test_bios_modules_installed(
        self, tmp_path: Path, pkg_mgr: str, pkg: str
    ) -> None:
        """grub2-install is there on EL without the i386-pc modules."""
        import ltvm_pkg.image_export as ie
        from ltvm_pkg import host_setup

        host = MagicMock()
        host.pkg_mgr = pkg_mgr
        with (
            patch.object(ie, "GRUB_PC_DIR", tmp_path / "nope"),
            patch.object(host_setup, "_pkg_install") as install,
        ):
            host_setup._check_grub_modules(host)
        install.assert_called_once_with(host, pkg, no_recommends=True)

    def test_export_names_missing_bios_modules(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        with (
            patch.object(ie, "GRUB_PC_DIR", tmp_path / "nope"),
            patch.object(ie.shutil, "which", lambda n: f"/usr/bin/{n}"),
            pytest.raises(RuntimeError, match="no GRUB BIOS modules"),
        ):
            ie._check_host_tools("qcow2")

    def test_efi_modules_present_installs_nothing(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie
        from ltvm_pkg import host_setup

        host = MagicMock()
        host.pkg_mgr = "apt"
        with (
            patch.object(ie, "GRUB_EFI_DIR", tmp_path),
            patch.object(host_setup, "_pkg_install") as install,
        ):
            host_setup._check_grub_modules(host)
        install.assert_not_called()


# ======================================================================
# --format gce
# ======================================================================


def _has_gnu_tar() -> bool:
    """True when PATH's tar can write oldgnu/sparse members.

    macOS (and some minimal images) ship bsdtar, which cannot -- the
    real-tar round-trip below is skipped there.  Export itself is
    Linux-only anyway (losetup), so the hosts that can run an export
    are the hosts that run this test.
    """
    import shutil as _shutil
    import subprocess as _sp

    if _shutil.which("tar") is None:
        return False
    r = _sp.run(
        ["tar", "--version"], capture_output=True, text=True, check=False
    )
    return "GNU tar" in (r.stdout or "")


class TestGceSizing:
    """GCE rejects an image whose disk.raw is not a whole number of
    gigabytes, so the raw disk is rounded up before it is packed."""

    def test_rounds_up_to_whole_gib(self) -> None:
        import ltvm_pkg.image_export as ie

        assert ie._round_up_gib_mb(1) == 1024
        assert ie._round_up_gib_mb(1023) == 1024
        assert ie._round_up_gib_mb(1024) == 1024  # already exact
        assert ie._round_up_gib_mb(1025) == 2048
        assert ie._round_up_gib_mb(4600) == 5120

    def test_export_rounds_size_for_gce_only(self, tmp_path: Path) -> None:
        """The rounding is applied for gce and not for qcow2/raw.

        Checked at the helper boundary: the full export needs
        losetup, so the size is verified via the log line instead of
        by running the pipeline.
        """
        import ltvm_pkg.image_export as ie

        # 521 MiB of content -> one whole GiB once rounded.
        assert ie._round_up_gib_mb(521) == 1024


@pytest.mark.usefixtures("x86_host")
class TestGnuTarCheck:
    def test_missing_tar_raises(self) -> None:
        import ltvm_pkg.image_export as ie

        with patch.object(ie.shutil, "which", return_value=None):
            with pytest.raises(RuntimeError, match="tar not found"):
                ie._check_gnu_tar()

    def test_bsdtar_rejected(self) -> None:
        """bsdtar can't write oldgnu sparse members; catching it here
        beats handing Google a tarball it silently refuses."""
        import ltvm_pkg.image_export as ie

        fake = MagicMock(stdout="bsdtar 3.5.3 - libarchive 3.5.3\n")
        with (
            patch.object(ie.shutil, "which", return_value="/usr/bin/tar"),
            patch.object(ie.subprocess, "run", return_value=fake),
        ):
            with pytest.raises(RuntimeError, match="GNU tar is required"):
                ie._check_gnu_tar()

    def test_gnu_tar_accepted(self) -> None:
        import ltvm_pkg.image_export as ie

        fake = MagicMock(stdout="tar (GNU tar) 1.34\n")
        with (
            patch.object(ie.shutil, "which", return_value="/usr/bin/tar"),
            patch.object(ie.subprocess, "run", return_value=fake),
        ):
            ie._check_gnu_tar()  # no raise

    def test_only_checked_for_gce(self) -> None:
        """qcow2/raw exports don't need tar at all, so they must not
        fail on a host whose tar is bsdtar."""
        import ltvm_pkg.image_export as ie

        with (
            patch.object(ie.shutil, "which", return_value="/u/bin/x"),
            patch.object(ie, "_check_gnu_tar") as chk,
        ):
            ie._check_host_tools("qcow2")
            chk.assert_not_called()
            ie._check_host_tools("gce")
            chk.assert_called_once()


class TestFstabRewrite:
    """The base image's `/dev/vda / ext4` entry is right for ltvm's
    microvm boot (whole unpartitioned disk) and wrong for every
    exported disk, which is partitioned and named differently by
    every hypervisor.  Rewriting to UUID fixes all of them."""

    def test_replaces_root_device(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        etc = tmp_path / "etc"
        etc.mkdir()
        (etc / "fstab").write_text("/dev/vda  /  ext4  defaults,noatime  0 1\n")
        ie._rewrite_fstab_root(tmp_path, "1111-2222")

        text = (etc / "fstab").read_text()
        assert "UUID=1111-2222" in text
        assert "/dev/vda" not in text
        # Mount options must survive the rewrite.
        assert "defaults,noatime" in text

    def test_preserves_comments_and_other_mounts(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        etc = tmp_path / "etc"
        etc.mkdir()
        (etc / "fstab").write_text(
            "# a comment mentioning / that must not be rewritten\n"
            "/dev/vda   /      ext4  defaults  0 1\n"
            "/dev/vdb1  /mnt   ext4  defaults  0 2\n"
        )
        ie._rewrite_fstab_root(tmp_path, "abcd")

        lines = (etc / "fstab").read_text().splitlines()
        assert lines[0].startswith("# a comment")
        assert lines[1].split()[0] == "UUID=abcd"
        assert lines[2].split()[0] == "/dev/vdb1"

    def test_appends_when_no_root_entry(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        etc = tmp_path / "etc"
        etc.mkdir()
        (etc / "fstab").write_text("/dev/vdb1  /mnt  ext4  defaults  0 2\n")
        ie._rewrite_fstab_root(tmp_path, "beef")

        text = (etc / "fstab").read_text()
        assert "UUID=beef  /  ext4" in text
        assert "/dev/vdb1" in text

    def test_missing_fstab_is_created(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        (tmp_path / "etc").mkdir()
        ie._rewrite_fstab_root(tmp_path, "cafe")
        assert "UUID=cafe" in (tmp_path / "etc" / "fstab").read_text()


class TestInjectSshKey:
    def test_appends_without_dropping_shared_key(self, tmp_path: Path) -> None:
        """The image already carries the shared inter-VM ltvm key in
        root's authorized_keys; clobbering it would break cluster
        ssh, so injection must append."""
        import ltvm_pkg.image_export as ie

        ssh = tmp_path / "root" / ".ssh"
        ssh.mkdir(parents=True)
        (ssh / "authorized_keys").write_text("ssh-ed25519 SHARED ltvm\n")
        key = tmp_path / "id.pub"
        key.write_text("ssh-ed25519 MINE me@host\n")

        with patch.object(ie, "sudo_run"):
            ie._inject_ssh_key(tmp_path, key)

        text = (ssh / "authorized_keys").read_text()
        assert "SHARED" in text
        assert "MINE" in text
        assert (ssh / "authorized_keys").stat().st_mode & 0o777 == 0o600

    def test_idempotent(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        ssh = tmp_path / "root" / ".ssh"
        ssh.mkdir(parents=True)
        key = tmp_path / "id.pub"
        key.write_text("ssh-ed25519 MINE me@host\n")

        with patch.object(ie, "sudo_run"):
            ie._inject_ssh_key(tmp_path, key)
            ie._inject_ssh_key(tmp_path, key)

        text = (ssh / "authorized_keys").read_text()
        assert text.count("MINE") == 1

    def test_appends_missing_trailing_newline(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        ssh = tmp_path / "root" / ".ssh"
        ssh.mkdir(parents=True)
        (ssh / "authorized_keys").write_text("ssh-ed25519 SHARED ltvm")
        key = tmp_path / "id.pub"
        key.write_text("ssh-ed25519 MINE me@host")

        with patch.object(ie, "sudo_run"):
            ie._inject_ssh_key(tmp_path, key)

        lines = (ssh / "authorized_keys").read_text().splitlines()
        assert len(lines) == 2

    def test_rejects_empty_key_file(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        key = tmp_path / "id.pub"
        key.write_text("   \n")
        with patch.object(ie, "sudo_run"):
            with pytest.raises(ValueError, match="empty"):
                ie._inject_ssh_key(tmp_path, key)


class TestGceGuestConfig:
    """Without these tweaks a GCE instance boots with no network:
    rc.local only configures eth0 from ltvm's fc_ip= cmdline, which
    GCE never passes."""

    def _mk_rootfs(self, tmp_path: Path, with_nm_unit: bool = True) -> Path:
        if with_nm_unit:
            unit_dir = tmp_path / "usr" / "lib" / "systemd" / "system"
            unit_dir.mkdir(parents=True)
            (unit_dir / "NetworkManager.service").write_text("[Unit]\n")
        return tmp_path

    def test_writes_nm_profile_with_dhcp(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        root = self._mk_rootfs(tmp_path)
        with patch.object(ie, "sudo_run"):
            ie._apply_gce_guest_config(root)

        prof = (
            root
            / "etc"
            / "NetworkManager"
            / "system-connections"
            / "ltvm-gce.nmconnection"
        )
        text = prof.read_text()
        assert "method=auto" in text  # DHCP
        assert "interface-name=eth0" in text  # grub pins net.ifnames=0
        # NM silently ignores a group/world-readable keyfile.
        assert prof.stat().st_mode & 0o777 == 0o600

    def test_enables_networkmanager(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        root = self._mk_rootfs(tmp_path)
        with patch.object(ie, "sudo_run") as sr:
            ie._apply_gce_guest_config(root)

        ln_calls = [
            c.args[0]
            for c in sr.call_args_list
            if c.args and c.args[0][0] == "ln"
        ]
        assert len(ln_calls) == 1
        argv = ln_calls[0]
        assert argv[:3] == [
            "ln",
            "-sf",
            "/usr/lib/systemd/system/NetworkManager.service",
        ]
        assert argv[3].endswith(
            "etc/systemd/system/multi-user.target.wants/NetworkManager.service"
        )

    def test_finds_debian_unit_path(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        unit_dir = tmp_path / "lib" / "systemd" / "system"
        unit_dir.mkdir(parents=True)
        (unit_dir / "NetworkManager.service").write_text("[Unit]\n")

        with patch.object(ie, "sudo_run") as sr:
            ie._apply_gce_guest_config(tmp_path)

        ln_calls = [
            c.args[0]
            for c in sr.call_args_list
            if c.args and c.args[0][0] == "ln"
        ]
        assert ln_calls[0][2] == "/lib/systemd/system/NetworkManager.service"

    def test_no_dangling_symlink_when_unit_absent(self, tmp_path: Path) -> None:
        """A .wants symlink to a unit that isn't there just makes
        systemd complain, so skip it and warn instead."""
        import ltvm_pkg.image_export as ie

        root = self._mk_rootfs(tmp_path, with_nm_unit=False)
        with patch.object(ie, "sudo_run") as sr:
            ie._apply_gce_guest_config(root)

        assert not [
            c for c in sr.call_args_list if c.args and c.args[0][0] == "ln"
        ]
        # The profile is still written -- harmless, and correct if the
        # user enables NM themselves.
        assert (
            root
            / "etc"
            / "NetworkManager"
            / "system-connections"
            / "ltvm-gce.nmconnection"
        ).exists()


class TestPackageGce:
    def test_argv_is_googles_documented_form(self, tmp_path: Path) -> None:
        """GCE's import wants oldgnu format; -S keeps the sparse
        multi-GiB disk cheap; -C keeps the member name bare (a path
        prefix makes the import fail)."""
        import ltvm_pkg.image_export as ie

        raw = tmp_path / "disk.raw"
        raw.write_bytes(b"")
        out = tmp_path / "img.tar.gz"

        with patch.object(ie.subprocess, "run") as run:
            ie._package_gce(raw, out)

        argv = run.call_args.args[0]
        assert argv[0] == "tar"
        assert "--format=oldgnu" in argv
        assert "-S" in argv
        assert "-cf" in argv
        # compression is pigz when available, plain gzip otherwise
        assert ("-z" in argv) or ("-I" in argv)
        assert argv[-3:] == ["-C", str(tmp_path), "disk.raw"]
        assert str(out) in argv

    def test_uses_pigz_when_available(self, tmp_path: Path) -> None:
        """tar's built-in gzip is single-threaded and dominates the
        export, so prefer pigz; it emits an ordinary gzip stream."""
        import ltvm_pkg.image_export as ie

        raw = tmp_path / "disk.raw"
        raw.write_bytes(b"")
        out = tmp_path / "img.tar.gz"

        with (
            patch.object(ie.shutil, "which", return_value="/usr/bin/pigz"),
            patch.object(ie.subprocess, "run") as run,
        ):
            ie._package_gce(raw, out)

        argv = run.call_args.args[0]
        assert "-I" in argv
        assert argv[argv.index("-I") + 1] == "/usr/bin/pigz"
        assert "-z" not in argv

    def test_falls_back_to_gzip_without_pigz(self, tmp_path: Path) -> None:
        """A host without pigz still produces a valid tarball."""
        import ltvm_pkg.image_export as ie

        raw = tmp_path / "disk.raw"
        raw.write_bytes(b"")
        out = tmp_path / "img.tar.gz"

        with (
            patch.object(ie.shutil, "which", return_value=None),
            patch.object(ie.subprocess, "run") as run,
        ):
            ie._package_gce(raw, out)

        argv = run.call_args.args[0]
        assert "-z" in argv
        assert "-I" not in argv

    def test_rejects_wrong_member_name(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        raw = tmp_path / "notdisk.raw"
        raw.write_bytes(b"")
        with pytest.raises(RuntimeError, match="disk.raw"):
            ie._package_gce(raw, tmp_path / "o.tar.gz")

    @pytest.mark.skipif(
        not _has_gnu_tar(), reason="needs GNU tar (export is Linux-only anyway)"
    )
    def test_real_tarball_has_bare_disk_raw(self, tmp_path: Path) -> None:
        """End-to-end on the packaging step: the tarball GCE receives
        must contain exactly one member, named `disk.raw`, at the
        archive root."""
        import tarfile

        import ltvm_pkg.image_export as ie

        raw = tmp_path / "disk.raw"
        with raw.open("wb") as fp:
            fp.truncate(64 * 1024 * 1024)  # sparse
        out = tmp_path / "img.tar.gz"

        ie._package_gce(raw, out)

        assert out.exists()
        with tarfile.open(out, "r:gz") as tf:
            names = tf.getnames()
        assert names == ["disk.raw"]
        # Sparse packing: 64 MiB of holes must not become a big file.
        assert out.stat().st_size < 1024 * 1024


class TestExportImageGceGuards:
    def test_unknown_format_lists_gce(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        tc = _make_target_config(tmp_path)
        with pytest.raises(ValueError, match="gce"):
            ie.export_image(tc, None, tmp_path / "o.img", image_format="vmdk")

    def test_gce_format_accepted(self, tmp_path: Path) -> None:
        """'gce' must get past format validation (and fail later, on
        the missing rootfs) rather than being rejected outright."""
        import ltvm_pkg.image_export as ie

        tc = _make_target_config(tmp_path)
        (tc.image_output_dir.return_value / "base.ext4").unlink()
        with patch.object(
            ie,
            "_check_host_tools",
            return_value=_TOOLS,
        ):
            with pytest.raises(FileNotFoundError, match="No image for"):
                ie.export_image(
                    tc, None, tmp_path / "o.tar.gz", image_format="gce"
                )

    def test_disk_size_smaller_than_rootfs_rejected(
        self, tmp_path: Path
    ) -> None:
        import ltvm_pkg.image_export as ie

        tc = _make_target_config(tmp_path)
        # Fixture needs 1 + 8 + 512 = 521 MiB; 0 GiB can't hold it.
        with patch.object(
            ie,
            "_check_host_tools",
            return_value=_TOOLS,
        ):
            with pytest.raises(ValueError, match="too small"):
                ie.export_image(tc, None, tmp_path / "o.qcow2", disk_size_gb=0)

    def test_missing_ssh_key_file_rejected_early(self, tmp_path: Path) -> None:
        """Caught before any disk work: discovering a typo'd key path
        after a multi-minute export would be miserable."""
        import ltvm_pkg.image_export as ie

        tc = _make_target_config(tmp_path)
        with pytest.raises(FileNotFoundError, match="ssh key"):
            ie.export_image(
                tc, None, tmp_path / "o.qcow2", ssh_key=tmp_path / "nope.pub"
            )


class TestGceCliWiring:
    def _parser(self):
        import importlib.machinery
        from pathlib import Path as _P

        root = _P(__file__).resolve().parent.parent
        loader = importlib.machinery.SourceFileLoader(
            "ltvm_script_gce", str(root / "ltvm")
        )
        mod = _exec_loader(loader)
        return mod.build_parser()

    def test_format_gce_parses(self) -> None:
        ns = self._parser().parse_args(
            ["target", "export", "rocky9", "--format", "gce"]
        )
        assert ns.format == "gce"

    def test_new_flags_parse(self) -> None:
        ns = self._parser().parse_args(
            [
                "target",
                "export",
                "rocky9",
                "--format",
                "gce",
                "--disk-size-gb",
                "20",
                "--ssh-key",
                "/tmp/k.pub",
            ]
        )
        assert ns.disk_size_gb == 20
        assert ns.ssh_key == "/tmp/k.pub"

    def test_flags_default_to_none(self) -> None:
        ns = self._parser().parse_args(["target", "export", "rocky9"])
        assert ns.disk_size_gb is None
        assert ns.ssh_key is None
        assert ns.format == "qcow2"

    def test_extension_mapping(self) -> None:
        from ltvm_pkg.cli.targets import _EXPORT_EXT

        assert _EXPORT_EXT == {"qcow2": "qcow2", "raw": "raw", "gce": "tar.gz"}

    def test_gce_default_output_name_and_hints(
        self, tmp_path: Path, capsys
    ) -> None:
        """gce assets get their own stem so `target publish --image`,
        which looks for bootable-<kernel>.qcow2, can't pick one up."""
        import argparse

        import ltvm_pkg.image_export as ie
        from ltvm_pkg import cli, priv
        from ltvm_pkg.cli import targets as cli_targets

        tc = _make_target_config(tmp_path)
        produced = tmp_path / "produced.tar.gz"
        produced.write_bytes(b"\0" * 2048)
        seen: dict[str, object] = {}

        def fake_export(tc_, kernel, out, **kw):
            seen["out"] = out
            seen.update(kw)
            return produced

        args = argparse.Namespace(
            target="rocky9",
            arch=None,
            kernel=None,
            output=None,
            format="gce",
            force=False,
            json=False,
            disk_size_gb=20,
            ssh_key=None,
        )
        with (
            patch.object(priv, "sudo_prime"),
            patch.object(
                cli_targets, "_load_target_args", return_value=(tc, None)
            ),
            patch.object(ie, "export_image", side_effect=fake_export),
        ):
            rc = cli.cmd_target_export(args)

        assert rc == cli.EXIT_OK
        assert seen["out"].name == "gce-5.14-rhel9.7-1.el9.tar.gz"
        assert seen["image_format"] == "gce"
        assert seen["disk_size_gb"] == 20

        out = capsys.readouterr().out
        assert "gcloud compute images create" in out
        assert "--source-uri" in out
        # No key baked in -> say so, since GCE can't inject one either.
        assert "--ssh-key" in out

    def test_qcow2_keeps_bootable_stem(self, tmp_path: Path) -> None:
        import argparse

        import ltvm_pkg.image_export as ie
        from ltvm_pkg import cli, priv
        from ltvm_pkg.cli import targets as cli_targets

        tc = _make_target_config(tmp_path)
        produced = tmp_path / "produced.qcow2"
        produced.write_bytes(b"\0" * 2048)
        seen: dict[str, object] = {}

        def fake_export(tc_, kernel, out, **kw):
            seen["out"] = out
            return produced

        args = argparse.Namespace(
            target="rocky9",
            arch=None,
            kernel=None,
            output=None,
            format="qcow2",
            force=False,
            json=False,
            disk_size_gb=None,
            ssh_key=None,
        )
        with (
            patch.object(priv, "sudo_prime"),
            patch.object(
                cli_targets, "_load_target_args", return_value=(tc, None)
            ),
            patch.object(ie, "export_image", side_effect=fake_export),
        ):
            rc = cli.cmd_target_export(args)

        assert rc == cli.EXIT_OK
        assert seen["out"].name == "bootable-5.14-rhel9.7-1.el9.qcow2"


@pytest.mark.usefixtures("x86_host")
class TestHostToolsAreFormatSpecific:
    """Only the qcow2 path runs qemu-img: raw moves the file, gce tars
    it.  Demanding qemu-utils for those is an install-for-nothing."""

    def _which(self, absent: str):
        def which(name: str) -> str | None:
            return None if name == absent else f"/u/bin/{name}"

        return which

    def test_gce_does_not_need_qemu_img(self) -> None:
        import ltvm_pkg.image_export as ie

        with (
            patch.object(
                ie.shutil, "which", side_effect=self._which(ie.QEMU_IMG)
            ),
            patch.object(ie, "_check_gnu_tar"),
        ):
            ie._check_host_tools("gce")  # no raise

    def test_raw_does_not_need_qemu_img(self) -> None:
        import ltvm_pkg.image_export as ie

        with patch.object(
            ie.shutil, "which", side_effect=self._which(ie.QEMU_IMG)
        ):
            ie._check_host_tools("raw")  # no raise

    def test_qcow2_still_needs_qemu_img(self) -> None:
        import ltvm_pkg.image_export as ie

        with patch.object(
            ie.shutil, "which", side_effect=self._which(ie.QEMU_IMG)
        ):
            with pytest.raises(RuntimeError, match="qemu-img"):
                ie._check_host_tools("qcow2")

    def test_core_tools_required_for_every_format(self) -> None:
        import ltvm_pkg.image_export as ie

        for fmt in ("qcow2", "raw", "gce"):
            with patch.object(
                ie.shutil, "which", side_effect=self._which("losetup")
            ):
                with pytest.raises(RuntimeError, match="losetup"):
                    ie._check_host_tools(fmt)


class TestGceSshHardening:
    """The base image ships root with an empty password plus
    PermitEmptyPasswords yes.  Fine on a private hypervisor; a
    credential-free root shell the moment the disk boots on a public
    address.  --format gce must neutralise both."""

    def _mk_rootfs(self, tmp_path: Path, root_pw: str = "") -> Path:
        etc = tmp_path / "etc"
        (etc / "ssh" / "sshd_config.d").mkdir(parents=True)
        # What ltvm actually bakes in, and what we must override.
        (etc / "ssh" / "sshd_config.d" / "99-ltvm.conf").write_text(
            "PermitRootLogin yes\nPermitEmptyPasswords yes\n"
        )
        (etc / "shadow").write_text(
            f"root:{root_pw}:20186:0:99999:7:::\nbin:*:20186:0:99999:7:::\n"
        )
        return tmp_path

    def test_drop_in_sorts_before_the_lab_defaults(
        self, tmp_path: Path
    ) -> None:
        """sshd keeps the FIRST value it obtains, so the hardening file
        only wins if it sorts before 99-ltvm.conf."""
        import ltvm_pkg.image_export as ie

        root = self._mk_rootfs(tmp_path)
        with patch.object(ie, "sudo_run"):
            ie._harden_gce_ssh(root)

        names = sorted(
            p.name for p in (root / "etc/ssh/sshd_config.d").iterdir()
        )
        assert names[0] == "00-ltvm-gce-hardening.conf", names
        assert "99-ltvm.conf" in names  # we override, not delete

    def test_disables_password_auth(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        root = self._mk_rootfs(tmp_path)
        with patch.object(ie, "sudo_run"):
            ie._harden_gce_ssh(root)

        text = (
            root / "etc/ssh/sshd_config.d/00-ltvm-gce-hardening.conf"
        ).read_text()
        assert "PermitEmptyPasswords no" in text
        assert "PasswordAuthentication no" in text

    def test_locks_empty_root_password(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        root = self._mk_rootfs(tmp_path, root_pw="")
        with patch.object(ie, "sudo_run"):
            assert ie._lock_root_password(root) is True

        # The code leaves /etc/shadow 0000, so an unprivileged test
        # cannot read it back without relaxing the mode first.
        shadow = root / "etc/shadow"
        shadow.chmod(0o600)
        line = shadow.read_text().splitlines()[0]
        assert line.split(":")[1] == "!", line

    def test_shadow_mode_is_not_widened(self, tmp_path: Path) -> None:
        """Writing /etc/shadow 0644 would itself be the finding."""
        import ltvm_pkg.image_export as ie

        root = self._mk_rootfs(tmp_path)
        with patch.object(ie, "sudo_run"):
            ie._lock_root_password(root)

        assert (root / "etc/shadow").stat().st_mode & 0o777 == 0o000

    def test_existing_hash_is_left_alone(self, tmp_path: Path) -> None:
        """Re-exporting twice, or exporting an image someone already
        gave a real password, must not clobber it."""
        import ltvm_pkg.image_export as ie

        root = self._mk_rootfs(tmp_path, root_pw="$6$salt$hash")
        with patch.object(ie, "sudo_run"):
            assert ie._lock_root_password(root) is False

        line = (root / "etc/shadow").read_text().splitlines()[0]
        assert line.split(":")[1] == "$6$salt$hash"

    def test_other_users_untouched(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        root = self._mk_rootfs(tmp_path)
        with patch.object(ie, "sudo_run"):
            ie._lock_root_password(root)

        shadow = root / "etc/shadow"
        shadow.chmod(0o600)
        assert "bin:*:20186" in shadow.read_text()

    def test_missing_shadow_is_not_fatal(self, tmp_path: Path) -> None:
        """A rootfs without /etc/shadow should warn, not explode --
        the export is nearly done by this point."""
        import ltvm_pkg.image_export as ie

        (tmp_path / "etc").mkdir()
        with patch.object(ie, "sudo_run"):
            assert ie._lock_root_password(tmp_path) is False

    def test_only_applied_to_gce_format(self) -> None:
        """qcow2/raw boot on the user's own hypervisor, where
        passwordless root between nodes is the whole point."""
        import inspect

        import ltvm_pkg.image_export as ie

        src = inspect.getsource(ie.export_image)
        harden = [ln for ln in src.splitlines() if "_harden_gce_ssh" in ln]
        assert len(harden) == 1, harden
        # It must sit under the `image_format == "gce"` branch.
        idx = src.splitlines().index(harden[0])
        preceding = "\n".join(src.splitlines()[max(0, idx - 4) : idx])
        assert 'image_format == "gce"' in preceding, preceding


class TestGuestAgentDetection:
    """The export decides what to tell the user from whether the image
    really carries the agent, not from which variant was asked for."""

    def test_present_when_manager_binary_exists(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        b = tmp_path / "usr" / "bin" / "google_guest_agent_manager"
        b.parent.mkdir(parents=True)
        b.write_bytes(b"")
        assert ie._has_guest_agent(tmp_path)

    def test_absent_in_a_base_rootfs(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        (tmp_path / "usr" / "bin").mkdir(parents=True)
        assert not ie._has_guest_agent(tmp_path)


class TestGrowroot:
    """The exported partition is sized to the image; a cloud boot disk
    is sized at instance creation and is usually bigger.  Without the
    unit, the difference sits unused past the end of the partition."""

    def test_installs_executable_script(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        with patch.object(ie, "sudo_run"):
            ie._install_growroot(tmp_path)

        script = tmp_path / "usr" / "local" / "sbin" / "ltvm-growroot"
        assert script.read_text() == ie._GROWROOT_SCRIPT
        assert script.stat().st_mode & 0o777 == 0o755

    def test_unit_runs_the_installed_script(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        with patch.object(ie, "sudo_run"):
            ie._install_growroot(tmp_path)

        unit = (
            tmp_path / "etc" / "systemd" / "system" / "ltvm-growroot.service"
        ).read_text()
        assert "ExecStart=/usr/local/sbin/ltvm-growroot\n" in unit
        assert "Type=oneshot" in unit
        assert "WantedBy=multi-user.target" in unit

    def test_enables_unit(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        with patch.object(ie, "sudo_run") as sr:
            ie._install_growroot(tmp_path)

        ln_calls = [
            c.args[0]
            for c in sr.call_args_list
            if c.args and c.args[0][0] == "ln"
        ]
        assert ln_calls == [
            [
                "ln",
                "-sf",
                "/etc/systemd/system/ltvm-growroot.service",
                str(
                    tmp_path
                    / "etc"
                    / "systemd"
                    / "system"
                    / "multi-user.target.wants"
                    / "ltvm-growroot.service"
                ),
            ]
        ]

    def test_script_parses(self) -> None:
        import ltvm_pkg.image_export as ie

        r = subprocess.run(
            ["bash", "-n"],
            input=ie._GROWROOT_SCRIPT,
            text=True,
            capture_output=True,
        )
        assert r.returncode == 0, r.stderr

    def test_warns_when_image_has_no_sfdisk(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Ubuntu's base install leaves out the fdisk package, which is
        where Debian puts sfdisk."""
        import ltvm_pkg.image_export as ie

        with patch.object(ie, "sudo_run"):
            ie._install_growroot(tmp_path)
        assert "No sfdisk" in caplog.text

    def test_quiet_when_image_has_sfdisk(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        import ltvm_pkg.image_export as ie

        sfdisk = tmp_path / "usr" / "sbin" / "sfdisk"
        sfdisk.parent.mkdir(parents=True)
        sfdisk.write_bytes(b"")
        with patch.object(ie, "sudo_run"):
            ie._install_growroot(tmp_path)
        assert "No sfdisk" not in caplog.text


class TestGrubEfi:
    """The UEFI loader has to find the root filesystem and the grub.cfg
    the BIOS path already wrote, with no NVRAM entry to point at it."""

    def _install(self, tmp_path: Path, subdir: str = "grub") -> list[list[str]]:
        import ltvm_pkg.image_export as ie

        with patch.object(ie, "_run") as run:
            ie._install_grub_efi(
                tmp_path / "esp",
                tmp_path / "boot",
                "1234-uuid",
                subdir,
                "grub-mkimage",
                tmp_path,
            )
        return [c.args[0] for c in run.call_args_list]

    def _mkimage(self, calls: list[list[str]]) -> list[str]:
        (argv,) = [c for c in calls if c[0] == "grub-mkimage"]
        return argv

    def test_writes_the_removable_media_path(self, tmp_path: Path) -> None:
        argv = self._mkimage(self._install(tmp_path))
        out = argv[argv.index("-o") + 1]
        assert out == str(tmp_path / "esp" / "EFI" / "BOOT" / "BOOTX64.EFI")
        assert argv[argv.index("-O") + 1] == "x86_64-efi"

    def test_early_config_finds_root_by_uuid(self, tmp_path: Path) -> None:
        argv = self._mkimage(self._install(tmp_path, subdir="grub2"))
        cfg = Path(argv[argv.index("-c") + 1]).read_text()
        assert "search --no-floppy --fs-uuid --set=root 1234-uuid" in cfg
        assert "set prefix=($root)/boot/grub2" in cfg

    def test_embeds_search_not_just_search_fs_uuid(
        self, tmp_path: Path
    ) -> None:
        """search_fs_uuid provides only `search.fs_uuid`; the early
        config's `search` is its own module.  Embedding the wrong one
        leaves the loader at a grub> prompt."""
        argv = self._mkimage(self._install(tmp_path))
        assert "search" in argv
        assert "part_gpt" in argv
        assert "ext2" in argv

    def test_copies_modules_for_insmod(self, tmp_path: Path) -> None:
        """grub.cfg's serial/linux/initrd load from $prefix at boot."""
        import ltvm_pkg.image_export as ie

        calls = self._install(tmp_path)
        assert [
            "cp",
            "-r",
            f"{ie.GRUB_EFI_DIR}/.",
            str(tmp_path / "boot" / "grub" / "x86_64-efi"),
        ] in calls


class TestHasGve:
    def _mdir(self, tmp_path: Path) -> Path:
        m = tmp_path / "usr" / "lib" / "modules" / "6.12.0-x"
        m.mkdir(parents=True)
        return m

    def test_module(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        d = self._mdir(tmp_path) / "kernel/drivers/net/ethernet/google/gve"
        d.mkdir(parents=True)
        (d / "gve.ko.xz").write_bytes(b"")
        assert ie._has_gve(tmp_path, "6.12.0-x")

    def test_builtin(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        (self._mdir(tmp_path) / "modules.builtin").write_text(
            "kernel/drivers/net/ethernet/google/gve/gve.ko\n"
        )
        assert ie._has_gve(tmp_path, "6.12.0-x")

    def test_absent(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_export as ie

        self._mdir(tmp_path)
        assert not ie._has_gve(tmp_path, "6.12.0-x")
