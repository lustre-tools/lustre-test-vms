"""lustre-install-inner.sh: when it copies only the modules that changed,
when it refuses to, and how it installs everything."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from ltvm_pkg.lustre_build import INSTALL_SCRIPT, INSTALLED_MARKER
from ltvm_pkg.staging_sources import MANIFEST_NAME

EXTRA = "lib/modules/5.14/extra"
STAMPS = (".ltvm-staging-stamp", ".ltvm-staging-meta.json")
# What the top Makefile of Lustre 2.17.90 has: no top directory, which
# automake then installs last.
SUBDIRS = (
    "lustre-iokit ldiskfs Documentation lustre/tests lustre/scripts"
    " lustre/conf lib lnet/utils lustre/utils"
)

# Logs each call, installs the modules from the top directory the way
# $KO_INSTALL says, and fails in the directory named in $FAIL_IN.
MAKE = f"""#!/bin/bash
case "$*" in
*ltvm-subdirs*) cat >/dev/null; echo "$SUBDIRS"; exit ;;
esac
dir=.
[[ $1 == -C ]] && dir=$2
echo "start $dir $*" >> "$LOG"
if [[ $dir == . ]]; then
	mkdir -p "$STAGING/{EXTRA}/fs"
	for ko in lustre/*/*.ko; do
		to=$STAGING/{EXTRA}/fs/${{ko##*/}}
		$KO_INSTALL "$ko" "$to"
	done
fi
echo "end $dir" >> "$LOG"
[[ "$dir $*" != $FAIL_IN ]]
"""


def _tick() -> None:
    """Let the clock that stamps files move on."""
    time.sleep(0.02)


class _Tree:
    """A built Lustre tree, and a staging that holds its last install."""

    def __init__(self, root: Path) -> None:
        self.root = root / "lustre"
        self.staging = self.root / ".ltvm-staging" / "k"
        self.log = root / "make.log"
        self.bin = root / "bin"
        self.bin.mkdir()
        (self.bin / "make").write_text(MAKE)
        (self.bin / "make").chmod(0o755)
        for rel, staged in {
            "lustre/llite/lustre.ko": f"{EXTRA}/fs/lustre.ko",
            "lustre/mdt/mdt.ko": f"{EXTRA}/fs/mdt.ko",
            "lustre/utils/mount_osd.so": "usr/lib64/lustre/mount_osd.so",
            "lustre/utils/lfs": "usr/bin/lfs",
            "lustre/tests/sanity.sh": "usr/lib64/lustre/tests/sanity.sh",
            "include/uapi/linux/lustre/u.h": "usr/include/linux/lustre/u.h",
        }.items():
            self.write(rel, "old")
            self.write(f".ltvm-staging/k/{staged}", "old")
        self.staged("usr/bin/lfs").write_text("old, relinked")
        for name in STAMPS:
            self.staged(name).write_text("")
        self.staged(MANIFEST_NAME).write_text(
            json.dumps(
                {
                    "version": 1,
                    "files": {
                        "usr/lib64/lustre/tests/sanity.sh": (
                            "lustre/tests/sanity.sh"
                        ),
                        "usr/include/linux/lustre/u.h": (
                            "include/uapi/linux/lustre/u.h"
                        ),
                    },
                },
                indent=1,
            )
        )
        _tick()
        self.staged(INSTALLED_MARKER).write_text("")
        _tick()

    def write(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def staged(self, rel: str) -> Path:
        return self.staging / rel

    def contents(self) -> dict[str, str]:
        return {
            str(p.relative_to(self.staging)): p.read_text()
            for p in self.staging.rglob("*")
            if p.is_file()
        }

    def run(
        self,
        *args: str,
        subdirs: str = SUBDIRS,
        fail_in: str = "none",
        ko_install: str = "install -m 0644",
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(INSTALL_SCRIPT), *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "STAGING": str(self.staging),
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "LOG": str(self.log),
                "SUBDIRS": subdirs,
                "FAIL_IN": fail_in,
                "KO_INSTALL": ko_install,
            },
        )


@pytest.fixture
def tree(tmp_path: Path) -> _Tree:
    return _Tree(tmp_path)


class TestChanged:
    def test_copies_the_module_make_rebuilt(self, tree: _Tree) -> None:
        before = tree.contents()
        tree.write("lustre/llite/file.c", "int x;")
        for name in ("file.o", ".file.o.cmd", "lustre.mod", "lustre.mod.c"):
            tree.write(f"lustre/llite/{name}", "")
        tree.write("lustre/llite/llite_internal.h", "")
        tree.write("Module.symvers", "")
        tree.write("lustre/modules.order", "")
        tree.write("LUSTRE-VERSION-FILE", "")
        tree.write(".ltvm-last-build", "")
        tree.write("lustre/llite/lustre.ko", "new")
        r = tree.run("changed")
        assert r.returncode == 0, r.stdout
        assert "Installed lustre/llite/lustre.ko" in r.stdout
        want = {**before, f"{EXTRA}/fs/lustre.ko": "new"}
        for name in STAMPS:
            del want[name]
        assert tree.contents() == want

    def test_nothing_changed(self, tree: _Tree) -> None:
        r = tree.run("changed")
        assert r.returncode == 0
        assert "nothing to install" in r.stdout

    def test_the_next_install_starts_from_this_one(self, tree: _Tree) -> None:
        tree.write("lustre/llite/lustre.ko", "new")
        assert tree.run("changed").returncode == 0
        _tick()
        assert "nothing to install" in tree.run("changed").stdout
        tree.write("lustre/mdt/mdt.ko", "new")
        r = tree.run("changed")
        assert "mdt.ko" in r.stdout and "lustre.ko" not in r.stdout

    def test_a_module_copied_in_with_an_old_mtime(self, tree: _Tree) -> None:
        ko = tree.write("lustre/llite/lustre.ko", "new")
        os.utime(ko, (1000, 1000))
        assert tree.run("changed").returncode == 0
        assert tree.staged(f"{EXTRA}/fs/lustre.ko").read_text() == "new"

    def test_a_plugin_relinked_to_the_same_bytes(self, tree: _Tree) -> None:
        tree.write("lustre/utils/mount_osd.so", "old")
        assert tree.run("changed").returncode == 0

    def test_leaves_a_link_to_another_module(self, tree: _Tree) -> None:
        """ko2iblnd.ko is staged as a link to in-kernel-ko2iblnd.ko."""
        link = tree.staged(f"{EXTRA}/fs/ko2iblnd.ko")
        link.symlink_to("lustre.ko")
        tree.write("lnet/klnds/ko2iblnd.ko", "new")
        assert tree.run("changed").returncode == 0
        assert link.is_symlink()
        assert link.read_text() == "old"

    @pytest.mark.parametrize(
        "rel", ["lustre/tests/sanity.sh", "include/uapi/linux/lustre/u.h"]
    )
    def test_leaves_what_the_host_refreshes(
        self, tree: _Tree, rel: str
    ) -> None:
        tree.write(rel, "new")
        assert tree.run("changed").returncode == 0

    @pytest.mark.parametrize(
        "rel",
        [
            "lustre/utils/lfs",
            "lustre/utils/mount_osd.so",
            "lustre/utils/new.so",
            "lustre/llite/new.ko",
            "include/uapi/linux/lustre/new.h",
            "include/lustre/new.h",
            "lustre/utils/liblustreapi.a",
            "lustre/tests/Makefile.in",
            "Makefile.am",
        ],
    )
    def test_refuses_what_it_cannot_install(
        self, tree: _Tree, rel: str
    ) -> None:
        before = tree.contents()
        tree.write("lustre/llite/lustre.ko", "new")
        tree.write(rel, "new")
        r = tree.run("changed")
        assert r.returncode == 1
        assert rel in r.stdout
        assert tree.contents() == before

    @pytest.mark.parametrize(
        "rel", ["lustre/tests/sanity.sh", "include/uapi/linux/lustre/u.h"]
    )
    def test_refuses_when_an_installed_source_is_gone(
        self, tree: _Tree, rel: str
    ) -> None:
        (tree.root / rel).unlink()
        r = tree.run("changed")
        assert r.returncode == 1
        assert f"{rel} is gone" in r.stdout

    @pytest.mark.parametrize(
        "rel", ["usr/share/x.c", "usr/include/y.h", "lib/Module.symvers"]
    )
    def test_refuses_where_what_it_skips_is_installed(
        self, tree: _Tree, rel: str
    ) -> None:
        """It takes sources and compiler output never to be installed, so
        a Lustre that starts to install one must not get the shortcut."""
        tree.write(f".ltvm-staging/k/{rel}", "")
        r = tree.run("changed")
        assert r.returncode == 1
        assert rel in r.stdout

    @pytest.mark.parametrize("name", [INSTALLED_MARKER, MANIFEST_NAME])
    def test_refuses_an_install_that_did_not_finish(
        self, tree: _Tree, name: str
    ) -> None:
        tree.staged(name).unlink()
        assert tree.run("changed").returncode == 1

    def test_refuses_when_the_tree_cannot_be_read(self, tree: _Tree) -> None:
        find = tree.bin / "find"
        find.write_text("#!/bin/sh\nexit 1\n")
        find.chmod(0o755)
        before = tree.contents()
        assert tree.run("changed").returncode == 1
        assert tree.contents() == before

    def test_a_failed_copy_leaves_nothing_that_vouches(
        self, tree: _Tree
    ) -> None:
        install = tree.bin / "install"
        install.write_text("#!/bin/sh\nexit 1\n")
        install.chmod(0o755)
        tree.write("lustre/llite/lustre.ko", "new")
        assert tree.run("changed").returncode != 0
        for name in (*STAMPS, INSTALLED_MARKER):
            assert not tree.staged(name).exists()


class TestAll:
    def _calls(self, tree: _Tree, event: str) -> list[str]:
        lines = [ln.split() for ln in tree.log.read_text().splitlines()]
        return [ln[1] for ln in lines if ln[0] == event]

    def test_every_subdirectory_once(self, tree: _Tree) -> None:
        r = tree.run("all", "-j4", "LIBTOOLFLAGS=--silent")
        assert r.returncode == 0, r.stderr
        want = [".", *SUBDIRS.split()]
        assert sorted(self._calls(tree, "start")) == sorted(want)
        log = tree.log.read_text()
        assert f"install-am DESTDIR={tree.staging} -j4 LIBTOOL" in log
        assert f"-C lib install DESTDIR={tree.staging} -j4 LIBTOOL" in log
        # only what this install left
        assert set(tree.contents()) == {
            INSTALLED_MARKER,
            f"{EXTRA}/fs/lustre.ko",
            f"{EXTRA}/fs/mdt.ko",
        }

    def test_utils_after_the_libraries_they_link(self, tree: _Tree) -> None:
        tree.run("all")
        order = [ln.split()[:2] for ln in tree.log.read_text().splitlines()]
        for first, then in (
            ("lib", "lnet/utils"),
            ("lnet/utils", "lustre/utils"),
        ):
            assert order.index(["end", first]) < order.index(["start", then])

    @pytest.mark.parametrize(
        "subdirs",
        [
            # 2.17.0
            "ldiskfs . lustre-iokit Documentation libcfs lnet lustre",
            # no such variable
            "",
            "lustre/tests lustre/other",
        ],
    )
    def test_an_older_layout_gets_make_install_and_no_shortcut(
        self, tree: _Tree, subdirs: str
    ) -> None:
        r = tree.run("all", "-j4", subdirs=subdirs)
        assert r.returncode == 0
        assert self._calls(tree, "start") == ["."]
        assert f"start . install DESTDIR={tree.staging} -j4" in (
            tree.log.read_text()
        )
        assert not tree.staged(INSTALLED_MARKER).exists()

    @pytest.mark.parametrize(
        "how",
        [
            # strips or signs them, or gives them another mode
            'f() { echo signed | cat "$1" - > "$2"; }; f',
            "install -m 0600",
        ],
    )
    def test_no_shortcut_when_modules_are_not_copied_as_they_are(
        self, tree: _Tree, how: str
    ) -> None:
        make = tree.bin / "make"
        make.write_text(make.read_text().replace("$KO_INSTALL", f"{how} "))
        r = tree.run("all")
        assert r.returncode == 0
        assert "does not just copy the modules" in r.stdout
        assert not tree.staged(INSTALLED_MARKER).exists()

    def test_no_shortcut_when_a_module_is_built_twice(
        self, tree: _Tree
    ) -> None:
        """In-kernel and external o2ib both make a ko2iblnd.ko."""
        tree.write("lnet/other/lustre.ko", "old")
        assert tree.run("all").returncode == 0
        assert not tree.staged(INSTALLED_MARKER).exists()

    def test_falls_back_to_make_install(self, tree: _Tree) -> None:
        """A subdirectory that comes to need another one's install."""
        r = tree.run("all", fail_in="lustre/tests *")
        assert r.returncode == 0
        assert "trying make install" in r.stdout
        assert f"start . install DESTDIR={tree.staging}" in (
            tree.log.read_text()
        )
        assert not tree.staged(INSTALLED_MARKER).exists()

    def test_a_failed_make_install_fails_it(self, tree: _Tree) -> None:
        r = tree.run("all", fail_in="*")
        assert r.returncode != 0
        assert not tree.staged(INSTALLED_MARKER).exists()


def test_usage(tree: _Tree) -> None:
    assert tree.run("other").returncode == 2
