"""Whatever ends a cluster forgets all of it: its record, its memory
snapshots, and its power service's port and token."""

from __future__ import annotations

import argparse
import contextlib
import re
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from ltvm_pkg import (
    mem_snapshot,
    power_api,
    remote_host,
    vm_cluster,
    vm_commands,
    vm_state,
)
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.settled import settled

PKG = Path(vm_commands.__file__).parent


def _gone() -> None:
    """Node a of the cluster is no longer there."""
    VMInfo.load("a").info_path.unlink()


def _cluster_destroy() -> None:
    vm_cluster.cmd_cluster_destroy(argparse.Namespace(names=["co1"]))


def _last_node_destroyed() -> None:
    vm_commands.cmd_destroy(argparse.Namespace(names=["a"]))


def _last_node() -> None:
    _gone()
    vm_commands.drop_orphan_clusters({"a"})


def _last_node_destroyed_on_its_host() -> None:
    _gone()
    VMInfo(name="a", ip="192.0.2.1~h1", remote_host="h1").save()
    vm_commands.cmd_destroy(argparse.Namespace(names=["a"]))


def _created_again() -> None:
    _gone()
    twice = ["client:b", "client:b"]  # refused after the old one is gone
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(
            argparse.Namespace(name="co1", nodes=twice, dry_run=False)
        )


def _doctor() -> None:
    _gone()
    assert settled(vm_commands._check_clusters(), fix=True)[2] == 0


@pytest.mark.parametrize(
    "end",
    [
        _cluster_destroy,
        _last_node_destroyed,
        _last_node_destroyed_on_its_host,
        _created_again,
        _doctor,
    ],
)
def test_nothing_of_it_is_left(
    end: Callable[[], None],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("LTVM_SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for name in ("SOCKETS", "OVERLAYS"):
        monkeypatch.setattr(vm_commands, name, getattr(vm_state, name))
    monkeypatch.setattr(vm_commands, "unregister_ssh_name", lambda *a: None)
    monkeypatch.setattr(vm_commands, "kill_qemu", lambda vm: None)
    monkeypatch.setattr(
        remote_host,
        "run_host_ltvm",
        lambda host, argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    VMInfo(name="a", ip="192.0.2.1").save()
    cluster = ClusterInfo("co1", [{"name": "a", "roles": ["client"]}])
    cluster.save()
    port = power_api._Record("co1")
    port.dir.mkdir(parents=True)
    port.write(4242, "token")
    snapshot = mem_snapshot.scope_dir(mem_snapshot.CLUSTER, "co1") / "t1"
    snapshot.mkdir(parents=True)

    end()

    assert not cluster.path.exists()
    assert not snapshot.parent.exists()
    assert not port.path.exists()
    assert list(vm_commands._check_orphan_socket_files()) == []


@pytest.mark.parametrize("end", [_cluster_destroy, _doctor, _last_node])
def test_a_new_cluster_of_the_name_stays(
    end: Callable[[], None],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Made after the old one was found to be gone, it went as well."""
    monkeypatch.setenv("LTVM_SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    for name in ("SOCKETS", "OVERLAYS"):
        monkeypatch.setattr(vm_commands, name, getattr(vm_state, name))
    monkeypatch.setattr(vm_commands, "unregister_ssh_name", lambda *a: None)
    monkeypatch.setattr(vm_commands, "kill_qemu", lambda vm: None)
    VMInfo(name="a", ip="192.0.2.1").save()
    ClusterInfo("co1", [{"name": "a", "roles": ["client"]}]).save()
    new = ClusterInfo("co1", [{"name": "b", "roles": ["client"]}])
    lock = VMInfo._info_lock

    @contextlib.contextmanager
    def made_before(self: VMInfo, **kw: bool) -> Iterator[None]:
        with lock(self, **kw):
            if self.name == "co1":
                VMInfo(name="b", ip="192.0.2.2").save()
                new.save()
            yield

    monkeypatch.setattr(VMInfo, "_info_lock", made_before)
    end()
    assert [n.name for n in ClusterInfo.load("co1").get_nodes()] == ["b"]


def test_nothing_else_removes_a_record() -> None:
    removes = re.compile(
        r"(record|cluster\.path|cluster_file)\.unlink"
        r"|(unlink|_remove)\([^)]*cluster",
        re.IGNORECASE,
    )
    found = [
        f"{path.name}: {line.strip()}"
        for path in sorted(PKG.rglob("*.py"))
        for line in path.read_text().splitlines()
        if removes.search(line)
    ]
    assert found == ["vm_commands.py: _remove(ClusterInfo(name, []).path)"]
