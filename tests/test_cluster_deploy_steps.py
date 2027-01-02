"""`ltvm cluster deploy`, driven with its builds and its nodes faked.

The records, the claims and the locks are real, in the test's own
directories, so the order of the steps, what each of them holds and what
a failure leaves behind are those of the real command.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import (
    e2fsprogs,
    lustre_build,
    lustre_deploy,
    setup_source,
    staging_sources,
    target_config,
    vm_claim,
    vm_cluster,
    vm_fork,
    vm_state,
    zfs_build,
)
from ltvm_pkg.cli.util import run_handler
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests import fake_deploy
from tests.test_staging_lock import _lock_state

K9, K10 = "5.14-rhel9.7", "6.12-rhel10.2"
# m2 is m's failover partner, and the client runs another target.
NODES: list[dict[str, Any]] = [
    {"name": "m", "roles": ["mgs", "mds"], "mdt_disks": 1},
    {"name": "m2", "roles": ["failover"], "failover_for": "m"},
    {"name": "o", "roles": ["oss"], "ost_disks": 2},
    {"name": "c", "roles": ["client"]},
]


class Host:
    """What the deploy does to the host and its nodes, in order."""

    def __init__(self, root: Path, mp: pytest.MonkeyPatch) -> None:
        self.root = root
        self.tree = root / "tree"
        self.artifacts = root / "artifacts"
        self.builds: list[list[str]] = []
        self.shipped: dict[str, dict[str, Any]] = {}
        self.fails: dict[str, Any] = {}  # an event, and its rc or exception
        self.at: dict[str, Callable[[], object]] = {}  # done at an event
        self.meta: dict[str, Any] = {}
        self.fresh = False
        self.stale_scripts = True
        self.refresh_error: str | None = None
        self.fetched: Path | None = None  # what is sent, if not the tree's
        self._events: list[str] = []
        self._mutex = threading.Lock()

        for name in ("sockets", "artifacts", "tree/lustre", "tree/lnet"):
            (root / name).mkdir(parents=True)
        (self.tree / "configure.ac").touch()
        mp.setattr(vm_state, "SOCKETS", root / "sockets")
        mp.setattr(vm_cluster, "SOCKETS", root / "sockets")
        mp.setattr(target_config, "ARTIFACTS_DIR", self.artifacts)
        mp.delenv("SUDO_USER", raising=False)
        mp.delenv("LTVM_FORK_DEPLOY_STAMP", raising=False)
        for n in NODES:
            self.vm(n["name"])
        ClusterInfo("cx", [dict(n) for n in NODES]).save()

        self._run = subprocess.run
        mp.setattr(subprocess, "run", self._build)
        mp.setattr(vm_cluster, "_ltvm", lambda: ["ltvm"])
        mp.setattr("ltvm_pkg.cli._gate_lustre_validation", self._gate)
        mp.setattr(lustre_deploy, "deploy_to_vm", self._deploy)
        mp.setattr(e2fsprogs, "install", self._e2fsprogs)
        mp.setattr(vm_cluster, "probe_mgs_lnet", self._probe)
        mp.setattr(vm_cluster, "_distribute_cluster_hosts", self._hosts)
        mp.setattr(vm_cluster, "_write_cluster_local_sh", self._local_sh)
        mp.setattr(lustre_deploy, "staging_is_fresh", self._is_fresh)
        mp.setattr(lustre_deploy, "refresh_staged_sources", self._refresh)
        mp.setattr(staging_sources, "needs_refresh", self._needs_refresh)
        mp.setattr(lustre_deploy, "version_warning", lambda tree: None)
        for module in (lustre_build, lustre_deploy):
            mp.setattr(module, "read_staging_meta", lambda s: self.meta)
        mp.setattr(zfs_build, "find_zfs_staging", self._find_zfs)
        mp.setattr(zfs_build, "source_label", lambda tree: "src")
        real_save = ClusterInfo.save

        def save(cluster: ClusterInfo, **kw: Any) -> None:
            self._event("record")
            real_save(cluster, **kw)

        mp.setattr(ClusterInfo, "save", save)

    def deploy(self, **kw: Any) -> None:
        args = {"name": "cx", "lustre_source": str(self.tree), "mount": False}
        handler = vm_cluster.cmd_cluster_deploy
        given = argparse.Namespace(**{**args, **kw})
        if rc := run_handler(handler, given, kw.get("json", False)):
            raise SystemExit(rc)

    @staticmethod
    def vm(name: str, **kw: Any) -> None:
        target, kernel = ("rocky10", K10) if name == "c" else ("rocky9", K9)
        given = {
            "name": name,
            "ip": f"192.0.2.{ord(name[-1])}",
            "os_id": target,
            "arch": "x86_64",
            "kernel": f"/a/kernels/{kernel}/vmlinuz",
            "kver": f"{kernel}-booted",
            **kw,
        }
        VMInfo(**given).save()

    def staging(self, target: str, kernel: str, variant: str = "base") -> Path:
        return lustre_build.staging_path(
            self.tree, target, arch="x86_64", kernel=kernel, variant=variant
        )

    def built(self) -> list[str]:
        return [b[b.index("lustre") + 1] for b in self.builds]

    def events(self) -> list[str]:
        """The events, each with the locks held at it, those of nodes
        that are served at the same time as one."""
        out: list[str] = []
        for event in self._events:
            what = re.sub(r"^(deploy|local\.sh) [\w-]+", r"\1 nodes", event)
            if what != event and out and out[-1] == what:
                continue
            out.append(what)
        return out

    def held(self) -> list[str]:
        """The locks that another process would find taken."""
        # One look at a time: each takes the locks that it finds free.
        with self._mutex:
            files = {
                f"node {p.name[1:].removesuffix('.deploy')}": p
                for p in sorted(vm_claim.CLAIMS_DIR.glob(".*.deploy"))
            }
            for p in sorted(self.tree.glob(".ltvm-staging/*/*/.*.lock")):
                kind = "turn" if p.name.endswith(".build.lock") else "staging"
                files[f"{p.parts[-3]} {kind}"] = p
            for p in sorted(self.artifacts.glob(".use-*.lock")):
                files[f"{p.name.split('-')[1]} artifacts"] = p
            states = {k: _lock_state(p, p) for k, p in files.items()}
        return [
            k if s == "exclusive" else f"{k} ({s})"
            for k, s in states.items()
            if s != "free"
        ]

    def _event(self, name: str) -> Any:
        """Note the event; return its return code, or raise its fault."""
        self._events.append(f"{name}: {', '.join(self.held()) or '-'}")
        if name in self.at:
            self.at[name]()
        fault = self.fails.get(name, 0)
        if isinstance(fault, BaseException):
            raise fault
        return fault

    def _gate(self, tc: Any, tree: Path, **kw: Any) -> None:
        assert tree == self.tree
        self._event(f"gate {tc.name}")

    def _build(self, cmd: list[str], **kw: Any) -> Any:
        if "ltvm" not in cmd:  # find, git
            return self._run(cmd, **kw)
        at = cmd.index("ltvm")
        assert cmd[at + 1 : at + 3] == ["build", "lustre"]
        assert kw.keys() == {"stdout"}
        self.builds.append(cmd)
        fake_deploy.build(cmd)
        if "--zfs" in cmd:
            self.meta["zfs_version"] = "2.4.4"
        return SimpleNamespace(returncode=self._event(f"build {cmd[at + 3]}"))

    def _deploy(
        self, vm: VMInfo, staging: Path, *, os_family: str, **kw: Any
    ) -> dict[str, Any]:
        if kernel := Path(vm.kernel).parent.name:
            tree = self.staging(vm.os_id, kernel, vm.variant)
            assert staging == (self.fetched or tree)
        assert os_family == "rhel"
        self.shipped[vm.name] = kw
        if self._event(f"deploy {vm.name}"):
            raise RuntimeError(f"{vm.name} says no")
        return {}

    def _e2fsprogs(self, vm: VMInfo, source: str) -> str:
        self.shipped[vm.name]["e2fsprogs"] = source
        return "1.47.4"

    def _probe(self, _cluster: ClusterInfo, ip_family: str) -> Any:
        self._event(f"probe {ip_family}")
        return vm_cluster.ClusterLnet("tcp", "192.0.2.109@tcp")

    def _hosts(self, *_a: Any) -> list[str]:
        self._event("hosts")
        return []

    def _local_sh(self, name: str, *_a: Any) -> tuple[str, int, str]:
        return name, self._event(f"local.sh {name}"), f"{name} says no"

    def _is_fresh(self, staging: Path, *_a: Any, **_kw: Any) -> bool:
        self._event("check")
        return self.fresh and (staging / ".ltvm-staging-stamp").is_file()

    def _needs_refresh(self, *_a: Any) -> bool:
        self._event("compare")
        return self.stale_scripts

    def _refresh(self, staging: Path, *_a: Any, **_kw: Any) -> str | None:
        self._event(f"refresh {staging.parts[-3]}")
        return self.refresh_error

    def _find_zfs(self, tc: Any, *_a: Any, **_kw: Any) -> Path:
        self._event(f"zfs {tc.name}")
        return self.root / f"zfs-{tc.name}"


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    return Host(tmp_path, monkeypatch)


ALL = "node c, node m, node m2, node o"
STREAM = (
    f"{ALL}, rocky10 staging (shared), rocky9 staging (shared), "
    f"rocky10 artifacts (shared), rocky9 artifacts (shared)"
)

# -- what each step holds -------------------------------------------------


def test_the_steps_and_their_locks(host: Host) -> None:
    host.deploy(zfs=True, mdt_placement="consecutive")
    assert host.events() == [
        "probe ipv4: -",
        "check: rocky9 turn",
        "gate rocky9: rocky9 turn",
        "build rocky9: rocky9 turn",
        # The build's child takes the staging lock itself.
        "compare: rocky9 staging (shared)",
        "refresh rocky9: rocky9 staging",
        "check: rocky10 turn",
        "gate rocky10: rocky10 turn",
        "build rocky10: rocky10 turn",
        "compare: rocky10 staging (shared)",
        "refresh rocky10: rocky10 staging",
        f"zfs rocky9: {ALL}, rocky9 staging (shared), "
        f"rocky9 artifacts (shared)",
        f"zfs rocky10: {STREAM}",
        f"deploy nodes: {STREAM}",
        f"hosts: {ALL}",
        f"local.sh nodes: {ALL}",
        f"record: {ALL}",
    ]
    assert host.held() == []
    cluster = ClusterInfo.load("cx")
    assert (cluster.fstype, cluster.ip_family) == ("zfs", "ipv4")
    assert cluster.mdt_placement == "consecutive"


@pytest.mark.parametrize(
    "kw, kernel_id, unmounted",
    [
        ({}, "same", ["c", "m", "m2", "o"]),
        ({"only_nodes": ["c", "o"]}, "same", ["c", "o"]),
        # A node that will refuse its modules: Lustre is not touched.
        ({}, "another", None),
    ],
)
def test_the_clients_are_unmounted_before_any_node_is_deployed(
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    kw: dict[str, Any],
    kernel_id: str,
    unmounted: list[str] | None,
) -> None:
    seen = []

    def unmount(nodes: Iterable[str]) -> None:
        seen.append((sorted(nodes), len(host.shipped)))

    monkeypatch.setattr(lustre_deploy, "unmount_clients", unmount)
    host.meta["kernel_vmlinux_id"] = "same"
    monkeypatch.setattr(
        "ltvm_pkg.vm_commands._vm_kernel_build_id",
        lambda vm: kernel_id if vm.name == "o" else "same",
    )
    host.deploy(**kw)
    assert seen == ([(unmounted, 0)] if unmounted else [])


INTERRUPT, ERROR = KeyboardInterrupt(), RuntimeError("no")


@pytest.mark.parametrize(
    ("fails", "faults", "last"),
    [
        ("build rocky10", [1, INTERRUPT], "build rocky10: rocky10 turn"),
        ("zfs rocky10", [ERROR, INTERRUPT], f"zfs rocky10: {STREAM}"),
        ("deploy o", [1, ERROR, INTERRUPT], f"deploy nodes: {STREAM}"),
        ("local.sh o", [1, ERROR, INTERRUPT], f"local.sh nodes: {ALL}"),
        ("record", [ERROR, INTERRUPT], f"record: {ALL}"),
    ],
)
def test_a_deploy_cut_short_holds_nothing_and_records_nothing(
    host: Host, fails: str, faults: list[Any], last: str
) -> None:
    """The cluster's record says what every node runs, so it is written
    last, and only when they all run it."""
    for fault in faults:
        _cut_short(host, fails, fault, last)


def _cut_short(host: Host, fails: str, fault: Any, last: str) -> None:
    before = ClusterInfo.load("cx")
    host.fails[fails] = fault
    with pytest.raises((SystemExit, KeyboardInterrupt, RuntimeError)):
        host.deploy(zfs=True, mdt_placement="consecutive")
    assert host.events()[-1] == last
    assert host.held() == []
    assert ClusterInfo.load("cx") == before
    recorded = fails in ("local.sh o", "record")
    for n in NODES:
        assert bool(VMInfo.load(n["name"]).last_deploy) == recorded


def test_another_deploy_that_starts_during_the_build_is_left_alone(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    lock = vm_claim.deploy_lock("o")
    host.at["build rocky10"] = lock.__enter__
    try:
        with pytest.raises(SystemExit):
            host.deploy()
    finally:
        lock.__exit__(None, None, None)
    assert "another deploy to o is running" in capsys.readouterr().err
    assert host.events()[-1].startswith("refresh rocky10")
    assert not host.shipped and host.held() == []


def test_a_failed_build_ends_the_deploy(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    host.fails["build rocky9"] = 7
    with pytest.raises(SystemExit):
        host.deploy()
    assert capsys.readouterr().err == "error: Lustre build failed (rc=7)\n"
    assert host.built() == ["rocky9"] and not host.shipped


def test_a_failed_node_does_not_stop_the_others(
    host: Host,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_die = lustre_deploy.die
    monkeypatch.setattr(
        lustre_deploy, "die", lambda msg: host._event("die") or real_die(msg)
    )
    host.fails["deploy m"] = 3
    with pytest.raises(SystemExit):
        host.deploy()
    out, err = capsys.readouterr()
    assert "\n--- m: FAILED ---\nm says no\n" in out
    assert "  c: deployed\n" in out and "  o: deployed\n" in out
    assert err == "error: deploy failed for: m\n"
    assert set(host.shipped) == {"m", "m2", "o", "c"}
    assert VMInfo.load("o").last_deploy == 0
    # Another deploy may not have the nodes by then.
    assert host.events()[-1].startswith(f"die: {ALL}, ")
    assert host.held() == []


# -- which nodes ----------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "built", "nodes", "line"),
    [
        ({}, ["rocky9", "rocky10"], "c m m2 o", ""),
        (
            {"server_only": True},
            ["rocky9"],
            "m m2 o",
            "    Servers only: m, m2, o; leaving c as they are\n",
        ),
        (
            {"client_only": True},
            ["rocky10"],
            "c",
            "    Clients only: c; leaving m, m2, o as they are\n",
        ),
        (
            {"only_nodes": ["o", "c", "o"]},
            ["rocky9", "rocky10"],
            "c o",
            "    Nodes only: c, o; leaving m, m2 as they are\n",
        ),
        ({"only_nodes": ["m", "m2", "o", "c"]}, None, "c m m2 o", ""),
    ],
)
def test_which_nodes_are_built_for_and_deployed_to(
    host: Host,
    capsys: pytest.CaptureFixture[str],
    given: dict[str, Any],
    built: list[str] | None,
    nodes: str,
    line: str,
) -> None:
    host.deploy(**given)
    out = capsys.readouterr().out
    head = f"=== Deploying to cluster 'cx' ===\n    Build: {host.tree}\n"
    assert out.startswith(f"{head}{line}--- Building Lustre against ")
    assert host.built() == (built or ["rocky9", "rocky10"])
    assert sorted(host.shipped) == nodes.split()
    assert f"Deploying to {len(nodes.split())} nodes in parallel" in out
    # Those that got no Lustre still get the cluster's configuration.
    for name in ("c", "m", "m2", "o"):
        assert f"  {name}: local.sh written\n" in out
        assert bool(VMInfo.load(name).last_deploy) == (name in nodes.split())
    assert out.endswith("\n=== Cluster 'cx' deployed ===\n")


@pytest.mark.parametrize(
    ("given", "held"),
    [
        ({"real_nids": None}, "node o"),
        ({"real_nids": False}, ALL),
        ({"mount": True}, ALL),
    ],
)
def test_every_node_that_is_changed_is_locked(
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    given: dict[str, Any],
    held: str,
) -> None:
    """Regression: --no-real-nids with --node turned them off on nodes
    that something else had in hand."""
    monkeypatch.setattr(
        "ltvm_pkg.lustre_mount.after_deploy",
        lambda *a: host._event("after"),
    )
    host.deploy(only_nodes=["o"], **given)
    assert host.events()[-1] == f"after: {held}"


def test_nodes_are_named_only_when_there_is_more_than_one_build(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    host.deploy()
    host.deploy(server_only=True)
    out = capsys.readouterr().out
    assert re.findall("--- Building.*", out) == [
        "--- Building Lustre against rocky9 kernel tree for m, m2, o...",
        "--- Building Lustre against rocky10 kernel tree for c...",
        "--- Building Lustre against rocky9 kernel tree...",
    ]


# -- refusals -------------------------------------------------------------

# In the order they are reported: an error's text and the options that
# bring it about.
FAULTS: list[tuple[str, dict[str, Any]]] = [
    ("does not look like a Lustre source tree", {"lustre_source": "/"}),
    ("m is claimed", {"claimed": "m"}),
    ("--server-only, --client-only and --node exclude", {"client_only": True}),
    ("has no node y, z", {"only_nodes": ["z", "m", "y"]}),
    ("another deploy to o is running", {"busy": "o"}),
    ("m: unknown target 'none'", {"target": "none"}),
    (
        "pass --zfs-version or --zfs-source, not both",
        {"zfs_source": "/", "zfs_version": "2.4.4"},
    ),
    ("--zfs-arc-max: zfs_arc_max 'lots'", {"zfs_arc_max": "lots"}),
    ("--e2fsprogs: 'x' is not a directory", {"e2fsprogs": "x"}),
    (
        "--zfs and --userspace-only are incompatible",
        {"zfs": True, "userspace_only": True},
    ),
    ("--mgt-fstype: the MGT of 'cx' is MDT0", {"mgt_fstype": "zfs"}),
    ("--ost-pi requires ldiskfs", {"ost_pi": "512", "ost_fstype": "zfs"}),
    ("--ost-count must be 0 or more", {"ost_count": -1}),
]


# The last of them that is the nodes' and not the options'.
NODE_FAULTS = 5


@pytest.mark.parametrize("first", range(len(FAULTS)))
def test_the_first_of_several_faults_is_reported(
    host: Host, capsys: pytest.CaptureFixture[str], first: int
) -> None:
    text, _ = FAULTS[first]
    given: dict[str, Any] = {}
    for _, options in reversed(FAULTS[first:]):
        given.update(options)
    if claimed := given.pop("claimed", None):
        vm_claim.claim(claimed, owner="someone")
    host.vm("o", ost_pi=given.pop("ost_pi", ""))
    host.vm("m", os_id=given.pop("target", "rocky9"))
    busy = vm_claim.deploy_locks([n] if (n := given.pop("busy", None)) else [])
    before = ClusterInfo.load("cx")
    with busy, pytest.raises(SystemExit):
        host.deploy(**given)
    out, err = capsys.readouterr()
    assert text in err and err.count("error:") == 1
    # The nodes have passed by the time it says what it deploys to.
    assert bool(out) == (first > NODE_FAULTS)
    assert not host.builds and not host.shipped
    assert ClusterInfo.load("cx") == before


def test_a_cluster_with_no_such_nodes_is_refused(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    for role, given in (
        ("client-only", {"client_only": True}),
        ("server", {"server_only": True}),
    ):
        nodes = [{"name": "c", "roles": ["client"]}]
        if role == "client-only":
            nodes = [{"name": "o", "roles": ["mgs", "mds", "oss", "client"]}]
        ClusterInfo("cx", nodes).save()
        with pytest.raises(SystemExit):
            host.deploy(**given)
        assert capsys.readouterr().err == (
            f"error: cluster 'cx' has no {role} nodes to deploy to\n"
        )


@pytest.mark.parametrize(
    ("given", "text"),
    [
        ({"client_only": True}, "--client-only deploys to no server"),
        ({"only_nodes": ["c"]}, "--node deploys to no server"),
    ],
)
def test_zfs_needs_a_server_to_go_to(
    host: Host,
    capsys: pytest.CaptureFixture[str],
    given: dict[str, Any],
    text: str,
) -> None:
    with pytest.raises(SystemExit):
        host.deploy(dkms=True, **given)
    assert text in capsys.readouterr().err
    # On a cluster that runs ZFS, a client's deploy just takes none.
    host.deploy(fstype="zfs", **given)
    assert "--zfs" not in host.builds[0]
    assert host.shipped["c"]["zfs_staging"] is None
    assert ClusterInfo.load("cx").fstype == "zfs"


def test_a_vm_claimed_since_the_check_is_refused(
    host: Host,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LTVM_OWNER_ID", "me")
    monkeypatch.setattr(vm_claim, "require_all", lambda names, verb: None)
    vm_claim.claim("o", owner="someone")
    with pytest.raises(SystemExit):
        host.deploy()
    assert "o is claimed" in capsys.readouterr().err
    claim = vm_claim.load("m")
    assert claim and (claim.owner, claim.tree) == ("me", str(host.tree))
    assert not host.events()


# -- the build ------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "extra"),
    [
        ({}, []),
        ({"force_compat": True}, ["--force-compat"]),
        ({"configure": "--enable-crypto"}, ["--configure=--enable-crypto"]),
        ({"zfs": True}, ["--zfs"]),
        ({"ost_fstype": "zfs"}, ["--zfs"]),
        ({"zfs_version": "2.3.4"}, ["--zfs", "--zfs-version", "2.3.4"]),
        ({"zfs_source": "."}, ["--zfs", "--zfs-source", "@CWD@"]),
        ({"dkms": True}, ["--zfs", "--dkms"]),
        (
            {
                "force_compat": True,
                "configure": "-x",
                "zfs_version": "2.3.4",
                "dkms": True,
                "variant": "selinux",
            },
            ["--variant", "selinux", "--force-compat", "--configure=-x"]
            + ["--zfs", "--zfs-version", "2.3.4", "--dkms"],
        ),
    ],
)
def test_the_build_command(
    host: Host, given: dict[str, Any], extra: list[str]
) -> None:
    given = dict(given)
    for name in ("m", "m2", "o"):
        host.vm(name, variant=given.get("variant", "base"))
    given.pop("variant", None)
    host.deploy(server_only=True, **given)
    assert host.builds == [
        ["ltvm", "build", "lustre", "rocky9"]
        + ["--lustre-tree", str(host.tree), "--kernel", K9]
        + ["--arch", "x86_64"]
        + [str(Path.cwd()) if x == "@CWD@" else x for x in extra]
    ]


def test_under_sudo_the_build_is_the_users(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SUDO_USER", "al")
    host.deploy(server_only=True)
    assert host.builds[0][:5] == ["sudo", "-u", "al", "ltvm", "build"]


def test_a_record_that_names_no_kernel(host: Host) -> None:
    """It gets the target's default, as a single VM does."""
    host.vm("c", kernel="")
    host.deploy(client_only=True)
    (build,) = host.builds
    default = target_config.TargetConfig("rocky10").default_kernel
    assert build[build.index("--kernel") + 1].startswith(default)


def test_a_record_that_names_no_target(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    """Modules for a guess would not load."""
    host.vm("c", os_id="")
    with pytest.raises(SystemExit):
        host.deploy()
    assert "Cannot detect the target OS of VM 'c'" in capsys.readouterr().err
    assert host.events() == ["probe ipv4: -"]
    # It is asked only of those that get a build.
    host.deploy(server_only=True)
    assert host.built() == ["rocky9"]


@pytest.fixture
def fresh(host: Host) -> Host:
    for target, kernel in (("rocky9", K9), ("rocky10", K10)):
        staging = host.staging(target, kernel)
        staging.mkdir(parents=True)
        (staging / ".ltvm-staging-stamp").touch()
        (host.artifacts / target / "x86_64/kernels" / kernel).mkdir(
            parents=True
        )
    host.fresh = True
    return host


def test_a_fresh_staging_is_refreshed_not_built(
    fresh: Host,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lustre_deploy, "version_warning", lambda t: "OLD TAGS")
    fresh.deploy()
    assert fresh.events()[1:8] == [
        "check: rocky9 turn",
        "compare: rocky9 staging (shared)",
        "refresh rocky9: rocky9 staging",
        "check: rocky10 turn",
        "compare: rocky10 staging (shared)",
        "refresh rocky10: rocky10 staging",
        f"deploy nodes: {ALL}, rocky10 staging (shared), "
        f"rocky9 staging (shared)",
    ]
    out = capsys.readouterr().out
    assert (
        "--- Staging up to date for m, m2, o, skipping build\n"
        "--- Staging up to date for c, skipping build\nOLD TAGS\n"
    ) in out
    assert not fresh.builds


def test_one_stale_staging_is_built(fresh: Host) -> None:
    (fresh.staging("rocky10", K10) / ".ltvm-staging-stamp").unlink()
    fresh.stale_scripts = False
    fresh.deploy()
    assert fresh.built() == ["rocky10"]
    assert not [e for e in fresh.events() if e.startswith("refresh")]


def test_a_refresh_that_fails_ends_the_deploy(
    fresh: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    fresh.refresh_error = "not writable"
    for given in ({}, {"userspace_only": True}):
        with pytest.raises(SystemExit):
            fresh.deploy(**given)
        assert capsys.readouterr().err == "error: not writable\n"
        assert fresh.events()[-1].startswith("refresh rocky9: ")
        assert fresh.held() == [] and not fresh.shipped


def test_userspace_only(
    fresh: Host,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lustre_deploy, "version_warning", lambda t: "OLD TAGS")
    # Its Lustre stays mounted.
    monkeypatch.setattr(
        lustre_deploy, "unmount_clients", lambda n: pytest.fail("unmounted")
    )
    fresh.deploy(userspace_only=True, fstype="zfs", zfs_arc_max="1g")
    assert fresh.events()[1:6] == [
        "compare: rocky9 staging (shared)",
        "refresh rocky9: rocky9 staging",
        "compare: rocky10 staging (shared)",
        "refresh rocky10: rocky10 staging",
        f"deploy nodes: {ALL}, rocky10 staging (shared), "
        f"rocky9 staging (shared)",
    ]
    out = capsys.readouterr().out
    assert out.count("--- Userspace-only deploy (skipping build and") == 1
    assert out.count("OLD TAGS\n") == 1
    assert {n: s["need_zfs"] for n, s in fresh.shipped.items()} == {
        "m": True,
        "m2": True,
        "o": True,
        "c": False,
    }
    assert fresh.shipped["m"] == {
        "zfs_staging": None,
        "userspace_only": True,
        "need_zfs": True,
        "zfs_arc_max": "1G",
    }


def test_userspace_only_needs_every_staging(
    fresh: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    staging = fresh.staging("rocky10", K10)
    (staging / ".ltvm-staging-stamp").unlink()
    staging.rmdir()
    with pytest.raises(SystemExit):
        fresh.deploy(userspace_only=True)
    assert capsys.readouterr().err == (
        f"error: No staging for rocky10 for c -- run: ltvm build lustre "
        f"rocky10 --lustre-tree {fresh.tree} --kernel {K10}\n"
    )
    assert not fresh.shipped


# -- what is shipped and recorded -----------------------------------------


def test_each_node_gets_the_zfs_its_lustre_was_built_with(host: Host) -> None:
    host.deploy(zfs=True, e2fsprogs="1.47.4-wc2")
    for name, sent in host.shipped.items():
        assert sent == {
            "zfs_staging": host.root
            / ("zfs-rocky10" if name == "c" else "zfs-rocky9"),
            "userspace_only": False,
            "need_zfs": False,
            "zfs_arc_max": None,
            "e2fsprogs": "1.47.4-wc2",
        }


def test_the_vms_record_what_they_were_given(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = {
        host.staging("rocky9", K9): "stage9",
        host.staging("rocky10", K10): "stage10",
        host.root / "zfs-rocky9": "zfs9",
        host.root / "zfs-rocky10": "zfs10",
    }
    monkeypatch.setattr(setup_source, "deployed_id", ids.__getitem__)
    host.deploy(zfs=True, configure="--a --b", zfs_arc_max="off")
    for name, n in (("m", 9), ("m2", 9), ("o", 9), ("c", 10)):
        vm = VMInfo.load(name)
        assert vm.last_deploy and vm.build_path == str(host.tree)
        assert vm.kver == f"{K10 if name == 'c' else K9}-booted"
        got = json.loads(vm.setup_source)
        assert got["stage_id"] == f"stage{n}" and got["zfs_id"] == f"zfs{n}"
        assert got["lustre"]["configure"] == ["--a", "--b"]
        assert got["unsupported"] is True
    host.deploy()
    got = json.loads(VMInfo.load("m").setup_source)
    assert "configure" not in got["lustre"] and got["unsupported"] is False


def test_a_vm_destroyed_meanwhile_is_not_recorded(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    def destroy() -> None:
        (vm_state.SOCKETS / "o.info").unlink()

    host.at["deploy o"] = destroy
    with pytest.raises(SystemExit):
        host.deploy()
    # Its record is wanted again for the cluster's configuration.
    warning, error = capsys.readouterr().err.splitlines()
    assert warning.endswith("for o: it was destroyed mid-deploy")
    assert error == "error: cluster node missing: VM 'o' not found"
    assert VMInfo.load("m").last_deploy and VMInfo.load("c").last_deploy


@pytest.mark.parametrize("fails", [False, True])
def test_the_stamp_of_a_template_deploy(
    host: Host, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Whoever builds a fork template learns which staging it got."""
    stamp = host.root / "stamp"
    monkeypatch.setenv("LTVM_FORK_DEPLOY_STAMP", str(stamp))
    monkeypatch.setattr(
        vm_fork, "staging_id", lambda s: f"id of {s.name}: {host.held()}"
    )
    if fails:
        host.fails["deploy c"] = 1
        with pytest.raises(SystemExit):
            host.deploy()
        assert not stamp.exists()
        return
    host.deploy()
    # The last build's, taken while nothing can change it.
    path, ident = json.loads(stamp.read_text())
    assert path == str(host.staging("rocky10", K10))
    assert ident.startswith(f"id of {K10}: ")
    assert "rocky10 staging (shared)" in ident


# -- what it says under --json --------------------------------------------


def test_json(
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """One document on stdout, and the progress on stderr."""
    # capfd's own sys.stdout does not go through fd 1.
    monkeypatch.setattr(sys, "stdout", open(1, "w", closefd=False))
    host.deploy(json=True, zfs=True)
    sys.stdout.flush()
    out, err = capfd.readouterr()
    doc = json.loads(out)
    builds = doc.pop("builds")
    assert doc == {
        "action": "deploy",
        "cluster": "cx",
        "zfs": True,
        "ost_count": None,
        "mounted": False,
    }
    assert [(b["nodes"], b["target"], b["kernel"]) for b in builds] == [
        (["m", "m2", "o"], "rocky9", K9),
        (["c"], "rocky10", K10),
    ]
    assert builds[0]["staging"] == str(host.staging("rocky9", K9))
    assert "--- Building Lustre" not in out + err
    assert "Deploying to 4 nodes" in err
