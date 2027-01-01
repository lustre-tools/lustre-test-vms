"""Every command that boots an existing VM does it as `ltvm start` does.

start, create of a VM that is there, a snapshot or restore of the root
disk, and reimage share one way to ask for claims and privileges, take
the deploy lock, keep the VM's room on the host and finish the boot.
Each of these had its own once, and lacked some of it.  The commands run
here through main(), as a user or another ltvm runs them.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    admission,
    launch_hold,
    mem_snapshot,
    qemu_run,
    rootless,
    vm_claim,
    vm_commands,
    vm_power,
    vm_state,
)
from ltvm_pkg.cli.util import split_json_error
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.ltvm_script import load_ltvm

PKG = Path(vm_commands.__file__).parent

# The commands that boot VM x1, and what they do to a stopped one.
DISK = {
    "snapshot": ["vm", "snapshot", "x1", "t2"],
    "delete": ["vm", "snapshot", "x1", "--delete", "t1"],
    "restore": ["vm", "restore", "x1", "t1"],
}
REIMAGE = {"reimage": ["vm", "reimage", "x1", "--target", "rocky9"]}
START = {"start": ["start", "x1"], "create": ["create", "x1"]}
ALL = {**START, **DISK, **REIMAGE}


class Guest:
    """VM x1: its QEMU, and what is done to it."""

    def __init__(self) -> None:
        self.state = ""  # QEMU's run state, "" without one
        self.did: list[str] = []
        self.kept: list[bool] = []
        self.disk_fails = False
        self.start_fails = False
        self.unreadable = False  # its root disk, for `qemu-img info`
        # Called while its root disk is changed.
        self.meanwhile: Any = None

    def launch(self, vm: VMInfo, **kw: Any) -> None:
        self.kept.append(kw.get("kept", False))
        if self.start_fails:
            qemu_run.die("the host has no room")
        self.did.append("launch")
        self.state = "running"

    def kill(self, vm: VMInfo) -> None:
        self.did.append("kill")
        self.state = ""

    def power_on(self, vm: VMInfo) -> None:
        self.did.append("power on")
        self.state = "running"

    def info(self, argv: list[str], *_a: Any) -> Any:
        if self.unreadable:
            return subprocess.CompletedProcess(argv, 1, "", "I/O error")
        tags = {"snapshots": [{"name": "t1"}, {"name": "my tag"}]}
        return subprocess.CompletedProcess(argv, 0, json.dumps(tags), "")

    def qemu_img(self, argv: list[str], **_kw: Any) -> Any:
        self.change("qemu-img")
        fails = self.disk_fails
        return subprocess.CompletedProcess(argv, int(fails), "", "disk busy")

    def make(self, argv: list[str]) -> None:
        if argv[0] == "mv":
            self.change("new disk")
            os.replace(*argv[-2:])
        if argv[0] == "rm":
            os.unlink(argv[-1])

    def change(self, what: str) -> None:
        self.did.append(what)
        if self.meanwhile:
            self.meanwhile()


@pytest.fixture
def guest(monkeypatch: pytest.MonkeyPatch) -> Guest:
    g = Guest()
    for name in ("SOCKETS", "OVERLAYS"):
        monkeypatch.setattr(vm_commands, name, getattr(vm_state, name))
    for module in (vm_commands, qemu_run):
        monkeypatch.setattr(module, "is_running", lambda vm: bool(g.state))
    monkeypatch.setattr(vm_power, "is_off", lambda vm: g.state == vm_power.OFF)
    monkeypatch.setattr(vm_power, "on", g.power_on)
    for name, fake in (
        ("launch_qemu", g.launch),
        ("kill_qemu", g.kill),
        ("run", g.qemu_img),
        ("_checked", g.make),
        ("_finish_boot", lambda vm, **kw: g.did.append("finish")),
        ("_sync_guests", lambda vms: g.did.append("sync")),
        ("_require_signalable", lambda *a: None),
        ("_user_can_write", lambda path: True),
        ("_create_overlay", lambda vm, image, path, make: path.touch()),
        ("_check_root_size_fits", lambda *a: None),
        ("wait_for_ssh", lambda *a, **kw: None),
        ("check_layout", lambda *a: None),
        ("register_ssh_name", lambda *a: None),
        (
            "_resolve_os_and_kernel",
            lambda args, nics: (None, "/i", "/k", "6.1", "rocky9", "base"),
        ),
    ):
        monkeypatch.setattr(vm_commands, name, fake)
    monkeypatch.setattr(mem_snapshot, "_qemu_img", g.info)
    monkeypatch.setattr(vm_commands.power_api, "refresh", lambda names: None)
    monkeypatch.setattr(rootless, "ready", lambda: True)
    VMInfo(name="x1", ip="192.0.2.1", os_id="rocky8", created=1).save()
    return g


def _ltvm(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", ["ltvm", *argv])
    rc = load_ltvm().main()
    assert isinstance(rc, int)
    return rc


@pytest.fixture
def three(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """VMs v1 to v3 of cluster co1, none running: what was launched, and
    what to raise for a VM's launch or boot."""
    monkeypatch.setattr(rootless, "ready", lambda: True)
    monkeypatch.setattr(vm_commands.power_api, "refresh", lambda names: None)
    monkeypatch.setattr(
        vm_commands, "room_for", lambda *a, **kw: contextlib.nullcontext()
    )
    for n in ("v1", "v2", "v3"):
        VMInfo(name=n, ip=f"192.0.2.{n[1]}", created=1).save()
    nodes = [{"name": n, "roles": ["client"]} for n in ("v1", "v2", "v3")]
    ClusterInfo("co1", nodes).save()
    got: dict[str, Any] = {"launched": [], "launch": {}, "boot": {}}

    def launch(vm: VMInfo, **_kw: Any) -> None:
        if vm.name in got["launch"]:
            qemu_run.die(got["launch"][vm.name])
        got["launched"].append(vm.name)

    def finish(vm: VMInfo, **_kw: Any) -> None:
        if vm.name in got["boot"]:
            got["boot"][vm.name]()

    monkeypatch.setattr(vm_commands, "launch_qemu", launch)
    monkeypatch.setattr(vm_commands, "_finish_boot", finish)
    return got


SEVERAL = [["start", "v1", "v2", "v3"], ["cluster", "start", "co1"]]


@pytest.mark.parametrize("argv", SEVERAL)
def test_several_boot_at_the_same_time(
    argv: list[str],
    three: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each was waited for before the next one was launched."""
    meet = threading.Barrier(3, timeout=10)
    three["boot"] = dict.fromkeys(("v1", "v2", "v3"), meet.wait)
    assert _ltvm(monkeypatch, argv) == 0
    out = capsys.readouterr().out.splitlines()
    assert sorted(out) == ["started v1", "started v2", "started v3"]


@pytest.mark.parametrize("argv", SEVERAL)
def test_one_error_has_every_vm_that_did_not_start(
    argv: list[str],
    three: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    both = threading.Barrier(2, timeout=10)

    def dies(name: str) -> None:  # as die() does, at the same moment
        print(f"error: no ssh on {name}", file=sys.stderr)
        both.wait()
        sys.exit(4)

    three["boot"] = {n: partial(dies, n) for n in ("v1", "v3")}
    assert _ltvm(monkeypatch, [*argv, "--json"]) == 4
    out, err = capsys.readouterr()
    assert out.splitlines() == ["started v2"]
    assert sorted(json.loads(err)["error"].splitlines()) == [
        "no ssh on v1",
        "no ssh on v3",
    ]


def test_a_failed_launch_ends_the_launches_not_the_boots(
    three: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    three["launch"] = {"v2": "no room for v2"}
    three["boot"] = {"v1": lambda: time.sleep(0.05)}
    assert _ltvm(monkeypatch, SEVERAL[0]) == 1
    assert three["launched"] == ["v1"]
    assert capsys.readouterr() == ("started v1\n", "error: no room for v2\n")


def test_an_interrupt_does_not_wait_for_the_boots(
    three: dict[str, Any],
) -> None:
    done = threading.Event()

    def boot() -> None:
        main = threading.main_thread().ident
        assert main is not None
        time.sleep(0.2)  # until it waits
        signal.pthread_kill(main, signal.SIGINT)
        done.wait(20)

    three["boot"] = {"v1": boot}
    began = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        vm_commands.cmd_start(argparse.Namespace(names=["v1"]))
    took = time.monotonic() - began
    done.set()
    assert took < 10


@pytest.mark.parametrize("state", ["", "running", vm_power.OFF])
@pytest.mark.parametrize("command", ALL)
def test_what_each_does(
    command: str, state: str, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    guest.state = state
    rc = _ltvm(monkeypatch, ALL[command])
    change = "new disk" if command in REIMAGE else "qemu-img"
    boot = ["launch", "finish"]
    want = {
        "": boot if command in START else [change],
        "running": [] if command in START else ["sync", "kill", change, *boot],
        vm_power.OFF: ["power on", "finish"] if command in START else [],
    }[state]
    if command in REIMAGE:  # it ends with a VM that runs
        want = (["sync", "kill"] if state else []) + [change, *boot]
    assert guest.did == want
    assert rc == int(command in DISK and state == vm_power.OFF)


@pytest.mark.parametrize("command", DISK)
def test_a_powered_off_vm_is_refused_with_what_to_do(
    command: str,
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """It was stopped, and the start after that powered it on."""
    guest.state = vm_power.OFF
    assert _ltvm(monkeypatch, DISK[command]) == 1
    assert "`ltvm vm power x1 on` boots it" in capsys.readouterr().err


@pytest.mark.parametrize("command", ALL)
def test_refused_while_another_has_it_in_hand(
    command: str,
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    guest.state = "" if command in START else "running"
    with vm_claim.deploy_lock("x1"):
        assert _ltvm(monkeypatch, ALL[command]) == 1
    assert "a deploy of it is running" in capsys.readouterr().err
    assert guest.did == []


@pytest.mark.parametrize("command", ALL)
def test_whoever_has_it_in_hand_or_claimed_may(
    command: str, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queue's or an import's own commands on its VMs: as children they
    have its owner id, and in its own process they pass its lock."""
    guest.state = "" if command in START else "running"
    vm_claim.claim("x1", owner="queue:1")
    monkeypatch.setenv("LTVM_OWNER_ID", "queue:1")
    with vm_claim.deploy_locks(["x1"]):
        assert _ltvm(monkeypatch, ALL[command]) == 0
    assert "launch" in guest.did


@pytest.mark.parametrize("command", {**DISK, **REIMAGE})
def test_it_has_the_vm_in_hand_and_keeps_its_room(
    command: str, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deploy could write into the disk meanwhile, and another start
    could take the room, which left the VM down on a full host."""
    guest.state = "running"
    busy: list[str] = []

    def meanwhile() -> None:
        assert launch_hold.held("x1")
        with pytest.raises(vm_claim.DeployInProgress) as e:
            vm_claim.require_no_deploy(["x1"])
        busy.append(str(e.value))

    guest.meanwhile = meanwhile
    assert _ltvm(monkeypatch, ALL[command]) == 0
    assert guest.kept == [True]
    word = {"delete": "snapshot"}.get(command, command)
    assert f"a {word} of it is running" in busy[0]
    vm_claim.require_no_deploy(["x1"])
    assert not launch_hold.held("x1")


@pytest.mark.parametrize("command", {**DISK, **REIMAGE})
def test_a_vm_destroyed_meanwhile_stays_gone(
    command: str,
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """destroy takes no lock."""
    record = VMInfo.load("x1").info_path
    guest.state = "running"
    kill = guest.kill

    def killed(vm: VMInfo) -> None:
        kill(vm)
        record.unlink()

    monkeypatch.setattr(vm_commands, "kill_qemu", killed)
    assert _ltvm(monkeypatch, ALL[command]) == 1
    assert "x1 was destroyed meanwhile" in capsys.readouterr().err
    assert guest.did == ["sync", "kill"]
    assert not record.exists()


def test_a_stopped_vm_destroyed_meanwhile_stays_gone(
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A reimage that waited for room wrote the record anew."""
    record = VMInfo.load("x1").info_path

    def destroyed(vms: list[VMInfo], wait: int, **_kw: Any) -> Any:
        record.unlink()
        return contextlib.nullcontext()

    monkeypatch.setattr(vm_commands, "room_for", destroyed)
    assert _ltvm(monkeypatch, REIMAGE["reimage"]) == 1
    assert "x1 was destroyed meanwhile" in capsys.readouterr().err
    assert guest.did == [] and not record.exists()


@pytest.mark.parametrize("command", DISK)
def test_a_new_vm_of_the_name_is_not_started(
    command: str, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = VMInfo(name="x1", ip="192.0.2.1", created=2)
    guest.state, guest.meanwhile = "running", new.save
    assert _ltvm(monkeypatch, DISK[command]) == 1
    assert "launch" not in guest.did


@pytest.mark.parametrize("command", DISK)
def test_it_runs_again_when_the_change_fails(
    command: str,
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    guest.state, guest.disk_fails = "running", True
    assert _ltvm(monkeypatch, [*DISK[command], "--json"]) == 1
    assert guest.did[-2:] == ["launch", "finish"]
    error = split_json_error(capsys.readouterr().err)[1]
    assert error.endswith("failed: disk busy")


@pytest.mark.parametrize("flags", [[], ["--json"]])
@pytest.mark.parametrize("command", DISK)
def test_both_errors_are_seen_when_the_start_fails_too(
    command: str,
    flags: list[str],
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One of them was lost, or was no JSON."""
    guest.state, guest.disk_fails, guest.start_fails = "running", True, True
    assert _ltvm(monkeypatch, [*DISK[command], *flags]) == 1
    err = capsys.readouterr().err
    said = json.loads(err)["error"] if flags else err.removeprefix("error: ")
    verb = {"delete": "snapshot"}.get(command, command)
    assert said.strip() == (
        f"{verb} failed: disk busy; its root disk is unchanged, and x1 did "
        "not start again: the host has no room"
    )


@pytest.mark.parametrize(
    "command,done",
    [
        ("snapshot", "snapshot 't2' created for x1"),
        ("delete", "snapshot 't1' deleted from x1"),
        ("restore", "restored x1 to 't1'"),
        ("reimage", "x1: rocky8  -> rocky9 6.1"),
    ],
)
def test_a_failed_start_does_not_hide_that_the_disk_changed(
    command: str,
    done: str,
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    guest.state, guest.start_fails = "running", True
    assert _ltvm(monkeypatch, ALL[command]) == 1
    assert capsys.readouterr().err == (
        f"error: {done}, but x1 did not start again: the host has no room\n"
    )


def test_it_runs_again_when_its_stop_was_not_recorded(
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """kill_qemu writes the record after QEMU has ended."""

    def kill(vm: VMInfo) -> None:
        guest.kill(vm)
        raise RuntimeError("no space left")

    guest.state = "running"
    monkeypatch.setattr(vm_commands, "kill_qemu", kill)
    assert _ltvm(monkeypatch, DISK["snapshot"]) == 1
    assert guest.did == ["sync", "kill", "launch", "finish"]
    assert capsys.readouterr().err == "error: no space left\n"


@pytest.mark.parametrize(
    "error,rc", [(OSError("disk full"), 1), (KeyboardInterrupt(), 130)]
)
def test_a_reimage_without_its_record_stays_stopped(
    error: BaseException,
    rc: int,
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The record would boot the new disk with the old kernel."""

    def fail(self: VMInfo) -> None:
        raise error

    guest.state = "running"
    monkeypatch.setattr(VMInfo, "save", fail)
    got = None
    with contextlib.suppress(type(error)):  # it would end the test run
        got = _ltvm(monkeypatch, REIMAGE["reimage"])
    assert got == rc and guest.did == ["sync", "kill", "new disk"]
    err = capsys.readouterr().err
    assert "x1 has a new root disk, but its record was not written" in err
    assert "run the same `ltvm vm reimage` again" in err


@pytest.mark.parametrize("state", ["", "running", vm_power.OFF])
def test_a_reimage_that_fails_boots_only_a_vm_that_was_on(
    state: str, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failover partner may have the disks of one that is off."""

    def fail() -> None:
        raise RuntimeError("mv failed")

    guest.state, guest.meanwhile = state, fail
    assert _ltvm(monkeypatch, REIMAGE["reimage"]) == 1
    assert ("launch" in guest.did) == (state == "running")
    assert VMInfo.load("x1").os_id == "rocky8"
    assert not list(vm_state.OVERLAYS.glob(".*.new"))


@pytest.mark.parametrize("tag", ["t9", "t1 yesterday", "my", " "])
@pytest.mark.parametrize("command", ["delete", "restore"])
def test_nothing_stops_for_a_tag_there_is_not(
    command: str,
    tag: str,
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    guest.state = "running"
    argv = [w if w != "t1" else tag for w in DISK[command]]
    assert _ltvm(monkeypatch, argv) == 1
    assert guest.did == []
    assert f"snapshot '{tag}' not found" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["delete", "restore"])
def test_a_disk_that_cannot_be_read_is_not_a_missing_tag(
    command: str,
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    guest.state, guest.unreadable = "running", True
    assert _ltvm(monkeypatch, DISK[command]) == 1
    assert guest.did == []
    err = capsys.readouterr().err
    assert err == "error: cannot list the snapshots of x1: I/O error\n"


@pytest.mark.parametrize("command", ["delete", "restore"])
def test_a_tag_with_a_space_is_found(
    command: str, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv = [w if w != "t1" else "my tag" for w in DISK[command]]
    assert _ltvm(monkeypatch, argv) == 0


@pytest.mark.parametrize("state", ["", vm_power.OFF])
@pytest.mark.parametrize("command", START)
def test_a_claimed_vm_is_not_started(
    command: str,
    state: str,
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """create started a VM that another session had claimed."""
    guest.state = state
    vm_claim.claim("x1", owner="claude:other")
    assert _ltvm(monkeypatch, START[command]) == 1
    assert "refusing to start it" in capsys.readouterr().err
    assert guest.did == []


def test_create_of_a_running_vm_succeeds_whoever_claimed_it(
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    guest.state = "running"
    vm_claim.claim("x1", owner="claude:other")
    with vm_claim.deploy_lock("x1"):
        assert _ltvm(monkeypatch, ["create", "x1", "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert (got["action"], got["status"]) == ("none", "already running")


def test_create_waits_for_a_vm_that_another_start_booted(
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """It said that it had started the VM, whose guest was not up yet."""
    # capfd's own sys.stdout does not go through fd 1.
    monkeypatch.setattr(sys, "stdout", open(1, "w", closefd=False))
    in_hand = vm_commands._in_hand

    def booted(names: list[str], doing: str) -> Any:
        guest.state = "running"
        return in_hand(names, doing)

    waited: list[str] = []
    monkeypatch.setattr(vm_commands, "_in_hand", booted)
    monkeypatch.setattr(
        vm_commands, "wait_for_ssh", lambda ip, _s: waited.append(ip)
    )
    assert _ltvm(monkeypatch, ["create", "x1", "--json"]) == 0
    sys.stdout.flush()
    got = json.loads(capfd.readouterr().out)
    assert (got["action"], got["status"]) == ("none", "already running")
    assert guest.did == [] and waited == ["192.0.2.1"]


def test_start_leaves_a_vm_it_did_not_lock(
    guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """x1 ran when `ltvm start x2 x1` looked, and was powered off while
    x2 booted: that start powered it on again."""
    guest.state = "running"
    in_hand = vm_commands._in_hand

    def powered_off(names: list[str], doing: str) -> Any:
        assert names == []
        guest.state = vm_power.OFF
        return in_hand(names, doing)

    monkeypatch.setattr(vm_commands, "_in_hand", powered_off)
    assert _ltvm(monkeypatch, START["start"]) == 0
    assert guest.did == []


@pytest.mark.parametrize("command", ["start", *DISK])
def test_a_vm_replaced_before_the_lock_is_left_alone(
    command: str,
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Destroyed and created anew, by another session, since the checks."""
    in_hand = vm_commands._in_hand

    def replaced(names: list[str], doing: str) -> Any:
        VMInfo(name="x1", ip="192.0.2.2", created=2).save()
        return in_hand(names, doing)

    monkeypatch.setattr(vm_commands, "_in_hand", replaced)
    assert _ltvm(monkeypatch, ALL[command]) == 1
    assert "x1 was destroyed meanwhile" in capsys.readouterr().err
    assert guest.did == []


@pytest.mark.parametrize("command", ["start", *DISK])
def test_a_vm_claimed_before_the_lock_is_left_alone(
    command: str,
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    in_hand = vm_commands._in_hand

    def claimed(names: list[str], doing: str) -> Any:
        vm_claim.claim("x1", owner="claude:other")
        return in_hand(names, doing)

    monkeypatch.setattr(vm_commands, "_in_hand", claimed)
    assert _ltvm(monkeypatch, ALL[command]) == 1
    assert "is claimed by owner claude:other" in capsys.readouterr().err
    assert guest.did == []


def test_it_starts_the_vm_as_the_lock_left_it(
    guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read before the lock, the record missed a `vm set` that held it."""
    in_hand = vm_commands._in_hand

    def set_before(names: list[str], doing: str) -> Any:
        vm = VMInfo.load("x1")
        vm.mem = 8192
        vm.save()
        return in_hand(names, doing)

    mems: list[int] = []
    monkeypatch.setattr(vm_commands, "_in_hand", set_before)
    monkeypatch.setattr(
        vm_commands, "launch_qemu", lambda vm, **kw: mems.append(vm.mem)
    )
    assert _ltvm(monkeypatch, ["start", "x1"]) == 0
    assert mems == [8192]


@pytest.mark.parametrize("command", ALL)
def test_under_sudo_it_goes_on_as_the_vms_owner(
    command: str, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Root's QEMU writes where the VM's owner can plant links."""
    guest.state = "" if command in START else "running"
    dropped: list[list[Path]] = []
    monkeypatch.setattr("ltvm_pkg.cli.util.os.geteuid", lambda: 0)
    monkeypatch.setattr(
        rootless, "drop_to_owner", lambda paths: dropped.append(paths)
    )
    monkeypatch.setattr(
        rootless, "drop_to_sudo_user", lambda: pytest.fail("not the owner")
    )
    assert _ltvm(monkeypatch, ALL[command]) == 0
    assert dropped == [[vm_state.SOCKETS / "x1.info"]]


def test_reimage_gets_room_before_it_changes_a_stopped_vm(
    guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(vms: list[VMInfo], wait: int, **_kw: Any) -> Any:
        assert [vm.name for vm in vms] == ["x1"]
        qemu_run.die("no room")

    monkeypatch.setattr(vm_commands, "room_for", full)
    assert _ltvm(monkeypatch, REIMAGE["reimage"]) == 1
    assert guest.did == [] and VMInfo.load("x1").os_id == "rocky8"


def test_reimage_asks_for_room_for_what_the_vm_is(
    guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cluster's node counts for less than a VM alone."""
    kinds: list[str] = []
    monkeypatch.setattr(
        admission, "_memory_shortfall", lambda vm, kind: kinds.append(kind)
    )
    assert _ltvm(monkeypatch, REIMAGE["reimage"]) == 0
    ClusterInfo("co1", [{"name": "x1", "roles": ["client"]}]).save()
    guest.state = ""
    assert _ltvm(monkeypatch, REIMAGE["reimage"]) == 0
    assert kinds == ["single", "node"]


@pytest.mark.parametrize("command", DISK)
def test_a_fork_is_stopped_once_it_has_room_to_boot(
    command: str,
    guest: Guest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Booted again it shares none of its template's RAM, which the host
    had not been asked for."""
    vm = VMInfo.load("x1")
    vm.mem, vm.fork_mb, vm.fork_ram = 4096, 1024, "/template/ram"
    vm.save()
    guest.state = "running"
    asked: list[int] = []

    def shortfall(vm: VMInfo, kind: str) -> Any:
        asked.append(vm.fork_mb or vm.mem)
        return admission._Shortfall("the host is full", False)

    monkeypatch.setattr(admission, "_memory_shortfall", shortfall)
    assert _ltvm(monkeypatch, DISK[command]) == 1
    assert "the host is full" in capsys.readouterr().err
    assert guest.did == [] and asked == [4096]
    monkeypatch.setattr(admission, "_memory_shortfall", lambda vm, kind: None)
    assert _ltvm(monkeypatch, DISK[command]) == 0
    assert guest.kept == [True]


def test_one_place_starts_an_existing_vm() -> None:
    """A new launch_qemu() needs all that _start_vms and its callers do."""
    calls = [
        (path.name, line.strip())
        for path in sorted(PKG.rglob("*.py"))
        for line in path.read_text().splitlines()
        if re.search(r"(?<!def )\b(launch_qemu|launch_together)\(", line)
    ]
    assert sorted({name for name, _ in calls}) == [
        "mem_snapshot.py",  # loads the VM's RAM as well
        "vm_commands.py",
        "vm_fork.py",  # new VMs
        "vm_launch.py",  # launch_qemu() itself
    ]
    assert [line for name, line in calls if name == "vm_commands.py"] == [
        "launch_qemu(vm, wait_seconds=wait_seconds)",  # a new VM
        "launch_qemu(vm, wait_seconds=wait, kept=vm.name in kept)",
    ]
