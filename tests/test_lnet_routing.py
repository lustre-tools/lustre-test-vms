"""Tests for LNet routers and multi-net clusters (docs/LNET_ROUTING.md):
the @NET node-spec lists, route planning, the YAML and guest files, and
the cluster create checks."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ltvm_pkg import lnet_routing as lr
from ltvm_pkg import setup_export, vm_cluster
from ltvm_pkg.cli import EXIT_ERROR, EXIT_OK
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.test_cluster_cli import _ns, cmd_cluster, tmp_sockets  # noqa: F401
from tests.test_cluster_create import (  # noqa: F401
    Children,
    _args,
    children,
    forking,
)
from tests.test_cluster_deploy_steps import Host, host  # noqa: F401

# ── the @NET list ────────────────────────────────────────


class TestParseNetList:
    def test_a_tcp_net_is_a_tcp_nic_on_its_own_subnet(self) -> None:
        (nic,) = lr.parse_net_list("tcp1")
        assert str(nic) == "tcp:net=tcp1,subnet=10.210.1.0/24"

    def test_an_o2ib_net_defaults_to_shmrdma(self) -> None:
        (nic,) = lr.parse_net_list("o2ib3")
        assert nic.type == "shmrdma"
        assert nic.subnet == "10.211.3.0/24"

    def test_a_type_overrides_the_default(self) -> None:
        nics = lr.parse_net_list("tcp2/shmnet,o2ib0/softroce")
        assert [n.type for n in nics] == ["shmnet", "softroce"]

    def test_a_net_named_twice_is_two_rails(self) -> None:
        nics = lr.parse_net_list("tcp1,tcp1")
        assert len(nics) == 2
        assert lr.nic_nets(nics) == ["tcp1"]

    def test_every_nic_round_trips_through_its_canonical_spelling(
        self,
    ) -> None:
        for nic in lr.parse_net_list("tcp1,o2ib2,tcp4/shmnet"):
            assert NicSpec.parse(str(nic)) == nic

    @pytest.mark.parametrize(
        "text",
        ["", "eth1", "tcp256", "tcp01", "o2ib1/tcp", "tcp1/shmrdma", "tcp1,"],
    )
    def test_bad_lists_are_refused(self, text: str) -> None:
        with pytest.raises(lr.NetListError):
            lr.parse_net_list(text)


class TestNodeSpecNets:
    def test_a_node_carries_its_nics(self) -> None:
        n = vm_cluster.parse_node_spec("oss:co43-oss:2@tcp1,tcp1")
        assert n.ost_disks == 2
        assert n.nics == ["tcp:net=tcp1,subnet=10.210.1.0/24"] * 2

    def test_a_spec_without_nets_has_none(self) -> None:
        assert vm_cluster.parse_node_spec("client:co43-c1").nics == []

    def test_a_router(self) -> None:
        n = vm_cluster.parse_node_spec("router:co43-r@tcp1,tcp2")
        assert n.is_router and not n.is_server and not n.is_client
        assert n.mdt_disks == n.ost_disks == 0

    @pytest.mark.parametrize(
        "spec",
        [
            "router+client:co43-r@tcp1,tcp2",
            "router:co43-r:1@tcp1,tcp2",
            "router:co43-r@tcp1",
            "router:co43-r@tcp1,tcp1",
            "router:co43-r",
            "client:co43-c@nope",
        ],
    )
    def test_bad_router_and_net_specs_die(self, spec: str) -> None:
        with pytest.raises(SystemExit):
            vm_cluster.parse_node_spec(spec)

    def test_a_failover_partner_copies_its_primarys_nics(self) -> None:
        primary = vm_cluster.parse_node_spec("oss:co43-oss:2@tcp1")
        (partner,) = vm_cluster.failover_partners(
            [primary], {"co43-oss2": "co43-oss"}
        )
        assert partner.nics == primary.nics


# ── routes ───────────────────────────────────────────────


def _node(name: str, *nets: str, router: bool = False) -> lr.NodeNets:
    """A node with one NIC per net, at 10.<i>.0.<host> per name."""
    host = sum(map(ord, name)) % 200 + 10  # noqa: F811
    return lr.NodeNets(
        name=name,
        router=router,
        nids=tuple(
            (net, f"10.{i}.0.{host}", f"fd00::{host}")
            for i, net in enumerate(nets)
        ),
    )


class TestPlanRoutes:
    def test_one_router_between_servers_and_clients(self) -> None:
        srv = _node("srv", "tcp1")
        rtr = _node("rtr", "tcp1", "tcp2", router=True)
        cli = _node("cli", "tcp2")
        plans = lr.plan_routes([srv, rtr, cli])
        assert plans["srv"] == [lr.Route("tcp2", rtr.nid("tcp1"), 1)]
        assert plans["cli"] == [lr.Route("tcp1", rtr.nid("tcp2"), 1)]
        assert plans["rtr"] == []

    def test_two_routers_are_both_gateways(self) -> None:
        r1 = _node("r1", "tcp1", "o2ib1", router=True)
        r2 = _node("r2", "tcp1", "o2ib1", router=True)
        cli = _node("cli", "tcp1")
        plans = lr.plan_routes([_node("srv", "o2ib1"), r1, r2, cli])
        assert {r.gateway for r in plans["cli"]} == {
            r1.nid("tcp1"),
            r2.nid("tcp1"),
        }

    def test_two_hops_count_both_routers(self) -> None:
        r1 = _node("r1", "tcp1", "tcp2", router=True)
        r2 = _node("r2", "tcp2", "tcp3", router=True)
        plans = lr.plan_routes(
            [_node("srv", "tcp1"), r1, r2, _node("cli", "tcp3")]
        )
        assert lr.Route("tcp1", r2.nid("tcp3"), 2) in plans["cli"]
        assert lr.Route("tcp2", r2.nid("tcp3"), 1) in plans["cli"]
        # The routers route between themselves too.
        assert plans["r2"] == [lr.Route("tcp1", r1.nid("tcp2"), 1)]
        assert plans["r1"] == [lr.Route("tcp3", r2.nid("tcp2"), 1)]

    def test_the_shorter_path_wins(self) -> None:
        r1 = _node("r1", "tcp1", "tcp2", router=True)
        r2 = _node("r2", "tcp2", "tcp3", router=True)
        r3 = _node("r3", "tcp1", "tcp3", router=True)
        plans = lr.plan_routes(
            [_node("srv", "tcp1"), r1, r2, r3, _node("cli", "tcp3")]
        )
        to_tcp1 = [r for r in plans["cli"] if r.net == "tcp1"]
        assert to_tcp1 == [lr.Route("tcp1", r3.nid("tcp3"), 1)]

    def test_a_multi_rail_router_is_named_by_its_first_nid(self) -> None:
        rtr = lr.NodeNets(
            "rtr",
            True,
            (
                ("tcp1", "10.210.1.5", ""),
                ("tcp1", "10.210.1.6", ""),
                ("tcp2", "10.210.2.5", ""),
            ),
        )
        plans = lr.plan_routes(
            [_node("srv", "tcp1"), rtr, _node("cli", "tcp2")]
        )
        assert plans["srv"] == [lr.Route("tcp2", "10.210.1.5@tcp1", 1)]

    def test_a_router_on_two_of_the_nodes_nets_is_one_gateway(self) -> None:
        """LNet takes a router's NIDs as one peer; a second route
        through it would be refused as a duplicate."""
        rtr = _node("rtr", "tcp1", "tcp2", "tcp3", router=True)
        plans = lr.plan_routes(
            [_node("cli", "tcp2", "tcp1"), rtr, _node("srv", "tcp3")]
        )
        assert plans["cli"] == [lr.Route("tcp3", rtr.nid("tcp2"), 1)]

    def test_ipv6_gateways(self) -> None:
        rtr = _node("rtr", "tcp1", "tcp2", router=True)
        plans = lr.plan_routes(
            [_node("srv", "tcp1"), rtr, _node("cli", "tcp2")], ipv6=True
        )
        assert plans["cli"][0].gateway == rtr.nid("tcp2", ipv6=True)
        assert plans["cli"][0].gateway.startswith("fd00::")

    def test_a_flat_cluster_has_no_routes(self) -> None:
        plans = lr.plan_routes([_node("a", "tcp1"), _node("b", "tcp1")])
        assert plans == {"a": [], "b": []}

    def test_an_unreachable_server_is_reported(self) -> None:
        nodes = [_node("srv", "tcp1"), _node("cli", "tcp2")]
        problem = lr.reach_problem(nodes, [(["tcp1"], "the MGS srv")])
        assert problem and "cli" in problem and "the MGS srv" in problem
        nodes.append(_node("rtr", "tcp1", "tcp2", router=True))
        assert lr.reach_problem(nodes, [(["tcp1"], "the MGS srv")]) is None


# ── what goes on the nodes ───────────────────────────────


class TestNodeConfig:
    def test_yaml_lists_routes_and_forwarding(self) -> None:
        text = lr.node_yaml([lr.Route("tcp2", "10.210.1.5@tcp1", 1)], True)
        assert "route:\n    - net: tcp2\n" in text
        assert "      gateway: 10.210.1.5@tcp1\n      hop: 1\n" in text
        assert text.endswith("routing:\n    enable: 1\n")

    def test_yaml_parses(self) -> None:
        yaml = pytest.importorskip("yaml")
        data = yaml.safe_load(
            lr.node_yaml(
                [
                    lr.Route("tcp2", "10.210.1.5@tcp1", 1),
                    lr.Route("tcp3", "10.210.1.6@tcp1", 2),
                ],
                False,
            )
        )
        assert data == {
            "route": [
                {"net": "tcp2", "gateway": "10.210.1.5@tcp1", "hop": 1},
                {"net": "tcp3", "gateway": "10.210.1.6@tcp1", "hop": 2},
            ]
        }

    def test_a_node_without_routes_has_the_files_removed(self) -> None:
        script = lr.config_script([], False, False)
        assert f"rm -f {lr.LNET_MODPROBE}" in script
        assert "cat >" not in script

    def test_a_router_gets_small_buffer_pools(self) -> None:
        assert "large_router_buffers=256" in lr.config_script([], True, False)
        routed = lr.config_script(
            [lr.Route("tcp1", "1.2.3.4@tcp2", 1)], False, False
        )
        assert "router_buffers" not in routed

    def test_a_routed_client_gets_the_rule_but_no_unit(self) -> None:
        script = lr.config_script(
            [lr.Route("tcp1", "1.2.3.4@tcp2", 1)], False, False
        )
        assert f"cat > {lr.LNET_MODPROBE}.ltvm.$$" in script
        assert "install lnet /sbin/modprobe --ignore-install lnet" in script
        assert f"cat > {lr.LNET_UNIT_PATH}.ltvm.$$" not in script
        assert 'LNET_CONFIGURE_OPTS="--all"' in script

    def test_a_router_gets_the_unit_enabled(self) -> None:
        script = lr.config_script([], True, False)
        assert f"cat > {lr.LNET_UNIT_PATH}.ltvm.$$" in script
        assert f"systemctl enable {lr.LNET_UNIT}" in script

    def test_ipv6_configures_large_nids(self) -> None:
        script = lr.config_script([], True, True)
        assert 'LNET_CONFIGURE_OPTS="--all --large"' in script

    @pytest.mark.parametrize("router", [False, True])
    def test_scripts_are_valid_bash(self, router: bool) -> None:
        for text in (
            lr.config_script(
                [lr.Route("tcp1", "1.2.3.4@tcp2", 1)], router, False
            ),
            lr.LNET_UP_SCRIPT,
            lr.ROUTER_RESTART,
            lr.ROUTER_START,
        ):
            r = subprocess.run(
                ["bash", "-n"], input=text, capture_output=True, text=True
            )
            assert r.returncode == 0, r.stderr

    # What `lnetctl route show -v` prints, as on a rocky9 VM.
    SHOW = (
        "route:\n"
        "-     net: tcp2\n"
        "      gateway: 10.210.1.5@tcp1\n"
        "      hop: 1\n"
        "      priority: 0\n"
        "      state: up\n"
        "-     net: tcp\n"
        "      gateway: 10.210.1.7@tcp1\n"
        "      hop: 2\n"
        "      priority: 0\n"
        "      state: up\n"
    )

    def _run_up(self, tmp_path: Path, routes: list[lr.Route]) -> Any:
        """Run ltvm-lnet-up against a fake lnetctl that prints SHOW."""
        yaml_file = tmp_path / "lnet.yaml"
        yaml_file.write_text(lr.node_yaml(routes, False))
        show = tmp_path / "show"
        show.write_text(self.SHOW)
        lnetctl = tmp_path / "lnetctl"
        lnetctl.write_text(
            f"#!/bin/bash\n[[ $1 == route ]] && cat {show}\nexit 0\n"
        )
        lnetctl.chmod(0o755)
        script = (
            lr.LNET_UP_SCRIPT.replace("/usr/sbin/lnetctl", str(lnetctl))
            .replace(lr.LNET_YAML, str(yaml_file))
            .replace(lr.LNET_UP_CONF, str(tmp_path / "none"))
            .replace("lsmod | grep -q '^lnet '", "true")
        )
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True
        )

    def test_the_up_script_accepts_routes_lnet_shows(
        self, tmp_path: Path
    ) -> None:
        """tcp0 is printed as tcp, and the YAML spells it that way."""
        r = self._run_up(
            tmp_path,
            [
                lr.Route("tcp2", "10.210.1.5@tcp1", 1),
                lr.Route(lr.printed_net("tcp0"), "10.210.1.7@tcp1", 2),
            ],
        )
        assert r.returncode == 0, r.stderr

    def test_the_up_script_fails_on_a_missing_route(
        self, tmp_path: Path
    ) -> None:
        r = self._run_up(
            tmp_path,
            [
                lr.Route("tcp2", "10.210.1.5@tcp1", 1),
                lr.Route("tcp3", "10.210.1.6@tcp1", 1),
            ],
        )
        assert r.returncode == 1
        assert "tcp3 10.210.1.6@tcp1 1" in r.stderr
        assert "tcp2 " not in r.stderr

    def test_the_up_script_fails_on_a_stale_hop(self, tmp_path: Path) -> None:
        """An import that met an existing route left its old hop."""
        r = self._run_up(tmp_path, [lr.Route("tcp2", "10.210.1.5@tcp1", 2)])
        assert r.returncode == 1
        assert "tcp2 10.210.1.5@tcp1 2" in r.stderr

    def test_net_zero_is_written_as_lustre_prints_it(self) -> None:
        srv = _node("srv", "tcp0")
        rtr = _node("rtr", "tcp0", "tcp1", router=True)
        plans = lr.plan_routes([srv, rtr, _node("cli", "tcp1")])
        assert rtr.nid("tcp0").endswith("@tcp")
        text = lr.node_yaml(plans["cli"], False)
        assert "- net: tcp\n" in text
        assert lr.printed_net("o2ib0") == "o2ib"
        assert lr.printed_net("tcp10") == "tcp10"


# ── cluster create ───────────────────────────────────────


class TestClusterCreateNets:
    def _nodes(self, *specs: str) -> list:
        return [vm_cluster.parse_node_spec(s) for s in specs]

    def test_no_lists_is_the_old_cluster(self) -> None:
        nodes = self._nodes("mgs+mds:a:1", "client:b")
        assert vm_cluster.node_nic_lists(nodes, ["tcp"], "") == {}

    def test_a_routed_cluster(self) -> None:
        nodes = self._nodes(
            "mgs+mds+oss:a:1@tcp1", "router:r@tcp1,tcp2", "client:c@tcp2"
        )
        got = vm_cluster.node_nic_lists(nodes, [], "")
        assert [n.net for n in got["r"]] == ["tcp1", "tcp2"]

    @pytest.mark.parametrize(
        "specs,nics,shmrdma,expected",
        [
            (["mgs+mds:a:1@tcp1", "client:c"], [], "", "no @NET list"),
            (["mgs+mds:a:1@tcp1", "client:c@tcp1"], ["tcp"], "", "--nic"),
            (["mgs+mds:a:1@tcp1", "client:c@tcp1"], [], "auto", "--shmrdma"),
            (["mgs+mds:a:1@tcp1", "client:c@tcp2"], [], "", "cannot reach"),
            (
                ["mgs+mds:a:1@tcp1", "client:c@tcp1/shmnet"],
                [],
                "",
                "switch",
            ),
        ],
    )
    def test_refusals(
        self,
        specs: list[str],
        nics: list[str],
        shmrdma: str,
        expected: str,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with pytest.raises(SystemExit):
            vm_cluster.node_nic_lists(self._nodes(*specs), nics, shmrdma)
        assert expected in capsys.readouterr().err

    def test_a_client_must_reach_the_mgs_first_net(self) -> None:
        """MGSNID is on the MGS's first net; another of its nets is not
        enough."""
        nodes = self._nodes(
            "mgs+mds:a:1@tcp1,tcp2", "oss:o:1@tcp2", "client:c@tcp2"
        )
        with pytest.raises(SystemExit):
            vm_cluster.node_nic_lists(nodes, [], "")

    def test_failover_is_refused(self, tmp_sockets: Path) -> None:  # noqa: F811
        with patch.object(vm_cluster, "_create_one_node") as one:
            rc = cmd_cluster(
                _ns(
                    "create",
                    "co43",
                    "mgs+mds+oss:co43-srv:1@tcp1",
                    "client:co43-c@tcp1",
                    "--failover",
                    "co43-srv2=co43-srv",
                    "--dry-run",
                )
            )
        assert rc == EXIT_ERROR
        assert not one.called

    def test_dry_run_prints_each_nodes_nics(
        self,
        tmp_sockets: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with patch.object(vm_cluster, "_create_one_node") as one:
            rc = cmd_cluster(
                _ns(
                    "create",
                    "co43",
                    "mgs+mds+oss:co43-srv:1@tcp1",
                    "router:co43-r@tcp1,tcp2",
                    "client:co43-c@tcp2",
                    "--dry-run",
                )
            )
        assert rc == EXIT_OK
        assert not one.called
        lines = {
            line.split()[0]: line
            for line in capsys.readouterr().out.splitlines()
            if line.startswith("  co43-")
        }
        tcp1 = "tcp:net=tcp1,subnet=10.210.1.0/24"
        tcp2 = "tcp:net=tcp2,subnet=10.210.2.0/24"
        assert lines["co43-srv"].endswith(f"nics={tcp1}")
        assert "roles=router" in lines["co43-r"]
        assert lines["co43-r"].endswith(f"nics={tcp1} {tcp2}")
        assert lines["co43-c"].endswith(f"nics={tcp2}")

    def test_a_node_override_names_a_node_with_nets(
        self,
        tmp_sockets: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with patch.object(vm_cluster, "_create_one_node"):
            rc = cmd_cluster(
                _ns(
                    "create",
                    "co43",
                    "mgs+mds+oss:co43-srv:1@tcp1",
                    "router:co43-r@tcp1,tcp2",
                    "client:co43-c@tcp2",
                    "--node-target",
                    "co43-r=rocky10",
                    "--dry-run",
                )
            )
        assert rc == EXIT_OK
        assert "target=rocky10" in capsys.readouterr().out

    def test_dry_run_refuses_an_unrouted_cluster(
        self,
        tmp_sockets: Path,  # noqa: F811
    ) -> None:
        with patch.object(vm_cluster, "_create_one_node") as one:
            rc = cmd_cluster(
                _ns(
                    "create",
                    "co43",
                    "mgs+mds+oss:co43-srv:1@tcp1",
                    "client:co43-c@tcp2",
                    "--dry-run",
                )
            )
        assert rc == EXIT_ERROR
        assert not one.called

    def test_the_record_keeps_router_and_nics(self, tmp_sockets: Path) -> None:  # noqa: F811
        ClusterInfo(
            name="co43",
            nodes=[
                {
                    "name": "co43-r",
                    "roles": ["router"],
                    "mdt_disks": 0,
                    "ost_disks": 0,
                    "ip": "",
                    "nics": ["tcp:net=tcp1", "tcp:net=tcp2"],
                }
            ],
        ).save()
        (node,) = ClusterInfo.load("co43").get_nodes()
        assert node.is_router
        assert node.nics == ["tcp:net=tcp1", "tcp:net=tcp2"]
        assert ClusterInfo.load("co43").router_nodes() == [node]


class TestDeployChecksTheVMs:
    def test_a_router_remade_without_its_nics_is_refused(
        self,
        tmp_sockets: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ltvm_pkg.vm_state import VMInfo

        tcp1 = "tcp:net=tcp1,subnet=10.210.1.0/24"
        cluster = ClusterInfo(
            name="co43",
            nodes=[
                {
                    "name": "co43-r",
                    "roles": ["router"],
                    "mdt_disks": 0,
                    "ost_disks": 0,
                    "ip": "",
                    "nics": [tcp1, "tcp:net=tcp2,subnet=10.210.2.0/24"],
                }
            ],
        )
        bare = VMInfo(name="co43-r", ip="192.168.100.5")
        with (
            patch.object(vm_cluster.VMInfo, "load", return_value=bare),
            pytest.raises(SystemExit),
        ):
            vm_cluster.lnet_graph(cluster)
        assert "has NICs none" in capsys.readouterr().err


# ── beside what else a cluster can be ────────────────────

TCP1 = "tcp:net=tcp1,subnet=10.210.1.0/24"
TCP2 = "tcp:net=tcp2,subnet=10.210.2.0/24"
ROUTED = ["mgs+mds+oss:s1:1@tcp1", "router:r1@tcp1,tcp2", "client:c1@tcp2"]


class TestCreateBesideOtherOptions:
    def test_node_nic_is_refused(
        self,
        children: Children,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with pytest.raises(SystemExit):
            vm_cluster.cmd_cluster_create(
                _args(nodes=ROUTED, node_nics={"c1": ["tcp"]})
            )
        assert "--node-nic adds to the NICs" in capsys.readouterr().err
        assert not children.created

    def test_nodes_on_different_hosts_are_refused(
        self,
        children: Children,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with pytest.raises(SystemExit):
            vm_cluster.cmd_cluster_create(
                _args(nodes=ROUTED, node_hosts={"c1": "h1"})
            )
        assert "a net is a wire on one host" in capsys.readouterr().err
        assert not children.created

    def test_a_cluster_whole_on_another_host_is_placed_there(self) -> None:
        nodes = [vm_cluster.parse_node_spec(s) for s in ROUTED]
        hosts = {n.name: "h1" for n in nodes}
        assert vm_cluster._placement(
            _args(node_hosts=hosts), nodes, [], []
        ) == (hosts, {}, {}, {})

    def test_each_node_is_created_with_its_own_nics(
        self,
        children: Children,  # noqa: F811
        forking: dict[str, Any],  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two clients that would share a boot do not: a fork has the
        NICs of the node it was made from."""
        argvs: dict[str, list[str]] = {}
        create = vm_cluster._run_prefixed

        def seen(cmd: list[str], name: str, **kw: Any) -> Any:
            argvs[name] = cmd
            return create(cmd, name, **kw)

        monkeypatch.setattr(vm_cluster, "_run_prefixed", seen)
        nodes = [*ROUTED, "client:c2@tcp2,tcp2"]
        vm_cluster.cmd_cluster_create(_args(**{**forking, "nodes": nodes}))
        assert children.boots == {}
        given = {
            name: [b for a, b in zip(argv, [*argv[1:], ""]) if a == "--nic"]
            + [w.partition("=")[2] for w in argv if w.startswith("--nic=")]
            for name, argv in argvs.items()
        }
        assert given == {
            "s1": [TCP1],
            "r1": [TCP1, TCP2],
            "c1": [TCP2],
            "c2": [TCP2, TCP2],
        }
        record = {n.name: n.nics for n in ClusterInfo.load("cx").get_nodes()}
        assert record == given


@pytest.fixture
def routed(host: Host, monkeypatch: pytest.MonkeyPatch) -> list[Any]:  # noqa: F811
    """The faked deploy host with a routed cluster; returns what its
    nodes were told, in order."""
    nets = {"m": [TCP1], "r": [TCP1, TCP2], "c": [TCP2]}
    roles = {"m": ["mgs", "mds", "oss"], "r": ["router"], "c": ["client"]}
    for i, (name, nics) in enumerate(nets.items(), 1):
        specs = [NicSpec.parse(x) for x in nics]
        host.vm(
            name,
            nics=specs,
            nic_ips=[f"10.210.{str(n.net)[3:]}.{i}" for n in specs],
        )
    ClusterInfo(
        "cx",
        [
            {
                "name": name,
                "roles": roles[name],
                "nics": nics,
                "ip": VMInfo.load(name).ip,
                **({"mdt_disks": 1, "ost_disks": 1} if name == "m" else {}),
            }
            for name, nics in nets.items()
        ],
    ).save()
    told: list[Any] = []

    def configure(name: str, _ip: str, script: str) -> tuple[str, int, str]:
        told.append(("config", name, script))
        return name, 0, ""

    def run_on(name: str, _ip: str, command: str) -> tuple[str, int, str]:
        told.append(("run", name, command))
        return name, 0, ""

    monkeypatch.setattr(vm_cluster, "_configure_node_lnet", configure)
    monkeypatch.setattr(vm_cluster, "_run_on_node", run_on)
    return told


class TestDeploy:
    def test_routes_are_written_then_the_router_restarted(
        self,
        host: Host,  # noqa: F811
        routed: list[Any],
    ) -> None:
        host.deploy()
        *configs, last = routed
        scripts = {name: script for _, name, script in configs}
        assert set(scripts) == {"m", "r", "c"}
        assert "net: tcp2\n      gateway: 10.210.1.2@tcp1" in scripts["m"]
        assert "net: tcp1\n      gateway: 10.210.2.2@tcp2" in scripts["c"]
        assert "enable: 1" in scripts["r"]
        assert last == ("run", "r", lr.ROUTER_RESTART)

    @pytest.mark.parametrize(
        "scope",
        [
            {"client_only": True},
            {"server_only": True},
            {"only_nodes": ["c"]},
            {"userspace_only": True},
        ],
        ids=lambda s: next(iter(s)),
    )
    def test_a_router_that_kept_its_modules_is_only_started(
        self,
        host: Host,  # noqa: F811
        routed: list[Any],
        scope: dict[str, Any],
    ) -> None:
        if "userspace_only" in scope:
            host.deploy()
            routed.clear()
            for target, kernel in (
                ("rocky9", "5.14-rhel9.7"),
                ("rocky10", "6.12-rhel10.2"),
            ):
                host.staging(target, kernel).mkdir(parents=True, exist_ok=True)
        host.deploy(**scope)
        assert routed[-1] == ("run", "r", lr.ROUTER_START)
        assert ("run", "r", lr.ROUTER_RESTART) not in routed

    def test_one_named_router_is_restarted(
        self,
        host: Host,  # noqa: F811
        routed: list[Any],
    ) -> None:
        host.deploy(only_nodes=["r"])
        assert list(host.shipped) == ["r"]
        assert routed[-1] == ("run", "r", lr.ROUTER_RESTART)

    def test_a_cluster_without_lists_is_not_touched(
        self,
        host: Host,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def no(*_a: Any) -> Any:
            raise AssertionError("a flat cluster has no LNet config")

        monkeypatch.setattr(vm_cluster, "_configure_node_lnet", no)
        monkeypatch.setattr(vm_cluster, "_run_on_node", no)
        host.deploy()

    def test_ipv6_is_refused_before_the_build(
        self,
        host: Host,  # noqa: F811
        routed: list[Any],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with pytest.raises(SystemExit):
            host.deploy(ip_family="ipv6")
        assert "--ip-family ipv6 is not supported" in capsys.readouterr().err
        assert not host.builds and not routed


class TestMountAndExport:
    def test_a_mount_starts_the_router_and_leaves_its_modules(
        self,
        host: Host,  # noqa: F811
        routed: list[Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cluster = ClusterInfo.load("cx")
        swept: list[str] = []
        monkeypatch.setattr(
            vm_cluster, "sshpass_ssh_argv", lambda ip, cmd, **_k: [ip, cmd]
        )
        monkeypatch.setattr(vm_cluster, "is_running", lambda _vm: True)
        monkeypatch.setattr(
            vm_cluster, "_check_mounted", lambda *_a, **_k: None
        )
        monkeypatch.setattr(
            "ltvm_pkg.deploy.drop_page_cache", lambda *_a, **_k: None
        )

        def run(argv: list[str], **_kw: Any) -> Any:
            swept.append(argv[0])
            return subprocess.CompletedProcess(argv, 0, "", "")

        def script(
            _self: Any, argv: list[str], what: str, *_a: Any, **_k: Any
        ) -> int:
            if what == "llmount.sh":
                assert routed == [("run", "r", lr.ROUTER_START)]
            return 0

        monkeypatch.setattr(vm_cluster, "run", run)
        monkeypatch.setattr(vm_cluster._NodeWatch, "run", script)
        vm_cluster._run_llmount(cluster, "rhel")
        ips = {n: VMInfo.load(n).ip for n in ("m", "r", "c")}
        assert ips["r"] not in swept
        assert set(swept) >= {ips["m"], ips["c"]}
        routed.clear()
        vm_cluster._run_llmount(cluster, "rhel", cleanup=True)
        assert not routed

    def test_a_routed_cluster_is_not_exported(
        self,
        routed: list[Any],
    ) -> None:
        with pytest.raises(ValueError, match="routers cannot be exported"):
            setup_export.describe("cx")
