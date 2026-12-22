"""``target fetch --replace``, and what counts as already fetched."""

from __future__ import annotations

import argparse
import json
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import ltvm_pkg.target_config as cfg
from ltvm_pkg import cli as cli_mod
from ltvm_pkg.cli import EXIT_ERROR, EXIT_OK, cmd_fetch
from ltvm_pkg.cli.util import read_release_tag, write_release_tag

K7 = "5.14.0-611.el9_7"
K5 = "5.14.0-503.el9_5"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test here may run curl or gh: any command it did not stub fails."""

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(f"unstubbed command: {args}")

    monkeypatch.setattr("subprocess.run", refuse)
    monkeypatch.setattr("subprocess.Popen", refuse)


@pytest.fixture
def root(tmp_targets: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty artifacts/rocky9/x86_64; no release was republished."""
    monkeypatch.setattr(cfg, "TARGETS_DIR", tmp_targets / "targets")
    monkeypatch.setattr(
        cfg, "TARGETS_YAML", tmp_targets / "targets" / "targets.yaml"
    )
    monkeypatch.setattr(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts")
    monkeypatch.setattr(cli_mod, "_gh_api", lambda endpoint: {"assets": []})
    return tmp_targets / "artifacts" / "rocky9" / "x86_64"


def _core(kver: str, variant: str) -> str:
    return f"rocky9-x86_64-{kver}" + (
        "" if variant == "base" else f"-{variant}"
    )


def _populate(root: Path, kver: str, variant: str = "base") -> None:
    """What a fetch of (kver, variant) leaves on disk, less the tag."""
    sub = "" if variant == "base" else variant
    kdir = root / "kernels" / kver
    for d in (
        root / "container" / sub,
        root / "images" / kver / sub,
        kdir / "lustre-artifacts" / sub,
    ):
        d.mkdir(parents=True, exist_ok=True)
    (kdir / "meta.json").write_text(json.dumps({"kernel_version": kver}))
    (root / "container" / sub / "image.tar").write_text("container")
    (root / "images" / kver / sub / "base.ext4").write_text("image")


def _fetched(root: Path, kver: str, variant: str = "base") -> None:
    _populate(root, kver, variant)
    write_release_tag(root, "rocky9", "x86_64", _core(kver, variant), variant)


def _fetch(
    root: Path,
    kver: str,
    variant: str = "base",
    *,
    fails: str = "",
    keyed: bool = False,
    **kw: Any,
) -> tuple[int, MagicMock]:
    core = _core(kver, variant)
    tag = f"rel-{core}-abcdef0123" if keyed else core
    args = argparse.Namespace(
        json=False,
        target="rocky9",
        url=f"https://x/releases/download/{tag}/manifest-{core}.json",
        arch="x86_64",
        variant=variant,
        **kw,
    )

    def download(*a: Any, clear: Any, **k: Any) -> Path:
        if fails == "download":
            raise RuntimeError("Download failed")
        clear()
        if fails == "install":
            raise RuntimeError("Install failed")
        _populate(root, kver, variant)
        return root

    with patch.object(cli_mod, "fetch_target", side_effect=download) as ft:
        return cmd_fetch(args), ft


def test_complete_copy_is_up_to_date(root: Path) -> None:
    _fetched(root, K7)
    _fetched(root, K7, "mofed-24")
    for variant in ("base", "mofed-24"):
        rc, ft = _fetch(root, K7, variant)
        assert rc == EXIT_OK
        assert not ft.called


def test_failed_replace_is_not_up_to_date(root: Path) -> None:
    _fetched(root, K7)
    rc, _ = _fetch(root, K7, fails="install", replace=True, force=True)
    assert rc == EXIT_ERROR
    assert read_release_tag(root, "rocky9", "x86_64", K7) == ""

    rc, ft = _fetch(root, K7)
    assert rc == EXIT_OK
    assert ft.called


def test_replace_that_did_not_download_changes_nothing(root: Path) -> None:
    _fetched(root, K7)
    rc, _ = _fetch(root, K7, fails="download", replace=True, force=True)
    assert rc == EXIT_ERROR
    assert (root / "container" / "image.tar").exists()
    rc, ft = _fetch(root, K7)
    assert rc == EXIT_OK
    assert not ft.called


def test_base_replace_forgets_the_variant_it_removes(root: Path) -> None:
    _fetched(root, K7)
    _fetched(root, K7, "mofed-24")
    rc, _ = _fetch(root, K7, replace=True, force=True)
    assert rc == EXIT_OK
    assert not (root / "images" / K7 / "mofed-24").exists()
    assert read_release_tag(root, "rocky9", "x86_64", K7, "mofed-24") == ""

    rc, ft = _fetch(root, K7, "mofed-24")
    assert rc == EXIT_OK
    assert ft.called


def test_variant_replace_keeps_the_base_tag(root: Path) -> None:
    _fetched(root, K7)
    _fetched(root, K7, "mofed-24")
    rc, _ = _fetch(
        root, K7, "mofed-24", fails="install", replace=True, force=True
    )
    assert rc == EXIT_ERROR
    assert read_release_tag(root, "rocky9", "x86_64", K7, "mofed-24") == ""
    assert read_release_tag(root, "rocky9", "x86_64", K7) == _core(K7, "base")


def test_other_kernel_whose_container_went_is_fetched(root: Path) -> None:
    """container/ is shared by every kernel, so a failed --replace of one
    takes it from the others too."""
    _fetched(root, K7)
    _fetched(root, K5)
    rc, _ = _fetch(root, K7, fails="install", replace=True, force=True)
    assert rc == EXIT_ERROR

    rc, ft = _fetch(root, K5)
    assert rc == EXIT_OK
    assert ft.called


@pytest.mark.parametrize(
    "gone",
    [
        f"kernels/{K7}/meta.json",
        f"images/{K7}/base.ext4",
        "container/image.tar",
    ],
)
@pytest.mark.parametrize("replace", [False, True])
def test_tag_without_its_files_is_not_up_to_date(
    root: Path, gone: str, replace: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    _fetched(root, K7)
    (root / gone).unlink()

    rc, ft = _fetch(root, K7, dry_run=True)
    assert rc == EXIT_OK
    assert "up to date" not in capsys.readouterr().out

    # A retry that fails must not leave the tag to vouch for its files.
    rc, _ = _fetch(root, K7, fails="download", replace=replace)
    assert rc == EXIT_ERROR
    _populate(root, K7)
    rc, ft = _fetch(root, K7)
    assert rc == EXIT_OK
    assert ft.called


def _local_builds(root: Path) -> list[Path]:
    """What only --replace may remove."""
    files = [
        root / "kernels" / K7 / "zfs" / "mine",
        root / "kernels" / K7 / "mofed-kmods" / "mine",
        root / "container" / "mofed-24" / "image.tar",
    ]
    for f in files:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("local")
    return files


@pytest.mark.parametrize("republished", [False, True])
def test_incomplete_copy_of_another_release_is_refused_and_kept(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    republished: bool,
) -> None:
    _fetched(root, K7)
    (root / "container" / "image.tar").unlink()
    local = _local_builds(root)
    if republished:
        rel = {"assets": [{"updated_at": "2099-01-01T00:00:00Z"}]}
        monkeypatch.setattr(cli_mod, "_gh_api", lambda endpoint: rel)

    rc, ft = _fetch(root, K7, keyed=not republished)

    assert rc == EXIT_ERROR
    assert not ft.called
    assert all(f.exists() for f in local)
    assert read_release_tag(root, "rocky9", "x86_64", K7) == _core(K7, "base")
    error, hint = capsys.readouterr().err.split("hint:")
    assert "incomplete (missing: container/image.tar)" in error
    assert "does not match" in error
    assert "--replace" in hint
    for removed in (f"kernels/{K7}", f"images/{K7}", "container", "ZFS"):
        assert removed in hint


def test_tag_with_nothing_on_disk_names_what_is_missing(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_release_tag(root, "rocky9", "x86_64", _core(K7, "base"))
    rc, _ = _fetch(root, K7, keyed=True)
    assert rc == EXIT_ERROR
    err = capsys.readouterr().err
    assert f"container/image.tar, kernel {K7}" in err
    assert "removes" not in err


def test_variant_refusal_names_only_the_variants_own(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _fetched(root, K7)
    _fetched(root, K7, "mofed-24")
    (root / "images" / K7 / "mofed-24" / "base.ext4").unlink()
    rc, _ = _fetch(root, K7, "mofed-24", keyed=True)
    assert rc == EXIT_ERROR
    err = capsys.readouterr().err
    assert f"missing: an image in images/{K7}/mofed-24)" in err
    assert "container/mofed-24" in err
    assert "ZFS" not in err


def test_missing_files_of_the_same_release_are_fetched_clearing_nothing(
    root: Path,
) -> None:
    _fetched(root, K7)
    (root / "container" / "image.tar").unlink()
    local = _local_builds(root)
    rc, ft = _fetch(root, K7)
    assert rc == EXIT_OK
    assert ft.called
    assert all(f.exists() for f in local)


def test_complete_divergent_copy_still_refuses(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _fetched(root, K7)
    rc, ft = _fetch(root, K7, keyed=True)
    assert rc == EXIT_ERROR
    assert not ft.called
    assert "incomplete" not in capsys.readouterr().err


def test_variant_replace_clears_its_lustre_only(root: Path) -> None:
    _fetched(root, K7)
    _fetched(root, K7, "mofed-24")
    lustre = root / "kernels" / K7 / "lustre-artifacts"
    (lustre / "base.ko").write_text("base")
    (lustre / "mofed-24" / "dropped.ko").write_text("old build")

    rc, _ = _fetch(root, K7, "mofed-24", replace=True, force=True)

    assert rc == EXIT_OK
    assert not (lustre / "mofed-24" / "dropped.ko").exists()
    assert (lustre / "base.ko").exists()


def _fetch_args(kver: str, variant: str = "base", **kw: Any) -> Any:
    core = _core(kver, variant)
    return argparse.Namespace(
        json=False,
        target="rocky9",
        url=f"https://x/releases/download/{core}/manifest-{core}.json",
        arch="x86_64",
        variant=variant,
        **kw,
    )


@pytest.mark.parametrize("variant", ["base", "mofed-24"])
def test_a_second_fetch_waits_for_the_first(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    variant: str,
) -> None:
    """The variants of a target share its container and kernel dirs."""
    inside: list[str] = []
    overlaps: list[list[str]] = []
    done: list[str] = []
    rcs: list[int] = []
    second = threading.Thread(
        target=lambda: rcs.append(cmd_fetch(_fetch_args(K7, variant)))
    )

    def download(*a: Any, variant: str, clear: Any, **k: Any) -> Path:
        clear()
        inside.append(variant)
        if len(inside) > 1:
            overlaps.append(list(inside))
        if not done and len(inside) == 1:
            second.start()
            second.join(timeout=0.5)
        _populate(root, K7, variant)
        inside.pop()
        done.append(variant)
        return root

    monkeypatch.setattr(cli_mod, "fetch_target", download)
    rcs.append(cmd_fetch(_fetch_args(K7)))
    second.join(timeout=30)

    assert rcs == [EXIT_OK, EXIT_OK]
    assert overlaps == []
    # The second looks at what is on disk only once the first is done.
    assert done == (["base"] if variant == "base" else ["base", variant])
    assert "waiting for another" in capsys.readouterr().err


def test_a_dry_run_takes_no_lock(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fcntl.flock", None)
    rc = cmd_fetch(_fetch_args(K7, dry_run=True))
    assert rc == EXIT_OK
    assert not list(cfg.ARTIFACTS_DIR.rglob(".*.lock"))


def test_a_fetch_that_finds_nothing_makes_no_target_dir(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root.parent.rmdir()
    monkeypatch.setattr(cli_mod, "_gh_api", lambda endpoint: [])
    args = _fetch_args(K7)
    args.url = None
    assert cmd_fetch(args) == EXIT_ERROR
    assert not root.parent.exists()
