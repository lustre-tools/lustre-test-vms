"""A staging tree's removed files must not live on in the guest."""

import contextlib
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

from ltvm_pkg import deploy

TESTS = "usr/lib64/lustre/tests"


def _put(root: Path, *names: str) -> None:
    for name in names:
        p = root / TESTS / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(name + "\n")


@contextlib.contextmanager
def _guest(root: Path):
    """deploy_to_vm against a directory standing in for the guest's /."""
    scripts = deploy.stale_files_scripts

    def stream(vm, tree, exclude_modules=False):
        shutil.copytree(tree, root, dirs_exist_ok=True, symlinks=True)

    def run_ssh(ip, script, timeout=0, **kw):
        # Only the file bookkeeping is run; depmod and the rest are not.
        ours = "deployed-files" in script or "drop()" in script
        return subprocess.run(
            ["sh", "-c", script if ours else ":"],
            capture_output=True,
            text=True,
        )

    with (
        patch.object(deploy, "DEPLOYED_FILES", str(root) + ".deployed-files"),
        patch.object(deploy, "_stream_tree", stream),
        patch.object(deploy, "run_ssh", run_ssh),
        patch.object(
            deploy,
            "stale_files_scripts",
            lambda gone, kept: scripts(gone, kept, root=str(root)),
        ),
        patch.object(deploy, "read_kept_blocks", lambda *a: {}),
        patch.object(deploy, "restore_kept_blocks", lambda *a, **kw: None),
        patch.object(deploy, "unload_lustre", lambda vm: None),
        patch.object(deploy, "configure_test_disks", lambda *a, **kw: None),
    ):
        yield


def _vm():
    from tests.test_deploy import _make_vm

    return _make_vm()


def test_second_deploy_removes_what_the_first_installed(tmp_path):
    full, subset = tmp_path / "full", tmp_path / "subset"
    guest = tmp_path / "guest"
    _put(full, "sanity-pcc.sh", "sanity-pcc.d/test_1.ltsh")
    _put(full, "sanity-pcc.d/test_2.ltsh", "gone.d/test_3.ltsh")
    _put(subset, "sanity-pcc.sh", "sanity-pcc.d/test_1.ltsh")
    _put(guest, "sanity-pcc.d/mine.ltsh")  # nobody's deploy put this here

    with _guest(guest):
        deploy.deploy_to_vm(_vm(), full)
        deploy.deploy_to_vm(_vm(), subset)

    left = sorted(
        str(p.relative_to(guest / TESTS))
        for p in (guest / TESTS).rglob("*")
        if p.is_file()
    )
    assert left == [
        "sanity-pcc.d/mine.ltsh",
        "sanity-pcc.d/test_1.ltsh",
        "sanity-pcc.sh",
    ]
    assert not (guest / TESTS / "gone.d").exists()


def test_another_name_for_a_shipped_file_is_kept(tmp_path):
    """/sbin is /usr/sbin in the guest: moving a file between the two
    spellings must not delete it."""
    guest = tmp_path / "guest"
    (guest / "usr/sbin").mkdir(parents=True)
    (guest / "usr/sbin/mount.lustre").write_text("new\n")
    (guest / "sbin").symlink_to("usr/sbin")
    for script in deploy.stale_files_scripts(
        {"/sbin/mount.lustre"}, {"/usr/sbin/mount.lustre"}, root=str(guest)
    ):
        subprocess.run(["sh", "-c", script], check=True)
    assert (guest / "usr/sbin/mount.lustre").exists()


def test_long_lists_are_split(tmp_path):
    names = {f"/opt/{'x' * 200}{i}" for i in range(1000)}
    scripts = deploy.stale_files_scripts(names, set())
    assert len(scripts) > 1
    assert all(len(s) < 128 * 1024 for s in scripts)


def test_staged_files_leaves_out_modules_and_bookkeeping(tmp_path):
    for rel in (".ltvm-staging-meta.json", "lib/modules/6.1/a.ko", "usr/b"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    (tmp_path / "usr/link").symlink_to("b")
    assert deploy.staged_files(tmp_path) == {"/usr/b", "/usr/link"}
