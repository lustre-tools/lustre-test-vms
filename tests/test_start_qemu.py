"""What launch_qemu does to the host around QEMU itself: the refusals
before it touches anything, a NIC on a host interface, and what is left
after a launch that failed.

The simulated host is tests/golden_host.py's, so these run on Linux and
macOS alike.  The goldens pin the launches that work, argument by
argument; these cover what no ``ltvm create`` there reaches.
"""

from __future__ import annotations

import dataclasses
import errno
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    bridge_addresses,
    host_nics,
    launch_hold,
    qemu_run,
    vm_launch,
)
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.vm_state import VMInfo
from tests.golden_host import (
    LINUX,
    MACOS,
    PASSTHROUGH_BDF,
    USER,
    Host,
    HostKind,
    make_host,
)

CLASSIC = dataclasses.replace(LINUX, name="linux-classic", mode="classic")
SCOPE = dataclasses.replace(LINUX, name="linux-scope", guest_scope=True)
VHOST = dataclasses.replace(LINUX, name="linux-vhost", vhost_net=True)
L3 = dataclasses.replace(LINUX, name="linux-l3", l3=True)

NAME = "co1-vm"
TAP = f"tap-{NAME}"

MakeHost = Callable[[HostKind], Host]
# The interface, the NIC's MAC, and the port's tap and lock descriptors.
Port = tuple[str, str, int, int]
Launch = tuple[list[str], dict[str, Any]]


@pytest.fixture
def on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MakeHost:
    """Build the simulated machine a test runs on."""

    def build(kind: HostKind) -> Host:
        return make_host(kind, tmp_path / "host", monkeypatch)

    return build


def make_vm(host: Host, *nics: str, **fields: Any) -> VMInfo:
    """A stopped VM's record and files, as create leaves them."""
    image, kernel = host.artifacts("rocky9", "x86_64")
    vm = VMInfo(
        name=NAME,
        ip="192.168.100.77",
        tap=TAP,
        mac="AA:FC:00:01:02:03",
        image=str(image),
        kernel=str(kernel),
        nics=[NicSpec.parse(n) for n in nics],
        **fields,
    )
    vm.overlay_path.write_bytes(b"")
    vm.save()
    return vm


def ip_commands(events: list[str]) -> list[str]:
    return [e for e in events if e.startswith("$ sudo ip ")]


def argv_of(events: list[str]) -> list[str]:
    """The argv of the one QEMU in *events*."""
    assert events.count("QEMU") == 1
    rest = events[events.index("QEMU") + 1 :]
    return [e.removeprefix("  ") for e in rest if e.startswith("  ")]


def is_qemu(argv: list[str]) -> bool:
    return "-pidfile" in argv


def option(argv: list[str], flag: str, start: str) -> str:
    """The one value of *flag* in *argv* that begins with *start*."""
    [value] = [
        v
        for f, v in zip(argv, argv[1:], strict=False)
        if f == flag and v.startswith(start)
    ]
    return value


@pytest.fixture
def lan_port(monkeypatch: pytest.MonkeyPatch) -> list[Port]:
    """Give the host interfaces with macvtap ports; returns those taken."""
    taken: list[Port] = []

    def take_port(iface: str, mac: str) -> tuple[int, int]:
        tap, lock = (os.open(os.devnull, os.O_RDWR) for _ in range(2))
        taken.append((iface, mac, tap, lock))
        return tap, lock

    monkeypatch.setattr(host_nics, "problem", lambda nic: "")
    monkeypatch.setattr(host_nics, "is_bridge", lambda iface: False)
    monkeypatch.setattr(host_nics, "take_port", take_port)
    return taken


def record_launches(mp: pytest.MonkeyPatch) -> list[Launch]:
    """The argv and keywords of each QEMU the simulated host starts."""
    seen: list[Launch] = []
    run = subprocess.run

    def recording(cmd: Any, **kwargs: Any) -> Any:
        if is_qemu([str(c) for c in cmd]):
            seen.append((list(cmd), kwargs))
        return run(cmd, **kwargs)

    mp.setattr(subprocess, "run", recording)
    return seen


# ── refused before the host is touched ───────────────────


class TestRefusals:
    """Nothing removes a TAP made before a refusal, so these come first."""

    def _refused(
        self, host: Host, vm: VMInfo, capsys: pytest.CaptureFixture[str]
    ) -> str:
        with pytest.raises(SystemExit) as stop:
            vm_launch.launch_qemu(vm)
        assert stop.value.code == 1
        assert host.events == []
        assert not launch_hold.held(vm.name)
        return capsys.readouterr().err

    def test_an_address_another_vm_has(
        self,
        on: MakeHost,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        host = on(CLASSIC)
        vm = make_vm(host)

        def taken(_vm: VMInfo) -> None:
            raise bridge_addresses.AddressError("IP already used")

        monkeypatch.setattr(bridge_addresses, "verify_start", taken)
        assert self._refused(host, vm, capsys) == "error: IP already used\n"

    def test_a_lan_nic_on_macos(
        self, on: MakeHost, capsys: pytest.CaptureFixture[str]
    ) -> None:
        host = on(MACOS)
        vm = make_vm(host, "tcp", "tcp:lan=en0")
        assert self._refused(host, vm, capsys) == (
            f"error: {NAME}: --nic tcp:lan= works on Linux hosts only\n"
        )

    def test_a_lan_nic_on_a_classic_host(
        self,
        on: MakeHost,
        lan_port: list[Port],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        host = on(CLASSIC)
        vm = make_vm(host, "tcp:lan=eno1")
        assert self._refused(host, vm, capsys) == (
            f"error: {NAME}: a lan= NIC is for a VM run without root: "
            "a classic host\n"
        )
        assert lan_port == []

    def test_an_interface_with_no_free_port(
        self,
        on: MakeHost,
        lan_port: list[Port],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        host = on(LINUX)
        vm = make_vm(host, "tcp:lan=eno1")

        def none_free(_iface: str, _mac: str) -> tuple[int, int]:
            raise host_nics.NicUnavailable("all 8 ports are in use")

        monkeypatch.setattr(host_nics, "take_port", none_free)
        assert self._refused(host, vm, capsys) == (
            f"error: {NAME}: all 8 ports are in use\n"
        )

    @pytest.mark.parametrize("lan", ["", "eno1"])
    def test_a_nic_type_the_launch_does_not_know(
        self,
        on: MakeHost,
        lan_port: list[Port],
        capsys: pytest.CaptureFixture[str],
        lan: str,
    ) -> None:
        """A type added to NicSpec but not here is an error, not a VM
        with a NIC missing."""
        host = on(LINUX)
        vm = make_vm(host)
        vm.nics = [NicSpec(type="warpnet", lan=lan)]
        err = self._refused(host, vm, capsys)
        assert err.startswith("error: internal error: ")
        assert f"unknown NIC type {str(vm.nics[0])!r} on VM {NAME!r}" in err


# ── NICs on the host's own devices ───────────────────────


class TestLanNic:
    def test_a_port_reaches_qemu_as_an_open_descriptor(
        self,
        on: MakeHost,
        lan_port: list[Port],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        host = on(LINUX)
        started = record_launches(monkeypatch)
        vm = make_vm(host, "tcp", "tcp:lan=eno1", "tcp:lan=eno2,speed=25000")
        macs = [mac for _i, _n, _t, mac in vm.extra_nics()]
        vm_launch.launch_qemu(vm)

        assert [(iface, mac) for iface, mac, _t, _l in lan_port] == [
            ("eno1", macs[1]),
            ("eno2", macs[2]),
        ]
        [(argv, kwargs)] = started
        # QEMU inherits the ports' locks too, and holds them until it exits.
        fds = [fd for _i, _m, tap, lock in lan_port for fd in (tap, lock)]
        assert list(kwargs["pass_fds"]) == fds
        assert option(argv, "-netdev", "tap,id=net2") == (
            f"tap,id=net2,fd={lan_port[0][2]}"
        )
        assert option(argv, "-netdev", "tap,id=net3") == (
            f"tap,id=net3,fd={lan_port[1][2]}"
        )
        assert option(argv, "-device", "virtio-net-pci,netdev=net3") == (
            f"virtio-net-pci,netdev=net3,mac={macs[2]},speed=25000,duplex=full"
        )
        assert ip_commands(host.events) == []

    def test_a_port_uses_vhost_net_like_any_other_nic(
        self, on: MakeHost, lan_port: list[Port]
    ) -> None:
        host = on(VHOST)
        vm = make_vm(host, "tcp:lan=eno1")
        vm_launch.launch_qemu(vm)
        assert option(argv_of(host.events), "-netdev", "tap,id=net1") == (
            f"tap,id=net1,fd={lan_port[0][2]},vhost=on"
        )

    def test_a_bridge_is_joined_through_the_helper(
        self,
        on: MakeHost,
        lan_port: list[Port],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        host = on(LINUX)
        monkeypatch.setattr(host_nics, "is_bridge", lambda i: i == "br0")
        vm_launch.launch_qemu(make_vm(host, "tcp:lan=br0"))
        assert lan_port == []
        assert option(argv_of(host.events), "-netdev", "bridge,id=net1") == (
            "bridge,id=net1,br=br0,helper=/usr/lib/qemu/qemu-bridge-helper"
        )


def test_a_passthrough_nic_given_to_users_needs_no_root(
    on: MakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vfio locks all guest memory, so the limit goes up before QEMU."""
    host = on(LINUX)
    monkeypatch.setattr(host_nics, "needs_root", lambda nic: False)
    monkeypatch.setattr(
        host_nics, "lift_memlock", lambda: host.note("memlock lifted")
    )
    vm_launch.launch_qemu(make_vm(host, f"passthrough:{PASSTHROUGH_BDF}"))
    assert host.events[:2] == ["memlock lifted", "QEMU"]
    argv = argv_of(host.events)
    assert "sudo" not in argv
    assert "-mem-prealloc" in argv
    assert option(argv, "-device", "vfio-pci") == (
        f"vfio-pci,host={PASSTHROUGH_BDF},bus=rp1"
    )


# ── a launch that fails ──────────────────────────────────


def _qemu_exits_1(host: Host, vm: VMInfo, mp: pytest.MonkeyPatch) -> None:
    host.responders.append(
        lambda argv: (
            subprocess.CompletedProcess(argv, 1) if is_qemu(argv) else None
        )
    )


def _no_pidfile(host: Host, vm: VMInfo, mp: pytest.MonkeyPatch) -> None:
    host.responders.append(
        lambda argv: (
            subprocess.CompletedProcess(argv, 0) if is_qemu(argv) else None
        )
    )


def _bad_pidfile(host: Host, vm: VMInfo, mp: pytest.MonkeyPatch) -> None:
    def respond(argv: list[str]) -> Any:
        if not is_qemu(argv):
            return None
        vm.pid_path.write_text("\n")
        return subprocess.CompletedProcess(argv, 0)

    host.responders.append(respond)


def _interrupted(host: Host, vm: VMInfo, mp: pytest.MonkeyPatch) -> None:
    def respond(argv: list[str]) -> Any:
        if is_qemu(argv):
            raise KeyboardInterrupt
        return None

    host.responders.append(respond)


def _no_log(host: Host, vm: VMInfo, mp: pytest.MonkeyPatch) -> None:
    def refuse(_vm: VMInfo) -> None:
        raise PermissionError(errno.EACCES, "sudo refused", str(vm.log_path))

    mp.setattr(qemu_run, "_prepare_log", refuse)


FAILURES = [
    pytest.param(_qemu_exits_1, SystemExit, r"QEMU failed to start", id="rc"),
    pytest.param(
        _no_pidfile, SystemExit, r"pidfile not written within 2s", id="timeout"
    ),
    pytest.param(_bad_pidfile, ValueError, "", id="bad-pidfile"),
    pytest.param(_interrupted, KeyboardInterrupt, "", id="ctrl-c"),
    pytest.param(_no_log, PermissionError, "", id="no-log"),
]
Fail = Callable[[Host, VMInfo, pytest.MonkeyPatch], None]


class TestFailedLaunch:
    def _fail(
        self,
        host: Host,
        vm: VMInfo,
        fail: Fail,
        error: type[BaseException],
        message: str,
        mp: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fail(host, vm, mp)
        with pytest.raises(error):
            vm_launch.launch_qemu(vm)
        assert re.search(message, capsys.readouterr().err)
        # Not recorded as started, not watched, free to start again.
        assert VMInfo.load(vm.name).pid == 0
        assert VMInfo.load(vm.name).last_boot == 0
        assert not [e for e in host.events if e.startswith("watcher ")]
        assert not launch_hold.held(vm.name)

    @pytest.mark.parametrize(("fail", "error", "message"), FAILURES)
    def test_the_taps_ltvm_made_are_removed(
        self,
        on: MakeHost,
        fail: Fail,
        error: type[BaseException],
        message: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        host = on(CLASSIC)
        vm = make_vm(host, "tcp", "softroce")
        self._fail(host, vm, fail, error, message, monkeypatch, capsys)
        removals = [
            f"$ sudo ip link del {tap}" for tap in (TAP, f"{TAP}-1", f"{TAP}-2")
        ]
        done = ip_commands(host.events)
        # The stale ones of an earlier start, then those of this one.
        assert done[:3] == removals
        assert done[-4] == f"$ sudo ip link set {TAP}-2 up"
        assert host.events[-3:] == removals

    @pytest.mark.parametrize("kind", [LINUX, MACOS], ids=lambda k: k.name)
    @pytest.mark.parametrize(("fail", "error", "message"), FAILURES)
    def test_a_host_without_taps_has_none_to_remove(
        self,
        on: MakeHost,
        kind: HostKind,
        fail: Fail,
        error: type[BaseException],
        message: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        host = on(kind)
        vm = make_vm(host, "tcp", "softroce")
        self._fail(host, vm, fail, error, message, monkeypatch, capsys)
        assert ip_commands(host.events) == []

    @pytest.mark.parametrize(("fail", "error", "message"), FAILURES)
    def test_a_fork_has_none_either(
        self,
        on: MakeHost,
        fail: Fail,
        error: type[BaseException],
        message: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Its network is QEMU's own, whatever the host."""
        host = on(CLASSIC)
        vm = make_vm(host, fork_ram=str(host.root / "template.ram"))
        self._fail(host, vm, fail, error, message, monkeypatch, capsys)
        assert ip_commands(host.events) == []

    def test_the_pidfile_is_waited_for_two_seconds(
        self,
        on: MakeHost,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        host = on(LINUX)
        vm = make_vm(host)
        _no_pidfile(host, vm, monkeypatch)
        slept: list[float] = []
        monkeypatch.setattr(qemu_run.time, "sleep", slept.append)
        with pytest.raises(SystemExit):
            vm_launch.launch_qemu(vm)
        assert slept == [0.1] * 20


# ── the log, the pidfile and the sockets ─────────────────


def test_a_log_only_root_can_make_is_handed_over_before_qemu(
    on: MakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A classic host's sockets directory is root's: QEMU's output goes to
    a log made through sudo, opened here and inherited."""
    host = on(CLASSIC)
    vm = make_vm(host)
    log = host.scrub(str(vm.log_path))
    real_open = os.open

    def root_only(path: Any, flags: int, *a: Any, **k: Any) -> int:
        # ltvm opens it O_NOFOLLOW; the simulated root's touch does not.
        if Path(path) == vm.log_path and flags & os.O_NOFOLLOW:
            raise PermissionError(errno.EACCES, "denied", str(path))
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", root_only)

    def qemu(argv: list[str]) -> Any:
        if is_qemu(argv):
            assert vm.log_path.exists()
        return None

    host.responders.append(qemu)
    vm_launch.launch_qemu(vm)
    events = host.take()
    start = events.index("QEMU")
    assert events[start - 3 : start] == [
        f"$ sudo touch {log}",
        f"$ sudo chown {USER}:{USER} {log}",
        f"$ sudo chmod 644 {log}",
    ]


@pytest.mark.parametrize("refused", [False, True])
def test_the_sockets_are_handed_over_and_kept_private(
    on: MakeHost, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    """The user owns them before their mode is set; a chmod that fails
    does not stop a guest that is already running."""
    host = on(CLASSIC)
    vm = make_vm(host)
    pid, qmp = vm.pid_path, vm.socket_path
    watch = qmp.with_name(f"{NAME}.watch.qmp")
    real_chmod = os.chmod

    def chmod(path: Any, mode: int, **kwargs: Any) -> None:
        if Path(path) in (qmp, watch):
            host.note(f"chmod {mode:o} {path}")
            if refused:
                raise PermissionError(errno.EPERM, "denied", str(path))
        real_chmod(path, mode, **kwargs)

    monkeypatch.setattr(os, "chmod", chmod)
    vm_launch.launch_qemu(vm)
    owner = f"{USER}:{USER}"
    after = [
        e for e in host.events[host.events.index("QEMU") :] if e[0] not in " Q"
    ]
    assert after == [
        f"$ sudo chown {owner} {pid}",
        f"$ sudo chown {owner} {qmp} {watch}",
        f"chmod 600 {qmp}",
        *([] if refused else [f"chmod 600 {watch}"]),
        f"watcher {NAME} 0",
    ]
    assert VMInfo.load(NAME).pid == host.next_pid - 1


# ── where QEMU runs ──────────────────────────────────────


def test_a_refused_scope_is_retried_with_the_same_environment(
    on: MakeHost,
    lan_port: list[Port],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second QEMU gets the same descriptors and variables, and a
    guest with no scope has a watcher with none."""
    host = on(SCOPE)
    started = record_launches(monkeypatch)
    vm = make_vm(host, "tcp:lan=eno1", cluster_fork=True)

    def refuse(argv: list[str]) -> Any:
        if is_qemu(argv) and argv[0] == "systemd-run":
            with open(vm.log_path, "a") as log:
                log.write("Failed to connect to bus: No medium found\n")
            return subprocess.CompletedProcess(argv, 1)
        return None

    host.responders.append(refuse)
    vm_launch.launch_qemu(vm)
    [(scoped, first), (plain, second)] = started
    assert scoped[:3] == ["systemd-run", "--user", "--scope"]
    assert scoped[scoped.index("--") + 1 :] == plain
    for key in ("env", "pass_fds"):
        assert first[key] and first[key] == second[key]
    assert host.events[-1] == f"watcher {NAME} 0"


def test_an_l3_group_nothing_binds_qemu_to_is_given_back(
    on: MakeHost,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Without taskset the VM runs anywhere, so its record must not hold
    the CPUs chosen for it: later starts would count them as taken."""
    host = on(L3)
    vm = make_vm(host)
    monkeypatch.setattr(qemu_run.shutil, "which", lambda *a, **k: None)
    chosen = []

    def qemu(argv: list[str]) -> Any:
        if is_qemu(argv):
            chosen.append(VMInfo.load(NAME).l3_cpus)
        return None

    host.responders.append(qemu)
    vm_launch.launch_qemu(vm)
    assert chosen == ["0-1,8-9"]
    assert VMInfo.load(NAME).l3_cpus == ""
    assert "taskset" not in argv_of(host.events)
    assert "bound to" not in capsys.readouterr().out


# ── a fork's RAM ─────────────────────────────────────────


def test_a_shared_ram_fork_that_boots_gets_ram_of_its_own(
    on: MakeHost,
) -> None:
    """A cold start writes its RAM, so it never maps the template's file;
    shmrdmad still has to see it."""
    host = on(LINUX)
    ram = str(host.root / "template.ram")
    vm = make_vm(host, fork_ram=ram, fork_mb=512, mem=2048, shmrdma="auto")
    vm_launch.launch_qemu(vm)
    argv = argv_of(host.events)
    assert option(argv, "-object", "memory-backend-memfd") == (
        "memory-backend-memfd,id=pc.ram,size=2048M,share=on"
    )
    assert not [a for a in argv if ram in a]
    assert "env QEMU_TEMPLATE_ANON_RECLAIM=0" in host.events
