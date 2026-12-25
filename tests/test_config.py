"""Tests for ltvm_pkg/target_config.py -- TargetConfig and helpers."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from tests.conftest import (
    _ROCKY9_YAML,
    _make_config,
    _make_image_outputs,
    _make_kernel_outputs,
    _write_targets_yaml,
)


class TestTargetConfigProperties:
    def test_os_family(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.os_family == "rhel"

    def test_os_name(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.os_name == "rocky"

    def test_os_version(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.os_version == "9.7"

    def test_arch(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.arch == "x86_64"

    def test_container_image(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.container_image == "rockylinux:9.7"

    def test_default_kernel(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.default_kernel == "5.14-rhel9.7"

    def test_kernel_config_overrides(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.kernel_config_overrides == {"CONFIG_XEN_PVH": "y"}

    def test_status(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.status == "working"


class TestTargetConfigUnknown:
    def test_unknown_target_raises(self, tmp_targets: Path) -> None:
        import ltvm_pkg.target_config as cfg

        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
            pytest.raises(ValueError, match="Unknown target"),
        ):
            cfg.TargetConfig("nonexistent")

    def test_planned_target_raises(self, tmp_targets: Path) -> None:
        import ltvm_pkg.target_config as cfg

        data = {
            "defaults": {"arch": "x86_64", "os_family": "rhel"},
            "targets": {
                "rocky8": {
                    "os_name": "rocky",
                    "os_version": "8",
                    "container_image": "rockylinux:8",
                    "status": "planned",
                    "kernels": {"default": "4.18-rhel8"},
                }
            },
        }
        _write_targets_yaml(tmp_targets / "targets", data)
        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
            pytest.raises(ValueError, match="status='planned'"),
        ):
            cfg.TargetConfig("rocky8")


class TestLustreMode:
    def test_valid_mode_parsed(self, tmp_targets: Path) -> None:
        from ltvm_pkg.target_config import LustreMode

        tc = _make_config(tmp_targets)
        assert tc.lustre_mode is LustreMode.SERVER_LDISKFS

    def test_server_zfs_mode(self, tmp_targets: Path) -> None:
        import ltvm_pkg.target_config as cfg

        data = yaml.safe_load(
            (tmp_targets / "targets" / "targets.yaml").read_text()
        )
        data["targets"]["rocky9"]["lustre"] = {"mode": "server_zfs"}
        _write_targets_yaml(tmp_targets / "targets", data)
        tc = _make_config(tmp_targets)
        assert tc.lustre_mode is cfg.LustreMode.SERVER_ZFS

    def test_missing_lustre_section_raises(self, tmp_targets: Path) -> None:
        data = yaml.safe_load(
            (tmp_targets / "targets" / "targets.yaml").read_text()
        )
        del data["targets"]["rocky9"]["lustre"]
        _write_targets_yaml(tmp_targets / "targets", data)
        with pytest.raises(ValueError, match="missing required 'lustre.mode'"):
            _make_config(tmp_targets)

    def test_missing_mode_key_raises(self, tmp_targets: Path) -> None:
        data = yaml.safe_load(
            (tmp_targets / "targets" / "targets.yaml").read_text()
        )
        data["targets"]["rocky9"]["lustre"] = {}
        _write_targets_yaml(tmp_targets / "targets", data)
        with pytest.raises(ValueError, match="missing required 'lustre.mode'"):
            _make_config(tmp_targets)

    def test_unknown_mode_raises(self, tmp_targets: Path) -> None:
        data = yaml.safe_load(
            (tmp_targets / "targets" / "targets.yaml").read_text()
        )
        data["targets"]["rocky9"]["lustre"] = {"mode": "client_only"}
        _write_targets_yaml(tmp_targets / "targets", data)
        with pytest.raises(
            ValueError, match="unknown lustre.mode 'client_only'"
        ):
            _make_config(tmp_targets)


class TestResolveKernel:
    def test_explicit_kernel(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.resolve_kernel("custom-kernel") == "custom-kernel"

    def test_default_kernel(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.resolve_kernel(None) == "5.14-rhel9.7"

    def test_prefix_scan_finds_full_version_dir(
        self, tmp_targets: Path
    ) -> None:
        tc = _make_config(tmp_targets)
        kernels = tmp_targets / "artifacts" / "rocky9" / "x86_64" / "kernels"
        full = "5.14-rhel9.7-5.14.0-611.13.1.el9_7_lustre"
        (kernels / full).mkdir(parents=True)
        assert tc.resolve_kernel("5.14-rhel9.7") == full

    def test_prefix_scan_picks_highest_version_not_lexical(
        self, tmp_targets: Path
    ) -> None:
        """Two built minors -> the numerically newest must win.

        553.155.1 is newer than 553.89.1 but sorts *before* it as a
        string, so a lexical max returns the older kernel and the
        Lustre build silently targets a stale build-tree.
        """
        tc = _make_config(tmp_targets)
        kernels = tmp_targets / "artifacts" / "rocky9" / "x86_64" / "kernels"
        older = "5.14-rhel9.7-5.14.0-611.89.1.el9_7"
        newer = "5.14-rhel9.7-5.14.0-611.155.1.el9_7"
        for d in (older, newer):
            (kernels / d).mkdir(parents=True)
        assert sorted([older, newer])[-1] == older  # the trap
        assert tc.resolve_kernel("5.14-rhel9.7") == newer


class TestKernelOutputDir:
    def test_default_path(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        expected = (
            tmp_targets
            / "artifacts"
            / "rocky9"
            / "x86_64"
            / "kernels"
            / "5.14-rhel9.7"
        )
        assert tc.kernel_output_dir() == expected

    def test_custom_kernel_path(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        expected = (
            tmp_targets
            / "artifacts"
            / "rocky9"
            / "x86_64"
            / "kernels"
            / "custom"
        )
        assert tc.kernel_output_dir("custom") == expected


class TestAvailableKernels:
    def test_no_kernels_dir(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.available_kernels() == []

    def test_with_kernels(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        kernels = tmp_targets / "artifacts" / "rocky9" / "x86_64" / "kernels"
        (kernels / "5.14-rhel9.7").mkdir(parents=True)
        (kernels / "5.14-rhel9.6").mkdir(parents=True)
        result = tc.available_kernels()
        assert result == ["5.14-rhel9.6", "5.14-rhel9.7"]

    def test_ignores_files(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        kernels = tmp_targets / "artifacts" / "rocky9" / "x86_64" / "kernels"
        kernels.mkdir(parents=True)
        (kernels / "stray-file.txt").write_text("ignore me")
        (kernels / "real-kernel").mkdir()
        assert tc.available_kernels() == ["real-kernel"]


class TestOutputDirs:
    def test_image_output_dir(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        # Default: paired with the target's default kernel.
        assert (
            tc.image_output_dir()
            == tmp_targets
            / "artifacts"
            / "rocky9"
            / "x86_64"
            / "images"
            / "5.14-rhel9.7"
        )

    def test_image_output_dir_explicit_kernel(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert (
            tc.image_output_dir("5.14-rhel9.5")
            == tmp_targets
            / "artifacts"
            / "rocky9"
            / "x86_64"
            / "images"
            / "5.14-rhel9.5"
        )

    def test_image_output_dir_distinct_per_kernel(
        self, tmp_targets: Path
    ) -> None:
        tc = _make_config(tmp_targets)
        assert tc.image_output_dir("5.14-rhel9.7") != tc.image_output_dir(
            "5.14-rhel9.5"
        )

    def test_image_output_dir_under_arch_subdir(
        self, tmp_targets: Path
    ) -> None:
        """Cross-arch build routes per-kernel images under the arch dir."""
        tc = _make_config(tmp_targets, arch="aarch64")
        assert tc.image_output_dir("5.14-rhel9.7") == (
            tmp_targets
            / "artifacts"
            / "rocky9"
            / "aarch64"
            / "images"
            / "5.14-rhel9.7"
        )
        # Still distinct per-kernel under the arch subdir.
        assert tc.image_output_dir("5.14-rhel9.7") != tc.image_output_dir(
            "5.14-rhel9.5"
        )

    def test_container_output_dir(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.container_output_dir() == (
            tmp_targets / "artifacts" / "rocky9" / "x86_64" / "container"
        )


class TestInputHash:
    def test_different_artifacts_different_hash(
        self, tmp_targets: Path
    ) -> None:
        tc = _make_config(tmp_targets)
        hashes = {
            tc.input_hash("container"),
            tc.input_hash("kernel"),
            tc.input_hash("image"),
        }
        assert len(hashes) == 3

    def test_container_hash_changes_with_dockerfile(
        self, tmp_targets: Path
    ) -> None:
        tc = _make_config(tmp_targets)
        h1 = tc.input_hash("container")
        df = tmp_targets / "targets" / "rocky9" / "container.Dockerfile"
        df.write_text("FROM rockylinux:9.7\nRUN echo changed\n")
        h2 = tc.input_hash("container")
        assert h1 != h2

    def test_kernel_hash_changes_with_override(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        h1 = tc.input_hash("kernel")
        # Add a new kernel config override via targets.yaml
        data = yaml.safe_load(
            (tmp_targets / "targets" / "targets.yaml").read_text()
        )
        data["targets"]["rocky9"]["kernels"]["config"]["CONFIG_NEW"] = "m"
        _write_targets_yaml(tmp_targets / "targets", data)
        tc2 = _make_config(tmp_targets)
        h2 = tc2.input_hash("kernel")
        assert h1 != h2

    def test_image_hash_changes_with_packages(self, tmp_targets: Path) -> None:
        import ltvm_pkg.target_config as cfg

        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
        ):
            tc = cfg.TargetConfig("rocky9")
            h1 = tc.input_hash("image")
            pkg = tmp_targets / "targets" / "common" / "packages-base.txt"
            pkg.write_text("bash\ncoreutils\nnew-package\n")
            h2 = tc.input_hash("image")
        assert h1 != h2

    def test_image_hash_includes_server_packages(
        self, tmp_targets: Path
    ) -> None:
        """Image hash for a server target includes server packages."""
        import ltvm_pkg.target_config as cfg

        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
        ):
            tc = cfg.TargetConfig("rocky9")
            h1 = tc.input_hash("image")
            pkg = tmp_targets / "targets" / "common" / "packages-server.txt"
            pkg.write_text("nfs-utils\nextra-server-pkg\n")
            h2 = tc.input_hash("image")
        assert h1 != h2


class TestStaleness:
    def test_stale_when_no_meta(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.is_stale("container") is True

    def test_not_stale_after_write_meta(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        tc.write_meta("container")
        assert tc.is_stale("container") is False

    def test_stale_after_input_change(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        tc.write_meta("container")
        assert tc.is_stale("container") is False
        df = tmp_targets / "targets" / "rocky9" / "container.Dockerfile"
        df.write_text("FROM rockylinux:9.7\nRUN echo changed\n")
        assert tc.is_stale("container") is True

    def test_image_staleness_per_kernel(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        tc.write_meta("image", kernel="5.14-rhel9.7")
        _make_image_outputs(tc, kernel="5.14-rhel9.7")
        assert tc.is_stale("image", kernel="5.14-rhel9.7") is False
        # Other kernel's image still stale (no meta written for it).
        assert tc.is_stale("image", kernel="5.14-rhel9.5") is True

    def test_image_hash_per_kernel_distinct(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        h1 = tc.input_hash("image", kernel="5.14-rhel9.7")
        h2 = tc.input_hash("image", kernel="5.14-rhel9.5")
        assert h1 != h2

    def test_kernel_staleness(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.is_stale("kernel") is True
        tc.write_meta("kernel")
        _make_kernel_outputs(tc)
        assert tc.is_stale("kernel") is False

    def test_kernel_staleness_with_explicit_name(
        self, tmp_targets: Path
    ) -> None:
        tc = _make_config(tmp_targets)
        tc.write_meta("kernel", kernel="custom-kernel")
        _make_kernel_outputs(tc, kernel="custom-kernel")
        assert tc.is_stale("kernel", kernel="custom-kernel") is False
        assert tc.is_stale("kernel", kernel="other-kernel") is True


class TestWriteMeta:
    def test_writes_json(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        tc.write_meta("container", build_date="2024-01-01")
        meta_path = (
            tmp_targets
            / "artifacts"
            / "rocky9"
            / "x86_64"
            / "container"
            / "meta.json"
        )
        assert meta_path.exists()
        data = json.loads(meta_path.read_text())
        assert data["target"] == "rocky9"
        assert data["build_date"] == "2024-01-01"
        assert "input_hash" in data

    def test_kernel_meta_under_kernel_dir(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        tc.write_meta("kernel", kernel="5.14-rhel9.7", version="5.14.0")
        meta_path = (
            tmp_targets
            / "artifacts"
            / "rocky9"
            / "x86_64"
            / "kernels"
            / "5.14-rhel9.7"
            / "meta.json"
        )
        assert meta_path.exists()
        data = json.loads(meta_path.read_text())
        assert data["version"] == "5.14.0"

    def test_creates_dirs(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        tc.write_meta("image")
        meta_path = (
            tmp_targets
            / "artifacts"
            / "rocky9"
            / "x86_64"
            / "images"
            / "5.14-rhel9.7"
            / "meta.json"
        )
        assert meta_path.exists()


class TestDeclaredKernels:
    def test_returns_available_list(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        result = tc.declared_kernels()
        assert result == ["5.14-rhel9.7", "5.14-rhel9.5"]

    def test_default_always_included(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.default_kernel in tc.declared_kernels()

    def test_default_not_duplicated(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        result = tc.declared_kernels()
        assert result.count(tc.default_kernel) == 1

    def test_custom_available_list(self, tmp_targets: Path) -> None:
        data = yaml.safe_load(
            (tmp_targets / "targets" / "targets.yaml").read_text()
        )
        data["targets"]["rocky9"]["kernels"]["available"] = [
            "5.14-rhel9.7",
            "6.1-rhel9.7",
        ]
        _write_targets_yaml(tmp_targets / "targets", data)
        tc = _make_config(tmp_targets)
        result = tc.declared_kernels()
        assert "5.14-rhel9.7" in result
        assert "6.1-rhel9.7" in result


class TestKernelOverrides:
    """Mixed string + mapping entries in kernels.available."""

    def _yaml_with_override(
        self, tmp_targets: Path, override_entry: dict
    ) -> None:
        data = yaml.safe_load(
            (tmp_targets / "targets" / "targets.yaml").read_text()
        )
        data["targets"]["rocky9"]["kernels"]["available"] = [
            "5.14-rhel9.7",
            override_entry,
        ]
        _write_targets_yaml(tmp_targets / "targets", data)

    def test_mapping_entry_declared(self, tmp_targets: Path) -> None:
        self._yaml_with_override(
            tmp_targets,
            {"name": "5.14-rhel9.5", "srpm_version": "5.14.0-503.11.1.el9_5"},
        )
        tc = _make_config(tmp_targets)
        assert "5.14-rhel9.5" in tc.declared_kernels()
        assert "5.14-rhel9.7" in tc.declared_kernels()

    def test_overrides_returned_for_mapping(self, tmp_targets: Path) -> None:
        self._yaml_with_override(
            tmp_targets,
            {"name": "5.14-rhel9.5", "srpm_version": "5.14.0-503.11.1.el9_5"},
        )
        tc = _make_config(tmp_targets)
        assert tc.kernel_overrides("5.14-rhel9.5") == {
            "srpm_version": "5.14.0-503.11.1.el9_5"
        }

    def test_overrides_empty_for_bare_string(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.kernel_overrides("5.14-rhel9.7") == {}

    def test_overrides_empty_for_unknown(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.kernel_overrides("nonexistent") == {}

    def test_invalid_entry_raises(self, tmp_targets: Path) -> None:
        """A name-less mapping entry now fails eagerly at load time
        (used to surface lazily on the first declared_kernels() call)."""
        data = yaml.safe_load(
            (tmp_targets / "targets" / "targets.yaml").read_text()
        )
        data["targets"]["rocky9"]["kernels"]["available"] = [
            {"srpm_version": "5.14.0-503.11.1.el9_5"},
        ]
        _write_targets_yaml(tmp_targets / "targets", data)
        with pytest.raises(ValueError, match="missing its 'name' key"):
            _make_config(tmp_targets)

    def test_short_kernel_name_matches_mapping_entry(
        self, tmp_targets: Path
    ) -> None:
        self._yaml_with_override(
            tmp_targets,
            {"name": "5.14-rhel9.5", "srpm_version": "5.14.0-503.11.1.el9_5"},
        )
        tc = _make_config(tmp_targets)
        full = "5.14-rhel9.5-5.14.0-503.11.1.el9_5"
        assert tc._short_kernel_name(full) == "5.14-rhel9.5"

    def test_short_kernel_name_normalises_an_undeclared_kernel(
        self, tmp_targets: Path
    ) -> None:
        """A built dir for a kernel not in kernels.available still has
        to normalise to its short form.

        The fallback used to return the name unchanged, which broke
        every later command for that kernel: the full name reached
        parse_target_in as a .target basename ("[error] Cannot read
        .target.in", not overridable by --force-compat), and the image
        input_hash differed between the two spellings so one was
        permanently stale.  Two routine things produce such a dir --
        `--kernel <undeclared>` (nothing rejects it) and dropping an
        old minor from kernels.available with its dir still on disk.
        """
        tc = _make_config(tmp_targets)
        assert "5.14-rhel9.0" not in tc.declared_kernels()
        full = "5.14-rhel9.0-5.14.0-305.25.1.el9_0"
        assert tc._short_kernel_name(full) == "5.14-rhel9.0"
        assert tc.input_hash("image", kernel=full) == tc.input_hash(
            "image", kernel="5.14-rhel9.0"
        )

    def test_short_kernel_name_leaves_a_short_name_alone(
        self, tmp_targets: Path
    ) -> None:
        """Names that are already short, declared or not, pass through
        -- including an upstream spec, which is not a version."""
        tc = _make_config(tmp_targets)
        for name in ("5.14-rhel9.5", "5.14-rhel9.0", "latest", "6.18"):
            assert tc._short_kernel_name(name) == name


class TestLoadMetaSafe:
    """paths.load_meta_safe tolerates corrupt/missing meta.json so a
    crashed build can't brick every subsequent status/build command."""

    def test_missing_returns_none(self, tmp_path: Path) -> None:
        from ltvm_pkg.paths import load_meta_safe

        assert load_meta_safe(tmp_path / "nope.json") is None

    def test_corrupt_returns_none(self, tmp_path: Path) -> None:
        from ltvm_pkg.paths import load_meta_safe

        bad = tmp_path / "bad.json"
        bad.write_text("{not valid json")
        assert load_meta_safe(bad) is None

    def test_truncated_returns_none(self, tmp_path: Path) -> None:
        """A common failure mode is a build that died mid-write,
        leaving an empty file."""
        from ltvm_pkg.paths import load_meta_safe

        empty = tmp_path / "empty.json"
        empty.write_text("")
        assert load_meta_safe(empty) is None

    def test_valid_returns_dict(self, tmp_path: Path) -> None:
        from ltvm_pkg.paths import load_meta_safe

        good = tmp_path / "good.json"
        good.write_text('{"input_hash": "abc", "version": "1.0"}')
        result = load_meta_safe(good)
        assert result == {"input_hash": "abc", "version": "1.0"}


class TestIsStaleCorruption:
    """is_stale must treat corrupt meta.json as stale so the next
    build can overwrite it instead of crashing every command."""

    def test_corrupt_meta_treated_as_stale(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        tc.write_meta("container")
        assert tc.is_stale("container") is False
        # Corrupt the file mid-flight
        meta_file = (
            tmp_targets
            / "artifacts"
            / "rocky9"
            / "x86_64"
            / "container"
            / "meta.json"
        )
        meta_file.write_text("{garbage")
        # Must not raise
        assert tc.is_stale("container") is True


class TestOutputDirEnvOverride:
    def test_env_var_overrides_default(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import importlib

        import ltvm_pkg.target_config as cfg

        monkeypatch.setenv("LTVM_ARTIFACTS_DIR", str(tmp_path))
        importlib.reload(cfg)
        try:
            assert cfg.ARTIFACTS_DIR == tmp_path
        finally:
            monkeypatch.delenv("LTVM_ARTIFACTS_DIR", raising=False)
            importlib.reload(cfg)

    def test_default_when_env_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import importlib

        import ltvm_pkg.target_config as cfg

        monkeypatch.delenv("LTVM_ARTIFACTS_DIR", raising=False)
        importlib.reload(cfg)
        try:
            assert cfg.ARTIFACTS_DIR == (
                cfg.main_checkout(cfg.REPO_ROOT) / "artifacts"
            )
        finally:
            importlib.reload(cfg)

    def test_env_var_resolves_to_path_object(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import importlib

        import ltvm_pkg.target_config as cfg

        monkeypatch.setenv("LTVM_ARTIFACTS_DIR", str(tmp_path))
        importlib.reload(cfg)
        try:
            assert isinstance(cfg.ARTIFACTS_DIR, Path)
        finally:
            monkeypatch.delenv("LTVM_ARTIFACTS_DIR", raising=False)
            importlib.reload(cfg)


class TestVariants:
    """Optional per-target variants (e.g. MOFED overlay).

    Design invariants asserted here:
      - base variant exists implicitly; its paths match the pre-variant
        layout so on-disk caches don't get orphaned.
      - changing a variant's inputs does NOT invalidate the base hash.
      - changing base inputs DOES invalidate the variant hash.
      - kernel artifact ignores variant (kernel is shared).
    """

    def _yaml_with_variant(self, tmp_targets: Path, variants: dict) -> None:
        data = yaml.safe_load(
            (tmp_targets / "targets" / "targets.yaml").read_text()
        )
        data["targets"]["rocky9"]["variants"] = variants
        _write_targets_yaml(tmp_targets / "targets", data)

    def _write_overlay(
        self, tmp_targets: Path, rel: str, contents: str
    ) -> Path:
        path = tmp_targets / "targets" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
        return path

    def test_base_variant_always_present(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert "base" in tc.variants()
        assert tc.variant("base").is_base

    def test_no_declared_variants_by_default(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        assert tc.declared_variants() == []

    def test_declared_variants(self, tmp_targets: Path) -> None:
        self._yaml_with_variant(
            tmp_targets,
            {"mofed": {"params": {"mofed_version": "24.10-1.1.4.0"}}},
        )
        tc = _make_config(tmp_targets)
        assert tc.declared_variants() == ["mofed"]
        v = tc.variant("mofed")
        assert v.params == {"mofed_version": "24.10-1.1.4.0"}

    def test_unknown_variant_raises(self, tmp_targets: Path) -> None:
        tc = _make_config(tmp_targets)
        with pytest.raises(ValueError, match="unknown variant 'mofed'"):
            tc.variant("mofed")

    def test_reserved_base_name_rejected(self, tmp_targets: Path) -> None:
        self._yaml_with_variant(tmp_targets, {"base": {}})
        with pytest.raises(ValueError, match="reserved variant name"):
            _make_config(tmp_targets)

    def test_non_dict_variant_rejected(self, tmp_targets: Path) -> None:
        self._yaml_with_variant(tmp_targets, {"mofed": "not a dict"})  # type: ignore[dict-item]
        with pytest.raises(ValueError, match="must be a mapping"):
            _make_config(tmp_targets)

    def test_container_output_dir_variant(self, tmp_targets: Path) -> None:
        self._yaml_with_variant(tmp_targets, {"mofed": {}})
        tc = _make_config(tmp_targets)
        base_dir = tmp_targets / "artifacts" / "rocky9" / "x86_64" / "container"
        assert tc.container_output_dir() == base_dir
        assert tc.container_output_dir("base") == base_dir
        assert tc.container_output_dir("mofed") == base_dir / "mofed"

    def test_image_output_dir_variant(self, tmp_targets: Path) -> None:
        self._yaml_with_variant(tmp_targets, {"mofed": {}})
        tc = _make_config(tmp_targets)
        base_dir = (
            tmp_targets
            / "artifacts"
            / "rocky9"
            / "x86_64"
            / "images"
            / "5.14-rhel9.7"
        )
        assert tc.image_output_dir() == base_dir
        assert tc.image_output_dir("5.14-rhel9.7", variant="base") == base_dir
        assert (
            tc.image_output_dir("5.14-rhel9.7", variant="mofed")
            == base_dir / "mofed"
        )

    def test_meta_path_variant(self, tmp_targets: Path) -> None:
        self._yaml_with_variant(tmp_targets, {"mofed": {}})
        tc = _make_config(tmp_targets)
        base_meta = (
            tmp_targets
            / "artifacts"
            / "rocky9"
            / "x86_64"
            / "container"
            / "meta.json"
        )
        assert tc.meta_path("container") == base_meta
        assert tc.meta_path("container", variant="mofed") == (
            base_meta.parent / "mofed" / "meta.json"
        )

    def test_base_hash_unchanged_by_variant_declaration(
        self, tmp_targets: Path
    ) -> None:
        """Introducing a variant must not invalidate the base cache."""
        tc = _make_config(tmp_targets)
        h_before = tc.input_hash("container")
        self._yaml_with_variant(
            tmp_targets,
            {"mofed": {"params": {"mofed_version": "24.10-1.1.4.0"}}},
        )
        tc2 = _make_config(tmp_targets)
        h_after = tc2.input_hash("container")
        assert h_before == h_after, (
            "declaring a variant must not change the base input hash"
        )

    # A variant only has a container of its own when it declares a
    # container_overlay -- that is the one thing that can make its build
    # container differ from the base's.  Real variants that fork the
    # container (MOFED) always carry one, so these fixtures do too.
    _MOFED_CONTAINER = "rocky9/variants/mofed.container.Dockerfile"

    def test_variant_hash_differs_from_base(self, tmp_targets: Path) -> None:
        self._write_overlay(tmp_targets, self._MOFED_CONTAINER, "RUN true\n")
        self._yaml_with_variant(
            tmp_targets,
            {
                "mofed": {
                    "container_overlay": self._MOFED_CONTAINER,
                    "params": {"mofed_version": "24.10-1.1.4.0"},
                }
            },
        )
        tc = _make_config(tmp_targets)
        assert tc.input_hash("container") != tc.input_hash(
            "container", variant="mofed"
        )
        assert tc.input_hash("image") != tc.input_hash("image", variant="mofed")

    def test_variant_params_change_invalidates_variant_only(
        self, tmp_targets: Path
    ) -> None:
        self._write_overlay(tmp_targets, self._MOFED_CONTAINER, "RUN true\n")
        self._yaml_with_variant(
            tmp_targets,
            {
                "mofed": {
                    "container_overlay": self._MOFED_CONTAINER,
                    "params": {"mofed_version": "24.10-1.1.4.0"},
                }
            },
        )
        tc = _make_config(tmp_targets)
        h_variant_before = tc.input_hash("container", variant="mofed")
        h_base = tc.input_hash("container")

        self._yaml_with_variant(
            tmp_targets,
            {
                "mofed": {
                    "container_overlay": self._MOFED_CONTAINER,
                    "params": {"mofed_version": "23.10-2.1.3.0"},
                }
            },
        )
        tc2 = _make_config(tmp_targets)
        assert tc2.input_hash("container") == h_base
        assert tc2.input_hash("container", variant="mofed") != h_variant_before

    def test_image_only_variant_shares_base_container(
        self, tmp_targets: Path
    ) -> None:
        """No container_overlay: nothing can make its build container
        differ, so it must not name one of its own.  Naming one sent
        `build image --variant` looking for a container that nothing
        ever builds ("build container ltvm-build-rocky9-gce not found").
        """
        self._write_overlay(
            tmp_targets, "rocky9/variants/gce.image.Dockerfile", "RUN true\n"
        )
        self._yaml_with_variant(
            tmp_targets,
            {"gce": {"image_overlay": "rocky9/variants/gce.image.Dockerfile"}},
        )
        base = _make_config(tmp_targets)
        gce = _make_config(tmp_targets, variant="gce")

        assert gce.container_tag == base.container_tag
        assert gce.container_variant() == "base"
        assert gce.input_hash("container") == base.input_hash("container")
        # ...but the image it produces is its own
        assert gce.input_hash("image") != base.input_hash("image")

    def test_image_only_variant_params_touch_image_only(
        self, tmp_targets: Path
    ) -> None:
        """Params reach a container build only as build args to its
        container_overlay.  Without one they change the image alone."""
        self._write_overlay(
            tmp_targets, "rocky9/variants/gce.image.Dockerfile", "RUN true\n"
        )

        def hashes(ver: str) -> tuple[str, str]:
            self._yaml_with_variant(
                tmp_targets,
                {
                    "gce": {
                        "image_overlay": "rocky9/variants/gce.image.Dockerfile",
                        "params": {"agent": ver},
                    }
                },
            )
            tc = _make_config(tmp_targets, variant="gce")
            return tc.input_hash("container"), tc.input_hash("image")

        c1, i1 = hashes("1")
        c2, i2 = hashes("2")
        assert c1 == c2
        assert i1 != i2

    def test_base_change_invalidates_variant(self, tmp_targets: Path) -> None:
        """Bumping a base input must cascade to the variant."""
        self._yaml_with_variant(tmp_targets, {"mofed": {}})
        tc = _make_config(tmp_targets)
        h_before = tc.input_hash("container", variant="mofed")
        df = tmp_targets / "targets" / "rocky9" / "container.Dockerfile"
        df.write_text("FROM rockylinux:9.7\nRUN echo changed\n")
        tc2 = _make_config(tmp_targets)
        h_after = tc2.input_hash("container", variant="mofed")
        assert h_before != h_after

    def test_variant_overlay_file_folded_in(self, tmp_targets: Path) -> None:
        overlay = self._write_overlay(
            tmp_targets,
            "rocky9/variants/mofed.container.Dockerfile",
            "RUN echo v1\n",
        )
        self._yaml_with_variant(
            tmp_targets,
            {
                "mofed": {
                    "container_overlay": "rocky9/variants/mofed.container.Dockerfile"
                }
            },
        )
        tc = _make_config(tmp_targets)
        h1 = tc.input_hash("container", variant="mofed")
        overlay.write_text("RUN echo v2\n")
        h2 = tc.input_hash("container", variant="mofed")
        assert h1 != h2

    def test_container_overlay_does_not_affect_image_hash(
        self, tmp_targets: Path
    ) -> None:
        """Image hash must only mix in the image overlay, not container."""
        overlay_c = self._write_overlay(
            tmp_targets,
            "rocky9/variants/mofed.container.Dockerfile",
            "RUN echo container\n",
        )
        self._yaml_with_variant(
            tmp_targets,
            {
                "mofed": {
                    "container_overlay": "rocky9/variants/mofed.container.Dockerfile"
                }
            },
        )
        tc = _make_config(tmp_targets)
        h_image_before = tc.input_hash("image", variant="mofed")
        overlay_c.write_text("RUN echo changed\n")
        h_image_after = tc.input_hash("image", variant="mofed")
        assert h_image_before == h_image_after

    def test_kernel_hash_ignores_variant(self, tmp_targets: Path) -> None:
        self._yaml_with_variant(
            tmp_targets,
            {"mofed": {"params": {"mofed_version": "24.10-1.1.4.0"}}},
        )
        tc = _make_config(tmp_targets)
        assert tc.input_hash("kernel") == tc.input_hash(
            "kernel", variant="mofed"
        )

    def test_staleness_per_variant(self, tmp_targets: Path) -> None:
        self._yaml_with_variant(tmp_targets, {"mofed": {}})
        tc = _make_config(tmp_targets)
        tc.write_meta("container", variant="base")
        assert tc.is_stale("container", variant="base") is False
        assert tc.is_stale("container", variant="mofed") is True
        tc.write_meta("container", variant="mofed")
        assert tc.is_stale("container", variant="mofed") is False

    def test_write_meta_records_variant(self, tmp_targets: Path) -> None:
        self._yaml_with_variant(tmp_targets, {"mofed": {}})
        tc = _make_config(tmp_targets)
        tc.write_meta("container", variant="mofed", build_date="2026-04-15")
        meta = json.loads(
            (
                tmp_targets
                / "artifacts"
                / "rocky9"
                / "x86_64"
                / "container"
                / "mofed"
                / "meta.json"
            ).read_text()
        )
        assert meta["variant"] == "mofed"
        assert meta["build_date"] == "2026-04-15"

    def test_write_meta_base_omits_variant_key(self, tmp_targets: Path) -> None:
        """Base meta must not carry a variant field, so old readers that
        don't know about variants keep working."""
        tc = _make_config(tmp_targets)
        tc.write_meta("container")
        meta = json.loads(
            (
                tmp_targets
                / "artifacts"
                / "rocky9"
                / "x86_64"
                / "container"
                / "meta.json"
            ).read_text()
        )
        assert "variant" not in meta

    def test_param_override_affects_hash(self, tmp_targets: Path) -> None:
        self._yaml_with_variant(
            tmp_targets,
            {"mofed": {"params": {"mofed_version": "24.10-1.1.4.0"}}},
        )
        tc = _make_config(tmp_targets)
        v = tc.variant("mofed")
        h_default = v.hash_bytes("container")
        v_over = v.with_param_overrides({"mofed_version": "23.10-2.1.3.0"})
        assert v_over.params["mofed_version"] == "23.10-2.1.3.0"
        assert v.params["mofed_version"] == "24.10-1.1.4.0"  # unchanged
        assert h_default != v_over.hash_bytes("container")


class TestVariantKernelPin:
    """Variant can pin itself to a single kernel; resolve_kernel
    routes to the pin and rejects mismatched explicit kernels.  See
    lustre_test_vms_v2-stp for the design."""

    def _pin_yaml(
        self, tmp_targets: Path, pin: str, variant_name: str = "mofed"
    ) -> None:
        data = yaml.safe_load(
            (tmp_targets / "targets" / "targets.yaml").read_text()
        )
        data["targets"]["rocky9"]["variants"] = {
            variant_name: {"kernel": pin},
        }
        _write_targets_yaml(tmp_targets / "targets", data)

    def test_pin_parses(self, tmp_targets: Path) -> None:
        self._pin_yaml(tmp_targets, "5.14-rhel9.5")
        tc = _make_config(tmp_targets)
        assert tc.variant("mofed").pinned_kernel == "5.14-rhel9.5"

    def test_no_pin_by_default(self, tmp_targets: Path) -> None:
        self._pin_yaml(tmp_targets, "5.14-rhel9.5")
        tc = _make_config(tmp_targets)
        assert tc.variant("base").pinned_kernel is None

    def test_applicable_kernels_pinned(self, tmp_targets: Path) -> None:
        self._pin_yaml(tmp_targets, "5.14-rhel9.5")
        tc = _make_config(tmp_targets)
        assert tc.applicable_kernels("mofed") == ["5.14-rhel9.5"]
        assert set(tc.applicable_kernels("base")) == {
            "5.14-rhel9.7",
            "5.14-rhel9.5",
        }

    def test_applicable_kernels_unpinned(self, tmp_targets: Path) -> None:
        data = yaml.safe_load(
            (tmp_targets / "targets" / "targets.yaml").read_text()
        )
        data["targets"]["rocky9"]["variants"] = {"mofed": {}}
        _write_targets_yaml(tmp_targets / "targets", data)
        tc = _make_config(tmp_targets)
        assert set(tc.applicable_kernels("mofed")) == {
            "5.14-rhel9.7",
            "5.14-rhel9.5",
        }

    def test_unknown_pin_rejected(self, tmp_targets: Path) -> None:
        self._pin_yaml(tmp_targets, "5.14-nonexistent")
        with pytest.raises(
            ValueError, match="pinned kernel '5.14-nonexistent'"
        ):
            _make_config(tmp_targets)

    def test_resolve_kernel_uses_pin_as_default(
        self, tmp_targets: Path
    ) -> None:
        import ltvm_pkg.target_config as cfg

        self._pin_yaml(tmp_targets, "5.14-rhel9.5")
        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
        ):
            tc = cfg.TargetConfig("rocky9", variant="mofed")
        assert tc.resolve_kernel(None) == "5.14-rhel9.5"

    def test_resolve_kernel_mismatch_rejected(self, tmp_targets: Path) -> None:
        import ltvm_pkg.target_config as cfg

        self._pin_yaml(tmp_targets, "5.14-rhel9.5")
        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
        ):
            tc = cfg.TargetConfig("rocky9", variant="mofed")
        with pytest.raises(ValueError, match="pinned to kernel"):
            tc.resolve_kernel("5.14-rhel9.7")

    def test_resolve_kernel_matching_pin_accepted(
        self, tmp_targets: Path
    ) -> None:
        """Explicit --kernel matching the pin should be accepted so
        scripts that always pass --kernel keep working."""
        import ltvm_pkg.target_config as cfg

        self._pin_yaml(tmp_targets, "5.14-rhel9.5")
        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
        ):
            tc = cfg.TargetConfig("rocky9", variant="mofed")
        assert tc.resolve_kernel("5.14-rhel9.5") == "5.14-rhel9.5"

    def test_with_param_overrides_preserves_pin(
        self, tmp_targets: Path
    ) -> None:
        self._pin_yaml(tmp_targets, "5.14-rhel9.5")
        tc = _make_config(tmp_targets)
        v = tc.variant("mofed").with_param_overrides({"foo": "bar"})
        assert v.pinned_kernel == "5.14-rhel9.5"


class TestListTargets:
    def test_finds_targets(self, tmp_targets: Path) -> None:
        import ltvm_pkg.target_config as cfg

        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
        ):
            targets = cfg.list_targets()
        assert "rocky9" in targets

    def test_returns_all_declared(self, tmp_targets: Path) -> None:
        import ltvm_pkg.target_config as cfg

        data = {
            "targets": {
                "rocky9": _ROCKY9_YAML["targets"]["rocky9"],
                "ubuntu2404": {
                    "os_name": "ubuntu",
                    "os_version": "24.04",
                    "container_image": "ubuntu:24.04",
                    "lustre": {"mode": "client"},
                    "kernels": {"default": "5.15-ubuntu24", "available": []},
                },
            }
        }
        _write_targets_yaml(tmp_targets / "targets", data)

        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
        ):
            targets = cfg.list_targets()
        assert set(targets) == {"rocky9", "ubuntu2404"}


class TestSchemaValidation:
    """Load-time validation of targets.yaml keys.

    Typos used to be silently ignored by the accessors while still
    perturbing every artifact's input hash via base_data -- these
    lock in the loud-failure behavior instead.
    """

    def _load(self, tmp_targets: Path, data: dict):
        import ltvm_pkg.target_config as cfg

        _write_targets_yaml(tmp_targets / "targets", data)
        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
        ):
            return cfg.TargetConfig("rocky9")

    def _data(self) -> dict:
        import copy

        return copy.deepcopy(_ROCKY9_YAML)

    def test_unknown_target_key_rejected(self, tmp_targets: Path) -> None:
        data = self._data()
        data["targets"]["rocky9"]["configure_arg"] = ["--enable-crypto"]
        with pytest.raises(ValueError, match="unrecognized key.*configure_arg"):
            self._load(tmp_targets, data)

    def test_unknown_kernels_key_rejected(self, tmp_targets: Path) -> None:
        data = self._data()
        data["targets"]["rocky9"]["kernels"]["avaliable"] = ["5.14-rhel9.7"]
        with pytest.raises(ValueError, match="under 'kernels'.*avaliable"):
            self._load(tmp_targets, data)

    def test_unknown_variant_key_rejected(self, tmp_targets: Path) -> None:
        data = self._data()
        data["targets"]["rocky9"]["variants"] = {
            "mofed-24": {
                "container_overlay": "rocky9/variants/x.Dockerfile",
                "kernal": "5.14-rhel9.5",
            }
        }
        with pytest.raises(
            ValueError, match="variant.*unrecognized key.*kernal"
        ):
            self._load(tmp_targets, data)

    def test_kernel_entry_unknown_key_rejected(self, tmp_targets: Path) -> None:
        data = self._data()
        data["targets"]["rocky9"]["kernels"]["available"] = [
            {"name": "5.14-rhel9.7", "srpm": "5.14.0-611.13.1.el9_7"},
        ]
        with pytest.raises(ValueError, match="kernels.available entry.*srpm"):
            self._load(tmp_targets, data)

    def test_kernel_entry_missing_name_rejected(
        self, tmp_targets: Path
    ) -> None:
        data = self._data()
        data["targets"]["rocky9"]["kernels"]["available"] = [
            {"srpm_version": "5.14.0-611.13.1.el9_7"},
        ]
        with pytest.raises(ValueError, match="missing its 'name' key"):
            self._load(tmp_targets, data)

    def test_default_not_in_available_rejected(self, tmp_targets: Path) -> None:
        data = self._data()
        data["targets"]["rocky9"]["kernels"]["default"] = "5.14-rhel9.9"
        with pytest.raises(ValueError, match="kernels.default.*not in"):
            self._load(tmp_targets, data)

    def test_default_with_empty_available_ok(self, tmp_targets: Path) -> None:
        """No available list keeps the historical implicit-default
        behavior (minimal configs)."""
        data = self._data()
        del data["targets"]["rocky9"]["kernels"]["available"]
        tc = self._load(tmp_targets, data)
        assert tc.declared_kernels() == ["5.14-rhel9.7"]

    def test_missing_os_metadata_rejected(self, tmp_targets: Path) -> None:
        data = self._data()
        del data["targets"]["rocky9"]["os_version"]
        with pytest.raises(
            ValueError, match="missing required key.*os_version"
        ):
            self._load(tmp_targets, data)

    def test_pinned_entry_form_accepted(self, tmp_targets: Path) -> None:
        """The rocky10-style name+srpm_version dict entry stays valid."""
        data = self._data()
        data["targets"]["rocky9"]["kernels"]["available"] = [
            "5.14-rhel9.7",
            {"name": "5.14-rhel9.5", "srpm_version": "5.14.0-503.40.1.el9_5"},
        ]
        tc = self._load(tmp_targets, data)
        assert tc.declared_kernels() == ["5.14-rhel9.7", "5.14-rhel9.5"]
        assert tc.kernel_overrides("5.14-rhel9.5") == {
            "srpm_version": "5.14.0-503.40.1.el9_5"
        }

    def test_kernel_config_bool_coerced(self, tmp_targets: Path) -> None:
        """A bare yes/on/true in kernels.config loads as Python True;
        it must become 'y', not the invalid fragment line
        'CONFIG_FOO=True'."""
        data = self._data()
        data["targets"]["rocky9"]["kernels"]["config"] = {
            "CONFIG_FOO": True,
            "CONFIG_BAR": False,
            "CONFIG_BAZ": "m",
        }
        tc = self._load(tmp_targets, data)
        assert tc.kernel_config_overrides == {
            "CONFIG_FOO": "y",
            "CONFIG_BAR": "n",
            "CONFIG_BAZ": "m",
        }


class TestKernelArchConfig:
    """kernels.arch_config: config for one arch's kernel, which moves
    only that arch's kernel hash."""

    @staticmethod
    def _write(tmp_targets: Path, arch_config: dict | None) -> None:
        import copy

        data = copy.deepcopy(_ROCKY9_YAML)
        if arch_config is not None:
            data["targets"]["rocky9"]["kernels"]["arch_config"] = arch_config
        _write_targets_yaml(tmp_targets / "targets", data)

    def test_merged_for_its_arch_only(self, tmp_targets: Path) -> None:
        self._write(
            tmp_targets,
            {"aarch64": {"CONFIG_NFP": False, "CONFIG_XEN_PVH": None}},
        )
        x86 = _make_config(tmp_targets)
        arm = _make_config(tmp_targets, arch="aarch64")
        assert x86.kernel_config_overrides == {"CONFIG_XEN_PVH": "y"}
        assert x86.kernel_config_whiteouts == frozenset()
        assert arm.kernel_config_overrides == {"CONFIG_NFP": "n"}
        assert arm.kernel_config_whiteouts == {"CONFIG_XEN_PVH"}

    def test_moves_only_its_arch_hashes(self, tmp_targets: Path) -> None:
        self._write(tmp_targets, None)
        before = {
            (arch, art): _make_config(tmp_targets, arch=arch).input_hash(art)
            for arch in ("x86_64", "aarch64")
            for art in ("container", "kernel", "image")
        }
        self._write(tmp_targets, {"aarch64": {"CONFIG_NFP": "n"}})
        after = {
            (arch, art): _make_config(tmp_targets, arch=arch).input_hash(art)
            for arch, art in before
        }
        moved = {k for k in before if before[k] != after[k]}
        assert moved == {("aarch64", "kernel")}

    def test_must_map_arch_to_config(self, tmp_targets: Path) -> None:
        self._write(tmp_targets, {"aarch64": ["CONFIG_NFP=n"]})
        with pytest.raises(ValueError, match="arch_config"):
            _make_config(tmp_targets)


class TestAmbiguousKernelResolution:
    """A short kernel name can mean more than one built kernel."""

    def test_matching_kernel_dirs_orders_newest_first(
        self, tmp_path: Path
    ) -> None:
        from ltvm_pkg.target_config import matching_kernel_dirs

        kernels = tmp_path / "kernels"
        older = "5.14-rhel9.7-5.14.0-611.13.1.el9_7"
        newer = "5.14-rhel9.7-5.14.0-611.55.1.el9_7"
        other = "5.14-rhel9.8-5.14.0-687.39.1.el9_8"
        for d in (older, newer, other):
            (kernels / d).mkdir(parents=True)
        assert matching_kernel_dirs(kernels, "5.14-rhel9.7") == [newer, older]
        # A different short name must not be swept in.
        assert matching_kernel_dirs(kernels, "5.14-rhel9.8") == [other]

    def test_a_prebuilt_kernel_is_only_named_in_full(
        self, tmp_path: Path
    ) -> None:
        """Its name sorts above ltvm's own build of the same version,
        so a short name used to pick it."""
        from ltvm_pkg.target_config import resolve_kernel_dir

        kernels = tmp_path / "kernels"
        own = "5.14-rhel9.7-5.14.0-611.13.1.el9_7"
        rpm = f"{own}_lustre.x86_64"
        for d in (own, rpm):
            (kernels / d).mkdir(parents=True)
        meta = kernels / rpm / "meta.json"
        meta.write_text('{"prebuilt": true}')
        assert resolve_kernel_dir(kernels, "5.14-rhel9.7") == own
        assert resolve_kernel_dir(kernels, rpm) == rpm
        (kernels / own).rmdir()
        assert resolve_kernel_dir(kernels, "5.14-rhel9.7") == "5.14-rhel9.7"
        for text in ("{}", "[]", "{", '{"prebuilt": false}'):
            meta.write_text(text)
            assert resolve_kernel_dir(kernels, "5.14-rhel9.7") == rpm

    def test_ambiguity_warns_once(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One artifacts dir is shared by every checkout on the machine,
        so two trees declaring different point releases leave two dirs
        under one short name.  Resolution picks one; say which.
        """
        import ltvm_pkg.target_config as cfg

        kernels = tmp_path / "kernels"
        for d in (
            "5.14-rhel9.7-5.14.0-611.13.1.el9_7",
            "5.14-rhel9.7-5.14.0-611.55.1.el9_7",
        ):
            (kernels / d).mkdir(parents=True)
        cfg._AMBIGUITY_WARNED.clear()
        with caplog.at_level("WARNING", logger="ltvm"):
            first = cfg.resolve_kernel_dir(kernels, "5.14-rhel9.7")
            cfg.resolve_kernel_dir(kernels, "5.14-rhel9.7")
        assert first == "5.14-rhel9.7-5.14.0-611.55.1.el9_7"
        warnings = [r for r in caplog.records if "matches 2" in r.getMessage()]
        assert len(warnings) == 1, "should warn once per name, not per call"
        assert "611.13.1" in warnings[0].getMessage()

    def test_unambiguous_resolution_is_quiet(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        import ltvm_pkg.target_config as cfg

        kernels = tmp_path / "kernels"
        (kernels / "5.14-rhel9.7-5.14.0-611.55.1.el9_7").mkdir(parents=True)
        cfg._AMBIGUITY_WARNED.clear()
        with caplog.at_level("WARNING", logger="ltvm"):
            cfg.resolve_kernel_dir(kernels, "5.14-rhel9.7")
        assert not [r for r in caplog.records if "matches" in r.getMessage()]

    def test_default_kernel_resolution_is_quiet(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Ambiguity is only worth reporting for a name the user typed.

        The warning's advice is "pass --kernel", which is no advice at
        all when the short name came from the target's own default --
        and `ltvm create` already prints the kernel dir it resolved.
        """
        import ltvm_pkg.target_config as cfg

        kernels = tmp_path / "kernels"
        for d in (
            "5.14-rhel9.7-5.14.0-611.13.1.el9_7",
            "5.14-rhel9.7-5.14.0-611.55.1.el9_7",
        ):
            (kernels / d).mkdir(parents=True)
        cfg._AMBIGUITY_WARNED.clear()
        with caplog.at_level("WARNING", logger="ltvm"):
            quiet = cfg.resolve_kernel_dir(kernels, "5.14-rhel9.7", warn=False)
        assert quiet == "5.14-rhel9.7-5.14.0-611.55.1.el9_7"
        assert not [r for r in caplog.records if "matches" in r.getMessage()]
        # The same ambiguity still warns when the caller named it.
        with caplog.at_level("WARNING", logger="ltvm"):
            cfg.resolve_kernel_dir(kernels, "5.14-rhel9.7")
        assert [r for r in caplog.records if "matches 2" in r.getMessage()]


class TestSelinuxVariant:
    def test_the_el_targets_share_one_overlay(self) -> None:
        """rocky8 (Autotest's review-dne-selinux-ssk distro) and rocky9
        boot SELinux enforcing from one image-only overlay."""
        from ltvm_pkg.target_config import TargetConfig

        for target in ("rocky8", "rocky9"):
            v = TargetConfig(target).variant("selinux")
            assert v.image_overlay is not None and v.image_overlay.is_file()
            assert v.image_overlay.name == "selinux.image.Dockerfile"
            assert v.container_overlay is None and v.pinned_kernel is None
            text = v.image_overlay.read_text()
            assert "SELINUX=enforcing" in text and "/.autorelabel" in text
