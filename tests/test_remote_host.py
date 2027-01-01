"""Clusters that span hosts: node addresses, ssh through a node's host,
remote VM records, and `cluster create --node-host` placement."""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ltvm_pkg import (
    remote_host,
    rootless,
    vm_claim,
    vm_cluster,
    vm_commands,
)
from ltvm_pkg.nic_spec import NicSpec, NicSpecError
from ltvm_pkg.vm_net import sshpass_scp_argv, sshpass_ssh_argv
from ltvm_pkg.vm_options import VMOptions
from ltvm_pkg.vm_state import ClusterInfo, ClusterNode, VMInfo, remote_dir
from tests.test_one_start import _ltvm


class TestAddresses:
    def test_join_and_split(self) -> None:
        addr = remote_host.join("192.168.100.7", "cluster1.local")
        assert addr == "192.168.100.7~cluster1.local"
        assert remote_host.split(addr) == ("192.168.100.7", "cluster1.local")
        assert remote_host.split("192.168.100.7") == ("192.168.100.7", "")
        assert remote_host.join("10.0.0.1", "") == "10.0.0.1"

    @pytest.mark.parametrize(
        "host", ["h", "user@h.example", "a-b.c", "u_1@h1", "u@h:2222"]
    )
    def test_hosts_accepted(self, host: str) -> None:
        assert remote_host.check_host(host) == host

    @pytest.mark.parametrize(
        "host",
        [
            "",
            "-oProxyCommand=x",
            "h;rm",
            "h x",
            "u@@h",
            "h~x",
            "$(id)",
            "h/x",
            "h:",
            "h:x",
        ],
    )
    def test_hosts_refused(self, host: str) -> None:
        with pytest.raises(ValueError):
            remote_host.check_host(host)

    def test_host_of_ignores_non_strings(self) -> None:
        class Rec:
            remote_host = object()

        assert remote_host.host_of(Rec()) == ""
        assert remote_host.host_of(VMInfo(name="a", ip="1.2.3.4")) == ""


class TestSsh:
    def test_ssh_to_a_remote_node_goes_through_its_host(self) -> None:
        argv = sshpass_ssh_argv("192.168.100.9~cluster1.local", "true")
        assert argv[-2:] == ["root@192.168.100.9", "true"]
        proxy = [a for a in argv if a.startswith("ProxyCommand=")]
        assert len(proxy) == 1
        hop = shlex.split(proxy[0].split("=", 1)[1])
        assert hop[-3:] == ["-W", "%h:%p", "cluster1.local"]
        assert "BatchMode=yes" in hop

    def test_host_with_a_port(self) -> None:
        hop = remote_host.proxy_opts("u@h1:2222")[1]
        assert "-p 2222" in hop and hop.endswith(" u@h1")
        argv = remote_host.host_ltvm_argv("u@h1:2222", ["list"])
        assert argv[argv.index("-p") + 1] == "2222" and argv[-2] == "u@h1"

    def test_ssh_to_a_local_node_is_unchanged(self) -> None:
        argv = sshpass_ssh_argv("192.168.100.9", "true")
        assert not any(a.startswith("ProxyCommand=") for a in argv)
        assert argv[-2] == "root@192.168.100.9"

    def test_scp_rewrites_the_remote_end(self) -> None:
        argv = sshpass_scp_argv(
            "root@192.168.100.9~h1:/var/crash/x", "/tmp/out"
        )
        assert argv[-2:] == ["root@192.168.100.9:/var/crash/x", "/tmp/out"]
        assert any(a.startswith("ProxyCommand=") for a in argv)

    def test_scp_between_two_other_hosts_is_refused(self) -> None:
        with pytest.raises(ValueError):
            sshpass_scp_argv("root@1.1.1.1~h1:/a", "root@1.1.1.2~h2:/b")

    def test_hop_runs_as_the_sudo_user(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SUDO_USER", "alice")
        with patch.object(remote_host.os, "geteuid", return_value=0):
            hop = remote_host.proxy_opts("h1")[1]
            argv = remote_host.host_ltvm_argv("h1", ["list"])
        assert "sudo -n -H -u alice -- ssh" in hop
        assert argv[:6] == ["sudo", "-n", "-H", "-u", "alice", "--"]


class TestHostLtvm:
    def test_arguments_are_quoted_for_the_remote_shell(self) -> None:
        argv = remote_host.host_ltvm_argv("h1", ["create", "a b", "--x=$(id)"])
        assert argv[0] == "ssh" and argv[-2] == "h1"
        words = shlex.split(argv[-1])
        assert words[0] == "env" and words[-4:] == [
            "ltvm",
            "create",
            "a b",
            "--x=$(id)",
        ]

    def test_says_who_asks_and_uses_no_sudo(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LTVM_OWNER_ID", "claude:abc")
        argv = remote_host.host_ltvm_argv(
            "h1", ["create", "n1"], env={"LTVM_SSH_TIMEOUT": "300"}
        )
        assert argv[-1] == (
            "env LTVM_NO_UPDATE=1 LTVM_OWNER_ID=claude:abc "
            "LTVM_SSH_TIMEOUT=300 ltvm create n1"
        )

    def test_bad_environment_name(self) -> None:
        with pytest.raises(ValueError):
            remote_host.host_ltvm_argv("h1", ["list"], env={"A;B": "1"})


class TestClusterAddresses:
    def test_in_node_order_from_dot_one(self) -> None:
        assert remote_host.cluster_addresses(
            ["s1", "s2", "c1"], "10.9.0.0/24"
        ) == {
            "s1": "10.9.0.1",
            "s2": "10.9.0.2",
            "c1": "10.9.0.3",
        }

    def test_too_small(self) -> None:
        with pytest.raises(ValueError, match="too small"):
            remote_host.cluster_addresses(["a", "b", "c"], "10.9.0.0/30")

    def test_ipv4_only(self) -> None:
        with pytest.raises(ValueError, match="IPv4"):
            remote_host.cluster_addresses(["a"], "fd00::/64")

    def test_ib_subnet_follows(self) -> None:
        assert remote_host.ib_subnet("10.199.0.0/24") == "10.199.1.0/24"
        assert remote_host.ib_subnet("10.9.0.0/30") == "10.9.0.4/30"

    def test_link_script_both_links(self) -> None:
        mac = "AA:FC:00:01:02:03"
        both = remote_host.link_script(
            "10.9.0.1", 24, mac, "10.9.1.1", ("tcp", "o2ib")
        )
        assert "10.9.0.1/24" in both and "10.9.1.1/24" in both
        assert "con-name ltvm-cluster " in both
        assert "con-name ltvm-cluster-ib " in both
        assert 'networks="o2ib0(%s),tcp0(%s)"' in both
        ib_only = remote_host.link_script(
            "10.9.0.3", 24, mac, "10.9.1.3", ("o2ib",)
        )
        assert 'networks="o2ib0(%s)"' in ib_only
        with pytest.raises(ValueError, match="o2ib"):
            remote_host.link_script("10.9.0.1", 24, mac, "", ("o2ib",))

    def test_ipoib_script_quotes_the_address(self) -> None:
        script = remote_host.ipoib_script("10.9.0.3", 24)
        assert "10.9.0.3/24" in script
        assert "/sys/class/infiniband/" in script


class TestRemoteRecord:
    RECORD = (
        "NAME=s1\nIP=192.168.100.40\nPID=4242\nOS_ID=rocky9\n"
        "KERNEL=/opt/qemu-vms/kernels/5.14-rhel9.7/vmlinuz\n"
        "NICS=passthrough:0000:02:00.1\n"
    )

    def test_mirror_keeps_the_host_and_is_found_by_load(self) -> None:
        with patch.object(
            remote_host, "fetch_record", return_value=self.RECORD
        ):
            remote_host.mirror_record("cluster1.local", "s1")
        vm = VMInfo.load("s1")
        assert vm.remote_host == "cluster1.local"
        assert vm.ip == "192.168.100.40~cluster1.local"
        assert vm.pid == 0  # no QEMU of this host
        assert vm.os_id == "rocky9"
        assert vm.info_path == remote_dir() / "s1.info"
        assert "s1" not in VMInfo.all_names()  # not one of this host's VMs
        assert VMInfo.remote_names() == ["s1"]
        assert remote_host.remote_nodes(["s1", "c1"]) == (
            ["c1"],
            {"cluster1.local": ["s1"]},
        )
        remote_host.drop_record("s1")
        assert not (remote_dir() / "s1.info").exists()

    @pytest.mark.parametrize(
        "record",
        ["NAME=other\nIP=1.2.3.4\n", "NAME=s1\nIP=\n", "NAME=s1\nIP=$(id)\n"],
    )
    def test_bad_records_are_refused(self, record: str) -> None:
        with (
            patch.object(remote_host, "fetch_record", return_value=record),
            pytest.raises((remote_host.RemoteHostError, ValueError)),
        ):
            remote_host.mirror_record("cluster1.local", "s1")


class TestPlacement:
    def _args(self, **kw: object) -> argparse.Namespace:
        return argparse.Namespace(**kw)

    def _nodes(self) -> list[ClusterNode]:
        return [
            ClusterNode(name="s1", roles=["mgs", "mds"], mdt_disks=1),
            ClusterNode(name="s2", roles=["oss"], ost_disks=2),
            ClusterNode(name="c1", roles=["client"]),
        ]

    def test_one_host_cluster_is_untouched(self) -> None:
        hosts, nics, addrs, _ib = vm_cluster._placement(
            self._args(), self._nodes(), [], []
        )
        assert (hosts, nics, addrs) == ({}, {}, {})

    def test_spanning_cluster_gets_addresses(self) -> None:
        args = self._args(
            node_hosts={"s1": "cluster1.local", "s2": "cluster1.local"},
            node_nics={
                "s1": ["passthrough:0000:02:00.1"],
                "s2": ["passthrough:0000:02:00.2"],
                "c1": ["passthrough:0000:02:00.1"],
            },
            cluster_subnet="10.9.0.0/24",
        )
        hosts, nics, addrs, _ib = vm_cluster._placement(
            args, self._nodes(), [], []
        )
        assert hosts == {"s1": "cluster1.local", "s2": "cluster1.local"}
        assert nics["c1"] == ["passthrough:0000:02:00.1"]
        assert addrs == {"s1": "10.9.0.1", "s2": "10.9.0.2", "c1": "10.9.0.3"}

    def test_every_node_needs_a_passthrough_nic(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = self._args(
            node_hosts={"s1": "cluster1.local"},
            node_nics={"s1": ["passthrough:0000:02:00.1"]},
        )
        with pytest.raises(SystemExit):
            vm_cluster._placement(args, self._nodes(), [], [])
        assert "give s2, c1 a VF" in capsys.readouterr().err

    def test_lan_nics_join_hosts_over_ethernet(self) -> None:
        args = self._args(
            node_hosts={"s1": "cluster1.local", "s2": "cluster1.local"},
            cluster_subnet="10.9.0.0/24",
        )
        lan = [NicSpec.parse("tcp:lan=eno1")]
        hosts, nics, addrs, _ib = vm_cluster._placement(
            args, self._nodes(), [], lan
        )
        assert addrs == {"s1": "10.9.0.1", "s2": "10.9.0.2", "c1": "10.9.0.3"}

    @pytest.mark.parametrize(
        ("nic", "words"),
        [
            ("shmnet", "shared-memory switch"),
            ("shmrdma", "shared-memory switch"),
            ("tcp", "NAT'd VM network"),
            ("softroce", "NAT'd VM network"),
        ],
    )
    def test_nics_that_stay_on_one_host_are_refused(
        self, nic: str, words: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = self._args(node_hosts={"s1": "cluster1.local"})
        specs = [NicSpec.parse("tcp:lan=eno1"), NicSpec.parse(nic)]
        with pytest.raises(SystemExit):
            vm_cluster._placement(args, self._nodes(), [], specs)
        assert words in capsys.readouterr().err

    def test_shmrdma_flag_is_refused(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = self._args(node_hosts={"s1": "cluster1.local"}, shmrdma="on")
        with pytest.raises(SystemExit):
            vm_cluster._placement(
                args, self._nodes(), [], [NicSpec.parse("tcp:lan=eno1")]
            )
        assert "--shmrdma" in capsys.readouterr().err

    def test_mixed_fabrics_meet_on_ethernet(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = self._args(
            node_hosts={"s1": "cluster1.local"},
            node_nics={
                "s1": ["passthrough:0000:02:00.1"],
                "s2": ["passthrough:0000:02:00.2"],
                "c1": ["tcp:lan=eno1"],
            },
        )
        with pytest.raises(SystemExit):
            vm_cluster._placement(args, self._nodes(), [], [])
        err = capsys.readouterr().err
        assert "meets on Ethernet" in err and "give s1, s2 a tcp:lan=" in err

    def test_mixed_fabrics_servers_on_both(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = self._args(
            node_hosts={"s1": "cluster1.local"},
            node_nics={
                "s1": ["passthrough:0000:02:00.1"],
                "c1": ["passthrough:0000:02:00.2"],
            },
        )
        with pytest.raises(SystemExit):
            vm_cluster._placement(
                args, self._nodes(), [], [NicSpec.parse("tcp:lan=eno1")]
            )
        assert "give s2 a VF" in capsys.readouterr().err

    def test_mixed_fabrics(self) -> None:
        """Servers on both, one InfiniBand client, one Ethernet client."""
        nodes = [*self._nodes(), ClusterNode(name="c2", roles=["client"])]
        args = self._args(
            node_hosts={"c1": "cluster4.local", "c2": "cluster4.local"},
            node_nics={
                "s1": ["passthrough:0000:02:00.1"],
                "s2": ["passthrough:0000:02:00.2"],
                "c1": ["passthrough:0000:02:00.1"],
            },
            cluster_subnet="10.9.0.0/24",
        )
        _h, _n, addrs, ib = vm_cluster._placement(
            args, nodes, [], [NicSpec.parse("tcp:lan=eno1")]
        )
        assert addrs == {
            "s1": "10.9.0.1",
            "s2": "10.9.0.2",
            "c1": "10.9.0.3",
            "c2": "10.9.0.4",
        }
        assert ib == {"s1": "10.9.1.1", "s2": "10.9.1.2", "c1": "10.9.1.3"}

    def test_mixed_lnet_nets(self) -> None:
        server = ClusterNode(name="s", roles=["oss"], addr="a", ib_addr="b")
        ib_client = ClusterNode(
            name="c", roles=["client"], addr="a", ib_addr="b"
        )
        eth_client = ClusterNode(name="e", roles=["client"], addr="a")
        assert vm_cluster._lnet_nets(server) == ("o2ib", "tcp")
        assert vm_cluster._lnet_nets(ib_client) == ("o2ib",)
        assert vm_cluster._lnet_nets(eth_client) == ()

    def test_one_link_of_a_kind_per_node(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = self._args(
            node_hosts={"s1": "cluster1.local"},
            node_nics={"s1": ["tcp:lan=eno2"]},
        )
        with pytest.raises(SystemExit):
            vm_cluster._placement(
                args, self._nodes(), [], [NicSpec.parse("tcp:lan=eno1")]
            )
        assert "s1:" in capsys.readouterr().err

    def test_one_device_one_node_per_host(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = self._args(
            node_hosts={"s1": "h1", "s2": "h1"},
            node_nics={
                "s1": ["passthrough:0000:02:00.1"],
                "s2": ["passthrough:0000:02:00.1"],
            },
        )
        with pytest.raises(SystemExit):
            vm_cluster._placement(args, self._nodes(), [], [])
        assert "given to both s1 and s2" in capsys.readouterr().err

    def test_failover_cannot_span_hosts(self) -> None:
        args = self._args(
            node_hosts={"s1": "h1"},
            node_nics={n: ["passthrough:0000:02:00.1"] for n in ("s1",)},
        )
        partner = ClusterNode(name="s1b", roles=["failover"], failover_for="s1")
        with pytest.raises(SystemExit):
            vm_cluster._placement(args, self._nodes(), [partner], [])

    def test_cluster_wide_passthrough_is_refused(self) -> None:
        args = self._args(node_hosts={"s1": "h1"})
        with pytest.raises(SystemExit):
            vm_cluster._placement(
                args,
                self._nodes(),
                [],
                [NicSpec.parse("passthrough:0000:02:00.1")],
            )

    def test_unknown_node_and_bad_host(self) -> None:
        for args in (
            self._args(node_hosts={"zz": "h1"}),
            self._args(node_hosts={"s1": "-oProxyCommand=x"}),
            self._args(node_nics={"zz": ["tcp"]}),
        ):
            with pytest.raises(SystemExit):
                vm_cluster._placement(args, self._nodes(), [], [])


def test_remote_create_argv() -> None:
    """A node on another host is created by ltvm there, without sudo."""
    node = ClusterNode(name="s1", roles=["oss"], ost_disks=2)
    seen: list[list[str]] = []

    def fake_run(
        cmd: list[str], name: str, *, timeout: float, tied: bool
    ) -> object:
        assert tied
        seen.append(cmd)

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        return R()

    with patch.object(vm_cluster, "_run_prefixed", fake_run):
        vm_cluster._create_one_node(
            node,
            VMOptions(
                mem=2560, target="rocky9", nic=("passthrough:0000:02:00.1",)
            ),
            host="cluster1.local",
        )
    argv = seen[0]
    assert argv[0] == "ssh" and argv[-2] == "cluster1.local"
    assert "sudo" not in argv[-1]
    assert " LTVM_SSH_TIMEOUT_DEFAULT=" in argv[-1]
    assert " ltvm create s1 " in argv[-1]
    assert "--nic passthrough:0000:02:00.1" in argv[-1]


def test_via_splits_a_remote_address():
    ip, opts = remote_host.via("192.168.100.5~cluster1.local")
    assert ip == "192.168.100.5"
    assert opts[0] == "-o" and opts[1].startswith("ProxyCommand=")
    assert "cluster1.local" in opts[1]
    assert remote_host.via("192.168.100.5") == ("192.168.100.5", [])


def test_suite_rsync_goes_through_the_nodes_host(monkeypatch):
    from types import SimpleNamespace

    from ltvm_pkg import suite_run

    monkeypatch.setattr(
        suite_run.VMInfo,
        "load",
        lambda name: SimpleNamespace(ssh_host="192.168.100.5~cluster4.local"),
    )
    t = suite_run.SuiteTarget("mh", "cluster", "mh-c1", ["mh-c1"])
    argv = suite_run.rsync_argv(t, "run1", Path("/tmp/x"))
    assert argv[-2].startswith("root@192.168.100.5:")
    assert "ProxyCommand=" in argv[argv.index("-e") + 1]
    assert "cluster4.local" in argv[argv.index("-e") + 1]


class TestLanNic:
    def test_parse(self) -> None:
        nic = NicSpec.parse("tcp:lan=br0")
        assert (nic.lan, str(nic)) == ("br0", "tcp:lan=br0")
        # The guest sees a plain tcp NIC.
        assert nic.cmdline_entry() == "tcp"

    @pytest.mark.parametrize(
        "raw", ["softroce:lan=eno1", "tcp:lan=a/b", "tcp:lan=" + "x" * 16]
    )
    def test_refused(self, raw: str) -> None:
        with pytest.raises(NicSpecError):
            NicSpec.parse(raw)

    def test_no_automatic_address_on_the_lan(self) -> None:
        from ltvm_pkg import qemu_run

        vm = SimpleNamespace(
            nics=[NicSpec.parse("tcp"), NicSpec.parse("tcp:lan=eno1")]
        )
        assert qemu_run._off_lan(vm, ["172.16.1.5", "172.16.2.5"]) == [
            "172.16.1.5",
            "",
        ]

    def test_link_script(self) -> None:
        eth = remote_host.link_script("10.9.0.1", 24, "AA:FC:00:01:02:03")
        assert "aa:fc:00:01:02:03" in eth
        assert "type ethernet" in eth and 'networks="tcp0(%s)"' in eth
        ib = remote_host.link_script("10.9.0.1", 24)
        assert "type infiniband" in ib and 'networks="o2ib0(%s)"' in ib
        assert ib == remote_host.ipoib_script("10.9.0.1", 24)


class Host:
    """Another host's ltvm: answers what a test gives it, and records."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], float]] = []
        self.vms: list[dict[str, object]] = [
            {"name": "s1", "status": "running", "claim": None},
        ]
        self.rc: dict[str, int] = {}
        self.out: dict[str, str] = {}

    def __call__(
        self, host: str, args: list[str], *, timeout: float = 600
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((host, args, timeout))
        out = self.out.get(args[0], "")
        if args[0] == "list":
            out = json.dumps({"vms": self.vms})
        elif args[:2] == ["vm", "record"]:
            out = f"NAME={args[2]}\nIP=192.168.100.40\nPID=9\nMEM=4096\n"
        return subprocess.CompletedProcess(
            args, self.rc.get(args[0], 0), out, ""
        )

    def ran(self, verb: str) -> list[list[str]]:
        return [args for _h, args, _t in self.calls if args[0] == verb]


@pytest.fixture
def far(monkeypatch: pytest.MonkeyPatch) -> Host:
    """Node s1 of cluster c runs on host h1, and c1 is a VM of this one."""
    host = Host()
    monkeypatch.setattr(remote_host, "run_host_ltvm", host)
    monkeypatch.setattr(remote_host, "_LISTS", {})
    monkeypatch.setattr(rootless, "ready", lambda: True)
    remote_host.mirror_record("h1", "s1")
    VMInfo(name="c1", ip="192.168.100.7").save()
    ClusterInfo(
        name="c",
        nodes=[
            {"name": "s1", "roles": ["mgs"], "host": "h1", "ip": "x"},
            {"name": "c1", "roles": ["client"], "ip": "y"},
        ],
    ).save()
    host.calls.clear()
    return host


def _ns(command: str, **kw: object) -> argparse.Namespace:
    return argparse.Namespace(command=command, **kw)


class TestForward:
    def _one(
        self, monkeypatch: pytest.MonkeyPatch, rc: int = 0
    ) -> list[list[str]]:
        seen: list[list[str]] = []

        def run(argv: list[str], **_kw: object) -> object:
            seen.append(argv)
            return subprocess.CompletedProcess(argv, rc)

        monkeypatch.setattr(remote_host.subprocess, "run", run)
        return seen

    @pytest.mark.parametrize(
        "action", [a for a in remote_host._ONE_VM if a != "reimage"]
    )
    def test_one_vm_command_runs_on_its_host(
        self, far: Host, monkeypatch: pytest.MonkeyPatch, action: str
    ) -> None:
        seen = self._one(monkeypatch, rc=3)
        argv = ["vm", action, "s1", "--x", "a b"]
        args = _ns("vm", vm_action=action, name="s1")
        assert remote_host.forward(args, argv) == 3
        assert seen[0][-2] == "h1"
        assert seen[0][-1].endswith(f"ltvm vm {action} s1 --x 'a b'")

    def test_unreachable_host_is_an_error(
        self,
        far: Host,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._one(monkeypatch, rc=255)
        args = _ns("vm", vm_action="nmi", name="s1")
        assert remote_host.forward(args, ["vm", "nmi", "s1"]) == 1
        assert "cannot reach h1" in capsys.readouterr().err

    def test_set_brings_the_record_up_to_date(
        self, far: Host, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = VMInfo.load("s1")
        vm.mem, vm.build_path = 1024, "/tree"
        vm.save()
        self._one(monkeypatch)
        args = _ns("vm", vm_action="set", name="s1")
        assert remote_host.forward(args, ["vm", "set", "s1"]) == 0
        vm = VMInfo.load("s1")
        assert (vm.mem, vm.build_path) == (4096, "/tree")

    def test_local_vms_are_not_forwarded(self, far: Host) -> None:
        args = _ns("vm", vm_action="nmi", name="c1")
        assert remote_host.forward(args, ["vm", "nmi", "c1"]) is None
        assert far.calls == []

    @pytest.mark.parametrize("fails", [False, True])
    @pytest.mark.parametrize("cluster", [False, True])
    @pytest.mark.parametrize("action", ["start", "stop", "destroy"])
    def test_each_vm_on_its_own_host(
        self,
        far: Host,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        action: str,
        cluster: bool,
        fails: bool,
    ) -> None:
        """Three copies of this differed: in two of them the VMs here were
        left alone when another host failed."""
        here: list[str] = []
        monkeypatch.setattr(
            vm_commands, f"_{action}", lambda names, *a, **k: here.extend(names)
        )
        far.rc[action] = int(fails)
        words = ["cluster", action, "c"] if cluster else [action, "s1", "c1"]
        more = {"start": ["--wait", "7200"], "stop": ["--force"]}.get(
            action, []
        )
        assert _ltvm(monkeypatch, [*words, *more, "--json"]) == int(fails)
        assert here == ["c1"]
        assert far.ran(action) == [[action, *more, "s1"]]
        [timeout] = [c[2] for c in far.calls if c[1][0] == action]
        assert timeout > (7200 if action == "start" else 0)
        gone = action == "destroy" and not fails
        assert VMInfo.remote_names() == ([] if gone else ["s1"])
        err = capsys.readouterr().err
        if fails:
            why = f"{action} failed on their hosts for s1"
            assert json.loads(err) == {"error": why}

    def test_one_error_has_the_failures_of_every_host(
        self,
        far: Host,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def refuse(*_a: object) -> None:
            vm_commands.die("c1 is stuck", 4)

        monkeypatch.setattr(vm_commands, "_stop", refuse)
        far.rc["stop"] = 1
        assert _ltvm(monkeypatch, ["stop", "s1", "c1", "--json"]) == 4
        said = json.loads(capsys.readouterr().err)["error"]
        assert said == "stop failed on their hosts for s1; here: c1 is stuck"

    @pytest.mark.parametrize(
        "argv",
        [
            ["stop", "s1"],
            ["cluster", "stop", "c"],
            ["vm", "snapshot", "s1", "t"],
            ["vm", "snapshot", "s1", "--delete", "t"],
            ["vm", "restore", "s1", "t"],
            ["vm", "reimage", "s1", "--target", "rocky9"],
            ["vm", "set", "s1", "--mem", "4096"],
            ["vm", "power", "s1", "off"],
        ],
    )
    def test_a_vm_that_is_mounted_from_here_is_left_alone(
        self,
        far: Host,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
    ) -> None:
        """A mount from here holds the VM's lock here, where its own host
        does not look: a VM could be stopped while it was formatted."""
        # It would refuse a node of cluster c, which spans two hosts.
        monkeypatch.setattr(vm_commands, "refuse_spanning_node", lambda n: None)
        seen = self._one(monkeypatch)
        with vm_claim.deploy_lock("s1"):
            assert _ltvm(monkeypatch, argv) == 1
        assert "s1 is busy" in capsys.readouterr().err
        assert far.ran("stop") == seen == []

    @pytest.mark.parametrize(
        "argv",
        [
            ["vm", "snapshot", "s1", "--list"],
            ["vm", "restore", "s1"],
            ["vm", "power", "s1", "status"],
            ["vm", "set", "s1", "--live", "--mem", "4096"],
            ["vm", "console-log", "s1"],
            ["vm", "nmi", "s1"],
            ["destroy", "s1"],
        ],
    )
    def test_these_take_no_lock(
        self, far: Host, monkeypatch: pytest.MonkeyPatch, argv: list[str]
    ) -> None:
        """Nor do they where the VM is on this host."""
        seen = self._one(monkeypatch)
        with vm_claim.deploy_lock("s1"):
            assert _ltvm(monkeypatch, argv) == 0
        assert len(seen) + len(far.ran("destroy")) == 1

    def test_destroy_drops_the_node_not_the_cluster(
        self, far: Host, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert _ltvm(monkeypatch, ["destroy", "s1"]) == 0
        assert VMInfo.remote_names() == []
        assert ClusterInfo.load("c").get_nodes()  # c1 is still there

    def test_the_last_nodes_end_their_cluster_wherever_they_are(
        self, far: Host, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The VMs here were asked about only, so a cluster of other
        hosts' VMs kept its record."""
        ClusterInfo("d", [{"name": "s1", "roles": ["mgs"]}]).save()
        monkeypatch.setattr(vm_commands, "_destroy", lambda names: None)
        assert _ltvm(monkeypatch, ["destroy", "s1", "c1"]) == 0
        assert ClusterInfo.all_names() == ["c"]

    def test_a_remote_node_keeps_its_cluster(self, far: Host) -> None:
        VMInfo.load("c1").info_path.unlink()
        assert not ClusterInfo.load("c").orphaned()

    def test_nothing_acts_on_a_remote_vm_here(
        self, far: Host, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            vm_commands._require_manageable(VMInfo.load("s1"), "stop")
        assert "runs on h1" in capsys.readouterr().err

    def test_cluster_snapshot_is_refused(self, far: Host) -> None:
        from ltvm_pkg.cli import snapshot

        with pytest.raises(RuntimeError, match="spans hosts"):
            snapshot._cluster_vms("c")


class TestHostClaims:
    @pytest.fixture(autouse=True)
    def _me(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LTVM_OWNER_ID", "claude:me")

    def _held_there(self, far: Host, owner: str) -> None:
        far.vms[0]["claim"] = {
            "vm": "s1",
            "owner": owner,
            "user": "bob",
            "live": True,
        }

    def test_claim_and_release_reach_the_host(self, far: Host) -> None:
        vm_claim.claim("s1", tree="/t")
        [argv] = far.ran("claim")
        assert argv[:4] == ["claim", "s1", "--owner", "claude:me"]
        assert "--ttl" in argv and argv[-2:] == ["--tree", "/t"]
        vm_claim.release("s1")
        assert far.ran("release") == [["release", "s1", "--owner", "claude:me"]]

    def test_refusal_there_is_a_refusal_here(self, far: Host) -> None:
        far.rc["claim"] = 1
        far.out["claim"] = "s1 is claimed by bob"
        with pytest.raises(vm_claim.ClaimHeld, match="claimed by bob"):
            vm_claim.claim("s1")
        assert vm_claim.load("s1") is None

    def test_claim_made_there_is_respected(self, far: Host) -> None:
        self._held_there(far, "claude:bob")
        with pytest.raises(vm_claim.ClaimHeld, match="claude:bob"):
            vm_claim.check("s1", "stop")

    def test_our_own_claim_there_does_not_stop_us(self, far: Host) -> None:
        self._held_there(far, "claude:me")
        vm_claim.check("s1", "stop")

    def test_local_vm_asks_no_host(self, far: Host) -> None:
        vm_claim.claim("c1")
        vm_claim.check("c1", "stop")
        vm_claim.release("c1")
        assert far.calls == []


class TestPreflight:
    def _check(self) -> None:
        vm_cluster._preflight_hosts(
            [
                ClusterNode(name="n1", roles=["mgs"]),
                ClusterNode(name="n2", roles=["client"]),
            ],
            {"n1": "h1"},
            [],
            {"n1": ["tcp:lan=eno1"]},
        )

    def _answer(self, monkeypatch: pytest.MonkeyPatch, rc: int, out: str):
        calls: list[list[str]] = []

        def run(_host: str, args: list[str], **_kw: object) -> object:
            calls.append(args)
            return subprocess.CompletedProcess(args, rc, out, "")

        monkeypatch.setattr(remote_host, "run_host_ltvm", run)
        return calls

    def test_good_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._answer(monkeypatch, 0, '{"problems": []}')
        self._check()
        assert calls == [
            ["vm", "record", "n1", "--probe", "--nic", "tcp:lan=eno1"]
        ]

    @pytest.mark.parametrize(
        ("rc", "out", "says"),
        [
            (0, '{"problems": ["it already has a VM n1"]}', "already has"),
            (2, "invalid choice: 'record'", "older than this one"),
            (127, "ltvm: command not found", "missing, or older"),
            (255, "Connection refused", "cannot reach it over ssh"),
        ],
    )
    def test_bad_host(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        rc: int,
        out: str,
        says: str,
    ) -> None:
        self._answer(monkeypatch, rc, out)
        with pytest.raises(SystemExit):
            self._check()
        err = capsys.readouterr().err
        assert "no node was created" in err and says in err


@pytest.mark.parametrize(
    "stderr,said",
    [
        # On one line, as an older ltvm there prints it.
        (
            'waiting....{"error": "\\nVM \'n1\' did not come back"}\n',
            "error: h1: VM 'n1' did not come back",
        ),
        (
            'collecting\n{\n  "error": "VM \'n1\' not found"\n}\n',
            "error: h1: VM 'n1' not found",
        ),
        ("ssh: no route\n", "error: h1: collected no dump of 'n1' (rc=3)"),
        ('{"error" broken', "error: h1: collected no dump of 'n1' (rc=3)"),
    ],
)
def test_crash_collect_passes_on_the_hosts_error(
    stderr: str,
    said: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vm = VMInfo(name="n1", ip="10.0.0.1~h1", remote_host="h1")
    args = argparse.Namespace(name="n1", trigger=True, wait=None, json=False)
    far = subprocess.CompletedProcess([], 3, "", stderr)
    with (
        patch.object(remote_host, "run_host_ltvm", return_value=far),
        pytest.raises(SystemExit) as e,
    ):
        vm_commands._collect_from_host(args, vm, tmp_path, {})
    err = capsys.readouterr().err
    assert e.value.code == 3
    assert err.splitlines()[-1] == said
    assert ('{"error"' in err) == ("broken" in stderr)


def test_failed_create_destroys_each_node_on_its_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[list[str]] = []

    def run(argv: list[str], **_kw: object) -> object:
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(vm_cluster.subprocess, "run", run)
    vm_cluster._destroy_created(
        [
            ClusterNode(name="n1", roles=["mgs"]),
            ClusterNode(name="n2", roles=["client"]),
        ],
        {"n1": "h1"},
        "attempt",
    )
    assert ran[0][-2] == "h1" and ran[0][-1].endswith(
        "ltvm destroy n1 --if-creation-id attempt"
    )
    assert (
        ran[1][-4:] == ["destroy", "n2", "--if-creation-id", "attempt"]
        and "ssh" not in ran[1]
    )


def test_link_addresses_have_the_subnets_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """10.9.0.1/25 and 10.9.0.129/25 are two networks; as /24 they were
    one, on two links."""
    scripts: list[str] = []

    def step(_node: object, script: str, _what: str) -> object:
        scripts.append(script)
        raise SystemExit

    monkeypatch.setattr(vm_cluster, "_lan_mac", lambda _n: "aa:fc:00:00:00:01")
    monkeypatch.setattr(vm_cluster, "_node_step", step)
    monkeypatch.setattr(
        vm_cluster,
        "_parallel_cluster_op",
        lambda nodes, op, **_kw: [op(n) for n in nodes],
    )
    node = ClusterNode(
        name="s1", roles=["mgs"], addr="10.9.0.1", ib_addr="10.9.0.129"
    )
    with pytest.raises(SystemExit):
        vm_cluster._join_hosts_network([node], 25)
    assert "10.9.0.1/25" in scripts[0] and "10.9.0.129/25" in scripts[0]


def test_console_watch_sees_only_what_is_new(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logs = [b"boot panic one\nlogin:", b"boot panic one\nlogin:"]
    monkeypatch.setattr(remote_host, "console_tail", lambda _vm, **kw: logs[-1])
    watch = remote_host.ConsoleWatch(object())
    watch.PERIOD = 0  # type: ignore[misc]
    watch.due = 0
    assert not watch.saw(b"panic")
    logs.append(logs[-1] + b"\npanic two")
    watch.due = 0
    assert watch.saw(b"panic")
    watch.due = 0
    assert not watch.saw(b"panic")
