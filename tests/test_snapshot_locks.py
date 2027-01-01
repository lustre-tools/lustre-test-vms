"""start, stop, set and cluster deploy against a memory snapshot.

A snapshot or restore holds every node's deploy lock while it saves or
puts back the node's RAM and disks.  A start, stop or set run by hand
on the node in that time must be refused, not run alongside it: a start
would open the overlay while the restore applies its internal snapshot,
a stop would kill the QEMU the restore just loaded, and a set would
change the .info the restore checked.  A cluster deploy must hold its
nodes' locks until the cluster record is written, so a snapshot never
records nodes deployed under a stale record.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import (
    fast_copy,
    lustre_mount,
    mem_snapshot,
    vm_claim,
    vm_cluster,
    vm_commands,
    vm_net,
)
from ltvm_pkg.vm_state import ClusterInfo, VMInfo


@pytest.fixture
def vm_dirs(tmp_path: Path) -> Any:
    sockets = tmp_path / "sockets"
    overlays = tmp_path / "overlays"
    for d in (sockets, overlays):
        d.mkdir()
    with (
        patch("ltvm_pkg.vm_state.VM_DIR", tmp_path),
        patch("ltvm_pkg.vm_state.SOCKETS", sockets),
        patch("ltvm_pkg.vm_state.OVERLAYS", overlays),
        patch("ltvm_pkg.vm_commands.SOCKETS", sockets),
        patch("ltvm_pkg.vm_commands.OVERLAYS", overlays),
        patch("ltvm_pkg.vm_cluster.SOCKETS", sockets),
    ):
        yield sockets


def _vm(name: str = "co5-a") -> VMInfo:
    vm = VMInfo(name=name, ip="192.0.2.10", vcpus=2, mem=2048)
    vm.save()
    return vm


def _snapshotting(vm: VMInfo) -> Any:
    """The lock that a restore of *vm* in another process holds."""
    return vm_claim.deploy_lock(vm.name, doing="restore")


class TestStart:
    def _start(self, vm: VMInfo, launch: MagicMock) -> None:
        with (
            patch.object(vm_commands, "_require_manageable"),
            patch.object(vm_commands, "is_running", return_value=False),
            patch.object(vm_commands, "launch_qemu", launch),
            patch.object(vm_commands, "provision_vm_ssh"),
            patch.object(vm_commands, "check_layout"),
            patch.object(vm_commands, "_seed_kdump_boot"),
            patch.object(vm_commands, "_check_nic_numa"),
            patch.object(vm_commands, "_check_shmrdma_nics"),
            patch.object(vm_commands, "_check_p2pmem"),
        ):
            vm_commands.cmd_start(argparse.Namespace(names=[vm.name], wait=0))

    def test_refused_during_a_restore(
        self, vm_dirs: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        vm = _vm()
        launch = MagicMock()
        with _snapshotting(vm), pytest.raises(SystemExit):
            self._start(vm, launch)
        launch.assert_not_called()
        assert "restore" in capsys.readouterr().err

    def test_holds_the_lock_while_it_launches(self, vm_dirs: Any) -> None:
        vm = _vm()

        def launch(v: VMInfo, **kw: Any) -> None:
            with pytest.raises(vm_claim.DeployInProgress, match="start"):
                vm_claim.require_no_deploy([v.name])

        self._start(vm, MagicMock(side_effect=launch))
        vm_claim.require_no_deploy([vm.name])

    def test_running_vm_is_left_alone(self, vm_dirs: Any) -> None:
        """A start of a VM already running does nothing, so a deploy
        holding it does not refuse it."""
        vm = _vm()
        launch = MagicMock()
        with (
            vm_claim.deploy_lock(vm.name),
            patch.object(vm_commands, "_require_manageable"),
            patch.object(vm_commands, "is_running", return_value=True),
            patch.object(vm_commands, "launch_qemu", launch),
        ):
            vm_commands.cmd_start(argparse.Namespace(names=[vm.name], wait=0))
        launch.assert_not_called()


class TestStop:
    def _stop(self, vm: VMInfo, kill: MagicMock) -> None:
        with (
            patch.object(vm_commands, "_require_manageable"),
            patch.object(vm_commands, "_require_signalable"),
            patch.object(vm_commands, "_sync_guests"),
            patch.object(vm_commands, "kill_qemu", kill),
        ):
            vm_commands.cmd_stop(argparse.Namespace(names=[vm.name]))

    def test_refused_during_a_restore(self, vm_dirs: Any) -> None:
        vm = _vm()
        kill = MagicMock()
        with _snapshotting(vm), pytest.raises(SystemExit):
            self._stop(vm, kill)
        kill.assert_not_called()

    def test_one_busy_node_stops_none(self, vm_dirs: Any) -> None:
        a, b = _vm("co5-a"), _vm("co5-b")
        kill = MagicMock()
        with (
            _snapshotting(b),
            patch.object(vm_commands, "_require_manageable"),
            patch.object(vm_commands, "_require_signalable"),
            patch.object(vm_commands, "_sync_guests"),
            patch.object(vm_commands, "kill_qemu", kill),
            pytest.raises(SystemExit),
        ):
            vm_commands.cmd_stop(argparse.Namespace(names=[a.name, b.name]))
        kill.assert_not_called()

    def test_holds_the_lock_while_it_kills(self, vm_dirs: Any) -> None:
        vm = _vm()

        def kill(v: VMInfo) -> None:
            with pytest.raises(vm_claim.DeployInProgress):
                vm_claim.require_no_deploy([v.name])

        self._stop(vm, MagicMock(side_effect=kill))


class TestSet:
    def _set(self, vm: VMInfo) -> None:
        ns = argparse.Namespace(name=vm.name, vcpus=4, mem=None)
        with patch.object(vm_commands, "is_running", return_value=False):
            vm_commands.cmd_set(ns)

    def test_refused_during_a_restore(self, vm_dirs: Any) -> None:
        vm = _vm()
        with _snapshotting(vm), pytest.raises(SystemExit):
            self._set(vm)
        assert VMInfo.load(vm.name).vcpus == 2

    def test_sets_when_free(self, vm_dirs: Any) -> None:
        vm = _vm()
        self._set(vm)
        assert VMInfo.load(vm.name).vcpus == 4
        vm_claim.require_no_deploy([vm.name])


class TestWhoHoldsIt:
    def test_a_memory_snapshot_holds_every_node(self, vm_dirs: Any) -> None:
        names = ["co5-a", "co5-b"]
        with mem_snapshot._locked([_vm(n) for n in names], "restore"):
            for name in names:
                with pytest.raises(vm_claim.DeployInProgress, match=name):
                    vm_claim.require_no_deploy([name])
        vm_claim.require_no_deploy(names)

    @pytest.mark.parametrize("doing", vm_claim._DOINGS)
    def test_the_refusal_names_what_runs(self, doing: str) -> None:
        with (
            vm_claim.deploy_lock("co5-a", doing=doing),
            pytest.raises(vm_claim.DeployInProgress) as e,
            vm_claim.deploy_lock("co5-a", doing="start"),
        ):
            pass
        a = "an" if doing == "unmount" else "a"
        assert f"co5-a is busy: {a} {doing} of it is running" in str(e.value)

    def test_a_word_it_does_not_know_is_a_bug(self) -> None:
        """A reimage was missing from the list, so the refusal called it
        a deploy."""
        with (
            pytest.raises(ValueError, match="'mend' is not in"),
            vm_commands._in_hand(["co5-a"], "mend"),
        ):
            pass


class TestClusterDeploy:
    """The nodes stay locked until the cluster record is written."""

    def _deploy(self, tmp_path: Path, configure: Any, **kw: Any) -> None:
        class _TC:
            os_family = "rhel"

        cluster = ClusterInfo(
            name="co5",
            nodes=[
                {"name": "co5-mds", "roles": ["mgs", "mds"]},
                {"name": "co5-c1", "roles": ["client"]},
            ],
        )
        node = MagicMock(
            os_id="rocky9",
            arch="x86_64",
            variant="base",
            kernel="/a/kernels/5.14-rhel9.7/vmlinuz",
            ip="10.0.0.5",
        )

        def deploy_one(name: str, *a: Any, **k: Any) -> Any:
            # As deploy_to_vm does: the cluster deploy's own hold must
            # not refuse it.
            with vm_claim.deploy_lock(name):
                pass
            return name, 0, ""

        with (
            patch.object(ClusterInfo, "load", return_value=cluster),
            patch.object(vm_cluster.VMInfo, "load", return_value=node),
            patch.object(vm_cluster, "_validate_lustre_source"),
            patch("ltvm_pkg.target_config.TargetConfig", return_value=_TC()),
            patch.object(
                vm_cluster.subprocess,
                "run",
                return_value=MagicMock(returncode=0),
            ),
            patch.object(
                vm_cluster, "_deploy_one_node", side_effect=deploy_one
            ),
            patch.object(vm_cluster, "probe_mgs_lnet"),
            patch.object(vm_cluster, "_configure_cluster", configure),
        ):
            vm_cluster.cmd_cluster_deploy(
                argparse.Namespace(
                    name="co5",
                    lustre_source=str(tmp_path),
                    **{"mount": False, **kw},
                )
            )

    def test_record_written_under_the_locks(self, tmp_path: Path) -> None:
        held: list[str] = []

        def configure(*a: Any, **k: Any) -> None:
            for name in ("co5-mds", "co5-c1"):
                with pytest.raises(vm_claim.DeployInProgress):
                    vm_claim.require_no_deploy([name])
                held.append(name)

        self._deploy(tmp_path, MagicMock(side_effect=configure))
        assert held == ["co5-mds", "co5-c1"]
        vm_claim.require_no_deploy(["co5-mds", "co5-c1"])

    def test_connections_close_before_the_mount(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One left open would hold a timewarp node's clock."""
        monkeypatch.delenv("LTVM_DEPLOY_COPY")
        closed: list[str] = []

        class Session:
            broken = ""

            def __init__(self, host: str, timeout: int) -> None:
                self.host = host

            def lost(self) -> str:
                return ""

            def close(self) -> None:
                closed.append(self.host)

        monkeypatch.setattr(fast_copy, "GuestSession", Session)

        def configure(*a: Any, **k: Any) -> None:
            assert vm_net.SESSIONS and not closed

        def mount(*a: Any) -> None:
            assert closed and not vm_net.SESSIONS

        with patch.object(lustre_mount, "mount", side_effect=mount) as called:
            self._deploy(tmp_path, MagicMock(side_effect=configure), mount=True)
        called.assert_called_once()

    def test_server_only_holds_only_its_nodes(self, tmp_path: Path) -> None:
        """--server-only and --client-only still run side by side."""

        def configure(*a: Any, **k: Any) -> None:
            with pytest.raises(vm_claim.DeployInProgress):
                vm_claim.require_no_deploy(["co5-mds"])
            vm_claim.require_no_deploy(["co5-c1"])

        configure_mock = MagicMock(side_effect=configure)
        self._deploy(tmp_path, configure_mock, server_only=True)
        configure_mock.assert_called_once()


class TestHeld:
    def test_inner_lock_passes_under_the_hold(self) -> None:
        with vm_claim.deploy_locks(["co5-a", "co5-b"]):
            with vm_claim.deploy_lock("co5-a"):
                with pytest.raises(vm_claim.DeployInProgress):
                    vm_claim.require_no_deploy(["co5-a"])
            # The inner exit leaves the hold in place.
            with pytest.raises(vm_claim.DeployInProgress):
                vm_claim.require_no_deploy(["co5-a"])
        vm_claim.require_no_deploy(["co5-a", "co5-b"])

    def test_busy_node_releases_the_others(self) -> None:
        with vm_claim.deploy_lock("co5-b"):
            with pytest.raises(vm_claim.DeployInProgress, match="co5-b"):
                with vm_claim.deploy_locks(["co5-a", "co5-b"]):
                    pytest.fail("held a busy node")
        vm_claim.require_no_deploy(["co5-a", "co5-b"])
