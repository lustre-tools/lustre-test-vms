"""Whamcloud's e2fsprogs in the images: install-e2fsprogs-wc.sh installs
the packages Autotest uses where Whamcloud publishes them, and builds the
same tag from source elsewhere."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from ltvm_pkg.target_config import TARGETS_DIR, TargetConfig

COMMON = TARGETS_DIR / "common"
INSTALL = COMMON / "install-e2fsprogs-wc.sh"
BUILD = COMMON / "build-e2fsprogs.sh"
IMAGE_TARGETS = sorted(
    p.parent.name for p in TARGETS_DIR.glob("*/image.Dockerfile")
)


def _default_tag() -> str:
    m = re.search(r'^DEFAULT_E2FS_TAG="(v[^"]+)"$', BUILD.read_text(), re.M)
    assert m, "build-e2fsprogs.sh lost its DEFAULT_E2FS_TAG line"
    return m.group(1)


class TestTargets:
    @pytest.mark.parametrize("target", IMAGE_TARGETS)
    def test_packages_where_whamcloud_publishes_them(self, target: str) -> None:
        """EL and SUSE images install the packages; Debian and Ubuntu,
        for which Whamcloud publishes none, build the tag from source."""
        text = (TARGETS_DIR / target / "image.Dockerfile").read_text()
        # The install script reads the tag from build-e2fsprogs.sh.
        assert "COPY common/build-e2fsprogs.sh /tmp/" in text
        runs_install = "RUN bash /tmp/install-e2fsprogs-wc.sh" in text
        runs_build = re.search(
            r"^RUN bash /tmp/build-e2fsprogs\.sh", text, re.M
        )
        if TargetConfig(target).os_family in ("rhel", "suse"):
            assert runs_install and not runs_build
            # opensuse160 has an installer of its own (Whamcloud's
            # sles16 RPMs need rpm --excludepath on a merged /usr).
            assert (
                "COPY common/install-e2fsprogs-wc.sh /tmp/" in text
                or f"COPY {target}/install-e2fsprogs-wc.sh /tmp/" in text
            )
        else:
            assert runs_build and not runs_install


def _stub(bindir: Path, name: str, body: str) -> None:
    path = bindir / name
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)


def _run(
    tmp_path: Path,
    *,
    os_release: str,
    arch: str = "x86_64",
    manager: str | None = "dnf",
    rhel: str = "9",
    present: tuple[str, ...] = (),
    installed_ver: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run install-e2fsprogs-wc.sh against stubbed tools.

    PATH holds only the stubs and the few real tools the script uses,
    so the host's own dnf or zypper cannot be found.  *installed_ver*
    is what rpm reports afterwards (default: the pinned version).
    """
    tag = _default_tag()
    ver = installed_ver or tag[1:]
    work = tmp_path / "tmp"
    work.mkdir()
    shutil.copy(INSTALL, work)
    # A stand-in build script: the real tag, and a record of the call.
    (work / "build-e2fsprogs.sh").write_text(
        f'DEFAULT_E2FS_TAG="{tag}"\necho "built $*" >> "$LOG"\n'
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("bash", "sed", "dirname", "grep"):
        real = shutil.which(tool)
        assert real
        (bindir / tool).symlink_to(real)
    log = tmp_path / "log"
    _stub(bindir, "uname", f"echo {arch}\n")
    _stub(bindir, "mke2fs", f'echo "mke2fs {ver} (08-Dec-2026)"\n')
    _stub(
        bindir,
        "rpm",
        f"""case "$1 $2" in
"--eval %rhel") echo {rhel} ;;
"-q --quiet") case " {" ".join(present)} " in *" $3 "*) exit 0 ;; esac
	exit 1 ;;
"-q --qf") printf '%s' "{ver}.el{rhel}" ;;
esac
""",
    )
    if manager:
        _stub(bindir, manager, f'echo "{manager} $*" >> "{log}"\n')
    release = tmp_path / "os-release"
    release.write_text(os_release)
    env = {
        "PATH": str(bindir),
        "OS_RELEASE": str(release),
        "LOG": str(log),
        "HOME": os.environ.get("HOME", "/"),
    }
    r = subprocess.run(
        ["bash", str(work / INSTALL.name)],
        env=env,
        capture_output=True,
        text=True,
    )
    return r, log


EL9 = 'ID="rocky"\nVERSION_ID="9.7"\n'
LEAP156 = 'ID="opensuse-leap"\nVERSION_ID="15.6"\n'
DEBIAN13 = 'ID=debian\nVERSION_ID="13"\n'


class TestInstallScript:
    def test_parses(self) -> None:
        subprocess.run(["bash", "-n", str(INSTALL)], check=True)

    def test_tag_names_a_published_directory(self) -> None:
        """downloads.whamcloud.com spells 1.47.4-wc2 as 1.47.4.wc2."""
        assert re.fullmatch(r"v\d+\.\d+\.\d+-wc\d+", _default_tag())

    def test_el_installs_the_four_packages(self, tmp_path: Path) -> None:
        r, log = _run(tmp_path, os_release=EL9)
        assert r.returncode == 0, r.stderr
        ver = _default_tag()[1:]
        d = ver.replace("-wc", ".wc")
        (call,) = [ln for ln in log.read_text().splitlines() if "install" in ln]
        urls = call.split()[3:]
        base = f"https://downloads.whamcloud.com/public/e2fsprogs/{d}/el9"
        assert urls == [
            f"{base}/RPMS/x86_64/{p}-{ver}.el9.x86_64.rpm"
            for p in ("e2fsprogs", "e2fsprogs-libs", "libcom_err", "libss")
        ]

    def test_el_replaces_an_installed_devel_package(
        self, tmp_path: Path
    ) -> None:
        """The distro's libcom_err-devel requires its own libcom_err
        version, so it is replaced along with the library."""
        r, log = _run(
            tmp_path, os_release=EL9, rhel="8", present=("libcom_err-devel",)
        )
        assert r.returncode == 0, r.stderr
        text = log.read_text()
        assert "/el8/RPMS/x86_64/libcom_err-devel-" in text
        assert "e2fsprogs-devel" not in text

    def test_el_aarch64(self, tmp_path: Path) -> None:
        r, log = _run(tmp_path, os_release=EL9, arch="aarch64", rhel="10")
        assert r.returncode == 0, r.stderr
        assert "/el10/RPMS/aarch64/e2fsprogs-" in log.read_text()
        assert ".el10.aarch64.rpm" in log.read_text()

    def test_leap_takes_the_matching_sles_service_pack(
        self, tmp_path: Path
    ) -> None:
        r, log = _run(tmp_path, os_release=LEAP156, manager="zypper")
        assert r.returncode == 0, r.stderr
        text = log.read_text()
        assert "--allow-unsigned-rpm" in text
        assert "/sles15sp6/RPMS/x86_64/libext2fs2-" in text
        assert ".suse.x86_64.rpm" in text

    @pytest.mark.parametrize(
        ("os_release", "manager", "arch"),
        [
            (DEBIAN13, None, "x86_64"),
            (LEAP156, "zypper", "aarch64"),
        ],
    )
    def test_builds_from_source_where_there_are_no_packages(
        self, tmp_path: Path, os_release: str, manager: str | None, arch: str
    ) -> None:
        r, log = _run(
            tmp_path, os_release=os_release, manager=manager, arch=arch
        )
        assert r.returncode == 0, r.stderr
        assert log.read_text() == f"built {_default_tag()}\n"

    def test_a_wrong_version_fails_the_build(self, tmp_path: Path) -> None:
        r, _ = _run(tmp_path, os_release=EL9, installed_ver="1.46.5-8")
        assert r.returncode != 0
        assert "not " + _default_tag()[1:] in r.stderr
