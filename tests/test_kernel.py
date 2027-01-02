"""Tests for ltvm_pkg/kernel_build.py -- target parsing and file resolution."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import kernel_build, target_config
from ltvm_pkg.kernel_build import (
    SrpmNotFoundError,
    _build_config_fragment,
    _build_config_overlay,
    _ensure_container_image,
    _list_lustre_kernel_targets,
    _lustre_target_family,
    _run_kernel_podman,
    _shell_var,
    _srpm_fallback_urls,
    _stage_config_inputs,
    apply_srpm_override,
    diagnose_srpm_not_found,
    download_srpm,
    infiniband_opt_out,
    kernel_status,
    parse_lustre_target,
    resolve_lustre_files,
)
from ltvm_pkg.target_config import HASH_SCHEME, TargetConfig
from tests.conftest import (
    _ROCKY9_YAML,
    _make_config,
    _make_kernel_outputs,
    _write_targets_yaml,
)
from tests.fake_curl import fake_curl
from tests.host_marks import needs_gnu_sed

_ROCKY9_SRPM_URL = (
    "https://dl.rockylinux.org/pub/rocky/9/BaseOS/source/tree/Packages/k"
)


class TestShellVar:
    def test_simple_assignment(self) -> None:
        assert _shell_var("FOO=bar", "FOO") == "bar"

    def test_quoted_assignment(self) -> None:
        assert _shell_var('FOO="bar"', "FOO") == "bar"

    def test_single_quoted(self) -> None:
        assert _shell_var("FOO='bar'", "FOO") == "bar"

    def test_multiline(self) -> None:
        text = "AAA=111\nBBB=222\nCCC=333"
        assert _shell_var(text, "AAA") == "111"
        assert _shell_var(text, "BBB") == "222"
        assert _shell_var(text, "CCC") == "333"

    def test_missing_var(self) -> None:
        assert _shell_var("FOO=bar", "BAZ") is None

    def test_empty_text(self) -> None:
        assert _shell_var("", "FOO") is None

    def test_comment_lines_ignored(self) -> None:
        text = "# comment\nFOO=bar"
        assert _shell_var(text, "FOO") == "bar"

    def test_value_with_dots(self) -> None:
        assert _shell_var("lnxmaj=5.14.0", "lnxmaj") == "5.14.0"

    def test_value_with_dashes(self) -> None:
        text = "lnxrel=503.26.1.el9_7"
        assert _shell_var(text, "lnxrel") == "503.26.1.el9_7"

    def test_strips_whitespace(self) -> None:
        assert _shell_var("FOO=bar   ", "FOO") == "bar"

    def test_resolves_shell_expansions(self) -> None:
        """Variables with ${} expansions are resolved from the same file."""
        text = 'lnxmaj="5.14.0"\nlnxrel="611.el9"\nSRPM="kernel-${lnxmaj}-${lnxrel}.src.rpm"'
        assert _shell_var(text, "SRPM") == "kernel-5.14.0-611.el9.src.rpm"

    def test_unresolvable_expansion_kept(self) -> None:
        """Expansions referencing undefined vars are kept as-is."""
        text = 'SRPM="kernel-${lnxmaj}-${lnxrel}.src.rpm"'
        assert _shell_var(text, "SRPM") == "kernel-${lnxmaj}-${lnxrel}.src.rpm"


class TestParseLustreTarget:
    def test_parses_target_file(self, lustre_tree: Path) -> None:
        result = parse_lustre_target(lustre_tree, "5.14-rhel9.7")
        assert result["lnxmaj"] == "5.14.0"
        assert result["lnxrel"] == "503.26.1.el9_7"
        assert result["srpm"] == "kernel-5.14.0-503.26.1.el9_7.src.rpm"
        assert result["series"] == "5.14-rhel9.7.series"

    def test_missing_target_file(self, lustre_tree: Path) -> None:
        with pytest.raises(FileNotFoundError, match="not found"):
            parse_lustre_target(lustre_tree, "nonexistent")

    def test_missing_lnxmaj(self, lustre_tree: Path) -> None:
        tf = lustre_tree / "lustre/kernel_patches/targets/bad.target"
        tf.write_text("SERIES=bad.series\n")
        with pytest.raises(ValueError, match="Cannot parse"):
            parse_lustre_target(lustre_tree, "bad")

    def test_default_series(self, lustre_tree: Path) -> None:
        """When SERIES is not set, defaults to <target>.series."""
        tf = lustre_tree / "lustre/kernel_patches/targets/noseries.target"
        tf.write_text("lnxmaj=5.14.0\nlnxrel=100.el9\n")
        result = parse_lustre_target(lustre_tree, "noseries")
        assert result["series"] == "noseries.series"


class TestResolveLustreFiles:
    def test_resolves_all_files(self, lustre_tree: Path) -> None:
        target_info = parse_lustre_target(lustre_tree, "5.14-rhel9.7")
        files = resolve_lustre_files(lustre_tree, "5.14-rhel9.7", target_info)

        assert files["config"].exists()
        assert "x86_64.config" in files["config"].name
        assert files["series_file"].exists()
        assert len(files["patches"]) == 2
        for p in files["patches"]:
            assert p.exists()
            assert p.suffix == ".patch"

    def test_missing_config_returns_none(self, lustre_tree: Path) -> None:
        # No Lustre-provided config for this target -- config is None
        # so the build path can extract it from the SRPM instead.
        # Use the series the fixture ships: this test is about config
        # resolution, and a missing series is now its own hard error.
        target_info = {
            "lnxmaj": "6.0.0",
            "lnxrel": "1.el9",
            "series": "5.14-rhel9.7.series",
        }
        files = resolve_lustre_files(lustre_tree, "fake-target", target_info)
        assert files["config"] is None

    def test_missing_patch(self, lustre_tree: Path) -> None:
        """Series references a patch that doesn't exist."""
        series = (
            lustre_tree / "lustre/kernel_patches/series/5.14-rhel9.7.series"
        )
        series.write_text("patch1.patch\nmissing.patch\n")

        target_info = parse_lustre_target(lustre_tree, "5.14-rhel9.7")
        with pytest.raises(FileNotFoundError, match="Patch not found"):
            resolve_lustre_files(lustre_tree, "5.14-rhel9.7", target_info)

    def test_empty_series(self, lustre_tree: Path) -> None:
        """Empty series file means no patches."""
        series = (
            lustre_tree / "lustre/kernel_patches/series/5.14-rhel9.7.series"
        )
        series.write_text("")

        target_info = parse_lustre_target(lustre_tree, "5.14-rhel9.7")
        files = resolve_lustre_files(lustre_tree, "5.14-rhel9.7", target_info)
        assert files["patches"] == []

    def test_series_with_comments(self, lustre_tree: Path) -> None:
        """Comments and blank lines in series are skipped."""
        series = (
            lustre_tree / "lustre/kernel_patches/series/5.14-rhel9.7.series"
        )
        series.write_text(
            "# This is a comment\n\npatch1.patch\n\n# another\npatch2.patch\n"
        )

        target_info = parse_lustre_target(lustre_tree, "5.14-rhel9.7")
        files = resolve_lustre_files(lustre_tree, "5.14-rhel9.7", target_info)
        assert len(files["patches"]) == 2

    def test_nonexistent_series_file_raises(self, lustre_tree: Path) -> None:
        """A declared-but-missing series file must fail loud.

        Returning patches=[] let the build finish and produce an
        *unpatched* kernel that ltvm then recorded as a good Lustre
        server kernel -- no ldiskfs patches, and with no matching
        kernel_configs/ entry it fell back to the stock SRPM config
        too.  Several .target.in files in a real tree still name series
        files Lustre has deleted, so this is reachable.
        """
        target_info = {
            "lnxmaj": "5.14.0",
            "lnxrel": "503.26.1.el9_7",
            "series": "nonexistent.series",
        }
        configs = lustre_tree / "lustre/kernel_patches/kernel_configs"
        (configs / "kernel-5.14.0-5.14-rhel9.7-x86_64.config").touch()

        with pytest.raises(FileNotFoundError, match="unpatched"):
            resolve_lustre_files(lustre_tree, "5.14-rhel9.7", target_info)


# ------------------------------------------------------------------
# TestDownloadSrpm
# ------------------------------------------------------------------


class TestDownloadSrpm:
    def test_cached_file_returned_without_a_download(
        self, tmp_path: Path
    ) -> None:
        srpm = "kernel-5.14.0-503.26.1.el9_7.src.rpm"
        cached = tmp_path / srpm
        cached.write_bytes(b"\xed\xab\xee\xdb rpm payload")
        with fake_curl(b"new") as cmds:
            result = download_srpm(srpm, tmp_path, _ROCKY9_SRPM_URL)
        assert result == cached
        assert cmds == []

    def test_zero_length_cache_is_rediscarded_and_refetched(
        self, tmp_path: Path
    ) -> None:
        """A truncated cached SRPM must not be reused.

        A 0-byte kernel-*.src.rpm (disk full, killed download) was
        returned forever and failed opaquely inside the container at
        `rpm2cpio | cpio`, surfacing as the unrelated-looking
        "No linux source tarball in SRPM".
        """
        srpm = "kernel-5.14.0-503.26.1.el9_7.src.rpm"
        cached = tmp_path / srpm
        cached.touch()
        with fake_curl(b"\xed\xab\xee\xdb rpm payload"):
            result = download_srpm(srpm, tmp_path, _ROCKY9_SRPM_URL)
        assert result == cached
        assert cached.stat().st_size > 0

    def test_missing_file_calls_curl(self, tmp_path: Path) -> None:
        srpm = "kernel-5.14.0-503.26.1.el9_7.src.rpm"
        cache_dir = tmp_path / "cache" / "nested"
        with fake_curl(b"fake srpm") as cmds:
            result = download_srpm(srpm, cache_dir, _ROCKY9_SRPM_URL)
        assert result == cache_dir / srpm
        (cmd,) = cmds
        assert cmd[-1] == f"{_ROCKY9_SRPM_URL}/{srpm}"
        # curl writes to a .partial tmpfile that gets renamed to the
        # final cached path on success.
        assert cmd[cmd.index("-o") + 1].endswith(".partial")

    def test_404_falls_back_to_vault(self, tmp_path: Path) -> None:
        srpm = "kernel-5.14.0-503.40.1.el9_5.src.rpm"
        _, vault, *_ = [
            f"{_ROCKY9_SRPM_URL}/{srpm}",
            *_srpm_fallback_urls(_ROCKY9_SRPM_URL, srpm),
        ]
        assert "/vault/rocky/9.5/" in vault
        with fake_curl({vault: b"fake srpm"}) as cmds:
            download_srpm(srpm, tmp_path, _ROCKY9_SRPM_URL)
        calls = [cmd[-1] for cmd in cmds]
        assert len(calls) == 2
        assert "/pub/rocky/9/" in calls[0]
        assert calls[1] == vault


class TestSrpmFallbackUrls:
    _PUB = "https://dl.rockylinux.org/pub/rocky/9/BaseOS/source/tree/Packages/k"

    def test_rocky_pub_to_vault(self) -> None:
        urls = _srpm_fallback_urls(
            self._PUB, "kernel-5.14.0-503.40.1.el9_5.src.rpm"
        )
        # Letter-dir layout first (modern vaults), then the flat
        # pre-8.5 layout with the single-letter Packages/<x>/ stripped.
        assert urls == [
            "https://dl.rockylinux.org/vault/rocky/9.5/BaseOS/source/tree/Packages/k/kernel-5.14.0-503.40.1.el9_5.src.rpm",
            "https://dl.rockylinux.org/vault/rocky/9.5/BaseOS/source/tree/Packages/kernel-5.14.0-503.40.1.el9_5.src.rpm",
        ]

    def test_flat_layout_variant_for_old_vaults(self) -> None:
        """vault/rocky/8.4 predates the letter-dir layout: the flat
        Packages/ URL must be among the candidates or 4.18-rhel8.4
        can never be downloaded."""
        urls = _srpm_fallback_urls(
            "https://dl.rockylinux.org/pub/rocky/8/BaseOS/source/tree/Packages/k",
            "kernel-4.18.0-305.25.1.el8_4.src.rpm",
        )
        assert (
            "https://dl.rockylinux.org/vault/rocky/8.4/BaseOS/source/tree/Packages/kernel-4.18.0-305.25.1.el8_4.src.rpm"
            in urls
        )

    def test_non_rocky_url_no_fallback(self) -> None:
        assert (
            _srpm_fallback_urls("https://example.com/srpms", "kernel-x.src.rpm")
            == []
        )

    def test_non_el_srpm_no_fallback(self) -> None:
        assert _srpm_fallback_urls(self._PUB, "kernel-something.src.rpm") == []

    def test_el_major_mismatch_no_fallback(self) -> None:
        assert (
            _srpm_fallback_urls(
                self._PUB, "kernel-4.18.0-553.89.1.el8_10.src.rpm"
            )
            == []
        )


# ------------------------------------------------------------------
# SRPM-not-found diagnostics
# ------------------------------------------------------------------


class TestLustreTargetFamily:
    def test_rhel9(self) -> None:
        assert _lustre_target_family("5.14-rhel9.7") == "rhel9"

    def test_rhel8_double_digit_minor(self) -> None:
        assert _lustre_target_family("4.18-rhel8.10") == "rhel8"

    def test_non_matching(self) -> None:
        assert _lustre_target_family("random") is None


class TestListLustreKernelTargets:
    def test_picks_matching_family_only(self, tmp_path: Path) -> None:
        td = tmp_path / "lustre" / "kernel_patches" / "targets"
        td.mkdir(parents=True)
        for n in (
            "5.14-rhel9.0",
            "5.14-rhel9.5",
            "5.14-rhel9.7",
            "4.18-rhel8.10",
            "3.10-rhel7.9",
        ):
            (td / f"{n}.target.in").write_text("")
        out = _list_lustre_kernel_targets(tmp_path, "rhel9")
        assert out == ["5.14-rhel9.0", "5.14-rhel9.5", "5.14-rhel9.7"]

    def test_natural_sort_of_minor(self, tmp_path: Path) -> None:
        td = tmp_path / "lustre" / "kernel_patches" / "targets"
        td.mkdir(parents=True)
        for n in ("4.18-rhel8.2", "4.18-rhel8.10", "4.18-rhel8.1"):
            (td / f"{n}.target.in").write_text("")
        out = _list_lustre_kernel_targets(tmp_path, "rhel8")
        assert out == ["4.18-rhel8.1", "4.18-rhel8.2", "4.18-rhel8.10"]

    def test_missing_dir_returns_empty(self, tmp_path: Path) -> None:
        assert _list_lustre_kernel_targets(tmp_path, "rhel9") == []


class TestDiagnoseSrpmNotFound:
    _PUB = "https://dl.rockylinux.org/pub/rocky/9/BaseOS/source/tree/Packages/k"
    _SRPM = "kernel-5.14.0-611.42.1.el9_7.src.rpm"

    def _lustre_tree_with_rhel9(self, tmp_path: Path) -> Path:
        td = tmp_path / "lustre" / "kernel_patches" / "targets"
        td.mkdir(parents=True)
        for n in (
            "5.14-rhel9.0",
            "5.14-rhel9.1",
            "5.14-rhel9.2",
            "5.14-rhel9.3",
            "5.14-rhel9.4",
            "5.14-rhel9.5",
            "5.14-rhel9.6",
            "5.14-rhel9.7",
        ):
            (td / f"{n}.target.in").write_text("")
        return tmp_path

    def test_all_404_plus_index_probe(self, tmp_path: Path) -> None:
        lt = self._lustre_tree_with_rhel9(tmp_path)

        def fake_404(url: str, timeout: float = 5.0) -> bool:
            return True

        def fake_probe(parent: str, srpm: str, timeout: float = 5.0) -> str:
            return "kernel-5.14.0-611.13.1.el9_7.src.rpm"

        with (
            patch(
                "ltvm_pkg.kernel_build._url_returns_404", side_effect=fake_404
            ),
            patch(
                "ltvm_pkg.kernel_build._probe_latest_rocky_srpm",
                side_effect=fake_probe,
            ),
        ):
            err = diagnose_srpm_not_found(
                self._SRPM, self._PUB, "rocky9", "5.14-rhel9.7", lt
            )

        assert isinstance(err, SrpmNotFoundError)
        msg = str(err)
        assert self._SRPM in msg
        assert "kernel-5.14.0-611.13.1.el9_7.src.rpm" in msg
        assert "--kernel 5.14-rhel9.6" in msg
        assert "5.14-rhel9.0" in msg
        assert "5.14-rhel9.7" in msg
        assert "Available Lustre rhel9 targets:" in msg

    def test_offline_skips_probe_but_still_lists_targets(
        self, tmp_path: Path
    ) -> None:
        lt = self._lustre_tree_with_rhel9(tmp_path)

        with (
            patch(
                "ltvm_pkg.kernel_build._url_returns_404",
                return_value=None,
            ),
            patch(
                "ltvm_pkg.kernel_build._probe_latest_rocky_srpm"
            ) as mock_probe,
        ):
            err = diagnose_srpm_not_found(
                self._SRPM, self._PUB, "rocky9", "5.14-rhel9.7", lt
            )

        mock_probe.assert_not_called()
        assert isinstance(err, SrpmNotFoundError)
        msg = str(err)
        assert "could not be probed" in msg or "offline" in msg
        assert "5.14-rhel9.5" in msg

    def test_non_404_returns_none(self, tmp_path: Path) -> None:
        lt = self._lustre_tree_with_rhel9(tmp_path)
        with patch(
            "ltvm_pkg.kernel_build._url_returns_404", return_value=False
        ):
            err = diagnose_srpm_not_found(
                self._SRPM, self._PUB, "rocky9", "5.14-rhel9.7", lt
            )
        assert err is None


# ------------------------------------------------------------------
# TestEnsureContainerImage
# ------------------------------------------------------------------


class TestEnsureContainerImage:
    def _make_target_config(self, tmp_path: Path) -> MagicMock:
        target_dir = tmp_path / "targets" / "rocky9"
        target_dir.mkdir(parents=True)
        (target_dir / "container.Dockerfile").write_text("FROM rockylinux:9\n")
        cfg = MagicMock()
        cfg.name = "rocky9"
        cfg.arch = "x86_64"
        cfg.target_dir = target_dir
        cfg.container_tag = "ltvm-build-rocky9"
        cfg.variant_name = "base"
        return cfg

    def test_returns_correct_tag(self, tmp_path: Path) -> None:
        cfg = self._make_target_config(tmp_path)
        with patch("ltvm_pkg.kernel_build.subprocess.run"):
            tag = _ensure_container_image(cfg)
        assert tag == "ltvm-build-rocky9"

    def test_calls_podman_build(self, tmp_path: Path) -> None:
        cfg = self._make_target_config(tmp_path)
        with patch("ltvm_pkg.kernel_build.subprocess.run") as mock_run:
            _ensure_container_image(cfg)
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert cmd[0] == "podman"
        assert "build" in cmd

    def test_podman_build_uses_tag(self, tmp_path: Path) -> None:
        cfg = self._make_target_config(tmp_path)
        with patch("ltvm_pkg.kernel_build.subprocess.run") as mock_run:
            _ensure_container_image(cfg)
        cmd = mock_run.call_args[0][0]
        assert "ltvm-build-rocky9" in cmd

    def test_podman_build_uses_dockerfile(self, tmp_path: Path) -> None:
        cfg = self._make_target_config(tmp_path)
        dockerfile = str(cfg.target_dir / "container.Dockerfile")
        with patch("ltvm_pkg.kernel_build.subprocess.run") as mock_run:
            _ensure_container_image(cfg)
        cmd = mock_run.call_args[0][0]
        assert dockerfile in cmd

    def test_drops_the_image_a_rebuild_replaced(self, tmp_path: Path) -> None:
        cfg = self._make_target_config(tmp_path)
        superseded = MagicMock()
        with (
            patch("ltvm_pkg.kernel_build.subprocess.run"),
            patch("ltvm_pkg.kernel_build.Superseded", return_value=superseded),
        ):
            _ensure_container_image(cfg)
        superseded.note.assert_called_once_with("ltvm-build-rocky9")
        superseded.drop.assert_called_once_with()

    def test_failed_build_drops_nothing(self, tmp_path: Path) -> None:
        cfg = self._make_target_config(tmp_path)
        superseded = MagicMock()
        with (
            patch(
                "ltvm_pkg.kernel_build.subprocess.run",
                side_effect=subprocess.CalledProcessError(1, "podman"),
            ),
            patch("ltvm_pkg.kernel_build.Superseded", return_value=superseded),
            pytest.raises(subprocess.CalledProcessError),
        ):
            _ensure_container_image(cfg)
        superseded.drop.assert_not_called()

    def _platform_after(self, cmd: list[str]) -> str:
        assert "--platform" in cmd
        return cmd[cmd.index("--platform") + 1]

    def test_native_build_uses_host_platform(self, tmp_path: Path) -> None:
        """host == target: --platform resolves to the host arch (no
        emulation)."""
        cfg = self._make_target_config(tmp_path)
        cfg.arch = "x86_64"
        with (
            patch("ltvm_pkg.kernel_build.subprocess.run") as mock_run,
            patch(
                "ltvm_pkg.cross_compile.platform.machine",
                return_value="x86_64",
            ),
        ):
            _ensure_container_image(cfg)
        assert self._platform_after(mock_run.call_args[0][0]) == "linux/amd64"

    def test_cross_build_picks_host_not_target_platform(
        self, tmp_path: Path
    ) -> None:
        """The core bead-s3f invariant: on a cross host, --platform
        MUST be the host's platform so the container runs natively.
        Forcing target arch here is what caused emulation to kick in
        and silently bypassed the cross-compile code path."""
        cfg = self._make_target_config(tmp_path)
        cfg.arch = "x86_64"  # target
        with (
            patch("ltvm_pkg.kernel_build.subprocess.run") as mock_run,
            patch(
                "ltvm_pkg.cross_compile.platform.machine",
                return_value="aarch64",  # host
            ),
        ):
            _ensure_container_image(cfg)
        plat = self._platform_after(mock_run.call_args[0][0])
        assert plat == "linux/arm64", (
            "cross build on aarch64 host targeting x86_64 must run the "
            "container as linux/arm64 (host-native), NOT linux/amd64 "
            "(target/emulated) -- otherwise cross-compile-env.sh sees "
            "HOST_ARCH == TARGET_ARCH and never sets CROSSING=1"
        )

    def test_reverse_cross_build_picks_host(self, tmp_path: Path) -> None:
        """Symmetric case: x86_64 host targeting aarch64."""
        cfg = self._make_target_config(tmp_path)
        cfg.arch = "aarch64"  # target
        with (
            patch("ltvm_pkg.kernel_build.subprocess.run") as mock_run,
            patch(
                "ltvm_pkg.cross_compile.platform.machine",
                return_value="x86_64",  # host
            ),
        ):
            _ensure_container_image(cfg)
        plat = self._platform_after(mock_run.call_args[0][0])
        assert plat == "linux/amd64"


# ------------------------------------------------------------------
# TestBuildConfigFragment
# ------------------------------------------------------------------


class TestBuildConfigFragment:
    @pytest.mark.parametrize(
        "target",
        [
            "mainline",
            "ubuntu2204",
            "ubuntu2404",
            "ubuntu2604",
            "ubuntu2604-server",
        ],
    )
    def test_whpx_timers_and_balloon_in_defconfig_targets(
        self, target: str
    ) -> None:
        cfg = TargetConfig(target, arch="x86_64")
        fragment = _build_config_fragment(cfg).splitlines()
        assert "CONFIG_HYPERVISOR_GUEST=y" in fragment
        assert "CONFIG_HYPERV=y" in fragment
        assert "CONFIG_VIRTIO_BALLOON=m" in fragment

    def test_contains_common_fragment(self, tmp_targets: Path) -> None:
        cfg = _make_config(tmp_targets)
        frag = _build_config_fragment(cfg)
        assert "CONFIG_VIRTIO=y" in frag
        assert "CONFIG_9P_FS=y" in frag

    def test_contains_target_overrides(self, tmp_targets: Path) -> None:
        cfg = _make_config(tmp_targets)
        frag = _build_config_fragment(cfg)
        # targets.yaml has CONFIG_XEN_PVH=y in kernels.config
        assert "CONFIG_XEN_PVH=y" in frag

    def test_ends_with_newline(self, tmp_targets: Path) -> None:
        cfg = _make_config(tmp_targets)
        frag = _build_config_fragment(cfg)
        assert frag.endswith("\n")

    def test_no_common_fragment_still_returns_overrides(
        self, tmp_targets: Path
    ) -> None:
        common_frag = (
            tmp_targets / "targets" / "common" / "kernel-config.fragment"
        )
        common_frag.unlink()
        cfg = _make_config(tmp_targets)
        frag = _build_config_fragment(cfg)
        assert "CONFIG_XEN_PVH=y" in frag
        assert "CONFIG_VIRTIO=y" not in frag


def _with_kernel_config(tmp_targets: Path, config: dict) -> None:
    data = copy.deepcopy(_ROCKY9_YAML)
    data["targets"]["rocky9"]["kernels"]["config"] = config
    _write_targets_yaml(tmp_targets / "targets", data)


class TestBuildConfigOverlay:
    @pytest.fixture(autouse=True)
    def _overlay(self, tmp_targets: Path) -> None:
        (
            tmp_targets / "targets" / "common" / "kernel-config.overlay"
        ).write_text(
            "# comment\nCONFIG_INFINIBAND=m\nCONFIG_DRM=n\n"
            "CONFIG_VIRTIO=m\nCONFIG_SOUND=n\n"
        )

    def test_overlay_without_the_forced_symbols(
        self, tmp_targets: Path
    ) -> None:
        # CONFIG_VIRTIO is in the forced common fragment, which wins.
        cfg = _make_config(tmp_targets)
        assert _build_config_overlay(cfg) == (
            "CONFIG_INFINIBAND=m\nCONFIG_DRM=n\nCONFIG_SOUND=n\n"
        )

    def test_target_override_moves_the_symbol_to_the_fragment(
        self, tmp_targets: Path
    ) -> None:
        _with_kernel_config(tmp_targets, {"CONFIG_DRM": "m"})
        cfg = _make_config(tmp_targets)
        assert "CONFIG_DRM" not in _build_config_overlay(cfg)
        assert "CONFIG_DRM=m" in _build_config_fragment(cfg)

    def test_null_whites_out_overlay_and_fragment(
        self, tmp_targets: Path
    ) -> None:
        _with_kernel_config(
            tmp_targets, {"CONFIG_SOUND": None, "CONFIG_9P_FS": None}
        )
        cfg = _make_config(tmp_targets)
        assert cfg.kernel_config_whiteouts == {"CONFIG_SOUND", "CONFIG_9P_FS"}
        assert "CONFIG_SOUND" not in cfg.kernel_config_overrides
        assert "CONFIG_SOUND" not in _build_config_overlay(cfg)
        frag = _build_config_fragment(cfg)
        assert "CONFIG_9P_FS" not in frag
        assert "None" not in frag

    def test_no_overlay_file(self, tmp_targets: Path) -> None:
        (tmp_targets / "targets" / "common" / "kernel-config.overlay").unlink()
        assert _build_config_overlay(_make_config(tmp_targets)) == ""


class TestInfinibandOptOut:
    """meta.json's infiniband_opt_out: the target turned IB off on
    purpose, so the Lustre build may configure --with-o2ib=no."""

    def test_default_target_does_not_opt_out(self, tmp_targets: Path) -> None:
        assert infiniband_opt_out(_make_config(tmp_targets)) is False

    @pytest.mark.parametrize(
        "config",
        [
            {"CONFIG_INFINIBAND": "n"},
            {"CONFIG_INFINIBAND": False},
            {"CONFIG_INFINIBAND_ADDR_TRANS": "n"},
            {"CONFIG_INFINIBAND": None},
        ],
    )
    def test_target_turns_it_off(self, tmp_targets: Path, config: dict) -> None:
        _with_kernel_config(tmp_targets, config)
        assert infiniband_opt_out(_make_config(tmp_targets)) is True

    def test_target_turning_it_on_is_not_an_opt_out(
        self, tmp_targets: Path
    ) -> None:
        _with_kernel_config(tmp_targets, {"CONFIG_INFINIBAND": "m"})
        assert infiniband_opt_out(_make_config(tmp_targets)) is False

    def test_shared_fragment_not_set(self, tmp_targets: Path) -> None:
        frag = tmp_targets / "targets" / "common" / "kernel-config.fragment"
        frag.write_text(frag.read_text() + "# CONFIG_INFINIBAND is not set\n")
        assert infiniband_opt_out(_make_config(tmp_targets)) is True


class TestOverlayHelper:
    """targets/common/kernel-config-overlay.sh, against a scratch .config."""

    def _run(self, tmp_path: Path, steps: str) -> str:
        helper = (
            Path(__file__).parent.parent
            / "targets"
            / "common"
            / "kernel-config-overlay.sh"
        ).read_text()
        helper = helper.replace(
            "/input/staging/config.overlay", str(tmp_path / "overlay")
        ).replace("/output/", f"{tmp_path}/")
        (tmp_path / "helper.sh").write_text(helper)
        r = subprocess.run(
            ["bash", "-c", f"set -euo pipefail; source helper.sh; {steps}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        return r.stdout

    @needs_gnu_sed
    def test_apply_then_report_what_did_not_stick(self, tmp_path: Path) -> None:
        (tmp_path / ".config").write_text(
            "CONFIG_DRM=y\n# CONFIG_INFINIBAND is not set\nCONFIG_SOUND=m\n"
        )
        (tmp_path / "overlay").write_text(
            "CONFIG_INFINIBAND=m\nCONFIG_DRM=n\nCONFIG_SOUND=n\n"
        )
        self._run(tmp_path, "overlay_apply")
        config = (tmp_path / ".config").read_text().splitlines()
        assert sorted(config) == [
            "CONFIG_DRM=n",
            "CONFIG_INFINIBAND=m",
            "CONFIG_SOUND=n",
        ]
        # As olddefconfig would leave it: DRM selected back on, SOUND
        # written as unset.
        (tmp_path / ".config").write_text(
            "CONFIG_DRM=y\nCONFIG_INFINIBAND=m\n# CONFIG_SOUND is not set\n"
        )
        out = self._run(tmp_path, "overlay_report")
        assert "2 of 3 taken" in out
        assert (tmp_path / "config-overlay-missed").read_text() == (
            "CONFIG_DRM=n (got y)\n"
        )

    @needs_gnu_sed
    def test_empty_overlay_leaves_an_empty_report(self, tmp_path: Path) -> None:
        (tmp_path / ".config").write_text("CONFIG_DRM=y\n")
        (tmp_path / "overlay").write_text("")
        (tmp_path / "config-overlay-missed").write_text("stale\n")
        self._run(tmp_path, "overlay_apply; overlay_report")
        assert (tmp_path / ".config").read_text() == "CONFIG_DRM=y\n"
        assert (tmp_path / "config-overlay-missed").read_text() == ""


class TestModulesTrim:
    """targets/common/kernel-modules-trim.sh, with a stand-in make."""

    # Like localmodconfig: modules not in $LSMOD go, and CONFIG_HIDDEN,
    # which only a dropped module selects, with them.
    MAKE = """#!/bin/bash
for a in "$@"; do case $a in LSMOD=*) lsmod=${a#LSMOD=} ;; esac; done
[[ $* == *localmodconfig* ]] || exit 0
[[ -z ${MAKE_FAILS:-} ]] || { echo "Kconfig: broken"; exit 2; }
read -r answer
while IFS= read -r line; do
	case $line in
	*=m)
		name=${line#CONFIG_}; name=${name%=m}
		grep -qix "$name 1 0" "$lsmod" && echo "$line" ;;
	CONFIG_HIDDEN*) ;;
	*) echo "$line" ;;
	esac
done < .config > .config.new
mv .config.new .config
"""
    CONFIG = (
        "CONFIG_LOOP=m\nCONFIG_JOYSTICK=m\nCONFIG_NFS=m\nCONFIG_SMP=y\n"
        "CONFIG_HIDDEN_PCI=y\nCONFIG_HIDDEN_DRIVER=y\n"
    )

    @pytest.fixture
    def run(
        self, tmp_path: Path
    ) -> Callable[..., subprocess.CompletedProcess[str]]:
        helper = (
            target_config.TARGETS_DIR / "common" / "kernel-modules-trim.sh"
        ).read_text()
        for name in ("bin", "work", "out", "tree"):
            (tmp_path / name).mkdir()
        (tmp_path / "helper.sh").write_text(
            helper.replace("/input/staging/", f"{tmp_path}/")
            .replace("TRIM_WORK=/build", f"TRIM_WORK={tmp_path}/work")
            .replace("/output/", f"{tmp_path}/out/")
        )
        (tmp_path / "bin" / "make").write_text(self.MAKE)
        (tmp_path / "bin" / "make").chmod(0o755)
        tree = tmp_path / "tree"
        for d in ("include/linux", "include/net", "kernel", "mm", "block"):
            (tree / d).mkdir(parents=True)
        for d in ("fs", "net/core", "drivers/base", "drivers/pci"):
            (tree / d).mkdir(parents=True)
        (tree / "fs" / "x.c").write_text("")
        (tree / "include/linux/pci.h").write_text(
            "#ifdef CONFIG_HIDDEN_PCI\n#ifdef CONFIG_HIDDEN_DRIVER_X\n"
            "#if IS_ENABLED(CONFIG_JOYSTICK)\n"
        )
        (tree / ".config").write_text(self.CONFIG)
        (tmp_path / "modules.keep").write_text(
            "# disks\nloop  # for tests\n\n\tnfs not_there\n"
        )

        def run(steps: str, **env: str) -> subprocess.CompletedProcess[str]:
            path = f"{tmp_path}/bin:{os.environ['PATH']}"
            return subprocess.run(
                [
                    "bash",
                    "-c",
                    "set -euo pipefail; MAKE_ARCH_FLAGS=(ARCH=x86)\n"
                    f"source {tmp_path}/helper.sh\n{steps}",
                ],
                cwd=tree,
                capture_output=True,
                text=True,
                env={**os.environ, "PATH": path, **env},
            )

        return run

    def test_keeps_the_listed_modules(
        self, tmp_path: Path, run: Callable[..., Any]
    ) -> None:
        r = run("trim_modules")
        assert r.returncode == 0, r.stderr
        assert "2 of the distro's 3" in r.stdout
        assert (tmp_path / "tree/.config").read_text().splitlines() == [
            "CONFIG_LOOP=m",
            "CONFIG_NFS=m",
            "CONFIG_SMP=y",
        ]

    def test_reports_a_lost_option_that_shared_code_tests(
        self, tmp_path: Path, run: Callable[..., Any]
    ) -> None:
        r = run("trim_modules\ntrim_report")
        assert r.returncode == 0, r.stderr
        # macOS's wc pads its count
        assert "3, 2 of them in shared headers" in " ".join(r.stdout.split())
        lost = (tmp_path / "out/config-trim-lost").read_text()
        assert lost == "CONFIG_HIDDEN_PCI\nCONFIG_JOYSTICK\n"

    def test_an_option_something_selects_again_is_not_lost(
        self, tmp_path: Path, run: Callable[..., Any]
    ) -> None:
        """The overlay and the fragment go on after the trim."""
        r = run(
            "trim_modules\n"
            "printf 'CONFIG_%s=y\\n' HIDDEN_PCI JOYSTICK >> .config\n"
            "trim_report"
        )
        assert r.returncode == 0, r.stderr
        assert (tmp_path / "out/config-trim-lost").read_text() == ""

    def test_nothing_to_report_without_a_trim(
        self, tmp_path: Path, run: Callable[..., Any]
    ) -> None:
        """A kernel that starts from defconfig, or an empty list."""
        assert run("trim_report").returncode == 0
        (tmp_path / "modules.keep").write_text("")
        assert run("trim_modules\ntrim_report").returncode == 0
        assert (tmp_path / "tree/.config").read_text() == self.CONFIG
        assert not (tmp_path / "out/config-trim-lost").exists()

    def test_a_failed_trim_stops_the_build(
        self, run: Callable[..., Any]
    ) -> None:
        r = run("trim_modules\necho went on", MAKE_FAILS="1")
        assert r.returncode != 0
        assert "Kconfig: broken" in r.stderr
        assert "went on" not in r.stdout

    def test_the_list_names_each_module_once(self) -> None:
        text = (
            target_config.TARGETS_DIR / "common" / "kernel-modules.keep"
        ).read_text()
        names = [
            word.replace("-", "_")
            for line in text.splitlines()
            for word in line.split("#")[0].split()
        ]
        assert len(names) == len(set(names))
        assert all(re.fullmatch(r"\w+", name) for name in names)
        # what this must not lose: a guest's disk and network, ko2iblnd's
        # RDMA, and the targets that tests build on
        assert {"virtio_scsi", "ib_core", "rdma_rxe", "dm_flakey"} <= set(names)

    @pytest.mark.parametrize(
        ("target", "trimmed"),
        [("rocky9", True), ("opensuse156", True), ("mainline", False)],
    )
    def test_staged_for_distro_configs(
        self, tmp_path: Path, target: str, trimmed: bool
    ) -> None:
        _stage_config_inputs(TargetConfig(target), tmp_path)
        assert (tmp_path / "modules.keep").exists() is trimmed

    def test_editing_the_list_makes_the_kernel_stale(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        common = tmp_path / "common"
        shutil.copytree(target_config.TARGETS_DIR / "common", common)
        monkeypatch.setattr(target_config, "TARGETS_DIR", tmp_path)
        targets = [TargetConfig(t) for t in ("rocky9", "mainline")]
        before = [tc.input_hash("kernel") for tc in targets]
        with (common / "kernel-modules.keep").open("a") as f:
            f.write("joystick\n")
        after = [tc.input_hash("kernel") for tc in targets]
        assert [b != a for b, a in zip(before, after)] == [True, False]


class TestInnerScriptHelpers:
    """The files each kernel family's inner script sources: a build needs
    them all staged, and an edit to any must make the kernel stale."""

    FAMILIES = [
        ("rocky9", kernel_build.INNER_SCRIPT),
        ("opensuse156", kernel_build.INNER_SCRIPT_SUSE),
        ("ubuntu2404", kernel_build.INNER_SCRIPT_DEB),
        ("mainline", kernel_build.INNER_SCRIPT_UPSTREAM),
    ]

    @staticmethod
    def _sourced(script: Path) -> list[str]:
        names = re.findall(
            r"^source /input/staging/(\S+)$", script.read_text(), re.M
        )
        assert "kernel-build-common.sh" in names
        return names

    @pytest.mark.parametrize("target,script", FAMILIES)
    def test_staged(self, target: str, script: Path, tmp_path: Path) -> None:
        _stage_config_inputs(TargetConfig(target), tmp_path)
        for name in self._sourced(script):
            real = target_config.TARGETS_DIR / "common" / name
            assert (tmp_path / name).read_bytes() == real.read_bytes()

    @pytest.mark.parametrize("target,script", FAMILIES)
    def test_in_the_input_hash(
        self,
        target: str,
        script: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        tc = TargetConfig(target)
        assert script.name in tc.input_components("kernel")
        common = tmp_path / "common"
        shutil.copytree(target_config.TARGETS_DIR / "common", common)
        monkeypatch.setattr(target_config, "TARGETS_DIR", tmp_path)
        for name in self._sourced(script):
            before = tc.input_hash("kernel")
            with (common / name).open("a") as f:
                f.write("# edited\n")
            assert tc.input_hash("kernel") != before, name


# ------------------------------------------------------------------
# TestKernelStatus
# ------------------------------------------------------------------


class TestKernelStatus:
    def test_no_meta_returns_not_built(self, tmp_targets: Path) -> None:
        cfg = _make_config(tmp_targets)
        result = kernel_status(cfg)
        assert result["built"] is False
        assert result["stale"] is True

    def test_meta_present_returns_unknown_stale_without_extra_hash(
        self, tmp_targets: Path
    ) -> None:
        """Without an extra_hash from the caller, kernel_status returns
        ``stale=None`` (tristate "unknown") instead of guessing.

        ``cmd_status`` has no Lustre tree on hand to recompute the
        round-17 Lustre-inputs portion of the staleness hash.  Round 17
        accidentally reported every kernel as stale (the recompute
        without extra_hash never matched the persisted hash).  Round 18
        over-corrected to always-not-stale, which silently hid genuine
        staleness from the status table.  The right answer is "unknown"
        -- the CLI then says the Lustre tree was not compared, so the
        user knows the check was inconclusive.
        """
        cfg = _make_config(tmp_targets)
        kernel_dir = cfg.kernel_output_dir()
        kernel_dir.mkdir(parents=True, exist_ok=True)
        meta = {
            "input_hash": "deadbeefdeadbeef",
            "kernel_version": "5.14.0-503.26.1.el9_7",
            "srpm": "kernel-5.14.0-503.26.1.el9_7.src.rpm",
        }
        (kernel_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
        result = kernel_status(cfg)
        assert result["built"] is True
        assert result["stale"] is None
        assert result["kernel_version"] == "5.14.0-503.26.1.el9_7"

    def test_stale_when_extra_hash_mismatches(self, tmp_targets: Path) -> None:
        """When the caller passes the live Lustre-inputs hash, staleness
        IS computed and a meta with a stale hash is reported stale.
        """
        cfg = _make_config(tmp_targets)
        kernel_dir = cfg.kernel_output_dir()
        kernel_dir.mkdir(parents=True, exist_ok=True)
        meta = {
            "input_hash": "deadbeefdeadbeef",
            "kernel_version": "5.14.0-503.26.1.el9_7",
            "srpm": "kernel-5.14.0-503.26.1.el9_7.src.rpm",
        }
        (kernel_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
        result = kernel_status(cfg, extra_hash=b"any-non-empty")
        assert result["built"] is True
        assert result["stale"] is True

    def test_not_stale_when_extra_hash_matches(self, tmp_targets: Path) -> None:
        cfg = _make_config(tmp_targets)
        live_extra = b"live-lustre-inputs"
        input_hash = cfg.input_hash("kernel", extra=live_extra)
        kernel_dir = cfg.kernel_output_dir()
        kernel_dir.mkdir(parents=True, exist_ok=True)
        meta = {
            "input_hash": input_hash,
            "hash_scheme": HASH_SCHEME,
            "kernel_version": "5.14.0-503.26.1.el9_7",
            "srpm": "kernel-5.14.0-503.26.1.el9_7.src.rpm",
        }
        (kernel_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
        _make_kernel_outputs(cfg)
        result = kernel_status(cfg, extra_hash=live_extra)
        assert result["built"] is True
        assert result["stale"] is False

    def test_meta_fields_propagated(self, tmp_targets: Path) -> None:
        cfg = _make_config(tmp_targets)
        input_hash = cfg.input_hash("kernel")
        kernel_dir = cfg.kernel_output_dir()
        kernel_dir.mkdir(parents=True, exist_ok=True)
        meta = {
            "input_hash": input_hash,
            "kernel_version": "5.14.0-503.26.1.el9_7",
            "srpm": "kernel-5.14.0-503.26.1.el9_7.src.rpm",
            "lnxmaj": "5.14.0",
            "lnxrel": "503.26.1.el9_7",
        }
        (kernel_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
        result = kernel_status(cfg)
        assert result["lnxmaj"] == "5.14.0"
        assert result["lnxrel"] == "503.26.1.el9_7"
        assert result["srpm"] == "kernel-5.14.0-503.26.1.el9_7.src.rpm"


class TestApplySrpmOverride:
    _TI = {
        "lnxmaj": "6.12.0",
        "lnxrel": "55.43.1.el10_0",
        "srpm": "kernel-6.12.0-55.43.1.el10_0.src.rpm",
        "series": "6.12-rhel10.0.series",
    }

    def test_no_override_returns_unchanged(self) -> None:
        assert apply_srpm_override(self._TI, None, "6.12-rhel10.0") is self._TI
        assert apply_srpm_override(self._TI, "", "6.12-rhel10.0") is self._TI

    def test_override_rewrites_srpm(self) -> None:
        result = apply_srpm_override(
            self._TI, "6.12.0-55.41.1.el10_0", "6.12-rhel10.0"
        )
        assert result["lnxmaj"] == "6.12.0"
        assert result["lnxrel"] == "55.41.1.el10_0"
        assert result["srpm"] == "kernel-6.12.0-55.41.1.el10_0.src.rpm"
        assert result["series"] == "6.12-rhel10.0.series"

    def test_override_does_not_mutate_input(self) -> None:
        apply_srpm_override(self._TI, "6.12.0-55.41.1.el10_0", "6.12-rhel10.0")
        assert self._TI["lnxrel"] == "55.43.1.el10_0"

    def test_invalid_override_raises(self) -> None:
        with pytest.raises(ValueError, match="must be '<lnxmaj>-<lnxrel>'"):
            apply_srpm_override(self._TI, "nohyphen", "6.12-rhel10.0")


class TestRunKernelPodman:
    """A podman that fails after the build (macOS) is told from one that
    fails in it."""

    def _run(self, out: Path, reached: bool, eof: bool) -> None:
        def podman(cmd: list[str], **kw: object) -> MagicMock:
            assert cmd[-1] == "x.sh && touch /ltvm-built/yes"
            (mount,) = [a for a in cmd if a.endswith(":/ltvm-built:Z")]
            if reached:
                (Path(mount.split(":")[0]) / "yes").touch()
            return MagicMock(returncode=126, cleanup_eof=eof)

        with patch("ltvm_pkg.kernel_build.run_podman_with_cleanup", podman):
            _run_kernel_podman(["podman", "run", "foo", "-c", "x.sh"], out)

    def test_cleanup_eof_after_the_build_is_success(
        self, tmp_path: Path
    ) -> None:
        self._run(tmp_path, reached=True, eof=True)

    @pytest.mark.parametrize("reached,eof", [(False, True), (True, False)])
    def test_another_failure_raises(
        self, tmp_path: Path, reached: bool, eof: bool
    ) -> None:
        """Whatever files are there: the build before left some too."""
        for name in ("vmlinux", "vmlinuz"):
            (tmp_path / name).write_bytes(b"x")
        with pytest.raises(subprocess.CalledProcessError):
            self._run(tmp_path, reached, eof)

    def test_success_returns(self, tmp_path: Path) -> None:
        fake = MagicMock()
        fake.returncode = 0
        fake.cleanup_eof = False
        with patch(
            "ltvm_pkg.kernel_build.run_podman_with_cleanup", return_value=fake
        ):
            _run_kernel_podman(["podman", "run", "foo"], tmp_path)

    def test_builds_on_a_volume(self, tmp_path: Path) -> None:
        """Not in the container's layer, which may be fuse-overlayfs."""
        with patch(
            "ltvm_pkg.kernel_build.run_podman_with_cleanup",
            return_value=MagicMock(returncode=0),
        ) as podman:
            _run_kernel_podman(
                ["podman", "run", "--rm", "img", "-c", "x.sh"], tmp_path
            )
        cmd = podman.call_args.args[0]
        assert cmd[cmd.index("/build") - 1] == "-v"
        assert cmd.index("/build") < cmd.index("img")

    def test_the_inner_scripts_build_in_it(self) -> None:
        for script in (
            kernel_build.INNER_SCRIPT,
            kernel_build.INNER_SCRIPT_DEB,
            kernel_build.INNER_SCRIPT_SUSE,
            kernel_build.INNER_SCRIPT_UPSTREAM,
        ):
            assert "BUILD=/build/kernel-src\n" in script.read_text()

    def test_reclaims_ownership_even_when_podman_fails(
        self, tmp_path: Path
    ) -> None:
        with (
            patch(
                "ltvm_pkg.kernel_build.run_podman_with_cleanup",
                side_effect=KeyboardInterrupt,
            ),
            patch("ltvm_pkg.kernel_build.reclaim_ownership") as reclaim,
        ):
            with pytest.raises(KeyboardInterrupt):
                _run_kernel_podman(["podman", "run", "foo"], tmp_path)
        reclaim.assert_called_once_with(tmp_path)

    def test_group_restored_after_ownership_reclaimed(
        self, tmp_path: Path
    ) -> None:
        import contextlib

        order: list[str] = []

        @contextlib.contextmanager
        def fake_mapped(root: Path):
            order.append(f"map {root}")
            try:
                yield
            finally:
                order.append("restore")

        fake = MagicMock(returncode=0, cleanup_eof=False)
        with (
            patch(
                "ltvm_pkg.kernel_build.run_podman_with_cleanup",
                side_effect=lambda *a, **k: order.append("run") or fake,
            ),
            patch(
                "ltvm_pkg.kernel_build.reclaim_ownership",
                side_effect=lambda r: order.append("reclaim"),
            ),
            patch("ltvm_pkg.kernel_build.mapped_group", fake_mapped),
        ):
            _run_kernel_podman(["podman", "run", "foo"], tmp_path)
        assert order == [f"map {tmp_path}", "run", "reclaim", "restore"]


class TestArchiveOutgoingVmlinux:
    """A rebuild must not destroy the vmlinux a running VM needs."""

    def _mk(self, tmp_path, build_id):
        """Minimal ELF carrying a GNU build-id note is overkill here;
        patch elf_build_id instead and just create the file."""
        v = tmp_path / "vmlinux"
        v.write_bytes(b"kernel-" + build_id.encode())
        return v

    def test_archives_previous_build(self, tmp_path):
        from unittest.mock import patch

        from ltvm_pkg import kernel_build

        self._mk(tmp_path, "aaaa")
        with patch.object(kernel_build, "elf_build_id", return_value="aaaa"):
            got = kernel_build.archive_outgoing_vmlinux(tmp_path)
        assert got == "aaaa"
        assert (tmp_path / "vmlinux-aaaa").exists()
        assert not (tmp_path / "vmlinux").exists()

    def test_no_vmlinux_is_a_noop(self, tmp_path):
        from ltvm_pkg import kernel_build

        assert kernel_build.archive_outgoing_vmlinux(tmp_path) is None

    def test_prunes_to_keep_limit(self, tmp_path):
        import os
        import time
        from unittest.mock import patch

        from ltvm_pkg import kernel_build

        # two pre-existing archives, one clearly older
        old = tmp_path / "vmlinux-old"
        new = tmp_path / "vmlinux-new"
        old.write_bytes(b"x")
        new.write_bytes(b"x")
        past = time.time() - 10000
        os.utime(old, (past, past))

        self._mk(tmp_path, "cccc")
        with (
            patch.object(
                kernel_build, "elf_build_id", side_effect=["cccc", "dddd"]
            ),
            kernel_build.keeping_outgoing_vmlinux(tmp_path, keep=1),
        ):
            self._mk(tmp_path, "dddd")

        # newest archive survives, older ones pruned
        remaining = sorted(p.name for p in tmp_path.glob("vmlinux-*"))
        assert remaining == ["vmlinux-cccc"], remaining

    def test_same_build_id_not_duplicated(self, tmp_path):
        from unittest.mock import patch

        from ltvm_pkg import kernel_build

        (tmp_path / "vmlinux-dddd").write_bytes(b"already-kept")
        self._mk(tmp_path, "dddd")
        with patch.object(kernel_build, "elf_build_id", return_value="dddd"):
            kernel_build.archive_outgoing_vmlinux(tmp_path)
        assert (tmp_path / "vmlinux-dddd").read_bytes() == b"already-kept"
        assert not (tmp_path / "vmlinux").exists()

    def test_archives_without_readelf(self, tmp_path, monkeypatch):
        """macOS hosts may have no binutils."""
        from ltvm_pkg import kernel_build
        from tests.test_gaps import fake_vmlinux

        monkeypatch.setenv("PATH", str(tmp_path))
        fake_vmlinux(tmp_path / "vmlinux", b"\xab" * 20)
        assert kernel_build.archive_outgoing_vmlinux(tmp_path) == "ab" * 20
        assert (tmp_path / f"vmlinux-{'ab' * 20}").exists()
