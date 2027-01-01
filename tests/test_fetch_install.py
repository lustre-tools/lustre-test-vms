"""``target fetch`` onto artifacts that other fetches stand on."""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

import ltvm_pkg.target_config as cfg
from ltvm_pkg import cli as cli_mod
from ltvm_pkg import release_package as rp
from ltvm_pkg.cli import EXIT_ERROR, EXIT_OK, cmd_fetch
from ltvm_pkg.cli.util import read_release_tag
from ltvm_pkg.image_store import current_image
from ltvm_pkg.vm_state import VMInfo
from tests.test_package import needs_host_tools

pytestmark = needs_host_tools

K7 = "5.14.0-611.el9_7"
K5 = "5.14.0-503.el9_5"
MOFED = "mofed-24"
# The kernel dir's name differs from the version, as it does for real.
KDIR = {K7: "5.14-rhel9.7-k", K5: "5.14-rhel9.5-k"}


class Releases:
    """Releases served from local files; nothing reaches the network."""

    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp
        self.files: dict[str, Path] = {}
        monkeypatch.setattr(rp.download, "to_file", self._download)

    def _download(self, url: str, dest: Path, **kw: Any) -> None:
        dest.write_bytes(self.files[url].read_bytes())

    def publish(self, kver: str, variant: str, build: str) -> str:
        """A release of (kver, variant) whose kernel is *build*; its
        manifest's URL."""
        sub = "" if variant == "base" else f"/{variant}"
        core = f"rocky9-x86_64-{kver}" + sub.replace("/", "-")
        work = self.tmp / f"publish-{core}-{build}"
        arch = "rocky9/x86_64"
        kernel = f"{arch}/kernels/{KDIR[kver]}"
        image = f"{arch}/images/{KDIR[kver]}{sub}"
        contents = {
            "container": {
                f"{arch}/container{sub}/image.tar": f"container {build}",
                f"{arch}/container{sub}/meta.json": "{}",
            },
            "kernel": {
                f"{kernel}/meta.json": json.dumps(
                    {"kernel_version": kver, "built_at": build}
                ),
                f"{kernel}/vmlinuz": f"vmlinuz {build}",
                f"{kernel}/modules/lib/lnet.ko": f"module {build}",
            },
            "image": {
                f"{image}/base.ext4": f"image {build}",
                f"{image}/meta.json": "{}",
            },
        }
        url = f"https://x/releases/download/{core}"
        assets = []
        for kind, files in contents.items():
            for rel, text in files.items():
                f = work / kind / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(text)
            tar = work / f"{kind}-{core}.tar.zst"
            # As package_target: nothing above the artifact is a member.
            top = {
                "container": f"{arch}/container{sub}",
                "kernel": kernel,
                "image": image,
            }[kind]
            rp._tar_zstd(work / kind, [top], tar)
            self.files[f"{url}/{tar.name}"] = tar
            assets.append(
                {
                    "kind": kind,
                    "name": tar.name,
                    "size": tar.stat().st_size,
                    "sha256": hashlib.sha256(tar.read_bytes()).hexdigest(),
                }
            )
        manifest = work / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "schema": rp._schema_id(),
                    "target": "rocky9",
                    "kernel": KDIR[kver],
                    "variant": variant,
                    "assets": assets,
                }
            )
        )
        self.files[f"{url}/manifest-{core}.json"] = manifest
        return f"{url}/manifest-{core}.json"

    def fetch(
        self, kver: str, variant: str = "base", build: str = "b1", **kw: Any
    ) -> int:
        return cmd_fetch(
            argparse.Namespace(
                json=False,
                target="rocky9",
                url=self.publish(kver, variant, build),
                arch="x86_64",
                variant=variant,
                **kw,
            )
        )


@pytest.fixture
def root(tmp_targets: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(cfg, "TARGETS_DIR", tmp_targets / "targets")
    monkeypatch.setattr(
        cfg, "TARGETS_YAML", tmp_targets / "targets" / "targets.yaml"
    )
    monkeypatch.setattr(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts")
    monkeypatch.setattr(cli_mod, "_gh_api", lambda endpoint: {"assets": []})
    monkeypatch.setattr(rp, "_ensure_podman", lambda: None)
    monkeypatch.setattr(rp, "load_container_archive", lambda *a: "abc")
    return tmp_targets / "artifacts" / "rocky9" / "x86_64"


@pytest.fixture
def releases(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Releases:
    return Releases(tmp_path, monkeypatch)


@pytest.fixture
def die_in(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], None]:
    """Make unpacking an asset of a kind stop partway into a file, as a
    full disk or Ctrl-C does."""
    real = rp._untar_zstd

    def arm(kind: str, cut: str) -> None:
        def untar(tarball: Path, dest: Path) -> None:
            real(tarball, dest)
            if tarball.name.startswith(kind):
                (f,) = dest.rglob(cut)
                f.write_text("cut")
                raise RuntimeError("No space left on device")

        monkeypatch.setattr(rp, "_untar_zstd", untar)

    return arm


def test_dying_in_the_container_leaves_the_other_kernels_whole(
    root: Path,
    releases: Releases,
    die_in: Callable[[str, str], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert releases.fetch(K7) == EXIT_OK
    die_in("container", "image.tar")
    assert releases.fetch(K5, build="b2") == EXIT_ERROR
    assert (root / "container" / "image.tar").read_text() == "container b1"

    capsys.readouterr()
    assert releases.fetch(K7) == EXIT_OK
    assert "Already up to date" in capsys.readouterr().out


def test_dying_in_a_variants_kernel_leaves_the_base_whole(
    root: Path, releases: Releases, die_in: Callable[[str, str], None]
) -> None:
    assert releases.fetch(K7) == EXIT_OK
    die_in("kernel", "lnet.ko")
    assert releases.fetch(K7, MOFED) == EXIT_ERROR
    kdir = root / "kernels" / KDIR[K7]
    assert (kdir / "modules/lib/lnet.ko").read_text() == "module b1"
    assert (kdir / "vmlinuz").read_text() == "vmlinuz b1"
    assert (kdir / "meta.json").exists()
    assert not list(root.parent.parent.rglob(".ltvm-fetch-*"))


def test_nothing_is_installed_before_all_is_unpacked(
    root: Path, releases: Releases, die_in: Callable[[str, str], None]
) -> None:
    """The kernel used to go in while the image was still coming, so a VM
    created meanwhile got one release's kernel and another's image."""
    assert releases.fetch(K7) == EXIT_OK
    die_in("image", "base.ext4")
    assert releases.fetch(K7, MOFED, build="b2") == EXIT_ERROR
    assert (root / "kernels" / KDIR[K7] / "vmlinuz").read_text() == "vmlinuz b1"
    assert not list(root.rglob(".ltvm-fetch-*"))


@pytest.mark.parametrize("kind", ["container", "image"])
def test_a_replace_that_fails_keeps_the_old_release(
    root: Path,
    releases: Releases,
    die_in: Callable[[str, str], None],
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    assert releases.fetch(K7) == EXIT_OK
    assert releases.fetch(K7, MOFED) == EXIT_OK
    before = {p: p.read_text() for p in sorted(root.rglob("*")) if p.is_file()}
    die_in(kind, "image.tar" if kind == "container" else "base.ext4")
    rc = releases.fetch(K7, build="b2", replace=True, force=True)
    assert rc == EXIT_ERROR
    after = {p: p.read_text() for p in sorted(root.rglob("*")) if p.is_file()}
    assert after == before

    capsys.readouterr()
    assert releases.fetch(K7) == EXIT_OK
    assert "Already up to date" in capsys.readouterr().out


def test_a_replace_keeps_a_prebuilt_kernel(
    root: Path, releases: Releases
) -> None:
    """One laid out from RPMs may have the release's kernel version."""
    assert releases.fetch(K7) == EXIT_OK
    prebuilt = root / "kernels" / f"5.14-rhel9.7-{K7}.x86_64"
    prebuilt.mkdir()
    meta = {"kernel_version": K7, "prebuilt": True}
    (prebuilt / "meta.json").write_text(json.dumps(meta))
    rc = releases.fetch(K7, build="b2", replace=True, force=True)
    assert rc == EXIT_OK
    assert (root / "kernels" / KDIR[K7] / "vmlinuz").read_text() == "vmlinuz b2"
    assert json.loads((prebuilt / "meta.json").read_text()) == meta


@contextmanager
def _dying_at(
    monkeypatch: pytest.MonkeyPatch, name: str, where: str = ""
) -> Iterator[None]:
    """Ctrl-C at the rename that puts *name* (under *where*) in place."""
    real = os.replace

    def replace(src: Any, dst: Any) -> None:
        if Path(dst).name == name and where in str(dst):
            raise KeyboardInterrupt
        real(src, dst)

    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        m.setattr(os, "replace", replace)
        yield


def test_dying_between_two_files_does_not_read_as_whole(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unpacked files go in one by one, meta.json last."""
    assert releases.fetch(K7) == EXIT_OK
    with _dying_at(monkeypatch, "vmlinuz"):
        releases.fetch(K7, MOFED)

    (root / "kernels" / KDIR[K7] / "modules/lib/lnet.ko").write_text("cut")
    assert releases.fetch(K7) == EXIT_OK
    lnet = root / "kernels" / KDIR[K7] / "modules/lib/lnet.ko"
    assert lnet.read_text() == "module b1"


def test_a_fetch_keeps_what_the_release_does_not_carry(
    root: Path, releases: Releases
) -> None:
    kdir = root / "kernels" / KDIR[K7]
    mine = [kdir / "zfs" / "2.3" / "mine", kdir / "modules" / "lib" / "my.ko"]
    for f in mine:
        f.parent.mkdir(parents=True)
        f.write_text("local")
    assert releases.fetch(K7) == EXIT_OK
    assert [f.read_text() for f in mine] == ["local", "local"]
    assert (kdir / "modules/lib/lnet.ko").read_text() == "module b1"


def _tag(root: Path, variant: str = "base", kver: str = K7) -> str:
    return read_release_tag(root, "rocky9", "x86_64", kver, variant)


def test_a_variants_other_kernel_build_unvouches_the_base(
    root: Path, releases: Releases, capsys: pytest.CaptureFixture[str]
) -> None:
    """The base's image holds the modules of the kernel it came with."""
    assert releases.fetch(K7) == EXIT_OK
    assert releases.fetch(K5) == EXIT_OK
    capsys.readouterr()
    assert releases.fetch(K7, MOFED, build="b2") == EXIT_OK

    vmlinuz = root / "kernels" / KDIR[K7] / "vmlinuz"
    assert vmlinuz.read_text() == "vmlinuz b2"
    assert _tag(root) == ""
    assert _tag(root, MOFED)
    assert _tag(root, kver=K5)
    err = capsys.readouterr().err
    assert "warning" in err
    assert "base" in err

    # So the base is fetched, not called up to date, and says the same
    # of the variant.
    assert releases.fetch(K7) == EXIT_OK
    assert vmlinuz.read_text() == "vmlinuz b1"
    assert _tag(root)
    assert _tag(root, MOFED) == ""


def test_a_variant_of_the_same_kernel_build_keeps_the_base(
    root: Path, releases: Releases, capsys: pytest.CaptureFixture[str]
) -> None:
    assert releases.fetch(K7) == EXIT_OK
    assert releases.fetch(K7, MOFED) == EXIT_OK
    assert _tag(root)
    assert _tag(root, MOFED)
    assert "warning" not in capsys.readouterr().err


def test_a_variant_retried_after_dying_keeps_the_base(
    root: Path,
    releases: Releases,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The dead install took meta.json, not what is known of the build."""
    assert releases.fetch(K7) == EXIT_OK
    with _dying_at(monkeypatch, "vmlinuz"):
        releases.fetch(K7, MOFED)
    capsys.readouterr()
    assert releases.fetch(K7, MOFED) == EXIT_OK
    assert _tag(root)
    assert "warning" not in capsys.readouterr().err

    with _dying_at(monkeypatch, "vmlinuz"):
        releases.fetch(K7, MOFED, replace=True, force=True)
    assert releases.fetch(K7, MOFED, build="b2") == EXIT_OK
    assert _tag(root) == ""


def test_dying_before_the_containers_meta_is_back_is_seen(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert releases.fetch(K7) == EXIT_OK
    with _dying_at(monkeypatch, "meta.json", "/container/"):
        releases.fetch(K5, build="b2")
    meta = root / "container" / "meta.json"
    assert not meta.exists()
    assert releases.fetch(K7) == EXIT_OK
    assert meta.exists()
    assert (root / "container" / "image.tar").read_text() == "container b1"


def test_an_install_that_moved_nothing_leaves_the_old_whole(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert releases.fetch(K7) == EXIT_OK
    kdir = root / "kernels" / KDIR[K7]
    before = (kdir / "meta.json").read_text()
    with _dying_at(monkeypatch, "lnet.ko"):
        releases.fetch(K7, MOFED, build="b2")
    assert (kdir / "meta.json").read_text() == before
    assert (kdir / "vmlinuz").read_text() == "vmlinuz b1"


@pytest.fixture
def other_fs(tmp_path: Path) -> Iterator[Path]:
    shm = Path("/dev/shm")
    if not shm.is_dir() or shm.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip("no second file system")
    d = Path(tempfile.mkdtemp(prefix="ltvm-test-", dir=shm))
    yield d
    shutil.rmtree(d)


@pytest.mark.parametrize("top", ["kernels", "images"])
def test_a_directory_linked_to_another_file_system(
    root: Path, releases: Releases, other_fs: Path, top: str
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / top).symlink_to(other_fs)
    for build in ("b1", "b2"):
        assert (
            releases.fetch(K7, build=build, replace=True, force=True) == EXIT_OK
        )
        kdir = root / "kernels" / KDIR[K7]
        assert (kdir / "modules/lib/lnet.ko").read_text() == f"module {build}"
        assert (kdir / "meta.json").exists()
    assert releases.fetch(K7, MOFED, build="b3") == EXIT_OK
    assert (kdir / "modules/lib/lnet.ko").read_text() == "module b3"
    assert (root / top).is_symlink()
    assert not list(other_fs.glob(".*"))


@pytest.mark.parametrize("mount", ["container", f"kernels/{KDIR[K7]}"])
def test_a_directory_that_is_a_mount(
    root: Path,
    releases: Releases,
    monkeypatch: pytest.MonkeyPatch,
    mount: str,
) -> None:
    """Renaming into it fails as across file systems."""
    assert releases.fetch(K7) == EXIT_OK
    inside = str(root / mount) + "/"
    real = os.replace

    def replace(src: Any, dst: Any) -> None:
        if str(dst).startswith(inside) != str(src).startswith(inside):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    variant = "base" if mount == "container" else MOFED
    kver = K5 if mount == "container" else K7
    (root / "kernels" / KDIR[K7] / "modules" / "lib" / "lnet.ko").unlink()
    (root / "kernels" / KDIR[K7] / "modules" / "lib").rmdir()
    assert releases.fetch(kver, variant, build="b2") == EXIT_OK
    kdir = root / "kernels" / KDIR[kver]
    assert (kdir / "modules/lib/lnet.ko").read_text() == "module b2"
    assert (kdir / "vmlinuz").read_text() == "vmlinuz b2"
    assert (kdir / "meta.json").exists()
    if mount == "container":
        image = root / "container" / "image.tar"
        assert image.read_text() == "container b2"
        assert (root / "container" / "meta.json").exists()


@pytest.mark.parametrize("link", ["", "modules"])
def test_a_link_where_the_release_has_a_directory_is_replaced(
    root: Path, releases: Releases, tmp_path: Path, link: str
) -> None:
    """As tar does: what the link names is not the release's to write."""
    assert releases.fetch(K7) == EXIT_OK
    elsewhere = tmp_path / "elsewhere"
    path = root / "kernels" / KDIR[K7] / link
    path.rename(elsewhere)
    path.symlink_to(elsewhere)
    (elsewhere / "mine").write_text("mine")
    kept = elsewhere / ("lib/lnet.ko" if link else "modules/lib/lnet.ko")
    assert releases.fetch(K7, MOFED, build="b2") == EXIT_OK
    assert not path.is_symlink()
    assert kept.read_text() == "module b1"
    assert (elsewhere / "mine").exists()
    if not link:
        assert (elsewhere / "meta.json").exists()
    lnet = root / "kernels" / KDIR[K7] / "modules/lib/lnet.ko"
    assert lnet.read_text() == "module b2"


def test_a_vm_made_during_the_download_keeps_its_image(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    """And the container tag stays with the release that stays."""
    assert releases.fetch(K7) == EXIT_OK
    image = current_image(root / "images" / KDIR[K7])
    real = rp._untar_zstd

    def untar(tarball: Path, dest: Path) -> None:
        real(tarball, dest)
        VMInfo(name="co1-new", ip="", image=str(image)).save()

    monkeypatch.setattr(rp, "_untar_zstd", untar)
    loaded: list[Any] = []
    monkeypatch.setattr(
        rp, "load_container_archive", lambda *a: str(loaded.append(a))
    )
    again = {"replace": True, "force": True}
    assert releases.fetch(K7, build="b2", **again) == EXIT_ERROR
    assert image is not None and image.read_text() == "image b1"
    assert (root / "container" / "image.tar").read_text() == "container b1"
    assert not loaded


def test_a_fetch_removes_what_a_killed_one_left(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only its own target's and arch's, even where they share a
    directory."""
    with monkeypatch.context() as m:
        m.setattr(rp.shutil, "rmtree", lambda *a, **k: None)
        with _dying_at(monkeypatch, "vmlinuz"):
            releases.fetch(K7)
            releases.fetch(K7, MOFED)
    left = list(root.glob(".ltvm-fetch-*"))
    assert left
    other = [
        d / left[0].name.replace("rocky9-x86_64", name)
        for d in (root, root.parent / "aarch64", root / "kernels")
        for name in ("rocky9-aarch64", "rocky9-64k-x86_64", "rocky8-x86_64")
    ]
    for d in other:
        d.mkdir(parents=True)
    assert releases.fetch(K7) == EXIT_OK
    assert not any(d.exists() for d in left)
    assert all(d.exists() for d in other)


def test_without_the_lock_nothing_is_removed(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "ltvm_pkg.lustre_build._open_staging_lock", lambda path: None
    )
    running = root / ".ltvm-fetch-rocky9-x86_64.abc"
    running.mkdir(parents=True)
    assert releases.fetch(K7) == EXIT_OK
    assert running.exists()
