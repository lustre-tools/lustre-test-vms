"""Tests for ltvm_pkg.cross_compile -- the single-source-of-truth
arch mapping shared between Python (kernel_build / lustre_build /
image_build) and the shell helper in targets/common/cross-compile-env.sh.
"""

from __future__ import annotations

import sys
from unittest.mock import patch

import pytest

from ltvm_pkg.cross_compile import (
    cross_info,
    host_deb_arch,
    host_podman_platform,
    podman_platform_for,
)


class TestCrossInfoNative:
    """When target == host, crossing is False and CROSS_COMPILE is unused."""

    def test_x86_64_native(self) -> None:
        i = cross_info("x86_64", "x86_64")
        assert i.crossing is False
        assert i.triple == "x86_64-linux-gnu"
        assert i.apt_triple == "x86-64-linux-gnu"
        assert i.kbuild_arch == "x86_64"
        assert i.deb_arch == "amd64"

    def test_aarch64_native(self) -> None:
        i = cross_info("aarch64", "aarch64")
        assert i.crossing is False
        assert i.triple == "aarch64-linux-gnu"
        assert i.apt_triple == "aarch64-linux-gnu"
        assert i.kbuild_arch == "arm64"
        assert i.deb_arch == "arm64"


class TestCrossInfoBothDirections:
    """Cross-compile is symmetric: either host arch can target either."""

    def test_x86_64_host_aarch64_target(self) -> None:
        i = cross_info("aarch64", "x86_64")
        assert i.crossing is True
        assert i.triple == "aarch64-linux-gnu"
        assert i.apt_triple == "aarch64-linux-gnu"
        assert i.kbuild_arch == "arm64"
        assert i.deb_arch == "arm64"

    def test_aarch64_host_x86_64_target(self) -> None:
        """The Apple Silicon case: ARM host, x86_64 target."""
        i = cross_info("x86_64", "aarch64")
        assert i.crossing is True
        assert i.triple == "x86_64-linux-gnu"
        assert i.apt_triple == "x86-64-linux-gnu"
        assert i.kbuild_arch == "x86_64"
        assert i.deb_arch == "amd64"


class TestCrossInfoArm64Alias:
    """Apple Silicon reports ``arm64`` from platform.machine(); it must
    fold into ``aarch64`` so targeting aarch64 on an arm64 Mac is NOT
    treated as a cross-compile.  Pre-8902414 this leaked through and
    configure ran with --host=aarch64-linux-gnu CC=aarch64-linux-gnu-gcc,
    which fails the kernel-module probe against a natively-built tree.
    """

    def test_aarch64_target_arm64_host_is_native(self) -> None:
        i = cross_info("aarch64", "arm64")
        assert i.crossing is False
        assert i.target_arch == "aarch64"
        assert i.host_arch == "aarch64"

    def test_arm64_target_aarch64_host_is_native(self) -> None:
        i = cross_info("arm64", "aarch64")
        assert i.crossing is False

    def test_arm64_target_arm64_host_is_native(self) -> None:
        i = cross_info("arm64", "arm64")
        assert i.crossing is False

    def test_amd64_target_x86_64_host_is_native(self) -> None:
        i = cross_info("amd64", "x86_64")
        assert i.crossing is False

    def test_arm64_host_x86_64_target_still_crosses(self) -> None:
        """Sanity: aliasing doesn't accidentally collapse real crosses."""
        i = cross_info("x86_64", "arm64")
        assert i.crossing is True


class TestAptSourcesUrl:
    """Ubuntu sources for the target arch: amd64 -> archive.ubuntu.com,
    everything else -> ports.ubuntu.com."""

    def test_amd64_uses_main_archive(self) -> None:
        assert (
            cross_info("x86_64", "aarch64").apt_sources_url
            == "http://archive.ubuntu.com/ubuntu"
        )

    def test_arm64_uses_ports(self) -> None:
        assert (
            "ports.ubuntu.com"
            in cross_info("aarch64", "x86_64").apt_sources_url
        )


class TestUnknownArch:
    def test_unknown_target_raises(self) -> None:
        with pytest.raises(ValueError, match="unknown target_arch"):
            cross_info("mips64", "x86_64")


class TestHostDebArch:
    def test_x86_64(self) -> None:
        assert host_deb_arch("x86_64") == "amd64"

    def test_aarch64(self) -> None:
        assert host_deb_arch("aarch64") == "arm64"

    def test_unknown_falls_back_to_amd64(self) -> None:
        """Safety net for odd uname -m values (e.g. arm64 alone on some
        Apple-native tooling) -- we don't want to crash downstream."""
        assert host_deb_arch("riscv64") == "amd64"


class TestPodmanPlatformFor:
    def test_x86_64(self) -> None:
        assert podman_platform_for("x86_64") == "linux/amd64"

    def test_aarch64(self) -> None:
        assert podman_platform_for("aarch64") == "linux/arm64"

    def test_apple_silicon_uname_form(self) -> None:
        """platform.machine() on Apple Silicon can report ``arm64``
        (Darwin) not ``aarch64`` (Linux).  Map it anyway."""
        assert podman_platform_for("arm64") == "linux/arm64"

    def test_amd64(self) -> None:
        assert podman_platform_for("amd64") == "linux/amd64"

    def test_unknown_defaults_to_amd64(self) -> None:
        assert podman_platform_for("riscv64") == "linux/amd64"


class TestHostPodmanPlatform:
    """The core of the s3f fix: container builds pick HOST arch, not
    target arch, so cross-compile actually fires."""

    def test_host_x86_64(self) -> None:
        with patch(
            "ltvm_pkg.cross_compile.platform.machine", return_value="x86_64"
        ):
            assert host_podman_platform() == "linux/amd64"

    def test_host_aarch64(self) -> None:
        with patch(
            "ltvm_pkg.cross_compile.platform.machine", return_value="aarch64"
        ):
            assert host_podman_platform() == "linux/arm64"

    def test_host_arm64_darwin(self) -> None:
        """Apple Silicon host targeting x86_64 Linux: the podman
        platform must be linux/arm64 (native on the Mac) so the
        container runs at full speed and the cross toolchain fires."""
        with patch(
            "ltvm_pkg.cross_compile.platform.machine", return_value="arm64"
        ):
            assert host_podman_platform() == "linux/arm64"


class TestCrossBuildScript:
    """What a cross Lustre build runs in the container."""

    def _script(self, tmp_path) -> str:
        from tests.test_zfs_wiring import _capture_container_build

        with patch("platform.machine", return_value="x86_64"):
            cmd = _capture_container_build(tmp_path, arch="aarch64")
        return cmd[-1]

    def test_target_arch_libs_come_from_the_containers_release(
        self, tmp_path
    ) -> None:
        """Multiarch needs both arches' copies of a library at one
        version, so the target arch's suite is the container's own,
        never a fixed one (noble's arm64 libs on resolute: Breaks)."""
        script = self._script(tmp_path)
        assert "noble" not in script
        assert "Suites: %s %s-updates %s-security" in script
        assert "VERSION_CODENAME" in script

    def test_debian_takes_the_arch_from_its_own_mirror(self, tmp_path) -> None:
        """ports.ubuntu.com is Ubuntu's; only Ubuntu gets the extra list."""
        script = self._script(tmp_path)
        assert 'if [ "$DISTRO" = ubuntu ]; then' in script
        assert script.index('"$DISTRO" = ubuntu') < script.index("ports.ubuntu")

    def test_debian_cross_builds_e2fsprogs_into_the_sysroot(
        self, tmp_path
    ) -> None:
        script = self._script(tmp_path)
        apt = script[script.index("elif command -v apt-get") :]
        assert "DESTDIR=/sysroot-aarch64" in apt
        assert 'CROSS_CC_FLAGS="-L/sysroot-aarch64/usr/lib"' in apt
        assert (
            'CROSS_PKG_CONFIG_LIBDIR="/sysroot-aarch64/usr/lib/pkgconfig:'
            in apt
        )

    def test_rhel_sysroot_links_stay_in_the_sysroot(self, tmp_path) -> None:
        """EL10's libkeyutils.so is an absolute link, which resolves to
        the container's host-arch library unless re-pointed."""
        script = self._script(tmp_path)
        dnf = script[: script.index("elif command -v apt-get")]
        loop = dnf.index("for l in /sysroot-aarch64/usr/lib64/lib*.so")
        assert loop < dnf.index("Cross-building e2fsprogs")
        assert 'ln -sf "/sysroot-aarch64$t" "$l"' in dnf
        # Not again on a kept sysroot, whose links already point there.
        assert dnf.index("/sysroot-aarch64/*) ;;") < dnf.index(
            'ln -sf "/sysroot'
        )

    def test_rhel_sysroot_has_kerberos(self, tmp_path) -> None:
        """rocky10 configures --enable-gss=yes, which needs the target
        arch's Kerberos."""
        script = self._script(tmp_path)
        dnf = script[: script.index("elif command -v apt-get")]
        assert "--installroot=/sysroot-aarch64" in dnf
        assert "krb5-devel" in dnf
        # svcgssd builds only with OpenSSL's SSK support.
        assert "openssl-devel" in dnf
        assert 'CROSS_CONFIGURE="--with-krb5=/sysroot-aarch64/usr"' in dnf
        apt = script[script.index("elif command -v apt-get") :]
        assert 'CROSS_CONFIGURE=""' in apt
        assert "CROSS_LIBDIR=/usr/lib64 " in dnf
        assert "make -C lustre/utils clean" in script
        assert "CROSS_LIBDIR=/usr/lib " in apt
        assert (
            " --libdir=$CROSS_LIBDIR"
            in script[script.index("bash autogen.sh") :]
        )
        assert " $CROSS_CONFIGURE" in script[script.index("bash autogen.sh") :]

    def test_suse_builds_an_aarch64_sysroot_with_zypper(self, tmp_path) -> None:
        script = self._script(tmp_path)
        z = script[
            script.index("elif command -v zypper") : script.index(
                "elif command -v apt-get"
            )
        ]
        assert "arch = aarch64" in z
        assert "ports/aarch64/distribution/leap/$VER/repo/oss/" in z
        assert "--root /sysroot-aarch64" in z
        # Leap's cross gcc7 has no target libgcc or crt files.
        assert "G=/usr/lib64/gcc/aarch64-suse-linux/7" in z
        assert 'CROSS_CONFIGURE="--with-krb5=/sysroot-aarch64/usr"' in z
        assert "Cross-building e2fsprogs" in z

    def test_a_targets_mpicc_is_dropped_when_crossing(self, tmp_path) -> None:
        """opensuse156 names its mpicc, which is the host's."""
        from tests.test_zfs_wiring import _capture_container_build

        with patch("platform.machine", return_value="x86_64"):
            cmd = _capture_container_build(
                tmp_path,
                arch="aarch64",
                extra_configure=[
                    "--enable-mpitests=/usr/lib64/mpi/gcc/openmpi4/bin/mpicc",
                    "--enable-gss=yes",
                ],
            )
        assert "--enable-mpitests" not in cmd[-1]
        assert "--enable-gss=yes" in cmd[-1]

    def test_mpi_tests_are_off(self, tmp_path) -> None:
        """The container's mpicc builds for the host."""
        script = self._script(tmp_path)
        assert "--disable-mpitests" in script
        assert "--enable-mpitests" not in script


class TestCrossHostTools:
    """A kernel tree built on another arch has host programs (fixdep,
    modpost...) that cannot run here: a cross build rebuilds them in an
    overlay of the tree, cached per kernel and host."""

    def test_cross_build_overlays_the_kernel_and_rebuilds_first(
        self, tmp_path
    ) -> None:
        from tests.test_zfs_wiring import _capture_container_build

        with patch("platform.machine", return_value="x86_64"):
            cmd = _capture_container_build(tmp_path, arch="aarch64")
        mounts = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-v"]
        assert any(m.endswith(":/kernel:O") for m in mounts)
        assert any(m.endswith("/cross-host-tools:/hosttools") for m in mounts)
        script = cmd[-1]
        step = script.index("bash /ltvm-common/cross-host-tools.sh /kernel")
        assert step < script.index("./configure")
        assert "arm64 aarch64-linux-gnu-" in script[step : step + 300]
        # The sysroot is kept too, and filled once under a lock.
        assert any(
            m.endswith(":/sysroot-aarch64") and "/cross-sysroot/" in m
            for m in mounts
        )
        assert "flock 9" in script
        assert "/sysroot-aarch64/.ltvm-ready" in script

    def test_native_build_keeps_the_kernel_read_only(self, tmp_path) -> None:
        from tests.test_zfs_wiring import _capture_container_build

        with patch("platform.machine", return_value="x86_64"):
            cmd = _capture_container_build(tmp_path, arch="x86_64")
        mounts = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-v"]
        assert any(m.endswith(":/kernel:ro") for m in mounts)
        assert not any("/hosttools" in m for m in mounts)
        assert not any(":/sysroot-" in m for m in mounts)
        assert "cross-host-tools.sh" not in cmd[-1]

    def test_the_cache_is_keyed_by_the_kernels_hash_and_host(
        self, tmp_path, monkeypatch
    ) -> None:
        from ltvm_pkg.lustre_build import cross_host_tools_dir

        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        kdir = tmp_path / "5.14-rhel9.7-x"
        (kdir / "build-tree").mkdir(parents=True)
        (kdir / "meta.json").write_text('{"input_hash": "abc123"}')
        d = cross_host_tools_dir(
            kdir / "build-tree", "rocky9", "aarch64", "x86_64"
        )
        assert d.name == "rocky9-aarch64-5.14-rhel9.7-x-abc123-x86_64"
        assert d.parent.is_dir()


def _elf(path, machine: int) -> None:
    import struct

    path.write_bytes(b"\x7fELF" + bytes(14) + struct.pack("<H", machine))


def test_foreign_elf_finds_and_strips_only_the_other_arch(tmp_path) -> None:
    import os
    import subprocess
    import sys

    from ltvm_pkg.target_config import TARGETS_DIR

    host, other = {
        "x86_64": (62, 183),
        "aarch64": (183, 62),
        "arm64": (183, 62),
    }[os.uname().machine]
    tool = TARGETS_DIR / "common" / "foreign-elf.py"
    (tmp_path / "scripts").mkdir()
    _elf(tmp_path / "scripts" / "fixdep", other)
    _elf(tmp_path / "scripts" / "mine", host)
    (tmp_path / "scripts" / "text.c").write_text("int x;")

    def run(*args: str) -> int:
        return subprocess.run(
            [sys.executable, str(tool), *args], capture_output=True
        ).returncode

    assert run("check", str(tmp_path / "scripts" / "fixdep")) == 0
    assert run("check", str(tmp_path / "scripts" / "mine")) == 3
    assert run("check", str(tmp_path / "scripts" / "text.c")) == 3
    assert run("strip", str(tmp_path / "scripts")) == 0
    assert sorted(p.name for p in (tmp_path / "scripts").iterdir()) == [
        "mine",
        "text.c",
    ]


def test_a_rebuilt_container_gets_a_new_sysroot(tmp_path, monkeypatch) -> None:
    from ltvm_pkg import lustre_build as lb

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    with patch(
        "ltvm_pkg.release_package.container_image_id",
        return_value="sha256:" + "a" * 64,
    ):
        first = lb.cross_sysroot_dir("ltvm-build-rocky9-aarch64", "x86_64")
    (first / "kept").write_text("x")
    with patch(
        "ltvm_pkg.release_package.container_image_id",
        return_value="sha256:" + "b" * 64,
    ):
        second = lb.cross_sysroot_dir("ltvm-build-rocky9-aarch64", "x86_64")
    assert first.name == "ltvm-build-rocky9-aarch64-aaaaaaaaaaaa-x86_64"
    assert second.is_dir() and not first.exists()


def test_a_new_sysroot_leaves_other_containers_alone(
    tmp_path, monkeypatch
) -> None:
    """One container's tag can be the start of another's."""
    from ltvm_pkg import lustre_build as lb

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    with patch(
        "ltvm_pkg.release_package.container_image_id",
        return_value="sha256:" + "a" * 64,
    ):
        mofed = lb.cross_sysroot_dir(
            "ltvm-build-rocky9-aarch64-mofed-24", "x86_64"
        )
    with patch(
        "ltvm_pkg.release_package.container_image_id",
        return_value="sha256:" + "b" * 64,
    ):
        lb.cross_sysroot_dir("ltvm-build-rocky9-aarch64", "x86_64")
    assert mofed.is_dir()


@pytest.mark.skipif(
    sys.platform == "darwin",
    reason="runs the container's script, whose sed -i needs GNU sed",
)
class TestDebianSysrootFill:
    """The apt branch run for real, with the package tools and the
    e2fsprogs build stubbed out."""

    def _run(self, tmp_path, interrupt: bool = False) -> int:
        """Returns how many e2fsprogs builds have run in this sysroot."""
        import subprocess

        from tests.test_zfs_wiring import _capture_container_build

        with patch("platform.machine", return_value="x86_64"):
            cmd = _capture_container_build(tmp_path / "build", arch="aarch64")
        script = cmd[-1]
        apt = script[script.index("elif command -v apt-get") :]
        apt = apt[: apt.index("cross-host-tools.sh")].rsplit("\n", 1)[0]
        etc = tmp_path / "etc"
        (etc / "apt" / "sources.list.d").mkdir(parents=True, exist_ok=True)
        (etc / "os-release").write_text("ID=debian\nVERSION_CODENAME=trixie\n")
        sysroot = tmp_path / "sysroot"
        apt = apt.replace("/sysroot-aarch64", str(sysroot))
        apt = apt.replace("/etc/", f"{etc}/")
        # The first thing done to the finished .pc files is the sed.
        sed = "sed() { kill -9 $$; }" if interrupt else ""
        stubs = f"""\
set -e
apt-get() {{ :; }}
dpkg() {{ :; }}
flock() {{ echo "$@" >> {tmp_path}/locks; }}
{sed}
bash() {{
  echo built >> {tmp_path}/builds
  mkdir -p {sysroot}/usr/lib/pkgconfig
  echo prefix=/usr > {sysroot}/usr/lib/pkgconfig/ext2fs.pc
  ln -sf /lib/libext2fs.so.2 {sysroot}/usr/lib/libext2fs.so
}}
if false; then :
"""
        r = subprocess.run(["bash", "-c", stubs + apt])
        assert (r.returncode == 0) is not interrupt
        return len((tmp_path / "builds").read_text().split())

    def _assert_corrected(self, tmp_path) -> None:
        import os

        lib = tmp_path / "sysroot" / "usr" / "lib"
        assert (
            lib / "pkgconfig" / "ext2fs.pc"
        ).read_text().strip() == f"prefix={tmp_path}/sysroot/usr"
        assert (
            os.readlink(lib / "libext2fs.so")
            == f"{tmp_path}/sysroot/lib/libext2fs.so.2"
        )

    def test_an_interrupted_fill_is_done_again(self, tmp_path) -> None:
        self._run(tmp_path, interrupt=True)
        assert self._run(tmp_path) == 2
        self._assert_corrected(tmp_path)

    def test_a_finished_sysroot_is_kept(self, tmp_path) -> None:
        assert self._run(tmp_path) == 1
        assert self._run(tmp_path) == 1
        self._assert_corrected(tmp_path)

    def test_one_build_fills_it_at_a_time(self, tmp_path) -> None:
        self._run(tmp_path)
        assert (tmp_path / "locks").read_text().split() == ["9"]


def test_an_interrupted_rpm_sysroot_is_not_marked_ready(tmp_path) -> None:
    """A fill cut short in the e2fsprogs install leaves its ext2fs.pc,
    which must not stand for the libraries installed after it."""
    import subprocess

    from tests.test_zfs_wiring import _capture_container_build

    with patch("platform.machine", return_value="x86_64"):
        cmd = _capture_container_build(tmp_path / "build", arch="aarch64")
    script = cmd[-1]
    dnf = script[script.index("if command -v dnf") :]
    dnf = dnf[: dnf.index("elif command -v zypper")] + "fi"
    sysroot = tmp_path / "sysroot"
    dnf = dnf.replace("/sysroot-aarch64", str(sysroot))
    lib = sysroot / "usr" / "lib"

    def run(after_pc: str) -> int:
        stubs = f"""\
set -e
dnf() {{ :; }}
rpm() {{ echo 9; }}
flock() {{ :; }}
bash() {{
  mkdir -p {lib}/pkgconfig
  touch {lib}/pkgconfig/ext2fs.pc
  {after_pc}
  touch {lib}/libext2fs.so
}}
"""
        return subprocess.run(["bash", "-c", stubs + dnf]).returncode

    ready = sysroot / ".ltvm-ready"
    assert run("kill -9 $$; exit") != 0
    assert (lib / "pkgconfig" / "ext2fs.pc").exists() and not ready.exists()
    assert run("") == 0
    assert (lib / "libext2fs.so").exists() and ready.exists()
    # and a finished one is not built again
    (lib / "libext2fs.so").unlink()
    assert run("") == 0
    assert not (lib / "libext2fs.so").exists()
