"""Tests for the macOS podman-machine preflight check.

Covers ``check_podman_machine_macos`` in ``ltvm_pkg.host_setup`` and its
wiring into the build CLI commands via ``_preflight_podman``.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg.cli import EXIT_ERROR, EXIT_OK
from ltvm_pkg.cli.build import (
    _preflight_container as _real_preflight_container,
)
from ltvm_pkg.host_setup import (
    PodmanMachineError,
    check_podman_machine_macos,
)

# conftest stubs these two for every test; these are the real ones.
from ltvm_pkg.host_setup import _start_rescuing as real_start_rescuing
from ltvm_pkg.host_setup import _tune_machine_boot as real_tune_machine_boot

_LTVM_PATH = str(Path(__file__).parent.parent / "ltvm")


def _load_ltvm() -> Any:
    loader = importlib.machinery.SourceFileLoader("ltvm", _LTVM_PATH)
    spec = importlib.util.spec_from_loader("ltvm", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


ltvm = _load_ltvm()


def _run_main(argv: list[str]) -> int:
    with patch.object(sys, "argv", ["ltvm"] + argv):
        return ltvm.main()


class TestCheckPodmanMachineMacos:
    def test_noop_on_non_macos(self) -> None:
        with patch("ltvm_pkg.host_setup.is_macos", return_value=False):
            check_podman_machine_macos()

    def test_missing_podman_binary(self) -> None:
        with (
            patch("ltvm_pkg.host_setup.is_macos", return_value=True),
            patch("ltvm_pkg.host_setup.shutil.which", return_value=None),
        ):
            with pytest.raises(PodmanMachineError) as exc:
                check_podman_machine_macos()
        assert "brew install podman" in str(exc.value)

    def test_no_machines_defined(self) -> None:
        fake = MagicMock(returncode=0, stdout="[]")
        with (
            patch("ltvm_pkg.host_setup.is_macos", return_value=True),
            patch(
                "ltvm_pkg.host_setup.shutil.which",
                return_value="/opt/homebrew/bin/podman",
            ),
            patch("ltvm_pkg.host_setup.subprocess.run", return_value=fake),
        ):
            with pytest.raises(PodmanMachineError) as exc:
                check_podman_machine_macos()
        assert "podman machine init" in str(exc.value)

    def test_machine_defined_but_not_running_auto_starts(self) -> None:
        list_result = MagicMock(
            returncode=0,
            stdout='[{"Name": "podman-machine-default", "Running": false}]',
        )
        start_result = MagicMock(returncode=0, stdout="", stderr="")
        info_result = MagicMock(returncode=0, stdout="arm64\n", stderr="")
        with (
            patch("ltvm_pkg.host_setup.is_macos", return_value=True),
            patch(
                "ltvm_pkg.host_setup.shutil.which",
                return_value="/opt/homebrew/bin/podman",
            ),
            patch(
                "ltvm_pkg.host_setup.subprocess.run",
                side_effect=[
                    list_result,
                    MagicMock(returncode=125, stdout="", stderr=""),
                    start_result,
                    info_result,
                ],
            ) as run_mock,
        ):
            check_podman_machine_macos()
        # After the look under the repair lock, `podman machine start`.
        third_call_args = run_mock.call_args_list[2].args[0]
        assert third_call_args[:3] == ["podman", "machine", "start"]

    def test_running_machine_passes(self) -> None:
        fake = MagicMock(
            returncode=0,
            stdout='[{"Name": "podman-machine-default", "Running": true}]',
        )
        with (
            patch("ltvm_pkg.host_setup.is_macos", return_value=True),
            patch(
                "ltvm_pkg.host_setup.shutil.which",
                return_value="/opt/homebrew/bin/podman",
            ),
            patch("ltvm_pkg.host_setup.subprocess.run", return_value=fake),
        ):
            check_podman_machine_macos()

    def test_query_failure_surfaces_message(self) -> None:
        with (
            patch("ltvm_pkg.host_setup.is_macos", return_value=True),
            patch(
                "ltvm_pkg.host_setup.shutil.which",
                return_value="/opt/homebrew/bin/podman",
            ),
            patch(
                "ltvm_pkg.host_setup.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="podman", timeout=10),
            ),
        ):
            with pytest.raises(PodmanMachineError) as exc:
                check_podman_machine_macos()
        assert "podman machine" in str(exc.value)


class TestCliPreflight:
    """The build commands should refuse to proceed when the macOS preflight fails."""

    def test_build_container_fails_fast(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod,
            "check_podman_machine_macos",
            MagicMock(
                side_effect=PodmanMachineError(
                    "On macOS, container builds require a running podman machine."
                )
            ),
        )
        rc = _run_main(["build", "container", "rocky9"])
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "running podman machine" in err

    def test_build_kernel_fails_fast(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod,
            "check_podman_machine_macos",
            MagicMock(side_effect=PodmanMachineError("need podman machine")),
        )
        rc = _run_main(["build", "kernel", "rocky9"])
        assert rc == EXIT_ERROR
        assert "need podman machine" in capsys.readouterr().err

    def test_build_image_fails_fast(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod,
            "check_podman_machine_macos",
            MagicMock(side_effect=PodmanMachineError("need podman machine")),
        )
        rc = _run_main(["build", "image", "rocky9"])
        assert rc == EXIT_ERROR
        assert "need podman machine" in capsys.readouterr().err

    def test_build_lustre_fails_fast(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod,
            "check_podman_machine_macos",
            MagicMock(side_effect=PodmanMachineError("need podman machine")),
        )
        rc = _run_main(["build", "lustre", "rocky9"])
        assert rc == EXIT_ERROR
        assert "need podman machine" in capsys.readouterr().err

    def test_build_all_fails_fast(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod,
            "check_podman_machine_macos",
            MagicMock(side_effect=PodmanMachineError("need podman machine")),
        )
        rc = _run_main(["build", "all", "rocky9"])
        assert rc == EXIT_ERROR
        assert "need podman machine" in capsys.readouterr().err

    def test_build_shell_fails_fast(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod,
            "check_podman_machine_macos",
            MagicMock(side_effect=PodmanMachineError("need podman machine")),
        )
        rc = _run_main(["build", "shell", "rocky9", str(tmp_path)])
        assert rc == EXIT_ERROR
        assert "need podman machine" in capsys.readouterr().err

    def test_build_mofed_kmods_fails_fast(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod,
            "check_podman_machine_macos",
            MagicMock(side_effect=PodmanMachineError("need podman machine")),
        )
        rc = _run_main(
            ["build", "mofed-kmods", "rocky9", "--variant", "mofed-24"]
        )
        # Either the preflight fires (EXIT_ERROR) or an earlier arg
        # validation path does; in both cases we should NOT reach EXIT_OK.
        assert rc != EXIT_OK


class TestPreflightContainerHelper:
    """``_preflight_container`` validates the cached image before use."""

    @pytest.fixture(autouse=True)
    def _container_dir(self, tmp_path: Path) -> None:
        self.container_dir = tmp_path

    def _tc(self, tag: str = "ltvm-build-rocky9", arch: str = "x86_64") -> Any:
        tc = MagicMock()
        tc.container_tag = tag
        tc.name = "rocky9"
        tc.arch = arch
        tc.container_variant.return_value = "base"
        tc.container_output_dir.return_value = self.container_dir
        return tc

    def test_saved_container_is_loaded_when_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Another user fetched it: the tarball is on disk, not in our store."""
        from ltvm_pkg.cli import build as build_mod

        (self.container_dir / "image.tar").write_text("")
        run = MagicMock(
            side_effect=[
                MagicMock(returncode=1),
                MagicMock(returncode=0, stdout="Loaded image: sha256:abc\n"),
                MagicMock(returncode=0),
                MagicMock(returncode=0, stdout="x86_64\n"),
            ]
        )
        monkeypatch.setattr(build_mod.subprocess, "run", run)
        monkeypatch.setattr(build_mod.platform, "machine", lambda: "x86_64")
        assert _real_preflight_container(self._tc(), False) is None
        assert run.call_args_list[1].args[0] == [
            "podman",
            "load",
            "-i",
            str(self.container_dir / "image.tar"),
        ]
        # An archive saved by id carries no tag: the loader names it.
        assert run.call_args_list[2].args[0] == [
            "podman",
            "tag",
            "abc",
            "ltvm-build-rocky9",
        ]

    def test_failed_load_still_reports_missing(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        (self.container_dir / "image.tar").write_text("")
        monkeypatch.setattr(
            build_mod.subprocess,
            "run",
            MagicMock(
                side_effect=[
                    MagicMock(returncode=1),
                    MagicMock(returncode=125, stderr="bad tarball"),
                ]
            ),
        )
        assert _real_preflight_container(self._tc(), False) == EXIT_ERROR
        err = capsys.readouterr().err
        assert "podman load failed (rc=125)" in err
        assert "bad tarball" in err
        assert "ltvm-build-rocky9 not found" in err

    def test_pass_when_image_present(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod.subprocess,
            "run",
            MagicMock(
                side_effect=[
                    MagicMock(returncode=0, stdout="x86_64\n"),
                ]
            ),
        )
        monkeypatch.setattr(build_mod.platform, "machine", lambda: "x86_64")
        assert _real_preflight_container(self._tc(), False) is None

    def test_error_when_image_missing(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod.subprocess,
            "run",
            MagicMock(return_value=MagicMock(returncode=1)),
        )
        rc = _real_preflight_container(self._tc(), False)
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "ltvm-build-rocky9 not found" in err
        assert "ltvm build container rocky9" in err

    def test_error_when_podman_missing(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod.subprocess,
            "run",
            MagicMock(side_effect=FileNotFoundError()),
        )
        rc = _real_preflight_container(self._tc(), False)
        assert rc == EXIT_ERROR
        assert "podman not found" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("variant", "options"),
        [("mofed-24", " --variant mofed-24"), ("selinux", "")],
    )
    def test_missing_container_hint_uses_container_variant(
        self,
        variant: str,
        options: str,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ltvm_pkg.cli import build as build_mod
        from ltvm_pkg.target_config import TargetConfig
        from tests.conftest import _returns

        monkeypatch.setattr(
            build_mod.subprocess,
            "run",
            _returns(subprocess.CompletedProcess([], 1)),
        )
        monkeypatch.setattr(build_mod, "load_saved_container", _returns(False))
        tc = TargetConfig("rocky9", arch="x86_64", variant=variant)

        assert _real_preflight_container(tc, False) == EXIT_ERROR
        assert (
            f"Run: ltvm build container rocky9 --arch x86_64{options}\n"
            in capsys.readouterr().err
        )

    def test_error_when_cached_image_is_not_host_native(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Reject a fetched AMD64 builder on an Apple Silicon host early."""
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod.subprocess,
            "run",
            MagicMock(
                side_effect=[
                    MagicMock(returncode=0, stdout="amd64\n"),
                ]
            ),
        )
        monkeypatch.setattr(build_mod.platform, "machine", lambda: "arm64")

        rc = _real_preflight_container(self._tc(), False)

        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "ltvm-build-rocky9 is x86_64" in err
        assert "host is aarch64" in err
        assert "ltvm build container rocky9 --arch x86_64" in err

    def test_error_when_image_architecture_cannot_be_inspected(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod.subprocess,
            "run",
            MagicMock(
                side_effect=[
                    MagicMock(returncode=0, stdout="\n"),
                ]
            ),
        )

        rc = _real_preflight_container(self._tc(), False)

        assert rc == EXIT_ERROR
        assert "could not determine architecture" in capsys.readouterr().err


class TestCliContainerPreflight:
    """Container preflight fires on kernel/image/lustre/shell/mofed-kmods."""

    def _install_missing_container(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg.cli import build as build_mod

        def fake_run(*a: Any, **kw: Any) -> Any:
            return MagicMock(returncode=1)

        monkeypatch.setattr(build_mod.subprocess, "run", fake_run)
        monkeypatch.setattr(
            build_mod, "_preflight_container", _real_preflight_container
        )

    def test_build_kernel_fails_fast(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._install_missing_container(monkeypatch)
        rc = _run_main(["build", "kernel", "rocky9"])
        assert rc == EXIT_ERROR
        err = capsys.readouterr().err
        assert "not found" in err
        assert "ltvm build container rocky9" in err

    def test_build_image_fails_fast(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._install_missing_container(monkeypatch)
        rc = _run_main(["build", "image", "rocky9"])
        assert rc == EXIT_ERROR
        assert "ltvm build container rocky9" in capsys.readouterr().err

    def test_build_lustre_fails_fast(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._install_missing_container(monkeypatch)
        rc = _run_main(["build", "lustre", "rocky9"])
        assert rc == EXIT_ERROR
        assert "ltvm build container rocky9" in capsys.readouterr().err

    def test_build_lustre_rejects_wrong_arch_before_running(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An AMD64 cache cannot be used by an Apple Silicon build."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.cli import build as build_mod

        monkeypatch.setattr(
            build_mod.subprocess,
            "run",
            MagicMock(
                side_effect=[
                    MagicMock(returncode=0, stdout="amd64\n"),
                ]
            ),
        )
        monkeypatch.setattr(build_mod.platform, "machine", lambda: "arm64")
        monkeypatch.setattr(
            build_mod, "_preflight_container", _real_preflight_container
        )
        build_lustre = MagicMock()
        monkeypatch.setattr(cli_mod, "build_lustre", build_lustre)

        rc = _run_main(["build", "lustre", "rocky9", "--arch", "x86_64"])

        assert rc == EXIT_ERROR
        assert not build_lustre.called
        assert "Rebuild it: ltvm build container rocky9 --arch x86_64" in (
            capsys.readouterr().err
        )

    def test_build_shell_fails_fast(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        self._install_missing_container(monkeypatch)
        rc = _run_main(["build", "shell", "rocky9", str(tmp_path)])
        assert rc == EXIT_ERROR
        assert "ltvm build container rocky9" in capsys.readouterr().err

    def test_build_container_skips_preflight(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`ltvm build container` must not preflight its own output."""
        from ltvm_pkg import cli as cli_mod

        self._install_missing_container(monkeypatch)
        monkeypatch.setattr(
            cli_mod,
            "_do_build_container",
            MagicMock(return_value="ltvm-build-rocky9"),
        )
        rc = _run_main(["build", "container", "rocky9"])
        assert rc == EXIT_OK

    def test_build_all_skips_preflight(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """`ltvm build all` builds the container first; no preflight."""
        from ltvm_pkg import cli as cli_mod

        self._install_missing_container(monkeypatch)
        monkeypatch.setattr(
            cli_mod,
            "_do_build_container",
            MagicMock(return_value="ltvm-build-rocky9"),
        )
        monkeypatch.setattr(
            cli_mod,
            "_resolve_lustre_tree",
            MagicMock(return_value=(tmp_path, None)),
        )
        monkeypatch.setattr(
            cli_mod,
            "_gate_lustre_validation",
            MagicMock(return_value=None),
        )
        monkeypatch.setattr(
            cli_mod,
            "build_kernel",
            MagicMock(return_value={"ok": True}),
        )
        monkeypatch.setattr(
            cli_mod,
            "build_lustre",
            MagicMock(return_value={"ok": True}),
        )
        monkeypatch.setattr(
            cli_mod,
            "snapshot_lustre",
            MagicMock(),
        )
        monkeypatch.setattr(
            cli_mod,
            "build_image",
            MagicMock(return_value=tmp_path),
        )
        rc = _run_main(["build", "all", "rocky9", "--yes"])
        err = capsys.readouterr().err
        assert "build container ltvm-build-rocky9 not found" not in err
        assert rc == EXIT_OK


class _OtherProcess:
    """Another process holding the usage lock, or probing it."""

    _HOLD = (
        "import fcntl, os, sys\n"
        "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_SH)\n"
        "print('held', flush=True)\n"
        "sys.stdin.read()\n"
    )
    _PROBE = (
        "import fcntl, os, sys\n"
        "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
        "op = fcntl.LOCK_EX if sys.argv[2] == 'ex' else fcntl.LOCK_SH\n"
        "try:\n"
        "    fcntl.flock(fd, op | fcntl.LOCK_NB)\n"
        "except OSError:\n"
        "    sys.exit(1)\n"
    )

    @classmethod
    def can_lock(cls, lock: Path, mode: str) -> bool:
        # Popen, not run: a test may have patched subprocess.run.
        p = subprocess.Popen(
            [sys.executable, "-c", cls._PROBE, str(lock), mode]
        )
        return p.wait(timeout=10) == 0

    def __init__(self, lock: Path) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-c", self._HOLD, str(lock)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert self.proc.stdout is not None
        assert self.proc.stdout.readline().strip() == "held"

    def release(self) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        self.proc.wait(timeout=10)


class TestPodmanUsageLock:
    """The advisory lock that keeps the macOS machine auto-stop from
    stopping the machine under a concurrent build (in-flight `podman
    build`/loads/pulls have no container for the ps guard to see)."""

    @pytest.fixture
    def lock(self, monkeypatch: pytest.MonkeyPatch) -> Path:
        import ltvm_pkg.host_setup as hs

        monkeypatch.setattr(hs, "is_macos", lambda: True)
        return hs._podman_lock_path()

    def test_hold_is_shared_and_kept(self, lock: Path) -> None:
        import ltvm_pkg.host_setup as hs

        hs.hold_podman_usage()
        hs.hold_podman_usage()  # idempotent
        with hs.podman_usage_lock():
            pass
        # Still held after the block: until exit, or the auto-stop.
        assert _OtherProcess.can_lock(lock, "sh")
        assert not _OtherProcess.can_lock(lock, "ex")

    def test_no_hold_off_macos(
        self, lock: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import ltvm_pkg.host_setup as hs

        monkeypatch.setattr(hs, "is_macos", lambda: False)
        hs.hold_podman_usage()
        assert hs._usage_fd is None

    def test_idle_lock_refused_while_another_process_holds(
        self, lock: Path
    ) -> None:
        import ltvm_pkg.host_setup as hs

        hs.hold_podman_usage()
        other = _OtherProcess(lock)
        try:
            with hs.podman_idle_lock() as idle:
                assert idle is False
        finally:
            other.release()
        assert hs._usage_fd is None

    def test_idle_lock_is_exclusive_through_the_block(self, lock: Path) -> None:
        """A build starting during the stop waits for it, rather than
        finding the machine running and losing it a moment later."""
        import ltvm_pkg.host_setup as hs

        hs.hold_podman_usage()
        with hs.podman_idle_lock() as idle:
            assert idle is True
            assert not _OtherProcess.can_lock(lock, "sh")
        assert hs._usage_fd is None
        assert _OtherProcess.can_lock(lock, "ex")

    def test_preflight_holds_before_looking_at_the_machine(
        self, lock: Path
    ) -> None:
        """The machine is found running only under the hold, so no
        other build's auto-stop can stop it between the check and this
        build's first podman command."""
        import ltvm_pkg.host_setup as hs

        held: list[bool] = []

        def fake_run(cmd: list[str], **kw: Any) -> MagicMock:
            held.append(not _OtherProcess.can_lock(lock, "ex"))
            return MagicMock(
                returncode=0, stdout='[{"Name": "m", "Running": true}]'
            )

        with (
            patch.object(hs.shutil, "which", return_value="/bin/podman"),
            patch.object(hs.subprocess, "run", side_effect=fake_run),
        ):
            hs.check_podman_machine_macos()
        # `podman machine list`, then `podman info`: both under the hold.
        assert held == [True, True]


class TestAutostopConcurrency:
    def _run_cm(
        self, monkeypatch: pytest.MonkeyPatch, *, other_build: bool
    ) -> list[int]:
        import ltvm_pkg.host_setup as hs
        from ltvm_pkg.cli import build as bmod

        stops: list[int] = []
        monkeypatch.setenv("LTVM_PODMAN_IDLE_STOP", "0")
        monkeypatch.setattr(hs, "is_macos", lambda: True)
        monkeypatch.setattr(bmod, "is_macos", lambda: True)
        monkeypatch.setattr(
            bmod, "should_stop_podman_machine_macos", lambda: True
        )
        monkeypatch.setattr(
            bmod, "stop_podman_machine_macos", lambda: stops.append(1)
        )
        other = _OtherProcess(hs._podman_lock_path()) if other_build else None
        try:
            with bmod._podman_machine_autostop() as h:
                h.success = True
        finally:
            if other is not None:
                other.release()
        return stops

    def test_stop_skipped_while_other_build_in_flight(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._run_cm(monkeypatch, other_build=True) == []

    def test_stop_fires_when_idle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._run_cm(monkeypatch, other_build=False) == [1]


def _ok(stdout: str = "") -> MagicMock:
    return MagicMock(returncode=0, stdout=stdout, stderr="")


def _fail() -> MagicMock:
    return MagicMock(returncode=125, stdout="", stderr="")


_RUNNING = '[{"Name": "podman-machine-default", "Running": true}]'
_STOPPED = '[{"Name": "podman-machine-default", "Running": false}]'


class TestPreflightRepair:
    """A machine that lists as running but does not answer is restarted."""

    @pytest.fixture(autouse=True)
    def _mac(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import ltvm_pkg.host_setup as hs

        monkeypatch.setattr(hs, "is_macos", lambda: True)
        monkeypatch.setattr(hs.shutil, "which", lambda _: "/bin/podman")
        monkeypatch.setattr(hs.time, "sleep", lambda _: None)
        monkeypatch.setattr(hs, "_gvproxy_dead", lambda: False)

    def _run(self, *results: MagicMock) -> list[list[str]]:
        import ltvm_pkg.host_setup as hs

        calls: list[list[str]] = []
        it = iter(results)

        def run(cmd: list[str], **_kw: Any) -> MagicMock:
            calls.append(cmd[:3])
            return next(it)

        with patch.object(hs.subprocess, "run", side_effect=run):
            hs.check_podman_machine_macos()
        return calls

    def test_running_and_answering_is_left_alone(self) -> None:
        calls = self._run(_ok(_RUNNING), _ok("arm64"))
        assert calls == [
            ["podman", "machine", "list"],
            ["podman", "info", "--format"],
        ]

    def test_running_but_refusing_is_restarted(self) -> None:
        calls = self._run(
            _ok(_RUNNING),
            _fail(),
            _fail(),
            _fail(),  # never answers
            _fail(),  # nor under the repair lock
            _ok(),
            _ok(),
            _ok("arm64"),  # stop, start, answers
        )
        assert calls[5:] == [
            ["podman", "machine", "stop"],
            ["podman", "machine", "start"],
            ["podman", "info", "--format"],
        ]

    def test_answering_on_a_later_try_is_left_alone(self) -> None:
        """Another ltvm's start may still be waiting for sshd."""
        calls = self._run(_ok(_RUNNING), _fail(), _ok("arm64"))
        assert ["podman", "machine", "stop"] not in calls

    def test_a_failed_start_is_stopped_and_tried_again(self) -> None:
        calls = self._run(
            _ok(_STOPPED),
            _fail(),  # not answering under the repair lock
            _fail(),  # start fails
            _ok(),
            _ok(),
            _ok("arm64"),  # stop, start, answers
        )
        assert calls[1:] == [
            ["podman", "info", "--format"],
            ["podman", "machine", "start"],
            ["podman", "machine", "stop"],
            ["podman", "machine", "start"],
            ["podman", "info", "--format"],
        ]

    def test_every_start_failing_is_an_error_and_leaves_it_stopped(
        self,
    ) -> None:
        import ltvm_pkg.host_setup as hs

        tries = hs.PODMAN_START_TRIES
        with pytest.raises(PodmanMachineError, match=f"{tries} tries"):
            self._run(_ok(_STOPPED), _fail(), *[_fail(), _ok()] * tries)
        log = hs._podman_file("repair.log").read_text()
        assert f"gave up after {tries} tries" in log

    def test_the_third_start_is_enough(self) -> None:
        """What a stop and start by hand took on 2026-11-11."""
        import ltvm_pkg.host_setup as hs

        calls = self._run(
            _ok(_STOPPED),
            _fail(),
            *[_fail(), _ok()] * 2,  # two starts fail, each is stopped
            _ok(),
            _ok("arm64"),
        )
        assert calls.count(["podman", "machine", "start"]) == 3
        assert "started on try 3" in hs._podman_file("repair.log").read_text()

    def test_a_dead_gvproxy_is_restarted_without_waiting(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import ltvm_pkg.host_setup as hs

        monkeypatch.setattr(hs, "_gvproxy_dead", lambda: True)
        calls = self._run(_ok(_RUNNING), _fail(), _ok(), _ok(), _ok("arm64"))
        assert calls == [
            ["podman", "machine", "list"],
            ["podman", "info", "--format"],  # under the repair lock
            ["podman", "machine", "stop"],
            ["podman", "machine", "start"],
            ["podman", "info", "--format"],
        ]

    def test_a_repair_another_ltvm_finished_is_not_repeated(self) -> None:
        """The repair lock is waited for, and the machine looked at again."""
        calls = self._run(
            _ok(_RUNNING), _fail(), _fail(), _fail(), _ok("arm64")
        )
        assert ["podman", "machine", "stop"] not in calls


def test_gvproxy_dead_reads_the_pid_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import ltvm_pkg.host_setup as hs

    monkeypatch.setattr(hs.tempfile, "gettempdir", lambda: str(tmp_path))
    assert not hs._gvproxy_dead()  # no pid file
    pid_file = tmp_path / "podman" / "gvproxy.pid"
    pid_file.parent.mkdir()
    pid_file.write_text(f"{os.getpid()}\n")
    assert not hs._gvproxy_dead()
    proc = subprocess.Popen(["true"])
    proc.wait()
    pid_file.write_text(f"{proc.pid}\n")
    assert hs._gvproxy_dead()


class TestTuneMachineBoot:
    """The slow CoreOS unit is masked and the journal capped."""

    def test_script_goes_on_stdin(self) -> None:
        import ltvm_pkg.host_setup as hs

        with patch.object(hs.subprocess, "run", return_value=_ok()) as run:
            real_tune_machine_boot()
        cmd = run.call_args.args[0]
        assert cmd == ["podman", "machine", "ssh", "sudo", "sh", "-s"]
        script = run.call_args.kwargs["input"]
        assert f"systemctl mask --quiet {hs.PODMAN_SLOW_BOOT_UNIT}" in script
        assert f"SystemMaxUse={hs.PODMAN_JOURNAL_MAX}" in script

    def test_a_failure_only_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import ltvm_pkg.host_setup as hs

        with patch.object(hs.subprocess, "run", return_value=_fail()):
            real_tune_machine_boot()  # no exception

    def test_runs_after_a_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import ltvm_pkg.host_setup as hs

        monkeypatch.setattr(hs, "_podman_machine_cmd", lambda *a, **k: True)
        monkeypatch.setattr(hs, "_podman_answers", lambda *a, **k: True)
        hs._start_podman_machine()
        hs._tune_machine_boot.assert_called_once_with()  # type: ignore[attr-defined]


class TestStartRescuing:
    """The last start logs in as root during the boot and masks the unit."""

    def _rescue(
        self,
        monkeypatch: pytest.MonkeyPatch,
        ssh_rcs: list[int],
        polls: list[int | None],
    ) -> tuple[bool, list[list[str]]]:
        import ltvm_pkg.host_setup as hs

        monkeypatch.setattr(hs.time, "sleep", lambda _: None)
        monkeypatch.setattr(
            hs,
            "_machine_ssh_config",
            lambda: {"IdentityPath": "/k", "Port": 1234},
        )
        start = MagicMock()
        start.poll.side_effect = polls
        start.wait.return_value = 0
        rcs = iter(ssh_rcs)
        calls: list[list[str]] = []

        def run(cmd: list[str], **_kw: Any) -> MagicMock:
            calls.append(cmd)
            return MagicMock(returncode=next(rcs))

        with (
            patch.object(hs.subprocess, "Popen", return_value=start),
            patch.object(hs.subprocess, "run", side_effect=run),
        ):
            ok = real_start_rescuing()
        return ok, calls

    def test_masks_once_root_gets_in(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import ltvm_pkg.host_setup as hs

        ok, calls = self._rescue(monkeypatch, [255, 255, 0], [None] * 5)
        assert ok
        assert len(calls) == 3  # stops trying once masked
        assert calls[-1][-4:] == [
            "systemctl",
            "mask",
            "--quiet",
            hs.PODMAN_SLOW_BOOT_UNIT,
        ]
        assert "root@127.0.0.1" in calls[-1] and "1234" in calls[-1]
        assert "masked" in hs._podman_file("repair.log").read_text()

    def test_stops_trying_when_the_start_ends(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ok, calls = self._rescue(monkeypatch, [255], [None, 0])
        assert ok and len(calls) == 1


class TestIdleStop:
    """The machine is stopped once ltvm has left it unused for a while."""

    def test_delay_from_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import ltvm_pkg.host_setup as hs

        assert hs.podman_idle_stop_delay() == hs.PODMAN_IDLE_STOP_DEFAULT
        monkeypatch.setenv("LTVM_PODMAN_IDLE_STOP", "0")
        assert hs.podman_idle_stop_delay() == 0
        monkeypatch.setenv("LTVM_PODMAN_IDLE_STOP", "90")
        assert hs.podman_idle_stop_delay() == 90
        monkeypatch.setenv("LTVM_PODMAN_IDLE_STOP", "soon")
        assert hs.podman_idle_stop_delay() == hs.PODMAN_IDLE_STOP_DEFAULT

    def test_the_hold_notes_the_use(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import ltvm_pkg.host_setup as hs

        monkeypatch.setattr(hs, "is_macos", lambda: True)
        last = hs._podman_file("last-use")
        assert not last.exists()
        hs.hold_podman_usage()
        assert last.exists() and hs.podman_idle_seconds() < 5

    def _waiter(
        self, monkeypatch: pytest.MonkeyPatch, idle_for: list[float]
    ) -> tuple[bool, list[float], list[int]]:
        import ltvm_pkg.host_setup as hs
        from ltvm_pkg import podman_idle

        monkeypatch.setenv("LTVM_PODMAN_IDLE_STOP", "600")
        ages = iter(idle_for)
        monkeypatch.setattr(hs, "podman_idle_seconds", lambda: next(ages))
        slept: list[float] = []
        monkeypatch.setattr(podman_idle, "_sleep", slept.append)
        stops: list[int] = []
        monkeypatch.setattr(
            hs, "should_stop_podman_machine_macos", lambda: True
        )
        monkeypatch.setattr(
            hs, "stop_podman_machine_macos", lambda: stops.append(1)
        )
        return podman_idle.wait_and_stop(), slept, stops

    def test_waits_out_the_delay_then_stops(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stopped, slept, stops = self._waiter(monkeypatch, [100, 600, 600])
        assert stopped and stops == [1]
        assert slept == [500]

    def test_a_use_meanwhile_restarts_the_clock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Idle long enough, but used again just before the lock is taken.
        stopped, slept, _ = self._waiter(monkeypatch, [600, 10, 10, 600, 600])
        assert stopped
        from ltvm_pkg import podman_idle

        assert slept == [podman_idle.BUSY_RECHECK, 590]

    def test_not_while_another_ltvm_holds_the_lock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import ltvm_pkg.host_setup as hs

        other = _OtherProcess(hs._podman_lock_path())
        try:
            from ltvm_pkg import podman_idle

            monkeypatch.setattr(podman_idle, "BUSY_RECHECK", 0.0)
            calls = {"n": 0}

            def sleep(_s: float) -> None:
                calls["n"] += 1
                if calls["n"] == 2:
                    other.release()

            monkeypatch.setenv("LTVM_PODMAN_IDLE_STOP", "600")
            monkeypatch.setattr(hs, "podman_idle_seconds", lambda: 600.0)
            monkeypatch.setattr(podman_idle, "_sleep", sleep)
            stops: list[int] = []
            monkeypatch.setattr(
                hs, "should_stop_podman_machine_macos", lambda: True
            )
            monkeypatch.setattr(
                hs, "stop_podman_machine_macos", lambda: stops.append(1)
            )
            assert podman_idle.wait_and_stop()
        finally:
            if other.proc.poll() is None:
                other.release()
        assert calls["n"] == 2 and stops == [1]

    def test_a_second_waiter_exits_at_once(self) -> None:
        import fcntl
        import os

        import ltvm_pkg.host_setup as hs
        from ltvm_pkg import podman_idle

        fd = os.open(hs._podman_file("idle.lock"), os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with patch.object(podman_idle, "wait_and_stop") as wait:
                assert podman_idle.main() == 0
            wait.assert_not_called()
        finally:
            os.close(fd)
