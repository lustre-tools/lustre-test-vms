"""What a cluster shape says per server role, from the shape's SPEC to
`cluster create`, `cluster deploy` and the cluster block in local.sh."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import cluster_failover, disk_floor, vm_cluster
from ltvm_pkg import suite_queue as sq
from ltvm_pkg import suite_shape as ss
from ltvm_pkg.vm_state import ClusterInfo, ClusterNode
from tests.test_parser_coverage import ltvm

CFG: dict[str, Any] = {
    "vcpus": 4,
    "mem": 1792,
    "mdt_disks": 2,
    "ost_disks": 4,
    "lustre_tree": "/t",
}


def _ops(spec: str, **cfg: Any) -> sq.Ops:
    full = {**CFG, **cfg}
    shapes = {"s": ss.parse(spec, full)}
    return sq.Ops({**full, "shapes": shapes}, Path("/q"))


def _options(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def _cluster(argv: list[str]) -> ClusterInfo:
    """The cluster a `cluster create` of *argv* would record."""
    args = ltvm.build_parser().parse_args(argv)
    nodes: list[ClusterNode] = [
        vm_cluster.parse_node_spec(s) for s in args.specs
    ]
    for i, n in enumerate(nodes):
        n.ip = f"10.0.0.{i + 1}"
        n.mgt_disk = args.mgt_disk and n.is_mgs
    pairs = dict(p.split("=") for p in args.failover or [])
    nodes += vm_cluster.failover_partners(nodes, pairs)
    return ClusterInfo(name=args.name, nodes=[vars(n) for n in nodes])


def _vars(text: str) -> dict[str, str]:
    return dict(re.findall(r"^(?:export )?(\w+)=(.*)$", text, re.M))


@pytest.mark.parametrize(
    "spec,mgsdev,ost1",
    [
        ("cluster:mgs=disk", "/dev/vdd", "/dev/vdb"),
        ("cluster:mgs=disk,servers=combined", "/dev/vdd", "/dev/vde"),
        ("cluster:mgs=oss", "/dev/vdb", "/dev/vdc"),
        ("cluster:mgs=separate", "/dev/vdb", "/dev/vdb"),
        ("cluster:mgs=combined", None, "/dev/vdb"),
    ],
)
def test_where_the_mgt_is(spec: str, mgsdev: str | None, ost1: str) -> None:
    ops = _ops(spec)
    cluster = _cluster(ops.create_argv("v", "s"))
    got = _vars(vm_cluster.generate_local_sh(cluster))
    assert got.get("MGSDEV") == mgsdev
    # MDT0 keeps its name wherever the MGT is.
    assert (got["MDSDEV1"], got["OSTDEV1"]) == ("/dev/vdb", ost1)
    targets = 2 + 4 + bool(mgsdev)
    assert vm_cluster.expected_targets(cluster) == targets
    assert disk_floor.data_disks(ops.spec("s")) == targets


def test_the_mgt_disk_fails_over_with_its_host() -> None:
    ops = _ops("cluster:mgs=disk,failover=mds")
    cluster = _cluster(ops.create_argv("v", "s"))
    got = _vars(vm_cluster.generate_local_sh(cluster))
    assert got["mgsfailover_HOST"] == got["mds1failover_HOST"] == "v-mds1f"
    facets = cluster_failover.node_facets(cluster)
    assert facets["v-mds1"] == ["mgs", "mds1", "mds2"]


def test_mgt_disk_shows_and_keys_the_timings() -> None:
    s = ss.parse("cluster:mgs=disk", CFG)
    assert ss.tag(s) == "cluster:mgs=disk"
    assert "MGT on its own disk" in ss.describe(s)


def test_the_most_nodes_autotest_gives() -> None:
    """8 MDS, 4 OSS and 4 clients, each server with a failover partner."""
    ops = _ops("cluster:mds=8,mdts=1,oss=4,osts=2,clients=4,failover=mds+oss")
    cluster = _cluster(ops.create_argv("v", "s"))
    assert len(cluster.get_nodes()) == 28 == ss.size(ops.spec("s"))[0]
    got = _vars(vm_cluster.generate_local_sh(cluster))
    assert got["mds8_HOST"] == "v-mds8"
    assert (got["ost4_HOST"], got["ost8_HOST"]) == ("v-oss2", "v-oss4")
    assert got["RCLIENTS"] == '"v-c2 v-c3 v-c4"'
