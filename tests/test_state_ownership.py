"""State-file ownership and locking across privileged/unprivileged runs.

`sudo ltvm cluster create` writes into /opt/qemu-vms/sockets, which is
root-owned and not user-writable.  Everything it leaves behind must
still be usable by the next unprivileged `ltvm cluster deploy`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import priv
from ltvm_pkg.vm_state import VMInfo, VMNotFound


@pytest.fixture()
def sockets(tmp_path: Path):
    d = tmp_path / "sockets"
    d.mkdir()
    with patch("ltvm_pkg.vm_state.SOCKETS", d):
        yield d


class TestInfoLock:
    def test_lock_created_when_absent(self, sockets: Path) -> None:
        vm = VMInfo(name="co1-lock", ip="10.0.0.9", os_id="rocky9")
        vm.save()
        vm.update_pid(4242)
        lock = sockets / ".co1-lock.info.lock"
        assert lock.exists()
        assert VMInfo.load("co1-lock").pid == 4242

    def test_lock_is_group_and_world_writable(self, sockets: Path) -> None:
        """Both a root ltvm and an unprivileged one must be able to
        open it; 0644 is what made cluster deploy fail."""
        vm = VMInfo(name="co1-lock", ip="10.0.0.9", os_id="rocky9")
        vm.save()
        vm.update_pid(1)
        mode = (sockets / ".co1-lock.info.lock").stat().st_mode & 0o666
        assert mode == 0o666

    def test_a_lock_of_no_vm_goes_with_its_holder(self, sockets: Path) -> None:
        """`cluster create` locks the cluster's name.  The file stayed,
        and every host that had had a cluster failed `ltvm doctor`."""
        lock = sockets / ".co1.info.lock"
        with VMInfo("co1", "")._info_lock():
            assert lock.exists()
            (sockets / "co1.cluster").write_text("{}")
        assert not lock.exists()
        with pytest.raises(KeyError), VMInfo("co1", "")._info_lock():
            raise KeyError
        assert not lock.exists()

    def test_an_update_after_the_destroy_leaves_no_lock(
        self, sockets: Path
    ) -> None:
        with pytest.raises(VMNotFound):
            VMInfo("co1-gone", "").update_pid(1)
        assert list(sockets.iterdir()) == []

    def test_a_node_on_another_host_keeps_its_lock(self, sockets: Path) -> None:
        (sockets / "remote").mkdir()
        with VMInfo("co1-far", "")._info_lock():
            (sockets / "remote" / "co1-far.info").write_text("")
        assert (sockets / ".co1-far.info.lock").exists()

    def test_read_only_lock_still_locks(self, sockets: Path) -> None:
        """A lock left behind root-owned by an earlier `sudo` run can
        only be opened read-only.  flock() needs a descriptor, not
        write access, so that must be enough -- previously this raised
        PermissionError and aborted `ltvm cluster deploy`."""
        vm = VMInfo(name="co1-lock", ip="10.0.0.9", os_id="rocky9")
        vm.save()
        lock = sockets / ".co1-lock.info.lock"
        lock.write_text("")
        lock.chmod(0o444)

        real_open = open

        def no_write_open(path, mode="r", *a, **kw):
            if str(path) == str(lock) and ("a" in mode or "w" in mode):
                raise PermissionError(13, "Permission denied", str(path))
            return real_open(path, mode, *a, **kw)

        with patch("builtins.open", side_effect=no_write_open):
            vm.update_pid(777)

        assert VMInfo.load("co1-lock").pid == 777


class TestEnsureDir:
    """The first create on a host where nothing made /opt/qemu-vms.

    On macOS `ltvm install` has no bridge step, which is what makes
    VM_DIR on Linux, so the IP-allocation lock's bare mkdir died with
    PermissionError before the VM got an address.
    """

    def test_makes_a_missing_dir_as_the_user(self, tmp_path: Path) -> None:
        d = tmp_path / "a" / "b"
        with patch.object(priv, "sudo_run") as sudo:
            priv.ensure_dir(d)
        assert d.is_dir()
        sudo.assert_not_called()

    def test_escalates_when_the_parent_is_not_writable(
        self, tmp_path: Path
    ) -> None:
        d = tmp_path / "qemu-vms"
        with (
            patch.object(Path, "mkdir", side_effect=PermissionError),
            patch.object(priv, "sudo_run") as sudo,
        ):
            priv.ensure_dir(d)
        sudo.assert_called_once()
        assert sudo.call_args.args[0] == ["mkdir", "-p", str(d)]

    def test_noninteractive_without_sudo_raises(self, tmp_path: Path) -> None:
        with (
            patch.object(Path, "mkdir", side_effect=PermissionError),
            patch.object(priv, "sudo_ready", return_value=False),
            patch.object(priv, "sudo_run") as sudo,
            pytest.raises(PermissionError),
        ):
            priv.ensure_dir(tmp_path / "x", noninteractive=True)
        sudo.assert_not_called()

    def test_existing_dir_is_left_alone(self, tmp_path: Path) -> None:
        with (
            patch.object(Path, "mkdir") as mkdir,
            patch.object(priv, "sudo_run") as sudo,
        ):
            priv.ensure_dir(tmp_path)
        mkdir.assert_not_called()
        sudo.assert_not_called()


class TestEnsureLockFile:
    """A lock file must never be created by rename.

    atomic_write finishes with os.rename (or sudo install + sudo mv),
    so two processes racing the *first* acquisition each replaced the
    other's inode and each held flock on a different one -- the loser's
    already unlinked -- and both entered the critical section.  That
    defeated both locks that guard a first create: .ip-alloc.lock (two
    VMs handed the same 192.168.100.x) and .hosts.lock (an
    unsynchronised /etc/hosts read-modify-write dropping an entry).
    """

    def _both_acquire(self, path: Path, create: Any) -> bool:
        """Replay the race: A creates and locks, then B creates and
        tries to lock.  True means both got in."""
        import fcntl

        create(path)
        a = open(path, "a")
        fcntl.flock(a, fcntl.LOCK_EX | fcntl.LOCK_NB)
        create(path)  # B's create step, while A holds the lock
        b = open(path, "a")
        try:
            fcntl.flock(b, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            a.close()
            b.close()

    def test_a_renaming_create_would_lose_the_lock(
        self, tmp_path: Path
    ) -> None:
        """The bug, stated as a property of atomic_write -- so the
        reason ensure_lock_file exists stays legible."""
        assert self._both_acquire(
            tmp_path / "renamed.lock",
            lambda p: priv.atomic_write(p, "", mode=0o666),
        )

    def test_ensure_lock_file_serialises(self, tmp_path: Path) -> None:
        assert not self._both_acquire(
            tmp_path / "good.lock", priv.ensure_lock_file
        )

    def test_is_world_writable(self, tmp_path: Path) -> None:
        """0666 is the point: /opt/qemu-vms is root-owned, so the other
        uid has to be able to open the file later.  O_CREAT's mode is
        masked by umask, so this needs the explicit chmod."""
        lock = tmp_path / "mode.lock"
        priv.ensure_lock_file(lock)
        assert lock.stat().st_mode & 0o666 == 0o666

    def test_keeps_the_existing_inode(self, tmp_path: Path) -> None:
        lock = tmp_path / "same.lock"
        priv.ensure_lock_file(lock)
        first = lock.stat().st_ino
        priv.ensure_lock_file(lock)
        assert lock.stat().st_ino == first

    def test_existing_content_is_not_truncated(self, tmp_path: Path) -> None:
        """O_CREAT without O_TRUNC: a lock file someone wrote to stays
        as it is, and in particular is not replaced."""
        lock = tmp_path / "kept.lock"
        lock.write_text("marker")
        priv.ensure_lock_file(lock)
        assert lock.read_text() == "marker"


class TestInvokingUser:
    def test_none_when_plain_root(self) -> None:
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(os, "geteuid", return_value=0),
        ):
            assert priv.invoking_user() is None

    def test_prefers_sudo_user(self) -> None:
        with (
            patch.dict(os.environ, {"SUDO_USER": "root"}, clear=True),
            patch.object(os, "geteuid", return_value=0),
        ):
            assert priv.invoking_user() is None

    def test_reports_current_user_unprivileged(self) -> None:
        import pwd

        me = pwd.getpwuid(os.getuid()).pw_name
        if me == "root":
            pytest.skip("test suite running as root")
        with patch.dict(os.environ, {}, clear=True):
            owner = priv.invoking_user()
        assert owner is not None and owner[0] == me

    def test_unnamed_primary_group_is_numeric(self) -> None:
        # A Mac bound to a directory service: the gid resolves to no
        # name.  None here left every sudo-made file root-owned.
        import grp
        import pwd

        user = MagicMock(pw_name="alice", pw_gid=1626987246)
        with (
            patch.dict(os.environ, {"SUDO_USER": "alice"}, clear=True),
            patch.object(os, "geteuid", return_value=0),
            patch.object(pwd, "getpwnam", return_value=user),
            patch.object(grp, "getgrgid", side_effect=KeyError(1626987246)),
        ):
            assert priv.invoking_user() == ("alice", "1626987246")

    def test_chown_noop_when_not_root(self, tmp_path: Path) -> None:
        f = tmp_path / "x"
        f.write_text("")
        before = f.stat()
        priv.chown_to_invoking_user(f)
        assert f.stat().st_uid == before.st_uid


class TestAtomicWriteOwnership:
    def test_sudo_fallback_installs_as_invoking_user(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        """When the destination dir isn't user-writable, the install
        must name an owner -- otherwise every .info/.cluster file ends
        up root-owned and the next unprivileged ltvm can't rewrite it."""
        vm_dir = tmp_path / "qemu-vms"
        dest = vm_dir / "sockets" / "co1.info"
        dest.parent.mkdir(parents=True)
        monkeypatch.setenv("LTVM_VM_DIR", str(vm_dir))
        calls: list[list[str]] = []

        def fake_sudo(cmd, **kw):
            calls.append([str(c) for c in cmd])

            class R:
                returncode = 0

            return R()

        with (
            patch.object(priv, "sudo_run", side_effect=fake_sudo),
            patch.object(os, "access", return_value=False),
            patch.object(priv, "invoking_user", return_value=("paf", "paf")),
        ):
            priv.atomic_write(dest, "K=v\n")

        install = next(c for c in calls if c[0] == "install")
        assert "-o" in install and install[install.index("-o") + 1] == "paf"
        assert "-g" in install and install[install.index("-g") + 1] == "paf"

    def test_sudo_fallback_omits_owner_for_real_root(
        self, tmp_path: Path
    ) -> None:
        dest = tmp_path / "root-owned" / "co1.info"
        dest.parent.mkdir()
        calls: list[list[str]] = []

        def fake_sudo(cmd, **kw):
            calls.append([str(c) for c in cmd])

            class R:
                returncode = 0

            return R()

        with (
            patch.object(priv, "sudo_run", side_effect=fake_sudo),
            patch.object(os, "access", return_value=False),
            patch.object(priv, "invoking_user", return_value=None),
        ):
            priv.atomic_write(dest, "K=v\n")

        install = next(c for c in calls if c[0] == "install")
        assert "-o" not in install


# --------------------------------------------------------------------------
# Unprivileged commands must never block on a sudo password prompt.
# --------------------------------------------------------------------------


class _Ok:
    returncode = 0


def _perform(cmd: list[str]) -> None:
    """Carry out what an atomic_write sudo fallback asked for, without
    privilege: the test dir is really writable, only os.access lies."""
    import shutil

    op = [str(c) for c in cmd]
    if op[0] == "install":
        shutil.copy(op[-2], op[-1])
    elif op[0] == "mv":
        os.replace(op[-2], op[-1])
    elif op[0] == "rm":
        for p in op[2:]:
            Path(p).unlink(missing_ok=True)
    elif op[0] == "mkdir":
        Path(op[-1]).mkdir(parents=True, exist_ok=True)


def _recording_sudo(calls: list[tuple[list[str], dict[str, Any]]]):
    def fake_sudo(cmd, **kw):
        calls.append(([str(c) for c in cmd], kw))
        _perform(cmd)
        return _Ok()

    return fake_sudo


class TestAtomicWriteNoninteractive:
    def test_raises_permissionerror_when_sudo_needs_password(
        self, tmp_path: Path
    ) -> None:
        """No credential cached: fail before touching sudo at all, so
        the caller can warn -- never a prompt."""
        dest = tmp_path / "root-owned" / "co1.info"
        dest.parent.mkdir()
        with (
            patch.object(os, "access", return_value=False),
            patch.object(priv, "sudo_ready", return_value=False),
            patch.object(priv, "sudo_run") as sr,
        ):
            with pytest.raises(PermissionError):
                priv.atomic_write(dest, "K=v\n", noninteractive=True)
        sr.assert_not_called()
        assert not dest.exists()

    def test_uses_sudo_n_when_credentials_are_cached(
        self, tmp_path: Path
    ) -> None:
        dest = tmp_path / "root-owned" / "co1.info"
        dest.parent.mkdir()
        calls: list[tuple[list[str], dict[str, Any]]] = []
        with (
            patch.object(os, "access", return_value=False),
            patch.object(priv, "sudo_ready", return_value=True),
            patch.object(priv, "sudo_run", side_effect=_recording_sudo(calls)),
        ):
            priv.atomic_write(dest, "K=v\n", noninteractive=True)
        assert dest.read_text() == "K=v\n"
        assert calls
        assert all(kw.get("noninteractive") for _, kw in calls)

    def test_default_stays_interactive(self, tmp_path: Path) -> None:
        """create/start/stop prime sudo and may prompt; the default
        fallback is unchanged and never consults sudo_ready."""
        dest = tmp_path / "root-owned" / "co1.info"
        dest.parent.mkdir()
        calls: list[tuple[list[str], dict[str, Any]]] = []
        with (
            patch.object(os, "access", return_value=False),
            patch.object(priv, "sudo_ready") as ready,
            patch.object(priv, "sudo_run", side_effect=_recording_sudo(calls)),
        ):
            priv.atomic_write(dest, "K=v\n")
        ready.assert_not_called()
        assert calls
        assert not any(kw.get("noninteractive") for _, kw in calls)

    def test_sudo_run_noninteractive_adds_dash_n(self) -> None:
        with (
            patch.object(os, "geteuid", return_value=1000),
            patch.object(priv, "_run") as run,
        ):
            priv.sudo_run(["true"], noninteractive=True)
        run.assert_called_once_with(
            ["sudo", "-n", "true"], check=True, quiet=False
        )


class TestDeployNeverPrompts:
    """`ltvm deploy-lustre` and `cluster deploy` run unprivileged.  Their
    only write into the root-owned sockets dir is the LAST_DEPLOY /
    BUILD_PATH / KVER bookkeeping, and that must never turn into a
    password prompt: an agent driving deploy+test unattended hangs on
    it.  3c476c7 routed the lock file through atomic_write's sudo
    fallback and did exactly that."""

    def test_update_deploy_raises_instead_of_prompting(
        self, sockets: Path
    ) -> None:
        vm = VMInfo(name="co1-dep", ip="10.0.0.9", os_id="rocky9")
        vm.save()
        with (
            patch.object(os, "access", return_value=False),
            patch.object(priv, "sudo_ready", return_value=False),
            patch.object(priv, "sudo_run") as sr,
        ):
            with pytest.raises(PermissionError):
                vm.update_deploy(1, "/src", "5.14")
        sr.assert_not_called()
        assert VMInfo.load("co1-dep").last_deploy == 0

    def test_update_deploy_records_through_sudo_n(self, sockets: Path) -> None:
        """A cached timestamp or NOPASSWD rule is used silently."""
        vm = VMInfo(name="co1-dep", ip="10.0.0.9", os_id="rocky9")
        vm.save()
        calls: list[tuple[list[str], dict[str, Any]]] = []
        with (
            patch.object(os, "access", return_value=False),
            patch.object(priv, "sudo_ready", return_value=True),
            patch.object(priv, "sudo_run", side_effect=_recording_sudo(calls)),
        ):
            vm.update_deploy(7, "/src", "5.14-x")
        loaded = VMInfo.load("co1-dep")
        assert (loaded.last_deploy, loaded.build_path, loaded.kver) == (
            7,
            "/src",
            "5.14-x",
        )
        assert calls
        assert all(kw.get("noninteractive") for _, kw in calls)

    def test_update_deploy_needs_no_sudo_in_writable_dir(
        self, sockets: Path
    ) -> None:
        vm = VMInfo(name="co1-dep", ip="10.0.0.9", os_id="rocky9")
        vm.save()
        with (
            patch.object(priv, "sudo_ready") as ready,
            patch.object(priv, "sudo_run") as sr,
        ):
            vm.update_deploy(3, "/src", "5.14")
        ready.assert_not_called()
        sr.assert_not_called()
        assert VMInfo.load("co1-dep").last_deploy == 3

    def test_root_owned_lock_from_old_sudo_create(self, sockets: Path) -> None:
        """The scenario 3c476c7 fixed: a 0644 root-owned lock left by
        `sudo ltvm cluster create` in a root-owned sockets dir.  That
        used to traceback on open(lock, "w").  Now the lock is taken
        read-only and the .info write is what decides: PermissionError
        for the caller to warn about when sudo would need a password,
        or recorded through `sudo -n` when a credential is cached."""
        vm = VMInfo(name="co1-old", ip="10.0.0.9", os_id="rocky9")
        vm.save()
        lock = sockets / ".co1-old.info.lock"
        lock.write_text("")
        lock.chmod(0o444)
        real_open = open

        def no_write_open(path, mode="r", *a, **kw):
            if str(path) == str(lock) and ("a" in mode or "w" in mode):
                raise PermissionError(13, "Permission denied", str(path))
            return real_open(path, mode, *a, **kw)

        with (
            patch("builtins.open", side_effect=no_write_open),
            patch.object(os, "access", return_value=False),
            patch.object(priv, "sudo_ready", return_value=False),
            patch.object(priv, "sudo_run") as sr,
        ):
            with pytest.raises(PermissionError) as ei:
                vm.update_deploy(1, "/src", "5.14")
        sr.assert_not_called()
        # It got past the lock; the .info write is what refused.
        assert str(ei.value.filename).endswith("co1-old.info")

        calls: list[tuple[list[str], dict[str, Any]]] = []
        with (
            patch("builtins.open", side_effect=no_write_open),
            patch.object(os, "access", return_value=False),
            patch.object(priv, "sudo_ready", return_value=True),
            patch.object(priv, "sudo_run", side_effect=_recording_sudo(calls)),
        ):
            vm.update_deploy(9, "/src", "5.14")
        assert VMInfo.load("co1-old").last_deploy == 9
        assert calls
        assert all(kw.get("noninteractive") for _, kw in calls)

    def test_update_pid_keeps_interactive_fallback(self, sockets: Path) -> None:
        """start/stop prime sudo up front; their writes may still go
        through a plain `sudo`."""
        vm = VMInfo(name="co1-pid", ip="10.0.0.9", os_id="rocky9")
        vm.save()
        calls: list[tuple[list[str], dict[str, Any]]] = []
        with (
            patch.object(os, "access", return_value=False),
            patch.object(priv, "sudo_ready") as ready,
            patch.object(priv, "sudo_run", side_effect=_recording_sudo(calls)),
        ):
            vm.update_pid(5)
        ready.assert_not_called()
        assert calls
        assert not any(kw.get("noninteractive") for _, kw in calls)
        assert VMInfo.load("co1-pid").pid == 5


class TestClusterDeployNeverPrompts:
    def test_permissionerror_on_bookkeeping_is_a_warning(
        self, sockets: Path, tmp_path: Path, capsys: Any
    ) -> None:
        """The deploy itself succeeded on every node; an unrecordable
        LAST_DEPLOY must not abort the command (or prompt)."""
        import argparse

        from ltvm_pkg import vm_cluster
        from ltvm_pkg.vm_state import ClusterInfo

        for n in ("co3-mds", "co3-oss1"):
            VMInfo(name=n, ip="10.0.0.5", os_id="rocky9", arch="x86_64").save()
        cluster = ClusterInfo(
            name="co3",
            nodes=[
                {"name": "co3-mds", "roles": ["mgs", "mds"]},
                {"name": "co3-oss1", "roles": ["oss"]},
            ],
        )
        args = argparse.Namespace(
            name="co3", lustre_source=str(tmp_path), mount=False
        )

        class _TC:
            os_family = "rhel"

        with (
            patch.object(ClusterInfo, "load", return_value=cluster),
            patch.object(vm_cluster, "_validate_lustre_source"),
            patch("ltvm_pkg.target_config.TargetConfig", return_value=_TC()),
            patch.object(vm_cluster.subprocess, "run", return_value=_Ok()),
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
            patch.object(
                VMInfo, "update_deploy", side_effect=PermissionError("nope")
            ),
        ):
            vm_cluster.cmd_cluster_deploy(args)

        err = capsys.readouterr().err
        assert "not recorded" in err
        assert "co3-mds" in err and "co3-oss1" in err
