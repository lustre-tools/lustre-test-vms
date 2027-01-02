"""Whether a module built earlier fits its kernel: one answer
(ltvm_pkg.kernel_fit), asked by everything that keeps such a module.

The records here are written out as ltvm wrote them before kernel_fit
existed, as well as by the code under test: artifacts built by an older
ltvm must stay usable.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import os
import subprocess
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import image_build, kernel_fit, shmrdma, timewarp_module
from ltvm_pkg.lustre_build import _hash_file, staging_path
from ltvm_pkg.release_package import snapshot_lustre
from ltvm_pkg.vm_state import VMInfo
from tests.conftest import _make_config, make_fake_ko, mounted_src
from tests.test_gaps import fake_vmlinux

KERNEL = "5.14-rhel9.7"
KVER = "5.14.0-fake"
NOW = datetime.now(timezone.utc)


def kernel_built(
    kdir: Path,
    *,
    generation: str | None = "g1",
    symvers: str = "0x1 a\n",
    config: str = "CONFIG_A=y\n",
    vmlinux: int = 1,
    at: datetime = NOW,
) -> Path:
    """A kernel as its build leaves it; called again, as rebuilt."""
    release = kdir / "build-tree" / "include" / "config" / "kernel.release"
    release.parent.mkdir(parents=True, exist_ok=True)
    release.write_text(KVER + "\n")
    (kdir / "build-tree" / "Module.symvers").write_text(symvers)
    (kdir / "build-tree" / ".config").write_text(config)
    (kdir / "vmlinuz").write_text("z")
    fake_vmlinux(kdir / "vmlinux", bytes([vmlinux]) * 20)
    meta = {
        "input_hash": "k",
        "lustre_target": KERNEL,
        "kernel_version": KVER,
        "built_at": at.isoformat(),
    }
    if generation is not None:
        meta["build_generation"] = generation
    (kdir / "meta.json").write_text(json.dumps(meta))
    return kdir


class TestMismatch:
    @pytest.fixture
    def kdir(self, tmp_path: Path) -> Path:
        return kernel_built(tmp_path / "kernels" / KERNEL)

    @pytest.mark.parametrize(
        "rebuilt, why",
        [
            ({}, None),
            ({"symvers": "0x2 a\n"}, "ABI"),
            ({"config": "CONFIG_A=n\n"}, "config"),
            ({"vmlinux": 2}, "vmlinux"),
            # the contents say more than the generation does
            ({"generation": "g2"}, None),
        ],
    )
    def test_contents(self, kdir: Path, rebuilt: dict, why: str | None) -> None:
        record = kernel_fit.contents(kdir)
        kernel_built(kdir, **rebuilt)
        got = kernel_fit.mismatch(record, kdir)
        assert got is None if why is None else f"Kernel {why} changed" in got

    @pytest.mark.parametrize("gone", ["kernel_config_sha256", "both"])
    def test_a_lustre_of_an_older_ltvm_records_less(
        self, kdir: Path, gone: str
    ) -> None:
        """It fits unless what it does record says otherwise; `strict`
        is for a deploy, which builds it again at once."""
        record = kernel_fit.contents(kdir)
        del record["kernel_config_sha256"]
        if gone == "both":
            del record["kernel_vmlinux_id"]
        assert kernel_fit.mismatch(record, kdir) is None
        assert kernel_fit.mismatch(record, kdir, strict=True)
        kernel_built(kdir, symvers="0x2 a\n")
        assert kernel_fit.mismatch(record, kdir)

    def test_generation(self, kdir: Path) -> None:
        record = kernel_fit.generation(kdir)
        assert record == {"kernel_build_generation": "g1"}
        assert kernel_fit.mismatch(record, kdir) is None
        kernel_built(kdir, generation="g2")
        assert kernel_fit.mismatch(record, kdir)

    def test_inputs(self, kdir: Path) -> None:
        """Another config is no new generation."""
        record = kernel_fit.marks(kdir)
        assert record.items() > kernel_fit.generation(kdir).items()
        assert kernel_fit.mismatch(record, kdir) is None
        meta = json.loads((kdir / "meta.json").read_text())
        meta["input_hash"] = "other"
        (kdir / "meta.json").write_text(json.dumps(meta))
        assert kernel_fit.mismatch(record, kdir)
        old = kernel_fit.generation(kdir)
        assert kernel_fit.mismatch(old, kdir) is None

    def test_an_unmarked_kernel_fits_any_module(self, kdir: Path) -> None:
        kernel_built(kdir, generation=None)
        assert kernel_fit.generation(kdir) == {}
        for record in ({}, {"kernel_build_generation": "g1"}):
            assert kernel_fit.mismatch(record, kdir) is None

    def test_an_unmarked_module(self, kdir: Path) -> None:
        """Against a kernel with the mark it may be from before a
        rebuild, unless its age shows that it is not."""
        assert kernel_fit.mismatch({}, kdir)
        at = NOW.timestamp()
        assert kernel_fit.mismatch({}, kdir, built=at - 1)
        assert kernel_fit.mismatch({}, kdir, built=at + 1) is None

    def test_a_staging_without_a_record(self, kdir: Path) -> None:
        staging = kdir / "lustre-artifacts"
        staging.mkdir()
        assert kernel_fit.staging_mismatch(staging, kdir)
        meta = staging / ".ltvm-staging-meta.json"
        meta.write_text(json.dumps({"kernel_version": KVER}))
        assert kernel_fit.staging_mismatch(staging, kdir)
        meta.write_text(json.dumps(kernel_fit.contents(kdir)))
        assert kernel_fit.staging_mismatch(staging, kdir) is None

    def test_a_staging_by_its_record(self, kdir: Path) -> None:
        record = kernel_fit.contents(kdir)
        assert kernel_fit.staging_mismatch(record, kdir) is None
        assert kernel_fit.staging_mismatch({}, kdir)
        kernel_built(kdir, symvers="0x2 a\n")
        assert kernel_fit.staging_mismatch(record, kdir)


class TestShmrdma:
    @pytest.fixture
    def tc(self, tmp_path: Path) -> MagicMock:
        kdir = kernel_built(tmp_path / "kernels" / KERNEL)
        tc = MagicMock()
        tc.name, tc.container_tag = "rocky9", "tag"
        tc.arch = os.uname().machine
        tc.kernel_output_dir.return_value = kdir
        tc.meta_path.return_value = kdir / "meta.json"
        return tc

    @pytest.fixture
    def builds(self) -> Iterator[list]:
        made: list[Path] = []

        def build(tc, tree, kver, out) -> dict:
            made.append(out)
            (out / "shmrdma.ko").write_bytes(b"ko")
            return {"kernel": kver}

        with patch.object(shmrdma, "_build_kmod_into", side_effect=build):
            yield made

    def _lay_down(self, out: Path, record: dict) -> None:
        out.mkdir(exist_ok=True)
        (out / "shmrdma.ko").write_bytes(b"ko")
        (out / "meta.json").write_text(json.dumps(record))

    def test_it_follows_the_kernels_build_generation(
        self, tc: MagicMock, builds: list
    ) -> None:
        """Only the release and the input hash were recorded, and a new
        generation's kernel has the same ones."""
        shmrdma.build_kmod(tc, None, KVER)
        shmrdma.build_kmod(tc, None, KVER)
        assert len(builds) == 1
        kernel_built(tc.kernel_output_dir(), generation="g2")
        shmrdma.build_kmod(tc, None, KVER)
        shmrdma.build_kmod(tc, None, KVER)
        assert len(builds) == 2

    @pytest.mark.parametrize(
        "generation, kernel_age, rebuilds",
        [
            ("g1", timedelta(days=1), 0),
            (None, timedelta(days=1), 0),
            (None, timedelta(days=-1), 0),
            # the kernel was rebuilt after it
            ("g1", timedelta(days=-1), 1),
        ],
    )
    def test_one_from_an_older_ltvm_stays_in_use(
        self,
        tc: MagicMock,
        builds: list,
        generation: str | None,
        kernel_age: timedelta,
        rebuilds: int,
    ) -> None:
        kdir = kernel_built(
            tc.kernel_output_dir(), generation=generation, at=NOW - kernel_age
        )
        self._lay_down(
            kdir / "shmrdma",
            {"kernel": KVER, "input_hash": shmrdma._kmod_input_hash(KVER, "k")},
        )
        for _ in range(2):
            ko = shmrdma.build_kmod(tc, None, KVER)
            assert ko == kdir / "shmrdma" / "shmrdma.ko"
            # as a build now would leave it
            os.utime(ko, (NOW.timestamp(), NOW.timestamp()))
        assert len(builds) == rebuilds


class TestTimewarp:
    @pytest.fixture
    def vm(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> VMInfo:
        kdir = kernel_built(tmp_path / "kernels" / KERNEL)
        monkeypatch.setattr(
            timewarp_module, "user_cache_root", lambda: tmp_path
        )
        monkeypatch.setattr(
            timewarp_module, "check_podman_machine_macos", lambda: None
        )
        monkeypatch.setattr(
            timewarp_module,
            "TargetConfig",
            lambda _, arch: SimpleNamespace(container_tag="tag"),
        )
        monkeypatch.setattr(
            timewarp_module.release_package,
            "container_image_id",
            lambda _: "id",
        )
        monkeypatch.setattr(
            "ltvm_pkg.cli.build._podman_machine_autostop",
            lambda: contextlib.nullcontext(SimpleNamespace(success=False)),
        )
        self.builds: list[Any] = []

        def run(cmd: list[str], **kw: Any) -> Any:
            self.builds.append(cmd)
            (mounted_src(cmd) / "ltvm_timewarp.ko").write_bytes(
                b"%d" % len(self.builds)
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(
            timewarp_module.module_build, "run_podman_with_cleanup", run
        )
        return VMInfo(
            "v", "", os_id="rocky9", kernel=str(kdir / "vmlinuz"), kver=KVER
        )

    def test_a_rebuild_that_moves_neither_named_file(self, vm: VMInfo) -> None:
        """A patch to a structure, on a kernel without MODVERSIONS.  A
        queue may be about to send the module of the other build."""
        kdir = Path(vm.kernel).parent
        first = timewarp_module.build(vm)
        assert timewarp_module.build(vm) == first and len(self.builds) == 1
        kernel_built(kdir, vmlinux=2)
        second = timewarp_module.build(vm)
        assert second.read_bytes() == b"2" and first.read_bytes() == b"1"
        kernel_built(kdir)
        assert timewarp_module.build(vm) == first
        assert len(self.builds) == 2

    def test_the_name_says_what_it_always_has(self, vm: VMInfo) -> None:
        """Anything else in it would leave every module that is there
        unused."""
        record = {
            "stripped": True,
            "kernel": KVER,
            "kernel_build_generation": "g1",
            **kernel_fit.contents(Path(vm.kernel).parent),
        }
        digest = hashlib.sha256()
        for f in timewarp_module.FILES:
            digest.update((timewarp_module.SRC / f).read_bytes())
        digest.update(json.dumps(record, sort_keys=True).encode())
        assert timewarp_module.build(vm).parent.name == digest.hexdigest()

    def test_one_from_an_older_ltvm_is_built_once_more(
        self, vm: VMInfo
    ) -> None:
        """Nothing tells which build of the kernel it was made for."""
        tree = Path(vm.kernel).parent / "build-tree"
        digest = hashlib.sha256()
        for path in [
            tree / ".config",
            tree / "Module.symvers",
            *(timewarp_module.SRC / f for f in timewarp_module.FILES),
        ]:
            digest.update(path.read_bytes())
        digest.update(vm.kver.encode())
        old = (
            timewarp_module.user_cache_root() / "timewarp" / digest.hexdigest()
        )
        old.mkdir(parents=True)
        (old / "ltvm_timewarp.ko").write_bytes(b"old")
        for _ in range(2):
            assert timewarp_module.build(vm).read_bytes() == b"1"
        assert len(self.builds) == 1


class TestLustreStaging:
    """What an older ltvm recorded: Module.symvers, and no .config or
    vmlinux."""

    def _staging(self, tmp_path: Path, kdir: Path) -> Path:
        tree = tmp_path / "tree"
        staging = staging_path(tree, "rocky9", arch="x86_64", kernel=kdir.name)
        mods = staging / "lib" / "modules" / KVER / "extra"
        mods.mkdir(parents=True)
        (mods / "lustre.ko").write_bytes(
            make_fake_ko({"vermagic": f"{KVER} SMP mod_unload"})
        )
        (staging / ".ltvm-staging-meta.json").write_text(
            json.dumps(
                {
                    "kernel_version": KVER,
                    "module_symvers_sha256": _hash_file(
                        kdir / "build-tree" / "Module.symvers"
                    ),
                    "lustre_modules_sha256": "c0ffee",
                }
            )
        )
        return tree

    def test_an_image_takes_only_a_staging_that_fits(
        self, tmp_targets: Path, tmp_path: Path
    ) -> None:
        """Only the vmlinux was compared, and a staging that recorded
        none passed, whatever its Module.symvers."""
        tc = _make_config(tmp_targets)
        kdir = kernel_built(tc.kernel_output_dir(KERNEL))
        tree = self._staging(tmp_path, kdir)

        class PastTheCheck(Exception):
            pass

        def build() -> None:
            image_build.build_image(
                tc, force=True, kernel=KERNEL, with_lustre=tree
            )

        with (
            patch.object(image_build, "_check_mke2fs"),
            patch.object(
                image_build, "_build_base_layers", side_effect=PastTheCheck
            ),
        ):
            with pytest.raises(PastTheCheck):
                build()
            kernel_built(kdir, symvers="0x2 a\n")
            with pytest.raises(
                FileNotFoundError, match="another build of this kernel"
            ):
                build()

    def test_a_snapshot_takes_only_a_staging_that_fits(
        self, tmp_path: Path
    ) -> None:
        """The release in the modules' vermagic is the same."""
        out = tmp_path / "out"
        kdir = kernel_built(out / "kernels" / KERNEL)
        tree = self._staging(tmp_path, kdir)
        (tree / ".git").mkdir()
        with patch("ltvm_pkg.release_package._lustre_commit", lambda _: "c"):
            snapshot_lustre(tree, out, "rocky9", kernel=KERNEL)
            kernel_built(kdir, symvers="0x2 a\n")
            with pytest.raises(
                ValueError, match="another build of this kernel"
            ):
                snapshot_lustre(tree, out, "rocky9", kernel=KERNEL)


def test_nothing_else_compares_these_records() -> None:
    """Each name below is what a module recorded of its kernel.  A file
    added here either writes one or reads it for another question, which
    its comment names; "does it fit?" is kernel_fit's."""
    allowed = {
        "kernel_build_generation": {"kernel_fit.py"},
        "kernel_input_hash": {"kernel_fit.py"},
        "kernel_config_sha256": {
            "kernel_fit.py",
            "lustre_build.py",  # writes it
        },
        "kernel_vmlinux_id": {
            "kernel_fit.py",
            "lustre_build.py",  # writes it
            "deploy.py",  # against the kernel a VM is running
            "setup_archive.py",  # carries it in an archive
        },
        "module_symvers_sha256": {
            "kernel_fit.py",
            "lustre_build.py",  # writes it
            "image_build.py",  # an input of the image's hash
        },
    }
    found: dict[str, set[str]] = {name: set() for name in allowed}
    pkg = Path(kernel_fit.__file__).parent
    for path in pkg.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Constant) and node.value in allowed:
                found[node.value].add(str(path.relative_to(pkg)))
    assert found == allowed
