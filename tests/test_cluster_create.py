"""`ltvm cluster create`: what it refuses and what it says with its nodes
faked (cluster_nodes.FakeNodes), and what a failure undoes and leaves
alone on a simulated host (golden_host), where vm_create runs as it is.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from ltvm_pkg import (
    admission,
    guest_reclaim,
    host_dump,
    host_memory,
    host_nics,
    interrupts,
    launch_hold,
    qemu_run,
    remote_host,
    rootless,
    saved_boot,
    suite_fork,
    vm_cluster,
    vm_create,
    vm_fork,
    vm_state,
)
from ltvm_pkg.cli.util import split_json_error
from ltvm_pkg.vm_state import ClusterInfo, ClusterNode, CommandError, VMInfo
from tests.cluster_nodes import FakeNodes, OtherHost
from tests.golden_host import LINUX, Host, make_host

SPECS = ["mgs+mds:s1:1", "client:c1"]

# The simulated host has room for everything.
_memory_shortfall = admission._memory_shortfall


@pytest.fixture
def nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_nodes: FakeNodes
) -> FakeNodes:
    for name in ("sockets", "overlays"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path / "sockets")
    monkeypatch.setattr(vm_cluster, "SOCKETS", tmp_path / "sockets")
    monkeypatch.setattr(vm_state, "OVERLAYS", tmp_path / "overlays")
    monkeypatch.setattr(vm_cluster, "_preflight_hosts", lambda *_a: None)
    return fake_nodes


def _host_memory(
    monkeypatch: pytest.MonkeyPatch, mb: int, overcommit: float = 1.0
) -> None:
    """A host with *mb* for its VMs and none running, whatever this one
    has."""
    budget = host_memory.MemoryBudget(mb, "MemTotal", 0, overcommit)
    monkeypatch.setattr(host_memory, "memory_budget", lambda *_a: budget)
    for name in ("_live_shortfall", "_cpu_shortfall"):
        monkeypatch.setattr(admission, name, lambda *_a, **_kw: None)
    monkeypatch.setattr(admission, "running_vm_memory", lambda **_kw: [])


def _args(**kw: Any) -> argparse.Namespace:
    given = {"nodes": SPECS, "vcpus": 2, "mem": 2048, "owner_id": "me", **kw}
    return argparse.Namespace(name="cx", **given)


def _record() -> Path:
    return vm_state.SOCKETS / "cx.cluster"


def _files() -> list[str]:
    root = vm_state.SOCKETS.parent
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


# -- before the first node -----------------------------------------------

# In the order they are reported, one line each: an error's text and the
# options that bring it about.
FAULTS: list[tuple[str, dict[str, Any]]] = [
    (
        "node name(s) listed more than once: c1",
        {"nodes": ["mgs:m", "mds:s1:1", "client:c1", "client:c1"]},
    ),
    ("VM(s) already exist: c1", {"taken": "c1"}),
    ("--mgt-disk: m is no MDS", {"mgt_disk": True}),
    ("--ost-pi requires an OSS", {"ost_pi": "512"}),
    ("--node-nvme 'c1': expected VM=SIZE", {"node_nvme": ["c1"]}),
    ("unknown target 'none'", {"node_targets": [None, None, "none"]}),
    ("rocky9 has no kernel 'none'", {"node_kernels": [None, None, "none"]}),
    ("unknown variant 'none'", {"node_variants": [None, None, "none"]}),
    ("--disk-cache warm: not one of", {"disk_cache": "warm"}),
    ("--nic tcp:bogus=1: unknown key", {"nic": ["tcp:bogus=1"]}),
    ("no node 'zz' in the node specs", {"node_hosts": {"zz": "h1"}}),
    ("--kernel-args may not set console=", {"kernel_args": "console=x"}),
    ("owner ID must not be empty", {"owner_id": ""}),
    ("--numa-dist needs --numa-nodes", {"numa_dist": "10,20;20,10"}),
]


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("first", range(len(FAULTS)))
def test_the_first_of_several_faults_is_reported(
    nodes: FakeNodes,
    capsys: pytest.CaptureFixture[str],
    first: int,
    dry_run: bool,
) -> None:
    text, _ = FAULTS[first]
    given: dict[str, Any] = {"nodes": ["mgs:m", "mds:s1:1", "client:c1"]}
    for _, options in FAULTS[first:]:
        given.update(options)
    if taken := given.pop("taken", None):
        VMInfo(name=taken, ip="192.0.2.9").save()
    before = _files()
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(
            _args(**{"os": "rocky9", "dry_run": dry_run, **given})
        )
    out, err = capsys.readouterr()
    assert text in err
    assert err.count("error:") == 1 and out == ""
    assert _files() == before and not nodes.specs


@pytest.mark.parametrize(
    ("specs", "options", "text"),
    [
        (["mgs:m", "oss:o:1"], {}, "at least one node with mds role"),
        (["mds:s:1"], {}, "at least one node with mgs role"),
        (["mgs+mds:a:1", "mgs:b"], {}, "can only have one MGS node"),
        (
            ["mgs+mds+oss:s1:1:2"],
            {"ost_pi": "512", "failover": {"s2": "s1"}},
            "--ost-pi cannot be used with --failover",
        ),
        (
            ["mgs+mds:s1:1", "oss:o1:1"],
            {"ost_pi": "mixed"},
            "o1: --ost-pi mixed requires at least two OSTs",
        ),
    ],
)
def test_refused_node_specs(
    nodes: FakeNodes,
    capsys: pytest.CaptureFixture[str],
    specs: list[str],
    options: dict[str, Any],
    text: str,
) -> None:
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args(nodes=specs, **options))
    assert text in capsys.readouterr().err
    assert _files() == ["overlays", "sockets"] and not nodes.specs


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_record_nobody_can_read_is_not_replaced(
    nodes: FakeNodes, capsys: pytest.CaptureFixture[str], dry_run: bool
) -> None:
    _record().write_text("{")
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args(dry_run=dry_run))
    assert capsys.readouterr().err == "error: cluster 'cx' already exists\n"
    assert _record().read_text() == "{" and not nodes.specs


def test_a_record_that_goes_while_it_is_read_is_no_obstacle(
    nodes: FakeNodes, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(name: str) -> ClusterInfo:
        _record().unlink()
        raise vm_state.ClusterNotFound(name)

    ClusterInfo("cx", [{"name": "old"}]).save()
    with monkeypatch.context() as m:
        m.setattr(ClusterInfo, "load", staticmethod(gone))
        vm_cluster.cmd_cluster_create(_args())
    assert [n["name"] for n in ClusterInfo.load("cx").nodes] == ["s1", "c1"]


def test_whpx_refuses_shared_memory_it_lacks(
    nodes: FakeNodes,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def check(args: argparse.Namespace, nics: list[Any]) -> None:
        vm_cluster.die(f"no {args.shmrdma} here")

    monkeypatch.setattr(vm_cluster.whpx_create, "backend_for", lambda _a: "w")
    monkeypatch.setattr(
        vm_cluster.whpx_create, "check_disk_options", lambda *_a: None
    )
    monkeypatch.setattr(vm_cluster.whpx_create, "check_shared", check)
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args(shmrdma="auto", owner_id=""))
    assert capsys.readouterr().err == "error: no auto here\n"
    assert not nodes.specs


def test_a_dry_run_shows_the_placement_and_writes_nothing(
    nodes: FakeNodes,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_a: object, **_kw: object) -> None:
        raise AssertionError("a dry run went on")

    monkeypatch.setattr(vm_cluster, "_preflight_hosts", fail)
    monkeypatch.setattr(vm_create, "create_nodes", fail)
    vm_cluster.cmd_cluster_create(
        _args(
            dry_run=True,
            nic=["tcp:lan=eth9"],
            node_hosts={"c1": "h1"},
            cluster_subnet="10.8.0.0/24",
        )
    )
    out = capsys.readouterr().out
    plan, _, placement = out.partition("Placement:\n")
    assert plan.endswith("Re-run without --dry-run to create it.\n")
    assert placement == (
        "  s1                   on this host; nics: -"
        "; cluster address 10.8.0.1\n"
        "  c1                   on h1; nics: -; cluster address 10.8.0.2\n"
    )
    assert _files() == ["overlays", "sockets"]


# -- on a simulated host -------------------------------------------------


class Cluster:
    """`ltvm cluster create cx` on a simulated host, h1 beside it."""

    def __init__(self, host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
        self.host = host
        self.there = OtherHost(monkeypatch)
        # What happens to a node, by its name, when its guest should be up.
        self.up: dict[str, Callable[[VMInfo], object]] = {}
        self.stuck: set[str] = set()  # nodes that will not go
        self.destroyed: list[str] = []
        boot, destroy = vm_create._finish_boot, vm_create._destroy

        def finish_boot(vm: VMInfo, **kw: Any) -> None:
            boot(vm, **kw)
            self.up.get(vm.name, lambda _vm: None)(vm)

        def undo(names: list[str]) -> None:
            self.destroyed += names
            if self.stuck.intersection(names):
                raise CommandError("it is stuck")
            destroy(names)

        monkeypatch.setattr(vm_create, "_finish_boot", finish_boot)
        monkeypatch.setattr(vm_create, "_destroy", undo)

    def create(self, *words: str) -> int:
        return self.host.ltvm(
            *("cluster", "create", "cx", "--target", "rocky9"),
            *("--owner", "me", *words),
        )

    def left(self) -> set[str]:
        """What there is of any VM or cluster, by file name."""
        host = self.host
        there = {
            p.name
            for d in (host.sockets, host.overlays)
            for p in d.rglob("*")
            if p.is_file()
            and not p.name.endswith((".lock", ".log.failed"))
            and not p.name.startswith(".")
            and not p.parent.parent.name.startswith(".saved-boots-")
        }
        return there | {q.vm for q in host.procs.values()} | set(self.there.vms)


@pytest.fixture
def cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Cluster:
    # It has an eth9, with a port for each VM.
    monkeypatch.setattr(host_nics, "_lan_problem", lambda _nic: "")
    monkeypatch.setattr(
        host_nics,
        "take_port",
        lambda *_a: (os.open(os.devnull, 0), os.open(os.devnull, 0)),
    )
    return Cluster(make_host(LINUX, tmp_path / "h", monkeypatch), monkeypatch)


def _die(why: str) -> Callable[[VMInfo], object]:
    return lambda _vm: vm_cluster.die(why)


@pytest.mark.parametrize(
    ("overcommit", "mem", "fits"),
    [
        (1.0, 1500, True),
        (1.0, 1501, False),
        # More than the 3000 MiB budget, within twice it.
        (2.0, 3000, True),
        # Each node is over the budget.
        (2.0, 3001, False),
    ],
)
def test_memory_is_checked_once_and_before_the_first_node(
    cluster: Cluster,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    overcommit: float,
    mem: int,
    fits: bool,
) -> None:
    _host_memory(monkeypatch, 3000, overcommit)
    monkeypatch.setattr(admission, "_memory_shortfall", _memory_shortfall)
    rc = cluster.create(*SPECS, "--mem", str(mem), "--wait", "600")
    assert (rc == 0) == fits
    assert {q.vm for q in cluster.host.procs.values()} == (
        {"s1", "c1"} if fits else set()
    )
    if not fits:
        err = capsys.readouterr().err
        assert "not enough host memory to start VM 's1' and 1 more" in err
        assert f"(s1 {mem}, c1 {mem})" in err
        assert cluster.left() == set() and cluster.destroyed == []


# -- a node that does not come up ----------------------------------------


def test_a_failed_node_undoes_the_cluster(
    cluster: Cluster, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its partner and the others are still waited for."""
    cluster.up = {"c1": _die("c1 did not boot")}
    assert cluster.create(*SPECS, "--failover", "s2=s1") == 1
    out, err = capsys.readouterr()
    assert "  s1: up\n" in out and "  s2: up\n" in out
    assert "c1: up" not in out
    assert err.startswith("destroying the cluster's nodes...\n")
    assert err.endswith("\nerror: c1 did not boot\n")
    # A partner goes before its primary.
    assert cluster.destroyed == ["s2", "c1", "s1"]
    assert cluster.left() == set()


def test_all_that_failed_is_reported(
    cluster: Cluster, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_fork(_vm: VMInfo) -> None:
        raise OSError("no fork")

    cluster.up = {"s1": no_fork, "c1": _die("no kernel")}
    assert cluster.create(*SPECS, "--json") == 1
    _, error = split_json_error(capsys.readouterr().err)
    assert error == "s1: no fork\nc1: no kernel"
    assert cluster.left() == set()


def test_a_node_that_will_not_go_keeps_no_other(
    cluster: Cluster, capsys: pytest.CaptureFixture[str]
) -> None:
    cluster.up = {"c1": _die("no")}
    cluster.stuck = {"c1"}
    assert cluster.create(*SPECS) == 1
    assert cluster.destroyed == ["c1", "s1"]
    err = capsys.readouterr().err
    assert "warning: c1 is left behind: it is stuck\n" in err
    assert cluster.left() == {"c1.info", "c1.qcow2"}


# -- nodes that share a boot ---------------------------------------------


@pytest.fixture
def forking(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A host that forks; returns the nodes of a cluster that does."""
    monkeypatch.setattr(vm_create.sys, "platform", "linux")
    monkeypatch.setattr(suite_fork, "host_arch", lambda: "x86_64")
    monkeypatch.setattr(suite_fork, "host_problem", lambda: None)
    return [*SPECS, "client:c2"]


def _qemus(events: list[str]) -> list[str]:
    """The names of the QEMUs that were started, "+" after one that got its
    state from another."""
    found = []
    for i, line in enumerate(events):
        if line == "QEMU":
            end = next(
                n for n, e in enumerate(events[i + 1 :]) if e[:2] != "  "
            )
            argv = [e.strip() for e in events[i + 1 : i + 1 + end]]
            name = argv[argv.index("-name") + 1]
            found.append(name + "+" * ("-incoming" in argv))
    return found


def _forks(*names: str) -> dict[str, bool]:
    return {n: VMInfo.load(n).cluster_fork for n in names}


def _saved(host: Host) -> list[Path]:
    """The directories of boots, saved or half saved."""
    return [p for p in host.overlays.glob(".saved-boots-*/*") if p.is_dir()]


def test_nodes_alike_boot_once(
    cluster: Cluster, forking: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cluster.create(*forking) == 0
    took = _qemus(cluster.host.take())
    # The kinds are in no particular order.
    assert took[:2] == ["s1", "c1"]
    assert sorted(took[2:]) == ["c1+", "c2+", "s1+"]
    err = capsys.readouterr().err
    assert "  s1: saving its boot, for the next VMs like it\n" in err
    assert "  c1: saving its boot, for c2 and the next VMs like it\n" in err
    assert _forks("s1", "c1", "c2") == dict.fromkeys(("s1", "c1", "c2"), True)
    assert len(_saved(cluster.host)) == 2


def _create(host: Host, name: str, *words: str) -> list[str]:
    """Create a VM; the QEMUs it took."""
    host.take()
    argv = ("create", name, "--target", "rocky9", "--owner", "me", *words)
    assert host.ltvm(*argv) == 0
    return _qemus(host.take())


def test_the_next_vm_of_a_kind_does_not_boot(
    cluster: Cluster, forking: list[str]
) -> None:
    host = cluster.host
    assert _create(host, "v1") == ["v1", "v1+"]
    assert _create(host, "v2") == ["v2+"]
    assert _create(host, "v3", "--no-fork") == ["v3"]
    assert _create(host, "v4", "--mem", "4096") == ["v4", "v4+"]
    assert _forks("v1", "v2", "v3") == {"v1": True, "v2": True, "v3": False}
    # No node of a cluster has timewarp's kernel arguments.
    assert cluster.create(*SPECS) == 0


def test_a_fetch_saves_the_boot_of_the_default_vm(
    cluster: Cluster, forking: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    host = cluster.host
    vm_create.save_default_boot("rocky9")
    assert (
        "Saving a boot of rocky9, for the next VMs" in capsys.readouterr().out
    )
    name = f"saved-boot-{os.getpid()}"
    assert _qemus(host.take()) == [name, f"{name}+"]
    # Nothing of the VM that it took is left.
    assert [f for f in _files() if f.startswith(name)] == []
    assert len(_saved(host)) == 1
    vm_create.save_default_boot("rocky9")
    assert _qemus(host.take()) == [] and capsys.readouterr().out == ""
    assert _create(host, "v1") == ["v1+"]


def test_a_fetch_says_why_it_saves_no_boot(
    cluster: Cluster,
    forking: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def said() -> str:
        vm_create.save_default_boot("rocky9")
        assert _qemus(cluster.host.take()) == []
        err: str = capsys.readouterr().err
        return err

    def full(*_a: object, **_kw: object) -> None:
        vm_create.die("not enough free host memory\n  requested: 2048 MiB")

    told = "No boot of rocky9 is saved, so the first VM will boot: "
    with monkeypatch.context() as mp:
        mp.setattr(vm_create, "room_for", full)
        assert said() == f"{told}not enough free host memory\n"
    with monkeypatch.context() as mp:
        mp.setattr(suite_fork, "host_problem", lambda: "no KVM")
        assert said() == f"{told}no KVM\n"
    # Nothing there forks, so nothing is missing.
    monkeypatch.setattr(suite_fork, "host_arch", lambda: "aarch64")
    assert said() == ""


def test_what_a_killed_create_half_saved_goes(
    cluster: Cluster, forking: list[str]
) -> None:
    _create(cluster.host, "v1")
    (whole,) = _saved(cluster.host)
    half = whole.rename(whole.with_name(f".new-{whole.name}-x"))
    assert _create(cluster.host, "v2") == ["v2", "v2+"]
    assert _saved(cluster.host) == [whole] and not half.exists()


def test_a_vm_boots_when_its_boot_cannot_be_saved(
    cluster: Cluster,
    forking: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def freeze(vm: VMInfo, _path: Path, _ram: Path) -> None:
        raise RuntimeError("no channel")

    monkeypatch.setattr(vm_fork, "freeze_node", freeze)
    assert _create(cluster.host, "v1") == ["v1", "v1"]
    assert (
        "v1: its boot is not saved: v1: no channel" in capsys.readouterr().err
    )
    assert _forks("v1") == {"v1": False}
    assert _saved(cluster.host) == []


def test_a_vm_boots_when_its_saved_boot_does_not_start(
    cluster: Cluster,
    forking: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _create(cluster.host, "v1") == ["v1", "v1+"]

    def fork(_groups: object, _wait: int) -> None:
        raise RuntimeError("no state")

    with monkeypatch.context() as mp:
        mp.setattr(vm_fork, "fork_nodes", fork)
        assert _create(cluster.host, "v2") == ["v2"]
    assert "no state; booting instead\n" in capsys.readouterr().err
    assert _forks("v1", "v2") == {"v1": True, "v2": False}
    # Nor is it there for the next one.
    assert _create(cluster.host, "v3") == ["v3", "v3+"]


def _no_fork(_groups: object, _wait: int) -> None:
    raise RuntimeError("no state")


def test_a_vm_that_boots_after_all_waits_for_the_room_of_a_boot(
    cluster: Cluster,
    forking: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    host = cluster.host
    _create(host, "v1")
    asked: list[bool] = []
    room_for = vm_create.room_for

    def room(
        vms: list[VMInfo], *args: Any, **kw: Any
    ) -> contextlib.AbstractContextManager[None]:
        (vm,) = vms
        asked.append(vm.resumes)
        if vm.name == "v3" and not vm.resumes:
            vm_create.die("not enough free host memory")
        return room_for(vms, *args, **kw)

    monkeypatch.setattr(vm_create, "room_for", room)
    with monkeypatch.context() as mp:
        mp.setattr(vm_fork, "fork_nodes", _no_fork)
        assert _create(host, "v2") == ["v2"]
        assert asked == [True, False]
        assert host.ltvm("create", "v3", "--target", "rocky9") != 0
    assert "not enough free host memory" in capsys.readouterr().err
    assert not [f for f in _files() if f.startswith("v3")]


def test_the_room_of_a_resumed_vm_is_not_that_of_a_boot() -> None:
    vm = VMInfo("v1", "192.0.2.1", resumes=True)
    with launch_hold.reserve([vm]):
        assert admission.reserved([vm])
        assert not admission.reserved([replace(vm, resumes=False)])


def test_a_vm_destroyed_meanwhile_does_not_come_back(
    cluster: Cluster,
    forking: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    host = cluster.host
    _create(host, "v1")

    def fork(_groups: object, _wait: int) -> None:
        VMInfo.load("v2").info_path.unlink()
        raise RuntimeError("its overlay is gone")

    monkeypatch.setattr(vm_fork, "fork_nodes", fork)
    assert host.ltvm("create", "v2", "--target", "rocky9") != 0
    assert "v2 was destroyed meanwhile" in capsys.readouterr().err
    assert not VMInfo("v2", "").info_path.exists()
    assert len(_saved(host)) == 1


def test_the_root_disk_of_a_vm_made_meanwhile_is_left_alone(
    cluster: Cluster,
    forking: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    host = cluster.host
    publish = saved_boot.Boot.publish

    def saved(boot: saved_boot.Boot, store: saved_boot.Store) -> None:
        publish(boot, store)
        theirs = VMInfo.load("v1")
        theirs.created += 1
        theirs.save()
        theirs.overlay_path.write_text("theirs")

    monkeypatch.setattr(saved_boot.Boot, "publish", saved)
    assert host.ltvm("create", "v1", "--target", "rocky9") != 0
    assert "v1 was destroyed meanwhile" in capsys.readouterr().err
    assert VMInfo.load("v1").overlay_path.read_text() == "theirs"
    assert _qemus(host.take()) == ["v1"]


def test_an_interrupt_keeps_the_saved_boot(
    cluster: Cluster, forking: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    host = cluster.host
    _create(host, "v1")
    killed = threading.Event()

    def finish_boot(vm: VMInfo, **_kw: object) -> None:
        signal.pthread_kill(threading.main_thread().ident or 0, signal.SIGINT)
        killed.wait(10)
        _die("its QEMU is gone")(vm)

    undo = vm_create._undo

    def undoing(*args: Any) -> None:
        killed.set()
        undo(*args)

    monkeypatch.setattr(vm_create, "_finish_boot", finish_boot)
    monkeypatch.setattr(vm_create, "_undo", undoing)
    with pytest.raises(KeyboardInterrupt):
        host.ltvm("create", "v2", "--target", "rocky9")
    assert len(_saved(host)) == 1


def test_a_restarted_vm_has_the_clock_of_any_other(
    cluster: Cluster, forking: list[str]
) -> None:
    def clocks() -> list[bool]:
        return ["kvm-clock" in e for e in host.take() if "console=" in e]

    host = cluster.host
    host.take()
    assert host.ltvm("create", "v1", "--target", "rocky9") == 0
    assert clocks() == [True, True]
    assert host.ltvm("stop", "v1") == 0 and host.ltvm("start", "v1") == 0
    assert clocks() == [False]


def test_an_image_may_go_while_a_create_waits_for_disk_room(
    cluster: Cluster, forking: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    picked = vm_create._pick
    old = Path(VMInfo.load(_create(cluster.host, "v1")[0]).image)
    gone = old.with_name("gone.ext4")
    gone.write_bytes(old.read_bytes())
    waited = False

    def pick(args: argparse.Namespace, vm: VMInfo) -> None:
        picked(args, vm)
        if not waited:
            vm.image = str(gone)

    def take_disk(*_a: object) -> bool:
        nonlocal waited
        waited = True
        gone.unlink()
        return True

    monkeypatch.setattr(vm_create, "_pick", pick)
    monkeypatch.setattr(vm_create, "_take_disk", take_disk)
    assert _create(cluster.host, "v2") == ["v2+"]


def test_no_artifact_is_locked_while_another_create_saves(
    cluster: Cluster, forking: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    host = cluster.host
    _create(host, "v1")
    (boot,) = _saved(host)
    kept = boot.rename(boot.with_name("kept"))
    store = saved_boot.Store()
    saving = store.lock(boot.name, fcntl.LOCK_EX)
    assert saving is not None
    picking = vm_create._picking
    locked = False

    @contextlib.contextmanager
    def pick(specs: list[argparse.Namespace]) -> Iterator[None]:
        nonlocal locked
        with picking(specs):
            locked = True
            yield
        locked = False

    def sleep(seconds: float) -> None:
        if kept.exists():
            assert not locked
            kept.rename(boot)
            saving.close()
        waited(seconds)

    waited = vm_create.time.sleep
    monkeypatch.setattr(vm_create, "_picking", pick)
    monkeypatch.setattr(vm_create.time, "sleep", sleep)
    assert _create(host, "v2") == ["v2+"]


@pytest.mark.parametrize("dropped", [True, False])
def test_sudo_saves_a_boot_as_the_user_or_not_at_all(
    cluster: Cluster,
    forking: list[str],
    monkeypatch: pytest.MonkeyPatch,
    dropped: bool,
) -> None:
    uid = os.geteuid()
    monkeypatch.setattr(vm_create.os, "geteuid", lambda: 0)

    def drop() -> bool:
        if dropped:
            monkeypatch.setattr(vm_create.os, "geteuid", lambda: uid)
        return dropped

    monkeypatch.setattr(rootless, "drop_to_sudo_user", drop)
    vm_create.save_default_boot("rocky9")
    assert len(_saved(cluster.host)) == int(dropped)


def test_a_saved_boot_whose_vm_does_not_come_up_goes(
    cluster: Cluster, forking: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    host = cluster.host
    _create(host, "v1")
    with monkeypatch.context() as mp:
        mp.setattr(
            vm_create, "_finish_boot", lambda vm, **_kw: _die("no ssh")(vm)
        )
        assert host.ltvm("create", "v2", "--target", "rocky9") != 0
    assert _saved(host) == []


def test_a_cache_that_is_not_ours_is_not_used(
    cluster: Cluster,
    forking: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    host = cluster.host
    _create(host, "v1")
    (boot,) = _saved(host)
    uid = os.geteuid()
    theirs = boot.parent.with_name(f".saved-boots-{uid + 1}")
    boot.parent.rename(theirs)
    monkeypatch.setattr(saved_boot.os, "geteuid", lambda: uid + 1)
    monkeypatch.setattr(rootless, "ready", lambda: True)
    assert _create(host, "v2") == ["v2"]
    assert f"{theirs} belongs to another user" in capsys.readouterr().err


def test_a_cluster_without_forks_boots_each_node(
    cluster: Cluster, forking: list[str]
) -> None:
    assert cluster.create(*forking, "--no-fork") == 0
    assert _qemus(cluster.host.take()) == ["s1", "c1", "c2"]
    assert _saved(cluster.host) == []


def test_a_failover_pair_boots_and_the_others_fork(
    cluster: Cluster, forking: list[str]
) -> None:
    assert cluster.create(*forking, "--failover", "s2=s1") == 0
    assert _forks("s1", "s2", "c1", "c2") == {
        "s1": False,
        "s2": False,
        "c1": True,
        "c2": True,
    }


def test_a_failed_fork_leaves_no_node(
    cluster: Cluster, forking: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster.up = {"c2": _die("no")}
    assert cluster.create(*forking) == 1
    assert capsys.readouterr().err.endswith("error: c2: no\n")
    assert cluster.left() == set()
    assert all((d / saved_boot.MANIFEST).exists() for d in _saved(cluster.host))


PLAIN = VMInfo("c1", "", os_id="rocky9", mem=2048, vcpus=2)


@pytest.mark.parametrize(
    "own",
    [
        {"nics": ["tcp"]},
        {"numa_nodes": 2},
        {"host_node": 0},
        {"arch": "aarch64"},
        {"nvme_sizes": [1 << 30]},
        {"ost_pi": "512"},
        {"shmrdma": "auto"},
        {"p2pmem": "64M"},
        {"backend": "whpx"},
        {"kdump": True},
        {"share_disks": True},
        {"disks_from": "c1"},
        {"fork_ram": "/ram"},
    ],
    ids=lambda o: next(iter(o)),
)
def test_a_vm_always_boots_with(
    forking: list[str], monkeypatch: pytest.MonkeyPatch, own: dict[str, Any]
) -> None:
    monkeypatch.setattr(rootless, "ready", lambda: True)
    monkeypatch.setattr(host_dump, "kdump_wanted", lambda vm: bool(vm.kdump))
    assert vm_create._forkable([PLAIN, replace(PLAIN, **own)]) == [PLAIN]


@pytest.mark.parametrize(
    ("own", "same"),
    [
        ({"name": "c2", "ip": "192.0.2.9", "mac": "52:54", "tap": "t2"}, True),
        ({"owner_id": "you", "creator": "you", "created": 5.0}, True),
        ({"mdt_disks": 1, "ost_disks": 1}, True),  # two disks, as below
        ({"timewarp": "on"}, True),
        ({"ost_disks": 1}, False),
        ({"kernel_args": "quiet"}, False),
        ({"mem": 4096}, False),
        ({"vcpus": 4}, False),
        ({"disk_size": 1 << 30}, False),
        ({"root_size": 1 << 30}, False),
        ({"os_id": "rocky10"}, False),
        ({"variant": "selinux"}, False),
        ({"guest_reclaim": False}, False),
        ({"init_on_free": False}, False),
        ({"no_ksm": True}, False),  # not init_on_free, by default
        ({"disk_cache": "none"}, False),
    ],
    ids=lambda o: next(iter(o)) if isinstance(o, dict) else "",
)
def test_vms_of_a_kind_differ_only_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    own: dict[str, Any],
    same: bool,
) -> None:
    for name in ("image", "vmlinuz"):
        (tmp_path / name).touch()
    monkeypatch.setattr(saved_boot, "_host", dict)
    monkeypatch.setattr(guest_reclaim, "is_macos", lambda: False)
    monkeypatch.setattr(guest_reclaim, "_ksm_may_run", lambda: True)
    monkeypatch.setattr(guest_reclaim, "_modinfo", lambda _vm: None)
    monkeypatch.setattr(
        qemu_run, "qemu_binary_for_arch", lambda _a: str(tmp_path / "image")
    )
    monkeypatch.setattr(
        qemu_run,
        "accel_options",
        lambda *_a: SimpleNamespace(machine="q35", cpu="host", args=[]),
    )
    vm = replace(
        PLAIN,
        image=str(tmp_path / "image"),
        kernel=str(tmp_path / "vmlinuz"),
        mdt_disks=0,
        ost_disks=2,
    )
    other = replace(vm, **own)
    assert (saved_boot.key_of(other) == saved_boot.key_of(vm)) == same


# -- once the nodes are up -----------------------------------------------


def test_a_node_replaced_meanwhile_is_left_alone(
    cluster: Cluster, capsys: pytest.CaptureFixture[str]
) -> None:
    def replaced(vm: VMInfo) -> None:
        replace(vm, creation_id="another").save()

    cluster.up = {"c1": replaced}
    assert cluster.create(*SPECS) == 1
    assert "c1" in capsys.readouterr().err
    assert cluster.destroyed == ["s1"]
    assert VMInfo.load("c1").creation_id == "another"
    assert not any(name.startswith(("s1", "cx")) for name in cluster.left())


def test_a_cluster_of_the_same_name_made_meanwhile_keeps_its_record(
    cluster: Cluster, capsys: pytest.CaptureFixture[str]
) -> None:
    cluster.up = {
        "c1": lambda _vm: ClusterInfo("cx", [{"name": "other"}]).save()
    }
    assert cluster.create(*SPECS) == 1
    assert "cluster 'cx' already exists" in capsys.readouterr().err
    assert cluster.left() == {"cx.cluster"}
    assert ClusterInfo.load("cx").nodes == [{"name": "other"}]


@pytest.mark.parametrize("stuck", [False, True])
def test_the_record_stays_while_a_node_does(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch, stuck: bool
) -> None:
    def fail(*_a: object) -> list[str]:
        assert _record().exists()
        raise RuntimeError("ssh is gone")

    monkeypatch.setattr(vm_cluster, "_distribute_cluster_hosts", fail)
    cluster.stuck = {"c1"} if stuck else set()
    assert cluster.create(*SPECS) == 1
    assert cluster.destroyed == ["c1", "s1"]
    assert ("cx.cluster" in cluster.left()) == stuck


def test_a_cluster_that_took_its_name_since_stays(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    def replaced(*_a: object) -> list[str]:
        ClusterInfo("cx", [{"name": "other"}]).save()
        raise KeyboardInterrupt

    monkeypatch.setattr(vm_cluster, "_distribute_cluster_hosts", replaced)
    with pytest.raises(KeyboardInterrupt):
        cluster.create(*SPECS)
    assert cluster.left() == {"cx.cluster"}
    assert ClusterInfo.load("cx").nodes == [{"name": "other"}]


def test_a_node_without_etc_hosts_is_only_warned_about(
    nodes: FakeNodes,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        vm_cluster, "_distribute_cluster_hosts", lambda *_a: ["c1"]
    )
    vm_cluster.cmd_cluster_create(_args())
    out, err = capsys.readouterr()
    assert "Warning: /etc/hosts not written on c1; those nodes" in err
    assert "=== Cluster 'cx' created ===" in out
    assert _record().exists()


def test_an_mgt_disk_is_made_and_recorded(nodes: FakeNodes) -> None:
    vm_cluster.cmd_cluster_create(_args(mgt_disk=True))
    assert nodes.specs["s1"].mdt_disks == 2
    s1, c1 = ClusterInfo.load("cx").nodes
    assert s1["mdt_disks"] == 1 and s1["mgt_disk"] is True
    assert "mgt_disk" not in c1


# -- nodes on other hosts ------------------------------------------------


SPREAD = (
    *("--nic", "tcp:lan=eth9", "--node-host", "c1=h1"),
    *("--cluster-subnet", "10.8.0.0/20"),
)


def test_nodes_on_two_hosts_are_joined(
    cluster: Cluster,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    joined: list[Any] = []

    def join(nodes: list[ClusterNode], prefix: int) -> None:
        assert _record().exists()
        joined.append(([(n.name, n.host, n.addr) for n in nodes], prefix))

    monkeypatch.setattr(vm_cluster, "_join_hosts_network", join)
    assert cluster.create(*SPECS, *SPREAD, "--wait", "60") == 0
    assert joined == [([("s1", "", "10.8.0.1"), ("c1", "h1", "10.8.0.2")], 20)]
    s1, c1 = ClusterInfo.load("cx").nodes
    assert "host" not in s1 and s1["addr"] == "10.8.0.1"
    assert c1["host"] == "h1" and c1["ip"] == "192.0.2.40~h1"
    (argv,) = cluster.there.created
    assert argv[:2] == ["create", "c1"] and argv[-2] == "--wait"
    assert 0 < int(argv[-1]) <= 60
    # What the other host says is of that node.
    assert "  c1: creating\n" in capsys.readouterr().out


def test_a_node_that_fails_there_undoes_the_cluster(
    cluster: Cluster, capsys: pytest.CaptureFixture[str]
) -> None:
    cluster.there.says = "error: no room\n"
    assert cluster.create(*SPECS, *SPREAD) == 1
    assert capsys.readouterr().err.endswith("error: c1 on h1: no room\n")
    assert cluster.destroyed == ["s1"]
    assert cluster.left() == set()


@pytest.mark.parametrize(
    "why",
    [
        remote_host.RemoteHostError("no usable record"),
        ValueError("not an address"),
        OSError("disk full"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_a_record_that_cannot_be_copied_undoes_the_cluster(
    cluster: Cluster, capsys: pytest.CaptureFixture[str], why: Exception
) -> None:
    cluster.there.fault = why
    assert cluster.create(*SPECS, *SPREAD) == 1
    assert f"error: c1: {why}\n" in capsys.readouterr().err
    assert cluster.left() == set()


def test_a_name_taken_on_another_host_meanwhile_is_left_alone(
    cluster: Cluster, capsys: pytest.CaptureFixture[str]
) -> None:
    def raced(_vm: VMInfo) -> None:
        VMInfo(name="c1", ip="192.0.2.50~h2", remote_host="h2").save()

    cluster.up = {"s1": raced}
    assert cluster.create(*SPECS, *SPREAD) == 1
    assert "error: c1 already exists\n" in capsys.readouterr().err
    assert VMInfo.load("c1").remote_host == "h2"
    assert cluster.left() == {"c1.info"}


# -- interrupts ----------------------------------------------------------


class Steps:
    """Interrupts a create at the n-th thing it does to the host.  A
    SIGHUP comes with the end of the terminal, which takes no output then."""

    def __init__(self, host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("stdout", "stderr"):
            monkeypatch.setattr(sys, name, self)
        self.gone = False
        self.seen = 0
        self.stop_at = 0
        self.sig = signal.SIGINT
        note = host.note

        def noted(line: str) -> None:
            note(line)
            if not line.startswith("  "):  # the rest of a QEMU's argv
                self.step()

        def step_after(save: Callable[[Any], None]) -> Callable[[Any], None]:
            return lambda record: (save(record), self.step())[1]

        monkeypatch.setattr(host, "note", noted)
        for record in (VMInfo, ClusterInfo):
            monkeypatch.setattr(record, "save", step_after(record.save))

    def step(self) -> None:
        if not interrupts._handling:
            return
        self.seen += 1
        if self.seen == self.stop_at:
            self.gone = self.sig == signal.SIGHUP
            signal.raise_signal(self.sig)

    def write(self, text: str) -> int:
        if self.gone:
            raise OSError(errno.EIO, "Input/output error")
        return len(text)

    def flush(self) -> None:
        pass


CREATES: dict[str, tuple[str, ...]] = {
    "vm": ("create", "v1", "--mdt-disks", "1"),
    "cluster": ("cluster", "create", "cx", *SPECS, "--failover", "s2=s1"),
    "forked": ("cluster", "create", "cx", *SPECS, "client:c2"),
    "two-hosts": ("cluster", "create", "cx", *SPECS, *SPREAD),
}


@pytest.mark.parametrize("what", CREATES)
def test_an_interrupt_at_any_step_leaves_nothing(
    cluster: Cluster,
    forking: list[str],
    monkeypatch: pytest.MonkeyPatch,
    what: str,
) -> None:
    monkeypatch.setattr(vm_cluster, "_join_hosts_network", lambda *_a: None)
    monkeypatch.setattr(
        vm_cluster, "_distribute_cluster_hosts", lambda *_a: steps.step() or []
    )
    command = (*CREATES[what], "--target", "rocky9", "--owner", "me")
    steps = Steps(cluster.host, monkeypatch)
    before = ("create", "other", "--target", "rocky9", "--owner", "me")
    assert cluster.host.ltvm(*before) == 0
    others = cluster.left()
    pid = cluster.host.next_pid
    for stop_at in range(1, 1000):
        cluster.host.next_pid = pid  # or they meet other's threads
        steps.seen, steps.stop_at, steps.gone = 0, stop_at, False
        steps.sig = interrupts.SIGNALS[stop_at % len(interrupts.SIGNALS)]
        try:
            rc = cluster.host.ltvm(*command)
        except KeyboardInterrupt:
            assert cluster.left() == others, stop_at
            assert not list(cluster.host.overlays.glob(".saved-boots-*/.new-*"))
            continue
        assert rc == 0 and steps.seen < stop_at
        break
    assert stop_at > 8 and cluster.left() > others


def test_an_interrupt_after_an_error_leaves_nothing(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As when the terminal closes while a node says that it is up."""

    def failed(_vm: VMInfo) -> None:
        raise OSError(errno.EIO, "Input/output error")

    def write(text: str) -> int:
        if text.startswith("destroying"):
            signal.raise_signal(signal.SIGTERM)
        return len(text)

    cluster.up = {"s1": failed}
    stderr = SimpleNamespace(write=write, flush=lambda: None)
    monkeypatch.setattr(sys, "stderr", stderr)
    with contextlib.suppress(KeyboardInterrupt):
        assert cluster.create(*SPECS) == 1
    assert cluster.left() == set()


# -- what it says --------------------------------------------------------


def test_the_header_names_what_the_nodes_boot(
    nodes: FakeNodes, capsys: pytest.CaptureFixture[str]
) -> None:
    vm_cluster.cmd_cluster_create(
        _args(
            nodes=["mgs+mds:s1:1", "client:c1", "client:c2", "client:c3"],
            os="rocky9",
            arch="x86_64",
            kernel="5.14-rhel9.7",
            variant="selinux",
            node_targets=[None, "rocky10", None, None],
            node_kernels=[None, None, "5.14-rhel9.5", None],
            node_variants=[None, None, None, "base"],
            failover={"s2": "s1"},
        )
    )
    out = capsys.readouterr().out
    header, _, rest = out.partition("    Creating 5 nodes in parallel...\n")
    assert header == (
        "=== Creating cluster 'cx' ===\n"
        "    Target: rocky9 arch=x86_64\n"
        "    Kernel: 5.14-rhel9.7\n"
        "    Variant: selinux\n"
        "    Target: rocky10 for c1\n"
        "    Kernel: 5.14-rhel9.5 for c2\n"
        "    Variant: base for c3\n"
    )
    _, _, report = rest.partition("\n=== Cluster 'cx' created ===\n")
    assert report == (
        "  owner: me\n"
        "  s1                   192.0.2.30         mgs+mds\n"
        "  c1                   192.0.2.31         client\n"
        "  c2                   192.0.2.32         client\n"
        "  c3                   192.0.2.33         client\n"
        "  s2                   192.0.2.34         failover of s1\n"
        "\nNext: ltvm cluster deploy cx --build /path/to/lustre-release"
        " [--mount]\n"
        "  or, with no tree: ltvm cluster deploy cx --image-lustre [--mount]\n"
    )


@pytest.mark.parametrize("mount", [False, True])
def test_the_images_lustre_is_set_up_last(
    nodes: FakeNodes, capsys: pytest.CaptureFixture[str], mount: bool
) -> None:
    with patch.object(vm_cluster, "cmd_cluster_deploy") as deploy:
        vm_cluster.cmd_cluster_create(_args(image_lustre=True, mount=mount))
    (args,) = deploy.call_args.args
    assert vars(args) == {"name": "cx", "image_lustre": True, "mount": mount}
    assert _record().exists()
    assert "Next:" not in capsys.readouterr().out
