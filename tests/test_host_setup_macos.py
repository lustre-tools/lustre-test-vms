"""Steps of `ltvm install` on macOS, with every command stubbed."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ltvm_pkg import host_setup as hs
from ltvm_pkg import shell_completion, vm_claim


@pytest.fixture
def vmnet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """A host whose socket_vmnet plist is current and loaded."""
    plist = tmp_path / "socket_vmnet.plist"
    plist.write_text("current")
    socket = tmp_path / "keg" / "var" / "run" / "socket_vmnet"
    sudo = MagicMock()
    monkeypatch.setattr(hs, "SOCKET_VMNET_PLIST_PATH", plist)
    monkeypatch.setattr(hs, "_render_socket_vmnet_plist", lambda: "current")
    monkeypatch.setattr(hs, "socket_vmnet_socket_path", lambda: socket)
    monkeypatch.setattr(hs, "_socket_vmnet_daemon_loaded", lambda: True)
    monkeypatch.setattr(hs, "_sudo_prime", MagicMock())
    monkeypatch.setattr(hs, "_sudo_run", sudo)
    sudo.replace = MagicMock()
    monkeypatch.setattr(hs, "_launchd_replace", sudo.replace)
    return sudo


def test_missing_socket_directory_is_made_again(
    vmnet: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: `brew upgrade socket_vmnet` moves the keg and leaves
    the directory behind, but the plist does not change, so install said
    "already loaded" and the daemon had nowhere to bind its socket."""
    directory = hs.socket_vmnet_socket_path().parent
    log = MagicMock()
    monkeypatch.setattr(hs, "log", log)
    hs.install_socket_vmnet_launchd_macos()
    commands = [c.args[0] for c in vmnet.call_args_list]
    assert ["mkdir", "-p", str(directory)] in commands
    # one still running holds its socket in the old keg
    vmnet.replace.assert_called_once()
    assert "lose their network" in log.warning.call_args.args[0]


def test_socket_vmnet_left_alone_when_complete(vmnet: MagicMock) -> None:
    hs.socket_vmnet_socket_path().parent.mkdir(parents=True)
    hs.install_socket_vmnet_launchd_macos()
    vmnet.assert_not_called()
    vmnet.replace.assert_not_called()


@pytest.fixture
def mac_install(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """_run_setup_macos with its steps stubbed; returns the completion
    installer."""
    for name in (
        "install_qemu_macos",
        "install_image_tools_macos",
        "_setup_shared_vm_dirs_macos",
        "install_socket_vmnet_macos",
        "install_socket_vmnet_launchd_macos",
        "install_sshpass_macos",
        "install_dnsmasq_macos",
        "install_dnsmasq_reload_macos",
        "install_podman_macos",
        "_check_stale_ltvm_launcher",
        "_install_ltvm_launcher",
        "_sudo_prime",
        "_record_host_setup",
    ):
        monkeypatch.setattr(hs, name, MagicMock())
    monkeypatch.setattr(hs, "_ltvm_launcher_needs_write", lambda *a: False)
    monkeypatch.setattr(hs, "is_macos", lambda: True)
    monkeypatch.setattr(hs.os, "geteuid", lambda: 501)
    monkeypatch.setattr(vm_claim, "ensure_claims_dir", MagicMock())
    monkeypatch.setattr(shell_completion, "argcomplete_missing", lambda: None)
    install = MagicMock(return_value=[])
    monkeypatch.setattr(shell_completion, "install", install)
    return install


def test_install_sets_up_tab_completion(mac_install: MagicMock) -> None:
    """Regression: the macOS install returned before the completion step,
    so doctor reported it missing right after a clean install."""
    hs.run_setup()
    mac_install.assert_called_once_with()


def test_completion_failure_does_not_fail_install(
    mac_install: MagicMock,
) -> None:
    mac_install.return_value = [
        shell_completion.Result("zsh", Path("/x/_ltvm"), "failed", "denied")
    ]
    hs.run_setup()
    assert hs._record_host_setup.called  # type: ignore[attr-defined]
