"""Clusters that span hosts: node addresses, ssh through a node's host,
remote VM records, and `cluster create --node-host` placement."""

from __future__ import annotations

import argparse
import shlex
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ltvm_pkg import remote_host, vm_cluster
from ltvm_pkg.nic_spec import NicSpec, NicSpecError
from ltvm_pkg.vm_net import sshpass_scp_argv, sshpass_ssh_argv
from ltvm_pkg.vm_state import ClusterNode, VMInfo, remote_dir


class TestAddresses:
    def test_join_and_split(self) -> None:
        addr = remote_host.join("192.168.100.7", "cluster1.local")
        assert addr == "192.168.100.7~cluster1.local"
        assert remote_host.split(addr) == ("192.168.100.7", "cluster1.local")
        assert remote_host.split("192.168.100.7") == ("192.168.100.7", "")
        assert remote_host.join("10.0.0.1", "") == "10.0.0.1"

    @pytest.mark.parametrize("host", ["h", "user@h.example", "a-b.c", "u_1@h1"])
    def test_hosts_accepted(self, host: str) -> None:
        assert remote_host.check_host(host) == host

    @pytest.mark.parametrize(
        "host",
        ["", "-oProxyCommand=x", "h;rm", "h x", "u@@h", "h~x", "$(id)", "h/x"],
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
        assert shlex.split(argv[-1]) == ["ltvm", "create", "a b", "--x=$(id)"]

    def test_sudo_and_environment(self) -> None:
        argv = remote_host.host_ltvm_argv(
            "h1", ["create", "n1"], sudo=True, env={"LTVM_SSH_TIMEOUT": "300"}
        )
        assert argv[-1] == (
            'sudo -n env LTVM_SSH_TIMEOUT=300 "$(command -v ltvm)" create n1'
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
        assert remote_host.needs_root("s1")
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
    """A node on another host is created by ltvm there, as root for a VF."""
    node = ClusterNode(name="s1", roles=["oss"], ost_disks=2)
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], name: str, *, timeout: float) -> object:
        seen.append(cmd)

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        return R()

    with patch.object(vm_cluster, "_run_prefixed", fake_run):
        vm_cluster._create_one_node(
            node,
            2,
            2560,
            "rocky9",
            nics=["passthrough:0000:02:00.1"],
            host="cluster1.local",
        )
    argv = seen[0]
    assert argv[0] == "ssh" and argv[-2] == "cluster1.local"
    assert argv[-1].startswith("sudo -n env LTVM_SSH_TIMEOUT_DEFAULT=")
    assert '"$(command -v ltvm)" create s1 ' in argv[-1]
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
        assert (nic.lan, nic.needs_root, str(nic)) == (
            "br0",
            True,
            "tcp:lan=br0",
        )
        # The guest sees a plain tcp NIC.
        assert nic.cmdline_entry() == "tcp"
        assert not NicSpec.parse("tcp").needs_root
        assert NicSpec.parse("passthrough:0000:02:00.1").needs_root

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

    def test_remote_create_runs_as_root(self) -> None:
        assert vm_cluster._root_nics(["tcp:lan=eno1"])
        assert not vm_cluster._root_nics(["tcp", "shmnet"])

    def test_link_script(self) -> None:
        eth = remote_host.link_script("10.9.0.1", 24, "AA:FC:00:01:02:03")
        assert "aa:fc:00:01:02:03" in eth
        assert "type ethernet" in eth and 'networks="tcp0(%s)"' in eth
        ib = remote_host.link_script("10.9.0.1", 24)
        assert "type infiniband" in ib and 'networks="o2ib0(%s)"' in ib
        assert ib == remote_host.ipoib_script("10.9.0.1", 24)


class TestLanPort:
    def _host(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bridge: bool
    ):
        from ltvm_pkg import qemu_run

        net, dev = tmp_path / "net", tmp_path / "dev"
        (net / "eno1").mkdir(parents=True)
        if bridge:
            (net / "eno1" / "bridge").mkdir()
        dev.mkdir()
        cmds: list[list[str]] = []

        def fake_sudo_run(cmd: list[str], **_kw: object) -> None:
            cmds.append(cmd)
            if "macvtap" in cmd:
                (net / cmd[cmd.index("name") + 1]).mkdir()
                (net / cmd[cmd.index("name") + 1] / "ifindex").write_text(
                    "17\n"
                )
                (dev / "tap17").touch()

        monkeypatch.setattr(qemu_run, "_SYS_NET", net)
        monkeypatch.setattr(qemu_run, "_DEV", dev)
        monkeypatch.setattr(qemu_run, "sudo_run", fake_sudo_run)
        return qemu_run, cmds, dev

    @pytest.mark.parametrize(
        ("mark", "master", "says"),
        [
            (
                "brport",
                "br0",
                "port of bridge br0; name the bridge: tcp:lan=br0",
            ),
            ("bonding_slave", "bond0", "port of bond bond0; name the bond"),
        ],
    )
    def test_member_port_is_refused(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        mark: str,
        master: str,
        says: str,
    ) -> None:
        qemu_run, cmds, _dev = self._host(tmp_path, monkeypatch, bridge=False)
        port = qemu_run._SYS_NET / "eno1"
        (qemu_run._SYS_NET / master).mkdir()
        (port / "master").symlink_to(f"../{master}")
        (port / mark).mkdir()
        with pytest.raises(SystemExit):
            qemu_run._lan_port("eno1", "tap-x-1", "AA:FC:00:01:02:03", "u")
        assert says in capsys.readouterr().err
        assert cmds == []

    def test_bridge_gets_a_tap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qemu_run, cmds, _dev = self._host(tmp_path, monkeypatch, bridge=True)
        assert (
            qemu_run._lan_port("eno1", "tap-x-1", "AA:FC:00:01:02:03", "u")
            == ""
        )
        assert ["ip", "link", "set", "tap-x-1", "master", "eno1"] in cmds

    def test_other_interface_gets_a_macvtap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qemu_run, cmds, dev = self._host(tmp_path, monkeypatch, bridge=False)
        got = qemu_run._lan_port("eno1", "tap-x-1", "AA:FC:00:01:02:03", "u")
        assert got == str(dev / "tap17")
        assert cmds[0][:7] == [
            "ip",
            "link",
            "add",
            "link",
            "eno1",
            "name",
            "tap-x-1",
        ]
        assert cmds[0][-3:] == ["macvtap", "mode", "bridge"]
        assert [
            "ip",
            "link",
            "set",
            "tap-x-1",
            "address",
            "AA:FC:00:01:02:03",
            "up",
        ] in cmds

    def test_missing_interface(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qemu_run, _cmds, _dev = self._host(tmp_path, monkeypatch, bridge=False)
        with pytest.raises(SystemExit):
            qemu_run._lan_port("eth9", "tap-x-1", "AA:FC:00:01:02:03", "u")
