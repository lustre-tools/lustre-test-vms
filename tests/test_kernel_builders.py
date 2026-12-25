"""The four kernel builders end to end, with podman and curl stubbed."""

from __future__ import annotations

import copy
import json
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import ltvm_pkg.target_config as cfg
from ltvm_pkg import kernel_build, upstream_kernel
from ltvm_pkg.target_config import TargetConfig
from tests.conftest import _ROCKY9_YAML, _write_targets_yaml
from tests.test_gaps import fake_vmlinux

SOURCES: dict[str, dict[str, Any]] = {
    "srpm": {},
    "suse": {"kernel_suse_source": "https://github.com/SUSE"},
    "deb": {"kernel_deb_source": "linux-source-6.12"},
    "upstream": {"kernel_upstream": {}},
}


class Builder:
    """One kernel source's build.  ``during`` runs while the container
    does, after it read its inputs; ``after_copy`` once vmlinux and
    vmlinuz are out, where the inner scripts go on to the modules."""

    def __init__(self, tc: TargetConfig, lustre_tree: Path) -> None:
        self.tc = tc
        self.lustre_tree = lustre_tree
        self.build_id = b"\x01" * 20
        self.during: Callable[[], object] = lambda: None
        self.after_copy: Callable[[], object] = lambda: None

    def podman(self, cmd: list[str], kernel_out: Path, **kw: object) -> None:
        self.during()
        fake_vmlinux(kernel_out / "vmlinux", self.build_id)
        (kernel_out / "vmlinuz").write_bytes(b"kernel" + self.build_id)
        self.after_copy()
        tree = kernel_out / "build-tree"
        (tree / "include" / "config").mkdir(parents=True, exist_ok=True)
        (tree / "include" / "config" / "kernel.release").write_text("5.14\n")
        (tree / ".config").write_text("CONFIG_X=y\n")
        (kernel_out / "modules").mkdir(exist_ok=True)
        (kernel_out / "modules" / "dummy.ko").write_bytes(b"ko")

    def fail(self, step: str, build_id: bytes) -> None:
        def die() -> None:
            raise subprocess.CalledProcessError(2, "podman")

        good = self.build_id
        self.build_id = build_id
        setattr(self, step, die)
        with pytest.raises(subprocess.CalledProcessError):
            self.build()
        self.build_id = good
        setattr(self, step, lambda: None)

    def build(self, force: bool = True) -> Path:
        meta = kernel_build.build_kernel(self.tc, self.lustre_tree, force=force)
        return self.tc.output_dir / "kernels" / str(meta["kernel_dir"])


@pytest.fixture(params=list(SOURCES))
def builder(
    request: pytest.FixtureRequest, tmp_targets: Path, lustre_tree: Path
) -> Iterator[Builder]:
    data = copy.deepcopy(_ROCKY9_YAML)
    data["targets"]["rocky9"].update(SOURCES[request.param])
    targets = tmp_targets / "targets"
    _write_targets_yaml(targets, data)
    src = tmp_targets / "source"
    src.write_bytes(b"source")
    rel = upstream_kernel.UpstreamRelease("5.14.1", "https://x/linux.tar.xz")
    with (
        patch.object(cfg, "TARGETS_DIR", targets),
        patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
        patch.object(cfg, "TARGETS_YAML", targets / "targets.yaml"),
        patch.object(upstream_kernel, "fetch_releases", return_value=[]),
        patch.object(upstream_kernel, "resolve", return_value=rel),
        patch.object(upstream_kernel, "download_tarball", return_value=src),
        patch.object(
            kernel_build,
            "_resolve_available_srpm",
            side_effect=lambda info, *a: info,
        ),
        patch.object(kernel_build, "download_srpm", return_value=src),
        patch.object(kernel_build, "_download", return_value=src),
        patch.object(kernel_build, "_ensure_kernel_builder"),
        patch.object(kernel_build, "_ccache_volume", return_value="cc"),
        patch.object(kernel_build, "_run_kernel_podman") as podman,
    ):
        b = Builder(TargetConfig("rocky9"), lustre_tree)
        podman.side_effect = b.podman
        yield b


class TestPrebuiltKernel:
    """A kernel laid out from RPMs beside the ones ltvm builds."""

    def _prebuilt(self, own: Path) -> Path:
        rpm = own.with_name(f"{own.name}_lustre.x86_64")
        rpm.mkdir()
        (rpm / "meta.json").write_text(
            '{"kernel_version": "5.14.0-1_lustre.x86_64", "prebuilt": true}'
        )
        return rpm

    def test_it_does_not_make_the_built_kernel_stale(
        self, builder: Builder
    ) -> None:
        self._prebuilt(builder.build())

        def rebuilt() -> None:
            raise AssertionError("the kernel was built again")

        builder.during = rebuilt
        builder.build(force=False)

    @pytest.mark.parametrize("force", [False, True])
    def test_it_is_not_built(self, builder: Builder, force: bool) -> None:
        rpm = self._prebuilt(builder.build())
        before = sorted(rpm.parent.rglob("*"))
        meta = kernel_build.build_kernel(
            builder.tc, builder.lustre_tree, force=force, kernel=rpm.name
        )
        assert meta["kernel_dir"] == rpm.name
        assert meta["kernel_version"] == "5.14.0-1_lustre.x86_64"
        assert sorted(rpm.parent.rglob("*")) == before


class TestOutgoingVmlinux:
    def test_rebuild_keeps_the_old_vmlinux(self, builder: Builder) -> None:
        kdir = builder.build()
        old = (kdir / "vmlinux").read_bytes()
        builder.build_id = b"\x02" * 20
        assert builder.build() == kdir
        assert (kdir / "vmlinux").read_bytes() != old
        kept = kdir / f"vmlinux-{'01' * 20}"
        assert kept.exists()
        assert kept.read_bytes() == old

    def test_identical_rebuild_keeps_no_duplicate(
        self, builder: Builder
    ) -> None:
        builder.build()
        kdir = builder.build()
        assert (kdir / "vmlinux").exists()
        assert list(kdir.glob("vmlinux-*")) == []

    @pytest.mark.parametrize("step", ["during", "after_copy"])
    def test_failed_rebuild_puts_the_vmlinux_back(
        self, builder: Builder, step: str
    ) -> None:
        kdir = builder.build()
        good = (kdir / "vmlinux").read_bytes()
        builder.fail(step, b"\x02" * 20)
        assert (kdir / "vmlinux").exists()
        assert (kdir / "vmlinux").read_bytes() == good
        assert list(kdir.glob("vmlinux-*")) == []
        assert kernel_build._kernel_outputs_complete(kdir)

    def test_retry_after_a_failed_rebuild_keeps_the_good_vmlinux(
        self, builder: Builder
    ) -> None:
        kdir = builder.build()
        good = (kdir / "vmlinux").read_bytes()
        builder.fail("after_copy", b"\x02" * 20)
        builder.build_id = b"\x03" * 20
        builder.build()
        (kept,) = kdir.glob("vmlinux-*")
        assert kept.read_bytes() == good

    def test_only_a_new_vmlinux_prunes_an_older_one(
        self, builder: Builder
    ) -> None:
        kdir = builder.build()
        builder.build_id = b"\x02" * 20
        builder.build()
        first = kdir / f"vmlinux-{'01' * 20}"
        builder.fail("during", b"\x03" * 20)
        assert first.exists()
        builder.build()
        assert first.exists()
        builder.build_id = b"\x03" * 20
        builder.build()
        assert [f.name for f in kdir.glob("vmlinux-*")] == [
            f"vmlinux-{'02' * 20}"
        ]


class TestInputsEditedDuringTheBuild:
    """meta.json records the inputs the build read, not the ones there
    when it ended."""

    def test_kernel_config(self, builder: Builder) -> None:
        kdir = builder.build()
        want = json.loads((kdir / "meta.json").read_text())
        frag = cfg.TARGETS_DIR / "common" / "kernel-config.fragment"
        builder.during = lambda: frag.write_text("CONFIG_EDITED=y\n")
        builder.build()
        got = json.loads((kdir / "meta.json").read_text())
        assert got["input_hash"] == want["input_hash"]
        assert got["input_components"] == want["input_components"]
        # so the next build takes the edit
        builder.during = lambda: None
        builder.build(force=False)
        got = json.loads((kdir / "meta.json").read_text())
        assert got["input_hash"] != want["input_hash"]

    def test_container_a_kernel_is_built_in(self, builder: Builder) -> None:
        want = builder.tc.input_hash("container")
        df = builder.tc.target_dir / "container.Dockerfile"
        builder.during = lambda: df.write_text("FROM edited\n")
        kdir = builder.build()
        got = json.loads((kdir / "meta.json").read_text())
        assert got["container_input_hash"] == want

    def test_infiniband_opt_out(self, builder: Builder) -> None:
        frag = cfg.TARGETS_DIR / "common" / "kernel-config.fragment"
        builder.during = lambda: frag.write_text("CONFIG_INFINIBAND=n\n")
        kdir = builder.build()
        got = json.loads((kdir / "meta.json").read_text())
        assert got["infiniband_opt_out"] is False
