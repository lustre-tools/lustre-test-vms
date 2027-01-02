"""A deploy must not ship a staged copy of a script that was since edited.

Reported from a Patch Watcher run: `deploy-lustre --userspace-only` (and
a full deploy) said "Deployed" while the VM got the previous
sanity-quota.sh, because nothing but a rebuild ever rewrote staging.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ltvm_pkg import deploy_options, lustre_deploy
from ltvm_pkg import staging_sources as ss
from tests.test_deploy import (
    _deploy_args,
    _make_vm,
    _mark_staging_fresh,
    _stub_tc,
)

_TESTS = "usr/lib64/lustre/tests"


@pytest.fixture
def tmp_sockets(tmp_path: Path):
    with patch("ltvm_pkg.vm_state.SOCKETS", tmp_path):
        yield tmp_path


def _tree_and_staging(root: Path) -> tuple[Path, Path]:
    """A Lustre tree with a staging that `make install` just filled."""
    tree = root / "lustre-release"
    for d in ("lustre/tests/cfg", "lustre/utils", "lustre/doc", "lnet"):
        (tree / d).mkdir(parents=True)
    (tree / "configure.ac").write_text("")
    (tree / "lustre/tests/sanity-quota.sh").write_text("echo v1\n")
    (tree / "lustre/tests/cfg/local.sh").write_text("FSNAME=lustre\n")
    (tree / "lustre/doc/lfs.1").write_text(".TH LFS 1\n")
    (tree / "lustre/utils/lfs.c").write_text("int main(void){}\n")
    # A build product that happens to be ELF, like the real lfs.
    (tree / "lustre/utils/lfs").write_bytes(b"\x7fELF-built")

    from ltvm_pkg.lustre_build import staging_path

    staging = staging_path(tree, "rocky9", arch="x86_64", kernel="5.14-rhel9.7")
    (staging / _TESTS / "cfg").mkdir(parents=True)
    (staging / "usr/share/man/man1").mkdir(parents=True)
    (staging / "usr/bin").mkdir(parents=True)
    (staging / "lib/modules/5.14/extra").mkdir(parents=True)
    (staging / _TESTS / "sanity-quota.sh").write_text("echo v1\n")
    (staging / _TESTS / "sanity-quota.sh").chmod(0o755)
    (staging / _TESTS / "cfg/local.sh").write_text("FSNAME=lustre\n")
    (staging / "usr/share/man/man1/lfs.1").write_text(".TH LFS 1\n")
    (staging / "usr/bin/lfs").write_bytes(b"\x7fELF-built")
    (staging / "lib/modules/5.14/extra/lustre.ko").write_text("")
    (staging / ".ltvm-staging-stamp").write_text("5.14\n")
    return tree, staging


def _edit_keeping_old_mtime(path: Path, text: str) -> None:
    """An edit a `find -newer stamp` cannot see (cp -p, rsync -a, tar)."""
    st = path.stat()
    path.write_text(text)
    os.utime(path, (st.st_atime - 3600, st.st_mtime - 3600))


class TestManifest:
    def test_maps_verbatim_installs_to_their_sources(
        self, tmp_path: Path
    ) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        m = ss.build_manifest(staging, tree)
        assert m[f"{_TESTS}/sanity-quota.sh"] == "lustre/tests/sanity-quota.sh"
        assert m[f"{_TESTS}/cfg/local.sh"] == "lustre/tests/cfg/local.sh"
        assert m["usr/share/man/man1/lfs.1"] == "lustre/doc/lfs.1"

    def test_leaves_out_compiled_files_and_bookkeeping(
        self, tmp_path: Path
    ) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        m = ss.build_manifest(staging, tree)
        assert "usr/bin/lfs" not in m
        assert not any(k.startswith("lib/modules") for k in m)
        assert not any(k.startswith(".ltvm-") for k in m)

    def test_content_must_match(self, tmp_path: Path) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        (tree / "lustre/doc/lfs.1").write_text(".TH LFS 1 changed\n")
        assert "usr/share/man/man1/lfs.1" not in ss.build_manifest(
            staging, tree
        )

    def test_an_ambiguous_source_maps_nothing(self, tmp_path: Path) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        (tree / "lustre/utils/lfs.1").write_text(".TH LFS 1\n")
        (tree / "lustre/doc/x").mkdir()
        # Two identical candidates, neither sharing more of the path.
        assert "usr/share/man/man1/lfs.1" not in ss.build_manifest(
            staging, tree
        )

    def test_nearer_path_wins(self, tmp_path: Path) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        (tree / "lustre/tests/local.sh").write_text("FSNAME=lustre\n")
        m = ss.build_manifest(staging, tree)
        assert m[f"{_TESTS}/cfg/local.sh"] == "lustre/tests/cfg/local.sh"

    def test_round_trip(self, tmp_path: Path) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        n = ss.write_manifest(staging, tree)
        assert n == len(ss.read_manifest(staging) or {})
        assert (staging / ss.MANIFEST_NAME).name.startswith(".ltvm-")

    def test_build_lustre_writes_it(self) -> None:
        src = Path("ltvm_pkg/lustre_build.py").read_text()
        assert "write_manifest(host_staging, lustre_tree)" in src


class TestRefresh:
    def test_edited_script_is_copied_in(self, tmp_path: Path) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        ss.write_manifest(staging, tree)
        _edit_keeping_old_mtime(
            tree / "lustre/tests/sanity-quota.sh", "echo v2\n"
        )
        got = ss.refresh(staging, tree)
        assert got == ["lustre/tests/sanity-quota.sh"]
        staged = staging / _TESTS / "sanity-quota.sh"
        assert staged.read_text() == "echo v2\n"
        assert staged.stat().st_mode & 0o777 == 0o755

    def test_any_manifest_file_not_just_tests(self, tmp_path: Path) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        ss.write_manifest(staging, tree)
        (tree / "lustre/doc/lfs.1").write_text(".TH LFS 1 new\n")
        assert ss.refresh(staging, tree) == ["lustre/doc/lfs.1"]

    def test_nothing_to_do_when_in_step(self, tmp_path: Path) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        ss.write_manifest(staging, tree)
        assert ss.refresh(staging, tree) == []

    def test_same_size_same_mtime_edit_is_seen(self, tmp_path: Path) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        ss.write_manifest(staging, tree)
        src = tree / "lustre/tests/sanity-quota.sh"
        st = src.stat()
        src.write_text("echo v9\n")
        os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
        assert ss.refresh(staging, tree) == ["lustre/tests/sanity-quota.sh"]

    def test_tests_dir_checked_without_a_manifest(self, tmp_path: Path) -> None:
        """Staging built before the manifest existed."""
        tree, staging = _tree_and_staging(tmp_path)
        (tree / "lustre/tests/cfg/local.sh").write_text("FSNAME=other\n")
        (tree / "lustre/doc/lfs.1").write_text(".TH changed\n")
        assert ss.refresh(staging, tree) == ["lustre/tests/cfg/local.sh"]

    def test_a_vanished_source_is_left_alone(self, tmp_path: Path) -> None:
        """It may be a generated file `make clean` removed."""
        tree, staging = _tree_and_staging(tmp_path)
        ss.write_manifest(staging, tree)
        (tree / "lustre/doc/lfs.1").unlink()
        assert ss.refresh(staging, tree) == []
        assert (staging / "usr/share/man/man1/lfs.1").is_file()


class TestDeployRefreshes:
    """cmd_deploy puts the edited file in staging before streaming it."""

    def _run(
        self, tree: Path, staging: Path, *, userspace_only: bool
    ) -> tuple[int, dict]:
        from ltvm_pkg import cli as cli_mod

        vm = _make_vm(name="co1-refresh", ip="10.0.0.40")
        vm.os_id = "rocky9"
        vm.save()
        seen: dict = {}

        def fake_deploy_to_vm(vm_arg, staging_arg, **kwargs):
            p = Path(staging_arg) / _TESTS / "sanity-quota.sh"
            seen["script"] = p.read_text()
            return {}

        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch(
                "ltvm_pkg.lustre_deploy.deploy_to_vm",
                side_effect=fake_deploy_to_vm,
            ),
        ):
            rc = cli_mod.cmd_deploy(
                _deploy_args(
                    vm="co1-refresh",
                    lustre_tree=str(tree),
                    userspace_only=userspace_only,
                )
            )
        return rc, seen

    def test_userspace_only_ships_the_edit(
        self, tmp_sockets: Path, tmp_path: Path, capsys
    ) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        ss.write_manifest(staging, tree)
        _mark_staging_fresh(staging, tree, _stub_tc())
        (tree / "lustre/tests/sanity-quota.sh").write_text("echo v2\n")

        rc, seen = self._run(tree, staging, userspace_only=True)

        assert rc == 0
        assert seen["script"] == "echo v2\n"
        out = capsys.readouterr()
        assert "Refreshed 1 staged file(s)" in out.out
        # The script is handled; nothing else changed, so no warning.
        assert "does not rebuild" not in out.err

    def test_userspace_only_warns_about_compiled_sources(
        self, tmp_sockets: Path, tmp_path: Path, capsys
    ) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        ss.write_manifest(staging, tree)
        _mark_staging_fresh(staging, tree, _stub_tc())
        stamp = staging / ".ltvm-staging-stamp"
        old = time.time() - 60
        os.utime(stamp, (old, old))
        (tree / "lustre/utils/lfs.c").write_text("int main(void){return 1;}\n")

        rc, _seen = self._run(tree, staging, userspace_only=True)

        assert rc == 0
        err = capsys.readouterr().err
        assert "--userspace-only does not rebuild" in err
        assert "lustre/utils/lfs.c" in err

    def test_full_deploy_fast_path_ships_the_edit(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """An mtime-preserving edit leaves the fast path calling staging
        up to date; the content check still catches it."""
        tree, staging = _tree_and_staging(tmp_path)
        ss.write_manifest(staging, tree)
        _mark_staging_fresh(staging, tree, _stub_tc())
        _edit_keeping_old_mtime(
            tree / "lustre/tests/sanity-quota.sh", "echo v2\n"
        )

        rc, seen = self._run(tree, staging, userspace_only=False)

        assert rc == 0
        assert seen["script"] == "echo v2\n"

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores modes")
    def test_a_refresh_that_fails_fails_the_deploy(
        self, tmp_sockets: Path, tmp_path: Path, capsys
    ) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        ss.write_manifest(staging, tree)
        _mark_staging_fresh(staging, tree, _stub_tc())
        (tree / "lustre/tests/sanity-quota.sh").write_text("echo v2\n")
        tests_dir = staging / _TESTS
        tests_dir.chmod(0o555)
        try:
            rc, seen = self._run(tree, staging, userspace_only=True)
        finally:
            tests_dir.chmod(0o755)
        assert rc != 0
        assert "script" not in seen
        err = capsys.readouterr()
        text = err.out + err.err
        assert "is not writable by" in text
        assert "ltvm build lustre" in text


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="no git")


def _git_init(tree: Path) -> None:
    def git(*a: str) -> None:
        subprocess.run(
            ["git", "-C", str(tree), *a], check=True, capture_output=True
        )

    git("init", "-q")
    (tree / ".git/info/exclude").write_text("/.ltvm-*\n")
    (tree / ".gitignore").write_text("lustre/scripts/lnet\n")
    git("add", "-A")


class TestOnlySourcesAreMapped:
    def test_archives_and_libtool_output_are_left_out(
        self, tmp_path: Path
    ) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        (tree / "lustre/utils/.libs").mkdir()
        for name, data in (
            ("liblustreapi.a", b"!<arch>\nobj"),
            ("liblustreapi.la", b"# libtool\n"),
            ("lustre.pc", b"prefix=/usr\n"),
            ("oddly-named", b"!<arch>\nobj"),
        ):
            (tree / "lustre/utils" / name).write_bytes(data)
            (staging / "usr/bin" / name).write_bytes(data)
        (tree / "lustre/utils/.libs/lfs-helper").write_text("x\n")
        (staging / "usr/bin/lfs-helper").write_text("x\n")
        m = ss.build_manifest(staging, tree)
        for name in (
            "liblustreapi.a",
            "liblustreapi.la",
            "lustre.pc",
            "oddly-named",
            "lfs-helper",
        ):
            assert f"usr/bin/{name}" not in m

    @needs_git
    def test_git_tree_maps_only_non_ignored_files(self, tmp_path: Path) -> None:
        """Generated files are gitignored; a rebuild owns those."""
        tree, staging = _tree_and_staging(tmp_path)
        (tree / "lustre/scripts").mkdir()
        (tree / "lustre/scripts/lnet").write_text("#!/bin/sh\n# generated\n")
        (staging / "usr/sbin").mkdir(parents=True)
        (staging / "usr/sbin/lnet").write_text("#!/bin/sh\n# generated\n")
        _git_init(tree)
        m = ss.build_manifest(staging, tree)
        assert "usr/sbin/lnet" not in m
        assert m[f"{_TESTS}/sanity-quota.sh"] == "lustre/tests/sanity-quota.sh"


class TestRefreshTempFiles:
    def test_temp_files_are_never_inside_staging(self, tmp_path: Path) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        ss.write_manifest(staging, tree)
        (tree / "lustre/tests/sanity-quota.sh").write_text("echo v2\n")
        seen: list[Path] = []
        real = shutil.copyfile

        def spy(src, dst, *a, **k):
            seen.append(Path(dst))
            return real(src, dst, *a, **k)

        with patch.object(ss.shutil, "copyfile", side_effect=spy):
            assert ss.refresh(staging, tree)
        assert seen
        for p in seen:
            assert staging not in p.parents
            assert p.parent.parent == staging.parent
        assert not list(staging.parent.glob(".ltvm-refresh-*"))


class TestUserspaceOnlyWarning:
    @needs_git
    def test_counts_only_tracked_files(
        self, tmp_sockets: Path, tmp_path: Path, capsys
    ) -> None:
        tree, staging = _tree_and_staging(tmp_path)
        _git_init(tree)
        ss.write_manifest(staging, tree)
        _mark_staging_fresh(staging, tree, _stub_tc())
        old = time.time() - 120
        for p in tree.rglob("*"):
            os.utime(p, (old, old))
        stamp = staging / ".ltvm-staging-stamp"
        os.utime(stamp, (old + 60, old + 60))
        (tree / "scratch.log").write_text("junk\n")
        (tree / "lustre/utils/lfs.c").write_text("int main(void){return 2;}\n")

        rc, _seen = TestDeployRefreshes()._run(
            tree, staging, userspace_only=True
        )

        assert rc == 0
        err = capsys.readouterr().err
        assert "lustre/utils/lfs.c" in err
        assert "scratch.log" not in err
        assert "1 source file(s)" in err


_MAKEFILE_AM = """\
noinst_SCRIPTS = sanity.sh
nobase_noinst_SCRIPTS = cfg/local.sh
nobase_noinst_SCRIPTS += racer/*.sh
nobase_noinst_DATA = acl/*.test \\
\texcept/*.ex
nobase_noinst_DATA += *.d/*.ltsh
noinst_DATA += README-ltsh.md
noinst_DATA += odd/*.flat
"""


def _with_ltsh(root: Path) -> tuple[Path, Path]:
    """A tree whose Makefile.am installs sanity.d/*.ltsh by wildcard,
    with staging as `make install` left it."""
    tree, staging = _tree_and_staging(root)
    (tree / "lustre/tests/Makefile.am").write_text(_MAKEFILE_AM)
    (tree / "lustre/tests/sanity.d").mkdir()
    (tree / "lustre/tests/sanity.d/test_398w.ltsh").write_text("t() { :; }\n")
    (staging / _TESTS / "sanity.d").mkdir()
    staged = staging / _TESTS / "sanity.d/test_398w.ltsh"
    staged.write_text("t() { :; }\n")
    staged.chmod(0o644)
    ss.write_manifest(staging, tree)
    return tree, staging


def _git_mv(tree: Path, old: str, new: str) -> None:
    """A rename that keeps the mtime, as git mv does."""
    os.rename(tree / old, tree / new)


class TestWildcardInstalls:
    """Test files lustre/tests/Makefile.am installs by wildcard: a build
    expands the wildcard once, so a later rename or new file never
    reached the VM (seen 2026-12-15 with a renamed sanity.d .ltsh)."""

    def test_reads_the_wildcards_and_their_modes(self, tmp_path: Path) -> None:
        tree, _staging = _with_ltsh(tmp_path)
        assert ss.installed_globs(tree) == [
            ("racer/*.sh", 0o755),
            ("acl/*.test", 0o644),
            ("except/*.ex", 0o644),
            ("*.d/*.ltsh", 0o644),
        ]

    def test_a_renamed_ltsh_replaces_the_old_one(self, tmp_path: Path) -> None:
        tree, staging = _with_ltsh(tmp_path)
        _git_mv(
            tree,
            "lustre/tests/sanity.d/test_398w.ltsh",
            "lustre/tests/sanity.d/test_398za.ltsh",
        )
        assert ss.needs_refresh(staging, tree)
        got = ss.refresh(staging, tree)
        assert got == [
            "lustre/tests/sanity.d/test_398za.ltsh",
            f"{_TESTS}/sanity.d/test_398w.ltsh (removed)",
        ]
        d = staging / _TESTS / "sanity.d"
        assert sorted(p.name for p in d.iterdir()) == ["test_398za.ltsh"]
        assert (d / "test_398za.ltsh").stat().st_mode & 0o777 == 0o644
        assert not ss.needs_refresh(staging, tree)
        assert ss.refresh(staging, tree) == []

    def test_a_new_suite_directory_is_created(self, tmp_path: Path) -> None:
        tree, staging = _with_ltsh(tmp_path)
        (tree / "lustre/tests/racer").mkdir()
        (tree / "lustre/tests/racer/file_new.sh").write_text("echo\n")
        (tree / "lustre/tests/sanityn.d").mkdir()
        (tree / "lustre/tests/sanityn.d/test_201.ltsh").write_text("x\n")
        assert ss.refresh(staging, tree) == [
            "lustre/tests/racer/file_new.sh",
            "lustre/tests/sanityn.d/test_201.ltsh",
        ]
        racer = staging / _TESTS / "racer/file_new.sh"
        assert racer.stat().st_mode & 0o777 == 0o755

    def test_files_outside_the_wildcards_are_left_alone(
        self, tmp_path: Path
    ) -> None:
        tree, staging = _with_ltsh(tmp_path)
        (tree / "lustre/tests/sanity.d/notes.txt").write_text("x\n")
        (tree / "lustre/tests/sanity.d/.hidden.ltsh").write_text("x\n")
        (staging / _TESTS / "sanity.d/local.txt").write_text("x\n")
        assert ss.refresh(staging, tree) == []
        assert (staging / _TESTS / "sanity.d/local.txt").is_file()

    def test_no_makefile_no_change(self, tmp_path: Path) -> None:
        tree, staging = _with_ltsh(tmp_path)
        (tree / "lustre/tests/Makefile.am").unlink()
        (tree / "lustre/tests/sanity.d/test_398w.ltsh").unlink()
        assert ss.refresh(staging, tree) == []
        assert (staging / _TESTS / "sanity.d/test_398w.ltsh").is_file()

    @needs_git
    def test_only_files_git_knows_are_added(self, tmp_path: Path) -> None:
        tree, staging = _with_ltsh(tmp_path)
        _git_init(tree)
        with (tree / ".gitignore").open("a") as f:
            f.write("lustre/tests/sanity.d/test_2.ltsh\n")
        # One untracked file git does not ignore, one it does.
        (tree / "lustre/tests/sanity.d/test_1.ltsh").write_text("x\n")
        (tree / "lustre/tests/sanity.d/test_2.ltsh").write_text("x\n")
        got = ss.refresh(staging, tree)
        assert got == ["lustre/tests/sanity.d/test_1.ltsh"]

    def test_build_records_the_wildcards(self, tmp_path: Path) -> None:
        _tree, staging = _with_ltsh(tmp_path)
        assert ss.read_globs(staging) == [
            "racer/*.sh",
            "acl/*.test",
            "except/*.ex",
            "*.d/*.ltsh",
        ]

    def test_an_unsafe_wildcard_is_not_recorded(self, tmp_path: Path) -> None:
        tree, staging = _with_ltsh(tmp_path)
        with (tree / "lustre/tests/Makefile.am").open("a") as f:
            f.write("nobase_noinst_DATA += $(shell x)/*.x ../*.y a;b/*.z\n")
        ss.write_globs(staging, tree)
        assert "../*.y" not in ss.read_globs(staging)
        assert all(
            "$" not in g and ";" not in g for g in ss.read_globs(staging)
        )


class TestGuestTestFileCleanup:
    def _vm_root(self, root: Path, files: list[str]) -> None:
        for f in files:
            p = root / _TESTS / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x\n")

    def test_removes_what_staging_no_longer_holds(self, tmp_path: Path) -> None:
        from ltvm_pkg import deploy

        tree, staging = _with_ltsh(tmp_path)
        _git_mv(
            tree,
            "lustre/tests/sanity.d/test_398w.ltsh",
            "lustre/tests/sanity.d/test_398za.ltsh",
        )
        ss.refresh(staging, tree)
        root = tmp_path / "vm"
        self._vm_root(
            root,
            [
                "sanity.d/test_398w.ltsh",
                "sanity.d/test_398za.ltsh",
                "sanity.d/README",
                "sanity.sh",
                "except/old.ex",
            ],
        )
        script = deploy.unstaged_test_files_script(staging, root=str(root))
        r = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=True
        )
        left = sorted(
            str(p.relative_to(root / _TESTS))
            for p in root.rglob("*")
            if p.is_file()
        )
        assert left == [
            "sanity.d/README",
            "sanity.d/test_398za.ltsh",
            "sanity.sh",
        ]
        assert r.stdout.count("removed ") == 2

    def test_no_recorded_wildcards_no_script(self, tmp_path: Path) -> None:
        from ltvm_pkg import deploy

        _tree, staging = _tree_and_staging(tmp_path)
        assert deploy.unstaged_test_files_script(staging) == ""

    def test_deploy_runs_it_userspace_only_too(self, tmp_path: Path) -> None:
        from ltvm_pkg import deploy

        _tree, staging = _with_ltsh(tmp_path)
        vm = _make_vm()
        cmds: list[str] = []

        def fake_ssh(ip, cmd, timeout=60):
            cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            patch("ltvm_pkg.deploy._stream_tree"),
            patch("ltvm_pkg.deploy.run_ssh", side_effect=fake_ssh),
        ):
            deploy.deploy_to_vm(vm, staging, userspace_only=True)
        assert deploy.unstaged_test_files_script(staging) in cmds


class TestDeployShipsRenamedTestFiles:
    _run = TestDeployRefreshes._run

    def test_full_deploy_fast_path_ships_a_rename(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        tree, staging = _with_ltsh(tmp_path)
        _mark_staging_fresh(staging, tree, _stub_tc())
        _git_mv(
            tree,
            "lustre/tests/sanity.d/test_398w.ltsh",
            "lustre/tests/sanity.d/test_398za.ltsh",
        )
        rc, _seen = self._run(tree, staging, userspace_only=False)
        assert rc == 0
        d = staging / _TESTS / "sanity.d"
        assert sorted(p.name for p in d.iterdir()) == ["test_398za.ltsh"]


class TestFastPathRefreshes:
    """A full cluster deploy that skips the build refreshed nothing, so
    neither an edited script nor a renamed test file reached the nodes."""

    def _refresh(self, staging: Path, tree: Path) -> None:
        args = deploy_options.given(argparse.Namespace())
        build = SimpleNamespace(staging=staging, source=tree)
        lustre_deploy._refresh(args, build)

    def test_rename_and_edit_reach_staging(self, tmp_path: Path) -> None:
        tree, staging = _with_ltsh(tmp_path)
        _git_mv(
            tree,
            "lustre/tests/sanity.d/test_398w.ltsh",
            "lustre/tests/sanity.d/test_398za.ltsh",
        )
        _edit_keeping_old_mtime(
            tree / "lustre/tests/sanity-quota.sh", "echo v2\n"
        )
        self._refresh(staging, tree)
        d = staging / _TESTS / "sanity.d"
        assert sorted(p.name for p in d.iterdir()) == ["test_398za.ltsh"]
        assert (staging / _TESTS / "sanity-quota.sh").read_text() == "echo v2\n"

    def test_nothing_to_do_takes_no_exclusive_lock(
        self, tmp_path: Path
    ) -> None:
        tree, staging = _with_ltsh(tmp_path)
        with patch("ltvm_pkg.lustre_deploy.refresh_staged_sources") as refresh:
            self._refresh(staging, tree)
        refresh.assert_not_called()


class TestReusedAnswers:
    """Unchanged files are not read again; a changed one always is."""

    def _reads(self, monkeypatch) -> list[Path]:
        reads: list[Path] = []
        for name in ("_same_content", "_is_built"):
            real = getattr(ss, name)

            def counted(*paths: Path, real=real) -> bool:
                reads.extend(paths)
                return real(*paths)

            monkeypatch.setattr(ss, name, counted)
        return reads

    def test_only_a_changed_file_is_read_again(self, tmp_path, monkeypatch):
        tree, staging = _tree_and_staging(tmp_path)
        monkeypatch.setattr(ss, "_SETTLED_NS", 0)
        ss.refresh(staging, tree)
        monkeypatch.setattr(ss, "_answers", {})
        time.sleep(0.05)
        reads = self._reads(monkeypatch)
        assert ss.stale_sources(staging, tree) == []
        assert reads
        reads.clear()
        assert ss.stale_sources(staging, tree) == []
        assert reads == []

        src = tree / "lustre/tests/sanity-quota.sh"
        st = src.stat()
        text = src.read_text()
        src.write_text(text.swapcase())
        os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
        assert src.stat().st_size == st.st_size
        assert [s for s, _, _ in ss.stale_sources(staging, tree)] == [src]
        assert set(reads) == {src, staging / _TESTS / "sanity-quota.sh"}

    def test_a_recent_change_is_not_remembered(self, tmp_path, monkeypatch):
        tree, staging = _tree_and_staging(tmp_path)
        ss.refresh(staging, tree)
        reads = self._reads(monkeypatch)
        ss.stale_sources(staging, tree)
        first = list(reads)
        reads.clear()
        ss.stale_sources(staging, tree)
        assert first and reads == first
