"""Tests for the ltvm CLI entry point.

Covers argument parsing, output formatting, subcommand dispatch,
and error handling -- all without real build infra.
"""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from tests.host_marks import x86_host  # noqa: F401

# ---------------------------------------------------------------------------
# Load the ltvm module (no .py extension -- must use SourceFileLoader)
# and the commands module where helpers now live after refactor.
# ---------------------------------------------------------------------------

_LTVM_PATH = str(Path(__file__).parent.parent / "ltvm")


def _load_ltvm() -> Any:
    loader = importlib.machinery.SourceFileLoader("ltvm", _LTVM_PATH)
    spec = importlib.util.spec_from_loader("ltvm", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


ltvm = _load_ltvm()

from ltvm_pkg.cli import (  # noqa: E402, I001
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    EXIT_OK,
    _artifact_label,
    _emit_error,
    _error,
    _load_target,
    _output,
    _resolve_lustre_tree,
    cmd_status,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run_main(argv: list[str], capsys: pytest.CaptureFixture[str]) -> int:
    """Patch sys.argv and call ltvm.main(); return exit code."""
    with patch.object(sys, "argv", ["ltvm"] + argv):
        return ltvm.main()


# ---------------------------------------------------------------------------
# Parser structure tests (no side effects)
# ---------------------------------------------------------------------------


class TestBuildParser:
    def test_returns_parser(self) -> None:
        p = ltvm.build_parser()
        assert p is not None
        assert p.prog == "ltvm"

    def test_json_flag_default_false(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["build", "status"])
        assert args.json is False

    def test_json_flag_true_when_passed(self) -> None:
        # --json is defined on each subparser (via parents=[common]),
        # so it must appear after the subcommand name.
        p = ltvm.build_parser()
        args = p.parse_args(["build", "status", "--json"])
        assert args.json is True

    def test_verbose_flag(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["build", "status", "-v"])
        assert args.verbose is True

    def test_status_subcommand_sets_func(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["build", "status"])
        assert args.func is cmd_status

    def test_build_all_target_positional(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["build", "all", "rocky9"])
        assert args.target == "rocky9"
        assert args.force is False

    def test_build_all_force_flag(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["build", "all", "rocky9", "--force"])
        assert args.force is True

    def test_list_subcommand_parsed(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["list"])
        assert args.command == "list"

    def test_deploy_subcommand(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["deploy-lustre", "myvm", "--mount"])
        assert args.vm == "myvm"
        assert args.mount is True

    @pytest.mark.parametrize("flag", ["--owner", "--owner-id"])
    def test_create_owner_flag_aliases(self, flag: str) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["create", "co1-owned", flag, "session:123"])
        assert args.owner_id == "session:123"

    def test_create_owner_defaults_to_runtime_resolution(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["create", "co1-owned"])
        assert args.owner_id is None


# ---------------------------------------------------------------------------
# --help exits 0
# ---------------------------------------------------------------------------


class TestHelp:
    def test_help_exits_zero(self) -> None:
        p = ltvm.build_parser()
        with pytest.raises(SystemExit) as exc_info:
            p.parse_args(["--help"])
        assert exc_info.value.code == 0

    def test_subcommand_help_exits_zero(self) -> None:
        p = ltvm.build_parser()
        with pytest.raises(SystemExit) as exc_info:
            p.parse_args(["build", "status", "--help"])
        assert exc_info.value.code == 0


# ---------------------------------------------------------------------------
# No subcommand: main() prints help and returns EXIT_ERROR
# ---------------------------------------------------------------------------


class TestNoSubcommand:
    def test_no_command_returns_error(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = _run_main([], capsys)
        assert rc == EXIT_ERROR

    def test_no_command_prints_usage(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run_main([], capsys)
        out = capsys.readouterr().out
        assert "ltvm" in out


# ---------------------------------------------------------------------------
# _output helper: JSON vs human-readable
# ---------------------------------------------------------------------------


class TestOutputHelper:
    def test_string_human(self, capsys: pytest.CaptureFixture[str]) -> None:
        _output("hello world", use_json=False)
        assert capsys.readouterr().out.strip() == "hello world"

    def test_string_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        _output("hello world", use_json=True)
        out = capsys.readouterr().out
        assert json.loads(out) == "hello world"

    def test_dict_human(self, capsys: pytest.CaptureFixture[str]) -> None:
        _output({"key": "val"}, use_json=False)
        assert "key: val" in capsys.readouterr().out

    def test_dict_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        _output({"key": "val"}, use_json=True)
        out = capsys.readouterr().out
        assert json.loads(out) == {"key": "val"}

    def test_list_human(self, capsys: pytest.CaptureFixture[str]) -> None:
        _output(["a", "b"], use_json=False)
        out = capsys.readouterr().out
        assert "a" in out
        assert "b" in out

    def test_list_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        _output(["a", "b"], use_json=True)
        out = capsys.readouterr().out
        assert json.loads(out) == ["a", "b"]


# ---------------------------------------------------------------------------
# _error and _not_found helpers
# ---------------------------------------------------------------------------


class TestErrorHelpers:
    def test_error_human(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = _error("something went wrong", use_json=False)
        assert rc == EXIT_ERROR
        assert "something went wrong" in capsys.readouterr().err

    def test_error_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = _error("bad thing", use_json=True)
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        payload = json.loads(err)
        assert payload["error"] == "bad thing"

    def test_error_with_hint_json(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _error("oops", use_json=True, hint="try this")
        payload = json.loads(capsys.readouterr().err)
        assert payload["hint"] == "try this"

    def test_not_found_returns_exit_not_found(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = _emit_error("no such target", use_json=False, code=EXIT_NOT_FOUND)
        assert rc == EXIT_NOT_FOUND

    def test_not_found_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        _emit_error("missing", use_json=True, code=EXIT_NOT_FOUND)
        payload = json.loads(capsys.readouterr().err)
        assert "error" in payload


# ---------------------------------------------------------------------------
# _load_target: unknown target returns EXIT_NOT_FOUND
# ---------------------------------------------------------------------------


class TestLoadTarget:
    def test_unknown_target_returns_not_found(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # TargetConfig raises ValueError for unknown target names;
        # _load_target must catch it and return EXIT_NOT_FOUND.
        def _raise(
            name: str, arch: str = "x86_64", variant: str = "base"
        ) -> None:
            raise ValueError(f"Unknown target: {name}")

        with patch("ltvm_pkg.cli.TargetConfig", side_effect=_raise):
            tc, code = _load_target("no_such_target", use_json=False)
        assert tc is None
        assert code == EXIT_NOT_FOUND


# ---------------------------------------------------------------------------
# cmd_status: mocked list_targets + TargetConfig
# ---------------------------------------------------------------------------


class TestCmdStatus:
    def test_status_no_targets_human(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch("ltvm_pkg.cli.list_targets", return_value=[]):
            rc = _run_main(["build", "status"], capsys)
        assert rc == EXIT_OK
        assert "No targets" in capsys.readouterr().out

    def test_status_no_targets_json(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # --json must follow the subcommand name
        with patch("ltvm_pkg.cli.list_targets", return_value=[]):
            rc = _run_main(["build", "status", "--json"], capsys)
        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload == {"targets": []}

    def test_status_with_target(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        """With one configured target, status table includes its name."""
        import ltvm_pkg.target_config as cfg

        # Build a real TargetConfig against tmp_targets so it won't raise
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

        with (
            patch("ltvm_pkg.cli.list_targets", return_value=["rocky9"]),
            patch("ltvm_pkg.cli.TargetConfig", return_value=tc),
            patch(
                "ltvm_pkg.cli.kernel_status",
                return_value={"built": False, "stale": True},
            ),
            patch(
                "ltvm_pkg.cli.image_status",
                return_value={"built": False, "stale": True},
            ),
        ):
            rc = _run_main(["build", "status"], capsys)

        assert rc == EXIT_OK
        out = capsys.readouterr().out
        assert "rocky9" in out


# ---------------------------------------------------------------------------
# cmd_status JSON output format
# ---------------------------------------------------------------------------


class TestCmdStatusJson:
    def test_json_output_is_valid(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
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

        with (
            patch("ltvm_pkg.cli.list_targets", return_value=["rocky9"]),
            patch("ltvm_pkg.cli.TargetConfig", return_value=tc),
            patch(
                "ltvm_pkg.cli.kernel_status",
                return_value={"built": False, "stale": True},
            ),
            patch(
                "ltvm_pkg.cli.image_status",
                return_value={"built": False, "stale": True},
            ),
        ):
            rc = _run_main(["build", "status", "--json"], capsys)

        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert "rocky9" in payload
        assert "container" in payload["rocky9"]
        assert "kernel" in payload["rocky9"]
        assert "images" in payload["rocky9"]

    def test_json_lists_built_kernels_separately(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        """build-status enumerates one image entry per built kernel dir."""
        import ltvm_pkg.target_config as cfg

        # Pre-populate two built kernel dirs under artifacts/rocky9/x86_64/kernels/
        kernels = tmp_targets / "artifacts" / "rocky9" / "x86_64" / "kernels"
        (kernels / "5.14-rhel9.7-5.14.0-611.13.1").mkdir(parents=True)
        (kernels / "5.14-rhel9.5-5.14.0-503.26.1").mkdir(parents=True)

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

        with (
            patch("ltvm_pkg.cli.list_targets", return_value=["rocky9"]),
            patch("ltvm_pkg.cli.TargetConfig", return_value=tc),
            patch(
                "ltvm_pkg.cli.kernel_status",
                return_value={"built": False, "stale": True},
            ),
        ):
            rc = _run_main(["build", "status", "--json"], capsys)

        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        # images is a list of {kernel, variant, ...} entries so variant
        # subdirs (mofed-24 etc.) can coexist with the base row under
        # the same kernel.
        images = payload["rocky9"]["images"]
        kernels = {img["kernel"] for img in images}
        assert "5.14-rhel9.7-5.14.0-611.13.1" in kernels
        assert "5.14-rhel9.5-5.14.0-503.26.1" in kernels


# ---------------------------------------------------------------------------
# _artifact_label helper
# ---------------------------------------------------------------------------


class TestArtifactLabel:
    def test_not_built(self) -> None:
        assert _artifact_label({"built": False}) == "not built"

    def test_stale(self) -> None:
        assert _artifact_label({"built": True, "stale": True}) == "stale"

    def test_current(self) -> None:
        assert _artifact_label({"built": True, "stale": False}) == "current"


# ---------------------------------------------------------------------------
# cmd_validate
# ---------------------------------------------------------------------------


class TestCmdValidate:
    def _make_lustre_tree(
        self,
        tmp_path: Path,
        *,
        which_patch: str,
        changelog: str,
        target_in: str,
    ) -> Path:
        lt = tmp_path / "lustre-release"
        (lt / "lustre/kernel_patches/targets").mkdir(parents=True)
        (lt / "lustre/kernel_patches/which_patch").write_text(which_patch)
        (lt / "lustre/ChangeLog").write_text(changelog)
        (
            lt / "lustre/kernel_patches/targets/5.14-rhel9.7.target.in"
        ).write_text(target_in)
        return lt

    _TI = (
        'lnxmaj="5.14.0"\nlnxrel="611.13.1.el9_7"\nSERIES=5.14-rhel9.7.series\n'
    )
    _WP_OK = (
        "PATCH SERIES FOR SERVER KERNELS:\n"
        "5.14-rhel9.7.series    5.14.0-611.13.1.el9  (RHEL 9.7)\n\n"
    )
    _WP_ABSENT = (
        "PATCH SERIES FOR SERVER KERNELS:\n"
        "4.18-rhel8.10.series    4.18.0-553.89.1.el8  (RHEL 8.10)\n\n"
    )
    _CL = (
        "TBD Whamcloud\n\t* version 2.18.0\n"
        "\t* Server primary kernels built and tested during release cycle:\n"
        "\t  5.14.0-611.13.1.el9  (RHEL9.7)\n"
        "\t* Other server kernels known to build and work at some point:\n"
        "\t  vanilla linux 5.4.0\n"
        "\t* Client primary kernels built and tested during release cycle:\n"
        "\t  5.14.0-611.13.1.el9\n"
        "\t* Other clients known to build on these kernels at some point:\n"
        "\t  4.18.0-348.23.1.el8\n"
    )

    def _tc(self, tmp_targets: Path) -> Any:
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
            return cfg.TargetConfig("rocky9")

    def test_ok(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        tmp_targets: Path,
    ) -> None:
        lt = self._make_lustre_tree(
            tmp_path,
            which_patch=self._WP_OK,
            changelog=self._CL,
            target_in=self._TI,
        )
        tc = self._tc(tmp_targets)
        with patch("ltvm_pkg.cli.TargetConfig", return_value=tc):
            rc = _run_main(
                ["target", "validate", "rocky9", "--lustre-tree", str(lt)],
                capsys,
            )
        assert rc == EXIT_OK
        out = capsys.readouterr().out
        assert "[ok]" in out

    def test_refuse(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        tmp_targets: Path,
    ) -> None:
        lt = self._make_lustre_tree(
            tmp_path,
            which_patch=self._WP_ABSENT,
            changelog=self._CL,
            target_in=self._TI,
        )
        tc = self._tc(tmp_targets)
        with patch("ltvm_pkg.cli.TargetConfig", return_value=tc):
            rc = _run_main(
                ["target", "validate", "rocky9", "--lustre-tree", str(lt)],
                capsys,
            )
        assert rc == EXIT_ERROR
        out = capsys.readouterr().out
        assert "[refuse]" in out

    def test_refuse_with_force_exits_zero(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        tmp_targets: Path,
    ) -> None:
        lt = self._make_lustre_tree(
            tmp_path,
            which_patch=self._WP_ABSENT,
            changelog=self._CL,
            target_in=self._TI,
        )
        tc = self._tc(tmp_targets)
        with patch("ltvm_pkg.cli.TargetConfig", return_value=tc):
            rc = _run_main(
                [
                    "target",
                    "validate",
                    "rocky9",
                    "--lustre-tree",
                    str(lt),
                    "--force-compat",
                ],
                capsys,
            )
        assert rc == EXIT_OK
        out = capsys.readouterr().out
        assert "--force-compat:" in out
        assert "[refuse]" in out

    def test_arch_forwarded_to_target_config(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        tmp_targets: Path,
    ) -> None:
        lt = self._make_lustre_tree(
            tmp_path,
            which_patch=self._WP_OK,
            changelog=self._CL,
            target_in=self._TI,
        )
        tc = self._tc(tmp_targets)
        with patch("ltvm_pkg.cli.TargetConfig", return_value=tc) as mock_tc:
            _run_main(
                [
                    "target",
                    "validate",
                    "rocky9",
                    "--arch",
                    "aarch64",
                    "--lustre-tree",
                    str(lt),
                ],
                capsys,
            )
        # validate must forward --arch like every other build cmd does;
        # otherwise an aarch64 validation runs against the x86_64 target.
        _, kwargs = mock_tc.call_args
        assert kwargs.get("arch") == "aarch64"

    def test_json_output(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        tmp_targets: Path,
    ) -> None:
        lt = self._make_lustre_tree(
            tmp_path,
            which_patch=self._WP_OK,
            changelog=self._CL,
            target_in=self._TI,
        )
        tc = self._tc(tmp_targets)
        with patch("ltvm_pkg.cli.TargetConfig", return_value=tc):
            rc = _run_main(
                [
                    "target",
                    "validate",
                    "--json",
                    "rocky9",
                    "--lustre-tree",
                    str(lt),
                ],
                capsys,
            )
        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "ok"
        assert payload["mode"] == "server_ldiskfs"
        assert payload["kernel_version"] == "5.14.0-611.13.1.el9_7"
        assert payload["matched_in"] == "which_patch_primary"
        assert payload["message"]


# ---------------------------------------------------------------------------
# update: missing target and --all
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _resolve_lustre_tree
# ---------------------------------------------------------------------------


class TestResolveLustreTree:
    def test_valid_tree(self, lustre_tree: Path) -> None:
        path, err = _resolve_lustre_tree(str(lustre_tree))
        assert err is None
        assert path == lustre_tree.resolve()

    def test_nonexistent_dir(self, tmp_path: Path) -> None:
        missing = str(tmp_path / "no_such_dir")
        path, err = _resolve_lustre_tree(missing)
        assert path is None
        assert err is not None
        assert "Not a directory" in err

    def test_dir_without_kernel_patches(self, tmp_path: Path) -> None:
        path, err = _resolve_lustre_tree(str(tmp_path))
        assert path is None
        assert err is not None
        assert "lustre/kernel_patches" in err

    def test_none_uses_cwd(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When arg is None, cwd is used; if cwd lacks kernel_patches, error."""
        monkeypatch.chdir("/tmp")
        path, err = _resolve_lustre_tree(None)
        # /tmp won't have lustre/kernel_patches, so we expect an error
        assert err is not None


# ---------------------------------------------------------------------------
# VM top-level subcommands: basic parse and dispatch checks
# ---------------------------------------------------------------------------


class TestVmSubcommands:
    def test_destroy_parses_names(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["destroy", "co1-single", "co1-other"])
        assert args.names == ["co1-single", "co1-other"]

    def test_create_parses_name_and_vcpus(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["create", "co1-single", "--vcpus", "4"])
        assert args.name == "co1-single"
        assert args.vcpus == 4

    def test_create_parses_root_size(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["create", "co1-single", "--root-size", "20G"])
        assert args.root_size == "20G"

    def test_create_root_size_defaults_to_unset(self) -> None:
        """None, not a number: vm_commands owns the default."""
        p = ltvm.build_parser()
        assert p.parse_args(["create", "co1-single"]).root_size is None

    def test_root_size_is_distinct_from_disk_size(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(
            ["create", "co1-single", "--disk-size", "2G", "--root-size", "20G"]
        )
        assert args.disk_size == "2G"
        assert args.root_size == "20G"

    def test_crash_collect_mod_dir(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(
            ["vm", "crash-collect", "co1-single", "--mod-dir", "/path/to/build"]
        )
        assert args.name == "co1-single"
        assert args.mod_dir == "/path/to/build"

    def test_doctor_fix_flag(self) -> None:
        p = ltvm.build_parser()
        args = p.parse_args(["doctor", "--fix"])
        assert args.fix is True

    @pytest.mark.parametrize("name", ltvm._VM_ALIASES)
    def test_vm_prefix_is_an_alias(self, name: str) -> None:
        """`ltvm vm <cmd>` reaches the same parser as `ltvm <cmd>`."""
        p = ltvm.build_parser()
        top = p._subparsers._group_actions[0].choices[name]
        vm_sub = p._subparsers._group_actions[0].choices["vm"]
        assert vm_sub._subparsers._group_actions[0].choices[name] is top

    def test_vm_alias_parses_to_the_same_handler(self) -> None:
        p = ltvm.build_parser()
        direct = p.parse_args(["create", "co1-single", "--vcpus", "4"])
        aliased = p.parse_args(["vm", "create", "co1-single", "--vcpus", "4"])
        assert aliased.func is direct.func
        assert aliased.name == "co1-single"
        assert aliased.vcpus == 4

    def test_vm_alias_command_collapses_to_top_level(self) -> None:
        """main() reports one name, so telemetry does not split counters."""
        import ltvm_pkg.telemetry as tel
        import ltvm_pkg.update_check as uc

        p = ltvm.build_parser()
        args = p.parse_args(["vm", "list"])
        assert args.command == "vm"
        assert args.vm_action == "list"

        # Both spellings share the parser, so one set_defaults stubs both.
        p._subparsers._group_actions[0].choices["list"].set_defaults(
            func=lambda a: 0
        )
        seen: dict[str, Any] = {}

        with (
            patch.object(ltvm, "build_parser", return_value=p),
            patch.object(sys, "argv", ["ltvm", "vm", "list"]),
            patch.object(uc, "maybe_check_for_updates", lambda **kw: None),
            patch.object(
                tel, "record", lambda a, rc: seen.update(command=a.command)
            ),
            patch.object(tel, "maybe_send", lambda: None),
        ):
            assert ltvm.main() == 0
        assert seen["command"] == "list"

    def test_vm_only_aliases_vm_commands(self) -> None:
        """Host/artifact commands stay off the `vm` group."""
        p = ltvm.build_parser()
        vm_sub = p._subparsers._group_actions[0].choices["vm"]
        actions = vm_sub._subparsers._group_actions[0].choices
        for name in ("build", "target", "cluster", "install", "clean"):
            assert name not in actions


# ---------------------------------------------------------------------------
# Lustre-tree validation gating in build/package/deploy commands
# ---------------------------------------------------------------------------


class TestValidationGating:
    """Stub validate_target and verify each gated command honors it."""

    def _vr(self, status: str, message: str = "stub-msg") -> Any:
        from ltvm_pkg.lustre_compat import ValidationResult

        return ValidationResult(
            status=status,  # type: ignore[arg-type]
            mode=None,
            kernel_version=None,
            matched_in=None,
            message=message,
        )

    def _tc(self, tmp_targets: Path) -> Any:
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
            return cfg.TargetConfig("rocky9")

    # --- gate helper directly ----------------------------------------

    def test_gate_ok_silent(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        with patch.object(
            cli_mod, "validate_target", return_value=self._vr("ok")
        ):
            cli_mod._gate_lustre_validation(
                tc, Path("/x"), force=False
            )  # returns None
        cap = capsys.readouterr()
        assert cap.err == ""

    def test_gate_best_effort_warns(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        with patch.object(
            cli_mod,
            "validate_target",
            return_value=self._vr("best_effort", "close but not exact"),
        ):
            cli_mod._gate_lustre_validation(tc, Path("/x"), force=False)
        err = capsys.readouterr().err
        assert "best_effort" in err
        assert "close but not exact" in err

    def test_gate_refuse_raises(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        with patch.object(
            cli_mod,
            "validate_target",
            return_value=self._vr("refuse", "no match"),
        ):
            with pytest.raises(SystemExit) as exc:
                cli_mod._gate_lustre_validation(tc, Path("/x"), force=False)
        assert exc.value.code == EXIT_ERROR
        err = capsys.readouterr().err
        assert "refuse" in err

    def test_gate_refuse_force_passes(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        with patch.object(
            cli_mod,
            "validate_target",
            return_value=self._vr("refuse", "no match"),
        ):
            cli_mod._gate_lustre_validation(tc, Path("/x"), force=True)
        err = capsys.readouterr().err
        assert "overriding refusal" in err

    def test_gate_error_raises_even_with_force(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        with patch.object(
            cli_mod,
            "validate_target",
            return_value=self._vr("error", "parse failure"),
        ):
            with pytest.raises(SystemExit) as exc:
                cli_mod._gate_lustre_validation(tc, Path("/x"), force=True)
        assert exc.value.code == EXIT_ERROR
        err = capsys.readouterr().err
        assert "parse failure" in err

    @pytest.mark.parametrize("status", ["refuse", "error"])
    @pytest.mark.parametrize("command", ["all", "kernel", "lustre"])
    def test_gate_error_is_json_under_json(
        self,
        command: str,
        status: str,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        cli_mod, tc = self._common_patches(tmp_targets, lustre_tree)
        argv = ["build", command, "rocky9", "--json", "--lustre-tree"]
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod, "validate_target", return_value=self._vr(status, "no")
            ),
            pytest.raises(SystemExit) as exc,
        ):
            _run_main([*argv, str(lustre_tree)], capsys)
        assert exc.value.code == EXIT_ERROR
        out, err = capsys.readouterr()
        assert out == ""
        assert json.loads(err)["error"] == "no"

    # --- per-command gating ------------------------------------------

    def _common_patches(self, tmp_targets: Path, lustre_tree: Path) -> Any:
        """Patch context for running build/package commands without real work."""
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        return cli_mod, tc

    def test_build_all_ok_proceeds(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        cli_mod, tc = self._common_patches(tmp_targets, lustre_tree)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod, "validate_target", return_value=self._vr("ok")
            ),
            patch.object(cli_mod, "_do_build_container"),
            patch.object(
                cli_mod, "build_kernel", return_value={"ok": True}
            ) as bk,
            patch.object(cli_mod, "build_lustre", return_value={"ok": True}),
            patch.object(cli_mod, "snapshot_lustre"),
            patch.object(cli_mod, "build_image"),
        ):
            rc = _run_main(
                [
                    "build",
                    "all",
                    "rocky9",
                    "--lustre-tree",
                    str(lustre_tree),
                ],
                capsys,
            )
        assert rc == EXIT_OK
        assert bk.called

    def test_build_all_refuse_aborts(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        cli_mod, tc = self._common_patches(tmp_targets, lustre_tree)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod,
                "validate_target",
                return_value=self._vr("refuse", "won't build"),
            ),
            patch.object(cli_mod, "_do_build_container") as dc,
            patch.object(cli_mod, "build_kernel") as bk,
        ):
            with pytest.raises(SystemExit) as exc:
                _run_main(
                    [
                        "build",
                        "all",
                        "rocky9",
                        "--lustre-tree",
                        str(lustre_tree),
                    ],
                    capsys,
                )
        assert exc.value.code == EXIT_ERROR
        assert not dc.called
        assert not bk.called
        assert "refuse" in capsys.readouterr().err

    def test_build_all_refuse_force_compat_proceeds(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        cli_mod, tc = self._common_patches(tmp_targets, lustre_tree)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod,
                "validate_target",
                return_value=self._vr("refuse", "won't build"),
            ),
            patch.object(cli_mod, "_do_build_container"),
            patch.object(cli_mod, "build_kernel", return_value={}),
            patch.object(cli_mod, "build_lustre", return_value={}),
            patch.object(cli_mod, "snapshot_lustre"),
            patch.object(cli_mod, "build_image"),
        ):
            rc = _run_main(
                [
                    "build",
                    "all",
                    "rocky9",
                    "--lustre-tree",
                    str(lustre_tree),
                    "--force-compat",
                ],
                capsys,
            )
        assert rc == EXIT_OK
        assert "overriding refusal" in capsys.readouterr().err

    def test_build_all_best_effort_proceeds_with_warning(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        cli_mod, tc = self._common_patches(tmp_targets, lustre_tree)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod,
                "validate_target",
                return_value=self._vr("best_effort", "close enough"),
            ),
            patch.object(cli_mod, "_do_build_container"),
            patch.object(cli_mod, "build_kernel", return_value={}),
            patch.object(cli_mod, "build_lustre", return_value={}),
            patch.object(cli_mod, "snapshot_lustre"),
            patch.object(cli_mod, "build_image"),
        ):
            rc = _run_main(
                [
                    "build",
                    "all",
                    "rocky9",
                    "--lustre-tree",
                    str(lustre_tree),
                ],
                capsys,
            )
        assert rc == EXIT_OK
        assert "best_effort" in capsys.readouterr().err

    def test_build_all_error_aborts_even_with_force(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        cli_mod, tc = self._common_patches(tmp_targets, lustre_tree)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod,
                "validate_target",
                return_value=self._vr("error", "parse bang"),
            ),
            patch.object(cli_mod, "_do_build_container") as dc,
        ):
            with pytest.raises(SystemExit) as exc:
                _run_main(
                    [
                        "build",
                        "all",
                        "rocky9",
                        "--lustre-tree",
                        str(lustre_tree),
                        "--force-compat",
                    ],
                    capsys,
                )
        assert exc.value.code == EXIT_ERROR
        assert not dc.called

    def test_build_kernel_refuse_aborts(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod,
                "validate_target",
                return_value=self._vr("refuse", "nope"),
            ),
            patch.object(cli_mod, "build_kernel") as bk,
        ):
            with pytest.raises(SystemExit) as exc:
                _run_main(
                    [
                        "build",
                        "kernel",
                        "rocky9",
                        "--lustre-tree",
                        str(lustre_tree),
                    ],
                    capsys,
                )
        assert exc.value.code == EXIT_ERROR
        assert not bk.called

    def test_build_kernel_ok_proceeds(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod, "validate_target", return_value=self._vr("ok")
            ),
            patch.object(
                cli_mod, "build_kernel", return_value={"ok": True}
            ) as bk,
        ):
            rc = _run_main(
                [
                    "build",
                    "kernel",
                    "rocky9",
                    "--lustre-tree",
                    str(lustre_tree),
                ],
                capsys,
            )
        assert rc == EXIT_OK
        assert bk.called

    def test_build_lustre_refuse_aborts(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod,
                "validate_target",
                return_value=self._vr("refuse", "no"),
            ),
            patch.object(cli_mod, "build_lustre") as bl,
        ):
            with pytest.raises(SystemExit) as exc:
                _run_main(
                    [
                        "build",
                        "lustre",
                        "rocky9",
                        "--lustre-tree",
                        str(lustre_tree),
                    ],
                    capsys,
                )
        assert exc.value.code == EXIT_ERROR
        assert not bl.called

    def test_build_lustre_refuse_force_compat_proceeds(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """--force-compat overrides gating; existing --force is unrelated."""
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        # Create build-tree so the pre-flight check passes.
        bt = tc.kernel_output_dir() / "build-tree"
        bt.mkdir(parents=True, exist_ok=True)

        ok_proc = MagicMock()
        ok_proc.returncode = 0
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod,
                "validate_target",
                return_value=self._vr("refuse", "no"),
            ),
            patch("subprocess.run", return_value=ok_proc),
            patch.object(
                cli_mod, "build_lustre", return_value={"ok": True}
            ) as bl,
        ):
            rc = _run_main(
                [
                    "build",
                    "lustre",
                    "rocky9",
                    "--lustre-tree",
                    str(lustre_tree),
                    "--force-compat",
                ],
                capsys,
            )
        assert rc == EXIT_OK
        assert bl.called

    def test_publish_no_upload_ok_proceeds(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        """--no-upload runs package but skips GitHub upload.  Publish no
        longer validates or snapshots the Lustre tree -- that's build-all's
        job."""
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        assets = {
            "container": tmp_path / "container.tar.zst",
            "kernel": tmp_path / "kernel.tar.zst",
            "image": tmp_path / "image.tar.zst",
            "manifest": tmp_path / "manifest.json",
        }
        # Seed a fake kernel + snapshot so cmd_publish's
        # _resolve_kernel + snapshot-presence check both pass without
        # a real build tree.
        kdir = tc.output_dir / "kernels" / "5.14-rhel9.9"
        snap_dir = kdir / "lustre-artifacts"
        snap_dir.mkdir(parents=True)
        (kdir / "vmlinux").write_text("")
        (snap_dir / ".ltvm-snapshot.json").write_text("{}")

        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod, "validate_target", return_value=self._vr("ok")
            ),
            patch.object(cli_mod, "snapshot_lustre") as snap,
            patch.object(cli_mod, "_resolve_lustre_tree") as rl,
            patch.object(cli_mod, "package_target", return_value=assets) as pt,
            patch.object(cli_mod, "_gh_release_upload") as upl,
        ):
            rc = _run_main(
                [
                    "target",
                    "publish",
                    "rocky9",
                    "--no-upload",
                ],
                capsys,
            )
        assert rc == EXIT_OK
        assert pt.called
        # Publish does not touch the Lustre tree.
        assert not snap.called
        assert not rl.called
        assert not upl.called

    def test_deploy_refuse_aborts(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        """cmd_deploy gate fires when --build triggers a rebuild."""
        import argparse as ap

        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.vm_state import VMInfo

        sockets_dir = tmp_path / "sockets"
        sockets_dir.mkdir()
        build_path = tmp_path / "lustre-release"
        (build_path / "lustre").mkdir(parents=True)
        (build_path / "lnet").mkdir()
        (build_path / "configure.ac").write_text("")

        tc = self._tc(tmp_targets)

        with patch("ltvm_pkg.vm_state.SOCKETS", sockets_dir):
            vm = VMInfo(
                name="co1-gate-test",
                ip="192.168.100.51",
                os_id="rocky9",
            )
            vm.save()

            with (
                patch("ltvm_pkg.vm_state.VMInfo.load", return_value=vm),
                patch.object(cli_mod, "TargetConfig", return_value=tc),
                patch.object(
                    cli_mod,
                    "validate_target",
                    return_value=self._vr("refuse", "nope"),
                ),
                patch("subprocess.run") as run_mock,
            ):
                args = ap.Namespace(
                    vm="co1-gate-test",
                    lustre_tree=str(build_path),
                    mount=False,
                    target=None,
                    kernel=None,
                    json=False,
                    userspace_only=False,
                    force_compat=False,
                )
                with pytest.raises(SystemExit) as exc:
                    cli_mod.cmd_deploy(args)

        assert exc.value.code == EXIT_ERROR
        # subprocess.run must NOT have been called to spawn build-lustre.
        calls = [
            c
            for c in run_mock.call_args_list
            if c.args
            and isinstance(c.args[0], list)
            and len(c.args[0]) > 1
            and len(c.args[0]) > 2
            and c.args[0][1] == "build"
            and c.args[0][2] == "lustre"
        ]
        assert calls == []


# ---------------------------------------------------------------------------
# cmd_deploy: build gating
# ---------------------------------------------------------------------------


class TestCmdDeployBuildGating:
    """cmd_deploy must abort when build-lustre fails or staging has no .ko files."""

    def test_build_failure_returns_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """When build-lustre returns non-zero, cmd_deploy returns EXIT_ERROR."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.vm_state import VMInfo

        sockets_dir = tmp_path / "sockets"
        sockets_dir.mkdir()
        build_path = tmp_path / "lustre-release"
        build_path.mkdir()

        with patch("ltvm_pkg.vm_state.SOCKETS", sockets_dir):
            vm = VMInfo(
                name="co1-deploy-test",
                ip="192.168.100.50",
                os_id="rocky9",
            )
            vm.save()

            def _load_vm(name: str) -> VMInfo:
                return VMInfo.load(name)

            fail_result = MagicMock()
            fail_result.returncode = 1

            with (
                patch("ltvm_pkg.vm_state.VMInfo.load", return_value=vm),
                patch("ltvm_pkg.cli.TargetConfig") as mock_tc,
                patch("subprocess.run", return_value=fail_result),
            ):
                mock_tc.return_value.os_family = "rhel"
                mock_tc.return_value.resolve_kernel.return_value = (
                    "5.14-rhel9.7"
                )

                args = argparse.Namespace(
                    vm="co1-deploy-test",
                    lustre_tree=str(build_path),
                    mount=False,
                    target=None,
                    kernel=None,
                    json=False,
                )
                rc = cli_mod.cmd_deploy(args)

        assert rc == EXIT_ERROR

    def test_build_success_no_ko_files_returns_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """When build succeeds but staging has no .ko files, cmd_deploy errors."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.vm_state import VMInfo

        sockets_dir = tmp_path / "sockets"
        sockets_dir.mkdir()
        build_path = tmp_path / "lustre-release"
        build_path.mkdir()

        # Create staging dir (in-tree, the new layout) with NO .ko files.
        # build_path is the lustre tree; staging lives at
        # <build_path>/.ltvm-staging/<target>/<arch>/.
        staging = build_path / ".ltvm-staging" / "rocky9" / "x86_64"
        staging.mkdir(parents=True)
        (staging / "some-file.txt").write_text("not a kernel module")

        with patch("ltvm_pkg.vm_state.SOCKETS", sockets_dir):
            vm = VMInfo(
                name="co1-deploy-test",
                ip="192.168.100.50",
                os_id="rocky9",
            )
            vm.save()

            ok_result = MagicMock()
            ok_result.returncode = 0

            with (
                patch("ltvm_pkg.vm_state.VMInfo.load", return_value=vm),
                patch("ltvm_pkg.cli.TargetConfig") as mock_tc,
                patch("subprocess.run", return_value=ok_result),
            ):
                mock_tc.return_value.os_family = "rhel"
                mock_tc.return_value.resolve_kernel.return_value = (
                    "5.14-rhel9.7"
                )

                args = argparse.Namespace(
                    vm="co1-deploy-test",
                    lustre_tree=str(build_path),
                    mount=False,
                    target=None,
                    kernel=None,
                    json=False,
                )
                rc = cli_mod.cmd_deploy(args)

        assert rc == EXIT_ERROR

    def test_build_failure_does_not_reach_tar_ssh(self, tmp_path: Path) -> None:
        """When build fails, the tar/ssh deploy step is never executed."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.vm_state import VMInfo

        sockets_dir = tmp_path / "sockets"
        sockets_dir.mkdir()
        build_path = tmp_path / "lustre-release"
        build_path.mkdir()

        with patch("ltvm_pkg.vm_state.SOCKETS", sockets_dir):
            vm = VMInfo(
                name="co1-deploy-test",
                ip="192.168.100.50",
                os_id="rocky9",
            )
            vm.save()

            fail_result = MagicMock()
            fail_result.returncode = 1
            subprocess_calls: list = []

            def _track_run(cmd, *args, **kwargs):
                subprocess_calls.append(cmd)
                return fail_result

            with (
                patch("ltvm_pkg.vm_state.VMInfo.load", return_value=vm),
                patch("ltvm_pkg.cli.TargetConfig") as mock_tc,
                patch("subprocess.run", side_effect=_track_run),
            ):
                mock_tc.return_value.os_family = "rhel"
                mock_tc.return_value.resolve_kernel.return_value = (
                    "5.14-rhel9.7"
                )

                args = argparse.Namespace(
                    vm="co1-deploy-test",
                    lustre_tree=str(build_path),
                    mount=False,
                    target=None,
                    kernel=None,
                    json=False,
                )
                cli_mod.cmd_deploy(args)

        # Only the build command should have been called (via subprocess.run).
        # The tar/ssh deploy uses subprocess.run with ["bash", "-c", tar_cmd].
        bash_calls = [
            c
            for c in subprocess_calls
            if isinstance(c, list) and c[:1] == ["bash"]
        ]
        assert bash_calls == [], (
            "tar/ssh deploy must not be called after build failure"
        )


# ---------------------------------------------------------------------------
# --kernel argparse propagation for build-image and build-all
# ---------------------------------------------------------------------------


class TestKernelArgPropagation:
    """Verify --kernel is forwarded to the underlying build functions."""

    def _tc(self, tmp_targets: Path) -> Any:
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
            return cfg.TargetConfig("rocky9")

    def test_build_image_kernel_forwarded(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "build_image") as mock_bi,
        ):
            mock_bi.return_value = Path("/fake/base.ext4")
            rc = _run_main(
                [
                    "build",
                    "image",
                    "rocky9",
                    "--kernel",
                    "5.14-rhel9.5",
                    "--no-lustre",
                ],
                capsys,
            )

        assert rc == EXIT_OK
        mock_bi.assert_called_once()
        _, kwargs = mock_bi.call_args
        assert kwargs.get("kernel") == "5.14-rhel9.5"

    def test_build_image_auto_bakes_lustre_when_staging_present(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        lt = tmp_path / "tree"
        resolved = tc.resolve_kernel("5.14-rhel9.7")
        staging = lt / ".ltvm-staging" / "rocky9" / "x86_64" / resolved
        staging.mkdir(parents=True)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "build_image") as mock_bi,
            patch.object(cli_mod, "_gate_lustre_validation"),
        ):
            mock_bi.return_value = Path("/fake/base.ext4")
            rc = _run_main(
                [
                    "build",
                    "image",
                    "rocky9",
                    "--kernel",
                    "5.14-rhel9.7",
                    "--lustre-tree",
                    str(lt),
                ],
                capsys,
            )

        assert rc == EXIT_OK
        mock_bi.assert_called_once()
        _, kwargs = mock_bi.call_args
        assert kwargs.get("kernel") == "5.14-rhel9.7"
        assert kwargs.get("with_lustre") == str(lt)

    def test_build_image_no_lustre_skips_bake(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        lt = tmp_path / "tree"
        resolved = tc.resolve_kernel(None)
        staging = lt / ".ltvm-staging" / "rocky9" / "x86_64" / resolved
        staging.mkdir(parents=True)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "build_image") as mock_bi,
        ):
            mock_bi.return_value = Path("/fake/base.ext4")
            rc = _run_main(
                [
                    "build",
                    "image",
                    "rocky9",
                    "--lustre-tree",
                    str(lt),
                    "--no-lustre",
                ],
                capsys,
            )

        assert rc == EXIT_OK
        _, kwargs = mock_bi.call_args
        assert kwargs.get("with_lustre") is None

    def test_build_image_missing_staging_errors(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = self._tc(tmp_targets)
        lt = tmp_path / "tree"
        lt.mkdir()
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "build_image") as mock_bi,
        ):
            mock_bi.return_value = Path("/fake/base.ext4")
            rc = _run_main(
                ["build", "image", "rocky9", "--lustre-tree", str(lt)],
                capsys,
            )

        assert rc != EXIT_OK
        mock_bi.assert_not_called()
        captured = capsys.readouterr()
        assert "Lustre not built" in captured.err
        assert "--no-lustre" in captured.err

    def test_build_all_kernel_reaches_image_builder(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        tc = self._tc(tmp_targets)
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="stub",
        )
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr),
            patch.object(cli_mod, "_do_build_container"),
            patch.object(cli_mod, "build_kernel", return_value={"ok": True}),
            patch.object(cli_mod, "build_lustre", return_value={"ok": True}),
            patch.object(cli_mod, "snapshot_lustre"),
            patch.object(cli_mod, "build_image") as mock_bi,
        ):
            rc = _run_main(
                [
                    "build",
                    "all",
                    "rocky9",
                    "--kernel",
                    "5.14-rhel9.5",
                    "--lustre-tree",
                    str(lustre_tree),
                ],
                capsys,
            )

        assert rc == EXIT_OK
        mock_bi.assert_called_once()
        _, kwargs = mock_bi.call_args
        assert kwargs.get("kernel") == "5.14-rhel9.5"

    def test_build_all_runs_kernel_lustre_snapshot_image_in_order(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """build all must run kernel -> lustre -> snapshot -> image so
        the staging is both on disk for the image bake AND copied into
        the artifacts dir for later tree-free publish."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        tc = self._tc(tmp_targets)
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="stub",
        )
        calls: list[str] = []
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr),
            patch.object(cli_mod, "_do_build_container"),
            patch.object(
                cli_mod,
                "build_kernel",
                side_effect=lambda *a, **kw: (
                    calls.append("kernel") or {"ok": True}
                ),
            ),
            patch.object(
                cli_mod,
                "build_lustre",
                side_effect=lambda *a, **kw: (
                    calls.append("lustre") or {"ok": True}
                ),
            ),
            patch.object(
                cli_mod,
                "snapshot_lustre",
                side_effect=lambda *a, **kw: calls.append("snapshot"),
            ),
            patch.object(
                cli_mod,
                "build_image",
                side_effect=lambda *a, **kw: calls.append("image"),
            ) as mock_bi,
        ):
            rc = _run_main(
                [
                    "build",
                    "all",
                    "rocky9",
                    "--lustre-tree",
                    str(lustre_tree),
                ],
                capsys,
            )

        assert rc == EXIT_OK
        assert calls == ["kernel", "lustre", "snapshot", "image"]
        _, img_kwargs = mock_bi.call_args
        assert img_kwargs.get("with_lustre") == str(lustre_tree)


# ---------------------------------------------------------------------------
# Verify that read/SSH commands no longer gate on root
# ---------------------------------------------------------------------------


class TestNoRootRequiredForReadCommands:
    """Read/observe/SSH commands must not call _require_root."""

    def test_cmd_llmount_no_require_root(self, tmp_path: Path) -> None:
        from ltvm_pkg import cli as cli_mod

        sockets_dir = tmp_path / "sockets"
        sockets_dir.mkdir()

        with (
            patch("ltvm_pkg.vm_state.SOCKETS", sockets_dir),
            patch("ltvm_pkg.vm_commands.cmd_llmount") as mock_llmount,
        ):
            args = argparse.Namespace(
                vm="co1-test",
                json=False,
                timeout=300,
                cleanup=False,
            )
            cli_mod.cmd_llmount(args)

        mock_llmount.assert_called_once()

    def test_cmd_deploy_no_require_root(self, tmp_path: Path) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.vm_state import VMInfo

        sockets_dir = tmp_path / "sockets"
        sockets_dir.mkdir()
        build_path = tmp_path / "lustre-release"
        build_path.mkdir()
        for name in ("configure.ac", "lustre", "lnet"):
            (build_path / name).mkdir()

        staging = (
            build_path / ".ltvm-staging" / "rocky9" / "x86_64" / "5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / ".ltvm-staging-stamp").write_text("")
        (staging / "mod.ko").write_text("")

        with patch("ltvm_pkg.vm_state.SOCKETS", sockets_dir):
            vm = VMInfo(name="co1-dr-test", ip="192.168.100.77", os_id="rocky9")
            vm.save()

        tc = MagicMock()
        tc.os_family = "rhel"
        tc.arch = "x86_64"
        tc.resolve_kernel.side_effect = lambda k: k or "5.14-rhel9.7"
        # cmd_deploy's fast path checks the staging was built against
        # the kernel ABI and configure flags now in play, so give it a
        # real build-tree to read rather than a MagicMock attribute.
        from ltvm_pkg.lustre_build import _hash_file, _stamp_suffix

        build_tree = tmp_path / "kernels" / "5.14-rhel9.7" / "build-tree"
        build_tree.mkdir(parents=True)
        symvers = build_tree / "Module.symvers"
        symvers.write_text("dummy symvers\n")
        tc.kernel_output_dir.side_effect = lambda kernel=None: build_tree.parent
        cfg_hash = "abc123" * 8
        (staging / ".ltvm-staging-meta.json").write_text(
            json.dumps(
                {
                    "kernel_version": "5.14.0-fake",
                    "module_symvers_sha256": _hash_file(symvers),
                    "configure_sha256": cfg_hash,
                }
            )
        )
        (
            build_path / f".ltvm-configure-{_stamp_suffix('rocky9', 'x86_64')}"
        ).write_text(cfg_hash + "\n")
        # Writing into the tree root bumps its mtime; the fast path
        # compares source files against the staging stamp, so make the
        # stamp the newest thing.
        (staging / ".ltvm-staging-stamp").touch()

        with (
            patch("ltvm_pkg.vm_state.SOCKETS", sockets_dir),
            patch("ltvm_pkg.vm_state.VMInfo.load", return_value=vm),
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch("ltvm_pkg.cli.deploy_to_vm"),
            patch("ltvm_pkg.cli._require_root") as mock_rr,
        ):
            args = argparse.Namespace(
                vm="co1-dr-test",
                lustre_tree=str(build_path),
                mount=False,
                target=None,
                kernel=None,
                json=False,
                userspace_only=False,
                force_compat=False,
            )
            cli_mod.cmd_deploy(args)

        mock_rr.assert_not_called()


# ---------------------------------------------------------------------------
# Feature 1: cmd_clean
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("x86_host")
class TestCmdClean:
    def test_clean_wipes_target_arch_dir(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        """`ltvm target clean rocky9` removes artifacts/rocky9/x86_64/ but not other arches."""
        import ltvm_pkg.cli as cli_mod
        import ltvm_pkg.target_config as cfg

        out = tmp_targets / "artifacts"
        (out / "rocky9" / "x86_64" / "kernels" / "foo").mkdir(parents=True)
        (out / "rocky9" / "x86_64" / "kernels" / "foo" / "vmlinux").write_bytes(
            b"x" * 1024
        )
        (out / "rocky9" / "aarch64").mkdir(parents=True)
        (out / "rocky9" / "aarch64" / "keep.txt").write_text("keep")

        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", out),
            patch.object(cli_mod, "TargetConfig", cfg.TargetConfig),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
        ):
            args = argparse.Namespace(
                target="rocky9", arch=None, all_arches=False, json=False
            )
            rc = cli_mod.cmd_clean(args)

        assert rc == EXIT_OK
        assert not (out / "rocky9" / "x86_64").exists()
        assert (out / "rocky9" / "aarch64" / "keep.txt").exists()
        cap = capsys.readouterr().out
        assert "removed" in cap
        assert "x86_64" in cap

    def test_clean_all_arches(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        """--all-arches wipes the whole target directory."""
        import ltvm_pkg.cli as cli_mod
        import ltvm_pkg.target_config as cfg

        out = tmp_targets / "artifacts"
        (out / "rocky9" / "x86_64").mkdir(parents=True, exist_ok=True)
        (out / "rocky9" / "x86_64" / "a").write_text("a")
        (out / "rocky9" / "aarch64").mkdir(parents=True)
        (out / "rocky9" / "aarch64" / "b").write_text("b")

        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", out),
            patch.object(cli_mod, "TargetConfig", cfg.TargetConfig),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
        ):
            args = argparse.Namespace(
                target="rocky9", arch=None, all_arches=True, json=True
            )
            rc = cli_mod.cmd_clean(args)

        assert rc == EXIT_OK
        assert not (out / "rocky9").exists()
        payload = json.loads(capsys.readouterr().out)
        assert payload["all_arches"] is True
        assert payload["wiped"][0]["removed"] is True

    def test_clean_already_clean_is_safe(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        import ltvm_pkg.cli as cli_mod
        import ltvm_pkg.target_config as cfg

        out = tmp_targets / "artifacts"

        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", out),
            patch.object(cli_mod, "TargetConfig", cfg.TargetConfig),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
        ):
            args = argparse.Namespace(
                target="rocky9", arch=None, all_arches=False, json=False
            )
            rc = cli_mod.cmd_clean(args)
        assert rc == EXIT_OK
        assert "nothing to clean" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Feature 2: ltvm target fetch --kernel
# ---------------------------------------------------------------------------


class TestFetchKernelFlag:
    def test_kernel_signature_derivation(self) -> None:
        from ltvm_pkg.cli import _kernel_release_signature

        assert _kernel_release_signature("5.14-rhel9.7") == "el9_7"
        assert _kernel_release_signature("5.14-rhel9.5") == "el9_5"
        assert _kernel_release_signature("4.18-rhel8.10") == "el8_10"
        assert _kernel_release_signature("6.8-ubuntu2404") == "6.8"
        assert _kernel_release_signature("6.4-sles15sp7") == "-150700."
        assert _kernel_release_signature("6.12-sles16.0") == "-160000."
        assert _kernel_release_signature("weird-no-version") is None

    def test_find_release_url_filters_by_kernel_signature(self) -> None:
        from ltvm_pkg.cli import _find_release_url

        releases = [
            {
                "tag_name": "rocky9-x86_64-5.14.0-611.13.1.el9_7_lustre",
                "assets": [
                    {
                        "name": (
                            "manifest-rocky9-x86_64-5.14.0-"
                            "611.13.1.el9_7_lustre.json"
                        ),
                        "browser_download_url": "https://ex/97.json",
                    }
                ],
            },
            {
                "tag_name": "rocky9-x86_64-5.14.0-503.26.1.el9_5_lustre",
                "assets": [
                    {
                        "name": (
                            "manifest-rocky9-x86_64-5.14.0-"
                            "503.26.1.el9_5_lustre.json"
                        ),
                        "browser_download_url": "https://ex/95.json",
                    }
                ],
            },
        ]
        with patch("ltvm_pkg.cli._gh_api", return_value=releases):
            url = _find_release_url(
                "rocky9", arch="x86_64", kernel_signature="el9_5"
            )
        assert url == "https://ex/95.json"

    def test_cmd_fetch_rejects_unknown_kernel(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        import ltvm_pkg.cli as cli_mod
        import ltvm_pkg.target_config as cfg

        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
            patch.object(cli_mod, "TargetConfig", cfg.TargetConfig),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
        ):
            args = argparse.Namespace(
                url=None,
                target="rocky9",
                filter=None,
                arch=None,
                kernel="5.14-rhel9.99",
                list=False,
                json=False,
            )
            rc = cli_mod.cmd_fetch(args)
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "not in targets.yaml" in err


# ---------------------------------------------------------------------------
# Feature 3: cmd_targets emits one row per (target, arch, kernel)
# ---------------------------------------------------------------------------


class TestCmdTargetsPerKernelRows:
    def test_json_has_one_row_per_declared_kernel(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        import ltvm_pkg.cli as cli_mod
        import ltvm_pkg.target_config as cfg

        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
            patch.object(cli_mod, "TargetConfig", cfg.TargetConfig),
            patch.object(
                cfg,
                "TARGETS_YAML",
                tmp_targets / "targets" / "targets.yaml",
            ),
            patch("ltvm_pkg.cli.list_targets", return_value=["rocky9"]),
            patch("ltvm_pkg.cli._gh_api", return_value=[]),
        ):
            args = argparse.Namespace(json=True)
            rc = cli_mod.cmd_targets(args)

        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        # rocky9 has two kernels in the fixture: 5.14-rhel9.7 and 5.14-rhel9.5
        kernels = [r["kernel"] for r in payload]
        assert "5.14-rhel9.7" in kernels
        assert "5.14-rhel9.5" in kernels
        # Exactly one row flagged as default
        defaults = [r for r in payload if r["is_default"]]
        assert len(defaults) == 1
        assert defaults[0]["kernel"] == "5.14-rhel9.7"
        # All rows have the required columns
        for r in payload:
            assert set(
                [
                    "name",
                    "arch",
                    "kernel",
                    "lustre_mode",
                    "local_release",
                    "remote_release",
                    "is_default",
                ]
            ) <= set(r.keys())

    def test_release_status_kernel_signature_filters_remote(self) -> None:
        from ltvm_pkg.cli import _release_status

        releases = [
            {
                "tag_name": "rocky9-x86_64-5.14.0-611.13.1.el9_7_lustre",
                "assets": [
                    {
                        "name": (
                            "manifest-rocky9-x86_64-5.14.0-"
                            "611.13.1.el9_7_lustre.json"
                        )
                    }
                ],
            }
        ]
        local, remote = _release_status(
            "rocky9", "x86_64", releases, kernel_signature="el9_5"
        )
        # el9_7 release doesn't match el9_5 signature
        assert remote == "-"
        local2, remote2 = _release_status(
            "rocky9", "x86_64", releases, kernel_signature="el9_7"
        )
        assert remote2.endswith("el9_7_lustre")


class TestFetchPrefersTheDefaultKernel:
    """A fetch has to land the kernel `ltvm create` will ask for.

    Taking the newest published release instead left a fresh host
    holding artifacts its own create refused: "Default kernel
    '5.14-rhel9.7' for 'rocky9' is not built", immediately after a
    fetch that reported success.
    """

    def _args(self, **kw: Any) -> argparse.Namespace:
        base = dict(
            url=None,
            target="rocky9",
            filter=None,
            arch=None,
            kernel=None,
            list=False,
            json=False,
            variant="base",
            dry_run=True,
        )
        base.update(kw)
        return argparse.Namespace(**base)

    @contextmanager
    def _patched(self, tmp_targets: Path, find: Any) -> Iterator[None]:
        import ltvm_pkg.cli as cli_mod
        import ltvm_pkg.target_config as cfg

        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
            patch.object(cli_mod, "TargetConfig", cfg.TargetConfig),
            patch.object(
                cfg, "TARGETS_YAML", tmp_targets / "targets" / "targets.yaml"
            ),
            patch.object(cli_mod, "_find_release_url", find),
        ):
            yield

    def test_no_flag_asks_for_the_default_kernels_release(
        self, tmp_targets: Path
    ) -> None:
        import ltvm_pkg.cli as cli_mod

        seen: list[Any] = []

        def find(target: str, **kw: Any) -> str:
            seen.append(kw.get("kernel_signature"))
            return (
                "https://ex/releases/download/"
                "rocky9-x86_64-5.14.0-611.55.1.el9_7_lustre/m.json"
            )

        with self._patched(tmp_targets, find):
            cli_mod.cmd_fetch(self._args())

        assert seen == ["el9_7"]

    def test_explicit_kernel_still_wins(self, tmp_targets: Path) -> None:
        import ltvm_pkg.cli as cli_mod

        seen: list[Any] = []

        def find(target: str, **kw: Any) -> str:
            seen.append(kw.get("kernel_signature"))
            return (
                "https://ex/releases/download/"
                "rocky9-x86_64-5.14.0-503.26.1.el9_5_lustre/m.json"
            )

        with self._patched(tmp_targets, find):
            cli_mod.cmd_fetch(self._args(kernel="5.14-rhel9.5"))

        assert seen == ["el9_5"]

    def test_falls_back_when_the_default_has_no_release(
        self, tmp_targets: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import ltvm_pkg.cli as cli_mod

        seen: list[Any] = []

        def find(target: str, **kw: Any) -> str:
            sig = kw.get("kernel_signature")
            seen.append(sig)
            if sig is not None:
                raise RuntimeError(f"no release matching {sig}")
            return (
                "https://ex/releases/download/"
                "rocky9-x86_64-5.14.0-503.26.1.el9_5_lustre/m.json"
            )

        with self._patched(tmp_targets, find):
            rc = cli_mod.cmd_fetch(self._args())

        # Asked for the default, then took what exists rather than
        # refusing -- and said the create will need --kernel.
        assert seen == ["el9_7", None]
        assert rc == EXIT_OK
        assert "default" in capsys.readouterr().err

    def test_kernel_name_recovered_from_a_release_tag(self) -> None:
        from ltvm_pkg.cli.fetch import _fetched_kernel_name

        tag = "rocky9-x86_64-5.14.0-503.26.1.el9_5_lustre"
        assert _fetched_kernel_name("rocky9", tag, "x86_64") == "5.14-rhel9.5"
        assert _fetched_kernel_name("rocky9", "", "x86_64") is None


# ---------------------------------------------------------------------------
# Flags a user reaches for out of habit, and where a wrong one is reported
# ---------------------------------------------------------------------------


class TestDestroyFlags:
    @pytest.mark.parametrize("flag", ["--force", "-f", "--yes", "-y"])
    def test_destroy_accepts_a_confirmation_flag_it_does_not_need(
        self, flag: str
    ) -> None:
        for command in (["destroy"], ["vm", "destroy"]):
            for argv in (
                command + ["co9-a", "co9-b", flag],
                command + [flag, "co9-a", "co9-b"],
            ):
                args = ltvm.build_parser().parse_args(argv)
                assert args.names == ["co9-a", "co9-b"], argv


class TestUnknownArgument:
    @pytest.mark.parametrize(
        ("argv", "prog"),
        [
            (["destroy", "co9-a", "--bogus"], "ltvm destroy"),
            (["vm", "destroy", "co9-a", "--bogus"], "ltvm destroy"),
            (["cluster", "destroy", "co9", "--bogus"], "ltvm cluster destroy"),
        ],
    )
    def test_is_reported_by_the_subcommand_that_got_it(
        self, argv: list[str], prog: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            _run_main(argv, capsys)
        assert exc_info.value.code == 2
        err = capsys.readouterr().err
        assert f"usage: {prog} " in err
        assert f"{prog}: error: unrecognized arguments: --bogus" in err
        # Not the top-level usage, which lists subcommands and no flags.
        assert "{install," not in err


class TestWaitFlag:
    """--wait lets create, start and cluster create wait for host memory."""

    def test_the_commands_that_launch_take_it(self) -> None:
        p = ltvm.build_parser()
        assert p.parse_args(["create", "co1-x", "--wait", "600"]).wait == 600
        assert p.parse_args(["start", "co1-x", "--wait", "30"]).wait == 30
        cluster = p.parse_args(
            ["cluster", "create", "co2", "mgs+mds:co2-mds:1", "--wait", "90"]
        )
        assert cluster.wait == 90
        assert p.parse_args(["create", "co1-x"]).wait == 0

    def test_it_is_whole_non_negative_seconds(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        p = ltvm.build_parser()
        for bad in ("-1", "1.5", "soon"):
            with pytest.raises(SystemExit):
                p.parse_args(["create", "co1-x", "--wait", bad])
        err = capsys.readouterr().err
        assert "not a whole number of seconds: 'soon'" in err


class TestNoUpdate:
    """--no-update and LTVM_NO_UPDATE skip the self-update check."""

    def test_taken_before_and_after_the_subcommand(self) -> None:
        p = ltvm.build_parser()
        assert p.parse_args(["--no-update", "list"]).no_update is True
        assert p.parse_args(["list", "--no-update"]).no_update is True
        assert p.parse_args(["build", "status", "--no-update"]).no_update
        assert not hasattr(p.parse_args(["list"]), "no_update")

    def _checks(
        self, argv: list[str], monkeypatch: pytest.MonkeyPatch, env: str = ""
    ) -> int:
        import ltvm_pkg.telemetry as tel
        import ltvm_pkg.update_check as uc

        if env:
            monkeypatch.setenv("LTVM_NO_UPDATE", env)
        else:
            monkeypatch.delenv("LTVM_NO_UPDATE", raising=False)
        p = ltvm.build_parser()
        p._subparsers._group_actions[0].choices["list"].set_defaults(
            func=lambda a: 0
        )
        calls: list[dict[str, Any]] = []
        with (
            patch.object(ltvm, "build_parser", return_value=p),
            patch.object(sys, "argv", ["ltvm", *argv]),
            patch.object(
                uc, "maybe_check_for_updates", lambda **kw: calls.append(kw)
            ),
            patch.object(tel, "record", lambda a, rc: None),
            patch.object(tel, "maybe_send", lambda: None),
        ):
            assert ltvm.main() == 0
        return len(calls)

    def test_checked_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._checks(["list"], monkeypatch) == 1

    def test_flag_skips_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._checks(["--no-update", "list"], monkeypatch) == 0
        assert self._checks(["list", "--no-update"], monkeypatch) == 0

    def test_env_skips_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._checks(["list"], monkeypatch, env="1") == 0
        assert self._checks(["list"], monkeypatch, env="0") == 1


class TestSubcommandDestIsNotShadowed:
    """A pass-through positional must not take the subparsers' dest.

    `vm exec`, `cluster exec` and `cluster ssh` each carry the user's
    command as a REMAINDER positional.  Named `command`, argparse wrote
    the argv over the subcommand name the top-level subparsers put
    there, and `_writes_artifacts` looked a list up in a dict.
    """

    @staticmethod
    def _parsers(p: argparse.ArgumentParser) -> Iterator[Any]:
        yield p
        for action in p._actions:
            if not isinstance(action, argparse._SubParsersAction):
                continue
            for sub in action.choices.values():
                yield from TestSubcommandDestIsNotShadowed._parsers(sub)

    def test_no_argument_anywhere_claims_a_subparsers_dest(self) -> None:
        """Covers `command`, `vm_action`, `cluster_action` and the rest."""
        parsers = list(self._parsers(ltvm.build_parser()))
        owned = {
            action.dest
            for parser in parsers
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        }
        assert {"command", "vm_action", "cluster_action"} <= owned
        offenders = [
            (parser.prog, action.dest)
            for parser in parsers
            for action in parser._actions
            if action.dest in owned
            and not isinstance(action, argparse._SubParsersAction)
        ]
        assert offenders == []

    @pytest.mark.parametrize(
        ("argv", "subcommand", "expected"),
        [
            (["vm", "exec", "co1-x", "uname", "-r"], "vm", ["uname", "-r"]),
            (["vm", "exec", "co1-x"], "vm", []),
            (
                ["cluster", "exec", "co2", "oss", "lctl", "dl", "-t"],
                "cluster",
                ["lctl", "dl", "-t"],
            ),
            (["cluster", "ssh", "co2", "mds"], "cluster", []),
            (["cluster", "ssh", "co2", "mds", "uptime"], "cluster", ["uptime"]),
        ],
    )
    def test_the_argv_arrives_beside_the_subcommand_name(
        self, argv: list[str], subcommand: str, expected: list[str]
    ) -> None:
        args = ltvm.build_parser().parse_args(argv)
        assert args.command == subcommand
        assert args.exec_command == expected
        # The crash: a dict lookup on whatever `command` holds.
        assert ltvm._writes_artifacts(args) is False
