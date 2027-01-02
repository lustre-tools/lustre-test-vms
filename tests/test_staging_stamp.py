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
from ltvm_pkg.lustre_deploy import staging_is_fresh

pytestmark = pytest.mark.usefixtures("no_container_image")

KVER = "5.14.0-fake"
# conftest.py replaces the module's own.
_remove_orphan_build = lb._remove_orphan_build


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
        (self.path / ".gitignore").write_text(
            "*.o\n*.cmd\n*.lo\n*.so\nMakefile\n"
        )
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
        (self.staging / lb.INSTALLED_MARKER).write_text("")

    def build(
        self,
        podman: Callable[[list[str]], int] | None = None,
        jobs: int = 1,
    ) -> None:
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
                jobs,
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
            step = script[script.index(f"/bin/bash {lb.INSTALL_MOUNT} all") :]
            step = step.replace(lb.INSTALL_MOUNT, str(lb.INSTALL_SCRIPT))
            ko = tree.staging / f"lib/modules/{KVER}/extra/libcfs.ko"
            make = tree.path.parent / "bin" / "make"
            make.parent.mkdir()
            make.write_text(
                f"#!/bin/sh\nmkdir -p {ko.parent}; touch {ko}; exit 1\n"
            )
            make.chmod(0o755)
            return subprocess.run(
                ["bash", "-ec", step],
                cwd=tree.path,
                env={
                    **os.environ,
                    "JOBS": "1",
                    "STAGING": str(tree.staging),
                    "PATH": f"{make.parent}:{os.environ['PATH']}",
                },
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
        filters = re.findall(
            r"^(?:make|/bin/bash /ltvm-install.sh all) .*( 2> >\(.*\))$",
            scripts[0],
            re.M,
        )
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

    def _run_script_head(self, tree: _Tree, cmd: list[str], status: int) -> int:
        """The build script up to its EXIT trap, then exit *status*."""
        head = cmd[-1].splitlines()[:3]
        assert head[1] == "cd /lustre"
        head[1] = f"cd {tree.path}"
        script = "\n".join([*head, f"exit {status}"])
        return subprocess.run(["bash", "-c", script]).returncode

    def test_next_build_deletes_what_a_killed_one_compiled(
        self, tree: _Tree
    ) -> None:
        old = tree.path / "lnet" / "old.o"
        cut = [
            tree.path / "lnet" / n for n in ("lnet.o", ".lnet.o.cmd", "x.lo")
        ]
        nested = tree.path / "other" / "theirs.o"
        subprocess.run(["git", "init", "-q", str(nested.parent)], check=True)
        old.write_text("")
        os.utime(old, (1, 1))

        def killed(cmd: list[str]) -> int:
            for path in (*cut, nested):
                path.write_text("$(wildcard ")
            tree.compile()
            tree.install()
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            tree.build(killed)

        left: list[bool] = []

        def podman(cmd: list[str]) -> int:
            left.extend(p.exists() for p in cut)
            assert old.exists() and nested.exists()
            assert (tree.path / "lnet" / "Makefile").exists()
            assert list(tree.staging.rglob("*.ko"))
            return 0

        with contextlib.suppress(RuntimeError):
            tree.build(podman)
        assert left == [False] * 3

    @pytest.mark.parametrize("status", [0, 2])
    def test_build_that_ended_keeps_its_objects(
        self, tree: _Tree, status: int
    ) -> None:
        """The build's shell clears the marker, whether or not make passed."""
        obj = tree.path / "lnet" / "lnet.o"

        def podman(cmd: list[str]) -> int:
            obj.write_text("")
            tree.install()
            return self._run_script_head(tree, cmd, status)

        with contextlib.suppress(RuntimeError):
            tree.build(podman)
        assert obj.exists()
        with contextlib.suppress(RuntimeError):
            tree.build()
        assert obj.exists()

    def test_out_of_memory_retry_starts_on_a_repaired_tree(
        self, tree: _Tree
    ) -> None:
        cut = tree.path / "lnet" / ".lnet.o.cmd"
        seen: list[bool] = []

        def podman(cmd: list[str]) -> int:
            seen.append(cut.exists())
            tree.install()
            if len(seen) == 1:
                cut.write_text("$(wildcard ")
                return 137
            return self._run_script_head(tree, cmd, 0)

        tree.build(podman, jobs=4)
        assert seen == [False, False]

    def test_out_of_memory_retry_is_marked_too(self, tree: _Tree) -> None:
        """One compiler was killed, so the first shell ended by itself;
        the retry is then killed outright."""
        cut = tree.path / "lnet" / ".lnet.o.cmd"
        runs = []

        def podman(cmd: list[str]) -> int:
            runs.append(cmd)
            if len(runs) == 1:
                return self._run_script_head(tree, cmd, 137)
            cut.write_text("$(wildcard ")
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            tree.build(podman, jobs=4)
        assert len(runs) == 2
        tree.build()
        assert not cut.exists()

    def test_repair_deletes_only_what_git_ignores(self, tree: _Tree) -> None:
        tracked = tree.path / "lnet" / "tracked.so"
        tracked.write_text("1")
        subprocess.run(
            ["git", "-C", str(tree.path), "add", "-f", str(tracked)], check=True
        )
        untracked = tree.path / "lnet" / "go.mod"

        def killed(cmd: list[str]) -> int:
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            tree.build(killed)
        tracked.write_text("2")
        untracked.write_text("module x")
        tree.build()
        assert tracked.exists()
        assert untracked.exists()

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can delete it")
    def test_undeletable_file_only_warns(
        self, tree: _Tree, capsys: pytest.CaptureFixture[str]
    ) -> None:
        locked = tree.path / "locked"
        locked.mkdir()
        cut = tree.path / "lnet" / "lnet.o"

        def killed(cmd: list[str]) -> int:
            (locked / "a.o").write_text("")
            cut.write_text("")
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            tree.build(killed)
        locked.chmod(0o555)
        try:
            tree.build()
        finally:
            locked.chmod(0o755)
        assert not cut.exists()
        assert "locked/a.o" in capsys.readouterr().out

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can write it")
    def test_marker_of_another_user_is_replaced(self, tree: _Tree) -> None:
        marker = tree.path / lb.UNFINISHED_MARKER
        marker.write_text("1\n")
        marker.chmod(0o444)
        tree.build()
        assert marker.read_text() != "1\n"

    def test_unwritable_marker_only_warns(
        self, tree: _Tree, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tree.path / lb.UNFINISHED_MARKER).mkdir()

        def podman(cmd: list[str]) -> int:
            tree.install()
            return self._run_script_head(tree, cmd, 0)

        tree.build(podman)
        assert lb.UNFINISHED_MARKER in capsys.readouterr().out


class TestOrphanContainer:
    """ltvm was killed and its container goes on building the tree."""

    @pytest.fixture
    def podman(
        self, tree: _Tree, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Path:
        """A podman with one container, "orphan", labelled for *tree*."""
        fake = tmp_path / "bin" / "podman"
        fake.parent.mkdir()
        fake.write_text(
            "#!/bin/bash\n"
            'echo "$*" >> "$FAKE_LOG"\n'
            'case "$*" in\n'
            f'ps*"label={lb.TREE_LABEL}={tree.path}") echo orphan ;;\n'
            'rm*) echo "is stuck" >&2; exit "${FAKE_RM_RC:-0}" ;;\n'
            "esac\n"
        )
        fake.chmod(0o755)
        log = tmp_path / "podman.log"
        monkeypatch.setenv("FAKE_LOG", str(log))
        monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
        monkeypatch.setattr(lb, "_remove_orphan_build", _remove_orphan_build)
        return log

    def test_removed_before_the_tree_is_touched(
        self, tree: _Tree, podman: Path
    ) -> None:
        obj = tree.path / "lnet" / "lnet.o"
        obj.write_text("")
        (tree.path / lb.UNFINISHED_MARKER).write_text("1\n")
        discard = lb._discard_unfinished

        def check_order(path: Path) -> None:
            assert "rm -f --time 0 orphan" in podman.read_text()
            discard(path)

        cmds = []

        def run(cmd: list[str]) -> int:
            cmds.append(cmd)
            tree.install()
            return 0

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(lb, "_discard_unfinished", check_order)
            tree.build(run)
        assert not obj.exists()
        label = cmds[0][cmds[0].index("--label") + 1]
        assert label == f"{lb.TREE_LABEL}={tree.path}"

    def test_build_refuses_when_it_cannot_be_removed(
        self, tree: _Tree, podman: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        obj = tree.path / "lnet" / "lnet.o"
        obj.write_text("")
        (tree.path / lb.UNFINISHED_MARKER).write_text("1\n")
        monkeypatch.setenv("FAKE_RM_RC", "1")
        with pytest.raises(RuntimeError, match="orphan.*is stuck"):
            tree.build()
        assert obj.exists()
