"""The staging stamp must vouch only for what the build compiled.

These run the real container build with a stand-in podman, then ask
deploy's own freshness check about the result.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from ltvm_pkg import lustre_build as lb
from ltvm_pkg.cli.deploy import staging_is_fresh

KVER = "5.14.0-fake"


class _Tree:
    """A git Lustre tree, and a kernel to build it against."""

    def __init__(self, root: Path) -> None:
        self.path = root / "lustre"
        (self.path / "lustre" / "kernel_patches").mkdir(parents=True)
        (self.path / "lnet").mkdir()
        self.source = self.path / "lnet" / "lnet.c"
        self.source.write_text("int v = 1;\n")
        (self.path / "lnet" / "lnet.h").write_text("")
        (self.path / "configure.ac").write_text("")
        (self.path / ".gitignore").write_text("*.o\nMakefile\n")
        for args in (["init", "-q"], ["add", "."]):
            subprocess.run(["git", "-C", str(self.path), *args], check=True)
        for name in ("configure", "config.status"):
            (self.path / name).write_text("")

        self.kernel = root / "kernel"
        self.build_tree = self.kernel / "build-tree"
        release = self.build_tree / "include" / "config" / "kernel.release"
        release.parent.mkdir(parents=True)
        release.write_text(KVER)
        (self.build_tree / "Module.symvers").write_text("")
        (self.build_tree / ".config").write_text(
            "CONFIG_INFINIBAND=m\nCONFIG_INFINIBAND_ADDR_TRANS=y\n"
        )
        self.staging = lb.staging_path(self.path, "rocky9", kernel="5.14-fake")

    def compile(self) -> None:
        """What make writes in the tree on every build: ignored files,
        and config.h, which this tree's .gitignore does not cover."""
        (self.path / "lnet" / "Makefile").write_text("")
        (self.path / "config.h").write_text("")

    def install(self) -> None:
        ko = self.staging / "lib/modules" / KVER / "extra" / "lnet.ko"
        ko.parent.mkdir(parents=True, exist_ok=True)
        ko.write_text("")
        (self.staging / "sbin").mkdir(exist_ok=True)
        (self.staging / "sbin" / "mount.lustre").write_text("")

    def build(self, podman: Callable[[list[str]], int] | None = None) -> None:
        def run(cmd: list[str], **kw: object) -> SimpleNamespace:
            if podman is not None:
                return SimpleNamespace(returncode=podman(cmd))
            self.compile()
            self.install()
            return SimpleNamespace(returncode=0)

        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("LTVM_CONFIGURE_CACHE", "0")
            mp.setattr(lb, "run_podman_with_cleanup", run)
            mp.setattr(lb, "_show_configure_log", lambda *a: False)
            mp.setattr(
                lb,
                "_resolve_staging",
                lambda *a: ("5.14-fake", self.staging),
            )
            lb._build_in_container(
                self.path,
                self.build_tree,
                "ltvm-build-rocky9",
                KVER,
                True,
                None,
                1,
                False,
                target="rocky9",
                kernel="5.14-fake",
            )

    def fresh(self) -> bool:
        return staging_is_fresh(
            self.staging,
            self.path,
            tc=SimpleNamespace(
                arch="x86_64", kernel_output_dir=lambda kernel: self.kernel
            ),
            target="rocky9",
            kernel="5.14-fake",
            want_zfs=False,
            zfs_version=None,
            quiet=True,
        )


@pytest.fixture
def tree(tmp_path: Path) -> _Tree:
    return _Tree(tmp_path)


def _save(path: Path, text: str) -> None:
    path.write_text(text)
    # The kernel stamps files from a clock that lags time.time().
    now = time.time()
    os.utime(path, (now, now))
    time.sleep(0.05)


class TestSourceSavedDuringBuild:
    def test_edit_after_compile_is_built_by_the_next_deploy(
        self, tree: _Tree
    ) -> None:
        def podman(cmd: list[str]) -> int:
            tree.compile()
            _save(tree.source, "int v = 2;\n")
            tree.install()
            return 0

        tree.build(podman)
        assert not tree.fresh()
        # and that build, with nothing edited under it, settles it
        tree.build()
        assert tree.fresh()

    @pytest.mark.parametrize("name", ["lnet.c", "lnet.h"])
    @pytest.mark.parametrize("rc", [0, 2])
    def test_an_object_compiled_under_the_edit_is_made_again(
        self, tree: _Tree, name: str, rc: int
    ) -> None:
        """The compiler read the file, the file was saved, and only then
        was the object written: make must not find the object newer,
        whether or not that build went on to pass."""
        saved = tree.path / "lnet" / name
        before = tree.path / "lnet" / "before.o"
        obj = tree.path / "lnet" / "lnet.o"
        before.write_text("")
        os.utime(before, (1000, 1000))
        saved_at = 0

        def podman(cmd: list[str]) -> int:
            nonlocal saved_at
            tree.compile()
            _save(saved, "int v = 2;\n")
            saved_at = saved.stat().st_mtime_ns
            obj.write_text("")
            tree.install()
            return rc

        with (
            contextlib.nullcontext() if rc == 0 else pytest.raises(RuntimeError)
        ):
            tree.build(podman)
        assert obj.stat().st_mtime_ns < saved_at
        # what the object was built from is not newer than it either
        makefile = tree.path / "lnet" / "Makefile"
        assert makefile.stat().st_mtime_ns <= obj.stat().st_mtime_ns
        # the user's file and an object of an earlier build keep theirs
        assert saved.stat().st_mtime_ns == saved_at
        assert before.stat().st_mtime == 1000

    def test_files_the_build_generates_do_not_look_edited(
        self, tree: _Tree
    ) -> None:
        for _ in range(2):
            tree.build()
            assert tree.fresh()


class TestInstallCutShort:
    def test_partial_install_is_not_fresh(self, tree: _Tree) -> None:
        tree.build()
        assert tree.fresh()

        def podman(cmd: list[str]) -> int:
            """Run the script's install step with a make that fails after
            its first module."""
            script = cmd[-1]
            step = script[script.index("rm -rf /staging/") :]
            ko = Path(f"/staging/lib/modules/{KVER}/extra/libcfs.ko")
            step = f"make() {{ mkdir -p {ko.parent}; touch {ko}; return 1; }}\n{step}"
            return subprocess.run(
                [
                    "bash",
                    "-ec",
                    step.replace("/staging/", f"{tree.staging}/"),
                ]
            ).returncode

        with pytest.raises(RuntimeError, match="Container build failed"):
            tree.build(podman)
        assert [p.name for p in tree.staging.rglob("*.ko")] == ["libcfs.ko"]
        assert not tree.fresh()

    def test_failed_compile_leaves_the_last_install_good(
        self, tree: _Tree
    ) -> None:
        tree.build()
        with pytest.raises(RuntimeError, match="Container build failed"):
            tree.build(lambda cmd: 2)
        assert tree.fresh()


class TestBuildInterrupted:
    def test_make_can_report_the_targets_it_deletes(self, tree: _Tree) -> None:
        """make's stderr filter outlives the SIGINT that make gets, or
        make dies of SIGPIPE before it deletes what it was writing."""
        scripts = []

        def podman(cmd: list[str]) -> int:
            scripts.append(cmd[-1])
            tree.install()
            return 0

        tree.build(podman)
        filters = re.findall(r"^make .*( 2> >\(.*\))$", scripts[0], re.M)
        assert len(filters) == 2
        for stderr_filter in filters:
            p = subprocess.Popen(
                [
                    "bash",
                    "-c",
                    "trap : INT; { echo up >&2; sleep 30; echo kept >&2; }"
                    + stderr_filter,
                ],
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            time.sleep(0.5)
            os.killpg(p.pid, signal.SIGINT)
            _, err = p.communicate(timeout=20)
            assert err == b"up\nkept\n"
