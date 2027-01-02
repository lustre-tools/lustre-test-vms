"""The one place that keeps modules built for a kernel: module_dir."""

from __future__ import annotations

import ast
import errno
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import kernel_fit, module_dir
from ltvm_pkg.module_dir import KINDS, ModuleDir
from tests.conftest import Owners, _make_config
from tests.test_kernel_fit import KERNEL, kernel_built
from tests.test_module_build import _functions

KEPT_BY = {
    "zfs_build._run_build": "ModuleDir",
    "mofed_kmod_build._build_into": "ModuleDir",
    "lnd_deps._build_kfabric": "ModuleDir",
    "shmrdma._build_kmod_into": "ModuleDir",
    "dkms_build.build": "part of Lustre's staging, not kept apart",
    "timewarp_module.build": "its directory is named after all that it depends on",
    "image_build._prebuild_tools_native": "no modules, and part of an image",
}


def test_every_module_is_kept_by_it_or_has_a_reason() -> None:
    """A new kind gets its place, its lock, its owner and its check
    against the kernel from ModuleDir, and `clean --user-zfs` with them."""
    functions = dict(_functions())
    builders = {
        name
        for name, fn in functions.items()
        if "module_build.run(" in ast.unparse(fn)
    }
    assert builders == set(KEPT_BY)
    for name in (n for n, by in KEPT_BY.items() if by == "ModuleDir"):
        module = name.split(".")[0]
        source = Path(module_dir.__file__).with_name(f"{module}.py").read_text()
        assert "ModuleDir(" in source, name
        for own in ("build_lock(", "os.chown(", "kernel_fit.marks("):
            assert own not in source, f"{module} has a {own} of its own"


@pytest.fixture
def module(tmp_targets: Path) -> ModuleDir:
    tc = _make_config(tmp_targets)
    kdir = kernel_built(tc.kernel_output_dir(KERNEL))
    kdir.chmod(0o755)
    return ModuleDir(
        "toy",
        tc,
        KERNEL,
        ("zfs", "1.0"),
        input_hash="want",
        complete=lambda d: (d / "toy.ko").is_file(),
    )


@pytest.fixture
def made() -> list[Path]:
    return []


@pytest.fixture
def make(made: list[Path]) -> Callable[[Path], dict[str, Any]]:
    def build(out: Path) -> dict[str, Any]:
        made.append(out)
        (out / "toy.ko").write_text("ko")
        return {"by": "make"}

    return build


def test_a_kind_that_clean_does_not_know(module: ModuleDir) -> None:
    with pytest.raises(AssertionError):
        ModuleDir("new", module.tc, KERNEL, ("new",), "want", lambda d: True)


def test_it_is_built_once_and_recorded(
    module: ModuleDir, make: Any, made: list[Path]
) -> None:
    assert module.find() is None
    assert module.build(make) == module.shared == module.find()
    assert module.build(make) == module.shared
    assert made == [module.shared]
    meta = json.loads((module.shared / "meta.json").read_text())
    assert meta["by"] == "make" and meta["input_hash"] == "want"
    assert kernel_fit.marks(module.kdir).items() <= meta.items()
    module.build(make, force=True)
    assert made == [module.shared] * 2


@pytest.mark.parametrize("change", ["kernel", "files"])
def test_one_that_no_longer_fits(
    module: ModuleDir, make: Any, made: list[Path], change: str
) -> None:
    module.build(make)
    if change == "kernel":
        kernel_built(module.kdir, generation="g2")
    else:
        (module.shared / "toy.ko").unlink()
    assert module.find() is None
    module.build(make)
    assert made == [module.shared] * 2


def test_a_user_who_has_not_the_kernel(
    module: ModuleDir, make: Any, made: list[Path], owners: Owners
) -> None:
    """They use the owner's, and build their own only without one."""
    owners.me = Owners.USER
    assert module.build(make) == module.user == module.find()
    assert not module.shared.exists()
    owners.me = 0
    assert module.build(make) == module.user
    module.build(make, force=True)
    owners.me = Owners.USER
    assert module.build(make) == module.shared
    assert made == [module.user, module.shared]


@pytest.mark.parametrize("error", [errno.EROFS, errno.EACCES, errno.ENOSPC])
def test_a_store_that_cannot_be_written(
    module: ModuleDir,
    make: Any,
    monkeypatch: pytest.MonkeyPatch,
    error: int,
) -> None:
    mkdir = Path.mkdir

    def refuse(p: Path, *a: Any, **kw: Any) -> None:
        if module.kdir in p.parents:
            raise OSError(error, "no")
        mkdir(p, *a, **kw)

    monkeypatch.setattr(Path, "mkdir", refuse)
    if error == errno.ENOSPC:
        with pytest.raises(OSError, match="no"):
            module.build(make)
    else:
        assert module.build(make) == module.user


def test_a_failed_build_is_no_build(
    module: ModuleDir, make: Any, owners: Owners
) -> None:
    """And what it leaves is the kernel owner's all the same."""
    owners.give_tree(module.kdir, Owners.USER)
    module.build(make)

    def fail(out: Path) -> dict[str, Any]:
        module_dir.unfinish(out)
        (out / "toy.ko").write_text("half")
        (out / "toy.ko").chmod(0o666)
        raise RuntimeError

    with pytest.raises(RuntimeError):
        module.build(fail, force=True)
    assert module.find() is None
    assert owners.of_tree(module.shared.parent) == {Owners.USER}
    assert not (module.shared / "toy.ko").stat().st_mode & 0o022


def test_what_root_builds_in_a_cache_is_that_users(
    module: ModuleDir, make: Any, owners: Owners
) -> None:
    """sudo can keep the HOME of the user who typed it."""
    owners.give_tree(module.kdir, Owners.OTHER)
    module.shared.parent.symlink_to("/nowhere")
    cache = module_dir.user_cache_root()
    cache.mkdir(parents=True, exist_ok=True)
    owners.chown(cache.parent, Owners.USER)
    assert module.build(make) == module.user
    assert owners.of_tree(cache) == {Owners.USER}


def test_clean_goes_through_every_kind(
    tmp_targets: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ltvm_pkg.paths import user_cache_root
    from tests.test_clean_command import _run_prune

    for kind in KINDS:
        gone = user_cache_root() / kind / "rocky9" / "x86_64" / "5.14-gone"
        (gone / "1").mkdir(parents=True)
        (gone / "1" / "a.ko").write_bytes(b"x" * 100)
    capsys.readouterr()
    _run_prune(tmp_targets, user_zfs=True, use_json=True)
    found = json.loads(capsys.readouterr().out)["candidates"]
    assert {c["kind"] for c in found} == {f"user-{kind}" for kind in KINDS}
