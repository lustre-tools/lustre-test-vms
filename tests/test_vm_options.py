"""The options of a new VM, from `ltvm cluster create`'s command line to
the `ltvm create` that makes each node.

An option that one layer forgets raises nothing: the node is made
without it.  So these run the real parser and command and look at the
argv of the nodes' own creates.

The last tests hold vm_options.py's table against what is made from it,
for options that do not exist yet.
"""

from __future__ import annotations

import argparse
import functools
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import fields
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from ltvm_pkg import remote_host, vm_cluster, whpx, whpx_create
from ltvm_pkg.cli import cluster as cli_cluster
from ltvm_pkg.vm_options import CLUSTER_WHITEOUTS, OPTIONS, Option, VMOptions
from ltvm_pkg.vm_state import VMInfo
from tests.test_cluster_create import Children, children  # noqa: F401
from tests.test_parser_coverage import ltvm


class Case(NamedTuple):
    """An option as `cluster create` takes it, the words it gives a
    node's `ltvm create`, and the words there without it."""

    given: list[str]
    child: list[str]
    without: list[str] = []
    # Goes with another, or against one listed before it.
    alone: bool = False


# In the order a node's create has them.  The node is a client with two
# OSTs: some options reach only the one or the other.
CASES = [
    Case(["--vcpus", "3"], ["--vcpus", "3"], ["--vcpus", "2"]),
    Case([], [], ["--require-new", "--creation-id", "ID"]),
    Case(["--mem", "3072"], ["--mem", "3072"]),
    Case(["--target", "rocky8"], ["--target", "rocky8"]),
    Case(["--arch", "x86_64"], ["--arch", "x86_64"]),
    Case(["--kernel", "5.14-rhel9.5"], ["--kernel", "5.14-rhel9.5"]),
    Case(["--variant", "selinux"], ["--variant", "selinux"]),
    Case(["--variant", "base"], [], alone=True),
    Case(["--disk-size", "2G"], ["--disk-size", "2G"]),
    Case(["--root-size", "20G"], ["--root-size", "20G"]),
    Case(["--owner", "me"], ["--owner-id", "me"], ["--owner-id", "env"]),
    Case([], [], ["--mdt-disks", "0", "--ost-disks", "2"]),
    Case(
        ["-N", "tcp:speed=0", "--nic", "softroce"],
        ["--nic", "tcp:speed=0", "--nic", "softroce"],
    ),
    Case(["--ost-pi", "512"], ["--ost-pi", "512"]),
    Case(
        ["--client-nvme", "2048M", "--client-nvme", "512M"],
        ["--nvme", "2G", "--nvme", "512M"],
    ),
    Case(["--disk-floor", "1G"], ["--disk-floor", "1G"]),
    Case(["--disk-dir", "/usr/"], ["--disk-dir", "/usr"]),
    Case(["--disk-cache", "writeback"], ["--disk-cache", "writeback"]),
    Case(["--disk-prealloc"], ["--disk-prealloc=falloc"]),
    Case(["--disk-prealloc=full"], ["--disk-prealloc=full"], alone=True),
    Case(["--kernel-args", " -a b=1 "], ["--kernel-args=-a b=1"]),
    Case(["--disable-nesting"], ["--disable-nesting"], alone=True),
    Case(["--nesting"], ["--nesting"]),
    Case(["--no-ksm"], ["--no-ksm"]),
    Case(["--backend", "whpx"], ["--backend", "whpx"]),
    Case(["--backend", "native"], [], alone=True),
    Case(["--numa-nodes", "2"], ["--numa-nodes", "2"]),
    Case(
        ["--numa-nodes", "2", "--numa-dist", "10,20; 21,10"],
        ["--numa-nodes", "2", "--numa-dist=10,20;21,10"],
        alone=True,
    ),
    Case(["--shmrdma"], ["--shmrdma=auto"]),
    Case(["--shmrdma", "/run/s"], ["--shmrdma=/run/s"], alone=True),
    Case(["--host-node", "0"], ["--host-node", "0"]),
    Case(["--host-node", "-2"], [], alone=True),
    Case(["--pin"], ["--pin"]),
    Case(["--no-pin"], ["--no-pin"], alone=True),
    Case(["--l3-bind"], ["--l3-bind"], alone=True),
    Case(["--no-l3-bind"], ["--no-l3-bind"]),
    Case(["--page-reporting"], ["--page-reporting"]),
    Case(["--no-page-reporting"], ["--no-page-reporting"], alone=True),
    Case(["--guest-reclaim"], ["--guest-reclaim"], alone=True),
    Case(["--no-guest-reclaim"], ["--no-guest-reclaim"]),
    Case(["--init-on-free"], ["--init-on-free"], alone=True),
    Case(["--no-init-on-free"], ["--no-init-on-free"]),
    Case(["--kdump"], ["--kdump"]),
    Case(["--no-kdump"], ["--no-kdump"], alone=True),
    Case(["--p2pmem", "64M"], ["--p2pmem", "64M"]),
    Case(["--eth0-speed", "none"], ["--eth0-speed", "0"]),
    Case(["--wait", "60"], ["--wait", "60"]),
]

GIVEN = [case for case in CASES if case.given]
TOGETHER = [option for option in GIVEN if not option.alone]

Create = Callable[..., dict[str, list[str]]]


@pytest.fixture
def create(
    children: Children,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Create:
    """`ltvm cluster create cx` with some more words: what each node's
    `ltvm create` was given, by node name."""
    argvs: dict[str, list[str]] = {}

    def child(
        cmd: list[str], name: str, **kw: Any
    ) -> subprocess.CompletedProcess[str]:
        words = cmd[cmd.index("create") :]
        assert words[:2] == ["create", name]
        assert name not in argvs
        argvs[name] = words[2:]
        argvs[name][argvs[name].index("--creation-id") + 1] = "ID"
        return children.create(cmd, name, **kw)

    def refuse_nothing(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setenv("LTVM_OWNER_ID", "env")
    monkeypatch.setattr(vm_cluster, "_run_prefixed", child)
    monkeypatch.setattr(cli_cluster, "_cluster_privileges", refuse_nothing)
    # What this host has room for, and can do, is not the subject.
    monkeypatch.setattr(vm_cluster, "_node_memory", lambda *_a, **_kw: {})
    monkeypatch.setattr(vm_cluster, "host_node_problem", refuse_nothing)
    monkeypatch.setattr(vm_cluster, "shared_numa_problem", refuse_nothing)
    monkeypatch.setattr(vm_cluster.shmrdma_req, "refusal", refuse_nothing)
    for check in ("disk_problem", "platform_problem", "shared_create_problem"):
        monkeypatch.setattr(whpx, check, refuse_nothing)
    monkeypatch.setattr(whpx_create, "disk_room", lambda *_a: {})
    monkeypatch.setattr(whpx_create, "cluster_memory", refuse_nothing)
    monkeypatch.setattr(remote_host, "mirror_record", refuse_nothing)

    def run(*words: str) -> dict[str, list[str]]:
        argvs.clear()
        args = ltvm.parse_cli(
            ltvm.build_parser(), ["cluster", "create", "cx", *words]
        )
        assert args.func(args) == 0
        return argvs

    return run


def _words(given: list[Case]) -> list[str]:
    return [
        word
        for case in CASES
        for word in (case.child if case in given else case.without)
    ]


NODES = ["mgs+mds:s1:1", "oss+client:n1:2"]


@pytest.mark.parametrize("case", GIVEN, ids=lambda c: "=".join(c.given))
def test_an_option_reaches_the_nodes(create: Create, case: Case) -> None:
    assert create(*NODES, *case.given)["n1"] == _words([case])


@pytest.mark.parametrize("order", [1, -1])
def test_options_reach_the_nodes_together(create: Create, order: int) -> None:
    given = [word for c in TOGETHER[::order] for word in c.given]
    assert create(*NODES, *given)["n1"] == _words(TOGETHER)


# -- what one node gets and another does not -----------------------------


def test_p2pmem_is_for_clients_and_ost_pi_for_osts(create: Create) -> None:
    argvs = create(
        "mgs+mds:s1:1", "oss:o1:2", "client:c1", "--p2pmem=64M", "--ost-pi=512"
    )
    assert {n: "--p2pmem" in argv for n, argv in argvs.items()} == {
        "s1": False,
        "o1": False,
        "c1": True,
    }
    assert {n: "--ost-pi" in argv for n, argv in argvs.items()} == {
        "s1": False,
        "o1": True,
        "c1": False,
    }


FAILOVER = [
    *("mgs+mds:s1:2", "client:c1", "--failover", "p1=s1", "--owner=me"),
    *("--disk-dir=/usr", "--disk-cache=none", "--disk-prealloc"),
    *("--disk-size=1G", "--disk-floor=1G"),
]
SHARED = ["--disk-dir", "/usr", "--disk-cache", "none"]
SHARED += ["--disk-prealloc=falloc"]
HEAD = ["--vcpus", "2", "--require-new", "--creation-id", "ID"]
HEAD += ["--disk-size", "1G", "--owner-id", "me", "--mdt-disks"]


def test_a_partner_attaches_its_primarys_disks(create: Create) -> None:
    floor = ["--disk-floor", "1G"]
    assert create(*FAILOVER) == {
        "s1": [*HEAD, "2", "--ost-disks", "0", "--share-disks"]
        + [*floor, *SHARED],
        "c1": [*HEAD, "0", "--ost-disks", "0", *floor, *SHARED],
        "p1": [*HEAD, "0", "--ost-disks", "0", "--disks-from", "s1", *floor],
    }


def test_a_partners_own_nvme_takes_the_disk_options(create: Create) -> None:
    assert create(*FAILOVER, "--node-nvme", "p1=1G")["p1"] == [
        *(*HEAD, "0", "--ost-disks", "0", "--nvme", "1G"),
        *("--disks-from", "s1", "--disk-floor", "1G", *SHARED),
    ]


def test_a_node_of_another_target(create: Create) -> None:
    """The cluster's kernel and variant are names in its own target."""
    argvs = create(
        *("rocky9", "mgs+mds:s1:1", "client:c1", "client:c2", "client:c3"),
        *("--kernel=5.14-rhel9.5", "--variant=selinux", "--mem=3072"),
        *("--node-target", "c1=rocky10", "--node-variant", "c2=base"),
        *("--node-target", "c3=rocky8", "--node-variant", "c3=selinux"),
    )
    boots = {
        n: argv[argv.index("--mem") + 2 : argv.index("--owner-id")]
        for n, argv in argvs.items()
    }
    kernel = ["--kernel", "5.14-rhel9.5"]
    assert boots == {
        "s1": ["--target", "rocky9", *kernel, "--variant", "selinux"],
        "c1": ["--target", "rocky10"],
        "c2": ["--target", "rocky9", *kernel],
        "c3": ["--target", "rocky8", "--variant", "selinux"],
    }


def test_a_nodes_own_nics_follow_the_clusters(create: Create) -> None:
    argvs = create(*NODES, "--nic=softroce", "--node-nic", "n1=tcp:speed=0")
    nics = {
        n: [w for w in a if ":" in w or w == "softroce"]
        for n, a in argvs.items()
    }
    assert nics == {"s1": ["softroce"], "n1": ["softroce", "tcp:speed=0"]}


def test_a_node_on_another_host_gets_the_same_words(
    create: Create, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ssh(host: str, argv: list[str], **_kw: Any) -> list[str]:
        return ["ssh", host, *argv]

    monkeypatch.setattr(remote_host, "host_ltvm_argv", ssh)
    # shmrdma is memory that hosts do not share.
    every = [c for c in TOGETHER if c.given != ["--shmrdma"]]
    given = [word for c in every for word in c.given]
    assert create(*NODES, *given, "--host=h1")["n1"] == _words(every)


# -- The table ---------------------------------------------------------

PASSED = [option for option in OPTIONS if option.passed]
_parser = functools.cache(ltvm.build_parser)


def _parsed(*words: str) -> VMOptions:
    args = ltvm.parse_cli(_parser(), list(words))
    if words[0] == "create":
        assert ltvm._reconcile_target_args(args) is None
    return VMOptions.from_args(args)


def _options(*command: str) -> dict[str, argparse.Action]:
    parser = _parser()
    for word in command:
        (sub,) = (
            a
            for a in parser._actions
            if isinstance(a, argparse._SubParsersAction)
        )
        parser = sub.choices[word]
    actions = {a.dest: a for a in parser._actions if a.option_strings}
    if target := actions.pop(ltvm._TARGET_FLAG_DEST, None):
        actions["target"] = target
    return actions


def _samples(option: Option) -> list[Any]:
    """Values of *option* other than its default."""
    if option.spelling == "switch":
        return [True]
    if option.spelling == "tristate":
        return [True, False]
    if option.type is uuid.UUID:
        return [str(uuid.UUID(int=7))]
    text = "-x y" if option.spelling == "joined" else "x y"
    words = option.choices or (["7"] if option.type else [text])
    values = [option.type(w) if option.type else w for w in words]
    return [(*values, *values)] if option.spelling == "repeat" else values


def test_both_creates_take_every_option_or_say_why_not() -> None:
    create, cluster = _options("create"), _options("cluster", "create")
    names = {option.name for option in OPTIONS}
    assert not names - create.keys()
    assert names - cluster.keys() == CLUSTER_WHITEOUTS.keys()
    # An option declared beside the table is one a cluster would lack.
    assert create.keys() - names == {"help", "json", "verbose", "no_update"}


def test_every_option_passed_on_has_a_field() -> None:
    assert [f.name for f in fields(VMOptions)] == [o.name for o in PASSED]


def test_the_defaults_are_the_parsers() -> None:
    assert _parsed("create", "x") == VMOptions()
    assert _parsed("cluster", "create", "x", "client:c") == VMOptions()


@pytest.mark.parametrize("option", PASSED, ids=lambda option: option.name)
def test_argv_parses_to_the_same_options(option: Option) -> None:
    cluster = ("cluster", "create", "x", "client:c")
    for value in _samples(option):
        given = VMOptions(**{option.name: value})
        assert given != VMOptions()
        assert _parsed("create", "x", *given.argv()) == given
        assert _parsed(*cluster, *given.argv(cluster=True)) == (
            VMOptions() if option.name in CLUSTER_WHITEOUTS else given
        )


@pytest.mark.parametrize("last", [0, -1])
def test_a_vm_keeps_its_options(
    last: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the record on disk, too."""
    monkeypatch.setattr("ltvm_pkg.vm_state.SOCKETS", tmp_path)
    given = VMOptions(**{o.name: _samples(o)[last] for o in PASSED})
    VMInfo(name="x", ip="192.0.2.1", **given.info_fields()).save()
    vm = VMInfo.load("x")
    got = {name: getattr(vm, name) for name in given.info_fields()}
    assert got == given.info_fields()
