"""Two deploys of one Lustre tree must not race on its staging dir.

Seen with two `ltvm cluster deploy --build <tree>` started together: the
second one's build cleared and reinstalled the staging dir while the
first was still tarring it into its nodes ("tar: ./lib: file changed as
we read it", "./etc: File removed before we read it").
"""

from __future__ import annotations

import argparse
import fcntl
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import lustre_build as lb
from ltvm_pkg import lustre_deploy, vm_cluster
from ltvm_pkg.vm_cluster import ClusterInfo
from tests.test_deploy import _mark_staging_fresh, _stub_tc
from tests.test_staging_sources import (
    _TESTS,
    _edit_keeping_old_mtime,
    _tree_and_staging,
)

_KERNEL = "5.14-rhel9.7"


def _lock_state(staging: Path, path: Path | None = None) -> str:
    """How another process would find the staging lock right now."""
    path = path or lb.staging_lock_path(staging)
    if not path.exists():
        return "free"
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return "exclusive"
            return "shared"
        return "free"
    finally:
        os.close(fd)


def _hold(staging: Path, exclusive: bool, entered, release) -> None:
    with lb.staging_lock(staging, exclusive=exclusive):
        entered.set()
        release.wait(10)


class TestStagingLock:
    def test_lock_file_sits_beside_the_staging_dir(
        self, tmp_path: Path
    ) -> None:
        staging = tmp_path / ".ltvm-staging" / "rocky9" / "x86_64" / _KERNEL
        with lb.staging_lock(staging, exclusive=False):
            pass
        lock = lb.staging_lock_path(staging)
        assert lock.parent == staging.parent
        assert lock.is_file()
        assert not staging.exists()

    def test_shared_holders_coexist(self, tmp_path: Path, capsys) -> None:
        staging = tmp_path / "staging"
        with lb.staging_lock(staging, exclusive=False):
            with lb.staging_lock(staging, exclusive=False):
                assert _lock_state(staging) == "shared"
        assert _lock_state(staging) == "free"
        assert "waiting" not in capsys.readouterr().err

    @pytest.mark.parametrize("first_exclusive", [False, True])
    def test_exclusive_excludes_the_other_kind(
        self, tmp_path: Path, capsys, first_exclusive: bool
    ) -> None:
        staging = tmp_path / "staging"
        held, release = threading.Event(), threading.Event()
        holder = threading.Thread(
            target=_hold, args=(staging, first_exclusive, held, release)
        )
        holder.start()
        assert held.wait(10)

        entered, done = threading.Event(), threading.Event()
        waiter = threading.Thread(
            target=_hold,
            args=(staging, not first_exclusive, entered, done),
        )
        waiter.start()
        try:
            assert not entered.wait(0.3)
        finally:
            release.set()
            holder.join(10)
        assert entered.wait(10)
        done.set()
        waiter.join(10)
        assert "waiting for another ltvm deploy or build" in (
            capsys.readouterr().err
        )

    def test_exclusive_waits_for_another_process(self, tmp_path: Path) -> None:
        staging = tmp_path / "staging"
        lock = lb.staging_lock_path(staging)
        lock.touch()
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import fcntl, sys\n"
                f"f = open({str(lock)!r})\n"
                "fcntl.flock(f, fcntl.LOCK_SH)\n"
                "print('held', flush=True)\n"
                "sys.stdin.readline()\n",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert holder.stdout is not None and holder.stdin is not None
        try:
            assert holder.stdout.readline().strip() == "held"
            entered, done = threading.Event(), threading.Event()
            waiter = threading.Thread(
                target=_hold, args=(staging, True, entered, done)
            )
            waiter.start()
            assert not entered.wait(0.3)
            holder.stdin.write("\n")
            holder.stdin.flush()
            assert entered.wait(10)
            done.set()
            waiter.join(10)
        finally:
            holder.kill()
            holder.wait()

    def test_a_read_only_lock_file_still_locks(self, tmp_path: Path) -> None:
        """A lock file root left behind opens read-only for the user."""
        staging = tmp_path / "staging"
        lb.staging_lock_path(staging).touch()
        real_open = os.open

        def no_write(path, flags, *a):
            if flags & os.O_RDWR:
                raise PermissionError(13, "Permission denied")
            return real_open(path, flags, *a)

        with patch.object(lb.os, "open", side_effect=no_write):
            with lb.staging_lock(staging, exclusive=True):
                assert _lock_state(staging) == "exclusive"


class TestBuildTakesItExclusive:
    def test_build_lustre(self, tmp_path: Path) -> None:
        lustre_tree = tmp_path / "lustre"
        (lustre_tree / "lustre" / "kernel_patches").mkdir(parents=True)
        build_tree = tmp_path / "kernel"
        (build_tree / "include" / "config").mkdir(parents=True)
        (build_tree / "include" / "config" / "kernel.release").write_text(
            "5.14.0-fake"
        )
        (build_tree / "Module.symvers").write_text("")
        seen: dict = {}

        def fake_build(tree, _bt, _tag, kver, *a, **kw):
            _, staging = lb._resolve_staging(
                tree, kw["target"], kw["arch"], kw["kernel"], kver, "base"
            )
            seen["state"] = _lock_state(staging)
            return {}

        with (
            patch.object(lb, "_container_exists", return_value=True),
            patch.object(lb, "_build_in_container", side_effect=fake_build),
        ):
            lb.build_lustre(
                lustre_tree,
                build_tree,
                container_tag="ltvm-build-rocky9",
                target="rocky9",
                kernel=_KERNEL,
            )
        assert seen["state"] == "exclusive"


@pytest.fixture
def tmp_sockets(tmp_path: Path):
    with patch("ltvm_pkg.vm_state.SOCKETS", tmp_path):
        yield tmp_path


class TestDeploy:
    """deploy-lustre refreshes under the exclusive lock, streams under
    the shared one, and holds neither while its build runs."""

    def _vm(self, kernel: str | None = None):
        from tests.test_deploy import _make_vm

        vm = _make_vm(name="co1-lock", ip="10.0.0.41")
        vm.os_id = "rocky9"
        if kernel:
            vm.kernel = kernel
        vm.save()
        return vm

    def test_refresh_then_stream(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg import staging_sources as ss
        from tests.test_deploy import _deploy_args

        tree, staging = _tree_and_staging(tmp_path)
        ss.write_manifest(staging, tree)
        _mark_staging_fresh(staging, tree, _stub_tc())
        _edit_keeping_old_mtime(
            tree / "lustre/tests/sanity-quota.sh", "echo v2\n"
        )
        self._vm()
        seen: dict = {}
        real_refresh = ss.refresh

        def refresh(staging_arg, tree_arg):
            seen["refresh"] = _lock_state(staging_arg)
            return real_refresh(staging_arg, tree_arg)

        def deploy(_vm, staging_arg, **_kw):
            seen["stream"] = _lock_state(staging_arg)
            seen["script"] = (
                staging_arg / _TESTS / "sanity-quota.sh"
            ).read_text()

        with (
            patch.object(cli_mod, "TargetConfig", return_value=_stub_tc()),
            patch.object(ss, "refresh", side_effect=refresh),
            patch("ltvm_pkg.cli.deploy_to_vm", side_effect=deploy),
        ):
            rc = cli_mod.cmd_deploy(
                _deploy_args(vm="co1-lock", lustre_tree=str(tree))
            )
        assert rc == 0
        assert seen == {
            "refresh": "exclusive",
            "stream": "shared",
            "script": "echo v2\n",
        }
        assert _lock_state(staging) == "free"

    def test_nothing_to_refresh_keeps_the_lock_shared(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """A deploy that has nothing to copy into the staging does not
        wait for the deploys streaming it."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg import staging_sources as ss
        from tests.test_deploy import _deploy_args

        tree, staging = _tree_and_staging(tmp_path)
        ss.write_manifest(staging, tree)
        _mark_staging_fresh(staging, tree, _stub_tc())
        self._vm()
        seen: dict = {}
        real_refresh = ss.refresh

        def refresh(staging_arg, tree_arg):
            seen["refresh"] = _lock_state(staging_arg)
            return real_refresh(staging_arg, tree_arg)

        out: list[int] = []
        with (
            patch.object(cli_mod, "TargetConfig", return_value=_stub_tc()),
            patch.object(ss, "refresh", side_effect=refresh),
            patch("ltvm_pkg.cli.deploy_to_vm"),
            lb.staging_lock(staging, exclusive=False),
        ):
            # Another deploy streams: this one must not wait for it.
            t = threading.Thread(
                target=lambda: out.append(
                    cli_mod.cmd_deploy(
                        _deploy_args(vm="co1-lock", lustre_tree=str(tree))
                    )
                ),
                daemon=True,
            )
            t.start()
            t.join(20)
            finished = not t.is_alive()
        t.join(20)
        assert finished, "the deploy waited for the streaming deploy"
        assert out == [0]
        assert seen == {"refresh": "shared"}

    def test_no_lock_is_held_across_the_build(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """The child `ltvm build lustre` takes the lock exclusive, so
        the parent holding it in any mode would deadlock."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.cli import deploy as cli_deploy
        from tests.test_deploy import _deploy_args

        tree, staging = _tree_and_staging(tmp_path)
        (staging / ".ltvm-staging-stamp").unlink()
        self._vm()
        seen: dict = {}

        def run(cmd, *a, **kw):
            if cmd[2:4] == ["build", "lustre"]:
                seen["build"] = _lock_state(staging)
                return MagicMock(returncode=0)
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch.object(cli_mod, "TargetConfig", return_value=_stub_tc()),
            patch.object(cli_mod, "_gate_lustre_validation"),
            patch.object(cli_deploy.subprocess, "run", side_effect=run),
            patch("ltvm_pkg.cli.deploy_to_vm"),
        ):
            rc = cli_mod.cmd_deploy(
                _deploy_args(vm="co1-lock", lustre_tree=str(tree))
            )
        assert rc == 0
        assert seen["build"] == "free"


class TestBuildTurn:
    """Deploys that start together build a stale staging once.

    Seen on a ZFS queue: fourteen deploys found the staging stale
    before any of them built, and each ran its own build in turn.
    """

    def _turn(self, staging: Path) -> str:
        return _lock_state(staging, lb.build_turn_lock_path(staging))

    def test_turn_is_held_across_check_and_build(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.cli import deploy as cli_deploy
        from tests.test_deploy import _deploy_args

        tree, staging = _tree_and_staging(tmp_path)
        tc = _stub_tc()
        TestDeploy()._vm()
        builds: list[tuple[str, str]] = []
        checks: list[str] = []
        real_fresh = lustre_deploy.staging_is_fresh

        def fresh(*a, **kw):
            checks.append(self._turn(staging))
            return real_fresh(*a, **kw)

        def run(cmd, *a, **kw):
            if cmd[2:4] == ["build", "lustre"]:
                builds.append((self._turn(staging), _lock_state(staging)))
                _mark_staging_fresh(staging, tree, tc)
                return MagicMock(returncode=0)
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch.object(cli_mod, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "_gate_lustre_validation"),
            patch.object(lustre_deploy, "staging_is_fresh", side_effect=fresh),
            patch.object(cli_deploy.subprocess, "run", side_effect=run),
            patch("ltvm_pkg.cli.deploy_to_vm"),
        ):
            for _ in range(2):
                rc = cli_mod.cmd_deploy(
                    _deploy_args(vm="co1-lock", lustre_tree=str(tree))
                )
                assert rc == 0
        # One build, with the turn held and the staging lock left to it.
        assert builds == [("exclusive", "free")]
        assert checks == ["exclusive", "exclusive"]
        assert self._turn(staging) == "free"

    def test_a_waiting_deploy_finds_the_build_done(
        self, tmp_path: Path
    ) -> None:
        staging = tmp_path / "staging"
        entered, release = threading.Event(), threading.Event()
        order: list[str] = []

        def first() -> None:
            with lb.build_turn(staging):
                entered.set()
                release.wait(10)
                order.append("first built")

        def second() -> None:
            with lb.build_turn(staging):
                order.append("second checked")

        t1 = threading.Thread(target=first)
        t1.start()
        assert entered.wait(10)
        t2 = threading.Thread(target=second)
        t2.start()
        t2.join(0.3)
        assert order == []
        release.set()
        t1.join(10)
        t2.join(10)
        assert order == ["first built", "second checked"]


class TestDeployInProgress:
    """A second deploy into a VM is refused before it builds anything."""

    def test_deploy_lustre(
        self,
        tmp_sockets: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg import vm_claim
        from ltvm_pkg.cli import deploy as cli_deploy
        from tests.test_deploy import _deploy_args, _make_vm

        tree, _staging = _tree_and_staging(tmp_path)
        vm = _make_vm(name="co1-lock", ip="10.0.0.41")
        vm.os_id = "rocky9"
        vm.save()
        with (
            patch.object(cli_deploy.subprocess, "run") as run,
            patch("ltvm_pkg.cli.deploy_to_vm") as deploy,
            vm_claim.deploy_lock("co1-lock"),
        ):
            rc = cli_mod.cmd_deploy(
                _deploy_args(vm="co1-lock", lustre_tree=str(tree))
            )
        assert rc != 0
        assert (
            "another deploy to co1-lock is running" in capsys.readouterr().err
        )
        run.assert_not_called()
        deploy.assert_not_called()

    def test_cluster_deploy_checks_only_its_nodes(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ltvm_pkg import vm_claim

        cluster = ClusterInfo(
            name="co3",
            nodes=[
                {"name": "co3-mds", "roles": ["mgs", "mds"]},
                {"name": "co3-c1", "roles": ["client"]},
            ],
        )
        args = argparse.Namespace(
            name="co3", lustre_source=str(tmp_path), mount=False
        )
        with (
            patch.object(ClusterInfo, "load", return_value=cluster),
            patch.object(vm_cluster, "_validate_lustre_source"),
            patch.object(
                vm_cluster, "probe_mgs_lnet", side_effect=SystemExit("built")
            ),
            vm_claim.deploy_lock("co3-c1"),
        ):
            with pytest.raises(SystemExit):
                vm_cluster.cmd_cluster_deploy(args)
            assert "another deploy to co3-c1" in capsys.readouterr().err
            # --server-only leaves the client alone, so it goes on.
            args.server_only = True
            with pytest.raises(SystemExit, match="built"):
                vm_cluster.cmd_cluster_deploy(args)


class TestClusterDeploy:
    def test_build_unlocked_streams_shared(self, tmp_path: Path) -> None:
        class _TC:
            os_family = "rhel"

        kernel_dir = "5.14-rhel9.7-5.14.0-611.55.1.el9_7"
        staging = lb.staging_path(
            tmp_path, "rocky9", arch="x86_64", kernel=kernel_dir
        )
        cluster = ClusterInfo(
            name="co3",
            nodes=[
                {"name": "co3-mds", "roles": ["mgs", "mds"]},
                {"name": "co3-oss1", "roles": ["oss"]},
            ],
        )
        node = MagicMock(
            os_id="rocky9",
            arch="x86_64",
            variant="base",
            kernel=f"/a/kernels/{kernel_dir}/vmlinuz",
            ip="10.0.0.5",
            ost_pi="",
        )
        seen: dict = {"streams": []}

        def run(cmd, *a, **kw):
            seen["build"] = _lock_state(staging)
            return MagicMock(returncode=0)

        def deploy_one(name, *a, **kw):
            seen["streams"].append(_lock_state(staging))
            return name, 0, ""

        with (
            patch.object(ClusterInfo, "load", return_value=cluster),
            patch.object(vm_cluster.VMInfo, "load", return_value=node),
            patch.object(vm_cluster, "_validate_lustre_source"),
            patch("ltvm_pkg.target_config.TargetConfig", return_value=_TC()),
            patch.object(vm_cluster.subprocess, "run", side_effect=run),
            patch.object(
                vm_cluster, "_deploy_one_node", side_effect=deploy_one
            ),
            patch.object(vm_cluster, "probe_mgs_lnet"),
            patch.object(vm_cluster, "generate_local_sh", return_value=""),
            patch.object(
                vm_cluster,
                "_write_cluster_local_sh",
                side_effect=lambda name, *a, **k: (name, 0, ""),
            ),
            patch.object(
                vm_cluster, "_distribute_cluster_hosts", return_value=[]
            ),
        ):
            vm_cluster.cmd_cluster_deploy(
                argparse.Namespace(
                    name="co3", lustre_source=str(tmp_path), mount=False
                )
            )
        assert seen == {"build": "free", "streams": ["shared", "shared"]}
        assert _lock_state(staging) == "free"

    def test_fresh_staging_is_not_rebuilt(self, tmp_path: Path) -> None:
        """A cluster deploy without ZFS takes a staging built with it.

        It rebuilt every time, and on a tree a ZFS queue shared that
        reconfigured without ZFS, so every ZFS deploy after it rebuilt.
        """
        from tests.test_deploy import _STUB_KERNELS_ROOT

        tc = _stub_tc()
        tc.os_family = "rhel"
        tree, staging = _tree_and_staging(tmp_path)
        (staging / "lib/modules/5.14/extra/lustre.ko").write_text("")
        _mark_staging_fresh(staging, tree, tc)
        meta = staging / ".ltvm-staging-meta.json"
        meta.write_text(
            meta.read_text().replace("{", '{"zfs_version": "2.4.0", ', 1)
        )
        (staging / ".ltvm-staging-stamp").touch()
        assert _STUB_KERNELS_ROOT
        real_run = subprocess.run
        builds: list[list[str]] = []

        def run(cmd, *a, **kw):
            # the freshness check's find and the refresh's git ls-files
            # run for real
            if cmd[0] in ("find", "git"):
                return real_run(cmd, *a, **kw)
            builds.append(cmd)
            return MagicMock(returncode=0)

        cluster = ClusterInfo(
            name="co3",
            nodes=[{"name": "co3-mds", "roles": ["mgs", "mds"]}],
        )
        node = MagicMock(
            os_id="rocky9",
            arch="x86_64",
            variant="base",
            kernel="/a/kernels/5.14-rhel9.7/vmlinuz",
            ip="10.0.0.5",
            ost_pi="",
        )
        with (
            patch.object(ClusterInfo, "load", return_value=cluster),
            patch.object(vm_cluster.VMInfo, "load", return_value=node),
            patch.object(vm_cluster, "_validate_lustre_source"),
            patch("ltvm_pkg.target_config.TargetConfig", return_value=tc),
            patch.object(vm_cluster.subprocess, "run", side_effect=run),
            patch.object(
                vm_cluster,
                "_deploy_one_node",
                side_effect=lambda name, *a, **k: (name, 0, ""),
            ),
            patch.object(vm_cluster, "probe_mgs_lnet"),
            patch.object(vm_cluster, "generate_local_sh", return_value=""),
            patch.object(
                vm_cluster,
                "_write_cluster_local_sh",
                side_effect=lambda name, *a, **k: (name, 0, ""),
            ),
            patch.object(
                vm_cluster, "_distribute_cluster_hosts", return_value=[]
            ),
        ):
            vm_cluster.cmd_cluster_deploy(
                argparse.Namespace(
                    name="co3", lustre_source=str(tree), mount=False
                )
            )
        assert builds == []
