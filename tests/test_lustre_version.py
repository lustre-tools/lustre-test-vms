"""The Lustre version is decided on the host, where git works.

The build container cannot run ``git describe`` in a worktree (the
gitdir it names is not mounted), so a worktree build used to carry
LUSTRE-VERSION-GEN's DEFAULT_VERSION and skip every version-gated test.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg.lustre_build import _stamp_suffix, build_lustre
from ltvm_pkg.lustre_version import (
    VERSION_FILE,
    LustreVersion,
    _thresholds_between,
    check_configured,
    pin_version,
    refresh_configured_version,
    stale_tags_warning,
    version_numbers,
    version_users,
    version_warning,
)

pytestmark = pytest.mark.usefixtures("no_container_image")

# The part of Lustre's LUSTRE-VERSION-GEN that picks the version,
# unchanged from 2.12 through master.
VERSION_GEN = """\
#!/bin/bash
DEFAULT_VERSION=2.17.58
LVF=LUSTRE-VERSION-FILE
LF='
'
if test -d ${GIT_DIR:-.git} -o -f .git &&
	VN=$(git describe --match "[0-9]*" --abbrev=7 HEAD 2>/dev/null) &&
	case "$VN" in
	*$LF*) (exit 1) ;;
	[0-9]*)
		git update-index -q --refresh
		test -z "$(git diff-index --name-only HEAD --)" ||
		VN="$VN-dirty" ;;
	esac
then
	VN=$(echo "$VN" | sed -e 's/-/_/g');
elif test -r $LVF
then
	VN=$(sed -e 's/^LUSTRE_VERSION = //' <$LVF)
else
	VN="$DEFAULT_VERSION"
fi
echo $VN
"""

needs_git = pytest.mark.skipif(
    shutil.which("git") is None, reason="needs git on PATH"
)


@pytest.fixture
def git_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(var, raising=False)


def git(*args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def gen(tree: Path) -> str:
    return subprocess.run(
        ["bash", str(tree / "LUSTRE-VERSION-GEN")],
        cwd=tree,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def make_repo(tmp_path: Path, *, tag: bool = True) -> Path:
    main = tmp_path / "main"
    git("init", "-q", str(main))
    (main / "LUSTRE-VERSION-GEN").write_text(VERSION_GEN)
    (main / ".gitignore").write_text("/LUSTRE-VERSION-FILE\n")
    git("-C", str(main), "add", ".")
    git("-C", str(main), "commit", "-q", "-m", "base")
    if tag:
        git("-C", str(main), "tag", "-a", "2.17.58", "-m", "2.17.58")
    for i in range(3):
        git("-C", str(main), "commit", "-q", "--allow-empty", "-m", f"c{i}")
    return main


def worktree(main: Path, tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    git("-C", str(main), "worktree", "add", "-q", str(wt))
    return wt


@needs_git
@pytest.mark.usefixtures("git_env")
class TestPinVersion:
    def test_worktree_gets_the_real_version(self, tmp_path: Path) -> None:
        wt = worktree(make_repo(tmp_path), tmp_path)
        head = git("-C", str(wt), "rev-parse", "--short=7", "HEAD")
        pin = pin_version(wt)
        assert pin.source == "git"
        assert pin.version == f"2.17.58_3_g{head}"
        assert gen(wt) == pin.version

    def test_container_without_the_gitdir_reads_the_pin(
        self, tmp_path: Path
    ) -> None:
        """The container's view: .git names a gitdir that is not there."""
        main = make_repo(tmp_path)
        wt = worktree(main, tmp_path)
        pin = pin_version(wt)
        (main / ".git").rename(tmp_path / "hidden-git")
        assert gen(wt) == pin.version
        assert gen(wt) != "2.17.58"

    def test_container_without_the_pin_falls_back_to_default(
        self, tmp_path: Path
    ) -> None:
        """The bug this module exists for."""
        main = make_repo(tmp_path)
        wt = worktree(main, tmp_path)
        (main / ".git").rename(tmp_path / "hidden-git")
        assert gen(wt) == "2.17.58"

    def test_dirty_tree(self, tmp_path: Path) -> None:
        wt = worktree(make_repo(tmp_path), tmp_path)
        (wt / "LUSTRE-VERSION-GEN").write_text(VERSION_GEN + "# edit\n")
        pin = pin_version(wt)
        assert pin.version is not None and pin.version.endswith("_dirty")
        assert gen(wt) == pin.version

    def test_untracked_files_are_not_dirty(self, tmp_path: Path) -> None:
        wt = worktree(make_repo(tmp_path), tmp_path)
        (wt / ".ltvm-build-lock").write_text("")
        pin = pin_version(wt)
        assert pin.version is not None
        assert not pin.version.endswith("_dirty")

    def test_no_tags_is_undetermined(self, tmp_path: Path) -> None:
        main = make_repo(tmp_path, tag=False)
        pin = pin_version(main)
        assert pin.source == "default"
        assert pin.version is None
        assert pin.default == "2.17.58"
        assert "git describe failed" in pin.reason
        assert not (main / VERSION_FILE).exists()

    def test_rewrites_a_stale_version_file(self, tmp_path: Path) -> None:
        main = make_repo(tmp_path)
        (main / VERSION_FILE).write_text("LUSTRE_VERSION = 2.17.58\n")
        pin = pin_version(main)
        assert (main / VERSION_FILE).read_text() == (
            f"LUSTRE_VERSION = {pin.version}\n"
        )


@needs_git
@pytest.mark.usefixtures("git_env")
class TestMissingTags:
    """A checkout without the newest tag describes itself from an older
    one: 2.17.61 where the tree is 2.17.90, so gated subtests skip."""

    def _bump(self, main: Path, default: str) -> None:
        gen = main / "LUSTRE-VERSION-GEN"
        gen.write_text(
            gen.read_text().replace("DEFAULT_VERSION=2.17.58", default)
        )
        git("-C", str(main), "commit", "-q", "-am", "New tag 2.17.90")

    def test_older_tag_than_the_tree_warns(self, tmp_path: Path) -> None:
        main = make_repo(tmp_path)
        self._bump(main, "DEFAULT_VERSION=2.17.90")
        pin = pin_version(main)
        warning = stale_tags_warning(main, pin)
        assert warning is not None
        assert "2.17.90 tag (v2_17_90)" in warning
        assert "reports 2.17.58" in warning
        assert f"git -C {main} fetch --tags" in warning
        assert version_warning(main) == warning

    def test_tag_present_is_quiet(self, tmp_path: Path) -> None:
        main = make_repo(tmp_path)
        self._bump(main, "DEFAULT_VERSION=2.17.90")
        git("-C", str(main), "tag", "-a", "2.17.90", "-m", "2.17.90")
        git("-C", str(main), "commit", "-q", "--allow-empty", "-m", "next")
        pin = pin_version(main)
        assert pin.version is not None and pin.version.startswith("2.17.90_")
        assert stale_tags_warning(main, pin) is None
        assert version_warning(main) is None

    def test_a_build_from_before_the_fetch_warns(self, tmp_path: Path) -> None:
        main = make_repo(tmp_path)
        self._bump(main, "DEFAULT_VERSION=2.17.90")
        old = pin_version(main).version
        (main / "config.h").write_text(f'#define VERSION "{old}"\n')
        git("-C", str(main), "tag", "-a", "2.17.90", "-m", "2.17.90")
        warning = version_warning(main)
        assert warning is not None
        assert f"staged build of {main} is {old}" in warning
        assert "now describes the tree as 2.17.90" in warning
        assert "see 2.17.58" in warning
        # A commit since the build, same release: nothing to say.
        (main / "config.h").write_text('#define VERSION "2.17.90"\n')
        git("-C", str(main), "commit", "-q", "--allow-empty", "-m", "next")
        assert version_warning(main) is None

    def test_current_tree_is_quiet(self, tmp_path: Path) -> None:
        main = make_repo(tmp_path)
        assert version_warning(main) is None

    def test_no_tags_warns_as_undetermined(self, tmp_path: Path) -> None:
        main = make_repo(tmp_path, tag=False)
        warning = version_warning(main)
        assert warning is not None and "cannot determine" in warning
        assert not (main / VERSION_FILE).exists()

    def test_version_file_is_not_judged(self, tmp_path: Path) -> None:
        pin = LustreVersion("2.15.8", "file", "2.17.90")
        assert stale_tags_warning(tmp_path, pin) is None


class TestNotGit:
    def test_release_tarball_uses_its_version_file(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "LUSTRE-VERSION-GEN").write_text(VERSION_GEN)
        (tmp_path / VERSION_FILE).write_text("LUSTRE_VERSION = 2.15.8\n")
        pin = pin_version(tmp_path)
        assert (pin.source, pin.version) == ("file", "2.15.8")

    def test_nothing_to_go_on_is_undetermined(self, tmp_path: Path) -> None:
        (tmp_path / "LUSTRE-VERSION-GEN").write_text(VERSION_GEN)
        pin = pin_version(tmp_path)
        assert pin.source == "default"
        assert "not a git checkout" in pin.reason


class TestCheckConfigured:
    def _configured(self, tree: Path, version: str) -> None:
        (tree / "config.h").write_text(f'#define VERSION "{version}"\n')

    def test_match(self, tmp_path: Path) -> None:
        self._configured(tmp_path, "2.17.58_3_gabc1234")
        pin = LustreVersion("2.17.58_3_gabc1234", "git", "2.17.58")
        assert check_configured(tmp_path, pin) == [
            "  Lustre version: 2.17.58_3_gabc1234"
        ]

    def test_dirty_alone_is_a_match(self, tmp_path: Path) -> None:
        self._configured(tmp_path, "2.17.58_3_gabc1234")
        pin = LustreVersion("2.17.58_3_gabc1234_dirty", "git", "2.17.58")
        assert "HEAD is" not in check_configured(tmp_path, pin)[0]

    def test_default_when_git_knew_better_warns(self, tmp_path: Path) -> None:
        self._configured(tmp_path, "2.17.58")
        pin = LustreVersion("2.17.58_3_gabc1234", "git", "2.17.58")
        assert "WARNING" in check_configured(tmp_path, pin)[0]

    def test_undetermined_warns(self, tmp_path: Path) -> None:
        self._configured(tmp_path, "2.17.58")
        pin = LustreVersion(None, "default", "2.17.58", "git describe failed")
        out = check_configured(tmp_path, pin)[0]
        assert "WARNING" in out and "2.17.58" in out

    def test_stale_configure_is_named(self, tmp_path: Path) -> None:
        self._configured(tmp_path, "2.17.58_1_g1111111")
        pin = LustreVersion("2.17.58_3_gabc1234", "git", "2.17.58")
        out = check_configured(tmp_path, pin)[0]
        assert "HEAD is 2.17.58_3_gabc1234" in out and "--force" in out

    def test_version_split_out_of_config_h(self, tmp_path: Path) -> None:
        """LU-21490 trees carry it in include/lustre_build_version.h."""
        (tmp_path / "config.h").write_text("#define LUSTRE_MAJOR 2\n")
        (tmp_path / "include").mkdir()
        (tmp_path / "include" / "lustre_build_version.h").write_text(
            '#define LUSTRE_VERSION_STRING "2.17.58_1_g1111111"\n'
            '#define PACKAGE_VERSION "2.17.58_1_g1111111"\n'
        )
        pin = LustreVersion("2.17.58_3_gabc1234", "git", "2.17.58")
        out = check_configured(tmp_path, pin)[0]
        assert "Lustre version: 2.17.58_1_g1111111" in out
        assert "HEAD is 2.17.58_3_gabc1234" in out


def _build(
    wt: Path, tmp_path: Path, *, force: bool = False, configured: bool = False
) -> list[str]:
    """Run build_lustre up to the container; return LVF text and script."""
    (wt / "lustre" / "kernel_patches").mkdir(parents=True, exist_ok=True)
    kernel = tmp_path / "kernel"
    (kernel / "include" / "config").mkdir(parents=True, exist_ok=True)
    (kernel / "include" / "config" / "kernel.release").write_text("5.14.0\n")
    (kernel / "Module.symvers").write_text("")
    seen: list[str] = []

    def fake_podman(cmd, *args, **kwargs):
        seen.extend([(wt / VERSION_FILE).read_text(), cmd[-1]])
        r = MagicMock()
        r.returncode = 1
        return r

    with (
        patch(
            "ltvm_pkg.lustre_build.run_podman_with_cleanup",
            side_effect=fake_podman,
        ),
        patch("ltvm_pkg.lustre_build._container_exists", return_value=True),
        patch("ltvm_pkg.target_config.TargetConfig") as mock_tc,
        pytest.raises(RuntimeError),
    ):
        mock_tc.return_value.resolve_kernel.return_value = "5.14-rhel9.7"
        if configured:
            # every check that decides on a reconfigure says no
            with (
                patch(
                    "ltvm_pkg.lustre_build._needs_reconfigure",
                    return_value=False,
                ),
                patch(
                    "ltvm_pkg.lustre_build._tree_claim_changed",
                    return_value=False,
                ),
                patch(
                    "ltvm_pkg.lustre_build.configure_stamp_hash",
                    return_value="flags",
                ),
            ):
                stamp = f".ltvm-configure-{_stamp_suffix('rocky9', 'x86_64')}"
                (wt / stamp).write_text("flags\n")
                build_lustre(wt, kernel, container_tag="ltvm-build-rocky9")
        else:
            build_lustre(
                wt, kernel, container_tag="ltvm-build-rocky9", force=force
            )
    return seen


@needs_git
@pytest.mark.usefixtures("git_env")
class TestBuild:
    def test_pins_the_version_before_the_container_runs(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        wt = worktree(make_repo(tmp_path), tmp_path)
        lvf, _ = _build(wt, tmp_path)
        head = git("-C", str(wt), "rev-parse", "--short=7", "HEAD")
        assert lvf == f"LUSTRE_VERSION = 2.17.58_3_g{head}\n"
        assert f"Lustre version: 2.17.58_3_g{head}" in capsys.readouterr().out

    def test_reconfigure_regenerates_a_stale_configure(
        self, tmp_path: Path
    ) -> None:
        """autoconf cannot see a version change; the cache must go."""
        wt = worktree(make_repo(tmp_path), tmp_path)
        (wt / "configure").write_text("PACKAGE_VERSION='2.17.58'\n")
        _, script = _build(wt, tmp_path, force=True)
        assert script.index("rm -rf autom4te.cache configure") < script.index(
            "bash autogen.sh"
        )

    def test_current_configure_is_kept(self, tmp_path: Path) -> None:
        wt = worktree(make_repo(tmp_path), tmp_path)
        pin = pin_version(wt)
        (wt / "configure").write_text(f"PACKAGE_VERSION='{pin.version}'\n")
        _, script = _build(wt, tmp_path, force=True)
        assert "autom4te.cache" not in script


def test_version_numbers() -> None:
    """As config/lustre-version.m4's sed expressions derive them."""
    assert version_numbers("2.17.58_116_g4a7bdda") == (2, 17, 58, 116)
    assert version_numbers("2.17.58_116_g4a7bdda_dirty") == (2, 17, 58, 116)
    assert version_numbers("2.17.0") == (2, 17, 0, 0)
    assert version_numbers("2.14.0_ddn232") == (2, 14, 0, 232)
    assert version_numbers("2.15.6.1") == (2, 15, 6, 1)
    assert version_numbers("unknown") is None


def _commit_all(tree: Path, msg: str) -> None:
    git("-C", str(tree), "add", "-A")
    git("-C", str(tree), "commit", "-q", "-m", msg)


def _source_tree(tmp_path: Path) -> Path:
    """A repo with sources that use the version in each way."""
    main = make_repo(tmp_path)
    files = {
        "ver.h": "#define LUSTRE_VERSION_CODE \\\n"
        "\tOBD_OCD_VERSION(LUSTRE_MAJOR, LUSTRE_MINOR, LUSTRE_PATCH, "
        "LUSTRE_FIX)\n",
        "libcfs.h": "#define LIBCFS_VERSION LUSTRE_VERSION_STRING\n",
        "lnet/libcfs/module.c": "MODULE_VERSION(LIBCFS_VERSION);\n",
        "lustre/llite/llite_lib.c": "\tdata->ocd_version = LUSTRE_VERSION_CODE;\n",
        "lustre/obdclass/obd_sysfs.c": 'return sprintf(buf, "%s\\n", LUSTRE_VERSION_STRING);\n',
        "lustre/utils/obd.c": 'printf("%s\\n", LUSTRE_VERSION_STRING);\n',
        "gated.c": "#if LUSTRE_VERSION_CODE < OBD_OCD_VERSION(2, 20, 53, 0)\n"
        "int old;\n#endif\n",
        "comment.c": "/* VERSION is not used here */\nint x;\n",
        "plain.c": "int y;\n",
        "inline.h": "static inline int v(void) { return LUSTRE_FIX; }\n",
    }
    for name, text in files.items():
        (main / name).parent.mkdir(parents=True, exist_ok=True)
        (main / name).write_text(text)
    _commit_all(main, "sources")
    return main


def _configure(tree: Path, version: str) -> None:
    """What configure leaves: config.h and config.status, aged."""
    fix = version_numbers(version)[3]  # type: ignore[index]
    (tree / "config.h").write_text(
        f"#define LUSTRE_FIX {fix}\n"
        "#define LUSTRE_MAJOR 2\n"
        f'#define LUSTRE_VERSION_STRING "{version}"\n'
        f'#define PACKAGE_STRING "Lustre {version}"\n'
        f'#define PACKAGE_VERSION "{version}"\n'
        f'#define VERSION "{version}"\n'
    )
    (tree / "config.status").write_text(
        f'S["PACKAGE_VERSION"]="{version}"\n'
        f'D["LUSTRE_FIX"]=" {fix}"\n'
        f'D["LUSTRE_VERSION_STRING"]=" \\"{version}\\""\n'
    )
    for p in tree.rglob("*"):
        if ".git" not in p.parts and p.is_file():
            os.utime(p, (1_000_000_000, 1_000_000_000))


@needs_git
@pytest.mark.usefixtures("git_env")
class TestRefreshConfiguredVersion:
    def test_users(self, tmp_path: Path) -> None:
        """Code that compiles the version in, directly or through a
        macro; not a conditional, a define, a comment or other code."""
        tree = _source_tree(tmp_path)
        assert version_users(tree) == [
            "inline.h",
            "lnet/libcfs/module.c",
            "lustre/llite/llite_lib.c",
            "lustre/obdclass/obd_sysfs.c",
            "lustre/utils/obd.c",
        ]

    def test_commit_part_rewritten_in_place(self, tmp_path: Path) -> None:
        tree = _source_tree(tmp_path)
        _configure(tree, "2.17.58_3_g1111111")
        pin = LustreVersion("2.17.58_4_gabc1234", "git", "2.17.58")
        assert refresh_configured_version(tree, pin) is False
        h = (tree / "config.h").read_text()
        assert '#define VERSION "2.17.58_4_gabc1234"' in h
        assert '#define PACKAGE_STRING "Lustre 2.17.58_4_gabc1234"' in h
        assert "#define LUSTRE_FIX 4\n" in h
        assert "1111111" not in h
        st = (tree / "config.status").read_text()
        assert 'D["LUSTRE_FIX"]=" 4"' in st and "1111111" not in st
        # make must not see a newer config.h: that rebuilds everything.
        # Of the users, only what shows the version at run time is
        # rebuilt; MODULE_VERSION and connect data stay stale.
        for name in (
            "config.h",
            "config.status",
            "plain.c",
            "gated.c",
            "lnet/libcfs/module.c",
            "lustre/llite/llite_lib.c",
            "inline.h",
        ):
            assert (tree / name).stat().st_mtime == 1_000_000_000, name
        for name in ("lustre/obdclass/obd_sysfs.c", "lustre/utils/obd.c"):
            assert (tree / name).stat().st_mtime > 1_000_000_000, name

    def test_dirty_alone_changes_nothing(self, tmp_path: Path) -> None:
        tree = _source_tree(tmp_path)
        _configure(tree, "2.17.58_3_g1111111")
        before = (tree / "config.h").read_text()
        pin = LustreVersion("2.17.58_3_g1111111_dirty", "git", "2.17.58")
        assert refresh_configured_version(tree, pin) is False
        assert (tree / "config.h").read_text() == before
        assert (tree / "lustre/utils/obd.c").stat().st_mtime == 1_000_000_000

    @pytest.mark.parametrize(
        "old,new",
        [
            ("2.17.58_3_g1111111", "2.17.59_1_gabc1234"),  # release bump
            ("2.17.58", "2.17.58_1_gabc1234"),  # off the tag: FIX 0 -> 1
        ],
    )
    def test_release_change_reconfigures(
        self, tmp_path: Path, old: str, new: str
    ) -> None:
        tree = _source_tree(tmp_path)
        _configure(tree, old)
        pin = LustreVersion(new, "git", "2.17.58")
        assert refresh_configured_version(tree, pin) is True
        assert old in (tree / "config.h").read_text()

    def test_fix_crossing_a_check_reconfigures(self, tmp_path: Path) -> None:
        tree = _source_tree(tmp_path)
        (tree / "check.c").write_text(
            "#if LUSTRE_VERSION_CODE >= OBD_OCD_VERSION(2, 17, 58, 4)\n#endif\n"
        )
        _commit_all(tree, "check")
        _configure(tree, "2.17.58_3_g1111111")
        pin = LustreVersion("2.17.58_5_gabc1234", "git", "2.17.58")
        assert refresh_configured_version(tree, pin) is True
        # one that the move does not cross is no reason
        pin = LustreVersion("2.17.58_8_gabc1234", "git", "2.17.58")
        _configure(tree, "2.17.58_5_g1111111")
        assert refresh_configured_version(tree, pin) is False

    def test_version_check_pattern_is_posix(self, tmp_path: Path) -> None:
        """git grep -E on macOS has no \\s: a check there was never found."""
        tree = _source_tree(tmp_path)
        (tree / "check.c").write_text(
            "#if X >= OBD_OCD_VERSION(2,\t17, 58,4)\n#endif\n"
        )
        _commit_all(tree, "check")
        hits = _thresholds_between(tree, (2, 17, 58, 0), 3, 5)
        assert len(hits) == 1
        with patch("ltvm_pkg.lustre_version._git") as git:
            git.return_value = MagicMock(stdout="")
            _thresholds_between(tree, (2, 17, 58, 0), 3, 5)
        assert not any("\\s" in str(a) for a in git.call_args.args)

    def test_not_from_git_is_left(self, tmp_path: Path) -> None:
        tree = _source_tree(tmp_path)
        _configure(tree, "2.17.58_3_g1111111")
        pin = LustreVersion("2.17.58_4_gabc1234", "file", "2.17.58")
        assert refresh_configured_version(tree, pin) is False
        assert "1111111" in (tree / "config.h").read_text()

    def test_version_header(self, tmp_path: Path) -> None:
        """LU-21490 keeps it in a header of its own: rewritten in place
        like config.h, and the same few sources rebuilt."""
        tree = _source_tree(tmp_path)
        (tree / "config.h").write_text("#define LUSTRE_MAJOR 2\n")
        hdr = tree / "include" / "lustre_build_version.h"
        hdr.parent.mkdir()
        hdr.write_text(
            '#define LUSTRE_VERSION_STRING "2.17.58_3_g1111111"\n'
            '#define PACKAGE_VERSION "2.17.58_3_g1111111"\n'
        )
        os.utime(hdr, (1_000_000_000, 1_000_000_000))
        os.utime(tree / "lustre/utils/obd.c", (1_000_000_000, 1_000_000_000))
        pin = LustreVersion("2.17.58_4_gabc1234", "git", "2.17.58")
        assert refresh_configured_version(tree, pin) is False
        assert "2.17.58_4_gabc1234" in hdr.read_text()
        assert hdr.stat().st_mtime == 1_000_000_000
        assert (tree / "lustre/utils/obd.c").stat().st_mtime > 1_000_000_000

    def test_incremental_build_takes_the_new_commit(
        self, tmp_path: Path
    ) -> None:
        """A build that skips configure still gets HEAD's version."""
        tree = _source_tree(tmp_path)
        _configure(tree, "2.17.58_1_g1111111")
        _, script = _build(tree, tmp_path, configured=True)
        head = git("-C", str(tree), "rev-parse", "--short=7", "HEAD")
        assert (
            f'#define VERSION "2.17.58_4_g{head}"'
            in (tree / "config.h").read_text()
        )
        assert "FORCE_RECONF=0" in script

    def test_incremental_build_reconfigures_on_a_release_change(
        self, tmp_path: Path
    ) -> None:
        tree = _source_tree(tmp_path)
        _configure(tree, "2.17.57_9_g1111111")
        (tree / "configure").write_text(
            "PACKAGE_VERSION='2.17.57_9_g1111111'\n"
        )
        _, script = _build(tree, tmp_path, configured=True)
        assert "FORCE_RECONF=1" in script
        assert script.index("rm -rf autom4te.cache configure") < script.index(
            "bash autogen.sh"
        )
