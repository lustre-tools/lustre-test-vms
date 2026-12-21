"""Steps of `ltvm install` on macOS, with every command stubbed."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ltvm_pkg import host_setup as hs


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
