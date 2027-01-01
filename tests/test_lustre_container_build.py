"""What _build_in_container does around the container's run: the
configure line, when it reconfigures, its retry, what it hands back to
the user behind sudo, and the stamps it leaves.

podman is a stand-in that configures the tree and installs a staging.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from ltvm_pkg import dkms_build, staging_sources
from ltvm_pkg import lustre_build as lb
from ltvm_pkg.cross_compile import cross_info
from tests.test_zfs_wiring import _capture_container_build, _configure_line

KVER = "5.14.0-fake"
SUFFIX = "rocky9-x86_64"


@pytest.fixture(autouse=True)
def _x86_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.machine", lambda: "x86_64")


class _Build:
    """A Lustre tree, a kernel, and a podman that builds one in place."""

    def __init__(self, root: Path) -> None:
        self.tree = root / "lustre"
        (self.tree / "lustre" / "kernel_patches").mkdir(parents=True)
        (self.tree / "lnet").mkdir()
        (self.tree / "configure.ac").write_text("")
        self.kernel = root / "kernel" / "build-tree"
        release = self.kernel / "include" / "config" / "kernel.release"
        release.parent.mkdir(parents=True)
        release.write_text(KVER)
        (self.kernel / "Module.symvers").write_text("")
        (self.kernel / ".config").write_text(
            "CONFIG_INFINIBAND=m\nCONFIG_INFINIBAND_ADDR_TRANS=y\n"
        )
        self.staging = self.tree / ".ltvm-staging" / "rocky9" / "x86_64" / "k"
        self.scripts: list[str] = []

    def stamp(self, what: str) -> Path:
        return self.tree / f".ltvm-{what}-{SUFFIX}"

    def install(self, script: str) -> None:
        for name in ("configure", "config.status"):
            (self.tree / name).touch()
        claim = re.search(r"printf '%s\\n' '(.*)' > \.ltvm-last-build", script)
        assert claim
        (self.tree / lb.CLAIM_STAMP).write_text(claim[1] + "\n")
        (self.tree / "lnet" / "lnet.ko").write_text("")
        if f"{lb.INSTALL_MOUNT} all" not in script:
            return
        ko = self.staging / "lib/modules" / KVER / "extra" / "lnet.ko"
        ko.parent.mkdir(parents=True, exist_ok=True)
        ko.write_text("")
        (self.staging / "sbin").mkdir(exist_ok=True)
        (self.staging / "sbin" / "mount.lustre").write_text("")
        (self.staging / lb.INSTALLED_MARKER).write_text("")

    def run(
        self,
        podman: Callable[[], int] = lambda: 0,
        extra_configure: list[str] | None = None,
        **kwargs: Any,
    ) -> lb.BuildResult:
        def fake(cmd: list[str], **kw: object) -> SimpleNamespace:
            self.scripts.append(cmd[-1])
            self.install(cmd[-1])
            return SimpleNamespace(returncode=podman())

        with (
            patch.object(lb, "run_podman_with_cleanup", side_effect=fake),
            patch.object(
                lb, "_resolve_staging", return_value=("k", self.staging)
            ),
        ):
            return lb._build_in_container(
                self.tree,
                self.kernel,
                "ltvm-build-rocky9",
                KVER,
                True,
                extra_configure,
                2,
                False,
                target="rocky9",
                **kwargs,
            )


@pytest.fixture
def build(tmp_path: Path) -> _Build:
    return _Build(tmp_path)


_NATIVE_MPI = (
    '"--enable-mpitests=$(command -v mpicc ||'
    ' ls /usr/lib64/openmpi/bin/mpicc 2>/dev/null || echo no)"'
)


class TestConfigureLineIsPinned:
    """configure_stamp_hash hashes this line into a stamp in every Lustre
    tree and staging.  A change to it for an unchanged build costs each of
    them a reconfigure and a full rebuild, and nothing else says so: update
    these only when that is meant."""

    @pytest.mark.parametrize(
        ("kwargs", "line"),
        [
            ({}, f"--enable-server {_NATIVE_MPI}"),
            ({"enable_server": False}, f"--disable-server {_NATIVE_MPI}"),
            (
                {
                    "zfs_src": Path("/x/zfs/2.4.0/src"),
                    "lnd_dirs": {"kfi": Path("/x/k"), "efa": Path("/x/e")},
                    "extra_configure": ["CFLAGS=-O2 -g", "--with-o2ib=no"],
                },
                "--enable-server --with-zfs=/zfs --with-kfi=/kfi"
                f" --enable-efa=/efa {_NATIVE_MPI} 'CFLAGS=-O2 -g'"
                " --with-o2ib=no",
            ),
        ],
        ids=["server", "client", "everything"],
    )
    def test_native(
        self, tmp_path: Path, kwargs: dict[str, Any], line: str
    ) -> None:
        cmd = _capture_container_build(tmp_path, **kwargs)
        assert _configure_line(cmd[-1]) == (
            f"./configure --with-linux=/kernel --with-o2ib=yes {line}"
        )

    def test_cross(self, tmp_path: Path) -> None:
        cmd = _capture_container_build(tmp_path, arch="aarch64")
        assert _configure_line(cmd[-1]) == (
            "./configure --with-linux=/kernel --with-o2ib=yes"
            " --host=aarch64-linux-gnu"
            ' "CC=aarch64-linux-gnu-gcc $CROSS_CC_FLAGS"'
            " ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu-"
            ' "PKG_CONFIG_LIBDIR=$CROSS_PKG_CONFIG_LIBDIR"'
            ' "PKG_CONFIG_SYSROOT_DIR=$CROSS_PKG_CONFIG_SYSROOT_DIR"'
            " --enable-server --disable-mpitests"
            " --libdir=$CROSS_LIBDIR $CROSS_CONFIGURE"
        )


class TestBuildScript:
    """_build_script for every shape of build, without running one."""

    def _script(self, **kwargs: Any) -> str:
        args: dict[str, Any] = {
            "cfg": "./configure --with-linux=/kernel",
            "cache_key": None,
            "claim": "rocky9 x86_64 base it's",
            "force": False,
            "need_reconf": False,
            "stale_configure": False,
            "cross": None,
            "compiled_token": None,
            "kver": KVER,
            "kfabric": False,
            "update": False,
        }
        return lb._build_script(**{**args, **kwargs})

    @pytest.mark.parametrize("cross", [False, True])
    @pytest.mark.parametrize("token", [None, "c0ffee"])
    @pytest.mark.parametrize("reconf", [False, True])
    def test_is_valid_shell(
        self, cross: bool, token: str | None, reconf: bool
    ) -> None:
        plan = lb._CrossBuild(
            cross_info("aarch64", "x86_64"),
            "x86_64",
            Path("/x/cross-host-tools/k-1"),
            Path("/x/sysroot"),
        )
        script = self._script(
            cross=plan if cross else None,
            compiled_token=token,
            force=reconf,
            need_reconf=reconf,
            stale_configure=reconf,
            cache_key="k" if reconf else None,
            kfabric=True,
            update=not reconf,
        )
        done = subprocess.run(
            ["bash", "-n"], input=script, capture_output=True, text=True
        )
        assert (done.returncode, done.stderr) == (0, "")

    def test_claims_the_tree_between_the_cleanup_and_configure(self) -> None:
        """The stamp vouches for a tree that is clean, and must be there
        when the build after it fails."""
        script = self._script(force=True, need_reconf=True)
        order = [
            script.index(step)
            for step in (
                "trap ",
                "make distclean",
                "rm -rf conftest",
                "printf '%s\\n' 'rocky9 x86_64 base it'\"'\"'s' >",
                "FORCE_RECONF=1",
                "make -j",
                f"{lb.INSTALL_MOUNT} all",
            )
        ]
        assert order == sorted(order)

    def test_compile_only_touches_no_staging(self) -> None:
        script = self._script(compiled_token="c0ffee", kfabric=True)
        assert "/staging" not in script
        assert script.endswith(f"echo c0ffee > {lb.COMPILED_MARKER}")


class TestReconfigureForFlags:
    def test_same_flags_do_not(self, build: _Build) -> None:
        build.run(extra_configure=["--enable-gss"])
        build.run(extra_configure=["--enable-gss"])
        assert "FORCE_RECONF=1" in build.scripts[0]
        assert "FORCE_RECONF=0" in build.scripts[1]
        assert "conftest" not in build.scripts[1]

    def test_other_flags_do(
        self, build: _Build, capsys: pytest.CaptureFixture[str]
    ) -> None:
        build.run()
        build.run(extra_configure=["--enable-gss"])
        assert "Configure flags changed" in capsys.readouterr().out
        assert "FORCE_RECONF=1" in build.scripts[1]
        # what a reconfigure clears, but no distclean: same target
        assert "rm -rf conftest" in build.scripts[1]
        assert "distclean" not in build.scripts[1]

    def test_no_stamp_does(
        self, build: _Build, capsys: pytest.CaptureFixture[str]
    ) -> None:
        build.run()
        build.stamp("configure").unlink()
        build.run()
        assert "No configure-flags stamp" in capsys.readouterr().out
        assert "FORCE_RECONF=1" in build.scripts[1]
        assert build.stamp("configure").is_file()

    def test_failed_reconfigure_leaves_no_stamp(self, build: _Build) -> None:
        """Else going back to the old flags would match the stamp while
        config.status has the failed build's."""
        build.run()
        with pytest.raises(RuntimeError, match="Container build failed"):
            build.run(lambda: 2, extra_configure=["--enable-gss"])
        assert not build.stamp("configure").exists()
        build.run()
        assert "FORCE_RECONF=1" in build.scripts[2]


class TestClockSkew:
    def _skew(self, build: _Build, times: int) -> Callable[[], int]:
        def podman() -> int:
            if len(build.scripts) > times:
                return 0
            log = build.tree / "config.log"
            log.write_text(
                "newly created file is older than distributed files!\n"
                "configure: exit 1\n"
            )
            # The kernel stamps files from a clock that lags time.time().
            later = time.time() + 5
            os.utime(log, (later, later))
            return 1

        return podman

    def test_retried_once(
        self, build: _Build, capsys: pytest.CaptureFixture[str]
    ) -> None:
        build.run(self._skew(build, 1))
        assert build.scripts[0] == build.scripts[1]
        assert len(build.scripts) == 2
        assert "hit clock skew" in capsys.readouterr().out

    def test_not_twice(self, build: _Build) -> None:
        with pytest.raises(RuntimeError, match=r"failed \(rc=1\)"):
            build.run(self._skew(build, 2))
        assert len(build.scripts) == 2


class TestSudo:
    """What a build under sudo makes in the user's tree is the user's."""

    def _run(
        self,
        build: _Build,
        monkeypatch: pytest.MonkeyPatch,
        user: str = "pat",
        uid: int = 0,
        **kwargs: Any,
    ) -> list[tuple[Any, ...]]:
        done: list[tuple[Any, ...]] = []
        real_run, real_stat = subprocess.run, Path.stat

        def getpwnam(name: str) -> SimpleNamespace:
            if name != "pat":
                raise KeyError(name)
            return SimpleNamespace(pw_uid=4242, pw_gid=4343)

        def run(argv: list[str], **kw: Any) -> Any:
            if argv[0] != "chown":
                return real_run(argv, **kw)
            done.append(tuple(argv))
            return SimpleNamespace(returncode=0)

        def root_owned(self: Path, **kw: Any) -> os.stat_result:
            st = real_stat(self, **kw)
            if ".ltvm-staging" in self.parts and stat.S_ISDIR(st.st_mode):
                return os.stat_result([*st[:4], 0, *st[5:10]])
            return st

        monkeypatch.setenv("SUDO_USER", user)
        monkeypatch.setattr("os.getuid", lambda: uid)
        monkeypatch.setattr("pwd.getpwnam", getpwnam)
        monkeypatch.setattr("os.chown", lambda *a: done.append(a))
        monkeypatch.setattr(lb.subprocess, "run", run)
        monkeypatch.setattr(Path, "stat", root_owned)

        def podman() -> int:
            done.append(("podman",))
            return 0

        build.run(podman, **kwargs)
        return done

    def test_staging_dirs_before_and_the_tree_after(
        self, build: _Build, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dirs = [build.staging, *list(build.staging.parents)[:3]]
        assert dirs[-1] == build.tree / ".ltvm-staging"
        assert self._run(build, monkeypatch) == [
            *((d, 4242, 4343) for d in dirs),
            ("podman",),
            ("chown", "-R", "4242:4343", str(build.tree)),
        ]

    def test_compile_only_has_no_staging_to_give(
        self, build: _Build, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._run(build, monkeypatch, compile_only=True) == [
            ("podman",),
            ("chown", "-R", "4242:4343", str(build.tree)),
        ]

    @pytest.mark.parametrize(
        ("user", "uid"), [("nobodyhere", 0), ("pat", 1000)]
    )
    def test_unknown_user_or_no_sudo_builds_anyway(
        self,
        build: _Build,
        monkeypatch: pytest.MonkeyPatch,
        user: str,
        uid: int,
    ) -> None:
        assert self._run(build, monkeypatch, user, uid) == [("podman",)]


class TestKernelRebuiltDuringBuild:
    def _rebuild(self, build: _Build) -> Callable[[], int]:
        def podman() -> int:
            (build.kernel / ".config").write_text("CONFIG_NEW=y\n")
            return 0

        return podman

    def test_compile_only_unstamps_the_tree(self, build: _Build) -> None:
        build.run(compile_only=True)
        assert build.stamp("kconfig").is_file()
        with pytest.raises(RuntimeError, match="rebuilt during this build"):
            build.run(self._rebuild(build), compile_only=True)
        assert not build.stamp("kconfig").exists()
        assert not build.stamp("symvers").exists()
        assert not build.staging.exists()

    def test_the_staging_loses_what_vouches_for_it(self, build: _Build) -> None:
        build.run()
        meta = build.staging / ".ltvm-staging-meta.json"
        assert meta.is_file()
        with pytest.raises(RuntimeError, match="rebuilt during this build"):
            build.run(self._rebuild(build))
        assert not meta.exists()
        assert not (build.staging / ".ltvm-staging-stamp").exists()
        assert not (build.staging / "lib" / "modules").exists()
        assert (build.staging / "sbin" / "mount.lustre").exists()


def test_a_kernel_without_a_config_leaves_no_stamp_of_one(
    build: _Build,
) -> None:
    build.run()
    (build.kernel / ".config").unlink()
    build.run()
    assert not build.stamp("kconfig").exists()
    assert build.stamp("symvers").is_file()


def test_dkms_builds_over_the_install_and_is_recorded(build: _Build) -> None:
    with patch.object(
        dkms_build, "build", return_value={"packages": ["lustre-all"]}
    ) as dkms:
        build.run(dkms=True, zfs_src=Path("/x/zfs/2.4.0/src"))
    assert dkms.call_args.args == (build.tree, build.kernel, build.staging)
    assert dkms.call_args.kwargs == {
        "container_tag": "ltvm-build-rocky9",
        "kver": KVER,
        "enable_server": True,
        "zfs_src": Path("/x/zfs/2.4.0/src"),
        "jobs": 2,
        "version": None,
    }
    meta = json.loads((build.staging / ".ltvm-staging-meta.json").read_text())
    assert meta["dkms"] == {"packages": ["lustre-all"]}
    assert meta["zfs_dir"] == "/x/zfs/2.4.0"


def test_sources_that_cannot_be_recorded_only_warn(
    build: _Build, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch.object(
        staging_sources, "write_manifest", side_effect=OSError("disk full")
    ):
        assert build.run()["ko_count"] == 1
    assert "could not record staged sources: disk full" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize("compile_only", [False, True])
def test_the_version_is_reported_before_and_after(
    build: _Build, capsys: pytest.CaptureFixture[str], compile_only: bool
) -> None:
    (build.tree / "LUSTRE-VERSION-FILE").write_text("LUSTRE_VERSION = 2.17.1\n")
    (build.tree / "config.h").write_text('#define VERSION "2.17.1"\n')
    with patch.object(lb, "stale_tags_warning", return_value="STALE TAGS"):
        build.run(compile_only=compile_only)
    before, after = capsys.readouterr().out.split("--- Building in container")
    assert "Lustre version: 2.17.1 (from LUSTRE-VERSION-FILE)" in before
    assert "STALE TAGS" in before
    assert "  Lustre version: 2.17.1\n" in after


class TestRebuild:
    """A build over this build's own last install."""

    @pytest.fixture(autouse=True)
    def _in_git(self, build: _Build, monkeypatch: pytest.MonkeyPatch) -> None:
        (build.tree / "lnet" / "lnet.c").write_text("")
        (build.tree / "lnet" / "lnet.h").write_text("")
        for args in (["init", "-q"], ["add", "."]):
            subprocess.run(["git", "-C", str(build.tree), *args], check=True)
        # the stand-in's tree has no version to bring along
        monkeypatch.setattr(lb, "refresh_configured_version", lambda *a: False)

    @staticmethod
    def _edit(path: Path) -> None:
        later = time.time() + 5
        os.utime(path, (later, later))

    def _slots(self, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
        small: list[bool] = []
        real = lb.build_budget.slot

        def slot(*args: Any, **kwargs: Any) -> Any:
            small.append(kwargs["small"])
            return real(*args, **kwargs)

        monkeypatch.setattr(lb.build_budget, "slot", slot)
        return small

    def test_copies_only_modules_if_it_can(
        self, build: _Build, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        small = self._slots(monkeypatch)
        build.run()
        build.run()
        changed = f"{lb.INSTALL_MOUNT} changed"
        assert [changed in s for s in build.scripts] == [False, True]
        assert small == [False, True]

    def test_not_over_another_build(self, build: _Build) -> None:
        build.run()
        for field, value in (
            ("configure_sha256", "other"),
            ("kernel_version", "other"),
            ("kernel_vmlinux_id", "other"),
            ("module_symvers_sha256", "other"),
            ("kernel_config_sha256", "other"),
            ("dkms", {"packages": []}),
        ):
            path = build.staging / ".ltvm-staging-meta.json"
            good = path.read_text()
            path.write_text(json.dumps({**json.loads(good), field: value}))
            build.run()
            assert f"{lb.INSTALL_MOUNT} changed" not in build.scripts[-1]

    @pytest.mark.parametrize(
        "name",
        [
            lb.INSTALLED_MARKER,
            ".ltvm-staging-stamp",
            ".ltvm-staging-meta.json",
        ],
    )
    def test_not_over_an_install_cut_short(
        self, build: _Build, name: str
    ) -> None:
        build.run()
        (build.staging / name).unlink()
        build.run()
        assert f"{lb.INSTALL_MOUNT} changed" not in build.scripts[-1]

    def test_off_by_environment(
        self, build: _Build, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LTVM_INSTALL_CHANGED", "0")
        build.run()
        build.run()
        assert f"{lb.INSTALL_MOUNT} changed" not in build.scripts[-1]

    def test_dkms_installs_everything(self, build: _Build) -> None:
        build.run()
        with patch.object(dkms_build, "build", return_value={"packages": []}):
            build.run(dkms=True)
        assert f"{lb.INSTALL_MOUNT} changed" not in build.scripts[-1]

    def test_a_source_saved_during_the_build_ends_it(
        self, build: _Build
    ) -> None:
        """Its output is dated back, out of the shortcut's sight."""

        def podman() -> int:
            self._edit(build.tree / "lnet" / "lnet.c")
            return 0

        build.run(podman)
        assert not (build.staging / lb.INSTALLED_MARKER).exists()

    @pytest.mark.parametrize(
        ("name", "small"),
        [
            ("lnet/lnet.c", True),
            ("lnet/lnet.h", False),
            ("configure.ac", False),
        ],
    )
    def test_small_when_few_files_compile(
        self,
        build: _Build,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        small: bool,
    ) -> None:
        slots = self._slots(monkeypatch)
        build.run()
        self._edit(build.tree / name)
        build.run()
        assert slots[-1] is small

    def test_many_sources_are_not_small(self, build: _Build) -> None:
        build.run()
        n = lb.build_budget.MIN_JOBS
        files = [build.tree / "lnet" / f"f{i}.c" for i in range(n + 1)]
        for path in files:
            path.write_text("")
        subprocess.run(["git", "-C", str(build.tree), "add", "."], check=True)
        for path in files[:n]:
            self._edit(path)
        os.utime(files[n], (1, 1))
        assert lb._little_to_compile(build.tree, build.staging)
        self._edit(files[n])
        assert not lb._little_to_compile(build.tree, build.staging)

    def test_brings_the_uncompiled_files_along(
        self, build: _Build, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The container left them, so the staging would be behind."""
        script = build.tree / "lustre" / "tests" / "sanity.sh"
        script.parent.mkdir()
        script.write_text("old")
        staged = build.staging / "usr/lib64/lustre/tests/sanity.sh"
        staged.parent.mkdir(parents=True)
        staged.write_text("old")
        subprocess.run(["git", "-C", str(build.tree), "add", "."], check=True)
        build.run()
        script.write_text("new")
        build.run()
        assert staged.read_text() == "new"
        assert "lustre/tests/sanity.sh" in capsys.readouterr().out

    def test_says_when_it_cannot(self, build: _Build) -> None:
        build.run()
        with (
            patch.object(
                staging_sources, "refresh", side_effect=OSError("read-only")
            ),
            pytest.raises(RuntimeError, match="up to date.*read-only"),
        ):
            build.run()
