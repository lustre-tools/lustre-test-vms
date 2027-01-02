"""A cluster's name in the commands for one VM, and two things of one name.

`ltvm start c`, `stop`, `claim`, `release`, `llmount` and `llumount` said
that VM 'c' was not found when c was a cluster.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    lustre_mount,
    vm_claim,
    vm_cluster,
    vm_commands,
    vm_create,
    vm_state,
)
from ltvm_pkg.cli import setup, vm
from ltvm_pkg.vm_state import ClusterInfo, ClusterNotFound, VMInfo, VMNotFound
from tests.fake_guests import command


def _cluster(name: str, *nodes: str) -> None:
    roles = [["mgs", "mds"], *[["client"]] * (len(nodes) - 1)]
    ClusterInfo(
        name, [{"name": n, "roles": r} for n, r in zip(nodes, roles)]
    ).save()


@pytest.fixture(autouse=True)
def records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cluster c of c-a and c-b; VM v; cluster one, whose node has its
    name; and two, which is a VM and a cluster that it is not in."""
    sockets = tmp_path / "sockets"
    sockets.mkdir()
    monkeypatch.setattr(vm_state, "VM_DIR", tmp_path)
    monkeypatch.setattr(vm_state, "SOCKETS", sockets)
    for module in (setup, vm):
        monkeypatch.setattr(module, "boot_privileges", lambda *_, **__: None)
    for name in ("c-a", "c-b", "v", "one", "two", "two-a"):
        VMInfo(name, "192.0.2.1").save()
    _cluster("c", "c-a", "c-b")
    _cluster("one", "one")
    _cluster("two", "two-a")


@pytest.mark.parametrize(
    ("names", "vms", "together"),
    [
        (["v"], ["v"], False),
        (["c"], ["c-a", "c-b"], True),
        (["v", "c", "c-a"], ["v", "c-a", "c-b"], True),
        (["one"], ["one"], False),
        # The VM first, and a name that nothing has is for the command.
        (["two"], ["two"], False),
        (["nope"], ["nope"], False),
    ],
)
def test_start_and_stop(
    names: list[str],
    vms: list[str],
    together: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    did: list[Any] = []
    for act in ("start", "stop"):
        monkeypatch.setattr(
            vm_commands,
            f"cmd_{act}",
            lambda a: did.append((a.names, getattr(a, "together", None))),
        )
    assert command("start", *names) == 0
    assert command("stop", *names) == 0
    assert did == [(vms, together), (vms, None)]


def test_claim_and_release(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LTVM_OWNER_ID", "me")
    assert command("claim", "c") == 0
    assert set(vm_claim.all_claims()) == {"c-a", "c-b"}
    capsys.readouterr()
    assert command("release", "c", "--json") == 0
    assert json.loads(capsys.readouterr().out) == {"released": ["c-a", "c-b"]}
    assert not vm_claim.all_claims()


@pytest.mark.parametrize("mount", ["llmount", "llumount"])
def test_mount(
    mount: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    did: list[tuple[str, bool]] = []
    for what in ("mount", "unmount"):
        monkeypatch.setattr(
            lustre_mount, what, lambda c, *_: did.append((c.name, c.single))
        )
    for name, single in (("c", False), ("two", True)):
        assert command(mount, name, "--json") == 0
        assert did.pop() == (name, single)
        out = json.loads(capsys.readouterr().out)
        assert out["vm" if single else "cluster"] == name
    # The cluster's command is for clusters.
    assert command("cluster", mount, "two") == 0
    assert did.pop() == ("two", False)
    assert command("cluster", mount, "v") == vm_state.EXIT_NOT_FOUND
    assert command(mount, "nope") == vm_state.EXIT_NOT_FOUND
    assert "VM 'nope' not found" in capsys.readouterr().err
    assert not did


def test_destroy_takes_no_cluster(capsys: pytest.CaptureFixture[str]) -> None:
    assert command("destroy", "c", "-y") == 0
    out = capsys.readouterr().out
    assert "destroy: c not found" in out
    assert "`ltvm cluster destroy c`" in out
    assert ClusterInfo.load("c").missing() == []


def test_the_order_to_look_in() -> None:
    load = vm_state.load_nodes
    assert not load("two").single
    assert load("two", "vm", "cluster").single
    assert not load("c", "vm", "cluster").single
    with pytest.raises(VMNotFound):
        load("c", "vm")
    with pytest.raises(VMNotFound):
        load("nope", "vm", "cluster")
    with pytest.raises(VMNotFound):
        load("nope")
    with pytest.raises(ClusterNotFound):
        load("nope", "cluster")


@pytest.mark.parametrize(
    ("name", "nodes", "warns"),
    [
        ("c", None, True),
        ("new", None, False),
        # Made again after its destroy: the cluster has it.
        ("one", None, False),
        ("v", ["v-a", "v-b"], True),
        ("v", ["v", "v-b"], False),
        ("new", ["new-a"], False),
    ],
)
def test_a_name_that_two_things_have(
    name: str,
    nodes: list[str] | None,
    warns: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vm_state.warn_of_namesake(name, nodes)
    err = capsys.readouterr().err
    assert ("is now the name of a VM and of a cluster" in err) is warns


def test_both_creates_say_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for module in (vm_create, vm_cluster):
        said: list[Any] = []
        monkeypatch.setattr(
            module, "warn_of_namesake", lambda *a, said=said: said.append(a)
        )
        kind = [] if module is vm_create else ["cluster"]
        node = ["mgs+mds+oss:v-a:1:1"] if kind else []
        command(*kind, "create", "v9", *node, "--dry-run")
        assert said == [("v9", ["v-a"])] if kind else [("v9",)]
    capsys.readouterr()


class TestClusterSet:
    def test_every_node(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert command("cluster", "set", "c", "--mem", "3072") == 0
        assert [VMInfo.load(n).mem for n in ("c-a", "c-b")] == [3072, 3072]
        assert VMInfo.load("v").mem != 3072
        out = capsys.readouterr().out
        assert "c-a: mem 2048M -> 3072M" in out and "c-b: mem" in out

    def test_not_while_a_node_runs(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(vm_cluster, "is_running", lambda v: v.name == "c-b")
        assert command("cluster", "set", "c", "--mem", "3072") == 1
        assert "running: c-b" in capsys.readouterr().err
        assert VMInfo.load("c-a").mem != 3072

    def test_not_a_node_elsewhere(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        nodes = ClusterInfo.load("c").nodes
        nodes[1]["host"] = "h1"
        ClusterInfo("c", nodes).save()
        assert command("cluster", "set", "c", "--mem", "3072") == 1
        assert "c-b on h1" in capsys.readouterr().err
        assert VMInfo.load("c-a").mem != 3072


def test_which_cluster_a_vm_is_in() -> None:
    vm_state.SOCKETS.joinpath("bad.cluster").write_text("{")
    assert vm_state.clusters_of_vms() == {
        "c-a": "c",
        "c-b": "c",
        "one": "one",
        "two-a": "two",
    }
