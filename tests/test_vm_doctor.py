"""Tests for ltvm_pkg/vm_commands.py::cmd_doctor and its helpers.

cmd_doctor audits the host for VM state that has diverged from the
filesystem: stale PIDs, orphan overlays / disks / sockets, stale
/etc/hosts and ssh-config entries, dead TAPs, cluster files with
destroyed nodes, and missing host tools needed by `ltvm target export`.
With --fix it attempts to repair each (except partial-cluster
degradation, which is ambiguous).

These tests pin each orphan-detection + fix path so a future refactor
can't accidentally drop a case or mis-cite which --fix action was run.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import platform
import sys
from collections import namedtuple
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import host_checks, host_setup, update_check, vm_commands
from ltvm_pkg.cli import setup
from ltvm_pkg.findings import ADVICE, ISSUE, advice
from ltvm_pkg.vm_state import MARKER, VMInfo
from tests.host_marks import x86_host  # noqa: F401
from tests.settled import settled


@pytest.fixture
def tmp_vmdir(tmp_path: Path) -> Iterator[Path]:
    sockets = tmp_path / "sockets"
    overlays = tmp_path / "overlays"
    sockets.mkdir()
    overlays.mkdir()
    with (
        patch("ltvm_pkg.vm_state.VM_DIR", tmp_path),
        patch("ltvm_pkg.vm_state.SOCKETS", sockets),
        patch("ltvm_pkg.vm_state.OVERLAYS", overlays),
        patch("ltvm_pkg.vm_commands.SOCKETS", sockets),
        patch("ltvm_pkg.vm_commands.OVERLAYS", overlays),
    ):
        yield tmp_path


@pytest.fixture
def doctor_env(
    tmp_vmdir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict]:
    """Isolate cmd_doctor from host /etc/hosts, ssh config, and
    `ip link`, and from every other checker it would trip on."""
    monkeypatch.delenv("CI", raising=False)
    fake_hosts = tmp_path / "hosts"
    fake_hosts.write_text("")
    fake_ssh_dir = tmp_path / ".ssh"
    fake_ssh_dir.mkdir()
    (fake_ssh_dir / "config").write_text("")

    # `ip link` returns nothing (no tap devices)
    ip_out = MagicMock(returncode=0, stdout="", stderr="")
    # A healthy artifacts volume, whatever the host's; the disk tests
    # patch disk_usage again inside.
    plenty = namedtuple("Usage", "total used free")(
        500 * 1024**3, 100 * 1024**3, 400 * 1024**3
    )

    with (
        patch("ltvm_pkg.vm_commands.Path", side_effect=lambda p: Path(p)),
        patch(
            "ltvm_pkg.vm_commands._real_user_ssh_dir",
            return_value=("root", fake_ssh_dir),
        ),
        patch("ltvm_pkg.vm_commands.run", return_value=ip_out) as mock_run,
        # It starts the host's QEMU, on a Mac.
        patch("ltvm_pkg.suite_fork.host_problem", return_value=None),
        patch("ltvm_pkg.host_checks.hvf_el2_supported", return_value=False),
        # The host's own QEMU, on a Mac.
        patch("ltvm_pkg.host_setup.qemu_macos_outdated", return_value=None),
        patch("ltvm_pkg.host_setup.qemu_macos_users_own", return_value=None),
        patch("ltvm_pkg.vm_commands.is_running", return_value=False),
        patch("shutil.disk_usage", return_value=plenty),
    ):
        # cmd_doctor reads vm_commands.HOSTS_FILE (re-exported from
        # vm_net), so redirect that module attribute to the fake.
        with patch("ltvm_pkg.vm_commands.HOSTS_FILE", fake_hosts):
            yield {
                "hosts": fake_hosts,
                "ssh_dir": fake_ssh_dir,
                "run": mock_run,
            }


@contextlib.contextmanager
def _a_mac() -> Iterator[None]:
    with (
        patch("ltvm_pkg.vm_commands.is_macos", return_value=True),
        patch("ltvm_pkg.host_checks.is_macos", return_value=True),
    ):
        yield


@pytest.fixture
def macos_qemu(
    real_host_checks: Callable[..., None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    """The aarch64 QEMU that VMs here run on."""
    binary = tmp_path / "qemu-system-aarch64"
    binary.touch()
    monkeypatch.setattr(
        "ltvm_pkg.host_checks.qemu_binary_for_arch", lambda arch: str(binary)
    )
    real_host_checks("macos_qemu")
    return str(binary)


def _make_args(fix: bool = False) -> argparse.Namespace:
    return argparse.Namespace(fix=fix, json=False)


@pytest.fixture
def qemu_offer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    prefix = tmp_path / "qemu"
    packaged = prefix / "old-package" / "bin"
    packaged.mkdir(parents=True)
    (prefix / "linux-current").symlink_to("old-package")
    (packaged / "qemu-system-aarch64").touch()
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    monkeypatch.setattr(host_setup, "QEMU_PREFIX", prefix)
    monkeypatch.setattr(host_setup, "DEFAULT_QEMU_PREFIX", prefix)
    monkeypatch.setattr(host_setup.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        host_setup, "HostInfo", lambda: MagicMock(id="ubuntu", version="24.04")
    )
    monkeypatch.setattr(
        host_setup,
        "_run_quiet",
        MagicMock(
            return_value=MagicMock(
                returncode=0, stdout="QEMU emulator version 9.2.2"
            )
        ),
    )
    # Only the version probe runs here. Both repairs and existing doctor
    # checks are covered elsewhere without involving the real host.
    monkeypatch.setattr(vm_commands, "cmd_doctor", lambda args: 0)
    monkeypatch.setattr("ltvm_pkg.priv.sudo_prime", MagicMock())
    monkeypatch.setattr(update_check, "_CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("LTVM_NO_UPDATE", raising=False)
    install = MagicMock(return_value=True)
    monkeypatch.setattr(update_check, "run_install", install)
    return install


def _run_doctor_with_tty(
    args: argparse.Namespace, *, stdin: bool = True, stdout: bool = True
) -> int:
    with (
        patch.object(sys.stdin, "isatty", return_value=stdin),
        patch.object(sys.stdout, "isatty", return_value=stdout),
    ):
        return setup.cmd_doctor(args)


@pytest.mark.parametrize("answer", ["", "yes", "n"])
def test_doctor_offers_packaged_qemu(
    qemu_offer: MagicMock,
    capsys: pytest.CaptureFixture[str],
    answer: str,
) -> None:
    with patch("builtins.input", return_value=answer) as ask:
        assert _run_doctor_with_tty(_make_args()) == 0

    host_setup._run_quiet.assert_called_once_with(
        [
            str(host_setup.QEMU_PREFIX / "old-package/bin/qemu-system-aarch64"),
            "--version",
        ],
        check=False,
    )
    version = host_setup.QEMU_VERSION
    ask.assert_called_once_with(f"Update QEMU to {version} now? [Y/n] ")
    out = capsys.readouterr().out
    assert "QEMU 9.2.2 is out of date" in out
    assert f"QEMU {version} with newer q35 and virt machine types" in out
    if answer == "n":
        qemu_offer.assert_not_called()
        assert "sudo ltvm install --qemu" in out
    else:
        qemu_offer.assert_called_once_with(
            setup._ltvm_repo_root(), qemu_only=True
        )


@pytest.mark.parametrize(
    "version",
    [
        f"{host_setup.QEMU_SOURCE_VERSION} ({host_setup.QEMU_PACKAGE})",
        "11.10.0",
    ],
)
def test_doctor_qemu_current(
    qemu_offer: MagicMock, capsys: pytest.CaptureFixture[str], version: str
) -> None:
    host_setup._run_quiet.return_value = MagicMock(
        returncode=0, stdout=f"QEMU emulator version {version}"
    )
    with patch("builtins.input") as ask:
        assert _run_doctor_with_tty(_make_args()) == 0
    ask.assert_not_called()
    qemu_offer.assert_not_called()
    assert "QEMU" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "noninteractive",
    ["stdin", "stdout", "ci", "json", "no_update", "env", "fix", "never"],
)
def test_doctor_qemu_advice_only(
    qemu_offer: MagicMock,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    noninteractive: str,
) -> None:
    # Even auto mode leaves a scripted invocation to the caller.
    mode = "never" if noninteractive == "never" else "auto"
    update_check._CONFIG_FILE.write_text(
        json.dumps({"update_check": {"mode": mode}})
    )
    args = _make_args()
    if noninteractive == "ci":
        monkeypatch.setenv("CI", "true")
    elif noninteractive == "env":
        monkeypatch.setenv("LTVM_NO_UPDATE", "1")
    elif noninteractive in ("json", "no_update", "fix"):
        setattr(args, noninteractive, True)

    with patch("builtins.input") as ask:
        assert (
            _run_doctor_with_tty(
                args,
                stdin=noninteractive != "stdin",
                stdout=noninteractive != "stdout",
            )
            == 0
        )
    ask.assert_not_called()
    qemu_offer.assert_not_called()
    captured = capsys.readouterr()
    advice = captured.err if args.json else captured.out
    assert "QEMU 9.2.2 is out of date" in advice
    assert "sudo ltvm install --qemu" in advice


def test_doctor_qemu_auto(
    qemu_offer: MagicMock,
) -> None:
    update_check._CONFIG_FILE.write_text('{"update_check":{"mode":"auto"}}')
    with patch("builtins.input") as ask:
        assert _run_doctor_with_tty(_make_args()) == 0
    ask.assert_not_called()
    qemu_offer.assert_called_once_with(setup._ltvm_repo_root(), qemu_only=True)


def test_doctor_qemu_install_failure(
    qemu_offer: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    qemu_offer.return_value = False
    with patch("builtins.input", return_value="y"):
        assert _run_doctor_with_tty(_make_args()) != 0
    out = capsys.readouterr().out
    assert "sudo ltvm install --qemu" in out
    assert "Updated to QEMU" not in out


@pytest.mark.parametrize(
    ("system", "distro", "arch"),
    [
        ("Darwin", "ubuntu", "arm64"),
        ("Windows", "ubuntu", "arm64"),
        ("Linux", "fedora", "arm64"),
        ("Linux", "ubuntu", "riscv64"),
    ],
)
def test_doctor_qemu_unsupported_host(
    qemu_offer: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    system: str,
    distro: str,
    arch: str,
) -> None:
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(platform, "machine", lambda: arch)
    monkeypatch.setattr(
        host_setup, "HostInfo", lambda: MagicMock(id=distro, version="24.04")
    )
    with patch("builtins.input") as ask:
        assert _run_doctor_with_tty(_make_args()) == 0
    ask.assert_not_called()
    qemu_offer.assert_not_called()
    host_setup._run_quiet.assert_not_called()
    assert "QEMU" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("fix", "supported_after_fix"),
    [
        (False, False),
        (True, True),
        (True, False),
    ],
)
def test_doctor_checks_and_repairs_selected_qemu_for_nesting(
    doctor_env: dict,
    macos_qemu: str,
    capsys: pytest.CaptureFixture[str],
    fix: bool,
    supported_after_fix: bool,
) -> None:
    with (
        _a_mac(),
        patch("ltvm_pkg.host_checks.hvf_el2_supported", return_value=True),
        patch(
            "ltvm_pkg.host_checks.qemu_supports_hvf_vgic",
            side_effect=[False, supported_after_fix],
        ) as check,
        patch("ltvm_pkg.host_setup.install_qemu_macos_vhost") as install,
    ):
        rc = vm_commands.cmd_doctor(_make_args(fix=fix))
    output = capsys.readouterr().out
    assert (
        f"nested virtualization needs QEMU 11.1 or newer at {macos_qemu}"
        in output
    )
    assert install.call_count == int(fix)
    assert check.call_count == 1 + int(fix)
    assert all(call.args == (macos_qemu,) for call in check.call_args_list)
    assert ("fixed: installed QEMU" in output) is supported_after_fix
    # Its VMs run, so that alone is no reason to exit 1.
    assert (rc == 0) is (supported_after_fix or not fix)


@pytest.mark.parametrize(
    ("problem", "said"),
    [
        (None, "note: suite queue forks its aarch64 VMs"),
        ("no HVF", "note: suite queue boots every VM here, no forks: no HVF"),
    ],
)
def test_doctor_says_whether_a_mac_can_fork(
    doctor_env: dict,
    capsys: pytest.CaptureFixture[str],
    problem: str | None,
    said: str,
) -> None:
    with (
        _a_mac(),
        patch("ltvm_pkg.suite_fork.host_problem", return_value=problem),
    ):
        assert vm_commands.cmd_doctor(_make_args(fix=False)) == 0
    assert said in capsys.readouterr().out


@pytest.mark.parametrize(
    ("fix", "after_fix", "ok"),
    [
        (False, "ltvm's 0.0.0-1", True),
        (True, None, True),
        (True, "ltvm's 0.0.0-1", False),
    ],
)
def test_doctor_reports_and_updates_an_outdated_macos_qemu(
    doctor_env: dict,
    macos_qemu: str,
    capsys: pytest.CaptureFixture[str],
    fix: bool,
    after_fix: str | None,
    ok: bool,
) -> None:
    """Regression: doctor asked only for 11.1 or newer, so a Mac on an
    older build of ltvm's QEMU, without ivshmem, had "no issues"."""
    with (
        _a_mac(),
        patch(
            "ltvm_pkg.host_setup.qemu_macos_outdated",
            side_effect=["ltvm's 0.0.0-1", after_fix],
        ),
        patch("ltvm_pkg.host_setup.install_qemu_macos_vhost") as install,
    ):
        rc = vm_commands.cmd_doctor(_make_args(fix=fix))
    output = capsys.readouterr().out
    assert "ltvm's 0.0.0-1" in output
    assert host_setup.QEMU_MACOS_VERSION in output
    assert install.call_count == int(fix)
    assert (rc == 0) is ok


@pytest.mark.parametrize("nesting", [False, True])
def test_doctor_fix_leaves_the_users_own_macos_qemu(
    doctor_env: dict,
    macos_qemu: str,
    capsys: pytest.CaptureFixture[str],
    nesting: bool,
) -> None:
    """Regression: --fix replaced a QEMU the user built into ltvm's
    prefix."""
    own = Path("/opt/qemu/bin/qemu-system-aarch64")
    with (
        _a_mac(),
        patch("ltvm_pkg.host_checks.hvf_el2_supported", return_value=nesting),
        patch(
            "ltvm_pkg.host_checks.qemu_supports_hvf_vgic", return_value=False
        ),
        patch("ltvm_pkg.host_setup.qemu_macos_users_own", return_value=own),
        patch("ltvm_pkg.host_setup.install_qemu_macos_vhost") as install,
    ):
        rc = vm_commands.cmd_doctor(_make_args(fix=True))
    install.assert_not_called()
    assert f"{own} is not one ltvm installed" in capsys.readouterr().out
    assert rc == 0


# ── clean ─────────────────────────────────────────────────


class TestDoctorClean:
    """No orphans, no issues -> 'no issues found' + EXIT_OK."""

    def test_clean_host_returns_ok(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc = vm_commands.cmd_doctor(_make_args(fix=False))
        assert rc == 0
        assert "no issues found" in capsys.readouterr().out

    @pytest.mark.parametrize("fix", [False, True])
    def test_json_is_all_of_stdout(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
        fix: bool,
    ) -> None:
        """--json printed the same plain text as without it."""
        VMInfo(name="ghost", ip="10.0.0.1", pid=99999).save()
        args = _make_args(fix=fix)
        args.json = True
        rc = vm_commands.cmd_doctor(args)
        got = json.loads(capsys.readouterr().out)
        assert rc == (0 if fix else 1)
        assert (got["issues"], got["fix"], got["fix_failures"]) == (1, fix, 0)
        assert "stale PID: ghost (pid 99999 dead)" in got["report"]


# ── stale PID ─────────────────────────────────────────────


class TestDoctorStalePid:
    """A VM with pid != 0 whose process is dead is 'stale PID'."""

    def test_reports_stale_pid(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        v = VMInfo(name="ghost", ip="10.0.0.1", pid=99999)
        v.save()
        rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert "stale PID: ghost" in out
        assert rc != 0  # issues present -> non-zero exit without --fix

    def test_fix_resets_pid(self, tmp_vmdir: Path, doctor_env: dict) -> None:
        v = VMInfo(name="pid-reset", ip="10.0.0.1", pid=99999)
        v.save()
        rc = vm_commands.cmd_doctor(_make_args(fix=True))
        # --fix reports issues fixed with rc=0
        assert rc == 0
        reloaded = VMInfo.load("pid-reset")
        assert reloaded.pid == 0


# ── orphan overlay / disk ─────────────────────────────────


class TestDoctorOrphanOverlay:
    """Overlay qcow2 without matching .info -> orphan."""

    def test_reports_orphan_overlay(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        overlay = tmp_vmdir / "overlays" / "orphan.qcow2"
        overlay.write_bytes(b"\x00" * 1024)
        rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert "note: orphan overlay: orphan" in out
        assert rc == 0
        assert overlay.exists()  # no --fix -> still there

    def test_fix_removes_orphan_overlay_and_disks(
        self, tmp_vmdir: Path, doctor_env: dict
    ) -> None:
        overlay = tmp_vmdir / "overlays" / "orph.qcow2"
        overlay.write_bytes(b"\x00")
        disk = tmp_vmdir / "overlays" / "orph-disk1.img"
        disk.write_bytes(b"\x00")
        vm_commands.cmd_doctor(_make_args(fix=True))
        assert not overlay.exists()
        assert not disk.exists()


class TestDoctorOrphanDisk:
    """Data disk whose overlay has been removed (mid-create crash)."""

    def test_orphan_disk_without_overlay_or_info(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        disk = tmp_vmdir / "overlays" / "lone-disk1.img"
        disk.write_bytes(b"\x00")
        rc = vm_commands.cmd_doctor(_make_args(fix=False))
        assert "note: orphan disk: lone-disk1.img" in capsys.readouterr().out
        assert rc == 0
        assert disk.exists()

    def test_fix_removes_orphan_disk(
        self, tmp_vmdir: Path, doctor_env: dict
    ) -> None:
        disk = tmp_vmdir / "overlays" / "del-disk1.img"
        disk.write_bytes(b"\x00")
        vm_commands.cmd_doctor(_make_args(fix=True))
        assert not disk.exists()


# ── orphan socket-side files ──────────────────────────────


class TestDoctorOrphanSocketFiles:
    """PID/LOG/QMP/info.lock files with no matching .info are orphans."""

    @pytest.mark.parametrize("ext", ["pid", "log", "qmp"])
    def test_reports_orphan_file(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
        ext: str,
    ) -> None:
        f = tmp_vmdir / "sockets" / f"deadvm.{ext}"
        f.write_text("")
        rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert f"note: orphan {ext}: deadvm.{ext}" in out
        assert rc == 0

    def test_watch_socket_of_a_live_vm_is_not_an_orphan(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        sockets = tmp_vmdir / "sockets"
        (sockets / "livevm.info").write_text("NAME=livevm\nIP=192.168.100.9\n")
        watch = sockets / "livevm.watch.qmp"
        watch.write_text("")
        vm_commands.cmd_doctor(_make_args(fix=True))
        assert "livevm.watch.qmp" not in capsys.readouterr().out
        assert watch.exists()

    def test_watch_socket_of_a_gone_vm_is_an_orphan(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        (tmp_vmdir / "sockets" / "deadvm.watch.qmp").write_text("")
        vm_commands.cmd_doctor(_make_args(fix=False))
        assert "orphan qmp: deadvm.watch.qmp" in capsys.readouterr().out

    def test_orphan_info_lock_reported(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        f = tmp_vmdir / "sockets" / ".zombie.info.lock"
        f.write_text("")
        rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert "note: orphan info lock" in out
        assert rc == 0

    def test_fix_removes_all(self, tmp_vmdir: Path, doctor_env: dict) -> None:
        files = [
            tmp_vmdir / "sockets" / "v.pid",
            tmp_vmdir / "sockets" / "v.log",
            tmp_vmdir / "sockets" / "v.qmp",
            tmp_vmdir / "sockets" / ".v.info.lock",
        ]
        for f in files:
            f.write_text("")
        vm_commands.cmd_doctor(_make_args(fix=True))
        for f in files:
            assert not f.exists()


# ── stale /etc/hosts ──────────────────────────────────────


class TestDoctorStaleHosts:
    """/etc/hosts entries with the ltvm MARKER whose VM is gone."""

    def test_reports_stale_entry(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        doctor_env["hosts"].write_text(f"10.0.0.99 dead-vm {MARKER}:dead-vm\n")
        rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert "stale hosts entry: dead-vm" in out
        assert rc != 0

    def test_fix_calls_unregister(
        self, tmp_vmdir: Path, doctor_env: dict
    ) -> None:
        doctor_env["hosts"].write_text(f"10.0.0.99 dead2 {MARKER}:dead2\n")
        with patch("ltvm_pkg.vm_commands.unregister_ssh_name") as mock_unreg:
            vm_commands.cmd_doctor(_make_args(fix=True))
        mock_unreg.assert_called_with("dead2")

    @pytest.mark.parametrize("where", ["hosts", "ssh config"])
    def test_a_running_vm_of_another_directory_keeps_its_entry(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        running_qemu: Any,
        capsys: pytest.CaptureFixture[str],
        where: str,
    ) -> None:
        """Regression: --fix removed it, as this directory has no such
        VM."""
        running_qemu("theirs", "bridge,id=net0,br=fcbr0")
        files = {
            "hosts": doctor_env["hosts"],
            "ssh config": doctor_env["ssh_dir"] / "config",
        }
        files[where].write_text(f"10.0.0.99 theirs {MARKER}:theirs\n")
        with patch("ltvm_pkg.vm_commands.unregister_ssh_name") as mock_unreg:
            vm_commands.cmd_doctor(_make_args(fix=True))
        mock_unreg.assert_not_called()
        assert "theirs" not in capsys.readouterr().out


# ── stale ssh config ──────────────────────────────────────


class TestDoctorStaleSshConfig:
    def test_reports_stale_ssh_entry(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        (doctor_env["ssh_dir"] / "config").write_text(
            f"Host dead-ssh\n  HostName 10.0.0.99  {MARKER}:dead-ssh\n"
        )
        rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert "stale ssh config: dead-ssh" in out
        assert rc != 0


# ── unreadable VM state ───────────────────────────────────


def _write_foreign_vm(sockets: Path, name: str) -> None:
    """A .info from another ltvm, with a NIC type this one lacks."""
    (sockets / f"{name}.info").write_text(
        f"NAME={name}\nIP=10.0.0.9\nPID=0\nNICS=warpnet:x=1|warpnet:x=1\n"
    )


class TestDoctorUnreadableVM:
    """A VM this ltvm cannot load is reported, and the rest still checked."""

    def test_reports_it_and_checks_the_others(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _write_foreign_vm(tmp_vmdir / "sockets", "foreign")
        VMInfo(name="ghost", ip="10.0.0.1", pid=99999).save()
        rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert "unreadable VM state: foreign (unknown --nic type" in out
        assert "stale PID: ghost" in out
        assert rc != 0

    def test_fix_leaves_it_alone(
        self, tmp_vmdir: Path, doctor_env: dict
    ) -> None:
        _write_foreign_vm(tmp_vmdir / "sockets", "foreign")
        info = tmp_vmdir / "sockets" / "foreign.info"
        before = info.read_text()
        vm_commands.cmd_doctor(_make_args(fix=True))
        assert info.read_text() == before

    def test_its_taps_are_counted_from_the_raw_nics_line(
        self, tmp_vmdir: Path
    ) -> None:
        _write_foreign_vm(tmp_vmdir / "sockets", "foreign")
        assert vm_commands._unreadable_vm_taps("foreign") == {
            "tap-foreign",
            "tap-foreign-1",
            "tap-foreign-2",
        }


# ── orphan TAPs ───────────────────────────────────────────


@pytest.mark.skipif(
    platform.system() == "Darwin",
    reason="orphan-TAP probe is Linux-only; macOS uses socket_vmnet",
)
class TestDoctorOrphanTaps:
    """tap-* interfaces that don't belong to any running VM are orphans."""

    def test_reports_orphan_tap(
        self,
        tmp_vmdir: Path,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        # Mock everything as `doctor_env` did but with a non-empty `ip -o link`.
        fake_hosts = tmp_path / "hosts"
        fake_hosts.write_text("")
        ssh_dir = tmp_path / ".ssh"
        ssh_dir.mkdir()
        (ssh_dir / "config").write_text("")

        ip_out = MagicMock(
            returncode=0,
            stdout="3: tap-orphaned@if22: <BROADCAST> ...\n",
            stderr="",
        )

        with (
            patch("ltvm_pkg.vm_commands.HOSTS_FILE", fake_hosts),
            patch(
                "ltvm_pkg.vm_commands._real_user_ssh_dir",
                return_value=("root", ssh_dir),
            ),
            patch("ltvm_pkg.vm_commands.run", return_value=ip_out) as mock_run,
            patch("ltvm_pkg.vm_commands.is_running", return_value=False),
        ):
            rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert "orphan TAP: tap-orphaned" in out
        assert rc != 0
        # --fix would `ip link del` (not tested here: we use fix=False).
        # All run calls here are `ip -o link show` probes.
        assert mock_run.called

    def test_a_running_vm_of_another_directory_keeps_its_tap(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        running_qemu: Any,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Regression: --fix deleted it and cut that VM off."""
        running_qemu("theirs")
        doctor_env["run"].return_value = MagicMock(
            returncode=0,
            stdout="3: tap-theirs: <BROADCAST>\n4: tap-gone: <BROADCAST>\n",
            stderr="",
        )
        ok = MagicMock(returncode=0)
        with (
            patch("ltvm_pkg.vm_commands.is_macos", return_value=False),
            patch("ltvm_pkg.vm_commands.sudo_run", return_value=ok) as sudo,
        ):
            vm_commands.cmd_doctor(_make_args(fix=True))
        deleted = [
            c.args[0][3]
            for c in sudo.call_args_list
            if c.args[0][:3] == ["ip", "link", "del"]
        ]
        assert deleted == ["tap-gone"]
        assert "tap-theirs" not in capsys.readouterr().out


# ── missing export tools ──────────────────────────────────


def _missing_export_tools() -> list[str]:
    missing: list[str] = host_checks._look_export_tools("")["missing"]
    return missing


@pytest.mark.usefixtures("x86_host")
class TestCheckExportTools:
    """What the check finds, apart from the rest of doctor."""

    @pytest.fixture(autouse=True)
    def _linux_host(self, tmp_path: Path) -> Iterator[None]:
        """A Linux host whose GRUB modules are present, so each test
        sees only the tool it takes away -- on any build host."""
        with (
            patch("ltvm_pkg.host_checks.is_macos", return_value=False),
            patch("ltvm_pkg.image_export.GRUB_EFI_DIR", tmp_path),
            patch("ltvm_pkg.image_export.GRUB_PC_DIR", tmp_path),
        ):
            yield

    def test_bios_modules_missing(self, tmp_path: Path) -> None:
        """EL's grub2-tools has grub2-install but not the modules."""
        with (
            patch("ltvm_pkg.image_export.GRUB_PC_DIR", tmp_path / "nope"),
            patch("shutil.which", return_value="/usr/bin/x"),
        ):
            warnings = _missing_export_tools()
        assert warnings == [f"missing GRUB BIOS modules: {tmp_path / 'nope'}"]

    def test_nothing_is_an_issue_on_macos(self) -> None:
        """Export needs losetup and mount, so on a Mac it cannot run
        at all; its tools missing must not keep doctor failing."""
        with (
            patch("ltvm_pkg.host_checks.is_macos", return_value=True),
            patch("shutil.which", return_value=None),
        ):
            assert _missing_export_tools() == []

    def test_all_present_no_warnings(self) -> None:
        with patch(
            "shutil.which",
            side_effect=lambda tool: f"/usr/bin/{tool}",
        ):
            assert _missing_export_tools() == []

    def test_parted_missing(self) -> None:
        def which(t: str) -> str | None:
            return None if t == "parted" else f"/usr/bin/{t}"

        with patch("shutil.which", side_effect=which):
            warnings = _missing_export_tools()
        assert any("parted" in w for w in warnings)

    def test_qemu_img_missing(self) -> None:
        def which(t: str) -> str | None:
            return None if t == host_checks.QEMU_IMG else f"/usr/bin/{t}"

        with patch("shutil.which", side_effect=which):
            warnings = _missing_export_tools()
        assert any("qemu-img" in w for w in warnings)

    def test_either_grub_flavour_accepted(self) -> None:
        """grub2-install XOR grub-install is fine."""

        def which(t: str) -> str | None:
            if t == "grub-install":
                return "/usr/sbin/grub-install"
            if t == "grub2-install":
                return None
            return f"/usr/bin/{t}"

        with patch("shutil.which", side_effect=which):
            warnings = _missing_export_tools()
        assert not any("grub" in w for w in warnings)

    def test_neither_grub_flavour_warns(self) -> None:
        def which(t: str) -> str | None:
            if t in ("grub-install", "grub2-install"):
                return None
            return f"/usr/bin/{t}"

        with patch("shutil.which", side_effect=which):
            warnings = _missing_export_tools()
        assert any("grub" in w for w in warnings)


# ── non-interactive --fix flow ───────────────────────────


class TestDoctorInteractivePrompt:
    """Non-tty callers get the 'run with --fix' hint; tty callers get
    the interactive prompt that can recurse with args.fix=True."""

    def test_no_tty_prints_fix_hint(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Seed a stale PID so issues > 0.
        VMInfo(name="pending", ip="10.0.0.1", pid=99999).save()
        with (
            patch("sys.stdin.isatty", return_value=False),
            patch("sys.stdout.isatty", return_value=False),
        ):
            rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert "run with --fix" in out
        assert rc != 0

    @pytest.mark.parametrize("fix", [False, True])
    def test_notes_name_the_option_and_ask_nothing(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
        fix: bool,
    ) -> None:
        (tmp_vmdir / "overlays" / "left.qcow2").write_bytes(b"\x00")
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch("builtins.input", side_effect=AssertionError),
        ):
            rc = vm_commands.cmd_doctor(_make_args(fix=fix))
        out = capsys.readouterr().out
        assert rc == 0
        assert "no issues found" in out
        assert ("run with --fix" in out) is not fix

    def test_tty_yes_runs_fix(self, tmp_vmdir: Path, doctor_env: dict) -> None:
        VMInfo(name="promptfix", ip="10.0.0.1", pid=99999).save()
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch("builtins.input", return_value="y"),
        ):
            rc = vm_commands.cmd_doctor(_make_args(fix=False))
        # After recursion with args.fix=True, rc is 0 (fixed)
        assert rc == 0
        assert VMInfo.load("promptfix").pid == 0

    def test_tty_no_returns_error(
        self, tmp_vmdir: Path, doctor_env: dict
    ) -> None:
        VMInfo(name="promptkeep", ip="10.0.0.1", pid=99999).save()
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch("builtins.input", return_value="n"),
        ):
            rc = vm_commands.cmd_doctor(_make_args(fix=False))
        assert rc != 0
        # User said no -> nothing is repaired
        assert VMInfo.load("promptkeep").pid == 99999


# ── disk usage ────────────────────────────────────────────


class TestDoctorDiskUsage:
    """Doctor reports artifacts/-volume disk capacity always, and says
    when little is free."""

    def test_info_line_always_printed(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from collections import namedtuple

        Usage = namedtuple("Usage", "total used free")
        # 500GB total, plenty free.
        plenty = Usage(
            total=500 * 1024**3, used=100 * 1024**3, free=400 * 1024**3
        )
        with patch("shutil.disk_usage", return_value=plenty):
            rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert "disk:" in out
        assert "free" in out
        # No issue flagged when usage is healthy.
        assert rc == 0
        assert "no issues found" in out

    def test_low_free_flagged(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from collections import namedtuple

        Usage = namedtuple("Usage", "total used free")
        # 500GB total, 5GB free -> well below the 20GB / 10% thresholds.
        tight = Usage(total=500 * 1024**3, used=495 * 1024**3, free=5 * 1024**3)
        with patch("shutil.disk_usage", return_value=tight):
            rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert "low free disk" in out
        assert "ltvm clean" in out
        # It fills up; nothing is broken yet, and scripts stop on rc.
        assert rc == 0

    def test_helper_returns_warnings_and_info(self) -> None:
        """Direct unit test of _check_artifacts_disk_usage so the
        threshold logic doesn't depend on the broader doctor scaffolding.
        """
        from collections import namedtuple

        Usage = namedtuple("Usage", "total used free")
        from ltvm_pkg.vm_commands import _check_artifacts_disk_usage

        # 8% free -> below the percentage threshold even though absolute
        # bytes exceed 20GB.
        skewed = Usage(
            total=1000 * 1024**3, used=920 * 1024**3, free=80 * 1024**3
        )
        with patch("shutil.disk_usage", return_value=skewed):
            (low,), said, _ = settled(
                _check_artifacts_disk_usage(), level=ADVICE
            )
        assert "low free disk" in low
        assert "free of" in said[-1]


class TestDoctorVmDisks:
    """The filesystem under VM disks, when it is not the artifacts'."""

    def test_small_vm_volume_and_a_paused_vm(
        self, tmp_vmdir: Path, tmp_path: Path
    ) -> None:
        from collections import namedtuple

        from ltvm_pkg.vm_state import VMInfo

        Usage = namedtuple("Usage", "total used free")
        VMInfo(name="tw1", ip="10.0.0.1", pid=100).save()

        def st_dev(path: Path) -> int:
            # the VM dir on one filesystem, artifacts on another
            return 1 if str(path).startswith(str(tmp_vmdir)) else 2

        with (
            patch.object(vm_commands, "_st_dev", st_dev),
            patch(
                "shutil.disk_usage",
                return_value=Usage(10 * 1024**3, 9.5 * 1024**3, 486 * 1024**2),
            ),
            patch.object(vm_commands, "is_running", return_value=True),
            patch.object(vm_commands, "run_state", return_value="io-error"),
        ):
            low, info, paused = vm_commands._check_vm_disk_usage()
        assert low.level == ADVICE and low.lines[0].startswith(
            "low free disk for VMs: 486.0 MB"
        )
        assert "the volume holding VM disks" in info.lines[0]
        assert paused.level == ISSUE
        assert "tw1: QEMU paused it on a disk write error" in paused.lines[0]

    def test_same_volume_as_artifacts_is_not_repeated(
        self, tmp_vmdir: Path
    ) -> None:
        from collections import namedtuple

        Usage = namedtuple("Usage", "total used free")
        with (
            patch.object(vm_commands, "OVERLAYS", tmp_vmdir),
            patch("ltvm_pkg.target_config.ARTIFACTS_DIR", tmp_vmdir),
            patch(
                "shutil.disk_usage",
                return_value=Usage(500 * 1024**3, 100 * 1024**3, 400 * 1024**3),
            ),
        ):
            assert list(vm_commands._check_vm_disk_usage()) == []


# ── hot and cold storage ──────────────────────────────────


class TestDoctorStorage:
    """Doctor names the hot and cold artifact directories ([storage] in
    /etc/ltvm.conf) and flags a configured cold one that is missing."""

    def _conf(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
    ) -> None:
        conf = tmp_path / "ltvm.conf"
        conf.write_text(text)
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))

    def test_hot_and_cold_reported(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        hot, cold = tmp_path / "ssd", tmp_path / "hdd"
        hot.mkdir()
        cold.mkdir()
        cold.chmod(0o2775)
        monkeypatch.setattr("ltvm_pkg.target_config.ARTIFACTS_DIR", hot)
        self._conf(
            tmp_path, monkeypatch, f"[storage]\nhot = {hot}\ncold = {cold}\n"
        )
        rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert f"storage hot: {hot}" in out
        assert f"storage cold: {cold}" in out
        assert "group-shared" in out and "free" in out
        assert rc == 0

    def test_missing_cold_is_an_issue(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        hot = tmp_path / "ssd"
        hot.mkdir()
        monkeypatch.setattr("ltvm_pkg.target_config.ARTIFACTS_DIR", hot)
        self._conf(
            tmp_path,
            monkeypatch,
            f"[storage]\nhot = {hot}\ncold = {tmp_path / 'hdd'}\n",
        )
        rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert "storage cold:" in out and "mounted" in out
        assert rc != 0


# ── agent skills ──────────────────────────────────────────


def _skills(
    fix: bool, root: Path | None, home: Path
) -> tuple[list[str], list[str], int]:
    data = host_checks._look_skills("", root, home)
    return settled(host_checks._say_skills(data), fix, ADVICE)


class TestDoctorSkillLinks:
    """`ltvm install` links the skills; doctor says when they are not.

    conftest stubs the check out, so that no test depends on whether the
    developer running it has ever run `ltvm skills`; here it is called
    directly.
    """

    @pytest.fixture
    def checkout(self, tmp_path: Path) -> Path:
        skill = tmp_path / "repo" / "skills" / "ltvm"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: ltvm\n---\n")
        return tmp_path / "repo"

    def test_unlinked_skills_are_reported(
        self, checkout: Path, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        missing, (how,), failures = _skills(False, checkout, home)
        assert any("skills not linked" in line for line in missing)
        assert failures == 0
        assert "ltvm skills" in how

    def test_fix_links_them(self, checkout: Path, tmp_path: Path) -> None:
        home = tmp_path / "home"
        missing, notes, failures = _skills(True, checkout, home)
        assert missing  # said before it is fixed
        assert "  fixed: linked" in notes
        assert failures == 0
        assert (home / ".claude" / "skills" / "ltvm").is_symlink()

    def test_fix_from_another_checkout_links_the_installed_one(
        self, checkout: Path, tmp_path: Path
    ) -> None:
        """doctor --fix in a worktree must not repoint the links at it."""
        from ltvm_pkg import host_setup_version as hsv

        home = tmp_path / "home"
        with patch.object(
            hsv, "installed_script", return_value=checkout / "ltvm"
        ):
            _skills(True, None, home)
        link = home / ".claude" / "skills" / "ltvm"
        assert link.resolve() == (checkout / "skills" / "ltvm").resolve()

    def test_linked_skills_are_not_an_issue(
        self, checkout: Path, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        _skills(True, checkout, home)
        assert _skills(False, checkout, home) == ([], [], 0)

    def test_a_hand_written_skill_is_reported_but_never_replaced(
        self, checkout: Path, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        mine = home / ".claude" / "skills" / "ltvm"
        mine.mkdir(parents=True)
        (mine / "SKILL.md").write_text("mine\n")

        said, (how,), _ = _skills(True, checkout, home)

        assert any("shadowed by a real directory" in line for line in said)
        assert "move it aside" in how  # and no "fixed:"
        assert (mine / "SKILL.md").read_text() == "mine\n"


# ── ssh client config ─────────────────────────────────────


class TestSshClientConfigError:
    """vm_net.ssh_client_config_error runs `ssh -G` and reads its rc."""

    def _run(self, **result: object) -> tuple[str | None, MagicMock]:
        from ltvm_pkg import vm_net

        with patch(
            "ltvm_pkg.vm_net.subprocess.run",
            return_value=MagicMock(stdout="", **result),
        ) as run:
            return vm_net.ssh_client_config_error("192.168.100.2"), run

    def test_parsed_config_is_fine(self) -> None:
        err, run = self._run(returncode=0, stderr="")
        assert err is None
        from ltvm_pkg.vm_net import SSH_OPTS

        argv = run.call_args.args[0]
        assert argv[:2] == ["ssh", "-G"]
        assert argv[2:-1] == SSH_OPTS
        assert argv[-1] == "root@192.168.100.2"

    def test_warning_on_success_is_not_an_error(self) -> None:
        err, _ = self._run(
            returncode=0,
            stderr="Pseudo-terminal will not be allocated because stdin "
            "is not a terminal.\n",
        )
        assert err is None

    def test_bad_permissions_are_reported(self) -> None:
        err, _ = self._run(
            returncode=255,
            stderr="Bad owner or permissions on "
            "/etc/ssh/ssh_config.d/pw-run.conf\n",
        )
        assert err == (
            "Bad owner or permissions on /etc/ssh/ssh_config.d/pw-run.conf"
        )

    def test_silent_failure_names_the_rc(self) -> None:
        err, _ = self._run(returncode=255, stderr="")
        assert err == "`ssh -G` exited 255"

    def test_missing_ssh(self) -> None:
        from ltvm_pkg import vm_net

        with patch(
            "ltvm_pkg.vm_net.subprocess.run", side_effect=FileNotFoundError
        ):
            assert (
                vm_net.ssh_client_config_error("192.168.100.2")
                == "ssh is not installed"
            )


class TestDoctorSshClientConfig:
    BAD = "Bad owner or permissions on /etc/ssh/ssh_config.d/pw-run.conf"

    def test_reported_as_an_issue(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with patch(
            "ltvm_pkg.vm_commands.ssh_client_config_error",
            return_value=self.BAD,
        ):
            rc = vm_commands.cmd_doctor(_make_args(fix=False))
        out = capsys.readouterr().out
        assert f"ssh client config broken: {self.BAD}" in out
        assert "1 issue(s) found" in out
        assert rc != 0

    def test_fix_does_not_claim_to_fix_it(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with patch(
            "ltvm_pkg.vm_commands.ssh_client_config_error",
            return_value=self.BAD,
        ):
            rc = vm_commands.cmd_doctor(_make_args(fix=True))
        out = capsys.readouterr().out
        assert "NOT fixed" in out
        assert "1 could not be fixed" in out
        assert rc != 0

    def test_a_note_that_cannot_be_fixed_is_not_an_issue_of_none(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Regression: "0 issue(s) found, 1 could not be fixed"."""
        found = [advice("x", repair=MagicMock(side_effect=OSError("no")))]
        with patch("ltvm_pkg.vm_commands._run_checks", lambda args: found):
            assert vm_commands.cmd_doctor(_make_args(fix=True)) == 1
        last = capsys.readouterr().out.splitlines()[-1]
        assert last.startswith("no issue(s) found; counting the notes, 1 ")

    def test_probes_a_vm_address(
        self, tmp_vmdir: Path, doctor_env: dict
    ) -> None:
        from ltvm_pkg.vm_state import SUBNET

        with patch(
            "ltvm_pkg.vm_commands.ssh_client_config_error", return_value=None
        ) as probe:
            assert vm_commands.cmd_doctor(_make_args(fix=False)) == 0
        probe.assert_called_once_with(f"{SUBNET}.2")


# -- shmrdmad ---------------------------------------------------------


class TestDoctorShmrdmad:
    def test_no_passwd_entry_skips_the_check(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with patch(
            "ltvm_pkg.shmrdma.daemon",
            side_effect=KeyError("getpwuid(): uid not found: 4242"),
        ):
            rc = vm_commands.cmd_doctor(_make_args(fix=False))
        assert rc == 0
        assert "no issues found" in capsys.readouterr().out

    def test_orphans_reported(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ltvm_pkg.vm_state import VMInfo

        vm = VMInfo(name="co1-a", ip="192.168.100.50", shm_daemon="10:99")
        with patch("ltvm_pkg.shmrdma._attached", return_value=[vm]):
            rc = vm_commands.cmd_doctor(_make_args(fix=False))
        assert rc != 0
        assert "the shmrdmad co1-a started against is gone" in (
            capsys.readouterr().out
        )

    def test_replaced_daemon_reported(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ltvm_pkg.vm_state import VMInfo

        old = VMInfo(name="co1-a", ip="192.168.100.50", shm_daemon="10:99")
        new = VMInfo(name="co1-b", ip="192.168.100.51", shm_daemon="20:500")
        legacy = VMInfo(name="co1-c", ip="192.168.100.52")
        with (
            patch(
                "ltvm_pkg.shmrdma._attached", return_value=[old, new, legacy]
            ),
            patch("ltvm_pkg.shmrdma.Daemon.identity", return_value="20:500"),
        ):
            rc = vm_commands.cmd_doctor(_make_args(fix=False))
        assert rc != 0
        out = capsys.readouterr().out
        assert "the shmrdmad co1-a started against is gone" in out

    @pytest.mark.parametrize("fix", [False, True])
    def test_outdated_daemon(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
        fix: bool,
    ) -> None:
        with (
            patch("ltvm_pkg.shmrdma.outdated", return_value=True),
            patch("ltvm_pkg.shmrdma.Daemon.pid", return_value=77),
            patch(
                "ltvm_pkg.shmrdma.renew_daemon", return_value="stopped"
            ) as renew,
        ):
            rc = vm_commands.cmd_doctor(_make_args(fix=fix))
        out = capsys.readouterr().out
        assert "shmrdmad (pid 77) was built from other sources" in out
        assert "in use" not in out
        assert ("  fixed: stopped" in out) == fix
        assert (rc == 0) == fix
        assert renew.call_count == fix

    def test_outdated_daemon_in_use_is_not_fixed(
        self,
        tmp_vmdir: Path,
        doctor_env: dict,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with (
            patch("ltvm_pkg.shmrdma.outdated", return_value=True),
            patch("ltvm_pkg.shmrdma.attached_vms", return_value=["co1-a"]),
            patch(
                "ltvm_pkg.shmrdma.renew_daemon",
                side_effect=RuntimeError("shmrdmad is in use by co1-a"),
            ),
        ):
            rc = vm_commands.cmd_doctor(_make_args(fix=True))
        assert rc != 0
        out = capsys.readouterr().out
        assert "than this ltvm's; in use by co1-a" in out
        assert "  NOT fixed: shmrdmad is in use by co1-a" in out
        assert "1 could not be fixed" in out


@pytest.mark.parametrize(
    ("value", "interactive"),
    [("", True), ("0", True), ("false", True), ("true", False), ("1", False)],
)
def test_ci_values_that_mean_unset(
    monkeypatch: pytest.MonkeyPatch, value: str, interactive: bool
) -> None:
    monkeypatch.setenv("CI", value)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert update_check._is_interactive() is interactive
