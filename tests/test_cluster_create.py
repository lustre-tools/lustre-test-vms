"""`ltvm cluster create`, driven with its children faked.

Each node's `ltvm create` and `ltvm destroy` is answered here by its
argv, so the order of the steps, what a failure undoes and what it
leaves alone are those of the real command.
"""

from __future__ import annotations

import argparse
import contextlib
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ltvm_pkg import (
    admission,
    disk_floor,
    host_dump,
    host_memory,
    remote_host,
    suite_fork,
    vm_cluster,
    vm_fork,
    vm_state,
)
from ltvm_pkg.vm_state import ClusterInfo, ClusterNode, VMInfo

SPECS = ["mgs+mds:s1:1", "client:c1"]


def _opt(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


class Children:
    """The nodes' `ltvm create` and `ltvm destroy`, and what they did."""

    def __init__(self) -> None:
        self.events: list[str] = []
        # A node whose create fails, or raises, having written its record.
        self.fails: dict[str, int | Exception] = {}
        self.stuck: set[str] = set()  # nodes that will not go
        self.ids: set[str] = set()
        self.boots: dict[str, Path] = {}

    def create(
        self, cmd: list[str], name: str, **_kw: Any
    ) -> subprocess.CompletedProcess[str]:
        creation_id = _opt(cmd, "--creation-id")
        self.ids.add(creation_id)
        for word in cmd:
            if word.startswith(f"{vm_fork.CLUSTER_BOOT}="):
                self.boots[name] = Path(word.partition("=")[2])
                assert self.boots[name].is_dir()
        VMInfo(name=name, ip="192.0.2.30", creation_id=creation_id).save()
        self.events.append(f"create {name}")
        fault = self.fails.get(name, 0)
        if isinstance(fault, Exception):
            raise fault
        text = f"{name} did not boot\n" if fault else ""
        return subprocess.CompletedProcess(cmd, fault, text, "")

    def destroy(
        self, cmd: list[str], **_kw: Any
    ) -> subprocess.CompletedProcess[str]:
        assert "destroy" in cmd, cmd
        name = _opt(cmd, "destroy")
        assert {_opt(cmd, "--if-creation-id")} == self.ids
        assert not any(boot.exists() for boot in self.boots.values())
        self.events.append(f"destroy {name}")
        if name in self.stuck:
            return subprocess.CompletedProcess(cmd, 1, "", "it is stuck")
        record = vm_state.SOCKETS / f"{name}.info"
        if record.exists() and VMInfo.load(name).creation_id in self.ids:
            record.unlink()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    @property
    def created(self) -> set[str]:
        return {e.split()[1] for e in self.events if e.startswith("create")}

    @property
    def destroyed(self) -> list[str]:
        return [e.split()[1] for e in self.events if e.startswith("destroy")]


@pytest.fixture
def children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Children]:
    fake = Children()
    for name in ("sockets", "overlays"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path / "sockets")
    monkeypatch.setattr(vm_cluster, "SOCKETS", tmp_path / "sockets")
    monkeypatch.setattr(vm_state, "OVERLAYS", tmp_path / "overlays")
    monkeypatch.setattr(vm_cluster, "_run_prefixed", fake.create)
    monkeypatch.setattr(vm_cluster.subprocess, "run", fake.destroy)
    monkeypatch.setattr(vm_cluster, "_distribute_cluster_hosts", _told([]))
    monkeypatch.setattr(vm_cluster, "_preflight_hosts", lambda *_a: None)
    _host_memory(monkeypatch, 1 << 20)
    yield fake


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


def _told(failed: list[str]) -> Callable[..., list[str]]:
    return lambda *_a: failed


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
    children: Children,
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
    assert _files() == before and not children.events


@pytest.mark.parametrize(
    ("nodes", "options", "text"),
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
    children: Children,
    capsys: pytest.CaptureFixture[str],
    nodes: list[str],
    options: dict[str, Any],
    text: str,
) -> None:
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args(nodes=nodes, **options))
    assert text in capsys.readouterr().err
    assert _files() == ["overlays", "sockets"] and not children.events


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_record_nobody_can_read_is_not_replaced(
    children: Children, capsys: pytest.CaptureFixture[str], dry_run: bool
) -> None:
    _record().write_text("{")
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args(dry_run=dry_run))
    assert capsys.readouterr().err == "error: cluster 'cx' already exists\n"
    assert _record().read_text() == "{" and not children.events


def test_a_record_that_goes_while_it_is_read_is_no_obstacle(
    children: Children, monkeypatch: pytest.MonkeyPatch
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
    children: Children,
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
    assert not children.events


def test_a_dry_run_shows_the_placement_and_writes_nothing(
    children: Children,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_a: object, **_kw: object) -> None:
        raise AssertionError("a dry run went on")

    for name in ("_preflight_hosts", "_node_memory", "room_for"):
        monkeypatch.setattr(vm_cluster, name, fail)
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
    children: Children,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    overcommit: float,
    mem: int,
    fits: bool,
) -> None:
    _host_memory(monkeypatch, 3000, overcommit)
    if fits:
        vm_cluster.cmd_cluster_create(_args(mem=mem))
        assert children.created == {"s1", "c1"}
        return
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args(mem=mem, wait=600))
    err = capsys.readouterr().err
    assert "not enough host memory to start VM 's1' and 1 more" in err
    assert f"(s1 {mem}, c1 {mem})" in err
    assert not children.events and not _record().exists()


# -- a node that does not come up ----------------------------------------


def test_a_failed_node_undoes_the_cluster(
    children: Children, capsys: pytest.CaptureFixture[str]
) -> None:
    children.fails = {"c1": 3}
    with pytest.raises(SystemExit) as e:
        vm_cluster.cmd_cluster_create(_args(failover={"s2": "s1"}))
    out, err = capsys.readouterr()
    assert e.value.code == 1
    assert "\n--- c1: FAILED (rc=3) ---\nc1 did not boot\n" in out
    assert "  s1: up\n" in out
    assert "failover partner(s)" not in out
    assert err == (
        "error: vm create failed for: c1\ndestroying the cluster's nodes...\n"
    )
    # A partner that was never made is still asked to go, and first.
    assert children.created == {"s1", "c1"}
    assert children.destroyed == ["s2", "s1", "c1"]
    assert not _record().exists()


def test_an_error_in_one_create_does_not_abandon_the_others(
    children: Children, capsys: pytest.CaptureFixture[str]
) -> None:
    children.fails = {"s1": OSError("no fork")}
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args())
    out, err = capsys.readouterr()
    assert "--- s1: FAILED (rc=-1) ---\nexception: OSError: no fork" in out
    assert "  c1: up\n" in out
    assert "vm create failed for: s1\n" in err
    assert children.created == {"s1", "c1"}
    assert children.destroyed == ["s1", "c1"]


def test_a_failed_partner_undoes_the_primaries_too(
    children: Children, capsys: pytest.CaptureFixture[str]
) -> None:
    children.fails = {"s2": 1}
    children.stuck = {"s2"}
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args(failover={"s2": "s1"}))
    out, err = capsys.readouterr()
    assert "    Creating 1 failover partner(s)...\n" in out
    assert children.events[2:] == [
        "create s2",
        "destroy s2",
        "destroy s1",
        "destroy c1",
    ]
    assert "failed to destroy VM 's2' during cleanup: it is stuck" in err


# -- nodes that share a boot ---------------------------------------------


@pytest.fixture
def forking(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A host that forks; returns the options of a cluster that does."""
    monkeypatch.setattr(vm_cluster.sys, "platform", "linux")
    monkeypatch.setattr(vm_cluster, "_sudo_prefix", lambda: [])
    monkeypatch.setattr(vm_cluster, "_node_arch", lambda *_a: "x86_64")
    monkeypatch.setattr(suite_fork, "host_arch", lambda: "x86_64")
    monkeypatch.setattr(suite_fork, "host_problem", lambda: None)
    monkeypatch.setattr(host_dump, "kdump_wanted", lambda _vm: False)
    monkeypatch.setattr(
        vm_cluster,
        "_node_memory",
        lambda nodes, *_a, **_kw: {n.name: 2048 for n in nodes},
    )
    monkeypatch.setattr(
        vm_cluster, "room_for", lambda *_a: contextlib.nullcontext()
    )
    monkeypatch.setattr(disk_floor, "create_shortfall", lambda *_a, **_kw: None)
    return {"nodes": ["mgs+mds:s1:1", "client:c1", "client:c2"]}


def test_a_failed_fork_leaves_no_boot_and_no_node(
    children: Children, forking: dict[str, Any]
) -> None:
    children.fails = {"c2": 1}
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args(**forking))
    # Children.destroy asserts that the boot went before the first node.
    assert set(children.boots) == {"c1", "c2"}
    assert len(set(children.boots.values())) == 1
    assert children.destroyed == ["s1", "c1", "c2"]
    assert not list(vm_state.OVERLAYS.iterdir())


def test_an_interrupt_among_forks_leaves_no_boot_and_no_node(
    children: Children,
    forking: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def interrupted(futures: Any) -> Any:
        yield next(iter(futures))
        raise KeyboardInterrupt

    monkeypatch.setattr(vm_cluster, "as_completed", interrupted)
    with pytest.raises(KeyboardInterrupt):
        vm_cluster.cmd_cluster_create(_args(**forking))
    out, err = capsys.readouterr()
    assert out.count(": up\n") == 1
    assert err == "\ninterrupted\ndestroying the cluster's nodes...\n"
    assert set(children.boots) == {"c1", "c2"}
    assert children.destroyed == ["s1", "c1", "c2"]
    assert not _record().exists()


@pytest.mark.parametrize(
    "option",
    [
        {"kernel_args": "quiet"},
        {"nic": ["tcp"]},
        {"numa_nodes": 2},
        {"variant": "selinux"},
        {"os": "rocky10"},
        {"failover": {"s2": "s1"}},
        {"node_kernels": [None, "5.14-rhel9.5", None]},
        {"node_variants": [None, None, "selinux"]},
        {"node_nvme": ["c1=1G"]},
    ],
    ids=lambda o: next(iter(o)),
)
def test_nodes_boot_alone_with(
    children: Children, forking: dict[str, Any], option: dict[str, Any]
) -> None:
    vm_cluster.cmd_cluster_create(_args(**forking, **option))
    assert children.boots == {}


# -- once the nodes are up -----------------------------------------------


def test_a_node_replaced_meanwhile_is_left_alone(
    children: Children,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create = children.create

    def replaced(cmd: list[str], name: str, **kw: Any) -> Any:
        done = create(cmd, name, **kw)
        if name == "c1":
            VMInfo(name=name, ip="192.0.2.31", creation_id="another").save()
        return done

    monkeypatch.setattr(vm_cluster, "_run_prefixed", replaced)
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args())
    err = capsys.readouterr().err
    assert "c1 was replaced during cluster creation" in err
    assert children.destroyed == ["s1", "c1"]
    assert VMInfo.load("c1").creation_id == "another"
    assert not (vm_state.SOCKETS / "s1.info").exists()
    assert not _record().exists()


def test_a_cluster_of_the_same_name_made_meanwhile_keeps_its_record(
    children: Children,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create = children.create

    def raced(cmd: list[str], name: str, **kw: Any) -> Any:
        ClusterInfo("cx", [{"name": "other"}]).save()
        return create(cmd, name, **kw)

    monkeypatch.setattr(vm_cluster, "_run_prefixed", raced)
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args())
    assert "cluster 'cx' already exists" in capsys.readouterr().err
    assert children.destroyed == ["s1", "c1"]
    assert ClusterInfo.load("cx").nodes == [{"name": "other"}]


@pytest.mark.parametrize("stuck", [False, True])
def test_the_record_stays_while_a_node_does(
    children: Children, monkeypatch: pytest.MonkeyPatch, stuck: bool
) -> None:
    def fail(*_a: object) -> list[str]:
        assert _record().exists()
        raise RuntimeError("ssh is gone")

    monkeypatch.setattr(vm_cluster, "_distribute_cluster_hosts", fail)
    children.stuck = {"c1"} if stuck else set()
    with pytest.raises(RuntimeError, match="ssh is gone"):
        vm_cluster.cmd_cluster_create(_args())
    assert children.destroyed == ["s1", "c1"]
    assert _record().exists() == stuck


def test_a_node_without_etc_hosts_is_only_warned_about(
    children: Children,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(vm_cluster, "_distribute_cluster_hosts", _told(["c1"]))
    vm_cluster.cmd_cluster_create(_args())
    out, err = capsys.readouterr()
    assert "Warning: /etc/hosts not written on c1; those nodes" in err
    assert "=== Cluster 'cx' created ===" in out
    assert _record().exists() and children.destroyed == []


def test_an_mgt_disk_is_made_and_recorded(children: Children) -> None:
    argvs: dict[str, list[str]] = {}
    create = children.create

    def seen(cmd: list[str], name: str, **kw: Any) -> Any:
        argvs[name] = cmd
        return create(cmd, name, **kw)

    with patch.object(vm_cluster, "_run_prefixed", seen):
        vm_cluster.cmd_cluster_create(_args(mgt_disk=True))
    assert _opt(argvs["s1"], "--mdt-disks") == "2"
    s1, c1 = ClusterInfo.load("cx").nodes
    assert s1["mdt_disks"] == 1 and s1["mgt_disk"] is True
    assert "mgt_disk" not in c1


# -- nodes on other hosts ------------------------------------------------


@pytest.fixture
def mirrored(
    children: Children, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Exception]:
    """h1, which c1 runs on; returns the faults of copying a record."""
    faults: dict[str, Exception] = {}

    def mirror(host: str, name: str) -> None:
        if name in faults:
            raise faults[name]
        (creation_id,) = children.ids
        VMInfo(
            name=name,
            ip=remote_host.join("192.0.2.40", host),
            remote_host=host,
            creation_id=creation_id,
        ).save()

    def create(
        cmd: list[str], name: str, **kw: Any
    ) -> subprocess.CompletedProcess[str]:
        done = made(cmd, name, **kw)
        if kw["tied"]:
            (vm_state.SOCKETS / f"{name}.info").unlink()
        return done

    made = children.create
    monkeypatch.setattr(remote_host, "mirror_record", mirror)
    # The words of the command, which ssh gets as one string.
    monkeypatch.setattr(
        remote_host, "host_ltvm_argv", lambda _h, argv, **_kw: list(argv)
    )
    monkeypatch.setattr(vm_cluster, "_run_prefixed", create)
    return faults


SPREAD: dict[str, Any] = {
    "nic": ["tcp:lan=eth9"],
    "node_hosts": {"c1": "h1"},
    "cluster_subnet": "10.8.0.0/20",
}


def test_nodes_on_two_hosts_are_joined(
    mirrored: dict[str, Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    joined: list[Any] = []

    def join(nodes: list[ClusterNode], prefix: int) -> None:
        assert _record().exists()
        joined.append(([(n.name, n.host, n.addr) for n in nodes], prefix))

    monkeypatch.setattr(vm_cluster, "_join_hosts_network", join)
    vm_cluster.cmd_cluster_create(_args(**SPREAD))
    assert joined == [([("s1", "", "10.8.0.1"), ("c1", "h1", "10.8.0.2")], 20)]
    s1, c1 = ClusterInfo.load("cx").nodes
    assert "host" not in s1 and s1["addr"] == "10.8.0.1"
    assert c1["host"] == "h1" and c1["ip"] == "192.0.2.40~h1"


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
    children: Children,
    mirrored: dict[str, Exception],
    capsys: pytest.CaptureFixture[str],
    why: Exception,
) -> None:
    mirrored["c1"] = why
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args(**SPREAD))
    assert f"error: c1: {why}\n" in capsys.readouterr().err
    assert children.destroyed == ["s1", "c1"]
    assert not _record().exists()


def test_a_name_taken_on_another_host_meanwhile_is_left_alone(
    children: Children,
    mirrored: dict[str, Exception],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create = vm_cluster._run_prefixed

    def raced(cmd: list[str], name: str, **kw: Any) -> Any:
        done = create(cmd, name, **kw)
        if name == "c1":
            VMInfo(name="c1", ip="192.0.2.50~h2", remote_host="h2").save()
        return done

    monkeypatch.setattr(vm_cluster, "_run_prefixed", raced)
    with pytest.raises(SystemExit):
        vm_cluster.cmd_cluster_create(_args(**SPREAD))
    assert "error: c1 already exists\n" in capsys.readouterr().err
    assert children.destroyed == ["s1", "c1"]
    assert VMInfo.load("c1").remote_host == "h2"


# -- what it says --------------------------------------------------------


def test_the_header_names_what_the_nodes_boot(
    children: Children, capsys: pytest.CaptureFixture[str]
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
    header, _, rest = out.partition("    Creating 4 nodes in parallel...\n")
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
        "  c1                   192.0.2.30         client\n"
        "  c2                   192.0.2.30         client\n"
        "  c3                   192.0.2.30         client\n"
        "  s2                   192.0.2.30         failover of s1\n"
        "\nNext: ltvm cluster deploy cx --build /path/to/lustre-release"
        " [--mount]\n"
        "  or, with no tree: ltvm cluster deploy cx --image-lustre [--mount]\n"
    )


@pytest.mark.parametrize("mount", [False, True])
def test_the_images_lustre_is_set_up_last(
    children: Children, capsys: pytest.CaptureFixture[str], mount: bool
) -> None:
    with patch.object(vm_cluster, "_deploy_image_lustre") as deploy:
        vm_cluster.cmd_cluster_create(_args(image_lustre=True, mount=mount))
    (args,) = deploy.call_args.args
    assert vars(args) == {"name": "cx", "image_lustre": True, "mount": mount}
    assert _record().exists()
    assert "Next:" not in capsys.readouterr().out
