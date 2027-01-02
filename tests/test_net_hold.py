"""The hold that keeps a Mac's network going while a guest is paused."""

from __future__ import annotations

from typing import Any

import pytest

from ltvm_pkg import mem_snapshot_qmp, net_hold, suite_capture
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.vm_state import VMInfo

NICS = [NicSpec("tcp"), NicSpec("shmnet"), NicSpec("softroce")]
HOLDS = ["hold-net0", "hold-net1", "hold-net3"]


@pytest.fixture
def mac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_hold, "is_macos", lambda: True)


class Qemu:
    """Objects by id, and the commands in order."""

    def __init__(self, **fails: Exception) -> None:
        self.objects: set[str] = set()
        self.commands: list[str] = []
        self.fails = fails

    def run(self, command: str, arguments: dict[str, Any] | None) -> None:
        name = (arguments or {}).get("id", "")
        self.commands.append(f"{command} {name}".strip())
        if error := self.fails.get(command.replace("-", "_")):
            raise error
        if command == "object-add":
            if name in self.objects:
                raise RuntimeError(
                    f"attempt to add duplicate property '{name}' to object"
                )
            self.objects.add(name)
        elif command == "object-del":
            if name not in self.objects:
                raise RuntimeError(f"object '{name}' not found")
            self.objects.remove(name)

    def qmp(
        self,
        vm: VMInfo,
        command: str,
        arguments: dict[str, Any] | None,
        timeout: float,
    ) -> None:
        self.run(command, arguments)


def _vm(**kw: Any) -> VMInfo:
    return VMInfo(name="co1-a", ip="192.168.105.9", nics=list(NICS), **kw)


def test_the_hold_goes_on_before_the_stop_and_off_after_cont(
    mac: None,
) -> None:
    """A frame that QEMU reads after the stop blocks it for good."""
    qemu = Qemu()
    mem_snapshot_qmp.pause(_vm(), qmp=qemu.qmp)
    assert qemu.commands == [*(f"object-add {h}" for h in HOLDS), "stop"]
    qemu.commands.clear()
    mem_snapshot_qmp.resume(_vm(), qmp=qemu.qmp)
    assert qemu.commands == ["cont", *(f"object-del {h}" for h in HOLDS)]


def test_twice_is_once(mac: None) -> None:
    qemu = Qemu()
    net_hold.take(_vm(), qemu.run)
    net_hold.take(_vm(), qemu.run)
    assert sorted(qemu.objects) == HOLDS
    net_hold.release(_vm(), qemu.run)
    net_hold.release(_vm(), qemu.run)
    assert not qemu.objects


def test_no_hold_no_stop(mac: None) -> None:
    qemu = Qemu(object_add=RuntimeError("no such type"))
    with pytest.raises(RuntimeError, match="no such type"):
        mem_snapshot_qmp.pause(_vm(), qmp=qemu.qmp)
    assert "stop" not in qemu.commands


def test_a_restored_vm_starts_with_it(mac: None) -> None:
    args = net_hold.qemu_args(_vm())
    assert args[::2] == ["-object"] * 3
    assert args[1] == (
        "filter-buffer,id=hold-net0,netdev=net0,queue=tx,interval=1000"
    )


@pytest.mark.parametrize("kw", [{"fork_ram": "/t/ram"}, {"backend": "whpx"}])
def test_not_for_a_vm_with_a_network_of_its_own(
    mac: None, kw: dict[str, str]
) -> None:
    assert net_hold.qemu_args(_vm(**kw)) == []


def test_not_on_linux() -> None:
    """Its bridge drops what a stopped VM does not take."""
    qemu = Qemu()
    mem_snapshot_qmp.pause(_vm(), qmp=qemu.qmp)
    assert qemu.commands == ["stop"]
    assert net_hold.qemu_args(_vm()) == []


def test_the_flake_farm_holds_what_it_freezes(
    mac: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    qemu = Qemu()
    vm = _vm()
    monkeypatch.setattr(suite_capture.VMInfo, "load", lambda _name: vm)
    monkeypatch.setattr(suite_capture, "run_state", lambda _vm: "paused")
    monkeypatch.setattr(
        suite_capture,
        "qmp_execute",
        lambda _sock, command, arguments, _timeout: qemu.run(
            command, arguments
        ),
    )
    assert suite_capture.freeze(["co1-a"]) == {"co1-a": "paused"}
    assert qemu.commands[-1] == "stop"
    assert sorted(qemu.objects) == HOLDS
    suite_capture.thaw(["co1-a"])
    assert not qemu.objects
