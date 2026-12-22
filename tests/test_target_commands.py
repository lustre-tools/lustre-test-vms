"""Coverage for the four target meta-commands in ltvm_pkg/cli.py:

  cmd_targets       (`ltvm target list`)
  cmd_target_show   (`ltvm target show`)
  cmd_target_export (`ltvm target export`)
  cmd_validate      (`ltvm target validate`)

These commands are mostly presentation/format logic.  Refactoring
``cli.py`` into smaller modules can silently break:

  * the JSON shape consumers script against
    (`is_default`, `built`, `local_release`, ...),
  * the kernel/variant header convention introduced by
    ``b458662`` and ``9097251`` (one Variants column, ``base`` is
    explicit, default mark only on the kernel header row),
  * the variant kernel-pin filter from ``fa38bac``
    (mofed-24 only surfaces under its pinned kernel),
  * the ``cmd_validate`` exit-code mapping
    (refuse=EXIT_ERROR, error=EXIT_NOT_FOUND, --force-compat
    flips refuse->EXIT_OK but not error),
  * the ``cmd_target_export`` argument-validation order
    (root check first, then target lookup, then format/overwrite).

The tests stub out network (``_gh_api``) and disk-touching
helpers so they stay fast and hermetic.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from ltvm_pkg import cli
from ltvm_pkg.cli import (
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    EXIT_OK,
    cmd_target_export,
    cmd_target_show,
    cmd_targets,
    cmd_validate,
)
from ltvm_pkg.cli.targets import gce_image_name
from ltvm_pkg.cli.util import host_arch as _host_arch_real
from ltvm_pkg.lustre_compat import ValidationResult
from ltvm_pkg.target_config import LustreMode

# Tests prepopulate artifact dirs and assert what the CLI reads back.
# The CLI defaults arch to host_arch() when --arch isn't passed, so
# the prepopulation has to land at the *real* host arch -- otherwise
# x86 hosts would read aarch64 dirs and vice versa.  Capture once at
# import time so test paths and the CLI lookup agree.
_HOST_ARCH = _host_arch_real()

# ---------------------------------------------------------------------------
# Targets-yaml fixture variants (rocky9 with a pinned mofed-24 variant)
# ---------------------------------------------------------------------------


def _yaml_with_variant() -> dict:
    """rocky9 with two declared kernels and a mofed-24 variant pinned
    to the second kernel."""
    return {
        "defaults": {"arch": "x86_64", "os_family": "rhel"},
        "targets": {
            "rocky9": {
                "os_name": "rocky",
                "os_version": "9.7",
                "container_image": "rockylinux:9.7",
                "srpm_url": "https://example.invalid/k",
                "status": "working",
                "kernels": {
                    "default": "5.14-rhel9.7",
                    "available": ["5.14-rhel9.7", "5.14-rhel9.5"],
                },
                "lustre": {"mode": "server_ldiskfs"},
                "variants": {
                    "mofed-24": {
                        # Overlay paths are validated lazily; using a
                        # nonexistent path here keeps the fixture
                        # minimal -- TargetConfig only stores the path.
                        "container_overlay": (
                            "rocky9/variants/mofed-24.container.Dockerfile"
                        ),
                        "image_overlay": (
                            "rocky9/variants/mofed-24.image.Dockerfile"
                        ),
                        "kernel": "5.14-rhel9.5",
                        "params": {"mofed_version": "24.10-2.1.8.0"},
                    },
                },
            },
        },
    }


def _yaml_experimental() -> dict:
    """rocky9 marked status=experimental.  cmd_targets must annotate
    the target with a ``*`` and emit the legend footer."""
    data = _yaml_with_variant()
    data["targets"]["rocky9"]["status"] = "experimental"
    return data


@pytest.fixture
def variant_targets(tmp_targets: Path) -> Path:
    """tmp_targets, but with mofed-24 declared as a pinned variant."""
    (tmp_targets / "targets" / "targets.yaml").write_text(
        yaml.dump(_yaml_with_variant(), default_flow_style=False)
    )
    # The variant overlay paths reference rocky9/variants/...; create
    # them as empty files so any code that probes them doesn't trip.
    variants_dir = tmp_targets / "targets" / "rocky9" / "variants"
    variants_dir.mkdir(parents=True, exist_ok=True)
    (variants_dir / "mofed-24.container.Dockerfile").write_text("# stub\n")
    (variants_dir / "mofed-24.image.Dockerfile").write_text("# stub\n")
    return tmp_targets


@pytest.fixture
def experimental_targets(tmp_targets: Path) -> Path:
    """tmp_targets with rocky9 set to status=experimental."""
    (tmp_targets / "targets" / "targets.yaml").write_text(
        yaml.dump(_yaml_experimental(), default_flow_style=False)
    )
    variants_dir = tmp_targets / "targets" / "rocky9" / "variants"
    variants_dir.mkdir(parents=True, exist_ok=True)
    (variants_dir / "mofed-24.container.Dockerfile").write_text("# stub\n")
    (variants_dir / "mofed-24.image.Dockerfile").write_text("# stub\n")
    return tmp_targets


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _patch_cfg_paths(tmp_targets: Path) -> Any:
    """Return a context manager that retargets target_config's module
    constants at the fixture's tmp dir.
    """
    from contextlib import ExitStack

    import ltvm_pkg.target_config as cfg

    es = ExitStack()
    es.enter_context(patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"))
    es.enter_context(
        patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts")
    )
    es.enter_context(
        patch.object(
            cfg,
            "TARGETS_YAML",
            tmp_targets / "targets" / "targets.yaml",
        )
    )
    return es


def _ns(**kw: Any) -> argparse.Namespace:
    """Minimal argparse.Namespace with the common fields these
    commands look for, plus any caller-supplied overrides."""
    base: dict[str, Any] = {
        "json": False,
        "target": "rocky9",
        "arch": None,
        "variant": "base",
        "kernel": None,
        "mofed_version": None,
        "force_compat": False,
        "lustre_tree": None,
        "force": False,
        "format": "qcow2",
        "output": None,
        # Text tests exercise the full listing regardless of the arch
        # of the machine running the suite; arch-scoping behavior has
        # its own dedicated tests.
        "all_arches": True,
    }
    base.update(kw)
    return argparse.Namespace(**base)


# ===========================================================================
# cmd_targets -- `ltvm target list`
# ===========================================================================


class TestCmdTargetsJsonShape:
    """Refactor-safety: every JSON consumer expects this exact key
    set on every row.  Renaming any of these silently breaks
    scripts that scrape ``ltvm target list --json``."""

    def test_json_top_level_is_list(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("no net")),
        ):
            rc = cmd_targets(_ns(json=True))
        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        # The historical contract: top-level is a flat list of rows,
        # not a dict keyed by target.  Splitting cli.py must not
        # turn this into {"targets": [...]} (cmd_status's shape).
        assert isinstance(payload, list)
        assert all(isinstance(r, dict) for r in payload)

    def test_json_row_keys(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("no net")),
        ):
            cmd_targets(_ns(json=True))
        payload = json.loads(capsys.readouterr().out)
        # Every row -- header or variant -- carries this contract.
        expected = {
            "name",
            "arch",
            "status",
            "kernel",
            "variant",
            "is_default",
            "server",
            "default_kernel",
            "lustre_mode",
            "available",
            "built",
            "local_release",
            "remote_release",
            "storage",
            "cold_path",
        }
        for row in payload:
            assert expected.issubset(row.keys()), (
                f"row missing keys: {expected - set(row)}; row={row}"
            )

    def test_one_default_per_target(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """Exactly one row per target has ``is_default=True`` and it
        is the kernel-header row (variant=None) for the default
        kernel.  Variant rows under the default kernel must NOT
        carry the default mark."""
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("no net")),
        ):
            cmd_targets(_ns(json=True))
        rows = json.loads(capsys.readouterr().out)
        defaults = [r for r in rows if r["is_default"]]
        assert len(defaults) == 1, (
            f"expected exactly one is_default row, got {len(defaults)}"
        )
        d = defaults[0]
        assert d["variant"] is None, (
            "is_default should sit on the kernel-header row, not a "
            f"variant row; got variant={d['variant']!r}"
        )
        assert d["kernel"] == "5.14-rhel9.7"

    def test_pinned_variant_skipped_under_other_kernels(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """mofed-24 is pinned to 5.14-rhel9.5, so it must NOT appear
        as a variant row under 5.14-rhel9.7.  Regression guard for
        applicable_kernels() integration."""
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("no net")),
        ):
            cmd_targets(_ns(json=True))
        rows = json.loads(capsys.readouterr().out)
        rhel97_variants = {
            r["variant"]
            for r in rows
            if r["kernel"] == "5.14-rhel9.7" and r["variant"] is not None
        }
        rhel95_variants = {
            r["variant"]
            for r in rows
            if r["kernel"] == "5.14-rhel9.5" and r["variant"] is not None
        }
        assert "mofed-24" not in rhel97_variants
        assert "mofed-24" in rhel95_variants
        # base must always be present alongside any pinned variant.
        assert "base" in rhel97_variants
        assert "base" in rhel95_variants

    def test_header_row_has_blank_local_remote(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """Per-kernel header rows carry no local/remote info -- those
        belong to the variant rows below."""
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("no net")),
        ):
            cmd_targets(_ns(json=True))
        rows = json.loads(capsys.readouterr().out)
        headers = [r for r in rows if r["variant"] is None]
        assert headers, "expected at least one kernel-header row"
        for h in headers:
            assert h["local_release"] == "-"
            assert h["remote_release"] == "-"
            assert h["available"] == ""
            assert h["built"] is False

    def test_unreachable_remote_marks_question_mark(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """When _gh_api raises, every variant row must report
        remote_release='?' (not '-' -- that would mean 'no release
        available' rather than 'we don't know').  Scripts use this
        to retry vs. give up."""
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("no net")),
        ):
            cmd_targets(_ns(json=True))
        rows = json.loads(capsys.readouterr().out)
        variant_rows = [r for r in rows if r["variant"] is not None]
        assert variant_rows
        assert all(r["remote_release"] == "?" for r in variant_rows)


def _seed_image_meta(
    tmp_targets: Path,
    target: str,
    kernel: str,
    *,
    arch: str = _HOST_ARCH,
    variant: str | None = None,
    with_lustre: object = None,
    lustre_version: object = None,
) -> None:
    """Seed a minimal image meta.json on disk.

    Mirrors the real layout:
        artifacts/<target>/<arch>/images/<kernel>/[<variant>/]meta.json
    ``arch`` defaults to the real host arch so commands that resolve
    via ``host_arch()`` (cmd_target_show, build, fetch) read what's
    seeded.  Tests that exercise ``cmd_targets`` -- which iterates
    every target at its YAML-declared arch (``x86_64`` in the
    fixture) -- must pass ``arch="x86_64"`` explicitly.
    Callers control whether the image declares Lustre (`with_lustre`
    and `lustre_version` -- None mimics the --no-lustre build path).
    Also seeds the paired kernel meta so cmd_targets sees the kernel
    as built (its `built=` path for the base row reads the kernel
    meta, not the image meta).
    """
    kdir = tmp_targets / "artifacts" / target / arch / "kernels" / kernel
    kdir.mkdir(parents=True, exist_ok=True)
    (kdir / "meta.json").write_text("{}")
    img_dir = tmp_targets / "artifacts" / target / arch / "images" / kernel
    if variant and variant != "base":
        img_dir = img_dir / variant
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "meta.json").write_text(
        json.dumps(
            {
                "target": target,
                "input_hash": "x" * 16,
                "with_lustre": with_lustre,
                "lustre_version": lustre_version,
            }
        )
    )


class TestCmdTargetsLustreMissing:
    """A built image with no Lustre baked in (the --no-lustre build
    path or a pre-Lustre-staging fetch) produces VMs that can't mount
    Lustre.  cmd_targets flags these with `yes*` on the Local column
    and includes a legend footer explaining the marker."""

    def test_json_lustre_missing_flagged(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        # Seed a built image WITHOUT lustre, and a second one WITH.
        # cmd_targets iterates targets at their YAML-declared arch
        # (x86_64 in the fixture); seed at that arch so the command
        # actually finds these meta.json files.
        _seed_image_meta(
            variant_targets,
            "rocky9",
            "5.14-rhel9.7",
            arch="x86_64",
            with_lustre=None,
            lustre_version=None,  # --no-lustre build
        )
        _seed_image_meta(
            variant_targets,
            "rocky9",
            "5.14-rhel9.5",
            arch="x86_64",
            with_lustre="/some/tree",
            lustre_version="2.8.0",
        )
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            cmd_targets(_ns(json=True))
        rows = json.loads(capsys.readouterr().out)
        by_key = {
            (r["kernel"], r["variant"]): r
            for r in rows
            if r["variant"] is not None
        }
        # rhel9.7 base row: lustre missing
        assert by_key[("5.14-rhel9.7", "base")]["lustre_missing"] is True
        # rhel9.5 base row: lustre present
        assert by_key[("5.14-rhel9.5", "base")]["lustre_missing"] is False

    def test_text_check_star_marker(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """The Local column shows `\u2713*` for no-lustre images and the
        legend footer explains it.  `\u2713` (plain) for good images."""
        _seed_image_meta(
            variant_targets,
            "rocky9",
            "5.14-rhel9.7",
            arch="x86_64",
            with_lustre=None,
            lustre_version=None,
        )
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            cmd_targets(_ns(json=False))
        out = capsys.readouterr().out
        # `✓*` (Local column) for the no-lustre row.
        assert "\u2713*" in out
        # Legend footer must explain the marker so the user can act.
        assert "\u2713* = image does NOT have Lustre baked in" in out

    def test_text_no_marker_when_lustre_present(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        _seed_image_meta(
            variant_targets,
            "rocky9",
            "5.14-rhel9.7",
            arch="x86_64",
            with_lustre="/x",
            lustre_version="2.8.0",
        )
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            cmd_targets(_ns(json=False))
        out = capsys.readouterr().out
        assert "\u2713*" not in out  # no false positive


class TestCmdTargetsTextOutput:
    """Refactor-safety: the text table is the human-facing surface
    of `target list`.  Column order, presence of the legend, and
    the convention that ``yes`` appears once per target on the
    kernel header row are easy to break unintentionally."""

    def test_block_header_and_columns(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """Block layout: a per-(target, arch) header line in words,
        then a Kernel/Local/Remote/State column line."""
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("no net")),
        ):
            cmd_targets(_ns(json=False))
        out = capsys.readouterr().out
        lines = out.splitlines()
        # Block header: "<target> (<arch>) -- <humanized mode>, <os>"
        assert lines[0].startswith("rocky9 (")
        assert "Lustre server (ldiskfs backend)" in lines[0]
        # Raw enum values must not leak into the human output.
        assert "server_ldiskfs" not in out
        # Column line follows the block header.
        assert "Kernel" in lines[1]
        assert "Local" in lines[1]
        assert "Remote" in lines[1]
        assert "State" in lines[1]
        # Legend explains the columns and the State verbs.
        assert "Local = built on this machine" in out
        assert "State: ready" in out

    def test_default_marked_once_in_words(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """The default kernel is marked with a literal ``(default)``
        suffix, exactly once, on the default kernel's line."""
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("no net")),
        ):
            cmd_targets(_ns(json=False))
        out = capsys.readouterr().out
        marked = [ln for ln in out.splitlines() if "(default)" in ln]
        assert len(marked) == 1, (
            f"expected exactly one '(default)' line; got {marked}"
        )
        assert "5.14-rhel9.7" in marked[0]

    def test_variants_indent_under_kernel(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """Non-base variants render as indented lines under their
        kernel; ``base`` is the kernel line itself and never appears
        as a row."""
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("no net")),
        ):
            cmd_targets(_ns(json=False))
        out = capsys.readouterr().out
        lines = out.splitlines()
        mofed = [ln for ln in lines if ln.startswith("    mofed-24")]
        assert mofed, f"expected an indented mofed-24 line: {lines}"
        # No line renders a literal 'base' row.
        assert not [ln for ln in lines if ln.strip().startswith("base")]

    def test_no_targets_prints_friendly_message(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with (
            patch.object(cli, "list_targets", return_value=[]),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            rc = cmd_targets(_ns(json=False))
        assert rc == EXIT_OK
        assert "No targets" in capsys.readouterr().out

    def test_no_targets_json_is_empty_list(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """JSON shape must stay [] (empty list), not {} or null --
        scripts iterate with ``for row in payload``."""
        with (
            patch.object(cli, "list_targets", return_value=[]),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            rc = cmd_targets(_ns(json=True))
        assert rc == EXIT_OK
        assert json.loads(capsys.readouterr().out) == []

    def test_experimental_marker_and_legend(
        self,
        capsys: pytest.CaptureFixture[str],
        experimental_targets: Path,
    ) -> None:
        """An experimental target shows ``*`` next to its name and
        the legend footer is emitted."""
        with (
            _patch_cfg_paths(experimental_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("no net")),
        ):
            cmd_targets(_ns(json=False))
        out = capsys.readouterr().out
        assert "rocky9*" in out
        assert "experimental" in out

    def test_unreachable_legend(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """When the remote is unreachable, the ``?`` legend is shown."""
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("no net")),
        ):
            cmd_targets(_ns(json=False))
        out = capsys.readouterr().out
        assert "remote status unknown" in out

    def test_target_load_error_surfaces_in_table(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """If TargetConfig raises ValueError for a listed target, its
        row contains an 'error: ...' message rather than aborting
        the whole listing."""
        with (
            patch.object(cli, "list_targets", return_value=["bogus"]),
            patch.object(
                cli,
                "TargetConfig",
                side_effect=ValueError("bad yaml"),
            ),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            rc = cmd_targets(_ns(json=False))
        assert rc == EXIT_OK
        out = capsys.readouterr().out
        assert "bogus" in out
        assert "error" in out


class TestCmdTargetsColdStorage:
    """An arch dir `ltvm target archive` moved to cold storage is listed
    as cold, with where it is, as `build status` lists it: the same
    ``storage``/``cold_path`` fields (storage.storage_fields) on every
    JSON row, and a ``[cold]`` block header in the text."""

    @pytest.fixture
    def cold(
        self,
        variant_targets: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> Path:
        from ltvm_pkg import storage

        cold = variant_targets / "cold"
        cold.mkdir()
        conf = variant_targets / "ltvm.conf"
        conf.write_text(f"[storage]\ncold = {cold}\n")
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
        storage._warned.clear()
        _seed_image_meta(
            variant_targets,
            "rocky9",
            "5.14-rhel9.7",
            arch="x86_64",
            with_lustre="/x",
            lustre_version="2.17.0",
        )
        return cold

    def _list(self, tmp_targets: Path, *, json_out: bool) -> None:
        with (
            _patch_cfg_paths(tmp_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("no net")),
        ):
            assert cmd_targets(_ns(json=json_out)) == EXIT_OK

    def _archive(self) -> None:
        from ltvm_pkg import storage

        with patch.object(storage, "_vm_running", return_value=False):
            storage.move_target(
                "rocky9", "x86_64", to_cold=True, say=lambda _: None
            )

    def test_hot_by_default(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
        cold: Path,
    ) -> None:
        self._list(variant_targets, json_out=True)
        rows = json.loads(capsys.readouterr().out)
        assert rows and all(r["storage"] == "hot" for r in rows)
        assert all(r["cold_path"] is None for r in rows)
        self._list(variant_targets, json_out=False)
        out = capsys.readouterr().out
        assert "[cold]" not in out and "archived in" not in out

    def test_json_marks_every_row_of_the_archived_arch(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
        cold: Path,
    ) -> None:
        with _patch_cfg_paths(variant_targets):
            self._archive()
        self._list(variant_targets, json_out=True)
        rows = json.loads(capsys.readouterr().out)
        where = str(cold / "rocky9" / "x86_64")
        mine = [r for r in rows if r["arch"] == "x86_64"]
        assert mine and all(r["storage"] == "cold" for r in mine)
        assert all(r["cold_path"] == where for r in mine)
        # Still built and usable: archive leaves a symlink behind.
        base = next(
            r
            for r in mine
            if r["kernel"] == "5.14-rhel9.7" and r["variant"] == "base"
        )
        assert base["built"] is True and base["available"] == "ready"

    def test_text_header_path_and_legend(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
        cold: Path,
    ) -> None:
        with _patch_cfg_paths(variant_targets):
            self._archive()
        self._list(variant_targets, json_out=False)
        out = capsys.readouterr().out
        lines = out.splitlines()
        hdr = next(i for i, ln in enumerate(lines) if ln.startswith("rocky9"))
        assert lines[hdr].startswith("rocky9 (x86_64) -- ")
        assert lines[hdr].endswith(" [cold]")
        assert lines[hdr + 1] == f"  archived in {cold / 'rocky9' / 'x86_64'}"
        assert "Kernel" in lines[hdr + 2]
        assert re.search(r"5\.14-rhel9\.7 \(default\)\s+\u2713\s", out)
        assert "[cold] = archived to cold storage" in out
        assert "ltvm target restore <target> --arch <arch>" in out

    def test_agrees_with_build_status(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
        cold: Path,
    ) -> None:
        """Both commands take the fields from storage.storage_fields."""
        from ltvm_pkg.storage import storage_fields

        with _patch_cfg_paths(variant_targets):
            self._archive()
            arch_dir = variant_targets / "artifacts" / "rocky9" / "x86_64"
            expected = storage_fields(arch_dir)
        self._list(variant_targets, json_out=True)
        rows = json.loads(capsys.readouterr().out)
        row = next(r for r in rows if r["arch"] == "x86_64")
        assert {k: row[k] for k in expected} == expected
        assert expected["storage"] == "cold"


# ===========================================================================
# cmd_target_show -- `ltvm target show <name>`
# ===========================================================================


class TestCmdTargetShow:
    def test_json_payload_top_keys(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            rc = cmd_target_show(_ns(json=True))
        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        expected_top = {
            "name",
            "status",
            "arch",
            "os_family",
            "os_name",
            "os_version",
            "container_image",
            "lustre_mode",
            "default_mem",
            "default_kernel",
            "kernels",
            "output_dir",
        }
        assert expected_top.issubset(payload.keys())
        assert payload["name"] == "rocky9"
        assert payload["lustre_mode"] == "server_ldiskfs"
        assert payload["default_kernel"] == "5.14-rhel9.7"

    def test_json_kernels_list_shape(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            cmd_target_show(_ns(json=True))
        payload = json.loads(capsys.readouterr().out)
        ks = payload["kernels"]
        assert isinstance(ks, list)
        assert len(ks) == 2  # rhel9.7 + rhel9.5
        for k in ks:
            assert {
                "kernel",
                "is_default",
                "available",
                "built",
                "local_release",
                "remote_release",
            }.issubset(k.keys())
        defaults = [k for k in ks if k["is_default"]]
        assert len(defaults) == 1
        assert defaults[0]["kernel"] == "5.14-rhel9.7"

    def test_json_built_reflects_meta_on_disk(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """A kernel with a meta.json on disk reports built=True;
        an unbuilt kernel reports built=False."""
        # Pre-populate kernel meta for the default kernel only.
        kdir = (
            variant_targets
            / "artifacts"
            / "rocky9"
            / _HOST_ARCH
            / "kernels"
            / "5.14-rhel9.7"
        )
        kdir.mkdir(parents=True)
        (kdir / "meta.json").write_text("{}")

        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            cmd_target_show(_ns(json=True))
        payload = json.loads(capsys.readouterr().out)
        by_name = {k["kernel"]: k for k in payload["kernels"]}
        assert by_name["5.14-rhel9.7"]["built"] is True
        assert by_name["5.14-rhel9.7"]["available"] == "ready"
        assert by_name["5.14-rhel9.5"]["built"] is False
        # No remote data either, so available is "build".
        assert by_name["5.14-rhel9.5"]["available"] == "build"

    def test_text_output_contains_default_marker(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            rc = cmd_target_show(_ns(json=False))
        assert rc == EXIT_OK
        out = capsys.readouterr().out
        # Header lines.
        assert "target:" in out
        assert "rocky9" in out
        assert "arch:" in out
        assert "os:" in out
        assert "container image:" in out
        # The default kernel is annotated; the non-default isn't.
        assert "(default)" in out
        # Both kernels listed.
        assert "5.14-rhel9.7" in out
        assert "5.14-rhel9.5" in out

    def test_unknown_target_returns_not_found(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            rc = cmd_target_show(_ns(target="no_such_target"))
        # _load_target maps ValueError -> EXIT_NOT_FOUND.
        assert rc == EXIT_NOT_FOUND

    def test_json_omits_local_remote_keys_when_unbuilt(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """For an unbuilt kernel with no remote release, both
        local_release and remote_release should be the sentinel '-'
        (not missing -- consumers want a stable shape)."""
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            cmd_target_show(_ns(json=True))
        payload = json.loads(capsys.readouterr().out)
        for k in payload["kernels"]:
            # local default is '-' (no .ltvm-release-tag); remote
            # is '?' when _gh_api raised (network unreachable).
            assert k["local_release"] == "-"
            assert k["remote_release"] == "?"


# ===========================================================================
# cmd_validate -- `ltvm target validate`
# ===========================================================================


def _vresult(status: str, message: str = "msg") -> ValidationResult:
    return ValidationResult(
        status=status,  # type: ignore[arg-type]
        mode=LustreMode.SERVER_LDISKFS,
        kernel_version="5.14.0-test",
        matched_in=None,
        message=message,
    )


class TestCmdValidateExitCodes:
    """The exit-code mapping is part of the public CLI contract:
    scripts read $? to decide whether a build can proceed.  Any
    refactor that swaps these around silently breaks CI.

      ok           -> 0   (EXIT_OK)
      best_effort  -> 0   (EXIT_OK; warning-only)
      refuse       -> 1   (EXIT_ERROR; overridable with --force-compat)
      error        -> 2   (EXIT_NOT_FOUND; NOT overridable)
    """

    def _run(
        self,
        tmp_targets: Path,
        lustre_tree: Path,
        status: str,
        force: bool = False,
        use_json: bool = False,
    ) -> tuple[int, str]:
        with (
            _patch_cfg_paths(tmp_targets),
            patch.object(
                cli,
                "validate_target",
                return_value=_vresult(status, "msg"),
            ),
        ):
            ns = _ns(
                json=use_json,
                lustre_tree=str(lustre_tree),
                force_compat=force,
            )
            rc = cmd_validate(ns)
        return rc, ""

    def test_ok(self, tmp_targets: Path, lustre_tree: Path) -> None:
        rc, _ = self._run(tmp_targets, lustre_tree, "ok")
        assert rc == EXIT_OK

    def test_best_effort_is_ok(
        self,
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        rc, _ = self._run(tmp_targets, lustre_tree, "best_effort")
        assert rc == EXIT_OK

    def test_refuse_returns_error(
        self,
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        rc, _ = self._run(tmp_targets, lustre_tree, "refuse")
        assert rc == EXIT_ERROR

    def test_refuse_with_force_returns_ok(
        self,
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """--force-compat downgrades a refuse to EXIT_OK so the next
        build step can proceed."""
        rc, _ = self._run(tmp_targets, lustre_tree, "refuse", force=True)
        assert rc == EXIT_OK

    def test_error_returns_not_found(
        self,
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """``error`` (parse/IO failure) is intentionally distinct
        from ``refuse`` (Lustre says no): scripts retry the former,
        not the latter."""
        rc, _ = self._run(tmp_targets, lustre_tree, "error")
        assert rc == EXIT_NOT_FOUND

    def test_error_not_overridable_by_force(
        self,
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """--force-compat must NOT silence ``error`` -- those are
        IO/parse problems and a build attempt would fail anyway."""
        rc, _ = self._run(tmp_targets, lustre_tree, "error", force=True)
        assert rc == EXIT_NOT_FOUND


class TestCmdValidateOutput:
    def test_json_payload_keys(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        with (
            _patch_cfg_paths(tmp_targets),
            patch.object(
                cli,
                "validate_target",
                return_value=_vresult("ok", "all good"),
            ),
        ):
            cmd_validate(_ns(json=True, lustre_tree=str(lustre_tree)))
        payload = json.loads(capsys.readouterr().out)
        assert set(payload) == {
            "status",
            "mode",
            "kernel_version",
            "matched_in",
            "message",
        }
        assert payload["status"] == "ok"
        assert payload["message"] == "all good"
        # mode is serialised via .value, not the Enum repr.
        assert payload["mode"] == "server_ldiskfs"

    def test_text_status_tag(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """Text output prefixes the message with [status]."""
        with (
            _patch_cfg_paths(tmp_targets),
            patch.object(
                cli,
                "validate_target",
                return_value=_vresult("ok", "compatible"),
            ),
        ):
            cmd_validate(_ns(lustre_tree=str(lustre_tree)))
        out = capsys.readouterr().out
        assert "[ok]" in out
        assert "compatible" in out

    def test_text_force_override_message(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """When --force-compat overrides a refuse, the line is
        prefixed with ``--force-compat:`` so logs make the
        override obvious."""
        with (
            _patch_cfg_paths(tmp_targets),
            patch.object(
                cli,
                "validate_target",
                return_value=_vresult("refuse", "bad combo"),
            ),
        ):
            cmd_validate(_ns(lustre_tree=str(lustre_tree), force_compat=True))
        out = capsys.readouterr().out
        assert "--force-compat" in out
        assert "bad combo" in out

    def test_invalid_lustre_tree_returns_error(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        """If --lustre-tree points at a directory without
        lustre/kernel_patches/, _resolve_lustre_tree returns an
        error message and cmd_validate maps that to EXIT_ERROR."""
        bogus = tmp_path / "not-a-lustre-tree"
        bogus.mkdir()
        with _patch_cfg_paths(tmp_targets):
            rc = cmd_validate(_ns(lustre_tree=str(bogus)))
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "lustre" in err.lower() or "kernel_patches" in err

    def test_unknown_target_returns_not_found(
        self,
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        with _patch_cfg_paths(tmp_targets):
            rc = cmd_validate(_ns(target="bogus", lustre_tree=str(lustre_tree)))
        assert rc == EXIT_NOT_FOUND


# ===========================================================================
# cmd_target_export -- `ltvm target export`
# ===========================================================================


class TestCmdTargetExport:
    @pytest.fixture(autouse=True)
    def _no_sudo_prompt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from ltvm_pkg import priv

        monkeypatch.setattr(priv, "sudo_prime", lambda reason: None)

    """cmd_target_export wraps image_export.export_image with the
    standard CLI surface (root check, target lookup, output-path
    defaulting, error mapping).  All disk work is mocked -- the
    image_export internals are exercised in test_image_export.py."""

    def test_non_root_primes_sudo_in_interactive_mode(
        self,
        variant_targets: Path,
    ) -> None:
        """Non-root invocation no longer refuses up front.  The CLI
        primes sudo (single password prompt) and lets sudo_run elevate
        the individual losetup/mount calls."""
        from ltvm_pkg import priv

        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli.os, "getuid", return_value=1000),
            patch.object(priv, "sudo_prime") as sp,
            patch(
                "ltvm_pkg.image_export.export_image",
                side_effect=RuntimeError("stubbed"),
            ),
        ):
            rc = cmd_target_export(_ns(target="rocky9"))
        sp.assert_called_once()
        # Downstream error surfaces normally; no early "needs root" exit.
        assert rc == EXIT_ERROR

    def test_non_root_json_mode_skips_sudo_prime(
        self,
        variant_targets: Path,
    ) -> None:
        """JSON output skips the interactive sudo_prime so the
        password prompt doesn't clobber the structured stream;
        sudo_run will still elevate individual operations if needed."""
        from ltvm_pkg import priv

        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli.os, "getuid", return_value=1000),
            patch.object(priv, "sudo_prime") as sp,
            patch(
                "ltvm_pkg.image_export.export_image",
                side_effect=RuntimeError("stubbed"),
            ),
        ):
            rc = cmd_target_export(_ns(target="rocky9", json=True))
        sp.assert_not_called()
        assert rc == EXIT_ERROR

    def test_unknown_target_returns_not_found(
        self,
        variant_targets: Path,
    ) -> None:
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli.os, "getuid", return_value=0),
        ):
            rc = cmd_target_export(_ns(target="no_such_target"))
        assert rc == EXIT_NOT_FOUND

    def test_overwrite_guard_maps_to_error_with_hint(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
        tmp_path: Path,
    ) -> None:
        """A FileExistsError from export_image becomes EXIT_ERROR
        with the ``--force`` hint in the user-visible output."""
        out_file = tmp_path / "exists.qcow2"
        out_file.write_text("preexisting")

        def boom(*a: Any, **kw: Any) -> None:
            raise FileExistsError(f"refuse to overwrite {out_file}")

        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli.os, "getuid", return_value=0),
            patch(
                "ltvm_pkg.image_export.export_image",
                side_effect=boom,
            ),
        ):
            rc = cmd_target_export(_ns(output=str(out_file), force=False))
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "--force" in err

    def test_runtime_error_from_export_returns_error(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
        tmp_path: Path,
    ) -> None:
        """RuntimeError / FileNotFoundError / ValueError from
        export_image are captured and re-emitted as EXIT_ERROR."""
        out_file = tmp_path / "out.qcow2"

        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli.os, "getuid", return_value=0),
            patch(
                "ltvm_pkg.image_export.export_image",
                side_effect=RuntimeError("parted blew up"),
            ),
        ):
            rc = cmd_target_export(_ns(output=str(out_file)))
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "parted blew up" in err

    def test_default_output_path_uses_image_dir(
        self,
        variant_targets: Path,
        tmp_path: Path,
    ) -> None:
        """When --output is not passed, the export defaults to
        ``artifacts/<target>/<arch>/images/<kernel>/bootable-<kernel>.<ext>``.
        The path the CLI passes to export_image must match that
        layout, otherwise ``ltvm target list`` won't find the file
        for accounting."""
        # Create the image dir + a fake bootable file at the expected
        # path so the post-export stat() succeeds.
        kname = "5.14-rhel9.7"
        img_dir = (
            variant_targets
            / "artifacts"
            / "rocky9"
            / _HOST_ARCH
            / "images"
            / kname
        )
        img_dir.mkdir(parents=True)
        expected = img_dir / f"bootable-{kname}.qcow2"
        expected.write_bytes(b"\0" * 1024)

        captured: dict[str, Path] = {}

        def fake_export(tc: Any, kernel: Any, out: Path, **kw: Any) -> Path:
            captured["out"] = out
            return out

        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli.os, "getuid", return_value=0),
            patch(
                "ltvm_pkg.image_export.export_image",
                side_effect=fake_export,
            ),
        ):
            rc = cmd_target_export(_ns(json=True))
        assert rc == EXIT_OK
        assert captured["out"].name == f"bootable-{kname}.qcow2"
        assert captured["out"].parent == img_dir.resolve()

    def test_format_raw_changes_extension(
        self,
        variant_targets: Path,
    ) -> None:
        """--format raw must default the output extension to .raw,
        not .qcow2."""
        kname = "5.14-rhel9.7"
        img_dir = (
            variant_targets
            / "artifacts"
            / "rocky9"
            / _HOST_ARCH
            / "images"
            / kname
        )
        img_dir.mkdir(parents=True)
        expected = img_dir / f"bootable-{kname}.raw"
        expected.write_bytes(b"\0" * 1024)

        captured: dict[str, Path] = {}

        def fake_export(tc: Any, kernel: Any, out: Path, **kw: Any) -> Path:
            captured["out"] = out
            captured["fmt"] = kw.get("image_format")
            return out

        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli.os, "getuid", return_value=0),
            patch(
                "ltvm_pkg.image_export.export_image",
                side_effect=fake_export,
            ),
        ):
            cmd_target_export(_ns(format="raw"))
        assert captured["out"].name.endswith(".raw")
        assert captured["fmt"] == "raw"

    def test_success_json_payload(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
        tmp_path: Path,
    ) -> None:
        """Successful export emits the documented JSON payload."""
        out_file = tmp_path / "myout.qcow2"
        out_file.write_bytes(b"\0" * (2 * 1024 * 1024))

        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli.os, "getuid", return_value=0),
            patch(
                "ltvm_pkg.image_export.export_image",
                return_value=out_file,
            ),
        ):
            rc = cmd_target_export(_ns(json=True, output=str(out_file)))
        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["target"] == "rocky9"
        assert payload["format"] == "qcow2"
        assert payload["path"] == str(out_file)
        assert payload["size_mb"] == 2.0
        assert "kernel" in payload


class TestCmdTargetsArchScoping:
    """Text output shows only the host arch by default; other arches
    collapse into a closing note.  --all-arches renders every arch in
    separate, non-interleaved sections."""

    def test_default_hides_other_arches_with_note(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        # Anchor the target to x86_64 on disk (without this,
        # _archs_for falls back to the host arch and nothing differs).
        (variant_targets / "artifacts" / "rocky9" / "x86_64" / "kernels").mkdir(
            parents=True
        )
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
            patch(
                "ltvm_pkg.cli.util.host_arch",
                return_value="aarch64",
            ),
        ):
            cmd_targets(_ns(all_arches=False))
        out = capsys.readouterr().out
        # Fixture rows are x86_64; host is aarch64 -> blocks hidden
        # (no x86_64 block header; the arch may still appear in the
        # closing note, which is the point).
        assert "rocky9 (x86_64)" not in out
        assert "--all-arches" in out
        assert "x86_64" in out  # the note names the hidden arch

    def test_default_shows_host_arch_without_note(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
            patch(
                "ltvm_pkg.cli.util.host_arch",
                return_value="x86_64",
            ),
        ):
            cmd_targets(_ns(all_arches=False))
        out = capsys.readouterr().out
        assert "rocky9 (x86_64)" in out
        assert "--all-arches" not in out

    def test_all_arches_renders_separate_sections(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """With artifacts on two arches, each arch gets its own
        section heading and blocks never interleave."""
        # Seed both arches explicitly so rocky9 lists under each.
        for a in ("aarch64", "x86_64"):
            (variant_targets / "artifacts" / "rocky9" / a / "kernels").mkdir(
                parents=True
            )
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            cmd_targets(_ns(all_arches=True))
        out = capsys.readouterr().out
        lines = out.splitlines()
        assert "===== aarch64 =====" in lines
        assert "===== x86_64 =====" in lines
        # No interleaving: every aarch64 block line precedes the
        # x86_64 section heading.
        x86_section = lines.index("===== x86_64 =====")
        for i, ln in enumerate(lines):
            if "(aarch64)" in ln:
                assert i < x86_section, (
                    f"aarch64 block after x86_64 section: {ln}"
                )
            if "(x86_64)" in ln:
                assert i > x86_section, f"x86_64 block before its section: {ln}"


class TestCmdTargetsKernelPresenceFilter:
    """Default text view hides declared kernels with nothing built or
    published; --all-kernels restores the full declared list.  The
    filter must NOT run when GitHub is unreachable (remote presence
    unknowable) -- that case is covered by the legacy text tests,
    which all mock _gh_api as raising."""

    def _seed_kernel_meta(self, root: Path, kernel: str) -> None:
        d = root / "artifacts" / "rocky9" / "x86_64" / "kernels" / kernel
        d.mkdir(parents=True, exist_ok=True)
        (d / "meta.json").write_text('{"target": "rocky9"}')

    def test_default_hides_absent_kernels_with_note(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        # 9.7 built locally; 9.5 nowhere; GitHub reachable, no releases.
        self._seed_kernel_meta(variant_targets, "5.14-rhel9.7")
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", return_value=[]),
        ):
            cmd_targets(_ns())
        out = capsys.readouterr().out
        assert "5.14-rhel9.7" in out
        assert "5.14-rhel9.5" not in out
        assert "--all-kernels" in out  # closing note

    def test_all_kernels_shows_declared(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        self._seed_kernel_meta(variant_targets, "5.14-rhel9.7")
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", return_value=[]),
        ):
            cmd_targets(_ns(all_kernels=True))
        out = capsys.readouterr().out
        assert "5.14-rhel9.7" in out
        assert "5.14-rhel9.5" in out

    def test_empty_block_gets_placeholder(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """Nothing built or published anywhere: the target block stays
        visible with a placeholder instead of vanishing."""
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", return_value=[]),
        ):
            cmd_targets(_ns())
        out = capsys.readouterr().out
        assert "rocky9" in out
        assert "nothing built or published" in out

    def test_unreachable_skips_filter(
        self,
        capsys: pytest.CaptureFixture[str],
        variant_targets: Path,
    ) -> None:
        """GitHub down: all declared kernels stay visible (hiding
        everything unbuilt would read as 'no kernels at all')."""
        with (
            _patch_cfg_paths(variant_targets),
            patch.object(cli, "_gh_api", side_effect=Exception("net")),
        ):
            cmd_targets(_ns())
        out = capsys.readouterr().out
        assert "5.14-rhel9.7" in out
        assert "5.14-rhel9.5" in out


class TestGceImageName:
    """`ltvm target export --format gce` prints a `gcloud compute images
    create` line for the user to run.  GCE image names must match
    ``[a-z]([-a-z0-9]*[a-z0-9])?`` and be at most 63 characters, and
    kernel names carry both dots and underscores.  Only the dots were
    replaced, so the printed command was rejected as given.
    """

    GCE_RE = re.compile(r"^[a-z]([-a-z0-9]*[a-z0-9])?$")

    def test_underscores_are_replaced(self) -> None:
        """The el10_2 underscore is what broke the printed command."""
        name = gce_image_name("rocky10", "6.12-rhel10.2-6.12.0-211.47.1.el10_2")
        assert "_" not in name
        assert name == "ltvm-rocky10-6-12-rhel10-2-6-12-0-211-47-1-el10-2"
        assert self.GCE_RE.match(name)

    def test_dots_are_still_replaced(self) -> None:
        name = gce_image_name("rocky9", "5.14-rhel9.7-5.14.0-611.55.1.el9_7")
        assert "." not in name
        assert self.GCE_RE.match(name)

    def test_truncated_to_63_and_never_ends_in_a_hyphen(self) -> None:
        """Truncation must not leave a trailing hyphen, which GCE rejects."""
        name = gce_image_name("rocky10", "x" * 80)
        assert len(name) <= 63
        assert not name.endswith("-")
        assert self.GCE_RE.match(name)

    def test_trailing_separator_is_trimmed(self) -> None:
        name = gce_image_name("ubuntu2404", "6.8.0-generic_")
        assert not name.endswith("-")
        assert self.GCE_RE.match(name)

    def test_runs_of_separators_collapse(self) -> None:
        name = gce_image_name("rocky10", "6.12..0__1")
        assert "--" not in name
        assert self.GCE_RE.match(name)


class TestGceNextStepsAdvice:
    """What the export tells you about getting in must match the image."""

    def _out(self, capsys: pytest.CaptureFixture[str], **kw: bool) -> str:
        from ltvm_pkg.cli.targets import _print_gce_next_steps

        _print_gce_next_steps(
            Path("/tmp/gce-x.tar.gz"), "rocky10", "6.12-rhel10.2", **kw
        )
        return capsys.readouterr().out

    def test_agent_means_gcloud_ssh_and_no_warning(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = self._out(capsys, have_ssh_key=False, has_agent=True)
        assert "gcloud compute ssh" in out
        assert "WARNING" not in out

    def test_no_agent_no_key_warns_and_points_at_the_variant(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = self._out(capsys, have_ssh_key=False, has_agent=False)
        assert "WARNING" in out
        assert "--variant gce" in out

    def test_no_agent_with_key_is_quiet(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = self._out(capsys, have_ssh_key=True, has_agent=False)
        assert "WARNING" not in out

    def test_images_create_carries_guest_os_features(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Without UEFI_COMPATIBLE GCE boots the image through legacy
        BIOS, which on H4D cannot read the boot disk."""
        from ltvm_pkg.cli.targets import _print_gce_next_steps

        _print_gce_next_steps(
            Path("/tmp/gce-x.tar.gz"),
            "rocky10",
            "6.12-rhel10.2",
            have_ssh_key=False,
            has_agent=True,
            features=["UEFI_COMPATIBLE", "GVNIC"],
        )
        out = capsys.readouterr().out
        assert "--guest-os-features=UEFI_COMPATIBLE,GVNIC" in out

    def test_no_features_no_flag(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = self._out(capsys, have_ssh_key=True, has_agent=False)
        assert "--guest-os-features" not in out
