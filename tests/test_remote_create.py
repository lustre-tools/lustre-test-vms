"""`ltvm create --host`, creates that are interrupted, and clusters that
are whole on one other host."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from typing import Any

import pytest

from ltvm_pkg import interrupts, remote_host, vm_cluster
from ltvm_pkg.vm_state import ClusterInfo, ClusterNode, VMInfo
from tests.cluster_nodes import FakeNodes, OtherHost


class TestHandled:
    @pytest.mark.parametrize("sig", interrupts.SIGNALS)
    def test_first_signal_interrupts_and_the_rest_wait(
        self, sig: signal.Signals
    ) -> None:
        before = [signal.getsignal(s) for s in interrupts.SIGNALS]
        cleaned = False
        with pytest.raises(KeyboardInterrupt), interrupts.handled():
            try:
                os.kill(os.getpid(), sig)
                time.sleep(5)
            except KeyboardInterrupt:
                for again in interrupts.SIGNALS:
                    os.kill(os.getpid(), again)
                time.sleep(0.01)
                cleaned = True
                raise
        assert cleaned
        assert [signal.getsignal(s) for s in interrupts.SIGNALS] == before

    def test_nohup_stays(self) -> None:
        old = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            with interrupts.handled():
                os.kill(os.getpid(), signal.SIGHUP)
                time.sleep(0.01)
        finally:
            signal.signal(signal.SIGHUP, old)

    def test_a_lost_terminal_does_not_stop_the_cleanup(self) -> None:
        r, w = os.pipe()
        os.close(r)
        script = (
            "import os, signal\n"
            "from ltvm_pkg import interrupts\n"
            "with interrupts.handled():\n"
            "    try:\n"
            "        os.kill(os.getpid(), signal.SIGHUP)\n"
            "    except KeyboardInterrupt:\n"
            "        print('to nobody', flush=True)\n"
            "        os._exit(7)\n"
        )
        with subprocess.Popen([sys.executable, "-c", script], stdout=w) as p:
            os.close(w)
            assert p.wait(timeout=20) == 7


class TestTied:
    """The shell that runs an ltvm on another host."""

    def _start(self, script: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            ["sh", "-c", remote_host._TIED, "ltvm", "sh", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )

    def test_passes_on_output_and_exit_code(self) -> None:
        with self._start("cat; echo out; exit 5") as p:
            assert p.stdout is not None
            assert p.stdout.read() == "out\n"
            assert p.wait(timeout=10) == 5

    def test_ends_with_its_stdin_and_cleans_up(self) -> None:
        with self._start(
            "trap 'echo undone; exit 6' TERM; echo up; "
            "while :; do sleep 0.05; done"
        ) as p:
            assert p.stdout is not None
            assert p.stdout.readline() == "up\n"
            remote_host.stop_tied(p, timeout=10)
            assert p.stdout.read() == "undone\n"
            assert p.returncode == 6


def test_the_other_host_does_not_see_the_host_option() -> None:
    argv = ["create", "v", "--host", "h1", "--host-node", "0", "--host=h2"]
    assert remote_host._without_host(argv) == [
        "create",
        "v",
        "--host-node",
        "0",
    ]


class There:
    """ltvm on host h1, as create_on_host() uses it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.created: list[list[str]] = []
        self.ran: list[list[str]] = []
        self.rc = 0
        self.problem = ""
        monkeypatch.setattr(remote_host, "_create_there", self._create)
        monkeypatch.setattr(remote_host, "run_host_ltvm", self._run)
        monkeypatch.setattr(
            remote_host, "probe", lambda _h, _n, _nics: self.problem
        )

    def _create(
        self,
        host: str,
        name: str,
        argv: list[str],
        capture: bool,
        *,
        undo: bool,
    ) -> tuple[int, str]:
        self.created.append([host, *argv])
        self.undo = undo
        return self.rc, '{"name": "v"}\n' if capture else ""

    def _run(
        self, host: str, args: list[str], *, timeout: float = 600
    ) -> subprocess.CompletedProcess[str]:
        self.ran.append(args)
        out = "NAME=v\nIP=192.168.100.9\nPID=4\n" if args[0] == "vm" else ""
        return subprocess.CompletedProcess(args, 0, out, "")


@pytest.fixture
def there(monkeypatch: pytest.MonkeyPatch) -> There:
    return There(monkeypatch)


def _args(**kw: object) -> argparse.Namespace:
    given = {
        "command": "create",
        "name": "v",
        "host": "h1",
        "json": False,
        "dry_run": False,
        "nic": None,
        **kw,
    }
    return argparse.Namespace(**given)


class TestCreateOnHost:
    ARGV = ["create", "v", "rocky9", "--host", "h1"]

    def test_creates_there_and_keeps_a_record_here(self, there: There) -> None:
        assert remote_host.forward(_args(), self.ARGV) == 0
        assert there.created == [["h1", "create", "v", "rocky9"]]
        vm = VMInfo.load("v")
        assert (vm.ip, vm.remote_host) == ("192.168.100.9~h1", "h1")

    def test_json_names_the_host(
        self, there: There, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert remote_host.forward(_args(json=True), self.ARGV) == 0
        assert json.loads(capsys.readouterr().out) == {
            "name": "v",
            "host": "h1",
        }

    def test_again_starts_it_where_it_is(self, there: There) -> None:
        remote_host.forward(_args(), self.ARGV)
        there.problem = "a VM v exists already"
        assert remote_host.forward(_args(host=None), ["create", "v"]) == 0
        assert there.created[1] == ["h1", "create", "v"]
        assert there.undo is False  # an interrupt must not destroy it

    @pytest.mark.parametrize("why", ["taken", "local", "elsewhere", "bad"])
    def test_refused_before_anything_is_made(
        self, there: There, why: str
    ) -> None:
        args = _args()
        if why == "taken":
            there.problem = "a VM v exists already"
        elif why == "local":
            VMInfo(name="v", ip="192.168.100.7").save()
        elif why == "elsewhere":
            remote_host.mirror_record("h1", "v")
            args.host = "h2"
        else:
            args.host = "-oProxyCommand=x"
        assert remote_host.forward(args, self.ARGV) != 0
        assert not there.created

    def test_failure_there_leaves_no_record(self, there: There) -> None:
        there.rc = 1
        assert remote_host.forward(_args(), self.ARGV) == 1
        assert VMInfo.remote_names() == []

    def test_a_vm_without_a_record_is_destroyed(
        self, there: There, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(*_a: object, **_kw: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(remote_host, "mirror_record", fail)
        assert remote_host.forward(_args(), self.ARGV) != 0
        assert ["destroy", "v"] in there.ran

    def test_a_local_create_is_left_alone(self, there: There) -> None:
        assert remote_host.forward(_args(host=None), ["create", "v"]) is None


def test_reimage_of_a_vm_alone_on_its_host_goes_there(
    there: There, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote_host.mirror_record("h1", "v")
    seen: list[str] = []
    monkeypatch.setattr(
        remote_host,
        "_on_its_host",
        lambda host, *_a: seen.append(host) or 0,
    )
    args = argparse.Namespace(command="vm", vm_action="reimage", name="v")
    assert remote_host.forward(args, []) == 0
    ClusterInfo(
        name="c",
        nodes=[
            {"name": "v", "roles": ["mgs"], "host": "h1", "ip": "x"},
            {"name": "w", "roles": ["client"], "ip": "y"},
        ],
    ).save()
    with pytest.raises(SystemExit):
        remote_host.forward(args, [])
    assert seen == ["h1"]


def _nodes() -> list[ClusterNode]:
    return [
        ClusterNode(name="s1", roles=["mgs", "mds"], mdt_disks=1),
        ClusterNode(name="c1", roles=["client"]),
    ]


def test_a_cluster_whole_on_one_host_needs_no_shared_network() -> None:
    args = argparse.Namespace(node_hosts={"s1": "h1", "c1": "h1"})
    hosts, _nics, addrs, _ib = vm_cluster._placement(args, _nodes(), [], [])
    assert hosts == {"s1": "h1", "c1": "h1"} and addrs == {}


ARGS = {
    "name": "cx",
    "nodes": ["mgs+mds:s1:1", "client:c1"],
    "vcpus": 2,
    "mem": 2048,
    "node_hosts": {"s1": "h1", "c1": "h1"},
}


def test_its_nodes_know_each_other_by_that_hosts_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    OtherHost(monkeypatch)
    told: list[list[str]] = []
    monkeypatch.setattr(
        vm_cluster,
        "_distribute_cluster_hosts",
        lambda _name, nodes, *_a: told.append([n.addr for n in nodes]) or [],
    )
    vm_cluster.cmd_cluster_create(argparse.Namespace(**ARGS))
    assert told == [["192.0.2.40", "192.0.2.41"]]
    nodes = ClusterInfo.load("cx").get_nodes()
    assert [n.addr for n in nodes] == told[0]


def test_an_interrupt_ends_the_creates_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    there = OtherHost(monkeypatch)
    made = remote_host.start_create
    children: list[subprocess.Popen[str]] = []
    script = "trap 'exit 6' TERM; echo up; while :; do sleep 0.05; done"

    def create(host: str, argv: list[str], **how: Any) -> Any:
        made(host, argv)
        child = subprocess.Popen(
            ["sh", "-c", remote_host._TIED, "ltvm", "sh", "-c", script],
            stdin=subprocess.PIPE,
            text=True,
            start_new_session=True,
            stdout=how["stdout"],
        )
        children.append(child)
        return child

    monkeypatch.setattr(remote_host, "start_create", create)
    began = time.monotonic()
    old = signal.signal(
        signal.SIGALRM, lambda *_a: os.kill(os.getpid(), signal.SIGINT)
    )
    signal.setitimer(signal.ITIMER_REAL, 0.5)
    try:
        with pytest.raises(KeyboardInterrupt):
            vm_cluster.cmd_cluster_create(argparse.Namespace(**ARGS))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    assert time.monotonic() - began < 10
    assert [child.returncode for child in children] == [6, 6]
    assert there.vms == {}


def test_a_node_name_in_use_on_another_host_is_taken(
    fake_nodes: FakeNodes, there: There
) -> None:
    remote_host.mirror_record("h1", "v")
    args = {**ARGS, "nodes": ["mgs+mds:v:1"], "node_hosts": {}}
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(argparse.Namespace(**args))
    assert not fake_nodes.specs and VMInfo.remote_names() == ["v"]
