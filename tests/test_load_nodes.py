"""load_nodes(): one record for a cluster or a single VM."""

from __future__ import annotations

from pathlib import Path

import pytest

from ltvm_pkg import vm_state
from ltvm_pkg.vm_state import (
    ClusterInfo,
    ClusterNotFound,
    VMInfo,
    VMNotFound,
    load_nodes,
)


@pytest.fixture(autouse=True)
def sockets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path)
    VMInfo("v", "10.0.0.5", mdt_disks=2, ost_disks=3, owner_id="me").save()
    ClusterInfo(
        "c", [{"name": "c-mds", "roles": ["mgs", "mds"], "mdt_disks": 1}]
    ).save()
    return tmp_path


def test_a_vm_is_a_node_with_every_role() -> None:
    c = load_nodes("v")
    (node,) = c.get_nodes()
    assert node.name == "v"
    assert node.is_mgs and node.is_mds and node.is_oss and node.is_client
    assert c.local_node() == c.mgs_node() == node
    assert c.owner_id == "me"
    assert c.single and c.command == "ltvm"
    assert not c.failover_partners()
    assert not node.own_mgt
    assert (node.mdt_disks, node.ost_disks) == (2, 3)


def test_a_cluster_is_its_record() -> None:
    c = load_nodes("c")
    assert c == ClusterInfo.load("c")
    assert not c.single and c.command == "ltvm cluster"


def test_the_cluster_comes_first_unless_a_vm_is_asked_for() -> None:
    VMInfo("c", "10.0.0.6").save()
    assert load_nodes("c").mgs_node().name == "c-mds"
    assert load_nodes("c", "cluster").mgs_node().name == "c-mds"
    assert load_nodes("c", "vm").mgs_node().name == "c"


def test_an_unknown_name_says_what_was_looked_for() -> None:
    with pytest.raises(VMNotFound):
        load_nodes("x")
    with pytest.raises(VMNotFound):
        load_nodes("x", "vm")
    with pytest.raises(ClusterNotFound):
        load_nodes("v", "cluster")


def test_a_vms_record_is_saved_in_its_own_file(sockets: Path) -> None:
    """A v.cluster file would make the VM a cluster's node everywhere."""
    c = load_nodes("v")
    c.fstype, c.ost_count = "zfs", 4
    c.save()
    assert ClusterInfo.all_names() == ["c"]
    assert load_nodes("v") == c
