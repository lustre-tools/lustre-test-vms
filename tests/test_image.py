"""Tests for ltvm_pkg/image_build.py -- image building helpers."""

from __future__ import annotations

import functools
import json
import os
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import ltvm_pkg.image_build as ib
from ltvm_pkg.lustre_build import read_staging_meta
from ltvm_pkg.target_config import TARGETS_DIR, TargetConfig
from tests.host_marks import x86_host  # noqa: F401


@pytest.mark.parametrize("target", ["ubuntu2604", "ubuntu2604-server"])
def test_ubuntu2604_images_select_gnu_coreutils(target: str) -> None:
    dockerfile = (TARGETS_DIR / target / "image.Dockerfile").read_text()
    assert "coreutils-from-gnu coreutils-from-uutils-" in dockerfile


def _make_target_config(tmp_path: Path, name: str = "rocky9") -> MagicMock:
    """Return a MagicMock TargetConfig with sensible defaults."""
    tc = MagicMock()
    tc.name = name
    tc.output_dir = tmp_path / "artifacts" / name
    tc.image_output_dir.return_value = tc.output_dir / "image"
    tc.is_stale.return_value = False
    return tc


class TestContainerImageTag:
    def test_returns_expected_format(self) -> None:
        import ltvm_pkg.image_build as image

        tc = MagicMock()
        tc.name = "rocky9"
        tc.arch = "x86_64"
        assert image._container_image_tag(tc) == "ltvm-image-rocky9"

    def test_uses_target_name(self) -> None:
        import ltvm_pkg.image_build as image

        tc = MagicMock()
        tc.name = "fedora40"
        tc.arch = "x86_64"
        assert image._container_image_tag(tc) == "ltvm-image-fedora40"

    def test_name_embedded_in_tag(self) -> None:
        import ltvm_pkg.image_build as image

        tc = MagicMock()
        tc.name = "ubuntu22"
        tag = image._container_image_tag(tc)
        assert tag.startswith("ltvm-image-")
        assert "ubuntu22" in tag


class TestImageStatus:
    def test_no_image_returns_not_built(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        status = image.image_status(tc)

        assert status["built"] is False
        assert status["stale"] is True
        assert status["path"] is None

    def test_no_image_returns_none_fields(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        status = image.image_status(tc)

        assert status["build_date"] is None
        assert status["size_mb"] is None

    def test_image_exists_returns_built_true(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        out_dir = tc.image_output_dir()
        out_dir.mkdir(parents=True)
        (out_dir / "base.ext4").write_bytes(b"\x00" * 1024 * 1024)

        status = image.image_status(tc)

        assert status["built"] is True

    def test_image_exists_stale_false_when_is_stale_false(
        self, tmp_path: Path
    ) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        tc.is_stale.return_value = False
        out_dir = tc.image_output_dir()
        out_dir.mkdir(parents=True)
        (out_dir / "base.ext4").write_bytes(b"\x00" * 1024 * 1024)

        status = image.image_status(tc)

        assert status["stale"] is False

    def test_image_exists_stale_true_when_is_stale_true(
        self, tmp_path: Path
    ) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        tc.is_stale.return_value = True
        out_dir = tc.image_output_dir()
        out_dir.mkdir(parents=True)
        (out_dir / "base.ext4").write_bytes(b"\x00" * 1024 * 1024)

        status = image.image_status(tc)

        assert status["stale"] is True

    def test_size_mb_rounded_to_1dp(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        out_dir = tc.image_output_dir()
        out_dir.mkdir(parents=True)
        # Write exactly 1.5 MiB (1.5 * 1024 * 1024 bytes)
        size_bytes = int(1.5 * 1024 * 1024)
        (out_dir / "base.ext4").write_bytes(b"\x00" * size_bytes)

        status = image.image_status(tc)

        assert status["size_mb"] == 1.5

    def test_size_mb_is_float(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        out_dir = tc.image_output_dir()
        out_dir.mkdir(parents=True)
        (out_dir / "base.ext4").write_bytes(b"\x00" * (2 * 1024 * 1024))

        status = image.image_status(tc)

        assert isinstance(status["size_mb"], float)

    def test_build_date_from_meta_json(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        out_dir = tc.image_output_dir()
        out_dir.mkdir(parents=True)
        (out_dir / "base.ext4").write_bytes(b"\x00" * 1024)

        build_date = "2025-01-15T12:34:56+00:00"
        meta = {"build_date": build_date, "image_size_mb": 1.0}
        (out_dir / "meta.json").write_text(json.dumps(meta))

        status = image.image_status(tc)

        assert status["build_date"] == build_date

    def test_build_date_none_when_no_meta(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        out_dir = tc.image_output_dir()
        out_dir.mkdir(parents=True)
        (out_dir / "base.ext4").write_bytes(b"\x00" * 1024)
        # No meta.json written

        status = image.image_status(tc)

        assert status["build_date"] is None

    def test_path_is_string(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        out_dir = tc.image_output_dir()
        out_dir.mkdir(parents=True)
        (out_dir / "base.ext4").write_bytes(b"\x00" * 1024)

        status = image.image_status(tc)

        assert isinstance(status["path"], str)

    def test_path_points_to_base_ext4(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        out_dir = tc.image_output_dir()
        out_dir.mkdir(parents=True)
        (out_dir / "base.ext4").write_bytes(b"\x00" * 1024)

        status = image.image_status(tc)

        assert status["path"].endswith("base.ext4")

    def test_is_stale_called_with_image_artifact(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        out_dir = tc.image_output_dir()
        out_dir.mkdir(parents=True)
        (out_dir / "base.ext4").write_bytes(b"\x00" * 1024)

        image.image_status(tc)

        # image_status now threads the bound TargetConfig's variant into
        # is_stale so variant-scoped images report staleness correctly.
        tc.is_stale.assert_called_once_with(
            "image", kernel=None, variant=tc.variant_name
        )

    def test_is_stale_not_called_when_no_image(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = _make_target_config(tmp_path)
        image.image_status(tc)

        tc.is_stale.assert_not_called()


class TestImageOutputDirPerKernel:
    """build-image --kernel produces distinct paths for different kernels."""

    def test_distinct_paths_for_distinct_kernels(
        self, tmp_targets: Path
    ) -> None:
        from tests.conftest import _make_config

        tc = _make_config(tmp_targets)
        p1 = tc.image_output_dir("5.14-rhel9.7")
        p2 = tc.image_output_dir("5.14-rhel9.5")
        assert p1 != p2
        assert p1.name == "5.14-rhel9.7"
        assert p2.name == "5.14-rhel9.5"
        assert p1.parent == p2.parent
        assert p1.parent.name == "images"


class TestCheckMke2fs:
    """_check_mke2fs does two things: a `priv.which` presence check for
    mke2fs and fakeroot, then a functional check on `mke2fs -V` output.

    These tests are about the second one, so the first is satisfied here
    rather than left to chance.  Without this they only passed on a host
    that happened to have both tools installed -- on any other they all
    failed on the presence check, never reaching the behaviour under
    test.  `priv.which` calls `shutil.which`, so patching the attribute
    on the shutil module is what reaches it.
    """

    @pytest.fixture(autouse=True)
    def _tools_present(self) -> Iterator[None]:
        with patch("shutil.which", return_value="/usr/sbin/mke2fs"):
            yield

    def test_does_not_raise_when_mke2fs_present(self) -> None:
        import ltvm_pkg.image_build as image

        mock_result = MagicMock()
        mock_result.stdout = ""
        mock_result.stderr = "mke2fs 1.47.0 (5-Feb-2023)\n"

        with patch("subprocess.run", return_value=mock_result):
            # Should not raise
            image._check_mke2fs()

    def test_does_not_raise_when_mke2fs_in_stdout(self) -> None:
        import ltvm_pkg.image_build as image

        mock_result = MagicMock()
        mock_result.stdout = "mke2fs 1.47.0"
        mock_result.stderr = ""

        with patch("subprocess.run", return_value=mock_result):
            image._check_mke2fs()

    def test_raises_runtime_error_when_not_found(self) -> None:
        import ltvm_pkg.image_build as image

        mock_result = MagicMock()
        mock_result.stdout = ""
        mock_result.stderr = "some other tool output"

        with patch("subprocess.run", return_value=mock_result):
            with pytest.raises(RuntimeError, match="mke2fs not functional"):
                image._check_mke2fs()

    def test_raises_runtime_error_on_empty_output(self) -> None:
        import ltvm_pkg.image_build as image

        mock_result = MagicMock()
        mock_result.stdout = ""
        mock_result.stderr = ""

        with patch("subprocess.run", return_value=mock_result):
            with pytest.raises(RuntimeError):
                image._check_mke2fs()

    def test_calls_mke2fs_with_version_flag(self) -> None:
        import ltvm_pkg.image_build as image

        mock_result = MagicMock()
        mock_result.stdout = "mke2fs 1.47.0"
        mock_result.stderr = ""

        with patch("subprocess.run", return_value=mock_result) as mock_run:
            image._check_mke2fs()
            args, kwargs = mock_run.call_args
            assert args[0] == ["/usr/sbin/mke2fs", "-V"]


class TestE2fsprogsInSbin:
    """Debian installs e2fsprogs in /usr/sbin, which is not in the PATH
    of a normal user.  The image build must find the tools there."""

    TOOLS = ("mke2fs", "e2fsck", "resize2fs", "tune2fs")

    @pytest.fixture
    def sbin(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """A PATH with fakeroot only, and the tools in an sbin directory."""
        from ltvm_pkg import priv

        bin_dir = tmp_path / "bin"
        sbin_dir = tmp_path / "sbin"
        for directory, names in (
            (bin_dir, ("fakeroot",)),
            (sbin_dir, self.TOOLS),
        ):
            directory.mkdir()
            for name in names:
                (directory / name).write_text("#!/bin/sh\n")
                (directory / name).chmod(0o755)
        monkeypatch.setenv("PATH", str(bin_dir))
        monkeypatch.setattr(priv, "_SBIN_DIRS", (str(sbin_dir),))
        return sbin_dir

    def test_preflight_runs_mke2fs_from_sbin(self, sbin: Path) -> None:
        version = MagicMock(stdout="", stderr="mke2fs 1.47.0 (5-Feb-2023)\n")
        with patch("subprocess.run", return_value=version) as run:
            ib._check_mke2fs()
        assert run.call_args.args[0] == [str(sbin / "mke2fs"), "-V"]

    def test_preflight_names_a_tool_that_is_in_no_directory(
        self, sbin: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg import priv

        monkeypatch.setattr(priv, "_SBIN_DIRS", ())
        with pytest.raises(
            RuntimeError, match=r"missing host tool\(s\): mke2fs"
        ):
            ib._check_mke2fs()

    def test_export_runs_every_tool_from_sbin(
        self, sbin: Path, tmp_path: Path
    ) -> None:
        out = tmp_path / "images"
        out.mkdir()
        cmds: list[list[str]] = []

        def fake_run(cmd: list[str], *a: object, **kw: object) -> object:
            cmds.append(cmd)
            if cmd[0] == "fakeroot":
                (tmp,) = out.glob("ltvm-image-*.ext4")
                tmp.write_bytes(b"image")
            output = "cid\n" if kw.get("text") else b""
            return subprocess.CompletedProcess(cmd, 0, output, output)

        with (
            patch.object(ib.subprocess, "run", side_effect=fake_run),
            patch.object(ib, "_is_macos_build_host", return_value=False),
        ):
            ib._export_to_ext4("tag", out)

        (script,) = [c[-1] for c in cmds if c[0] == "fakeroot"]
        assert f"{sbin / 'mke2fs'} -t ext4" in script
        ran = {Path(c[0]).name: c[0] for c in cmds}
        for tool in ("e2fsck", "resize2fs", "tune2fs"):
            assert ran[tool] == str(sbin / tool)


class TestSelinuxLabels:
    """An image with SELinux on is labelled at build: the labels its
    own policy gives every path are set under the extract's fakeroot,
    so mke2fs -d writes them and the first boot need not relabel."""

    def _export(
        self, tmp_path: Path, labels: bytes
    ) -> tuple[list[list[str]], str]:
        out = tmp_path / "images"
        out.mkdir()
        cmds: list[list[str]] = []

        def fake_run(cmd: list[str], *a: object, **kw: object) -> object:
            cmds.append(cmd)
            if cmd[:2] == ["podman", "run"]:
                kw["stdout"].write(labels)  # type: ignore[attr-defined]
            if cmd[0] == "fakeroot":
                (tmp,) = out.glob("ltvm-image-*.ext4")
                tmp.write_bytes(b"image")
            output = "cid\n" if kw.get("text") else b""
            return subprocess.CompletedProcess(cmd, 0, output, output)

        with (
            patch.object(ib.subprocess, "run", side_effect=fake_run),
            patch.object(ib, "_is_macos_build_host", return_value=False),
        ):
            ib._export_to_ext4("tag", out)
        (script,) = [c[-1] for c in cmds if c[0] == "fakeroot"]
        return cmds, script

    def test_an_image_without_selinux_is_built_as_before(
        self, tmp_path: Path
    ) -> None:
        cmds, script = self._export(tmp_path, b"")
        (run,) = [c for c in cmds if c[:2] == ["podman", "run"]]
        assert run[run.index("tag") + 1 :][:2] == ["sh", "-c"]
        assert "selinux-labels" not in script
        assert "setxattr" not in script

    def test_an_selinux_image_is_labelled_before_mke2fs(
        self, tmp_path: Path
    ) -> None:
        _, script = self._export(tmp_path, b"/\0system_u:object_r:root_t:s0\0")
        label = script.index("setxattr")
        assert script.index("chmod -R u+rX") < label < script.index("mke2fs")
        assert "selinux-labels" in script

    @pytest.mark.skipif(
        subprocess.run(["sh", "-c", "command -v fakeroot"]).returncode != 0
        or not hasattr(os, "setxattr"),
        reason="needs fakeroot and Linux extended attributes",
    )
    def test_the_labels_land_on_the_tree(self, tmp_path: Path) -> None:
        import sys

        root = tmp_path / "rootfs"
        (root / "etc").mkdir(parents=True)
        (root / "etc" / "passwd").write_text("")
        (root / "bin").symlink_to("usr/bin")
        (root / ".autorelabel").write_text("")
        labels = tmp_path / "labels"
        labels.write_bytes(
            b"/etc/passwd\0system_u:object_r:passwd_file_t:s0\0"
            b"/bin\0system_u:object_r:bin_t:s0\0"
            b"/gone\0system_u:object_r:etc_t:s0\0"
        )
        check = (
            "import os, sys; r = sys.argv[1]; "
            "print(os.getxattr(r + '/etc/passwd', 'security.selinux')); "
            "print(os.getxattr(r + '/bin', 'security.selinux', "
            "follow_symlinks=False))"
        )
        r = subprocess.run(
            [
                "fakeroot",
                sys.executable,
                "-c",
                f"import subprocess, sys; "
                f"subprocess.run([sys.executable, '-c', {ib._SELINUX_APPLY_PY!r},"
                f" {str(root)!r}, {str(labels)!r}], check=True); "
                f"subprocess.run([sys.executable, '-c', {check!r},"
                f" {str(root)!r}], check=True)",
            ],
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr
        assert r.stdout.split() == [
            r"b'system_u:object_r:passwd_file_t:s0\x00'",
            r"b'system_u:object_r:bin_t:s0\x00'",
        ]
        assert not (root / ".autorelabel").exists()


class TestKdumpInjectLines:
    """_kdump_inject_lines bakes vmlinuz + initramfs into the image."""

    def _setup_kdir(
        self,
        tmp_path: Path,
        with_vmlinuz: bool = True,
        with_kconfig: bool = False,
        with_vmlinux: bool = False,
    ) -> tuple[Path, Path]:
        kdir = tmp_path / "kernel"
        kdir.mkdir()
        if with_vmlinuz:
            (kdir / "vmlinuz").write_bytes(b"bzImage")
        if with_vmlinux:
            (kdir / "vmlinux").write_bytes(b"ELF")
        if with_kconfig:
            (kdir / "build-tree").mkdir()
            (kdir / "build-tree" / ".config").write_text("CONFIG_X=y\n")
        inject = tmp_path / "inject"
        inject.mkdir()
        return kdir, inject

    def test_rhel_emits_copy_and_dracut(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        kdir, inject = self._setup_kdir(tmp_path)
        lines = image._kdump_inject_lines(kdir, inject, "5.14.0-foo", "rhel")

        text = "\n".join(lines)
        assert "COPY vmlinuz /boot/vmlinuz-5.14.0-foo" in text
        assert "dracut --kver 5.14.0-foo" in text
        assert "/boot/initramfs-5.14.0-foo.img" in text
        assert (inject / "vmlinuz").exists()

    def test_debian_emits_update_initramfs(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        kdir, inject = self._setup_kdir(tmp_path, with_kconfig=True)
        lines = image._kdump_inject_lines(kdir, inject, "5.14.0-foo", "debian")

        text = "\n".join(lines)
        assert "COPY vmlinuz /boot/vmlinuz-5.14.0-foo" in text
        assert "COPY kconfig /boot/config-5.14.0-foo" in text
        assert "update-initramfs -c -k 5.14.0-foo" in text
        assert "/var/lib/kdump/initrd.img-5.14.0-foo" in text
        assert "dracut" not in text
        assert (inject / "kconfig").exists()

    def test_debian_without_kconfig_skips_config_copy(
        self, tmp_path: Path
    ) -> None:
        import ltvm_pkg.image_build as image

        kdir, inject = self._setup_kdir(tmp_path)
        lines = image._kdump_inject_lines(kdir, inject, "5.14.0-foo", "debian")
        text = "\n".join(lines)
        assert "COPY kconfig" not in text
        assert "update-initramfs" in text

    def test_no_kver_returns_empty(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        kdir, inject = self._setup_kdir(tmp_path)
        assert image._kdump_inject_lines(kdir, inject, None, "rhel") == []
        assert image._kdump_inject_lines(kdir, inject, "", "rhel") == []

    def test_vmlinux_fallback_no_dracut(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        kdir, inject = self._setup_kdir(
            tmp_path, with_vmlinuz=False, with_vmlinux=True
        )
        lines = image._kdump_inject_lines(kdir, inject, "5.14.0-foo", "rhel")
        text = "\n".join(lines)
        assert "COPY vmlinuz /boot/vmlinuz-5.14.0-foo" in text
        assert "dracut" not in text
        assert "update-initramfs" not in text
        assert (inject / "vmlinuz").exists()

    def test_no_kernel_images_returns_empty(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        kdir, inject = self._setup_kdir(tmp_path, with_vmlinuz=False)
        assert (
            image._kdump_inject_lines(kdir, inject, "5.14.0-foo", "rhel") == []
        )


class TestPrebuildToolsNative:
    """The cross-build prebuild script runs two builder scripts in one
    `podman run -c`, so its failure handling is the only thing standing
    between a partial cross build and a green image."""

    def _command(self, tmp_path: Path, e2fsprogs: bool = True) -> list[str]:
        """The podman run of a prebuild for aarch64."""
        import ltvm_pkg.image_build as image

        tc = MagicMock(arch="aarch64")
        tc.name = "rocky9-64k"
        seen: list[list[str]] = []

        def podman(cmd: list[str], **kw: object) -> MagicMock:
            seen.append(cmd)
            return MagicMock(returncode=0)

        with (
            patch("platform.machine", return_value="x86_64"),
            patch(
                "ltvm_pkg.kernel_build._ensure_kernel_builder",
                return_value="ltvm-build-rocky9-64k-aarch64",
            ),
            patch(
                "ltvm_pkg.release_package.container_image_id",
                return_value="sha256:" + "a" * 64,
            ),
            patch("ltvm_pkg.module_build.run_podman_with_cleanup", podman),
            patch.dict("os.environ", {"XDG_CACHE_HOME": str(tmp_path)}),
        ):
            image._prebuild_tools_native(
                tc, tmp_path / "out", e2fsprogs=e2fsprogs
            )
        (cmd,) = seen
        return cmd

    def _script(self, tmp_path: Path, e2fsprogs: bool = True) -> str:
        return self._command(tmp_path, e2fsprogs)[-1]

    def test_it_runs_in_the_container_that_the_kernel_is_built_in(
        self, tmp_path: Path
    ) -> None:
        cmd = self._command(tmp_path)
        assert cmd[cmd.index("-c") - 1] == "ltvm-build-rocky9-64k-aarch64"

    def test_a_kept_sysroot_is_its_own(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Lustre's holds an e2fsprogs that the image's would be
        configured with."""
        from ltvm_pkg import lustre_build

        # a Mac keeps none
        monkeypatch.setattr(ib, "_is_macos_build_host", lambda: False)
        cmd = self._command(tmp_path)
        (mount,) = [a for a in cmd if a.endswith(":/sysroot-aarch64")]
        kept = Path(mount.partition(":")[0])
        assert kept.is_dir()
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
        for image_id, stays in (("a", True), ("b", False)):
            with patch(
                "ltvm_pkg.release_package.container_image_id",
                return_value="sha256:" + image_id * 64,
            ):
                lustres = lustre_build.cross_sysroot_dir(
                    "ltvm-build-rocky9-64k-aarch64", "x86_64"
                )
            assert lustres != kept
            assert kept.exists() is stays

    @pytest.mark.parametrize("manager", ["dnf", "zypper"])
    @pytest.mark.parametrize("fails", [False, True])
    def test_the_tools_are_built_only_with_a_whole_sysroot(
        self, tmp_path: Path, manager: str, fails: bool
    ) -> None:
        sysroot = tmp_path / "sysroot"
        script = self._script(tmp_path)
        for path, here in (
            ("/sysroot-aarch64", sysroot),
            ("/output", tmp_path / "out"),
            ("/tmp/zypp-", tmp_path / "zypp-"),
            ("/usr/lib64/gcc/", tmp_path / "gcc"),
            (". /etc/os-release", "VERSION_ID=15.6"),
            ("/ltvm-built", tmp_path),
        ):
            script = script.replace(path, str(here))
        repos = sysroot / "etc" / "zypp" / "repos.d"
        # The package manager fails when it is to fill the sysroot.
        stubs = f"""
command() {{ [ "$2" = {manager} ]; }}
rpm() {{ echo 9; }}
flock() {{ :; }}
{manager}() {{
  case "$*" in
  *addrepo*) [ ! -e {repos}/${{!#}} ] || return 4
    mkdir -p {repos}; touch {repos}/${{!#}} ;;
  *root*install*) echo "$*" >> {tmp_path}/installed
    {"return 1" if fails else ":"} ;; esac
}}
ln() {{ :; }}
bash() {{ echo "$1 $SYSROOT" >> {tmp_path}/built; }}
"""
        for _ in range(2):
            r = subprocess.run(["bash", "-c", stubs + script])
            assert (r.returncode != 0) is fails
        installs = (tmp_path / "installed").read_text().splitlines()
        assert all("libuuid-devel" in i for i in installs)
        if fails:
            assert len(installs) == 2
            assert not (tmp_path / "built").exists()
        else:
            assert len(installs) == 1
            assert (tmp_path / "built").read_text().splitlines() == [
                f"/input/build-tools.sh {sysroot}",
                f"/input/build-e2fsprogs.sh {sysroot}",
            ] * 2

    def test_script_aborts_on_a_failed_builder_script(
        self, tmp_path: Path
    ) -> None:
        """`bash build-tools.sh` is not the last command in the script.

        Without `set -e` its exit status was discarded outright -- only
        build-e2fsprogs.sh could fail the check=True -- so a failure
        partway through build-tools.sh (which creates $PREFIX/bin early)
        left a partial _prebuilt/usr/local/, the COPY succeeded, and the
        image shipped silently missing test tools.
        """
        script = self._script(tmp_path)
        assert script.startswith("set -e\n")
        assert "bash /input/build-tools.sh" in script

    def test_a_previous_prebuild_is_cleared(self, tmp_path: Path) -> None:
        """build-tools.sh clones FlameGraph into the output and fails
        when a previous build's clone is still there."""
        stale = tmp_path / "out" / "usr" / "local" / "FlameGraph"
        stale.mkdir(parents=True)
        self._script(tmp_path)
        assert not stale.exists()
        assert (tmp_path / "out").is_dir()

    def test_e2fsprogs_is_built_unless_the_image_installs_packages(
        self, tmp_path: Path
    ) -> None:
        """An image that installs Whamcloud's packages has no use for a
        cross-built e2fsprogs."""
        assert "bash /input/build-e2fsprogs.sh" in self._script(tmp_path)
        script = self._script(tmp_path, e2fsprogs=False)
        assert "bash /input/build-e2fsprogs.sh" not in script
        assert "bash /input/build-tools.sh" in script


class TestLustreInjectLines:
    """_lustre_inject_lines stages Lustre modules+userland into the
    image build context."""

    def _make_staging(self, tmp_path: Path, kver: str) -> Path:
        staging = tmp_path / "staging"
        (staging / "lib" / "modules" / kver / "extra").mkdir(parents=True)
        (staging / "lib" / "modules" / kver / "extra" / "lustre.ko").write_text(
            "M"
        )
        (staging / "usr" / "sbin").mkdir(parents=True)
        (staging / "usr" / "sbin" / "mount.lustre").write_text("X")
        (staging / "etc").mkdir()
        (staging / "etc" / "ldev.conf").write_text("")
        return staging

    def test_emits_module_and_userland_copies(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        staging = self._make_staging(tmp_path, "5.14.0-foo")
        inject = tmp_path / "inject"
        inject.mkdir()

        # Pin to the Linux build path: COPY <dir>/ <target>.  The macOS
        # branch (ADD <tar.gz> <target>) is exercised separately so a
        # single test stays readable.
        with patch.object(image, "_is_macos_build_host", return_value=False):
            lines = image._lustre_inject_lines(
                staging, inject, "5.14.0-foo", "rhel"
            )
        text = "\n".join(lines)
        assert "COPY lustre-extra/ /lib/modules/5.14.0-foo/extra/" in text
        assert "COPY lustre-userland-usr/ /usr/" in text
        assert "COPY lustre-userland-etc/ /etc/" in text
        assert "depmod -a 5.14.0-foo" in text
        assert (inject / "lustre-extra" / "lustre.ko").read_text() == "M"
        assert (
            inject / "lustre-userland-usr" / "sbin" / "mount.lustre"
        ).read_text() == "X"

    def test_debian_same_layout(self, tmp_path: Path) -> None:
        """An `extra/` layout is staged the same way whatever the family.

        Note this fixture *builds* an extra/ tree, so it pins that the
        os_family argument changes nothing -- not that Debian's DESTDIR
        actually produces extra/.  The net/+fs/ layout lustre_build's
        install verification accepts is covered below.
        """
        import ltvm_pkg.image_build as image

        staging = self._make_staging(tmp_path, "6.1.0-deb")
        inject = tmp_path / "inject"
        inject.mkdir()

        with patch.object(image, "_is_macos_build_host", return_value=False):
            lines = image._lustre_inject_lines(
                staging, inject, "6.1.0-deb", "debian"
            )
        text = "\n".join(lines)
        assert "COPY lustre-extra/ /lib/modules/6.1.0-deb/extra/" in text
        assert "depmod -a 6.1.0-deb" in text

    def test_modules_outside_extra_are_staged_too(self, tmp_path: Path) -> None:
        """net/ + fs/ instead of extra/ -- the layout lustre_build's
        own install verification documents for Debian/Ubuntu.

        This used to COPY extra/ and nothing else, with no else branch:
        the build stayed green and shipped an image with the Lustre
        userland, a depmod pass, a meta.json naming a lustre_version --
        and no Lustre .ko at all.
        """
        import ltvm_pkg.image_build as image

        kver = "6.8.0-deb"
        staging = tmp_path / "staging"
        mods = staging / "lib" / "modules" / kver
        (mods / "net" / "lustre").mkdir(parents=True)
        (mods / "net" / "lustre" / "ptlrpc.ko").write_text("P")
        (mods / "fs" / "lustre").mkdir(parents=True)
        (mods / "fs" / "lustre" / "lustre.ko").write_text("L")
        # depmod output left behind by `make install`: must not be
        # staged, or it would overwrite the image's own depmod pass.
        (mods / "modules.dep").write_text("stale")
        (staging / "usr" / "sbin").mkdir(parents=True)
        (staging / "usr" / "sbin" / "mount.lustre").write_text("X")
        inject = tmp_path / "inject"
        inject.mkdir()

        with patch.object(image, "_is_macos_build_host", return_value=False):
            lines = image._lustre_inject_lines(staging, inject, kver, "debian")
        text = "\n".join(lines)
        assert f"COPY lustre-mod-net/ /lib/modules/{kver}/net/" in text
        assert f"COPY lustre-mod-fs/ /lib/modules/{kver}/fs/" in text
        assert (
            inject / "lustre-mod-net" / "lustre" / "ptlrpc.ko"
        ).read_text() == "P"
        assert (
            inject / "lustre-mod-fs" / "lustre" / "lustre.ko"
        ).read_text() == ("L")
        assert not (inject / "modules.dep").exists()
        assert f"depmod -a {kver}" in text

    def test_no_modules_for_this_kver_raises(self, tmp_path: Path) -> None:
        """Staging built against a *different* kernel must fail loud.

        The caller's pre-check only asks for any *.ko anywhere under
        staging, so it passes here -- which is exactly why the silent
        skip was invisible.
        """
        import ltvm_pkg.image_build as image

        staging = self._make_staging(tmp_path, "5.14.0-other")
        assert any(staging.rglob("*.ko"))  # the pre-check would pass
        inject = tmp_path / "inject"
        inject.mkdir()

        with patch.object(image, "_is_macos_build_host", return_value=False):
            with pytest.raises(FileNotFoundError, match="No Lustre modules"):
                image._lustre_inject_lines(
                    staging, inject, "5.14.0-wanted", "rhel"
                )

    def test_a_module_dir_with_no_ko_is_skipped(self, tmp_path: Path) -> None:
        """An empty net/ beside a populated extra/ adds no COPY."""
        import ltvm_pkg.image_build as image

        kver = "5.14.0-foo"
        staging = self._make_staging(tmp_path, kver)
        (staging / "lib" / "modules" / kver / "net").mkdir()
        inject = tmp_path / "inject"
        inject.mkdir()

        with patch.object(image, "_is_macos_build_host", return_value=False):
            lines = image._lustre_inject_lines(staging, inject, kver, "rhel")
        text = "\n".join(lines)
        assert "lustre-mod-net" not in text
        assert f"COPY lustre-extra/ /lib/modules/{kver}/extra/" in text

    def test_macos_emits_tar_add_lines(self, tmp_path: Path) -> None:
        """On macOS the inject helper bundles each subtree into a
        tar.gz and emits ``ADD <name>.tar.gz <path>`` so podman build
        does a single listxattr probe instead of one-per-file (the
        APFS com.apple.provenance + virtiofs ENOMEM trap).

        The tar call is stubbed rather than executed: this branch runs
        only on macOS, where ``tar`` is bsdtar, and it uses bsdtar's
        ``--uid``/``--gid`` spelling.  Running it for real on Linux
        invokes GNU tar, which has ``--owner``/``--group`` instead and
        rejects ``--uid`` outright -- so the old version of this test
        failed on every Linux host.  Stubbing also lets us pin the tar
        flags themselves, which carry real weight (see _stage_subtree:
        numeric root ownership avoids a podman ADD lchown failure, and
        COPYFILE_DISABLE suppresses AppleDouble sidecars that break
        depmod).
        """
        import ltvm_pkg.image_build as image

        staging = self._make_staging(tmp_path, "5.14.0-foo")
        inject = tmp_path / "inject"
        inject.mkdir()

        calls: list[tuple[list[str], dict]] = []

        def fake_tar(argv: list[str], **kw: object) -> object:
            calls.append((argv, kw))
            # Stand in for bsdtar: produce the archive the caller and
            # the Dockerfile line both expect to exist.
            Path(argv[argv.index("-czf") + 1]).write_bytes(b"")
            return subprocess.CompletedProcess(argv, 0)

        with (
            patch.object(image, "_is_macos_build_host", return_value=True),
            patch.object(image.subprocess, "run", side_effect=fake_tar),
        ):
            lines = image._lustre_inject_lines(
                staging, inject, "5.14.0-foo", "rhel"
            )
        text = "\n".join(lines)
        assert "ADD lustre-extra.tar.gz /lib/modules/5.14.0-foo/extra/" in text
        assert "ADD lustre-userland-usr.tar.gz /usr/" in text
        # The corresponding archives actually got produced.
        assert (inject / "lustre-extra.tar.gz").is_file()
        assert (inject / "lustre-userland-usr.tar.gz").is_file()

        assert calls, "no tar invocation"
        for argv, kw in calls:
            assert "--numeric-owner" in argv
            assert argv[argv.index("--uid") + 1] == "0"
            assert argv[argv.index("--gid") + 1] == "0"
            assert kw["env"]["COPYFILE_DISABLE"] == "1"

    def test_no_shell_interpolation_in_copy_sources(
        self, tmp_path: Path
    ) -> None:
        import ltvm_pkg.image_build as image

        staging = self._make_staging(tmp_path, "5.14.0-foo")
        inject = tmp_path / "inject"
        inject.mkdir()
        lines = image._lustre_inject_lines(
            staging, inject, "5.14.0-foo", "rhel"
        )
        for line in lines:
            # Tar-in-tar-out via copytree means every COPY is a fixed
            # literal path, not a shell glob/expansion.
            assert "$(" not in line
            assert "*" not in line


class TestBuildImageWithLustre:
    """--with-lustre flips the input hash and requires staging."""

    def _lustre_tree_with_staging(
        self,
        tmp_targets: Path,
        tmp_path: Path,
        kernel_dir: str,
    ) -> Path:
        from ltvm_pkg.lustre_build import staging_path

        lt = tmp_path / "tree"
        lt.mkdir()
        staging = staging_path(lt, "rocky9", arch="x86_64", kernel=kernel_dir)
        (staging / "lib" / "modules" / "5.14.0-foo" / "extra").mkdir(
            parents=True
        )
        (
            staging / "lib" / "modules" / "5.14.0-foo" / "extra" / "lustre.ko"
        ).write_text("M")
        (staging / "usr" / "sbin").mkdir(parents=True)
        (staging / "usr" / "sbin" / "mount.lustre").write_text("X")
        (staging / ".ltvm-staging-meta.json").write_text(
            '{"module_symvers_sha256": "deadbeef",'
            ' "lustre_modules_sha256": "c0ffee"}'
        )
        return lt

    def test_missing_staging_raises(
        self, tmp_targets: Path, tmp_path: Path
    ) -> None:
        import ltvm_pkg.image_build as image
        from tests.conftest import _make_config

        tc = _make_config(tmp_targets)
        lt = tmp_path / "empty-tree"
        lt.mkdir()
        # The staging guard is the subject; build_image's host-tool
        # preflight runs before it and would otherwise fail this test on
        # any machine without fakeroot installed, for the wrong reason.
        with (
            patch.object(image, "_check_mke2fs"),
            pytest.raises(FileNotFoundError, match="ltvm build lustre"),
        ):
            image.build_image(
                tc, force=True, kernel="5.14-rhel9.7", with_lustre=lt
            )

    def test_presence_flips_input_hash(
        self, tmp_targets: Path, tmp_path: Path
    ) -> None:
        from tests.conftest import _make_config

        tc = _make_config(tmp_targets)
        lt = self._lustre_tree_with_staging(
            tmp_targets, tmp_path, "5.14-rhel9.7"
        )
        # Hash without --with-lustre
        h0 = tc.input_hash("image", kernel="5.14-rhel9.7")

        from ltvm_pkg.image_build import _lustre_staging_hash_input
        from ltvm_pkg.lustre_build import staging_path

        staging = staging_path(
            lt, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        extra = _lustre_staging_hash_input(staging, read_staging_meta(staging))
        h1 = tc.input_hash("image", kernel="5.14-rhel9.7", extra=extra)
        assert h0 != h1

    def test_staging_hash_changes_when_symvers_changes(
        self, tmp_path: Path
    ) -> None:
        from ltvm_pkg.image_build import _lustre_staging_hash_input

        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / ".ltvm-staging-meta.json").write_text(
            '{"module_symvers_sha256": "aaaa", "lustre_modules_sha256": "zzzz"}'
        )
        h0 = _lustre_staging_hash_input(staging, read_staging_meta(staging))
        (staging / ".ltvm-staging-meta.json").write_text(
            '{"module_symvers_sha256": "bbbb", "lustre_modules_sha256": "zzzz"}'
        )
        h1 = _lustre_staging_hash_input(staging, read_staging_meta(staging))
        assert h0 != h1

    def test_staging_hash_changes_when_lustre_modules_change(
        self, tmp_path: Path
    ) -> None:
        """A Lustre rebuild against an unchanged kernel must invalidate.

        The kernel's Module.symvers is identical across two Lustre
        builds on one kernel, so keying the image on it alone means
        editing Lustre source, rebuilding and re-imaging silently keeps
        the previous modules baked in.
        """
        from ltvm_pkg.image_build import _lustre_staging_hash_input

        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / ".ltvm-staging-meta.json").write_text(
            '{"module_symvers_sha256": "same",'
            ' "lustre_modules_sha256": "before"}'
        )
        h0 = _lustre_staging_hash_input(staging, read_staging_meta(staging))
        (staging / ".ltvm-staging-meta.json").write_text(
            '{"module_symvers_sha256": "same",'
            ' "lustre_modules_sha256": "after"}'
        )
        h1 = _lustre_staging_hash_input(staging, read_staging_meta(staging))
        assert h0 != h1

    def test_staging_meta_without_lustre_digest_is_refused(
        self, tmp_path: Path
    ) -> None:
        """Pre-digest staging meta must fail loud, not silently reuse.

        Falling back to symvers-only for an old meta would reinstate
        exactly the skip this digest exists to prevent.
        """
        from ltvm_pkg.image_build import _lustre_staging_hash_input

        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / ".ltvm-staging-meta.json").write_text(
            '{"module_symvers_sha256": "aaaa"}'
        )
        with pytest.raises(FileNotFoundError, match="build lustre"):
            _lustre_staging_hash_input(staging, read_staging_meta(staging))


class TestGetPackageManifest:
    def test_returns_sorted_package_list(self) -> None:
        import ltvm_pkg.image_build as image

        rpm_output = "zlib-1.2.11-40.el9.x86_64\nbash-5.1.8-6.el9.x86_64\nattr-2.5.1-3.el9.x86_64\n"
        mock_result = MagicMock()
        mock_result.stdout = rpm_output

        with patch("ltvm_pkg.image_build._run", return_value=mock_result):
            packages = image._get_package_manifest("ltvm-image-rocky9")

        assert packages == [
            "attr-2.5.1-3.el9.x86_64",
            "bash-5.1.8-6.el9.x86_64",
            "zlib-1.2.11-40.el9.x86_64",
        ]

    def test_returns_sorted_list(self) -> None:
        import ltvm_pkg.image_build as image

        mock_result = MagicMock()
        mock_result.stdout = "zzz-1.0\naaa-1.0\nmmm-1.0\n"

        with patch("ltvm_pkg.image_build._run", return_value=mock_result):
            packages = image._get_package_manifest("ltvm-image-rocky9")

        assert packages == sorted(packages)

    def test_raises_on_called_process_error(self) -> None:
        import ltvm_pkg.image_build as image

        with patch(
            "ltvm_pkg.image_build._run",
            side_effect=subprocess.CalledProcessError(1, "podman"),
        ):
            with pytest.raises(subprocess.CalledProcessError):
                image._get_package_manifest("ltvm-image-rocky9")

    def test_strips_trailing_newline(self) -> None:
        import ltvm_pkg.image_build as image

        mock_result = MagicMock()
        mock_result.stdout = "pkg-1.0\n"

        with patch("ltvm_pkg.image_build._run", return_value=mock_result):
            packages = image._get_package_manifest("ltvm-image-rocky9")

        assert packages == ["pkg-1.0"]

    def test_passes_container_tag_to_run(self) -> None:
        import ltvm_pkg.image_build as image

        mock_result = MagicMock()
        mock_result.stdout = ""

        with patch(
            "ltvm_pkg.image_build._run", return_value=mock_result
        ) as mock_run:
            image._get_package_manifest("ltvm-image-rocky9")

        cmd = mock_run.call_args[0][0]
        assert "ltvm-image-rocky9" in cmd

    def test_empty_output_returns_empty_list(self) -> None:
        import ltvm_pkg.image_build as image

        mock_result = MagicMock()
        mock_result.stdout = ""

        with patch("ltvm_pkg.image_build._run", return_value=mock_result):
            packages = image._get_package_manifest("ltvm-image-rocky9")

        assert packages == []


class TestComputeImageSizeFromTar:
    def test_small_tar_hits_floor(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tarball = tmp_path / "r.tar"
        tarball.write_bytes(b"\0" * 1024)
        assert (
            image._compute_image_size_mb_from_tar(tarball)
            == image._IMAGE_SIZE_FLOOR_MB
        )

    def test_large_tar_scales_with_fudge(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tarball = tmp_path / "r.tar"
        # 2 GiB tar -> at least 2 GiB * 1.2 + headroom, safely above floor
        size = 2 * 1024 * 1024 * 1024
        with tarball.open("wb") as fp:
            fp.truncate(size)
        mb = image._compute_image_size_mb_from_tar(tarball)
        expected = (
            int(size * image._IMAGE_SIZE_FUDGE / (1024 * 1024))
            + image._IMAGE_SIZE_HEADROOM_MB
        )
        assert mb == expected
        assert mb > image._IMAGE_SIZE_FLOOR_MB


class TestBuildImageNotRootGated:
    @pytest.mark.parametrize(
        "argv",
        [
            ["build", "image", "rocky9", "--no-lustre"],
            ["build", "image", "rocky9", "--base-only"],
            ["build", "all", "rocky9", "--yes"],
        ],
        ids=["image", "image-base", "all"],
    )
    def test_a_plain_user_can_build(
        self,
        argv: list[str],
        tmp_targets: Path,
        lustre_tree: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """build image and build all must not be gated on root."""
        from ltvm_pkg import cli
        from tests.test_build_commands import _make_tc, _run_main

        # the suite itself may run as root
        monkeypatch.setattr(os, "getuid", lambda: 1000)
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
        if "all" in argv:
            argv = [*argv, "--lustre-tree", str(lustre_tree)]
        with (
            patch.object(
                cli, "TargetConfig", return_value=_make_tc(tmp_targets)
            ),
            patch.object(cli, "_gate_lustre_validation"),
            patch.object(cli, "_do_build_container"),
            patch.object(cli, "build_kernel", return_value={}),
            patch.object(cli, "build_lustre", return_value={}),
            patch.object(cli, "snapshot_lustre"),
            patch.object(cli, "build_image", return_value="i") as image,
            patch.object(cli, "build_image_base", return_value="b") as base,
        ):
            assert _run_main(argv) == cli.EXIT_OK
        assert image.call_count + base.call_count == 1


class TestLustreBakedImageStaleness:
    """An image baked with Lustre still has answerable inputs.

    Its input_hash folds in staging bytes that status cannot recompute,
    so the hash as a whole is unanswerable -- but the per-input digests
    still say whether a package list or Dockerfile moved.  Reporting
    "built (?)" for all of it meant an image built before a
    packages-os.txt change was handed to every new VM with nothing
    saying why the package was missing.
    """

    def _built_image(
        self, tmp_path: Path, meta: dict[str, object]
    ) -> MagicMock:
        tc = _make_target_config(tmp_path)
        out_dir = tc.image_output_dir()
        out_dir.mkdir(parents=True)
        (out_dir / "base.ext4").write_bytes(b"\x00" * 1024)
        (out_dir / "meta.json").write_text(json.dumps(meta))
        # The real comparison, over the digests each test gives.
        tc.moved_inputs = functools.partial(TargetConfig.moved_inputs, tc)
        return tc

    def test_a_moved_input_is_stale_even_with_lustre_baked(
        self, tmp_path: Path
    ) -> None:
        import ltvm_pkg.image_build as image

        tc = self._built_image(
            tmp_path,
            {
                "with_lustre": "/home/u/lustre-release",
                "input_components": {
                    "rocky9/packages-os.txt": "aaaa",
                    "extra-inputs": "1111",
                },
            },
        )
        tc.input_components.return_value = {
            "rocky9/packages-os.txt": "bbbb",
            "extra-inputs": "1111",
        }

        assert image.image_status(tc)["stale"] is True

    def test_only_the_unanswerable_input_leaves_it_unknown(
        self, tmp_path: Path
    ) -> None:
        import ltvm_pkg.image_build as image

        tc = self._built_image(
            tmp_path,
            {
                "with_lustre": "/home/u/lustre-release",
                "input_components": {
                    "rocky9/packages-os.txt": "aaaa",
                    "extra-inputs": "1111",
                },
            },
        )
        # Only the Lustre staging bytes differ -- status cannot
        # recompute those, so it must not claim either answer.
        tc.input_components.return_value = {
            "rocky9/packages-os.txt": "aaaa",
            "extra-inputs": "2222",
        }

        assert image.image_status(tc)["stale"] is None

    def test_an_image_without_recorded_digests_stays_unknown(
        self, tmp_path: Path
    ) -> None:
        import ltvm_pkg.image_build as image

        tc = self._built_image(
            tmp_path, {"with_lustre": "/home/u/lustre-release"}
        )

        assert image.image_status(tc)["stale"] is None

    def test_a_dropped_input_is_stale(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = self._built_image(
            tmp_path,
            {
                "with_lustre": "/home/u/lustre-release",
                "input_components": {
                    "rocky9/packages-os.txt": "aaaa",
                    "common/gone.sh": "cccc",
                },
            },
        )
        tc.input_components.return_value = {"rocky9/packages-os.txt": "aaaa"}

        assert image.image_status(tc)["stale"] is True

    def test_a_recompute_failure_is_not_fatal(self, tmp_path: Path) -> None:
        import ltvm_pkg.image_build as image

        tc = self._built_image(
            tmp_path,
            {
                "with_lustre": "/home/u/lustre-release",
                "input_components": {"rocky9/packages-os.txt": "aaaa"},
            },
        )
        tc.input_components.side_effect = RuntimeError("no targets.yaml")

        assert image.image_status(tc)["stale"] is None

    def test_status_carries_the_digests_for_why(self, tmp_path: Path) -> None:
        """`build status --why` reads them off the status dict.

        image_status names its keys individually rather than spreading
        meta, so omitting this one left --why unable to explain any
        image at all.
        """
        import ltvm_pkg.image_build as image

        components = {"rocky9/packages-os.txt": "aaaa"}
        tc = self._built_image(tmp_path, {"input_components": dict(components)})

        assert image.image_status(tc)["input_components"] == components


class TestEtcHosts:
    """Every image has an /etc/hosts naming localhost."""

    @pytest.mark.parametrize(
        "target",
        sorted(p.parent.name for p in TARGETS_DIR.glob("*/image.Dockerfile")),
    )
    def test_copied_where_the_base_image_has_none(self, target: str) -> None:
        """Debian and Ubuntu base images ship none, or an empty one; the
        file Rocky and openSUSE ship is not replaced."""
        text = (TARGETS_DIR / target / "image.Dockerfile").read_text()
        copied = "\nCOPY common/hosts /etc/hosts\n" in text
        assert copied == (TargetConfig(target).os_family == "debian")

    def test_names_localhost(self) -> None:
        entries = [
            line.split()
            for line in (TARGETS_DIR / "common/hosts").read_text().splitlines()
        ]
        assert ["127.0.0.1", "localhost"] in entries
        assert ["::1", "localhost", "ip6-localhost", "ip6-loopback"] in entries


class TestCrossPatchDockerfile:
    """A cross image build swaps the tool builds for COPYs of _prebuilt."""

    @staticmethod
    def _prebuilt(tmp_path: Path) -> Path:
        for d in ("usr/local", "opt", "lib", "sbin", "etc"):
            (tmp_path / d).mkdir(parents=True)
        return tmp_path

    @pytest.mark.parametrize(
        "target",
        sorted(p.parent.name for p in TARGETS_DIR.glob("*/image.Dockerfile")),
    )
    def test_every_image_dockerfile_patches(
        self, tmp_path: Path, target: str
    ) -> None:
        text = (TARGETS_DIR / target / "image.Dockerfile").read_text()
        out = ib.cross_patch_dockerfile(text, self._prebuilt(tmp_path))
        assert "bash /tmp/build-tools.sh" not in out
        assert "bash /tmp/build-e2fsprogs.sh" not in out
        assert ib.installs_e2fsprogs_packages(
            out
        ) == ib.installs_e2fsprogs_packages(text)

    def test_a_package_install_needs_no_e2fsprogs_build(
        self, tmp_path: Path
    ) -> None:
        """The package install runs under emulation as it is, and none of
        a prebuild's e2fsprogs directories are copied over it."""
        text = (
            "RUN bash /tmp/build-tools.sh\n"
            "RUN bash /tmp/install-e2fsprogs-wc.sh\n"
        )
        out = ib.cross_patch_dockerfile(text, self._prebuilt(tmp_path))
        assert "RUN bash /tmp/install-e2fsprogs-wc.sh\n" in out
        assert "COPY _prebuilt/sbin/" not in out
        assert "COPY _prebuilt/etc/" not in out

    def test_no_e2fsprogs_step_at_all_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="build-e2fsprogs.sh"):
            ib.cross_patch_dockerfile(
                "RUN bash /tmp/build-tools.sh\n", self._prebuilt(tmp_path)
            )

    def test_e2fsprogs_lib_and_sbin_are_copied(self, tmp_path: Path) -> None:
        """mke2fs and libext2fs install under /sbin and /lib, not /usr."""
        out = ib.cross_patch_dockerfile(
            "RUN bash /tmp/build-tools.sh\nRUN bash /tmp/build-e2fsprogs.sh\n",
            self._prebuilt(tmp_path),
        )
        assert "COPY _prebuilt/lib/ /usr/lib/\n" in out
        assert "COPY _prebuilt/sbin/ /usr/sbin/\n" in out
        assert "COPY _prebuilt/etc/ /etc/\n" in out
        assert "COPY _prebuilt/opt/ /opt/\n" in out

    def test_rhel_libraries_replace_the_distro_ones(
        self, tmp_path: Path
    ) -> None:
        """On RHEL the patched libext2fs must land where ld.so finds it."""
        out = ib.cross_patch_dockerfile(
            "RUN bash /tmp/build-tools.sh\nRUN bash /tmp/build-e2fsprogs.sh\n",
            self._prebuilt(tmp_path),
            libdir="/usr/lib64/",
        )
        assert "COPY _prebuilt/lib/ /usr/lib64/\n" in out

    def test_a_lib64_prebuild_goes_to_libdir(self, tmp_path: Path) -> None:
        """A site config that sets lib64 (Leap's) installs there."""
        (tmp_path / "lib64").mkdir()
        out = ib.cross_patch_dockerfile(
            "RUN bash /tmp/build-tools.sh\nRUN bash /tmp/build-e2fsprogs.sh\n",
            tmp_path,
            libdir="/usr/lib64/",
        )
        assert "COPY _prebuilt/lib64/ /usr/lib64/\n" in out

    def test_internal_libblkid_is_dropped(self, tmp_path: Path) -> None:
        for f in (
            "lib/libblkid.so.1",
            "lib/libblkid.so.1.0",
            "lib/libext2fs.so.2",
            "usr/lib/libblkid.a",
            "usr/lib/pkgconfig/blkid.pc",
            "usr/lib/pkgconfig/ext2fs.pc",
            "usr/include/blkid/blkid.h",
            "sbin/blkid",
            "sbin/findfs",
            "sbin/fsck",
            "sbin/mke2fs",
        ):
            (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / f).write_text("")
        ib._drop_internal_blkid(tmp_path)
        left = sorted(
            str(p.relative_to(tmp_path))
            for p in tmp_path.rglob("*")
            if p.is_file()
        )
        assert left == [
            "lib/libext2fs.so.2",
            "sbin/mke2fs",
            "usr/lib/pkgconfig/ext2fs.pc",
        ]

    def test_internal_libblkid_in_lib64_is_dropped(
        self, tmp_path: Path
    ) -> None:
        """Leap's site config puts e2fsprogs' libraries in usr/lib64."""
        for f in (
            "usr/lib64/libblkid.so.1",
            "usr/lib64/libext2fs.so.2",
            "usr/lib64/libblkid.a",
            "sbin/blkid",
            "usr/lib64/libuuid.so.1",
            "usr/lib64/pkgconfig/uuid.pc",
            "usr/bin/uuidgen",
        ):
            (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / f).write_text("")
        ib._drop_internal_blkid(tmp_path)
        left = sorted(
            str(p.relative_to(tmp_path))
            for p in tmp_path.rglob("*")
            if p.is_file()
        )
        assert left == ["usr/lib64/libext2fs.so.2"]

    def test_system_libblkid_build_is_left_alone(self, tmp_path: Path) -> None:
        """Without its own libblkid, e2fsprogs' fsck stays."""
        (tmp_path / "sbin").mkdir()
        (tmp_path / "sbin/fsck").write_text("")
        ib._drop_internal_blkid(tmp_path)
        assert (tmp_path / "sbin/fsck").exists()

    def test_rest_of_the_run_survives(self, tmp_path: Path) -> None:
        """ubuntu2604 wraps the call in a longer RUN; the rest stays."""
        text = (
            "RUN bash /tmp/build-tools.sh\n"
            "RUN bash /tmp/build-e2fsprogs.sh \\\n"
            "    && ldconfig \\\n"
            "    && mke2fs -V\n"
        )
        out = ib.cross_patch_dockerfile(text, self._prebuilt(tmp_path))
        assert out.index("COPY _prebuilt/usr/ /usr/") < out.index("ldconfig")
        assert "RUN true \\\n    && ldconfig \\\n    && mke2fs -V\n" in out

    def test_only_present_dirs_are_copied(self, tmp_path: Path) -> None:
        (tmp_path / "usr/local").mkdir(parents=True)
        out = ib.cross_patch_dockerfile(
            "RUN bash /tmp/build-tools.sh\nRUN bash /tmp/build-e2fsprogs.sh\n",
            tmp_path,
        )
        assert "_prebuilt/opt/" not in out
        assert "COPY _prebuilt/usr/local/ /usr/local/" in out

    def test_missing_call_is_an_error(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="build-e2fsprogs.sh"):
            ib.cross_patch_dockerfile(
                "RUN bash /tmp/build-tools.sh\n", self._prebuilt(tmp_path)
            )


class TestBuildImageCleansUp:
    """A successful image build leaves no -final image or stale files."""

    @pytest.mark.usefixtures("x86_host")
    def test_final_image_and_superseded_go_after_success(
        self, tmp_targets: Path
    ) -> None:
        """On an aarch64 host the x86_64 target is a cross build, whose
        native tool prebuild ran a real `podman build`."""
        import ltvm_pkg.image_build as image
        from tests.conftest import _make_config, _make_kernel_outputs

        tc = _make_config(tmp_targets)
        kdir = _make_kernel_outputs(tc)
        (kdir / "modules" / "lib" / "modules" / "5.14.0-foo").mkdir()
        out_dir = tc.image_output_dir(None)
        built: list[str] = []

        def run(cmd: list[str], **_kw: object) -> MagicMock:
            if cmd[:2] == ["podman", "build"]:
                built.append(cmd[cmd.index("-t") + 1])
            return MagicMock(returncode=0, stdout="", stderr="")

        def export(tag: str, d: Path) -> Path:
            d.mkdir(parents=True, exist_ok=True)
            f = d / "base-20260101T000000-abcdef.ext4"
            f.write_bytes(b"img")
            return f

        superseded = MagicMock()
        with (
            patch.object(image, "_check_mke2fs"),
            patch.object(image, "_run", side_effect=run),
            patch.object(image, "_export_to_ext4", side_effect=export),
            patch.object(image, "_get_package_manifest", return_value=[]),
            patch.object(image, "Superseded", return_value=superseded),
            patch.object(image, "discard") as rmi,
            patch.object(image, "prune_superseded", return_value=0) as prune,
        ):
            image.build_image(tc, force=True)

        assert built[0] == "ltvm-image-rocky9"
        final = built[-1]
        assert final.startswith("ltvm-image-rocky9-final-")
        rmi.assert_called_once_with(final)
        superseded.note.assert_called_once_with("ltvm-image-rocky9")
        superseded.drop.assert_called_once_with()
        prune.assert_called_once_with(out_dir)


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize(
    "edited", ["rocky9/image.Dockerfile", "common/packages-base.txt"]
)
def test_input_edited_during_the_build_is_not_recorded(
    tmp_targets: Path, monkeypatch: pytest.MonkeyPatch, edited: str
) -> None:
    """meta.json records the inputs podman was given, so the edit still
    makes the image stale."""
    import ltvm_pkg.image_build as image
    import ltvm_pkg.target_config as cfg
    from tests.conftest import _make_config, _make_kernel_outputs

    monkeypatch.setattr(cfg, "TARGETS_DIR", tmp_targets / "targets")
    tc = _make_config(tmp_targets)
    kdir = _make_kernel_outputs(tc)
    (kdir / "modules" / "lib" / "modules" / "5.14.0-foo").mkdir()
    path = tmp_targets / "targets" / edited
    assert path.is_file()
    want = tc.input_hash("image")

    def run(cmd: list[str], **_kw: object) -> MagicMock:
        if cmd[:2] == ["podman", "build"]:
            path.write_text("FROM edited\n")
        return MagicMock(returncode=0, stdout="", stderr="")

    def export(tag: str, d: Path) -> Path:
        f = d / "base-20260101T000000-abcdef.ext4"
        f.write_bytes(b"img")
        return f

    with (
        patch.object(image, "_check_mke2fs"),
        patch.object(image, "_run", side_effect=run),
        patch.object(image, "_export_to_ext4", side_effect=export),
        patch.object(image, "_get_package_manifest", return_value=[]),
        patch.object(image, "discard"),
        patch.object(image, "prune_superseded", return_value=0),
    ):
        image.build_image(tc, force=True)

    meta = json.loads((tc.image_output_dir(None) / "meta.json").read_text())
    assert meta["input_hash"] == want
    assert tc.input_hash("image") != want


class TestMofedKmodsRebuiltDuringTheImageBuild:
    """A forced MOFED build of the same kernel wipes the RPMs while the
    image's package layers build."""

    def _image(
        self, tmp_targets: Path, other: Callable[[Path], None]
    ) -> tuple[list[str], dict[str, Any]]:
        """Build an image; *other* runs once the RPMs were found fresh.
        Returns the RPMs given to podman, and the image's meta.json."""
        import ltvm_pkg.image_build as image
        import ltvm_pkg.mofed_kmod_build as mk
        from tests.test_mofed_kmod_staleness import (
            _mofed_tc,
            _seed_kernel,
            _seed_kmods,
        )

        tc = _mofed_tc(tmp_targets)
        kdir = _seed_kernel(tc, None, "kernelhash1")
        kver = "5.14.0-611.47.1.el9_7_lustre"
        (kdir / "modules" / "lib" / "modules" / kver).mkdir(parents=True)
        want = mk._input_hash(kver, mk._mofed_version(tc), "kernelhash1")
        out = _seed_kmods(tc, None, want)
        given: list[str] = []

        def layers(*_a: object) -> str:
            other(out)
            return "tag"

        def run(cmd: list[str], **_kw: object) -> MagicMock:
            given.extend(
                p.name for p in (Path(cmd[-1]) / "mofed-kmods").iterdir()
            )
            return MagicMock(returncode=0, stdout="", stderr="")

        def export(tag: str, d: Path) -> Path:
            f = d / "base-20260101T000000-abcdef.ext4"
            f.write_bytes(b"img")
            return f

        with (
            patch.object(image, "_check_mke2fs"),
            patch.object(image, "_build_base_layers", side_effect=layers),
            patch.object(image, "_run", side_effect=run),
            patch.object(image, "_export_to_ext4", side_effect=export),
            patch.object(image, "_get_package_manifest", return_value=[]),
            patch.object(image, "discard"),
            patch.object(image, "prune_superseded", return_value=0),
        ):
            image.build_image(tc)
        meta = json.loads((tc.image_output_dir(None) / "meta.json").read_text())
        return given, meta

    def test_waits_for_the_other_build(self, tmp_targets: Path) -> None:
        from ltvm_pkg.artifact_lock import build_lock

        threads: list[threading.Thread] = []

        def other(out: Path) -> None:
            wiped = threading.Event()

            def rebuild() -> None:
                with build_lock(out):
                    meta = (out / "meta.json").read_text()
                    (out / "meta.json").unlink()
                    (out / "kmod-mlnx-ofa.rpm").unlink()
                    wiped.set()
                    time.sleep(0.5)
                    for name in ("kmod-a.rpm", "kmod-b.rpm"):
                        (out / name).write_bytes(b"rpm")
                    (out / "meta.json").write_text(meta)

            threads.append(threading.Thread(target=rebuild))
            threads[0].start()
            assert wiped.wait(10)

        given, meta = self._image(tmp_targets, other)
        threads[0].join(10)
        assert sorted(given) == ["kmod-a.rpm", "kmod-b.rpm"]
        assert meta["mofed_kmods"] == ["kmod-a.rpm", "kmod-b.rpm"]

    @pytest.mark.parametrize("left", [[], ["kmod-first-of-two.rpm"]])
    def test_other_build_failed(
        self, tmp_targets: Path, left: list[str]
    ) -> None:
        def other(out: Path) -> None:
            (out / "meta.json").unlink()
            (out / "kmod-mlnx-ofa.rpm").unlink()
            for name in left:
                (out / name).write_bytes(b"rpm")

        with pytest.raises(RuntimeError, match="MOFED kmods"):
            self._image(tmp_targets, other)


class TestSkippedTestPackagesAreBuilt:
    """A test package a target cannot install is built by build-tools.sh,
    or the tests needing it skip: sanity 600a-d skipped on rocky10 for want
    of vmtouch (fb-cd606173b02e)."""

    SOURCE_BUILT = {"vmtouch"}

    def test_vmtouch_is_built_for_targets_that_skip_its_package(self) -> None:
        build_tools = (TARGETS_DIR / "common" / "build-tools.sh").read_text()
        skipping = [
            path.parent.name
            for path in sorted(TARGETS_DIR.glob("*/packages-skip.txt"))
            if "vmtouch" in path.read_text().split()
        ]
        assert "rocky10" in skipping
        assert 'VMTOUCH_REF="${VMTOUCH_REF:-' in build_tools
        assert '-o "$PREFIX/bin/vmtouch"' in build_tools

    def test_build_tools_parses(self) -> None:
        script = TARGETS_DIR / "common" / "build-tools.sh"
        subprocess.run(["bash", "-n", str(script)], check=True)
