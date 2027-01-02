"""`ltvm vm power`: cutting a VM's power over QMP (vm_power)."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import remote_host, vm_claim, vm_power, vm_state
from ltvm_pkg.cli.util import run_handler
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.vm_state import VMInfo


class FakeQemu:
    """A QEMU as vm_power sees it: its run state, links and commands."""

    def __init__(self, state: str = "running") -> None:
        self.state = state
        self.links: dict[str, bool] = {}
        self.commands: list[str] = []
        self.fails: dict[str, str] = {}
        # Status queries answered before a requested reset takes place.
        self.reset_after = 2
        self._resetting = 0
        self.closed = 0

    def connect(self, path: Path, timeout: float, tag: str = "") -> FakeQemu:
        return self

    def close(self) -> None:
        self.closed += 1

    def request(
        self, command: str, arguments: Any, rid: str, timeout: float
    ) -> dict[str, Any]:
        self.commands.append(command)
        if command in self.fails:
            return {"error": {"desc": self.fails[command]}}
        value: dict[str, Any] = {}
        if command == "query-status":
            if self._resetting:
                self._resetting -= 1
                if not self._resetting:
                    self.state = "prelaunch"
            value = {"status": self.state}
        elif command == "stop":
            # QEMU leaves a machine that is not running as it is.
            if self.state == "running":
                self.state = "paused"
        elif command == "system_reset":
            self._resetting = self.reset_after
        elif command == "cont":
            self.state = "running"
        elif command == "set_link":
            self.links[arguments["name"]] = arguments["up"]
        return {"return": value}


@pytest.fixture
def qemu(monkeypatch: pytest.MonkeyPatch) -> FakeQemu:
    q = FakeQemu()
    monkeypatch.setattr(vm_power, "Qmp", q.connect)
    monkeypatch.setattr("ltvm_pkg.qemu_run.is_running", lambda vm: True)
    monkeypatch.setattr(vm_power.time, "sleep", lambda s: None)
    return q


@pytest.fixture
def vm_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path)
    return tmp_path


def _vm(**kw: Any) -> VMInfo:
    return VMInfo(name="co1-mds1", ip="192.168.100.20", **kw)


class TestOff:
    def test_stops_resets_and_drops_the_links(self, qemu: FakeQemu) -> None:
        vm_power.off(_vm())
        assert qemu.state == vm_power.OFF
        assert qemu.links == {"net0": False}
        acts = [c for c in qemu.commands if c != "query-status"]
        # The CPUs first: a guest that goes on running after the reset
        # was asked for is one whose power was not cut.
        assert acts == ["stop", "system_reset", "set_link"]
        assert qemu.closed == 1

    def test_the_hosts_network_goes_on_on_macos(
        self, qemu: FakeQemu, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("ltvm_pkg.net_hold.is_macos", lambda: True)
        vm_power.off(_vm())
        did = [c for c in qemu.commands if c != "query-status"]
        assert did == [
            "object-add",
            "stop",
            "system_reset",
            "set_link",
            "object-del",
        ]

    def test_off_twice_does_not_reset_again(self, qemu: FakeQemu) -> None:
        qemu.state = vm_power.OFF
        vm_power.off(_vm())
        assert "system_reset" not in qemu.commands
        assert qemu.links == {"net0": False}

    @pytest.mark.parametrize("state", ["io-error", "paused", "shutdown"])
    def test_a_paused_guest_can_be_cut(
        self, qemu: FakeQemu, state: str
    ) -> None:
        qemu.state = state
        vm_power.off(_vm())
        assert qemu.state == vm_power.OFF

    @pytest.mark.parametrize("state", ["inmigrate", "postmigrate", "save-vm"])
    def test_not_while_its_memory_moves(
        self, qemu: FakeQemu, state: str
    ) -> None:
        qemu.state = state
        with pytest.raises(vm_power.PowerError, match="saved or loaded"):
            vm_power.off(_vm())
        assert qemu.commands == ["query-status"]

    def test_a_reset_that_never_comes_is_an_error(
        self, qemu: FakeQemu, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qemu.reset_after = 1 << 30
        monkeypatch.setattr(vm_power, "_TIMEOUT", 0.0)
        with pytest.raises(vm_power.PowerError, match="did not reset"):
            vm_power.off(_vm())

    def test_a_refused_command_is_named(self, qemu: FakeQemu) -> None:
        qemu.fails["system_reset"] = "no such thing"
        with pytest.raises(
            vm_power.PowerError, match="co1-mds1: QMP system_reset: no such"
        ):
            vm_power.off(_vm())
        assert qemu.closed == 1

    def test_every_link_goes(self, qemu: FakeQemu) -> None:
        nics = [NicSpec.parse(s) for s in ("tcp:net=tcp0", "softroce")]
        vm_power.off(_vm(nics=nics))
        assert qemu.links == {"net0": False, "net1": False, "net2": False}

    def test_a_cluster_fork_has_its_private_segment(
        self, qemu: FakeQemu
    ) -> None:
        vm_power.off(_vm(fork_ram="/f/ram", fork_network="/f/net"))
        assert qemu.links == {"net0": False, "forklan": False}


class TestOn:
    def test_boots_one_that_is_off(self, qemu: FakeQemu) -> None:
        vm_power.off(_vm())
        qemu.commands.clear()
        vm_power.on(_vm())
        assert qemu.commands == ["query-status", "set_link", "cont"]
        assert qemu.links == {"net0": True}

    def test_leaves_a_running_one_alone(self, qemu: FakeQemu) -> None:
        vm_power.on(_vm())
        assert qemu.commands == ["query-status"]

    def test_does_not_resume_a_paused_one(self, qemu: FakeQemu) -> None:
        """cont would wake the old server, not boot it: it may hold
        targets that its partner has mounted since."""
        qemu.state = "paused"
        with pytest.raises(vm_power.PowerError, match="state paused"):
            vm_power.on(_vm())
        assert "cont" not in qemu.commands


def test_no_qemu_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ltvm_pkg.qemu_run.is_running", lambda vm: False)
    for change in (vm_power.off, vm_power.on, vm_power.state):
        with pytest.raises(vm_power.PowerError, match="no QEMU running"):
            change(_vm())


def test_a_qemu_that_does_not_answer(
    qemu: FakeQemu, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*a: Any, **k: Any) -> None:
        raise TimeoutError("timed out")

    monkeypatch.setattr(vm_power, "Qmp", refuse)
    with pytest.raises(vm_power.PowerError, match="does not answer"):
        vm_power.off(_vm())


@pytest.mark.parametrize(
    ("raw", "shown"),
    [("running", "on"), ("prelaunch", "off"), ("io-error", "io-error")],
)
def test_state(qemu: FakeQemu, raw: str, shown: str) -> None:
    qemu.state = raw
    assert vm_power.state(_vm()) == shown


class TestRemote:
    def test_runs_on_the_vm_s_host(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = []

        def run(
            host: str, args: list[str], *, timeout: float
        ) -> subprocess.CompletedProcess[str]:
            calls.append((host, args))
            return subprocess.CompletedProcess(args, 1, "", "error: held\n")

        monkeypatch.setattr(remote_host, "host_of", lambda vm: "hostb")
        monkeypatch.setattr(remote_host, "run_host_ltvm", run)
        with pytest.raises(
            vm_power.PowerError, match="co1-mds1 on hostb: error: held"
        ):
            vm_power.switch(_vm(), "off")
        assert calls == [("hostb", ["vm", "power", "co1-mds1", "off"])]


class TestCommand:
    def _run(self, action: str, *, use_json: bool = False) -> int:
        args = argparse.Namespace(name="co1-mds1", action=action)
        return run_handler(vm_power.cmd_power, args, use_json)

    def test_off_status_on(
        self,
        qemu: FakeQemu,
        vm_dir: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _vm().save()
        for action in ("status", "off", "status", "on"):
            assert self._run(action) == 0
        assert capsys.readouterr().out.splitlines() == [
            "co1-mds1: on",
            "co1-mds1: off",
            "co1-mds1: off",
            "co1-mds1: on",
        ]

    def test_errors_in_json(
        self,
        qemu: FakeQemu,
        vm_dir: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _vm().save()
        qemu.state = "paused"
        assert self._run("on", use_json=True) == 1
        assert "state paused" in json.loads(capsys.readouterr().out)["error"]

    def test_another_sessions_vm_is_refused(
        self,
        qemu: FakeQemu,
        vm_dir: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _vm().save()
        vm_claim.claim("co1-mds1", owner="claude:other")
        assert self._run("off") == 1
        assert "refusing to power off it" in capsys.readouterr().err
        assert qemu.commands == []
        assert self._run("status") == 0
