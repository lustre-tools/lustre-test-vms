"""vm_fork._quiesce: the guest's script says that it is ready, or why not."""

from __future__ import annotations

import socket
import subprocess
from typing import Any

import pytest

from ltvm_pkg import suite_run, vm_fork
from ltvm_pkg.vm_state import VMInfo


def _quiesce(
    monkeypatch: pytest.MonkeyPatch, answer: bytes, rc: int = 0, err: str = ""
) -> tuple[str, str]:
    """What it returned, or its error, and the command it ran."""
    here, guest = socket.socketpair()
    here.settimeout(0.2)
    ran: list[str] = []

    def ssh(_node: str, command: str, **_kw: Any) -> Any:
        ran.append(command)
        guest.sendall(answer)
        return subprocess.CompletedProcess(command, rc, "quiet\n", err)

    monkeypatch.setattr(vm_fork, "_identity_socket", lambda _vm: here)
    monkeypatch.setattr(suite_run, "_ssh", ssh)
    with guest:
        try:
            result = vm_fork._quiesce(VMInfo(name="n1", ip="10.0.0.5"))
        except RuntimeError as e:
            result = str(e)
    return result, ran[0]


def test_waits_for_the_port_before_it_starts_the_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A guest with one vCPU has sshd up before udev has made the port:
    the script ended there, and the create timed out after 30 seconds."""
    result, command = _quiesce(monkeypatch, b"QUIESCED\n")
    assert result == "quiet"
    settle, look, start = (
        command.index(f"--exit-if-exists={vm_fork._PORT}"),
        command.index(f"ls {vm_fork._PORT}"),
        command.index("systemd-run"),
    )
    assert settle < look < start
    assert f"exec 3<>{vm_fork._PORT}\ntrap " in vm_fork._GUEST


@pytest.mark.parametrize(
    "answer, rc, err, why",
    [
        (b"ERROR\n", 0, "", "a step failed in the guest"),
        (b"", 0, "", "it did not answer within 30s"),
        (b"", 2, "ls: cannot access\n", "ls: cannot access"),
    ],
)
def test_says_why_it_could_not(
    monkeypatch: pytest.MonkeyPatch, answer: bytes, rc: int, err: str, why: str
) -> None:
    result, _ = _quiesce(monkeypatch, answer, rc, err)
    assert result == f"could not quiesce n1: {why}"
