"""Mounts and unmounts, on one VM and on a cluster.

Most of these run for both, as the code is one.  A test for one of them
says what the other has not.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import (
    cluster_failover,
    deploy,
    local_sh,
    lustre_mount,
    mount_check,
    real_nids,
    remote_host,
    suite_run,
    timewarp,
    vm_claim,
    vm_power,
)
from ltvm_pkg.local_sh import BLOCKS, CLUSTER, DISKS, LNET, generate_local_sh
from ltvm_pkg.vm_state import (
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    EXIT_TIMEOUT,
    EXIT_UNREACHABLE,
    ClusterInfo,
    CommandError,
    VMInfo,
    load_nodes,
)
from tests.fake_guests import Guests, command, install
from tests.host_marks import needs_gnu_sed
from tests.test_parser_coverage import ltvm

_REQUIRE_UP = lustre_mount.require_up
_LEAVE_UNMOUNTED = lustre_mount._leave_unmounted
_WATCH_RUN = lustre_mount._NodeWatch.run
_WATCH_RUN_ALL = lustre_mount._NodeWatch.run_all

LIB = "/usr/lib64/lustre"
RUN = f"cd {LIB}/tests && LUSTRE={LIB} bash "

# How each is typed, the node its scripts run on, and the --json key.
VM = (["llmount", "v"], ["llumount", "v"], "v", "vm")
ONE = (
    ["cluster", "llmount", "one"],
    ["cluster", "llumount", "one"],
    "one-a",
    "cluster",
)


@pytest.fixture
def guests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Guests:
    return install(monkeypatch, tmp_path)


@pytest.fixture(params=[VM, ONE], ids=["vm", "cluster"])
def both(request: pytest.FixtureRequest, guests: Guests) -> Any:
    return request.param


def _swept(guests: Guests) -> set[str]:
    return {n for n, cmd, _ in guests.sent if "dmsetup remove_all" in cmd}


def _dropped(guests: Guests) -> set[str]:
    drop = mount_check.DROP_PAGE_CACHE
    return {n for n, cmd, _ in guests.sent if drop in cmd}


# === what runs, and in what order ===


def test_the_mount_command(both: Any, guests: Guests) -> None:
    mount, _, node, _ = both
    assert command(*mount) == 0
    assert guests.scripts() == [("llmount.sh", node)]
    assert guests.last() == RUN + "llmount.sh"
    assert "NOFORMAT" not in guests.last()


def test_the_unmount_command(both: Any, guests: Guests) -> None:
    mount, unmount, node, _ = both
    for argv in (unmount, [*mount, "--cleanup"]):
        guests.ran.clear()
        assert command(*argv) == 0
        assert guests.ran == [
            (
                "llmountcleanup.sh",
                node,
                f"{deploy.UNMOUNT_CLIENTS}; {RUN}llmountcleanup.sh && "
                f"lustre_rmmod; rc=$?\n{timewarp.PUT_RIGHT}exit $rc",
                300,
            )
        ]


def test_a_mounted_lustre_comes_down_first(both: Any, guests: Guests) -> None:
    """Regression: a second mount ran dmsetup remove_all while the targets
    still held their dm-flakey maps, so the maps survived and llmount.sh
    failed with "mkfs.lustre FATAL: Unable to build fs /dev/vdb"."""
    mount, _, node, _ = both
    guests.up = {node}
    assert command(*mount) == 0
    assert guests.scripts() == [
        ("llmountcleanup.sh", node),
        ("llmount.sh", node),
    ]
    cleanup = guests.ran[0][2]
    order = [
        deploy.UNMOUNT_CLIENTS,
        "bash llmountcleanup.sh",
        'umount -f "$m"',
        "lustre_rmmod",
        "dmsetup remove_all",
    ]
    at = [cleanup.index(step) for step in order]
    assert at == sorted(at)


def test_a_cluster_comes_down_from_the_first_client(guests: Guests) -> None:
    """From any other node, llmount.sh mounts a client there that the
    cleanup never removes.  Every client goes before any server."""
    guests.up = {"co1-oss"}
    first: list[tuple[set[str], int]] = []
    with patch(
        "ltvm_pkg.deploy.unmount_clients",
        side_effect=lambda nodes: first.append((set(nodes), len(guests.ran))),
    ):
        assert command("cluster", "llmount", "co1") == 0
        assert command("cluster", "llumount", "co1") == 0
    assert guests.scripts() == [
        ("llmountcleanup.sh", "co1-cli"),
        ("llmount.sh", "co1-cli"),
        ("llmountcleanup.sh", "co1-cli"),
    ]
    # The first client's own go at the start of the script it runs.
    others = {"co1-mds", "co1-oss", "co1-cli2"}
    assert first == [(others, 0), (others, 2)]
    for _, _, cmd, _ in (guests.ran[0], guests.ran[2]):
        assert cmd.index(deploy.UNMOUNT_CLIENTS) <= len("( ")


@pytest.mark.parametrize("up", [set(), {"co1-mds"}, {"co1-cli"}])
def test_every_node_is_swept(guests: Guests, up: set[str]) -> None:
    """A test framework run leaves dm-flakey maps on the disks, and
    llmount.sh cannot format a disk one still holds.  An unmount leaves
    them, as the next mount sweeps."""
    guests.up = up
    assert command("cluster", "llmount", "co1") == 0
    assert _swept(guests) == {"co1-mds", "co1-oss", "co1-cli", "co1-cli2"}
    guests.sent.clear()
    assert command("cluster", "llumount", "co1") == 0
    assert not _swept(guests)


def test_the_cleanup_needs_something_to_clean(
    both: Any, guests: Guests
) -> None:
    """llmountcleanup.sh's own setup takes a second; the sweep runs for
    what a restarted node never took down."""
    mount, _, node, _ = both
    assert command(*mount) == 0
    assert ("llmountcleanup.sh", node) not in guests.scripts()
    assert _swept(guests) == {node}


def test_a_cluster_without_a_client_mounts_from_its_mgs(
    guests: Guests,
) -> None:
    node = {"name": "co1-mds", "roles": ["mgs", "mds"], "mdt_disks": 1}
    ClusterInfo("co2", [node]).save()
    guests.counts = "targets 1 0\nbackends ldiskfs"
    assert command("cluster", "llmount", "co2", "--server-only") == 0
    assert guests.scripts() == [("llmount.sh", "co1-mds")]


def test_server_only(both: Any, guests: Guests) -> None:
    mount, _, node, _ = both
    guests.mounted[node] = "3 0"
    assert command(*mount, "--server-only") == 0
    assert "setupall server_only" in guests.last()
    assert "bash llmount.sh --server-only" in guests.last()
    assert "llmountcleanup" not in guests.last()


def test_a_servers_only_mount_runs_on_the_mgs(guests: Guests) -> None:
    """The clients of an interop cluster may hold another Lustre, or none.
    The cluster still comes down from the node an unmount uses."""
    guests.up = {"co1-mds"}
    guests.mounted["co1-cli"] = "0 0"
    assert command("cluster", "llmount", "co1", "--server-only") == 0
    assert guests.scripts() == [
        ("llmountcleanup.sh", "co1-cli"),
        ("llmount.sh", "co1-mds"),
    ]
    assert _dropped(guests) == {"co1-mds", "co1-oss"}


def test_no_format_mounts_what_the_disks_hold(
    both: Any, guests: Guests
) -> None:
    assert command(*both[0], "--no-format") == 0
    # In the environment: 2.15's llmount.sh ignores --no-format.
    assert guests.last() == f"export NOFORMAT=true; {RUN}llmount.sh"


@pytest.mark.parametrize("option", ["--server-only", "--no-format"])
def test_an_unmount_takes_no_mount_option(
    both: Any, guests: Guests, option: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert command(*both[0], "--cleanup", option) == EXIT_ERROR
    assert option in capsys.readouterr().err
    assert not guests.sent


def test_debian_has_its_own_libdir(guests: Guests) -> None:
    VMInfo("v", guests.ips["v"], os_id="debian13").save()
    guests.up = {"v"}
    assert command("llmount", "v") == 0
    assert command("llumount", "v") == 0
    libs = [cmd for _, cmd, _ in guests.sent if "/usr/lib" in cmd]
    assert len(libs) >= 4
    assert all("/usr/lib/lustre" in cmd for cmd in libs)
    assert not any("/usr/lib64/lustre" in cmd for cmd in libs)


# === the VM's own configuration ===


def test_a_vms_disks_are_written_before_a_mount(guests: Guests) -> None:
    """A cluster's are in the block that only `cluster deploy` writes."""
    write = MagicMock(side_effect=deploy.write_local_sh)
    with patch.object(deploy, "write_local_sh", write):
        assert command("llmount", "v") == 0
        assert command("llumount", "v") == 0
        assert command("cluster", "llmount", "one") == 0
    write.assert_called_once()
    ip, _, blocks = write.call_args.args
    assert ip == guests.ips["v"]
    assert "MDSDEV1=/dev/vdb\n" in blocks[DISKS]
    assert "OSTDEV2=/dev/vdd\n" in blocks[DISKS]


def test_a_vm_is_configured_and_looked_at_in_one_ssh(guests: Guests) -> None:
    """Its LNet too, unless that has changed."""
    vm = VMInfo.load("v")
    vm.shmrdma = "auto"
    vm.save()
    probed = "o2ib0(eth0)\n--\n2: eth0    inet 10.0.0.9/24 scope global\n"
    block = ""

    def answer(name: str, cmd: str) -> Any:
        if "echo up" not in cmd:
            return None
        said = f"{guests.counts}\nltvm-local-sh\n{block}\nltvm-lnet\n{probed}"
        return subprocess.CompletedProcess([], 0, said, "")

    guests.instead = answer
    assert command("llmount", "v") == 0
    (look, _), (write, _) = [(c, t) for _, c, t in guests.sent[:2]]
    assert "MDSDEV1=/dev/vdb" in look and "lnet.conf" in look
    assert "MGSNID=10.0.0.9@o2ib\n" in write
    block = write[write.index(f"{LNET} (") : write.index(BLOCKS[LNET])]
    block += f"{BLOCKS[LNET]} ---\n"
    guests.sent.clear()
    assert command("llmount", "v") == 0
    assert "echo up" in guests.sent[0][1]
    assert not any("MGSNID" in c for _, c, _ in guests.sent[1:])


# === refusals ===


def test_a_cluster_without_its_block_is_refused(
    guests: Guests, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: with no cluster block in the first client's
    cfg/local.sh, llmount.sh formatted a single-node filesystem on that
    client and exited 0.  An unmount needs none."""
    guests.block = False
    assert command("cluster", "llmount", "co1") == EXIT_ERROR
    assert "co1-cli's cfg/local.sh has no cluster" in capsys.readouterr().err
    assert not guests.ran
    assert not _swept(guests)
    assert command("cluster", "llumount", "co1") == 0
    assert guests.scripts() == [("llmountcleanup.sh", "co1-cli")]


@pytest.mark.parametrize(
    ("text", "whole"),
    [
        ("{begin} ---\nMDSCOUNT=1\n{end} ---\n", True),
        ("A=1\n{begin} ---\n{end} ---\n{begin} ---\n", True),
        ("", False),
        ("{begin} ---\nMDSCOUNT=1\n", False),
        ("{end} ---\n{begin} ---\nMDSCOUNT=1\n", False),
    ],
)
def test_half_a_cluster_block_is_none(
    tmp_path: Path, text: str, whole: bool
) -> None:
    """A deploy that was interrupted left its first lines, and llmount.sh
    would have formatted this one node."""
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg/local.sh").write_text(
        text.format(begin=CLUSTER, end=BLOCKS[CLUSTER])
    )
    r = subprocess.run(["bash", "-c", lustre_mount.HAS_BLOCK], cwd=tmp_path)
    assert (r.returncode == 0) is whole


@pytest.mark.parametrize(
    "counts", ["", "backends ldiskfs", "targets 1", "targets 1 x"]
)
def test_no_target_counts_is_no_mount(
    both: Any, guests: Guests, counts: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: they were taken for none, and a mount that brought up
    nothing then had all it wanted."""
    guests.counts = counts
    assert command(*both[0]) == EXIT_ERROR
    assert "cannot read how many targets" in capsys.readouterr().err
    assert not guests.ran
    assert not _swept(guests)


@pytest.mark.parametrize("node", ["co1-mds", "co1-oss", "co1-cli"])
def test_a_clusters_node_mounts_with_a_warning(
    guests: Guests, node: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its cfg/local.sh names the whole cluster, so llmount.sh mounts that
    from any node.  The targets then are not all on this one, or none."""
    guests.mounted[node] = "0 1"
    assert command("llmount", node) == 0
    err = capsys.readouterr().err
    assert err == (
        f"warning: {node} is a node of cluster co1; to mount the cluster use "
        f"`ltvm cluster llmount co1`\n"
    )
    assert guests.scripts() == [("llmount.sh", node)]
    # As before, nothing is asked of the other nodes.
    assert {name for name, _, _ in guests.sent} == {node}
    guests.mounted[node] = "1 0"
    assert command("llmount", node) == EXIT_ERROR
    assert "no client is mounted" in capsys.readouterr().err


@pytest.mark.parametrize("option", ["--real-nids", "--no-real-nids"])
def test_real_nids_are_not_set_on_one_node_of_a_cluster(
    guests: Guests, option: str, capsys: pytest.CaptureFixture[str]
) -> None:
    wanted = f"`ltvm cluster llmount co1 {option}`"
    assert command("llmount", "co1-oss", option) == EXIT_ERROR
    assert wanted in capsys.readouterr().err
    for words in ([option], [option, "--mount"]):
        args = ltvm.build_parser().parse_args(
            ["deploy-lustre", "co1-oss", *words]
        )
        with pytest.raises(SystemExit):
            lustre_mount.before_deploy(load_nodes("co1-oss"), args)
        assert wanted in capsys.readouterr().err
    assert not guests.sent


def test_a_node_that_has_not_the_clusters_block(
    guests: Guests, capsys: pytest.CaptureFixture[str]
) -> None:
    """A node deployed to on its own before its cluster was: llmount.sh
    makes a filesystem on it alone, and all its targets are there."""
    guests.block = False
    assert command("llmount", "co1-mds") == EXIT_ERROR
    err = capsys.readouterr().err
    assert "warning: co1-mds is a node of cluster co1" in err
    assert "1 of 3 targets are mounted" in err
    guests.mounted["co1-mds"] = "3 1"
    assert command("llmount", "co1-mds") == 0


@pytest.mark.parametrize(
    "argv", [["llumount", "co1-mds"], ["llmount", "co1-mds", "--cleanup"]]
)
def test_a_clusters_node_can_unmount_it(
    guests: Guests, argv: list[str]
) -> None:
    """It always could: llmountcleanup.sh works from any node."""
    assert command(*argv) == 0
    assert guests.scripts() == [("llmountcleanup.sh", "co1-mds")]


def test_an_unknown_name(
    guests: Guests, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv, error in (
        (["llmount", "ghost"], "VM 'ghost' not found"),
        (["cluster", "llmount", "ghost"], "cluster 'ghost' not found"),
        # The plain command takes a cluster too, tests/test_names.py.
        (["cluster", "llumount", "v"], "cluster 'v' not found"),
    ):
        assert command(*argv, "--json") == EXIT_NOT_FOUND
        out, err = capsys.readouterr()
        assert out == ""
        assert json.loads(err) == {"error": error}


def test_an_unreachable_node_is_reported_as_one(
    both: Any, guests: Guests, capsys: pytest.CaptureFixture[str]
) -> None:
    """It was said to have no cluster configuration, with advice to
    deploy again."""
    refused = "ssh: connect to host 10.0.0.12 port 22: No route to host"
    guests.instead = lambda name, cmd: (
        subprocess.CompletedProcess([], 255, "", refused)
        if "echo up" in cmd
        else None
    )
    assert command(*both[0]) == EXIT_UNREACHABLE
    err = capsys.readouterr().err
    assert both[2] in err and refused in err
    assert "no cluster configuration" not in err
    assert not guests.ran


def test_a_node_that_never_answers_is_an_error(
    both: Any, guests: Guests, capsys: pytest.CaptureFixture[str]
) -> None:
    guests.instead = lambda name, cmd: subprocess.TimeoutExpired("ssh", 60)
    assert command(*both[0]) != 0
    assert "timed out" in capsys.readouterr().err
    assert not guests.ran


class TestTheNodesAreUp:
    @pytest.fixture(autouse=True)
    def _real(
        self, guests: Guests, monkeypatch: pytest.MonkeyPatch
    ) -> Iterator[None]:
        self.state = {"co1-cli": "up", "co1-cli2": "up", "co1-mds": "up"}
        self.state |= {"co1-oss": "up", "one-a": "up", "v": "up"}
        self.off: set[str] = set()
        monkeypatch.setattr(lustre_mount, "require_up", _REQUIRE_UP)
        monkeypatch.setattr(lustre_mount, "_node_state", self.state.get)
        monkeypatch.setattr(vm_power, "is_off", lambda vm: vm.name in self.off)
        yield

    @pytest.mark.parametrize("which", [0, 1], ids=["mount", "unmount"])
    def test_a_stopped_node(
        self,
        both: Any,
        guests: Guests,
        which: int,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self.state[both[2]] = "down"
        assert command(*both[which]) == EXIT_UNREACHABLE
        err = capsys.readouterr().err
        assert f"not running: {both[2]}" in err
        assert f"{' '.join(['ltvm', *both[0][:-2]])} start" in err
        assert not guests.sent

    def test_one_of_a_clusters_nodes(self, guests: Guests) -> None:
        self.state["co1-cli"] = "down"
        assert command("cluster", "llmount", "co1") == EXIT_UNREACHABLE
        assert not guests.sent
        # The scripts do without it, run on another node by its own name.
        guests.mounted["co1-mds"] = "1 1"
        assert command("llmount", "co1-mds") == 0
        assert command("llumount", "co1-mds") == 0

    def test_a_node_that_is_powered_off(
        self, both: Any, guests: Guests, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Its QEMU runs, so it was taken for up, and every ssh to it
        waited."""
        self.off = {both[2]}
        assert command(*both[0]) == EXIT_UNREACHABLE
        err = capsys.readouterr().err
        assert f"`ltvm vm power {both[2]} on` boots it" in err
        assert "failback" not in err
        assert not guests.sent

    def test_one_a_failover_partner_may_serve(
        self, guests: Guests, capsys: pytest.CaptureFixture[str]
    ) -> None:
        nodes = [
            {"name": "co1-mds", "roles": ["mgs", "mds"]},
            {"name": "co1-oss", "roles": ["oss"]},
            {"name": "co1-cli2", "roles": [], "failover_for": "co1-oss"},
        ]
        ClusterInfo("co1", nodes).save()
        self.off = {"co1-oss"}
        assert command("cluster", "llmount", "co1") == EXIT_UNREACHABLE
        err = capsys.readouterr().err
        assert "ltvm vm power co1-oss on" in err
        assert "`ltvm cluster failback co1 co1-oss`" in err


# === claims and deploy locks ===


@pytest.mark.parametrize("which", [0, 1], ids=["mount", "unmount"])
def test_a_claimed_node_is_refused(
    both: Any, guests: Guests, which: int, capsys: pytest.CaptureFixture[str]
) -> None:
    held = vm_claim.ClaimHeld(f"{both[2]} is claimed")
    with patch.object(vm_claim, "check", side_effect=held):
        assert command(*both[which], "--json") == EXIT_ERROR
    out, err = capsys.readouterr()
    assert out == ""
    assert json.loads(err) == {"error": f"{both[2]} is claimed"}
    assert not guests.sent


@pytest.mark.parametrize("which", [0, 1], ids=["mount", "unmount"])
def test_the_nodes_are_locked_meanwhile(
    both: Any, guests: Guests, which: int, capsys: pytest.CaptureFixture[str]
) -> None:
    """A snapshot or a deploy that starts under a mount is refused, and
    so is a mount under one of those."""
    busy = []

    def look(name: str, cmd: str) -> None:
        fd = os.open(vm_claim.deploy_lock_path(both[2]), os.O_RDWR)
        try:
            busy.append(vm_claim._holder(fd)[1])
        finally:
            os.close(fd)

    guests.instead = look
    real = guests.watched

    def script(*a: Any, **kw: Any) -> int:
        look("", "")
        return real(*a, **kw)

    guests.watched = script  # type: ignore[method-assign]
    assert command(*both[which]) == 0
    assert set(busy) == {"unmount" if which else "mount"}
    with vm_claim.deploy_locks([both[2]], doing="snapshot"):
        # As another process, which does not hold it.
        with patch.dict(vm_claim._held, clear=True):
            guests.sent.clear()
            assert command(*both[which]) == EXIT_ERROR
    assert "a snapshot of it is running" in capsys.readouterr().err
    assert not guests.sent


@pytest.mark.parametrize("argv", [["llmount"], ["llumount"]])
def test_a_clusters_node_takes_all_of_it(
    guests: Guests, argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: the scripts change every node that its cfg/local.sh
    names, while only the one that was named was claimed and locked."""
    argv = [*argv, "co1-mds"]
    guests.mounted["co1-mds"] = "1 1"
    nodes = {n.name for n in load_nodes("co1").get_nodes()}
    held: list[set[str]] = []
    real = guests.watched

    def script(*a: Any, **kw: Any) -> int:
        held.append(set(vm_claim._held))
        return real(*a, **kw)

    guests.watched = script  # type: ignore[method-assign]
    assert command(*argv) == 0
    assert held == [nodes]
    capsys.readouterr()
    guests.sent.clear()

    def check(name: str, *a: Any, **kw: Any) -> None:
        if name == "co1-oss":
            raise vm_claim.ClaimHeld("co1-oss is claimed")

    with patch.object(vm_claim, "check", side_effect=check):
        assert command(*argv) == EXIT_ERROR
    assert "co1-oss is claimed" in capsys.readouterr().err

    def moved(c: ClusterInfo, doing: str) -> None:
        raise RuntimeError(f"{c.name}'s targets moved")

    with patch.object(cluster_failover, "require_no_moved_facets", moved):
        assert command(*argv) == EXIT_ERROR
    assert "co1's targets moved" in capsys.readouterr().err
    assert not guests.sent


@pytest.mark.parametrize(
    ("argv", "runs_on"),
    [
        (["llmount", "v"], "v"),
        (["cluster", "llmount", "co1"], "co1-cli"),
        # On the whole cluster, from a node that the mount does not name.
        (["llmount", "co1-mds"], "co1-cli"),
    ],
)
def test_not_while_a_suite_runs(
    guests: Guests,
    argv: list[str],
    runs_on: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The suite's start has let go of the nodes, and auster may still be
    formatting."""
    check = suite_run.active_run_check()
    says = "a suite is running on this VM: sanity-1"
    busy = subprocess.CompletedProcess([], 125, "", says)
    guests.instead = lambda name, cmd: (
        busy if name == runs_on and cmd.startswith(check) else None
    )
    with patch.object(lustre_mount, "_node_state", lambda name: "up"):
        assert command(*argv) == EXIT_ERROR
    err = capsys.readouterr().err
    assert says in err and "Failed to" not in err
    assert not guests.ran
    # Nothing else is sent to a node before that is known.
    assert {cmd.startswith(check) for _, cmd, _ in guests.sent} == {True}


# === the time limit ===


class TestLimit:
    def test_grows_with_targets(self) -> None:
        limit = lustre_mount.llmount_timeout
        assert limit(8) > limit(3)

    def test_zfs_gets_more(self) -> None:
        """1 MDT + 4 OSTs on ZFS took about 10 minutes."""
        limit = lustre_mount.llmount_timeout
        assert limit(5, zfs=True) >= 900
        assert limit(5, zfs=True) > limit(5)

    def test_no_disks_is_the_framework_default(self) -> None:
        limit = lustre_mount.llmount_timeout
        assert limit(0) == limit(3)

    @pytest.mark.parametrize(
        ("counts", "want"),
        [
            # A fixed 180s killed llmount.sh on ZFS with 4 MDTs and 4 OSTs.
            (
                "targets 4 4\nbackends zfs",
                lustre_mount.llmount_timeout(8, zfs=True),
            ),
            # --ost-count's, whatever disks the VM has.
            (
                "targets 4 10\nbackends ldiskfs",
                lustre_mount.llmount_timeout(14),
            ),
            # One role on ZFS, by --ost-fstype.
            (
                "targets 1 2\nbackends ldiskfs zfs",
                lustre_mount.llmount_timeout(3, zfs=True),
            ),
        ],
    )
    def test_comes_from_what_the_guest_will_mount(
        self, both: Any, guests: Guests, counts: str, want: int
    ) -> None:
        guests.counts = counts
        c = ClusterInfo.load("one")
        c.nodes[0]["mdt_disks"], c.ost_count = map(int, counts.split()[1:3])
        c.save()
        guests.mounted[both[2]] = "99 1"
        assert command(*both[0]) == 0
        assert guests.limit() == want

    def test_the_option_wins(self, both: Any, guests: Guests) -> None:
        for argv in both[:2]:
            assert command(*argv, "--timeout", "77") == 0
            assert guests.limit() == 77


# === a script that fails, hangs, or loses its node ===


def test_a_failed_script(
    both: Any, guests: Guests, capsys: pytest.CaptureFixture[str]
) -> None:
    guests.status["llmount.sh"] = 5
    assert command(*both[0]) == EXIT_ERROR
    assert "llmount.sh failed (rc=5)" in capsys.readouterr().err
    # Nothing is checked, and the page cache stays for the next try.
    assert guests.sent[-1][1] == guests.last()
    assert not _dropped(guests)


class TestTheNodesAreWatched:
    """The scripts wait on a node that died, and ssh on a guest that
    rebooted, so a panic used to show as a timeout."""

    @pytest.fixture(autouse=True)
    def _real(
        self,
        both: Any,
        guests: Guests,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.mount, self.unmount, self.node, self.key = both
        self.guests = guests
        guests.up = {self.node}
        self.scripts = {"llmountcleanup.sh": "true", "llmount.sh": "true"}
        self.running = True
        self.opts: list[str] = []
        self.log = tmp_path / f"{self.node}.log"
        self.log.write_text("Kernel panic - not syncing: an earlier one\n")

        def argv(host: str, cmd: str, extra_opts: list[str]) -> list[str]:
            self.opts = extra_opts
            for script, body in self.scripts.items():
                if f"bash {script}" in cmd:
                    return ["bash", "-c", body]
            return ["true"]

        monkeypatch.setattr(lustre_mount._NodeWatch, "run", _WATCH_RUN)
        monkeypatch.setattr(lustre_mount._NodeWatch, "run_all", _WATCH_RUN_ALL)
        monkeypatch.setattr(lustre_mount, "command_argv", argv)
        monkeypatch.setattr(lustre_mount, "is_running", lambda vm: self.running)

    def _panic(self) -> str:
        return f"echo 'Kernel panic - not syncing: LBUG' >> {shlex.quote(str(self.log))}"

    @pytest.mark.parametrize("script", ["llmount.sh", "llmountcleanup.sh"])
    def test_a_panic_ends_the_wait(
        self, script: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.scripts[script] = f"{self._panic()}; exec sleep 30"
        assert command(*self.mount) == EXIT_ERROR
        err = capsys.readouterr().err
        assert f"{self.node} panicked during {script}" in err
        assert f"crash-collect {self.node}" in err

    def test_a_panic_in_an_unmount(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.scripts["llmountcleanup.sh"] = f"{self._panic()}; exec sleep 30"
        assert command(*self.unmount) == EXIT_ERROR
        err = capsys.readouterr().err
        assert f"{self.node} panicked during llmountcleanup.sh" in err

    def test_a_panic_in_the_sweep_is_reported_as_one(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Regression: it was blamed on llmount.sh, or missed when the
        reboot printed more than the watch keeps."""
        self.guests.up = set()

        def sweep(name: str, cmd: str) -> None:
            if cmd.startswith(lustre_mount.premount_sweep_script()):
                subprocess.run(["bash", "-c", self._panic()], check=True)

        self.guests.instead = sweep
        self.scripts["llmount.sh"] = "echo never >&2"
        assert command(*self.mount) == EXIT_ERROR
        err = capsys.readouterr().err
        assert f"{self.node} panicked during the cleanup before a mount" in err

    def test_a_dead_qemu_ends_the_wait(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.running = False
        self.scripts["llmount.sh"] = "exec sleep 30"
        assert command(*self.mount) == EXIT_ERROR
        assert f"{self.node}'s QEMU exited" in capsys.readouterr().err

    def test_a_timeout_says_what_to_do(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.scripts["llmount.sh"] = "exec sleep 30"
        assert command(*self.mount, "--timeout", "1") == EXIT_TIMEOUT
        err = capsys.readouterr().err
        assert "timed out after 1s" in err
        assert "partly mounted" in err
        assert f"ltvm {' '.join(self.mount)} --timeout" in err

    def test_a_cleanup_that_did_not_end_is_no_mount(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        """Regression: llmount.sh then formatted disks that the cleanup was
        still at work on."""
        self.scripts = {
            "llmountcleanup.sh": "exec sleep 30",
            "llmount.sh": "echo never >&2",
        }
        assert command(*self.mount, "--timeout", "1") == EXIT_TIMEOUT
        err = capfd.readouterr().err
        assert "llmountcleanup.sh timed out after 1s" in err
        assert f"ltvm {' '.join(self.mount)} --timeout" in err

        self.guests.up = set()
        late = subprocess.TimeoutExpired("ssh", 1)
        lost = subprocess.CompletedProcess([], 255, "", "connection lost")
        for answer, status, says in (
            (late, EXIT_TIMEOUT, "timed out"),
            (lost, 1, f"failed on {self.node} (rc=255)"),
        ):
            self.guests.instead = lambda name, cmd, answer=answer: (
                answer if "dmsetup" in cmd else None
            )
            assert command(*self.mount) == status
            err = capfd.readouterr().err
            assert f"the cleanup before a mount {says}" in err
            assert "never" not in err

    @pytest.fixture
    def clock(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
        """Time for the watch is the size of this file, in seconds."""
        path = tmp_path / "clock"
        path.write_text("")
        now = SimpleNamespace(monotonic=lambda: float(path.stat().st_size))
        monkeypatch.setattr(lustre_mount, "time", now)
        return path

    def test_the_cleanup_and_the_mount_share_the_limit(
        self, clock: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        takes_60s = f"printf %60s >> {clock}"
        self.scripts = {
            "llmountcleanup.sh": takes_60s,
            "llmount.sh": f"echo began; {takes_60s}",
        }
        assert command(*self.mount, "--timeout", "100") == EXIT_TIMEOUT
        out, err = capfd.readouterr()
        assert "began" in out
        assert "llmount.sh timed out after 100s" in err
        assert command(*self.mount, "--timeout", "130") == 0

    def test_a_script_that_ends_too_late_has_timed_out(
        self, clock: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: the time left was from before the look at the
        nodes, which may have to ask another host."""
        watch = lustre_mount._NodeWatch([self.node], 100)

        def slow(script: str) -> None:
            clock.write_text("x" * 200)
            time.sleep(0.2)  # the script ends before this does

        monkeypatch.setattr(watch, "check", slow)
        self.scripts["llmount.sh"] = (
            f"until [ -s {clock} ]; do sleep 0.01; done"
        )
        with pytest.raises(subprocess.TimeoutExpired):
            watch.run(self.node, "bash llmount.sh", "llmount.sh")

    def test_another_host_is_not_waited_for_past_the_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        waits: list[float] = []

        def ask(host: str, args: list[str], *, timeout: float) -> Any:
            waits.append(timeout)
            raise subprocess.TimeoutExpired("ssh", timeout)

        monkeypatch.setattr(remote_host, "host_of", lambda vm: "h")
        monkeypatch.setattr(remote_host, "run_host_ltvm", ask)
        monkeypatch.setattr(remote_host, "_LISTS", {})
        monkeypatch.setattr(remote_host.ConsoleWatch, "PERIOD", 0.0)
        watch = lustre_mount._NodeWatch([self.node], 5)
        waits.clear()
        watch.check("llmount.sh")
        assert len(waits) == 2 and max(waits) <= 5

    def test_an_earlier_panic_is_not_this_mounts(self) -> None:
        assert command(*self.mount) == 0
        # ssh itself notices a guest that is gone.
        assert "ServerAliveInterval=10" in self.opts

    @pytest.mark.parametrize("rc", [0, 3])
    @pytest.mark.parametrize("which", [0, 1], ids=["mount", "unmount"])
    def test_json_is_all_of_stdout(
        self,
        rc: int,
        which: int,
        capfd: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--json was ignored: the script's output was all of stdout.  The
        document has the script's status; ltvm's own is 1."""
        script = ("llmount.sh", "llmountcleanup.sh")[which]
        self.scripts[script] = f"echo script output; exit {rc}"
        # capfd's own sys.stdout does not go through fd 1.
        monkeypatch.setattr(sys, "stdout", open(1, "w", closefd=False))
        argv = (self.mount, self.unmount)[which]
        assert command(*argv, "--json") == (EXIT_ERROR if rc else 0)
        sys.stdout.flush()
        out, err = capfd.readouterr()
        action = "unmount" if which else "mount"
        assert json.loads(out) == {
            self.key: argv[-1],
            "action": action,
            "rc": rc,
        }
        assert "script output" in err

    def test_the_output_comes_as_it_runs(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        """The cleanup's is noise, and is dropped."""
        self.scripts = {k: f"echo {k} says" for k in self.scripts}
        assert command(*self.mount) == 0
        out = capfd.readouterr().out
        assert "llmount.sh says" in out
        assert "llmountcleanup.sh says" not in out


# === the check after a mount ===


class TestTheMountIsChecked:
    """llmount.sh exiting 0 is not proof: v2_15_8's ignored --server-only,
    and master's prints its usage and exits 0 on an option it lacks."""

    def test_nothing_mounted(
        self, both: Any, guests: Guests, capsys: pytest.CaptureFixture[str]
    ) -> None:
        guests.mounted[both[2]] = "0 0"
        assert command(*both[0]) == EXIT_ERROR
        err = capsys.readouterr().err
        assert f"0 of 3 targets are mounted ({both[2]} 0)" in err
        assert f"no client is mounted on {both[2]}" in err

    def test_a_missing_target(
        self, guests: Guests, capsys: pytest.CaptureFixture[str]
    ) -> None:
        guests.mounted["co1-oss"] = "1 0"
        assert command("cluster", "llmount", "co1") == EXIT_ERROR
        err = capsys.readouterr().err
        assert "2 of 3 targets" in err and "co1-oss 1" in err

    def test_the_osts_of_a_cluster_without_an_oss(
        self, guests: Guests, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Regression: they are on the client, and were taken for lost."""
        nodes = [
            {"name": "co1-mds", "roles": ["mgs", "mds"], "mdt_disks": 1},
            {"name": "co1-cli", "roles": ["client"]},
        ]
        ClusterInfo("co1", nodes).save()
        guests.counts = "targets 1 2\nbackends ldiskfs"
        guests.mounted |= {"co1-mds": "1 0", "co1-cli": "2 1"}
        assert command("cluster", "llmount", "co1") == 0
        guests.mounted["co1-cli"] = "1 1"
        assert command("cluster", "llmount", "co1") == EXIT_ERROR
        err = capsys.readouterr().err
        assert "2 of 3 targets are mounted (co1-cli 1, co1-mds 1)" in err

    def test_an_mgt_of_its_own_is_a_target(
        self, guests: Guests, capsys: pytest.CaptureFixture[str]
    ) -> None:
        nodes = [
            {"name": "co1-mds", "roles": ["mgs"]},
            {"name": "co1-oss", "roles": ["mds", "oss"]}
            | {"mdt_disks": 2, "ost_disks": 3},
            {"name": "co1-cli", "roles": ["client"]},
        ]
        ClusterInfo("co1", nodes).save()
        guests.counts = "targets 2 3\nbackends ldiskfs"
        guests.mounted |= {"co1-mds": "0 0", "co1-oss": "5 0"}
        assert command("cluster", "llmount", "co1") == EXIT_ERROR
        assert "5 of 6 targets" in capsys.readouterr().err
        guests.mounted["co1-mds"] = "1 0"
        assert command("cluster", "llmount", "co1") == 0

    def test_every_client_of_a_cluster(
        self, guests: Guests, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Regression: only the one that llmount.sh ran on was looked at."""
        guests.mounted["co1-cli2"] = "0 0"
        assert command("cluster", "llmount", "co1") == EXIT_ERROR
        assert "no client is mounted on co1-cli2;" in capsys.readouterr().err

    def test_no_client(
        self, both: Any, guests: Guests, capsys: pytest.CaptureFixture[str]
    ) -> None:
        guests.mounted[both[2]] = "3 0"
        assert command(*both[0]) == EXIT_ERROR
        err = capsys.readouterr().err
        assert f"no client is mounted on {both[2]}" in err
        assert command(*both[0], "--server-only") == 0
        guests.mounted[both[2]] = "3 1"
        assert command(*both[0], "--server-only") == EXIT_ERROR
        err = capsys.readouterr().err
        assert f"a client is mounted on {both[2]} too" in err

    def test_an_ssh_failure_is_reported_as_one(
        self, both: Any, guests: Guests, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Regression: the empty output of a failed ssh was parsed, and
        reported as "not enough values to unpack"."""
        failed = subprocess.CompletedProcess(
            [], 255, "", "ssh: connect to host 10.0.0.1 port 22: No route\n"
        )
        guests.instead = lambda name, cmd: (
            failed if mount_check.DONE in cmd else None
        )
        assert command(*both[0]) == EXIT_ERROR
        err = capsys.readouterr().err
        assert f"on {both[2]}" in err
        assert "rc=255" in err
        assert "No route" in err
        assert "unpack" not in err

    def test_an_unmount_is_not_checked(self, both: Any, guests: Guests) -> None:
        guests.mounted[both[2]] = "0 0"
        assert command(*both[1]) == 0
        assert not _dropped(guests)

    def test_pi_disks_without_pi(
        self,
        both: Any,
        guests: Guests,
        capfd: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        vm = VMInfo.load(both[2])
        vm.ost_pi = "512"
        vm.save()
        monkeypatch.setattr(sys, "stdout", open(1, "w", closefd=False))
        no_pi = RuntimeError("no PI")
        with (
            patch("ltvm_pkg.nvme_pi.verify_mount", side_effect=no_pi),
            patch("ltvm_pkg.nvme_pi.require_devices"),
        ):
            assert command(*both[0], "--json") == EXIT_ERROR
        sys.stdout.flush()
        out, err = capfd.readouterr()
        assert out == ""
        said, _ = json.JSONDecoder().raw_decode(err[err.index("{") :])
        assert said == {"error": "no PI"}


def test_the_page_cache_is_dropped_on_every_node(
    guests: Guests, capsys: pytest.CaptureFixture[str]
) -> None:
    """A node that fails is a warning."""
    guests.instead = lambda name, cmd: (
        subprocess.CompletedProcess(
            [], 1, guests.checked(name, real=False), "Permission denied\n"
        )
        if name == "co1-oss" and mount_check.DROP_PAGE_CACHE in cmd
        else None
    )
    assert command("cluster", "llmount", "co1") == 0
    assert _dropped(guests) == {"co1-mds", "co1-oss", "co1-cli", "co1-cli2"}
    out, err = capsys.readouterr()
    assert "Dropped the page cache on co1-mds, co1-cli, co1-cli2 (" in out
    assert "page cache on co1-oss: Permission denied" in err


# === real NIDs ===


class TestRealNids:
    """A setting of the nodes: a mount turns it on or off on all of them,
    or leaves it, and checks that Lustre uses it."""

    ALL = {"co1-mds", "co1-oss", "co1-cli", "co1-cli2"}
    MOUNT = ("cluster", "llmount", "co1")

    @pytest.mark.parametrize("up", [False, True])
    def test_on_until_turned_off(
        self,
        both: Any,
        guests: Guests,
        up: bool,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        mount, _, node, _ = both
        guests.up = {node} if up else set()
        assert command(*mount, "--real-nids") == 0
        assert guests.loaded == guests.real_nids == {node}
        assert "on until --no-real-nids" in capsys.readouterr().out
        # The one line for somebody who has forgotten it, or never knew.
        assert command(*mount) == 0
        assert guests.loaded == {node}
        assert real_nids.KEPT in capsys.readouterr().out
        assert command(*mount, "--no-real-nids") == 0
        assert guests.loaded == guests.real_nids == set()
        assert "real NIDs are off" in capsys.readouterr().out
        assert command(*mount) == 0
        assert "real NIDs" not in capsys.readouterr().out
        assert guests.loaded == set()

    def test_every_node_of_a_cluster(self, guests: Guests) -> None:
        for up in (set(), {"co1-cli"}):
            guests.up = up
            assert command(*self.MOUNT, "--real-nids") == 0
            assert guests.loaded == self.ALL
            assert command(*self.MOUNT, "--no-real-nids") == 0
            assert not guests.real_nids

    def test_a_node_that_lost_it_gets_it_back(
        self, guests: Guests, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """One that was reimaged or made again."""
        for up in (set(), {"co1-cli"}):
            guests.up = up
            guests.real_nids = {"co1-oss", "co1-cli"}
            assert command(*self.MOUNT) == 0
            assert guests.loaded == guests.real_nids == self.ALL
            out = capsys.readouterr().out
            assert out.count("real NIDs") == 1
            assert f"co1: {real_nids.KEPT}.  co1-cli2, co1-mds did not" in out
        # A Lustre that does not use them says how to turn them off, and
        # leaves the nodes as they were.
        guests.lu_21736 = False
        guests.real_nids = {"co1-oss"}
        assert command(*self.MOUNT) == EXIT_ERROR
        err = capsys.readouterr().err
        assert "LU-21736" in err and "--no-real-nids turns them off" in err
        assert guests.real_nids == {"co1-oss"}
        assert command(*self.MOUNT, "--no-real-nids") == 0
        assert not guests.real_nids

    @pytest.mark.parametrize(
        ("was", "options", "says"),
        [
            (False, ["--real-nids"], "real NIDs are off, as before"),
            (True, [], "--no-real-nids turns them off"),
        ],
    )
    def test_a_lustre_that_does_not_use_them(
        self,
        both: Any,
        guests: Guests,
        was: bool,
        options: list[str],
        says: str,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Lustre comes down again and the setting is as it was."""
        mount, _, node, _ = both
        guests.lu_21736 = False
        guests.real_nids = {node} if was else set()
        assert command(*mount, *options) == EXIT_ERROR
        err = capsys.readouterr().err
        assert f"{node}: 0@lo" in err
        assert "LU-21736" in err and "73312" in err
        assert "Lustre is unmounted again" in err
        assert says in err
        assert guests.scripts()[-1] == ("llmountcleanup.sh", node)
        assert guests.real_nids == ({node} if was else set())
        # Nobody is told of it without the setting.
        assert command(*mount, "--no-real-nids") == 0

    def test_a_mount_that_fails_puts_it_back(
        self, both: Any, guests: Guests
    ) -> None:
        mount, _, node, _ = both
        guests.status["llmount.sh"] = 5
        assert command(*mount, "--real-nids") == EXIT_ERROR
        assert not guests.real_nids
        guests.real_nids = {node}
        assert command(*mount, "--no-real-nids") == EXIT_ERROR
        assert guests.real_nids == {node}
        # It was not taken down: only what runs on 0@lo is.
        assert guests.scripts()[-1] == ("llmount.sh", node)

    @pytest.mark.parametrize("on", [True, False])
    @pytest.mark.parametrize("node", ["co1-cli", "co1-oss"])
    @pytest.mark.parametrize("up", [set(), {"co1-cli"}])
    def test_a_node_that_cannot_change_it(
        self,
        guests: Guests,
        on: bool,
        node: str,
        up: set[str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Regression: nobody looked, so --no-real-nids said "off" and
        mounted with them on."""
        before = set() if on else set(self.ALL)
        guests.up, guests.read_only = up, {node}
        guests.real_nids = set(before)
        option = "--real-nids" if on else "--no-real-nids"
        assert command(*self.MOUNT, option) == EXIT_ERROR
        err = capsys.readouterr().err
        assert f"cannot change {real_nids.CONF} on {node}" in err
        assert ("llmount.sh", "co1-cli") not in guests.scripts()
        assert guests.real_nids == before

    def test_a_setting_that_cannot_be_put_back(
        self, guests: Guests, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def answer(name: str, cmd: str) -> None:
            if guests.ran and guests.ran[-1][0] == "llmount.sh":
                guests.read_only = {"v"}

        guests.instead = answer
        guests.status["llmount.sh"] = 5
        assert command("llmount", "v", "--real-nids") == EXIT_ERROR
        err = capsys.readouterr().err
        assert "real NIDs are not off again on v: Read-only" in err

    def test_an_interrupt_puts_it_back_too(
        self, guests: Guests, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: one in the unmount that follows a failed check left
        it on, for the next plain mount to fail on."""
        guests.lu_21736 = False
        run = lustre_mount._NodeWatch.run

        def interrupted(watch: Any, node: str, cmd: str, script: str) -> int:
            if guests.ran and script == "llmountcleanup.sh":
                raise KeyboardInterrupt
            return run(watch, node, cmd, script)

        monkeypatch.setattr(lustre_mount._NodeWatch, "run", interrupted)
        with pytest.raises(KeyboardInterrupt):
            command("llmount", "v", "--real-nids")
        assert guests.ran and not guests.real_nids

    def test_a_failover_partner_that_waits(
        self, guests: Guests, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Every node is asked, and one that has nothing mounted may still
        say that it has no problem."""
        guests.mounted |= {"co1-mds": "3 0", "co1-oss": "0 0"}
        assert command(*self.MOUNT, "--real-nids") == 0
        said = f"mounts 0 0\n{mount_check.PROBLEM} bad\n{mount_check.DONE}\n"
        guests.instead = lambda name, cmd: (
            subprocess.CompletedProcess([], 0, said, "")
            if mount_check.DONE in cmd and name == "co1-oss"
            else None
        )
        assert command(*self.MOUNT) == EXIT_ERROR
        assert "co1-oss: bad" in capsys.readouterr().err

    @pytest.mark.parametrize("option", ["--real-nids", "--no-real-nids"])
    def test_an_unmount_does_not_take_it(
        self,
        both: Any,
        guests: Guests,
        option: str,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert command(*both[0], "--cleanup", option) == EXIT_ERROR
        assert f"{option} has no effect" in capsys.readouterr().err
        assert not guests.sent

    def _deployed(self, name: str, *words: str) -> None:
        deploy = ["deploy-lustre"] if name == "v" else ["cluster", "deploy"]
        args = ltvm.build_parser().parse_args([*deploy, name, *words])
        lustre_mount.before_deploy(load_nodes(name), args)
        with patch.object(
            lustre_mount, "_leave_unmounted", new=_LEAVE_UNMOUNTED
        ):
            lustre_mount.after_deploy(load_nodes(name), args, "rhel")

    @pytest.mark.parametrize("name", ["v", "co1"])
    def test_a_deploy_without_a_mount(
        self, guests: Guests, name: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Nothing would have checked --real-nids.  A setting that is on
        is named, as a mount by hand in the guest uses it unchecked."""
        with pytest.raises(SystemExit):
            self._deployed(name, "--real-nids")
        assert "--real-nids needs --mount" in capsys.readouterr().err
        assert not guests.sent
        self._deployed(name)
        assert capsys.readouterr().out == ""
        # The reminder is no reason to fail a deploy that went well.
        slow = subprocess.TimeoutExpired("ssh", 60)
        guests.instead = lambda node, cmd: (
            slow if real_nids.READ in cmd else None
        )
        self._deployed(name)
        assert capsys.readouterr().out == ""
        guests.instead = lambda node, cmd: None
        nodes = {"v"} if name == "v" else self.ALL
        guests.real_nids = set(nodes)
        self._deployed(name)
        out = capsys.readouterr().out
        assert f"{', '.join(sorted(nodes))}: {real_nids.KEPT}" in out
        assert guests.real_nids == nodes
        guests.read_only = {"v", "co1-oss"}
        node = "v" if name == "v" else "co1-oss"
        why = f"cannot turn real NIDs off on {node}: Read-only"
        with pytest.raises(CommandError, match=why):
            self._deployed(name, "--no-real-nids")
        guests.read_only = set()
        self._deployed(name, "--no-real-nids")
        assert not guests.real_nids
        assert not guests.ran

    @pytest.mark.parametrize("name", ["v", "co1"])
    def test_a_deploy_with_a_mount(self, guests: Guests, name: str) -> None:
        self._deployed(name, "--mount", "--real-nids")
        assert guests.loaded == ({"v"} if name == "v" else self.ALL)


# === the guest's side of the look, run here ===


def _look_at(
    tmp_path: Path, guests: Guests, name: str, config: str, mounts: str = ""
) -> lustre_mount._Found:
    """_look()'s own shell, over a stand-in /sys, /proc and local.sh."""
    lib = tmp_path / "lib"
    (lib / "tests/cfg").mkdir(parents=True, exist_ok=True)
    (lib / "tests/cfg/local.sh").write_text(config)
    (tmp_path / "mounts").write_text(mounts)
    (tmp_path / "module").mkdir(exist_ok=True)

    def run(name: str, cmd: str) -> subprocess.CompletedProcess[str]:
        cmd = cmd.replace("/sys/module", str(tmp_path / "module"))
        cmd = cmd.replace("/proc/mounts", str(tmp_path / "mounts"))
        return subprocess.run(
            ["bash", "-c", cmd], capture_output=True, text=True, check=True
        )

    guests.instead = run
    c = load_nodes(name)
    with (
        patch.object(lustre_mount, "lustre_libdir", lambda family: str(lib)),
        patch.object(local_sh, "lustre_libdir", lambda family: str(lib)),
    ):
        return lustre_mount._look(c, c.local_node(), "rhel")


@pytest.mark.parametrize(
    ("module", "mounts", "up"),
    [
        ("", "", False),
        ("libcfs", "", True),
        ("ldiskfs", "", True),
        ("", "/dev/vdb /mnt/lustre-mds1 lustre_tgt rw 0 0\n", True),
    ],
)
def test_whether_lustre_is_up(
    guests: Guests, tmp_path: Path, module: str, mounts: str, up: bool
) -> None:
    (tmp_path / "module").mkdir()
    if module:
        (tmp_path / "module" / module).mkdir()
    assert _look_at(tmp_path, guests, "v", "", mounts).up == ["v"] * up


@needs_gnu_sed
def test_the_targets_are_read_from_what_llmount_reads(
    guests: Guests, tmp_path: Path
) -> None:
    stock = "MDSCOUNT=${MDSCOUNT:-1}\nOSTCOUNT=${OSTCOUNT:-2}\nFSTYPE=ldiskfs\n"
    found = _look_at(tmp_path, guests, "v", stock)
    assert (found.targets, found.zfs) == (3, False)
    # As a deploy with --ost-count and --fstype leaves it.
    disks = (
        "# --- VM disk configuration (generated by ltvm deploy) ---\n"
        "# --- END VM disk configuration ---\n"
    )
    vm = VMInfo.load("v")
    block = local_sh.osts_block(vm, 7, None) + local_sh.fstype_block("zfs")
    found = _look_at(tmp_path, guests, "v", stock + disks + block)
    assert (found.targets, found.zfs) == (8, True)

    c = load_nodes("co1")
    sh = stock + generate_local_sh(c, fstypes={"ost": "zfs"})
    found = _look_at(tmp_path, guests, "co1", sh)
    assert (found.targets, found.zfs) == (3, True)
    sh = stock + generate_local_sh(c, ost_count=6)
    # The record follows once every node has the file, so a deploy that
    # stopped before that leaves this one alone with it.
    with pytest.raises(SystemExit):
        _look_at(tmp_path, guests, "co1", sh)
    assert isinstance(c, ClusterInfo)
    c.ost_count = 6
    c.save()
    assert _look_at(tmp_path, guests, "co1", sh).targets == 7
    with pytest.raises(SystemExit):
        _look_at(tmp_path, guests, "co1", sh.replace(CLUSTER, "# "))


class TestServerOnlyMountScript:
    """What --server-only runs in the guest, run here against stand-in
    scripts."""

    _FRAMEWORK = (
        "init_test_env() { echo init; }\n"
        "formatall() { echo formatall; }\n"
        'setupall() { echo "setupall $*"; }\n'
    )

    def _run(self, tmp_path: Path, llmount: str) -> str:
        tests = tmp_path / "tests"
        tests.mkdir()
        (tests / "llmount.sh").write_text(llmount)
        (tests / "test-framework.sh").write_text(self._FRAMEWORK)
        r = subprocess.run(
            ["bash", "-c", lustre_mount._SERVER_ONLY_MOUNT, "llmount.sh"],
            cwd=tests,
            env={"LUSTRE": str(tmp_path), "PATH": os.environ["PATH"]},
            capture_output=True,
            text=True,
            check=True,
        )
        return r.stdout

    def test_a_llmount_that_knows_the_option_gets_it(
        self, tmp_path: Path
    ) -> None:
        out = self._run(
            tmp_path,
            '# --server-only) set -- "$@" -S;;\necho "llmount $*"\n',
        )
        assert out == "llmount --server-only\n"

    def test_an_older_llmount_is_done_without_it(self, tmp_path: Path) -> None:
        """v2_15_8's llmount.sh passes --server-only to init_test_env,
        which prints its usage and exits 0 having mounted nothing."""
        out = self._run(tmp_path, "echo 'never run'\n")
        assert "never run" not in out
        assert out.splitlines()[1:] == [
            "init",
            "formatall",
            "setupall server_only",
        ]


def test_the_cleanup_is_a_subshell() -> None:
    """Two parentheses together are an arithmetic command."""
    script = lustre_mount.premount_cleanup_script(LIB)
    assert script.startswith("( ( ")
    subprocess.run(["bash", "-n", "-c", script], check=True)


class TestSweep:
    """What frees the disks for a format, whichever backend is next."""

    def test_a_target_that_hangs_does_not_keep_the_others_up(
        self, tmp_path: Path
    ) -> None:
        """As in a deploy's unload, which has the same shell.  The client
        is first, and each target ends only once the other was tried."""
        mounts, log = tmp_path / "mounts", tmp_path / "log"
        mounts.write_text(
            "/dev/a /mnt/ost1 lustre_tgt rw 0 0\n"
            "/dev/b /mnt/ost2 lustre_tgt rw 0 0\n"
            "1@tcp:/lustre /mnt/lustre lustre rw 0 0\n"
        )
        script = (
            # A Mac has none.
            "command -v tac > /dev/null || tac() { tail -r; }\n"
            f'umount() {{ echo "$2" >> {log}; case $2 in */ost*) '
            f"until [ $(grep -c ost {log}) = 2 ]; do sleep 0.01; done; esac; "
            f"}}\n{deploy.FORCE_UNMOUNT}"
        ).replace("/proc/mounts", str(mounts))
        subprocess.run(["bash", "-c", script], check=True, timeout=20)
        first, *targets = log.read_text().split()
        assert first == "/mnt/lustre"
        assert {"/mnt/ost1", "/mnt/ost2"} <= set(targets)
        assert deploy.FORCE_UNMOUNT in lustre_mount.premount_sweep_script()
        assert deploy.FORCE_UNMOUNT in deploy._UNLOAD_SCRIPT

    def test_zpools_are_exported(self) -> None:
        """An imported pool holds its vdev open, so the next format fails
        with "apparently in use by the system".  Whatever is formatted
        next: going back to ldiskfs is when the pools are still there."""
        script = lustre_mount.premount_sweep_script()
        assert "zpool export" in script
        assert "zpool list" in script
        assert "command -v zpool" in script
        assert "dmsetup remove_all" in script

    def test_zfs_module_is_dropped_after_lustre_rmmod(self) -> None:
        """llmount.sh reloads zfs.ko, and this is what makes a
        newly-deployed ZFS of a different version actually take effect.
        Order matters: osd_zfs sits on top of it."""
        script = lustre_mount.premount_sweep_script()
        assert script.index("lustre_rmmod") < script.index("modprobe -r zfs")

    def test_export_not_destroy(self) -> None:
        """formatall reformats with --reformat anyway; destroying would
        discard a pool someone deliberately left in place."""
        assert "zpool destroy" not in lustre_mount.premount_sweep_script()
