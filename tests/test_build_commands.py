"""Behavioral tests for build commands in ltvm_pkg/cli.py.

Covers cmd_build_all, cmd_build_container, cmd_build_kernel,
cmd_build_image, cmd_build_lustre, cmd_build_shell,
cmd_build_mofed_kmods, cmd_status, cmd_clean, and _do_build_container.

These exist to lock down behavior before splitting cli.py into
submodules: each test asserts an externally-visible behavior
(exit code, output, what gets called with what args) rather than
implementation details.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from tests.host_marks import x86_host  # noqa: F401
from tests.ltvm_script import load_ltvm

ltvm = load_ltvm()

from ltvm_pkg.cli import EXIT_ERROR, EXIT_OK  # noqa: E402
from ltvm_pkg.cli.build import (  # noqa: E402
    _preflight_container as _REAL_PREFLIGHT_CONTAINER,
)


def _run_main(argv: list[str]) -> int:
    with patch.object(sys, "argv", ["ltvm"] + argv):
        return ltvm.main()


def _make_tc(tmp_targets: Path, *, variant: str = "base") -> Any:
    """Create a TargetConfig pinned to tmp_targets."""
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
        return cfg.TargetConfig("rocky9", variant=variant)


def _add_mofed_variant(tmp_targets: Path) -> None:
    """Mutate the rocky9 fixture to declare a mofed-24 variant pinned
    to a non-default kernel.  Mirrors targets.yaml's real declaration so
    we can exercise variant kernel-pin propagation end-to-end."""
    yaml_path = tmp_targets / "targets" / "targets.yaml"
    data = yaml.safe_load(yaml_path.read_text())
    data["targets"]["rocky9"]["variants"] = {
        "mofed-24": {
            # Pin to a non-default kernel; the fixture declares
            # 5.14-rhel9.7 as default and 5.14-rhel9.5 as available.
            "kernel": "5.14-rhel9.5",
            "params": {
                "mofed_version": "24.10-2.1.8.0",
                "mofed_distro": "rhel9.5",
            },
        }
    }
    yaml_path.write_text(yaml.dump(data, default_flow_style=False))


def _ok_proc() -> Any:
    p = MagicMock()
    p.returncode = 0
    return p


# ---------------------------------------------------------------------------
# cmd_build_container -- happy path + error path
# ---------------------------------------------------------------------------


class TestCmdBuildContainer:
    def test_happy_path_text(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = _make_tc(tmp_targets)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod, "_do_build_container", return_value="ltvm-build-rocky9"
            ) as dc,
        ):
            rc = _run_main(["build", "container", "rocky9"])
        assert rc == EXIT_OK
        dc.assert_called_once_with(tc)
        out = capsys.readouterr().out
        assert "rocky9" in out
        assert "ltvm-build-rocky9" in out

    def test_happy_path_json(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = _make_tc(tmp_targets)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod, "_do_build_container", return_value="ltvm-build-rocky9"
            ),
        ):
            rc = _run_main(["build", "container", "rocky9", "--json"])
        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload == {"target": "rocky9", "image_tag": "ltvm-build-rocky9"}

    def test_build_failure_returns_error(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = _make_tc(tmp_targets)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod,
                "_do_build_container",
                side_effect=RuntimeError("podman exploded"),
            ),
        ):
            rc = _run_main(["build", "container", "rocky9"])
        assert rc == EXIT_ERROR
        assert "Container build failed" in capsys.readouterr().err

    def test_unknown_target_returns_not_found(
        self, capsys: pytest.CaptureFixture[str], tmp_targets: Path
    ) -> None:
        # _load_target_args raises ValueError for unknown targets;
        # cmd_build_container must propagate that as EXIT_NOT_FOUND.
        from ltvm_pkg.cli import EXIT_NOT_FOUND

        rc = _run_main(["build", "container", "no_such_target"])
        assert rc == EXIT_NOT_FOUND


# ---------------------------------------------------------------------------
# _podman_machine_autostop -- only stops on a happy exit
# ---------------------------------------------------------------------------


class TestPodmanMachineAutostop:
    """The context manager yields a handle; callers flip ``success``
    True on the happy path.  On macOS we stop the machine iff
    success AND the ps heuristic says it's safe.  On an unset flag
    (error return) OR an exception we must NOT stop the machine, so
    retries don't pay the cold-start cost.
    """

    def test_every_command_that_builds_has_it(self) -> None:
        """And says how long it took."""
        import ast
        import inspect

        from ltvm_pkg.cli import build

        calls = {
            node.name: {
                getattr(c.func, "id", "")
                for c in ast.walk(node)
                if isinstance(c, ast.Call)
            }
            for node in ast.parse(inspect.getsource(build)).body
            if isinstance(node, ast.FunctionDef)
        }
        calls["cmd_build_all"] |= calls["_cmd_build_all_body"]
        lacking = {
            name
            for name, called in calls.items()
            if name.startswith("cmd_build_")
            and not {"StepTimer", "_podman_machine_autostop"} <= called
        }
        # the user's own shell
        assert lacking == {"cmd_build_shell"}

    def test_sets_success_stops_machine_on_macos(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """LTVM_PODMAN_IDLE_STOP=0: stopped as soon as the build ends."""
        from ltvm_pkg.cli.build import _podman_machine_autostop

        monkeypatch.setenv("LTVM_PODMAN_IDLE_STOP", "0")
        with (
            patch("ltvm_pkg.cli.build.is_macos", return_value=True),
            patch(
                "ltvm_pkg.cli.build.should_stop_podman_machine_macos",
                return_value=True,
            ),
            patch("ltvm_pkg.cli.build.stop_podman_machine_macos") as stop,
        ):
            with _podman_machine_autostop() as h:
                h.success = True
        stop.assert_called_once()

    def test_by_default_the_stop_waits_for_idle(self) -> None:
        """A detached waiter stops it later; nothing is stopped now."""
        from ltvm_pkg.cli.build import _podman_machine_autostop

        with (
            patch("ltvm_pkg.cli.build.is_macos", return_value=True),
            patch("ltvm_pkg.cli.build.schedule_idle_stop") as schedule,
            patch("ltvm_pkg.cli.build.stop_podman_machine_macos") as stop,
        ):
            with _podman_machine_autostop() as h:
                h.success = True
        schedule.assert_called_once_with()
        stop.assert_not_called()

    def test_a_failed_build_schedules_nothing(self) -> None:
        from ltvm_pkg.cli.build import _podman_machine_autostop

        with (
            patch("ltvm_pkg.cli.build.is_macos", return_value=True),
            patch("ltvm_pkg.cli.build.schedule_idle_stop") as schedule,
        ):
            with _podman_machine_autostop():
                pass
        schedule.assert_not_called()

    def test_env_keeps_the_machine_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """LTVM_PODMAN_AUTOSTOP=0 skips the stop even on success."""
        from ltvm_pkg.cli.build import _podman_machine_autostop

        monkeypatch.setenv("LTVM_PODMAN_AUTOSTOP", "0")
        with (
            patch("ltvm_pkg.cli.build.is_macos", return_value=True),
            patch(
                "ltvm_pkg.cli.build.should_stop_podman_machine_macos",
                return_value=True,
            ),
            patch("ltvm_pkg.cli.build.stop_podman_machine_macos") as stop,
        ):
            with _podman_machine_autostop() as h:
                h.success = True
        stop.assert_not_called()

    def test_error_return_does_not_stop_machine(self) -> None:
        """Callers that return an error code leave ``success`` False;
        the machine must keep running."""
        from ltvm_pkg.cli.build import _podman_machine_autostop

        with (
            patch("ltvm_pkg.cli.build.is_macos", return_value=True),
            patch(
                "ltvm_pkg.cli.build.should_stop_podman_machine_macos",
                return_value=True,
            ),
            patch("ltvm_pkg.cli.build.stop_podman_machine_macos") as stop,
        ):
            with _podman_machine_autostop():
                pass
        stop.assert_not_called()

    def test_exception_does_not_stop_machine(self) -> None:
        from ltvm_pkg.cli.build import _podman_machine_autostop

        with (
            patch("ltvm_pkg.cli.build.is_macos", return_value=True),
            patch(
                "ltvm_pkg.cli.build.should_stop_podman_machine_macos",
                return_value=True,
            ),
            patch("ltvm_pkg.cli.build.stop_podman_machine_macos") as stop,
        ):
            with pytest.raises(RuntimeError):
                with _podman_machine_autostop() as h:
                    h.success = True  # even if set, exception wins
                    raise RuntimeError("boom")
        stop.assert_not_called()

    def test_non_macos_noop(self) -> None:
        """Off-macOS hosts never call any podman-machine helpers."""
        from ltvm_pkg.cli.build import _podman_machine_autostop

        with (
            patch("ltvm_pkg.cli.build.is_macos", return_value=False),
            patch(
                "ltvm_pkg.cli.build.should_stop_podman_machine_macos"
            ) as should,
            patch("ltvm_pkg.cli.build.stop_podman_machine_macos") as stop,
        ):
            with _podman_machine_autostop() as h:
                h.success = True
        should.assert_not_called()
        stop.assert_not_called()

    def test_heuristic_says_dont_stop(self) -> None:
        """Success flag on but the ps heuristic vetoes: don't stop."""
        from ltvm_pkg.cli.build import _podman_machine_autostop

        with (
            patch("ltvm_pkg.cli.build.is_macos", return_value=True),
            patch(
                "ltvm_pkg.cli.build.should_stop_podman_machine_macos",
                return_value=False,
            ),
            patch("ltvm_pkg.cli.build.stop_podman_machine_macos") as stop,
        ):
            with _podman_machine_autostop() as h:
                h.success = True
        stop.assert_not_called()


# ---------------------------------------------------------------------------
# _do_build_container helper
# ---------------------------------------------------------------------------


class TestDoBuildContainer:
    def test_writes_meta_with_tag(self, tmp_targets: Path) -> None:
        """_do_build_container delegates tag creation and persists meta."""
        from ltvm_pkg import cli as cli_mod

        tc = _make_tc(tmp_targets)
        with patch(
            "ltvm_pkg.kernel_build._ensure_container_image",
            return_value="ltvm-build-rocky9",
        ):
            tag = cli_mod._do_build_container(tc)
        assert tag == "ltvm-build-rocky9"
        meta_path = tc.container_output_dir() / "meta.json"
        assert meta_path.exists()
        meta = json.loads(meta_path.read_text())
        assert meta["image_tag"] == "ltvm-build-rocky9"
        # write_meta seeds target + input_hash
        assert meta["target"] == "rocky9"
        assert "input_hash" in meta

    def test_dockerfile_edited_during_the_build(
        self, tmp_targets: Path
    ) -> None:
        import ltvm_pkg.target_config as cfg
        from ltvm_pkg import cli as cli_mod

        tc = _make_tc(tmp_targets)
        with (
            patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
            patch("ltvm_pkg.kernel_build.Superseded"),
            patch("ltvm_pkg.kernel_build.subprocess.run") as podman,
        ):
            want = tc.input_hash("container")
            podman.side_effect = lambda *a, **kw: (
                tc.target_dir / "container.Dockerfile"
            ).write_text("FROM edited\n")
            cli_mod._do_build_container(tc)
        meta = json.loads((tc.container_output_dir() / "meta.json").read_text())
        assert meta["input_hash"] == want


# ---------------------------------------------------------------------------
# cmd_build_kernel -- happy path + missing-tree error
# ---------------------------------------------------------------------------


class TestCmdBuildKernelExtras:
    def test_missing_lustre_tree_errors(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        """cmd_build_kernel demands a Lustre tree for non-deb targets."""
        from ltvm_pkg import cli as cli_mod

        tc = _make_tc(tmp_targets)
        bogus = tmp_path / "no_such_dir"
        with patch.object(cli_mod, "TargetConfig", return_value=tc):
            rc = _run_main(
                ["build", "kernel", "rocky9", "--lustre-tree", str(bogus)]
            )
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "Not a directory" in err

    def test_build_failure_returns_error(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        tc = _make_tc(tmp_targets)
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="ok",
        )
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr),
            patch.object(
                cli_mod,
                "build_kernel",
                side_effect=RuntimeError("kernel boom"),
            ),
        ):
            rc = _run_main(
                ["build", "kernel", "rocky9", "--lustre-tree", str(lustre_tree)]
            )
        assert rc == EXIT_ERROR
        assert "Kernel build failed" in capsys.readouterr().err

    def test_force_propagates_to_build_kernel(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        tc = _make_tc(tmp_targets)
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="ok",
        )
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr),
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
                    "--force",
                ]
            )
        assert rc == EXIT_OK
        _, kwargs = bk.call_args
        assert kwargs.get("force") is True


# ---------------------------------------------------------------------------
# cmd_build_image -- exception path + force propagation
# ---------------------------------------------------------------------------


class TestCmdBuildImageExtras:
    def test_build_image_failure_returns_error(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = _make_tc(tmp_targets)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                cli_mod,
                "build_image",
                side_effect=RuntimeError("image boom"),
            ),
        ):
            rc = _run_main(["build", "image", "rocky9", "--no-lustre"])
        assert rc == EXIT_ERROR
        assert "Image build failed" in capsys.readouterr().err

    def test_force_propagates_to_build_image(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = _make_tc(tmp_targets)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "build_image") as mock_bi,
            patch("ltvm_pkg.vm_create.save_default_boot") as save,
        ):
            mock_bi.return_value = Path("/fake/base.ext4")
            rc = _run_main(
                ["build", "image", "rocky9", "--no-lustre", "--force"]
            )
        assert rc == EXIT_OK
        assert save.call_args.args[0] == "rocky9"
        _, kwargs = mock_bi.call_args
        assert kwargs.get("force") is True

    def test_relative_lustre_tree_is_resolved(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``--lustre-tree ./rel`` must resolve to an absolute path
        before computing the staging candidate; otherwise cmd_build_image
        diverges from cmd_build_lustre (which resolves via
        _resolve_lustre_tree) and refuses to find the staging that
        lustre-build just produced.
        """
        from ltvm_pkg import cli as cli_mod

        tc = _make_tc(tmp_targets)
        # Create a fake Lustre tree + pre-existing staging so the
        # candidate.exists() check passes.
        tree_abs = (tmp_path / "mylustre").resolve()
        tree_abs.mkdir()
        (tree_abs / "configure.ac").write_text("")
        # Pre-create staging at the path _staging_path will compute.
        from ltvm_pkg.lustre_build import staging_path as _sp

        staging = _sp(
            tree_abs,
            "rocky9",
            arch="x86_64",
            kernel=tc.resolve_kernel(None),
            variant="base",
        )
        staging.mkdir(parents=True)
        (staging / ".ltvm-staging-stamp").write_text("ok\n")

        # Run from tmp_path with a RELATIVE --lustre-tree argument.
        monkeypatch.chdir(tmp_path)

        captured_with_lustre: dict[str, str] = {}

        def _fake_build(target_config, **kw):  # type: ignore[no-untyped-def]
            captured_with_lustre["v"] = kw.get("with_lustre", "")
            return Path("/fake/base.ext4")

        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "_gate_lustre_validation"),
            patch.object(cli_mod, "build_image", side_effect=_fake_build),
        ):
            rc = _run_main(
                ["build", "image", "rocky9", "--lustre-tree", "mylustre"]
            )
        assert rc == EXIT_OK
        # Absolute, matches the same resolved path cmd_build_lustre
        # would have written staging under.
        assert captured_with_lustre["v"] == str(tree_abs)


# ---------------------------------------------------------------------------
# cmd_build_lustre -- preflight + error paths
# ---------------------------------------------------------------------------


class TestCmdBuildLustre:
    def test_missing_build_tree_errors(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """When the kernel build-tree is missing, we get a distinctive
        error pointing at `ltvm build kernel ...`."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        tc = _make_tc(tmp_targets)
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="ok",
        )
        # No build-tree on disk for tc.
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr),
            patch.object(cli_mod, "build_lustre") as bl,
        ):
            rc = _run_main(
                ["build", "lustre", "rocky9", "--lustre-tree", str(lustre_tree)]
            )
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "Kernel build-tree not found" in err
        assert "ltvm build kernel rocky9" in err
        assert not bl.called

    @pytest.mark.parametrize(
        ("flag", "mode"),
        [(None, None), ("--disable-server", "client")],
    )
    def test_gate_checks_the_mode_built(
        self,
        tmp_targets: Path,
        lustre_tree: Path,
        flag: str | None,
        mode: str | None,
    ) -> None:
        """--disable-server is gated as a client build, not by the
        target's lustre.mode."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        tc = _make_tc(tmp_targets)
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="ok",
        )
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr) as vt,
            patch.object(cli_mod, "build_lustre"),
        ):
            _run_main(
                ["build", "lustre", "rocky9", "--lustre-tree", str(lustre_tree)]
                + ([flag] if flag else [])
            )
        got = vt.call_args.kwargs.get("mode")
        assert (got.value if got else None) == mode

    def test_missing_container_distinctive_error(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """`ltvm build lustre` without a built container surfaces the
        hint to run `ltvm build container ...` rather than burying it in
        a 'Lustre build failed: ...' wrapper."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.cli import build as build_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        tc = _make_tc(tmp_targets)
        bt = tc.kernel_output_dir() / "build-tree"
        bt.mkdir(parents=True, exist_ok=True)
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="ok",
        )
        miss_proc = MagicMock()
        miss_proc.returncode = 1
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr),
            # Bypass the autouse conftest fixture so the real preflight
            # fires against our stubbed `podman image exists`.
            patch.object(
                build_mod,
                "_preflight_container",
                _REAL_PREFLIGHT_CONTAINER,
            ),
            patch.object(build_mod.subprocess, "run", return_value=miss_proc),
            patch.object(cli_mod, "build_lustre") as bl,
        ):
            rc = _run_main(
                ["build", "lustre", "rocky9", "--lustre-tree", str(lustre_tree)]
            )
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "not found" in err
        assert "ltvm build container rocky9" in err
        assert not bl.called

    def test_build_failure_returns_error(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        tc = _make_tc(tmp_targets)
        bt = tc.kernel_output_dir() / "build-tree"
        bt.mkdir(parents=True, exist_ok=True)
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="ok",
        )
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr),
            patch("subprocess.run", return_value=_ok_proc()),
            patch.object(
                cli_mod,
                "build_lustre",
                side_effect=RuntimeError("autogen failed"),
            ),
        ):
            rc = _run_main(
                ["build", "lustre", "rocky9", "--lustre-tree", str(lustre_tree)]
            )
        assert rc == EXIT_ERROR
        assert "Lustre build failed" in capsys.readouterr().err

    def test_json_is_all_of_stdout(
        self,
        capfd: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """What the ZFS, LND and Lustre builds print goes to stderr."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.cli import build as build_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        tc = _make_tc(tmp_targets)
        bt = tc.kernel_output_dir() / "build-tree"
        bt.mkdir(parents=True, exist_ok=True)
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="ok",
        )

        # capfd's own sys.stdout does not go through fd 1.
        monkeypatch.setattr(sys, "stdout", open(1, "w", closefd=False))

        def says(what: str, result: object) -> Any:
            def build(*a: object, **kw: object) -> object:
                print(f"{what} progress")
                os.write(1, f"{what} container\n".encode())
                return result

            return build

        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr),
            patch("subprocess.run", return_value=_ok_proc()),
            patch.object(
                build_mod, "_resolve_zfs", says("zfs", (None, None, None))
            ),
            patch.object(build_mod, "_resolve_lnds", says("lnd", (None, None))),
            patch.object(
                cli_mod, "build_lustre", says("lustre", {"staging": "/s"})
            ),
        ):
            rc = _run_main(
                [
                    "build",
                    "lustre",
                    "rocky9",
                    "--lustre-tree",
                    str(lustre_tree),
                    "--json",
                ]
            )
        assert rc == EXIT_OK
        sys.stdout.flush()
        out, err = capfd.readouterr()
        assert json.loads(out) == {"staging": "/s"}
        for what in ("zfs", "lnd", "lustre"):
            assert f"{what} progress" in err and f"{what} container" in err

    def test_disable_server_overrides_mode(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """--disable-server flips enable_server off even when the target
        defaults to server mode."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        tc = _make_tc(tmp_targets)
        bt = tc.kernel_output_dir() / "build-tree"
        bt.mkdir(parents=True, exist_ok=True)
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="ok",
        )
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr),
            patch("subprocess.run", return_value=_ok_proc()),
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
                    "--disable-server",
                ]
            )
        assert rc == EXIT_OK
        _, kwargs = bl.call_args
        assert kwargs.get("enable_server") is False

    def test_configure_extras_passed_through(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """--configure 'a b c' is shlex-split onto extra_configure."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        tc = _make_tc(tmp_targets)
        bt = tc.kernel_output_dir() / "build-tree"
        bt.mkdir(parents=True, exist_ok=True)
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="ok",
        )
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr),
            patch("subprocess.run", return_value=_ok_proc()),
            patch.object(
                cli_mod, "build_lustre", return_value={"ok": True}
            ) as bl,
        ):
            _run_main(
                [
                    "build",
                    "lustre",
                    "rocky9",
                    "--lustre-tree",
                    str(lustre_tree),
                    "--configure",
                    "--enable-foo --with-bar=baz",
                ]
            )
        _, kwargs = bl.call_args
        extra = kwargs.get("extra_configure", [])
        assert "--enable-foo" in extra
        assert "--with-bar=baz" in extra


# ---------------------------------------------------------------------------
# cmd_build_shell
# ---------------------------------------------------------------------------


class TestCmdBuildShell:
    def test_missing_path_errors(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc = _make_tc(tmp_targets)
        with patch.object(cli_mod, "TargetConfig", return_value=tc):
            rc = _run_main(
                ["build", "shell", "rocky9", str(tmp_path / "no_such_dir")]
            )
        assert rc == EXIT_ERROR
        assert "Mount path not found" in capsys.readouterr().err

    def test_missing_container_errors(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        """When the container image is absent in podman storage, give a
        distinct error with a build-container hint."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.cli import build as build_mod

        tc = _make_tc(tmp_targets)
        miss = MagicMock()
        miss.returncode = 1
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                build_mod,
                "_preflight_container",
                _REAL_PREFLIGHT_CONTAINER,
            ),
            patch("subprocess.run", return_value=miss),
        ):
            rc = _run_main(["build", "shell", "rocky9", str(tmp_path)])
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "not found" in err
        assert "ltvm build container rocky9" in err

    def test_podman_not_installed_errors(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.cli import build as build_mod

        tc = _make_tc(tmp_targets)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(
                build_mod,
                "_preflight_container",
                _REAL_PREFLIGHT_CONTAINER,
            ),
            patch("subprocess.run", side_effect=FileNotFoundError("podman")),
        ):
            rc = _run_main(["build", "shell", "rocky9", str(tmp_path)])
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "podman" in err

    def test_happy_path_invokes_podman_run(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        """Container exists -> podman run is invoked with -v <path>:/src:Z."""
        from ltvm_pkg import cli as cli_mod

        tc = _make_tc(tmp_targets)
        calls: list[list[str]] = []

        def _run(cmd: Any, *a: Any, **kw: Any) -> Any:
            # First call: `podman image exists <tag>` -> success.
            # Subsequent: the actual `podman run ...` -- assert and exit.
            calls.append(list(cmd))
            p = MagicMock()
            p.returncode = 0
            return p

        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch("subprocess.run", side_effect=_run),
        ):
            rc = _run_main(["build", "shell", "rocky9", str(tmp_path)])
        assert rc == 0
        # Find the `podman run ...` call (not the `podman image exists`).
        run_calls = [c for c in calls if len(c) > 1 and c[1] == "run"]
        assert len(run_calls) == 1
        cmd = run_calls[0]
        assert "-v" in cmd
        # The mount string should reference the resolved tmp_path.
        mount_arg_idx = cmd.index("-v") + 1
        assert str(tmp_path.resolve()) in cmd[mount_arg_idx]
        assert cmd[mount_arg_idx].endswith(":/src:Z")
        # The images set ENTRYPOINT ["/bin/bash"]; a bare trailing
        # `bash` command would become `/bin/bash bash` and die with
        # "cannot execute binary file", so the shell must come via an
        # entrypoint override with the image tag as the final token.
        ep_idx = cmd.index("--entrypoint")
        assert cmd[ep_idx + 1] == "bash"
        assert cmd[-1] == tc.container_tag


# ---------------------------------------------------------------------------
# cmd_build_mofed_kmods
# ---------------------------------------------------------------------------


class TestCmdBuildMofedKmods:
    def test_base_variant_refused(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        """Running mofed-kmods against the base variant errors with a
        hint to pass --variant mofed-*."""
        from ltvm_pkg import cli as cli_mod

        tc = _make_tc(tmp_targets)  # base variant
        with patch.object(cli_mod, "TargetConfig", return_value=tc):
            rc = _run_main(["build", "mofed-kmods", "rocky9"])
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "base variant" in err
        # Hint text mentions --variant mofed-...
        assert "--variant" in err

    def test_happy_path_emits_rpm_list(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        _add_mofed_variant(tmp_targets)
        tc = _make_tc(tmp_targets, variant="mofed-24")

        # build_mofed_kmods returns the dir containing produced RPMs.
        out_dir = tmp_targets / "mofed_out"
        out_dir.mkdir()
        (out_dir / "kmod-mlnx-ofa_kernel-24.10.x86_64.rpm").write_text("")
        (out_dir / "mlnx-ofa_kernel-24.10.x86_64.rpm").write_text("")

        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch(
                "ltvm_pkg.mofed_kmod_build.build_mofed_kmods",
                return_value=out_dir,
            ),
        ):
            rc = _run_main(
                [
                    "build",
                    "mofed-kmods",
                    "rocky9",
                    "--variant",
                    "mofed-24",
                    "--json",
                ]
            )
        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["target"] == "rocky9"
        assert payload["variant"] == "mofed-24"
        # Variant pin should resolve kernel to 5.14-rhel9.5.
        assert payload["kernel"] == "5.14-rhel9.5"
        assert "kmod-mlnx-ofa_kernel-24.10.x86_64.rpm" in payload["rpms"]

    def test_build_failure_returns_error(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        _add_mofed_variant(tmp_targets)
        tc = _make_tc(tmp_targets, variant="mofed-24")
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch(
                "ltvm_pkg.mofed_kmod_build.build_mofed_kmods",
                side_effect=FileNotFoundError("no build-tree"),
            ),
        ):
            rc = _run_main(
                ["build", "mofed-kmods", "rocky9", "--variant", "mofed-24"]
            )
        assert rc == EXIT_ERROR
        assert "MOFED kmod build failed" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Variant kernel-pin propagation through build commands
# ---------------------------------------------------------------------------


class TestVariantKernelPinPropagation:
    """`ltvm build all rocky9 --variant mofed-24` must build against the
    pinned 5.14-rhel9.5 kernel, NOT the default 5.14-rhel9.7.

    Same applies to build-image and build-kernel.  This is the bug fixed
    in the commit referenced in cmd_build_all (resolve_kernel returns the
    pin when --kernel is omitted).  Locking down here so a refactor can't
    silently revert it.
    """

    def test_build_all_uses_variant_pinned_kernel(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        _add_mofed_variant(tmp_targets)
        tc = _make_tc(tmp_targets, variant="mofed-24")
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="ok",
        )
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr),
            patch.object(cli_mod, "_do_build_container"),
            patch.object(
                cli_mod, "build_kernel", return_value={"ok": True}
            ) as bk,
            patch.object(cli_mod, "build_lustre", return_value={"ok": True}),
            patch.object(cli_mod, "snapshot_lustre"),
            patch.object(cli_mod, "build_image") as bi,
        ):
            rc = _run_main(
                [
                    "build",
                    "all",
                    "rocky9",
                    "--yes",
                    "--variant",
                    "mofed-24",
                    "--lustre-tree",
                    str(lustre_tree),
                ]
            )
        assert rc == EXIT_OK
        _, kwargs = bk.call_args
        # Pinned kernel must reach build_kernel and build_image.
        assert kwargs.get("kernel") == "5.14-rhel9.5"
        _, ikwargs = bi.call_args
        assert ikwargs.get("kernel") == "5.14-rhel9.5"

    def test_build_image_uses_variant_pinned_kernel(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        _add_mofed_variant(tmp_targets)
        tc = _make_tc(tmp_targets, variant="mofed-24")
        # Pre-populate matching staging dir under the pinned kernel.
        lt = tmp_path / "tree"
        # Variant staging is a sibling of the base kernel dir, not
        # nested inside it (nested, the base build's `rm -rf
        # /staging/*` deleted it).
        staging = (
            lt
            / ".ltvm-staging"
            / "rocky9"
            / "x86_64"
            / "5.14-rhel9.5__mofed-24"
        )
        staging.mkdir(parents=True)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "_gate_lustre_validation"),
            patch.object(cli_mod, "build_image") as bi,
        ):
            bi.return_value = Path("/fake/base.ext4")
            rc = _run_main(
                [
                    "build",
                    "image",
                    "rocky9",
                    "--variant",
                    "mofed-24",
                    "--lustre-tree",
                    str(lt),
                ]
            )
        assert rc == EXIT_OK
        _, ikwargs = bi.call_args
        # cmd_build_image passes kernel=None down (resolution happens in
        # build_image), but our resolved-kernel hint is used to find
        # staging -- verify staging lookup found the variant subdir.
        assert ikwargs.get("with_lustre") == str(lt)

    def test_build_image_missing_variant_staging_errors(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        tmp_path: Path,
    ) -> None:
        """When --variant is set but staging is at the base (non-variant)
        path, build-image must report "no Lustre staging" rather than
        silently baking the wrong (or empty) staging."""
        from ltvm_pkg import cli as cli_mod

        _add_mofed_variant(tmp_targets)
        tc = _make_tc(tmp_targets, variant="mofed-24")
        lt = tmp_path / "tree"
        # Staging exists but at the BASE path, not the variant path.
        base_staging = (
            lt / ".ltvm-staging" / "rocky9" / "x86_64" / "5.14-rhel9.5"
        )
        base_staging.mkdir(parents=True)
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "_gate_lustre_validation"),
            patch.object(cli_mod, "build_image") as bi,
        ):
            rc = _run_main(
                [
                    "build",
                    "image",
                    "rocky9",
                    "--variant",
                    "mofed-24",
                    "--lustre-tree",
                    str(lt),
                ]
            )
        assert rc != EXIT_OK
        err = capsys.readouterr().err
        assert "Lustre not built" in err
        assert "--no-lustre" in err
        bi.assert_not_called()


# ---------------------------------------------------------------------------
# cmd_status output formatting
# ---------------------------------------------------------------------------


class TestCmdStatusFormat:
    def test_text_table_has_expected_columns(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        """The text-mode status table includes Target/Container/Kernel/
        Image-Kernel/Variant/Image columns and one row per kernel."""
        import ltvm_pkg.target_config as cfg
        from ltvm_pkg import cli as cli_mod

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
                return_value={
                    "built": False,
                    "stale": True,
                    "kernel": "5.14-rhel9.7",
                    "variant": "base",
                },
            ),
        ):
            rc = cli_mod.cmd_status(argparse.Namespace(json=False))
        assert rc == EXIT_OK
        out = capsys.readouterr().out
        for col in (
            "Target",
            "Container",
            "Kernel",
            "Image-Kernel",
            "Variant",
            "Image",
        ):
            assert col in out
        # The single configured target shows up as a row.
        assert "rocky9" in out

    @pytest.mark.parametrize(
        ("recorded", "image"),
        [
            ({"packages": "abc"}, "built (baked-in modules not compared)"),
            (None, "built (inputs not recorded)"),
        ],
    )
    def test_unknown_staleness_says_what_was_not_compared(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        recorded: dict[str, str] | None,
        image: str,
    ) -> None:
        import ltvm_pkg.target_config as cfg
        from ltvm_pkg import cli as cli_mod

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
                "ltvm_pkg.cli.build.kernel_status",
                return_value={"built": True, "stale": None},
            ),
            patch(
                "ltvm_pkg.cli.build.image_status",
                return_value={
                    "built": True,
                    "stale": None,
                    "kernel": "5.14-rhel9.7",
                    "variant": "base",
                    "input_components": recorded,
                },
            ),
        ):
            assert cli_mod.cmd_status(argparse.Namespace(json=False)) == EXIT_OK
        out = capsys.readouterr().out
        assert "built (Lustre tree not compared) " in out
        assert image in out
        assert "(?)" not in out

    def test_status_emits_variant_image_rows(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        """When a non-base variant has a built image on disk, status emits
        an extra row for it under the same kernel."""
        import ltvm_pkg.target_config as cfg

        _add_mofed_variant(tmp_targets)
        # Build a real TargetConfig to drive image_output_dir math.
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

        # Pre-create a kernel dir + a mofed-24 variant base.ext4.
        kdir = (
            tmp_targets
            / "artifacts"
            / "rocky9"
            / "x86_64"
            / "kernels"
            / "5.14-rhel9.5-5.14.0-503.26.1"
        )
        kdir.mkdir(parents=True)
        variant_image = (
            tmp_targets
            / "artifacts"
            / "rocky9"
            / "x86_64"
            / "images"
            / "5.14-rhel9.5-5.14.0-503.26.1"
            / "mofed-24"
            / "base.ext4"
        )
        variant_image.parent.mkdir(parents=True)
        variant_image.write_bytes(b"")

        from ltvm_pkg import cli as cli_mod

        def _img_status(tcarg: Any, *, kernel: str, variant: str) -> Any:
            return {
                "built": variant != "base",
                "stale": False,
                "kernel": kernel,
                "variant": variant,
            }

        with (
            patch("ltvm_pkg.cli.list_targets", return_value=["rocky9"]),
            patch("ltvm_pkg.cli.TargetConfig", return_value=tc),
            patch(
                "ltvm_pkg.cli.kernel_status",
                return_value={"built": False, "stale": True},
            ),
            patch("ltvm_pkg.cli.image_status", side_effect=_img_status),
        ):
            rc = cli_mod.cmd_status(argparse.Namespace(json=True))
        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        images = payload["rocky9"]["images"]
        variants = {(img["kernel"], img["variant"]) for img in images}
        # Variant row only appears for the kernel that has it on disk.
        assert ("5.14-rhel9.5-5.14.0-503.26.1", "mofed-24") in variants
        # Base row always appears for that same kernel.
        assert ("5.14-rhel9.5-5.14.0-503.26.1", "base") in variants

    def test_status_skips_planned_targets(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        """A target name that fails TargetConfig() (e.g. planned/disabled)
        is silently skipped instead of crashing the whole status."""
        from ltvm_pkg import cli as cli_mod

        def _tc_factory(name: str, arch: str | None = None) -> Any:
            if name == "broken":
                # Realistic status-gate message: only "not available
                # for use" errors are silently skipped; schema errors
                # now surface as CONFIG ERROR rows instead.
                raise ValueError(
                    "Target 'broken' has status='planned' and is not "
                    "available for use."
                )
            # Real one for rocky9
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

        with (
            patch(
                "ltvm_pkg.cli.list_targets", return_value=["broken", "rocky9"]
            ),
            patch("ltvm_pkg.cli.TargetConfig", side_effect=_tc_factory),
            patch(
                "ltvm_pkg.cli.kernel_status",
                return_value={"built": False, "stale": True},
            ),
            patch(
                "ltvm_pkg.cli.image_status",
                return_value={
                    "built": False,
                    "stale": True,
                    "kernel": "k",
                    "variant": "base",
                },
            ),
        ):
            rc = cli_mod.cmd_status(argparse.Namespace(json=True))
        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert "rocky9" in payload
        assert "broken" not in payload


# ---------------------------------------------------------------------------
# cmd_clean -- additional scoping
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("x86_host")
class TestCmdCleanScoping:
    def test_arch_and_all_arches_mutually_exclusive(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        """Passing --arch with --all-arches is rejected even if the dirs
        themselves would otherwise be ambiguous."""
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
                target="rocky9",
                arch="aarch64",
                all_arches=True,
                json=False,
            )
            rc = cli_mod.cmd_clean(args)
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "mutually exclusive" in err

    def test_clean_with_arch_scopes_to_arch_dir(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        """`--arch aarch64` wipes only artifacts/<target>/aarch64/."""
        import ltvm_pkg.cli as cli_mod
        import ltvm_pkg.target_config as cfg

        out = tmp_targets / "artifacts"
        (out / "rocky9" / "x86_64").mkdir(parents=True, exist_ok=True)
        (out / "rocky9" / "x86_64" / "keep.txt").write_text("keep")
        (out / "rocky9" / "aarch64").mkdir(parents=True)
        (out / "rocky9" / "aarch64" / "drop.txt").write_text("drop")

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
                target="rocky9",
                arch="aarch64",
                all_arches=False,
                json=False,
            )
            rc = cli_mod.cmd_clean(args)
        assert rc == EXIT_OK
        # Only aarch64 wiped; x86_64 untouched.
        assert not (out / "rocky9" / "aarch64").exists()
        assert (out / "rocky9" / "x86_64" / "keep.txt").exists()

    def test_clean_removes_the_kernels_build_volumes_on_macos(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A kernel's build-tree volume goes with the kernel, a volume a
        container uses is kept and said so, and other targets' stay."""
        import ltvm_pkg.cli as cli_mod
        import ltvm_pkg.target_config as cfg
        from ltvm_pkg import build_volumes as bv

        out = tmp_targets / "artifacts"
        mine = out / "rocky9" / "aarch64" / "kernels" / "k" / "build-tree"
        busy = out / "rocky9" / "aarch64" / "kernels" / "k2" / "build-tree"
        theirs = out / "rocky10" / "aarch64" / "kernels" / "k" / "build-tree"
        for d in (mine, busy, theirs):
            d.mkdir(parents=True)
        vols = [
            bv.Volume(
                n, {bv.LABEL_KIND: "kernel", bv.LABEL_TREE: str(t.resolve())}
            )
            for n, t in (
                ("v-mine", mine),
                ("v-busy", busy),
                ("v-theirs", theirs),
            )
        ]
        monkeypatch.setattr(bv, "list_volumes", lambda: vols)
        removed: list[str] = []
        monkeypatch.setattr(
            bv,
            "remove_volume",
            lambda n: removed.append(n) is None and n != "v-busy",
        )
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
                target="rocky9", arch="aarch64", all_arches=False, json=False
            )
            rc = cli_mod.cmd_clean(args)
        assert rc == EXIT_OK
        assert sorted(removed) == ["v-busy", "v-mine"]
        printed = capsys.readouterr().out
        assert "removed podman volume v-mine" in printed
        assert "kept podman volume v-busy: a container uses it" in printed

    def test_clean_says_when_volumes_could_not_be_checked(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import ltvm_pkg.cli as cli_mod
        import ltvm_pkg.target_config as cfg
        from ltvm_pkg import build_volumes as bv

        out = tmp_targets / "artifacts"
        (out / "rocky9" / "aarch64").mkdir(parents=True)
        monkeypatch.setattr(bv, "list_volumes", lambda: None)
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
                target="rocky9", arch="aarch64", all_arches=False, json=False
            )
            assert cli_mod.cmd_clean(args) == EXIT_OK
        assert "podman volumes not checked" in capsys.readouterr().out

    def test_clean_unknown_target_returns_not_found(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        from ltvm_pkg.cli import EXIT_NOT_FOUND

        rc = _run_main(["target", "clean", "no_such_target"])
        assert rc == EXIT_NOT_FOUND

    def test_clean_json_text_format_consistent(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        """JSON output of cmd_clean carries target/arch/all_arches/wiped."""
        import ltvm_pkg.cli as cli_mod
        import ltvm_pkg.target_config as cfg

        out = tmp_targets / "artifacts"
        (out / "rocky9" / "x86_64").mkdir(parents=True, exist_ok=True)
        (out / "rocky9" / "x86_64" / "f.txt").write_text("x")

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
                target="rocky9",
                arch=None,
                all_arches=False,
                json=True,
            )
            rc = cli_mod.cmd_clean(args)
        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["target"] == "rocky9"
        assert payload["arch"] == "x86_64"
        assert payload["all_arches"] is False
        assert payload["wiped"][0]["removed"] is True
        assert payload["wiped"][0]["bytes"] >= 1


class TestCmdStatusInvalidTarget:
    def test_schema_error_shown_not_hidden(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
    ) -> None:
        """A target failing the new load-time validation must appear as
        a CONFIG ERROR row in build status, not silently vanish."""
        ypath = tmp_targets / "targets" / "targets.yaml"
        data = yaml.safe_load(ypath.read_text())
        data["targets"]["rocky9"]["configure_arg"] = ["--typo"]
        ypath.write_text(yaml.dump(data))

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
            rc = _run_main(["build", "status"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "CONFIG ERROR" in out
        assert "configure_arg" in out


@pytest.mark.parametrize(
    ("argv", "ran"),
    [
        (
            ["all", "--yes", "--lustre-tree", "TREE"],
            ["machine", "container", "kernel", "zfs", "lustre", "snapshot"]
            + ["image"],
        ),
        (["container"], ["machine", "container"]),
        (["kernel", "--lustre-tree", "TREE"], ["machine", "kernel"]),
        (["image", "--no-lustre"], ["machine", "image"]),
        (["image", "--base-only"], ["machine", "base"]),
        (["zfs", "--zfs-version", "2.3.4"], ["machine", "zfs"]),
        (["mofed-kmods", "--variant", "mofed-24"], ["machine", "mofed"]),
    ],
    ids=lambda v: v[0] if v[0] != "machine" else "",
)
def test_json_is_all_of_stdout_of_every_build(
    argv: list[str],
    ran: list[str],
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_targets: Path,
    lustre_tree: Path,
) -> None:
    """What a build and its containers print goes to stderr."""
    from ltvm_pkg import cli as cli_mod
    from ltvm_pkg import mofed_kmod_build, zfs_build
    from ltvm_pkg.cli import build as build_mod

    tc = _make_tc(tmp_targets)
    if argv[0] == "mofed-kmods":
        tc.variant_name = "mofed-24"
        monkeypatch.setattr(tc, "resolve_kernel", lambda k=None: "k")

    # capfd's own sys.stdout does not go through fd 1.
    monkeypatch.setattr(sys, "stdout", open(1, "w", closefd=False))

    def says(what: str, result: object) -> Any:
        def build(*a: object, **kw: object) -> object:
            print(f"{what} progress")
            sys.stdout.flush()
            os.write(1, f"{what} container\n".encode())
            return result

        return build

    for where, name, what, result in (
        (build_mod, "check_podman_machine_macos", "machine", None),
        (cli_mod, "_do_build_container", "container", "tag"),
        (cli_mod, "build_kernel", "kernel", {"ok": True}),
        (cli_mod, "build_lustre", "lustre", {"ok": True}),
        (cli_mod, "snapshot_lustre", "snapshot", None),
        (cli_mod, "build_image", "image", tmp_targets / "i"),
        (cli_mod, "build_image_base", "base", "tag"),
        (zfs_build, "build_zfs", "zfs", tmp_targets / "z"),
        (mofed_kmod_build, "build_mofed_kmods", "mofed", tmp_targets / "m"),
    ):
        monkeypatch.setattr(where, name, says(what, result))
    if argv[0] == "all":
        monkeypatch.setattr(
            build_mod, "_resolve_zfs", says("zfs", (None, None, None))
        )
    monkeypatch.setattr(build_mod, "_warn_low_disk", lambda check_store: None)
    monkeypatch.setattr(build_mod, "_preflight_container", lambda *a: None)
    monkeypatch.setattr(cli_mod, "_gate_lustre_validation", MagicMock())
    monkeypatch.setattr(cli_mod, "TargetConfig", lambda *a, **kw: tc)

    argv = [str(lustre_tree) if a == "TREE" else a for a in argv]
    rc = _run_main(["build", argv[0], "rocky9", *argv[1:], "--json"])
    sys.stdout.flush()
    out, err = capfd.readouterr()
    assert rc == EXIT_OK, err
    json.loads(out)
    for what in ran:
        assert f"{what} progress" in err and f"{what} container" in err


# ---------------------------------------------------------------------------
# Build step timing
# ---------------------------------------------------------------------------


class TestBuildAllTiming:
    """`build all` reports where the time went.

    A run is tens of minutes, mostly the kernel, and without this there
    is no record afterwards of which step ate it.
    """

    def _run_build_all(
        self, tmp_targets: Path, lustre_tree: Path, *extra: str
    ) -> int:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        tc = _make_tc(tmp_targets)
        vr = ValidationResult(
            status="ok",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="ok",
        )
        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "validate_target", return_value=vr),
            patch.object(cli_mod, "_do_build_container"),
            patch.object(cli_mod, "build_kernel", return_value={"ok": True}),
            patch.object(cli_mod, "build_lustre", return_value={"ok": True}),
            patch.object(cli_mod, "snapshot_lustre"),
            patch.object(cli_mod, "build_image"),
        ):
            return _run_main(
                [
                    "build",
                    "all",
                    "rocky9",
                    "--yes",
                    "--lustre-tree",
                    str(lustre_tree),
                    *extra,
                ]
            )

    def test_human_output_breaks_the_time_down_by_step(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        rc = self._run_build_all(tmp_targets, lustre_tree)
        assert rc == EXIT_OK
        out = capsys.readouterr().out
        assert "build all rocky9 finished in" in out
        for step in ("container", "kernel", "lustre", "snapshot", "image"):
            assert f"{step} took" in out

    def test_json_carries_the_timings(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        rc = self._run_build_all(tmp_targets, lustre_tree, "--json")
        assert rc == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert "seconds" in payload
        assert set(payload["step_seconds"]) == {
            "container",
            "kernel",
            "lustre",
            "snapshot",
            "image",
        }

    def test_json_output_is_still_only_json(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        """The per-step and summary lines are for humans; emitting them
        under --json would break every consumer of it."""
        self._run_build_all(tmp_targets, lustre_tree, "--json")
        out = capsys.readouterr().out
        assert "took" not in out
        assert "finished in" not in out
        json.loads(out)

    def test_a_skipped_lustre_step_is_absent_from_the_breakdown(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_targets: Path,
        lustre_tree: Path,
    ) -> None:
        rc = self._run_build_all(tmp_targets, lustre_tree, "--skip-lustre")
        assert rc == EXIT_OK
        out = capsys.readouterr().out
        assert "lustre took" not in out
        assert "snapshot took" not in out
        assert "kernel took" in out
        assert "image took" in out


def test_image_only_variant_shares_base_lustre_staging(tmp_path: Path) -> None:
    """Lustre is compiled in the build container, so the staging dir is
    keyed on it.  rocky10's gce variant only changes the VM image and
    builds in the base container: looking for a `<kernel>__gce` staging
    dir sent `build image --variant gce` hunting for a Lustre build that
    no command produces.  MOFED, which has a container of its own, keeps
    its sibling directory.
    """
    from ltvm_pkg.lustre_build import staging_path

    def at(target: str, variant: str) -> Path:
        return staging_path(
            tmp_path, target, arch="x86_64", kernel="K", variant=variant
        )

    assert at("rocky10", "gce") == at("rocky10", "base")
    assert at("rocky9", "mofed-24").name == "K__mofed-24"


# The autouse _neutralize_host_clean_state stubs this out; collection
# runs before it, so the real one is kept here.
from ltvm_pkg.cli import build as _build_mod  # noqa: E402

_REAL_WARN_LOW_DISK = _build_mod._warn_low_disk


class TestWarnLowDisk:
    def _usage(self, free: int) -> object:
        from types import SimpleNamespace

        return SimpleNamespace(free=free)

    def test_warns_once_per_filesystem(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import ltvm_pkg.target_config as cfg

        monkeypatch.setattr(cfg, "ARTIFACTS_DIR", tmp_path / "artifacts")
        monkeypatch.setattr(_build_mod.Path, "home", lambda: tmp_path)
        # A store on the same filesystem as the artifacts.
        monkeypatch.setattr(
            "ltvm_pkg.release_build.podman_store",
            lambda: tmp_path / "storage",
        )
        with patch.object(
            _build_mod.shutil,
            "disk_usage",
            return_value=self._usage(5 * 1024**3),
        ):
            _REAL_WARN_LOW_DISK()
        err = capsys.readouterr().err
        assert err.count("WARNING: only 5.0 GiB free") == 1
        assert "ltvm clean" in err

    def test_quiet_with_room(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import ltvm_pkg.target_config as cfg

        monkeypatch.setattr(cfg, "ARTIFACTS_DIR", tmp_path / "artifacts")
        monkeypatch.setattr(
            "ltvm_pkg.release_build.podman_store",
            lambda: tmp_path / "storage",
        )
        with patch.object(
            _build_mod.shutil,
            "disk_usage",
            return_value=self._usage(_build_mod.LOW_DISK_BYTES),
        ):
            _REAL_WARN_LOW_DISK()
        assert capsys.readouterr().err == ""
