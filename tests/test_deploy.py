"""Tests for ltvm_pkg/deploy.py: tar streaming, disk topology, mount."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import deploy, local_sh, lustre_deploy, lustre_mount, vm_net
from ltvm_pkg.cli.util import run_handler
from ltvm_pkg.vm_state import CommandError, VMInfo, VMNotFound, load_nodes

# conftest stubs it.
_unmount_clients = deploy.unmount_clients


def _ok(stdout: str = "", stderr: str = "") -> MagicMock:
    r = MagicMock()
    r.returncode = 0
    r.stdout = stdout
    r.stderr = stderr
    return r


def _fail(rc: int = 1, stdout: str = "", stderr: str = "boom") -> MagicMock:
    r = MagicMock()
    r.returncode = rc
    r.stdout = stdout
    r.stderr = stderr
    return r


@pytest.fixture
def tmp_sockets(tmp_path: Path) -> Path:
    """Redirect SOCKETS so VMInfo.save writes under tmp_path."""
    with patch("ltvm_pkg.vm_state.SOCKETS", tmp_path):
        yield tmp_path


@pytest.fixture
def staging(tmp_path: Path) -> Path:
    """Create a minimal staging tree."""
    s = tmp_path / "staging"
    (s / "usr/lib64/lustre/tests").mkdir(parents=True)
    (s / "lib/modules/5.14").mkdir(parents=True)
    (s / "lib/modules/5.14/lustre.ko").write_text("")
    return s


def _make_vm(
    name: str = "co1-single",
    ip: str = "192.168.100.50",
    mdt_disks: int = 0,
    ost_disks: int = 0,
    disk_size: int = 500 * 1024 * 1024,
) -> VMInfo:
    return VMInfo(
        name=name,
        ip=ip,
        mdt_disks=mdt_disks,
        ost_disks=ost_disks,
        disk_size=disk_size,
    )


# ── deploy_to_vm ─────────────────────────────────────────


class TestDeployToVm:
    """deploy_to_vm streams tar over ssh, runs depmod, and configures disks."""

    def test_missing_staging_raises(self, tmp_path: Path) -> None:
        """Nonexistent staging dir raises before spawning subprocesses."""
        vm = _make_vm()
        with pytest.raises(RuntimeError, match="Staging directory not found"):
            deploy.deploy_to_vm(vm, tmp_path / "nope")

    def test_tar_failure_raises(self, staging: Path) -> None:
        """A failed transfer stops the deploy before depmod."""
        vm = _make_vm()
        ssh_cmds: list[str] = []
        with (
            patch(
                "ltvm_pkg.deploy._stream_tree",
                side_effect=RuntimeError("tar deploy failed (rc=2): boom"),
            ),
            patch(
                "ltvm_pkg.deploy.run_ssh",
                side_effect=lambda ip, cmd, **kw: ssh_cmds.append(cmd) or _ok(),
            ),
        ):
            with pytest.raises(RuntimeError, match="tar deploy failed"):
                deploy.deploy_to_vm(vm, staging)
        # The unload, then the read of cfg/local.sh for what it keeps.
        assert ssh_cmds[0].endswith(deploy._UNLOAD_SCRIPT)
        assert ssh_cmds[1:] == [
            "[ ! -e /usr/lib64/lustre/tests/cfg/local.sh ] || "
            "cat /usr/lib64/lustre/tests/cfg/local.sh"
        ]

    def test_depmod_timeout_is_an_error_not_a_traceback(
        self, staging: Path
    ) -> None:
        """A guest step past its limit raises RuntimeError, which
        cmd_deploy and cluster deploy report, and names the knob."""
        from ltvm_pkg.vm_net import SshTimeout

        def fake_ssh(ip: str, cmd: str, **kw: Any) -> MagicMock:
            if cmd.startswith("depmod"):
                raise SshTimeout(ip, cmd, kw["timeout"])
            return _ok()

        with (
            patch("ltvm_pkg.deploy._stream_tree"),
            patch("ltvm_pkg.deploy.run_ssh", side_effect=fake_ssh),
        ):
            with pytest.raises(RuntimeError) as exc:
                deploy.deploy_to_vm(_make_vm(name="co1-slow"), staging)
        msg = str(exc.value)
        assert "co1-slow" in msg
        assert "depmod -a && ldconfig" in msg
        assert "timed out after 600s" in msg
        assert "LTVM_DEPLOY_TIMEOUT" in msg

    def test_guest_steps_take_the_deploy_timeout(
        self, staging: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LTVM_DEPLOY_TIMEOUT", "1500")
        timeouts: dict[str, int] = {}

        def fake_ssh(ip: str, cmd: str, **kw: Any) -> MagicMock:
            timeouts[cmd] = kw["timeout"]
            return _ok()

        with (
            patch("ltvm_pkg.deploy._stream_tree"),
            patch("ltvm_pkg.deploy.run_ssh", side_effect=fake_ssh),
        ):
            deploy.deploy_to_vm(_make_vm(), staging)
        assert timeouts[DEPMOD] == 1500

    def test_the_record_comes_last(
        self, staging: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Written any earlier, it would also lift modprobe's refusal
        before the VM is whole."""
        steps: list[str] = []

        class Session:
            def lost(self) -> str:
                return ""

            def run(self, script: str, *a: object, **k: object) -> object:
                unload = script.endswith(deploy._UNLOAD_SCRIPT)
                steps.append("unload" if unload else "run")
                return subprocess.CompletedProcess(script, 0, "", "")

            def ask(self, msg: dict, payload: Iterable = ()) -> dict:
                steps.append(msg["op"])
                list(payload)
                if msg["op"] == "plan":
                    return {"need": [], "gone": []}
                return {"depmod": "", "wrong": []}

        vm = _make_vm(mdt_disks=1, ost_disks=1)
        monkeypatch.delenv("LTVM_DEPLOY_COPY")
        monkeypatch.setitem(vm_net.SESSIONS, vm.ssh_host, Session())
        deploy.deploy_to_vm(vm, staging)
        asked = [s for s in steps if s != "run"]
        assert asked == ["unload", "plan", "put", "commit", "finish", "done"]
        assert steps[-1] == "done"

    def test_a_connection_lost_before_the_copy(
        self,
        staging: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The old copy takes over, and says so."""
        vm = _make_vm()
        lost = MagicMock(broken="vm: the connection closed")
        monkeypatch.setitem(vm_net.SESSIONS, vm.ssh_host, lost)
        with (
            patch.object(deploy, "unload_lustre"),
            patch.object(deploy, "read_local_sh", return_value=""),
            patch.object(deploy, "_copy_all") as copy_all,
        ):
            deploy.deploy_to_vm(vm, staging, lnet=False)
        copy_all.assert_called_once()
        assert "closed; copying the whole build" in capsys.readouterr().err

    def test_depmod_failure_raises(self, staging: Path) -> None:
        """A failed depmod after successful tar propagates with rc."""
        vm = _make_vm()
        with (
            patch("ltvm_pkg.deploy._stream_tree"),
            patch(
                "ltvm_pkg.deploy.run_ssh",
                return_value=_fail(rc=7, stderr="depmod: boom"),
            ),
        ):
            with pytest.raises(RuntimeError, match="depmod"):
                deploy.deploy_to_vm(vm, staging)

    def test_no_disks_skips_configure(self, staging: Path) -> None:
        """Nothing is written for a VM with no data disks."""
        vm = _make_vm(mdt_disks=0, ost_disks=0)
        with (
            patch("ltvm_pkg.deploy._stream_tree"),
            patch("ltvm_pkg.deploy.run_ssh", return_value=_ok()),
            patch("ltvm_pkg.deploy.write_local_sh") as mock_cfg,
        ):
            deploy.deploy_to_vm(vm, staging)
            mock_cfg.assert_not_called()

    def test_disks_trigger_configure(self, staging: Path) -> None:
        """VMs with data disks have them in cfg/local.sh."""
        vm = _make_vm(mdt_disks=1, ost_disks=2, disk_size=12345)
        with (
            patch("ltvm_pkg.deploy._stream_tree"),
            patch("ltvm_pkg.deploy.run_ssh", return_value=_ok()),
            patch("ltvm_pkg.deploy.write_local_sh") as mock_cfg,
        ):
            deploy.deploy_to_vm(vm, staging, os_family="rhel")
        mock_cfg.assert_called_once()
        ip, family, blocks = mock_cfg.call_args.args
        assert (ip, family) == (vm.ip, "rhel")
        assert {b: text for b, text in blocks.items() if text} == {
            local_sh.DISKS: local_sh.disks_block(vm)
        }

    def test_userspace_only_skips_modules_and_depmod(
        self, staging: Path
    ) -> None:
        """userspace_only excludes lib/modules and runs ldconfig only."""
        vm = _make_vm()
        ssh_cmds = []

        def fake_ssh(ip, cmd, timeout=60):
            ssh_cmds.append(cmd)
            return _ok()

        with (
            patch("ltvm_pkg.deploy._stream_tree") as stream,
            patch("ltvm_pkg.deploy.run_ssh", side_effect=fake_ssh),
        ):
            deploy.deploy_to_vm(vm, staging, userspace_only=True)
        stream.assert_called_once_with(vm, staging, exclude_modules=True)
        # post-deploy should be ldconfig only (no depmod); the first
        # reads cfg/local.sh, whose blocks the stream replaces
        assert ssh_cmds[1:] == ["ldconfig", deploy.AUSTER_WRAPPER_SCRIPT]
        assert "cat /usr/lib64/lustre/tests/cfg/local.sh" in ssh_cmds[0]

    def test_full_deploy_runs_depmod(self, staging: Path) -> None:
        """Normal (kernel-module) deploy runs depmod -a && ldconfig."""
        vm = _make_vm()
        ssh_cmds = []

        def fake_ssh(ip, cmd, timeout=60):
            ssh_cmds.append(cmd)
            return _ok()

        with (
            patch("ltvm_pkg.deploy._stream_tree"),
            patch("ltvm_pkg.deploy.run_ssh", side_effect=fake_ssh),
        ):
            deploy.deploy_to_vm(vm, staging)
        assert ssh_cmds[0].endswith(deploy._UNLOAD_SCRIPT)
        assert ssh_cmds[2] == deploy.unstaged_modules_script(staging)
        assert ssh_cmds[3:] == [
            DEPMOD,
            deploy.AUSTER_WRAPPER_SCRIPT,
        ]

    def test_a_lustre_that_will_not_unload_stops_the_deploy(
        self, staging: Path
    ) -> None:
        """Nothing is streamed: the new files would not take effect."""
        vm = _make_vm()
        with (
            patch("ltvm_pkg.deploy._stream_tree") as tar,
            patch(
                "ltvm_pkg.deploy.run_ssh",
                return_value=_ok(stdout="unmounted\nmounted\nloaded libcfs\n"),
            ),
        ):
            with pytest.raises(RuntimeError, match="still loaded"):
                deploy.deploy_to_vm(vm, staging)
        tar.assert_not_called()


def _gnu_tar() -> bool:
    try:
        r = subprocess.run(
            ["tar", "--version"], capture_output=True, text=True, check=False
        )
    except OSError:
        return False
    return "GNU tar" in r.stdout


class TestStreamTree:
    """The transfer is limited by progress, not by its total time.

    A fixed 120s on the whole tar|ssh failed every deploy of a 380 MB
    staging on a host at load 60.  Here "ssh" is a local shell running
    the remote command against a scratch root.
    """

    @pytest.fixture(autouse=True)
    def _need_gnu_tar(self) -> None:
        if not _gnu_tar():
            pytest.skip("needs GNU tar (--keep-directory-symlink)")

    def _remote(self, root: Path, *, script: str | None = None) -> Any:
        def argv(ip: str, command: str, **kw: Any) -> list[str]:
            assert ip == "10.9.8.7"
            cmd = command.replace(" -C / ", f" -C {root} ")
            return ["bash", "-c", script if script is not None else cmd]

        return patch("ltvm_pkg.deploy.command_argv", side_effect=argv)

    def test_tree_arrives(self, staging: Path, tmp_path: Path) -> None:
        root = tmp_path / "root"
        root.mkdir()
        (staging / ".ltvm-staging-meta.json").write_text("{}")
        (staging / "usr/lib64/lustre/tests/sanity.sh").write_text("x" * 5000)
        with self._remote(root):
            deploy._stream_tree(_make_vm(ip="10.9.8.7"), staging)
        assert (root / "usr/lib64/lustre/tests/sanity.sh").read_text() == (
            "x" * 5000
        )
        assert (root / "lib/modules/5.14/lustre.ko").exists()
        assert not (root / ".ltvm-staging-meta.json").exists()

    def test_plain_gzip_without_pigz(
        self, staging: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(deploy.shutil, "which", lambda name: None)
        assert deploy._compressor()[0] == "gzip"
        root = tmp_path / "root"
        root.mkdir()
        with self._remote(root):
            deploy._stream_tree(_make_vm(ip="10.9.8.7"), staging)
        assert (root / "lib/modules/5.14/lustre.ko").exists()

    def test_exclude_modules(self, staging: Path, tmp_path: Path) -> None:
        root = tmp_path / "root"
        root.mkdir()
        with self._remote(root):
            deploy._stream_tree(
                _make_vm(ip="10.9.8.7"), staging, exclude_modules=True
            )
        assert (root / "usr/lib64/lustre/tests").is_dir()
        assert not (root / "lib/modules").exists()

    def test_slow_but_moving_is_not_stopped(
        self,
        staging: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Takes longer in total than the limit, but never stalls.  The
        clock is what the guest has read, 0.1 s for 64 KiB, so that a busy
        host is not a stall."""
        read = tmp_path / "read"
        read.write_text("")
        clock = SimpleNamespace(monotonic=lambda: read.stat().st_size / 10)
        monkeypatch.setattr(deploy, "time", clock)
        monkeypatch.setattr(deploy, "step_timeout", lambda: 0.6)
        monkeypatch.setattr(deploy, "_CHUNK", 64 * 1024)
        (staging / "big").write_bytes(os.urandom(1 << 20))
        root = tmp_path / "root"
        root.mkdir()
        # Long enough for the watchdog to look a few times.
        slow = (
            "while dd bs=64k count=1 iflag=fullblock status=none "
            f"| grep -qc ''; do printf . >> {read}; sleep 0.05; done"
        )
        with self._remote(root, script=slow):
            deploy._stream_tree(_make_vm(ip="10.9.8.7"), staging)
        assert clock.monotonic() > 2 * 0.6

    def test_stall_is_stopped_and_named(
        self,
        staging: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(deploy, "step_timeout", lambda: 0.3)
        (staging / "big").write_bytes(os.urandom(4 << 20))
        with self._remote(tmp_path, script="sleep 60"):
            start = time.monotonic()
            with pytest.raises(RuntimeError) as exc:
                deploy._stream_tree(_make_vm(ip="10.9.8.7"), staging)
        assert time.monotonic() - start < 30
        assert "no progress for 0.3s" in str(exc.value)
        assert "LTVM_DEPLOY_TIMEOUT" in str(exc.value)

    def test_remote_failure_carries_its_output(
        self, staging: Path, tmp_path: Path
    ) -> None:
        with self._remote(
            tmp_path, script="cat >/dev/null; echo 'disk full' >&2; exit 2"
        ):
            with pytest.raises(RuntimeError) as exc:
                deploy._stream_tree(_make_vm(ip="10.9.8.7"), staging)
        assert "tar deploy failed (rc=2)" in str(exc.value)
        assert "disk full" in str(exc.value)

    def test_unreachable_guest_does_not_hang(
        self, staging: Path, tmp_path: Path
    ) -> None:
        """ssh exiting before reading must not leave tar blocked."""
        (staging / "big").write_bytes(os.urandom(4 << 20))
        with self._remote(tmp_path, script="echo 'no route' >&2; exit 255"):
            with pytest.raises(RuntimeError, match="no route"):
                deploy._stream_tree(_make_vm(ip="10.9.8.7"), staging)

    def test_a_connection_that_never_got_in_is_tried_again(
        self,
        staging: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A guest slow to send its banner after a cold boot gets the
        tree on a later try instead of failing the node."""
        root = tmp_path / "root"
        root.mkdir()
        flag = tmp_path / "tried"
        sleeps: list[float] = []
        monkeypatch.setattr(deploy.time, "sleep", sleeps.append)
        script = (
            f"if [ ! -e {flag} ]; then touch {flag}; "
            "echo 'Connection timed out during banner exchange' >&2; "
            f"exit 255; fi; tar xzf - -C {root} --no-same-owner"
        )
        with self._remote(root, script=script):
            deploy._stream_tree(_make_vm(ip="10.9.8.7"), staging)
        assert (root / "lib/modules/5.14/lustre.ko").exists()
        assert sleeps == [deploy.SSH_CONNECT_RETRY_DELAYS[0]]

    def test_a_guest_that_never_answers_still_fails(
        self,
        staging: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(deploy.time, "sleep", lambda s: None)
        script = (
            "cat >/dev/null; "
            "echo 'Connection timed out during banner exchange' >&2; exit 255"
        )
        with self._remote(tmp_path, script=script):
            with pytest.raises(RuntimeError, match="banner exchange"):
                deploy._stream_tree(_make_vm(ip="10.9.8.7"), staging)


class TestStepTimeout:
    def test_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("LTVM_DEPLOY_TIMEOUT", raising=False)
        assert deploy.step_timeout() == 600

    def test_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LTVM_DEPLOY_TIMEOUT", "1800")
        assert deploy.step_timeout() == 1800

    @pytest.mark.parametrize("bad", ["0", "-5", "lots"])
    def test_bad_value_warns_and_keeps_the_default(
        self,
        bad: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("LTVM_DEPLOY_TIMEOUT", bad)
        assert deploy.step_timeout() == 600
        assert "LTVM_DEPLOY_TIMEOUT" in capsys.readouterr().err


class TestUnloadLustre:
    """deploy unloads whatever Lustre is running, however it was mounted."""

    def _unload(self, **ssh: Any) -> None:
        with patch("ltvm_pkg.deploy.run_ssh", **ssh):
            deploy.unload_lustre(_make_vm(name="co9-a"))

    def test_nothing_loaded_is_quiet(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._unload(return_value=_ok(stdout=""))
        assert capsys.readouterr().err == ""

    def test_says_what_it_took_down(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._unload(
            return_value=_ok(
                stdout="unmounted /mnt/lustre /mnt/ost /mnt/mdt\n"
                "mounted\nloaded\n"
            )
        )
        err = capsys.readouterr().err
        assert "Unloaded the running Lustre on co9-a" in err
        assert "/mnt/lustre, /mnt/ost, /mnt/mdt" in err

    def test_still_mounted_is_an_error(self) -> None:
        with pytest.raises(RuntimeError) as exc:
            self._unload(
                return_value=_ok(
                    stdout="unmounted /mnt/mdt\nmounted /mnt/mdt\n"
                    "loaded libcfs\n"
                )
            )
        assert "still mounted on /mnt/mdt" in str(exc.value)
        assert "ltvm stop co9-a && ltvm start co9-a" in str(exc.value)

    def test_timeout_is_an_error(self) -> None:
        with pytest.raises(RuntimeError, match="timed out"):
            self._unload(side_effect=subprocess.TimeoutExpired("ssh", 180))

    def test_unreachable_vm_is_an_error(self) -> None:
        with pytest.raises(RuntimeError, match="rc=255"):
            self._unload(return_value=_fail(rc=255, stderr="no route"))

    def test_script_unmounts_by_hand_mounts_too(self) -> None:
        """Every lustre mount in /proc/mounts, not llmount.sh's own."""
        script = deploy._UNLOAD_SCRIPT
        assert "/proc/mounts" in script
        # llmount.sh's own targets, which a filter on "lustre" alone missed.
        assert '"lustre_tgt"' in script
        assert "llmountcleanup" not in script
        assert script.index("umount -f") < script.index("lustre_rmmod")

    def test_clients_first_then_the_targets_together(
        self, tmp_path: Path
    ) -> None:
        """An MDT waits for the targets that went before it, so they all
        have to be under way at once."""
        mounts, log = tmp_path / "mounts", tmp_path / "log"
        mounts.write_text(
            "/dev/vda / ext4 rw 0 0\n"
            "/dev/vdb /mnt/mds1 lustre_tgt rw 0 0\n"
            "pool/ost1 /mnt/ost1 lustre rw 0 0\n"
            "10.0.0.1@tcp:/lustre /mnt/lustre lustre rw 0 0\n"
        )
        # Each target's umount ends only once the other has started.
        script = (
            "tac() { sed '1!G;h;$!d'; }\nlustre_rmmod() { :; }\n"
            "[() { case $* in '-d '*) return 0;; *) builtin [ \"$@\";; esac; }\n"
            f"umount() {{ echo $2 >> {log}; case $2 in *mds1|*ost1) "
            f"n=0; until builtin [ $(grep -c '[st]1' {log}) = 2 ]; do "
            "builtin [ $((n += 1)) -lt 500 ] || echo alone; "
            "builtin [ $n -lt 500 ] || return; sleep 0.01; done;; esac; }\n"
            + deploy._UNLOAD_SCRIPT.replace("/proc/mounts", str(mounts))
        )
        r = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, timeout=30
        )
        assert "alone" not in r.stdout
        got = log.read_text().splitlines()
        assert got[0] == "/mnt/lustre"
        # The stub's list never shrinks, so the client comes up again.
        assert {"/mnt/mds1", "/mnt/ost1"} <= set(got[1:])


class TestUnmountClients:
    """UNMOUNT_CLIENTS: plain where every server answers, else nothing,
    which leaves the clients to the forced unmount after it."""

    MOUNTS = (
        "/dev/vda / ext4 rw 0 0\n"
        "/dev/mapper/mds1_flakey /mnt/lustre-mds1 lustre rw 0 0\n"
        "10.0.0.1@tcp:/lustre /mnt/lustre lustre rw 0 0\n"
        "10.0.0.1@tcp:/lustre /mnt/lustre2 lustre rw 0 0\n"
    )

    @pytest.mark.parametrize(
        "states, ping_rc, unmounted",
        [
            (["FULL", "IDLE"], 0, ["/mnt/lustre2", "/mnt/lustre"]),
            (["FULL", "DISCONN"], 0, []),
            (["CONNECTING"], 0, []),
            # The server died and the client has yet to notice.
            (["FULL", "FULL"], 1, []),
            # No lctl, or nothing read: nothing says the servers answer.
            ([], 0, []),
        ],
    )
    def test_only_with_every_server_answering(
        self,
        tmp_path: Path,
        states: list[str],
        ping_rc: int,
        unmounted: list[str],
    ) -> None:
        mounts, log = tmp_path / "mounts", tmp_path / "log"
        mounts.write_text(self.MOUNTS)
        log.write_text("")
        imports = "".join(
            f"import:\n    state: {s}\n    connection:\n"
            '       current_connection: "10.0.0.1@tcp"\n'
            for s in states
        )
        (tmp_path / "imports").write_text(imports)
        tac = "tac() { sed '1!G;h;$!d'; }"  # macOS has no tac
        script = (
            f"lctl() {{ cat {tmp_path}/imports; }}\n{tac}\n"
            f'ping() {{ [ "$5" = 10.0.0.1 ] && return {ping_rc}; }}\n'
            f'umount() {{ echo "umount $*" >> {log}; }}\n'
            + deploy.UNMOUNT_CLIENTS.replace("/proc/mounts", str(mounts))
        )
        subprocess.run(["bash", "-c", script], check=False)
        assert log.read_text().splitlines() == [
            f"umount {m}" for m in unmounted
        ]

    @pytest.mark.parametrize(
        ("clear", "state", "want"),
        [
            # A server that answers pings and nothing else: the clear ends
            # only once the client gives up on it, and the client is left
            # mounted, for `umount -f`.
            ("stuck", "FULL", ["clear", "inactive"]),
            # It dropped the client meanwhile.
            ("ok", "DISCONN", ["clear"]),
            ("ok", "FULL", ["clear", "umount /mnt/b", "umount /mnt/lustre"]),
        ],
    )
    def test_the_locks_go_while_it_is_mounted(
        self, tmp_path: Path, clear: str, state: str, want: list[str]
    ) -> None:
        mounts, log = tmp_path / "mounts", tmp_path / "log"
        mounts.write_text(self.MOUNTS.replace("/mnt/lustre2", "/mnt/b"))
        log.write_text("")
        flag, now = tmp_path / "inactive", tmp_path / "state"
        now.write_text("state: FULL\n")
        script = (
            # Waits for what happens and not for a time: a stuck clear has
            # started, and anything else has ended.
            "real=$(command -v sleep)\n"
            "sleep() { : ${first:=$!}; "
            f"if [ {clear} = ok ] || [ $! != $first ]; then wait $!; else "
            f"until [ -s {log} ]; do $real 0.01; done; fi; }}\n"
            "tac() { sed '1!G;h;$!d'; }\nping() { :; }\n"
            "lctl() { case $* in\n"
            f"get_param*) cat {now};;\n"
            f"*lru_size=clear*) echo clear >> {log}; "
            f"echo 'state: {state}' > {now}; [ {clear} = ok ] || "
            f"until [ -e {flag} ]; do $real 0.005; done;;\n"
            f"*active=0*) echo inactive >> {log}; : > {flag};;\nesac; }}\n"
            f"umount() {{ echo umount $1 >> {log}; }}\n"
            + deploy.UNMOUNT_CLIENTS.replace("/proc/mounts", str(mounts))
        )
        subprocess.run(["bash", "-c", script], check=True, timeout=20)
        assert log.read_text().splitlines() == want

    @pytest.mark.parametrize(("nodes", "single"), [((), "1"), (("co",), "")])
    def test_a_clusters_node_is_only_forced(
        self, nodes: tuple[str, ...], single: str
    ) -> None:
        """Its servers may be going down on another node."""
        with (
            patch("ltvm_pkg.admission._cluster_nodes", return_value={*nodes}),
            patch("ltvm_pkg.deploy.run_ssh", return_value=_ok()) as ssh,
        ):
            deploy.unload_lustre(_make_vm(name="co"))
        assert ssh.call_args.args[1] == (
            f"single={single}; {deploy._UNLOAD_SCRIPT}"
        )
        assert f'if [ -n "$single" ]; then {deploy.UNMOUNT_CLIENTS}; fi' in (
            deploy._UNLOAD_SCRIPT
        )

    def test_runs_before_the_forced_unmount(self) -> None:
        script = deploy._UNLOAD_SCRIPT
        assert script.index(deploy.UNMOUNT_CLIENTS) < script.index("umount -f")
        script = lustre_mount.premount_cleanup_script("/usr/lib64/lustre")
        assert script.index(deploy.UNMOUNT_CLIENTS) < script.index(
            "llmountcleanup.sh"
        )

    def test_every_node_and_a_dead_one_is_no_error(self) -> None:
        seen = []

        def fake_ssh(ip: str, cmd: str, **kw: Any) -> MagicMock:
            seen.append(ip)
            if ip == "10.0.0.2":
                raise subprocess.TimeoutExpired(cmd, 60)
            return _ok()

        def load(name: str) -> VMInfo:
            if name == "gone":
                raise VMNotFound(name)
            return _make_vm(name=name, ip=f"10.0.0.{name[-1]}")

        with (
            patch("ltvm_pkg.deploy.run_ssh", side_effect=fake_ssh),
            patch.object(deploy.VMInfo, "load", side_effect=load),
        ):
            _unmount_clients(["n1", "n2", "gone", "n3"])
        assert sorted(seen) == ["10.0.0.1", "10.0.0.2", "10.0.0.3"]


# ── lustre_mount_vm ──────────────────────────────────────


# --------------------------------------------------------------------------
# cmd_deploy: per-kernel staging resolution (lustre_test_vms_v2-eh9)
# --------------------------------------------------------------------------


class TestCmdDeployPerKernelStaging:
    """cmd_deploy resolves staging per-kernel and refuses when the
    legacy per-target staging exists but the per-kernel one doesn't.
    """

    def _setup_lustre_tree(self, build_path: Path) -> None:
        (build_path / "lustre").mkdir(parents=True)
        (build_path / "lnet").mkdir()
        (build_path / "configure.ac").write_text("")

    def test_resolves_under_kernel_subdir(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """The staging path used by cmd_deploy is keyed by kernel."""
        import argparse as ap

        from ltvm_pkg import cli as cli_mod

        build_path = tmp_path / "lustre-release"
        self._setup_lustre_tree(build_path)
        # Seed a fresh per-kernel staging dir with a .ko so the build
        # step is skipped and we can assert the path was used.
        from ltvm_pkg.lustre_build import staging_path

        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("5.14.0-foo\n")
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-eh9", ip="192.168.100.60")
        vm.os_id = "rocky9"
        vm.save()

        # Full stub: cmd_deploy's freshness check reads the kernel
        # build-tree's Module.symvers, so kernel_output_dir must be a
        # real path rather than an auto-created MagicMock attribute.
        tc = _stub_tc()

        captured: dict = {}

        def fake_deploy_to_vm(vm_arg, staging_arg, **kwargs):
            captured["staging"] = Path(staging_arg)
            return {}

        with (
            patch.object(lustre_deploy, "TargetConfig", return_value=tc),
            patch(
                "ltvm_pkg.lustre_deploy.deploy_to_vm",
                side_effect=fake_deploy_to_vm,
            ),
            patch("subprocess.run") as run_mock,
        ):
            # If _staging_is_fresh does get invoked it calls `find`,
            # which we short-circuit to return "fresh" (empty stdout).
            run_mock.return_value = MagicMock(returncode=0, stdout="")
            args = ap.Namespace(
                vm="co1-eh9",
                lustre_tree=str(build_path),
                mount=False,
                target=None,
                kernel=None,
                json=False,
                userspace_only=False,
                force_compat=False,
            )
            cli_mod.cmd_deploy(args)

        assert "staging" in captured
        assert captured["staging"] == staging
        assert captured["staging"].name == "5.14-rhel9.7"

    def test_legacy_staging_triggers_clear_error(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """Legacy per-target staging present + per-kernel missing must
        not silently ship the legacy modules.

        cmd_deploy reaches that by rebuilding, so the `ltvm build lustre`
        child is mocked to fail.  Without the mock this test ran a real
        `ltvm build lustre` and passed only because that failed -- on a
        host with no ltvm on PATH it died with FileNotFoundError, and on
        a host with one it was one missing-artifact check away from
        starting an actual build from the test suite.
        """
        import argparse as ap

        from ltvm_pkg import cli as cli_mod

        build_path = tmp_path / "lustre-release"
        self._setup_lustre_tree(build_path)
        legacy = build_path / ".ltvm-staging" / "rocky9" / "x86_64"
        legacy.mkdir(parents=True)
        (legacy / "old.ko").write_text("")

        vm = _make_vm(name="co1-eh9-legacy", ip="192.168.100.61")
        vm.os_id = "rocky9"
        vm.save()

        tc = MagicMock()
        tc.os_family = "rhel"
        tc.arch = "x86_64"
        tc.resolve_kernel.side_effect = lambda k: k or "5.14-rhel9.7"

        with (
            patch.object(lustre_deploy, "TargetConfig", return_value=tc),
            patch.object(cli_mod, "_gate_lustre_validation"),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm") as deploy_mock,
            patch.object(
                subprocess,
                "run",
                return_value=MagicMock(returncode=1, stdout="", stderr=""),
            ) as run_mock,
        ):
            args = ap.Namespace(
                vm="co1-eh9-legacy",
                lustre_tree=str(build_path),
                mount=False,
                target=None,
                kernel=None,
                json=False,
                userspace_only=False,
                force_compat=False,
            )
            rc = cli_mod.cmd_deploy(args)

        from ltvm_pkg.cli import EXIT_ERROR

        assert rc == EXIT_ERROR
        assert not deploy_mock.called
        # It failed at the rebuild, not somewhere earlier for an
        # unrelated reason -- which is what makes the assertion above
        # evidence that legacy modules are not shipped.
        assert any(
            call.args[0][2:4] == ["build", "lustre"]
            for call in run_mock.call_args_list
        )


# --------------------------------------------------------------------------
# cmd_deploy: full decision-tree coverage for refactor safety
# --------------------------------------------------------------------------


def _setup_lustre_tree(build_path: Path) -> None:
    (build_path / "lustre").mkdir(parents=True)
    (build_path / "lnet").mkdir()
    (build_path / "configure.ac").write_text("")


def _deploy_args(
    vm: str = "co-test",
    lustre_tree: str | None = None,
    *,
    mount: bool = False,
    target: str | None = None,
    kernel: str | None = None,
    json: bool = False,
    userspace_only: bool = False,
    force_compat: bool = False,
) -> argparse.Namespace:
    # Post-merge, cmd_deploy reads the tree from args.lustre_tree
    # (unified with other subcommands); ``build`` here is kept as the
    # test-side kwarg for readability.
    return argparse.Namespace(
        vm=vm,
        lustre_tree=lustre_tree,
        mount=mount,
        target=target,
        kernel=kernel,
        json=json,
        userspace_only=userspace_only,
        force_compat=force_compat,
    )


def _mark_staging_fresh(
    staging: Path,
    build_path: Path,
    tc: Any,
    *,
    kernel: str = "5.14-rhel9.7",
    target: str = "rocky9",
) -> None:
    """Make a staging dir pass cmd_deploy's fast-path freshness check.

    The check now verifies that the staging was built against the
    kernel ABI and configure flags currently in play, not just that no
    source file is newer than the stamp -- so a test that wants "this
    staging is up to date" has to record those too.  Creates the
    kernel build-tree's Module.symvers and the tree's configure stamp
    to match what .ltvm-staging-meta.json claims.
    """
    from ltvm_pkg.lustre_build import _hash_file, _stamp_suffix

    build_tree = Path(tc.kernel_output_dir(kernel=kernel)) / "build-tree"
    build_tree.mkdir(parents=True, exist_ok=True)
    symvers = build_tree / "Module.symvers"
    if not symvers.exists():
        symvers.write_text("dummy symvers\n")
    cfg_hash = "deadbeef" * 8

    meta_file = staging / ".ltvm-staging-meta.json"
    meta = {}
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text())
        except ValueError:
            meta = {}
    meta.setdefault("kernel_version", "5.14.0-fake")
    meta["module_symvers_sha256"] = _hash_file(symvers)
    meta["configure_sha256"] = cfg_hash
    meta_file.write_text(json.dumps(meta))

    (
        build_path / f".ltvm-configure-{_stamp_suffix(target, tc.arch)}"
    ).write_text(cfg_hash + "\n")
    # Writing into the tree root bumps its mtime, and the fast path's
    # `find -newer` compares against the staging stamp -- so re-touch
    # the stamp last or the setup makes itself look stale.
    (staging / ".ltvm-staging-stamp").touch()


# cmd_deploy's freshness check reads the kernel build-tree's
# Module.symvers, so the stub's kernel_output_dir has to be a path
# tests can actually write to -- "/fake/kernels/..." cannot be created.
DEPMOD = f"depmod -a && ldconfig && rm -f {deploy.UNFINISHED_DEPLOY}"
_STUB_KERNELS_ROOT = Path(tempfile.mkdtemp(prefix="ltvm-test-kernels-"))


def _stub_tc() -> MagicMock:
    """Standard TargetConfig stub used by cmd_deploy tests."""
    tc = MagicMock()
    tc.os_family = "rhel"
    tc.arch = "x86_64"
    tc.resolve_kernel.side_effect = lambda k: k or "5.14-rhel9.7"
    tc.kernel_output_dir.side_effect = lambda kernel=None: (
        _STUB_KERNELS_ROOT / f"{kernel or '5.14-rhel9.7'}"
    )
    return tc


class TestCmdDeployErrorPaths:
    """Error-path branches of cmd_deploy that gate downstream work."""

    def test_vm_not_found_returns_error(self, tmp_sockets: Path) -> None:
        """A missing VM exits with EXIT_ERROR, never touches build."""
        from ltvm_pkg import cli as cli_mod

        args = _deploy_args(vm="ghost", lustre_tree=None)
        with patch("ltvm_pkg.lustre_deploy.TargetConfig") as tc_mock:
            rc = cli_mod.cmd_deploy(args)
        assert rc == 1
        # TargetConfig is never even instantiated when VM lookup fails.
        tc_mock.assert_not_called()

    def test_no_target_and_no_os_id_errors(self, tmp_sockets: Path) -> None:
        """VM with no os_id and no --target gives a clear error."""
        from ltvm_pkg import cli as cli_mod

        vm = _make_vm(name="co1-no-target", ip="10.0.0.10")
        vm.os_id = ""  # no recorded OS
        vm.save()

        args = _deploy_args(vm="co1-no-target", lustre_tree=None)
        rc = cli_mod.cmd_deploy(args)
        assert rc == 1

    def test_unknown_target_yields_targetconfig_error(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """A ValueError out of TargetConfig is surfaced as a friendly error."""
        from ltvm_pkg import cli as cli_mod

        vm = _make_vm(name="co1-unknown", ip="10.0.0.11")
        vm.os_id = "bogusos"
        vm.save()

        args = _deploy_args(vm="co1-unknown", lustre_tree=str(tmp_path))
        with patch.object(
            lustre_deploy, "TargetConfig", side_effect=ValueError("nope")
        ):
            rc = cli_mod.cmd_deploy(args)
        assert rc == 1

    def test_kernel_the_vm_does_not_boot_errors(
        self,
        tmp_sockets: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """--kernel was checked, then replaced by the VM's own kernel."""
        from ltvm_pkg import cli as cli_mod

        vm = _make_vm(name="co1-kern", ip="10.0.0.15")
        vm.os_id = "rocky9"
        vm.kernel = "/a/kernels/5.14-rhel9.7-5.14.0-611.el9_7/vmlinuz"
        vm.save()

        _setup_lustre_tree(tmp_path / "tree")

        def deploy(kernel: str) -> str:
            args = _deploy_args(
                vm="co1-kern", lustre_tree=str(tmp_path / "tree")
            )
            args.kernel = kernel
            next_step = CommandError("preparing")
            with (
                patch.object(
                    lustre_deploy, "TargetConfig", return_value=_stub_tc()
                ),
                patch.object(lustre_deploy, "_prepare", side_effect=next_step),
            ):
                assert cli_mod.cmd_deploy(args) == 1
            return capsys.readouterr().err

        err = deploy("5.14-rhel9.5")
        assert "boots kernel 5.14-rhel9.7-5.14.0-611.el9_7" in err
        assert "5.14-rhel9.5" in err
        # Its own, by either name, goes on.
        for own in ("5.14-rhel9.7", "5.14-rhel9.7-5.14.0-611.el9_7"):
            assert deploy(own) == "error: preparing\n"

    def test_build_path_missing_errors(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """An explicit --build that points at a nonexistent dir errors."""
        from ltvm_pkg import cli as cli_mod

        vm = _make_vm(name="co1-nodir", ip="10.0.0.12")
        vm.os_id = "rocky9"
        vm.save()

        args = _deploy_args(
            vm="co1-nodir", lustre_tree=str(tmp_path / "does-not-exist")
        )
        with patch.object(
            lustre_deploy, "TargetConfig", return_value=_stub_tc()
        ):
            rc = cli_mod.cmd_deploy(args)
        assert rc == 1

    def test_build_path_not_lustre_tree_errors(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """A --build dir that lacks configure.ac/lustre/lnet fails fast."""
        from ltvm_pkg import cli as cli_mod

        bad = tmp_path / "not-a-lustre-tree"
        bad.mkdir()

        vm = _make_vm(name="co1-bad", ip="10.0.0.13")
        vm.os_id = "rocky9"
        vm.save()

        args = _deploy_args(vm="co1-bad", lustre_tree=str(bad))
        with patch.object(
            lustre_deploy, "TargetConfig", return_value=_stub_tc()
        ):
            rc = cli_mod.cmd_deploy(args)
        assert rc == 1

    def test_userspace_only_no_staging_errors(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """--userspace-only with no pre-existing staging exits with error."""
        from ltvm_pkg import cli as cli_mod

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)

        vm = _make_vm(name="co1-uspace", ip="10.0.0.14")
        vm.os_id = "rocky9"
        vm.save()

        args = _deploy_args(
            vm="co1-uspace", lustre_tree=str(build_path), userspace_only=True
        )
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm") as deploy_mock,
        ):
            rc = cli_mod.cmd_deploy(args)
        assert rc == 1
        deploy_mock.assert_not_called()

    def test_deploy_to_vm_runtimeerror_returns_error(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """deploy_to_vm raising RuntimeError flows back as EXIT_ERROR."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("")
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-rterr", ip="10.0.0.15")
        vm.os_id = "rocky9"
        vm.save()

        args = _deploy_args(vm="co1-rterr", lustre_tree=str(build_path))
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch(
                "ltvm_pkg.lustre_deploy.deploy_to_vm",
                side_effect=RuntimeError("ssh died"),
            ),
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
        ):
            rc = cli_mod.cmd_deploy(args)
        assert rc == 1


class TestCmdDeployUserspaceOnly:
    """--userspace-only happy path skips kernel modules and forwards flag."""

    def test_userspace_only_forwards_flag_to_deploy(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("")
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-uspace-ok", ip="10.0.0.16")
        vm.os_id = "rocky9"
        vm.save()

        captured: dict = {}

        def fake_deploy_to_vm(vm_arg, staging_arg, **kwargs):
            captured.update(kwargs)
            captured["staging"] = Path(staging_arg)
            return {}

        args = _deploy_args(
            vm="co1-uspace-ok",
            lustre_tree=str(build_path),
            userspace_only=True,
        )
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch(
                "ltvm_pkg.lustre_deploy.deploy_to_vm",
                side_effect=fake_deploy_to_vm,
            ),
        ):
            rc = cli_mod.cmd_deploy(args)

        assert rc == 0
        assert captured.get("userspace_only") is True
        assert captured["staging"] == staging


class TestCmdDeployBundledSnapshot:
    """Bundled-snapshot detection and rsync mirroring path."""

    def _make_snapshot(
        self, tc_output_dir: Path, kernel: str = "5.14-rhel9.7"
    ) -> Path:
        """Lay down a snapshot dir with the marker file."""
        snap = tc_output_dir / "kernels" / kernel / "lustre-artifacts"
        snap.mkdir(parents=True)
        (snap / ".ltvm-snapshot.json").write_text("{}")
        # Real snapshot would contain usr/, lib/modules/, etc.
        (snap / "usr").mkdir()
        (snap / "lib").mkdir()
        (snap / "marker.ko").write_text("from-snapshot")
        return snap

    def test_bundled_snapshot_used_when_no_build_arg(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """No --build + bundled snapshot present -> the snapshot is
        deployed as it stands, with nothing written under it."""
        from ltvm_pkg import cli as cli_mod

        tc_out = tmp_path / "tc-out"
        snap = self._make_snapshot(tc_out)

        vm = _make_vm(name="co1-bundled", ip="10.0.0.17")
        vm.os_id = "rocky9"
        vm.save()

        tc = _stub_tc()
        tc.output_dir = tc_out

        captured: dict = {}

        def fake_deploy_to_vm(vm_arg, staging_arg, **kwargs):
            captured["staging"] = Path(staging_arg)
            return {}

        args = _deploy_args(vm="co1-bundled", lustre_tree=None)
        import os as _os

        before = sorted(p for p in tc_out.rglob("*"))
        # The artifacts dir is read-only on a shared host.
        for p in [tc_out, *before]:
            p.chmod(p.stat().st_mode & ~0o222)
        old = _os.getcwd()
        try:
            _os.chdir(tmp_path)
            with (
                patch.object(lustre_deploy, "TargetConfig", return_value=tc),
                patch(
                    "ltvm_pkg.lustre_deploy.deploy_to_vm",
                    side_effect=fake_deploy_to_vm,
                ),
                patch("subprocess.run") as run_mock,
            ):
                rc = cli_mod.cmd_deploy(args)
        finally:
            _os.chdir(old)
            for p in [tc_out, *before]:
                p.chmod(p.stat().st_mode | 0o200)

        assert rc == 0
        assert captured["staging"] == snap
        run_mock.assert_not_called()
        assert sorted(p for p in tc_out.rglob("*")) == before

    def test_bundled_snapshot_for_the_vms_kernel_not_the_default(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """A VM booting a non-default kernel gets that kernel's bundle,
        never the default kernel's."""
        from ltvm_pkg import cli as cli_mod

        tc_out = tmp_path / "tc-out"
        self._make_snapshot(tc_out, kernel="5.14-rhel9.7")
        snap = self._make_snapshot(tc_out, kernel="5.14-rhel9.8")

        vm = _make_vm(name="co1-bundled98", ip="10.0.0.20")
        vm.os_id = "rocky9"
        vm.kernel = str(tc_out / "kernels" / "5.14-rhel9.8" / "vmlinuz")
        vm.save()

        tc = _stub_tc()
        tc.output_dir = tc_out
        captured: dict = {}

        def fake_deploy_to_vm(vm_arg, staging_arg, **kwargs):
            captured["staging"] = Path(staging_arg)
            return {}

        args = _deploy_args(vm="co1-bundled98", lustre_tree=None)
        with (
            patch.object(lustre_deploy, "TargetConfig", return_value=tc),
            patch(
                "ltvm_pkg.lustre_deploy.deploy_to_vm",
                side_effect=fake_deploy_to_vm,
            ),
        ):
            rc = cli_mod.cmd_deploy(args)

        assert rc == 0
        assert captured["staging"] == snap

    def test_no_bundle_for_the_vms_kernel_names_the_ones_there_are(
        self,
        tmp_sockets: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc_out = tmp_path / "tc-out"
        self._make_snapshot(tc_out, kernel="5.14-rhel9.7")
        (tc_out / "kernels" / "5.14-rhel9.8").mkdir()

        vm = _make_vm(name="co1-nobundle", ip="10.0.0.21")
        vm.os_id = "rocky9"
        vm.kernel = str(tc_out / "kernels" / "5.14-rhel9.8" / "vmlinuz")
        vm.save()

        tc = _stub_tc()
        tc.output_dir = tc_out
        args = _deploy_args(vm="co1-nobundle", lustre_tree=None)
        import os as _os

        old = _os.getcwd()
        try:
            _os.chdir(tmp_path)
            with (
                patch.object(lustre_deploy, "TargetConfig", return_value=tc),
                patch("ltvm_pkg.lustre_deploy.deploy_to_vm") as deploy_mock,
            ):
                rc = cli_mod.cmd_deploy(args)
        finally:
            _os.chdir(old)

        assert rc == 1
        deploy_mock.assert_not_called()
        err = capsys.readouterr().err
        assert "boots 5.14-rhel9.8" in err
        assert "for 5.14-rhel9.7 only" in err

    def test_bundle_recording_another_kernel_is_refused(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod

        tc_out = tmp_path / "tc-out"
        snap = self._make_snapshot(tc_out)
        (snap / ".ltvm-snapshot.json").write_text(
            '{"kernel": "5.14-rhel9.5-5.14.0-503.40.1.el9_5"}'
        )

        vm = _make_vm(name="co1-snapkern", ip="10.0.0.22")
        vm.os_id = "rocky9"
        vm.save()

        tc = _stub_tc()
        tc.output_dir = tc_out
        args = _deploy_args(vm="co1-snapkern", lustre_tree=None)
        with (
            patch.object(lustre_deploy, "TargetConfig", return_value=tc),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm") as deploy_mock,
        ):
            rc = cli_mod.cmd_deploy(args)

        assert rc == 1
        deploy_mock.assert_not_called()

    def test_bundled_snapshot_skips_lustre_tree_validation(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """Snapshot DESTDIR layout has no configure.ac -- must not error."""
        from ltvm_pkg import cli as cli_mod

        tc_out = tmp_path / "tc-out"
        snap = self._make_snapshot(tc_out)

        # Sanity: the snapshot dir really does NOT look like a lustre tree.
        assert not (snap / "configure.ac").exists()
        assert not (snap / "lustre").exists()

        vm = _make_vm(name="co1-snap-ok", ip="10.0.0.19")
        vm.os_id = "rocky9"
        vm.save()

        tc = _stub_tc()
        tc.output_dir = tc_out

        with (
            patch.object(lustre_deploy, "TargetConfig", return_value=tc),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm"),
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout="", stderr=""),
            ),
        ):
            args = _deploy_args(vm="co1-snap-ok", lustre_tree=None)
            rc = cli_mod.cmd_deploy(args)

        # Should succeed (rc=0), not bail with "not a Lustre source tree".
        assert rc == 0


class TestCmdDeployVariantPropagation:
    """Variant-aware staging path resolution."""

    def test_mofed_variant_routes_to_mofed_staging(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """A VM with variant=mofed-24 deploys from the mofed-24 staging dir."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path,
            "rocky9",
            arch="x86_64",
            kernel="5.14-rhel9.7",
            variant="mofed-24",
        )
        staging.mkdir(parents=True)
        (staging / "ko2iblnd.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("")
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-mofed", ip="10.0.0.20")
        vm.os_id = "rocky9"
        vm.variant = "mofed-24"
        vm.save()

        captured: dict = {}

        def fake_deploy_to_vm(vm_arg, staging_arg, **kwargs):
            captured["staging"] = Path(staging_arg)
            return {}

        args = _deploy_args(vm="co1-mofed", lustre_tree=str(build_path))
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ) as tc_mock,
            patch(
                "ltvm_pkg.lustre_deploy.deploy_to_vm",
                side_effect=fake_deploy_to_vm,
            ),
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
        ):
            rc = cli_mod.cmd_deploy(args)

        assert rc == 0
        # TargetConfig must be invoked with variant=mofed-24
        kwargs = tc_mock.call_args.kwargs
        assert kwargs.get("variant") == "mofed-24"
        # Staging is the variant's own dir, a sibling of the base
        # kernel dir rather than nested inside it.
        assert captured["staging"].name == "5.14-rhel9.7__mofed-24"
        assert captured["staging"].parent.name == "x86_64"


class TestCmdDeployKernelMismatch:
    """VM kernel vs target default kernel routing."""

    def test_vm_kernel_overrides_target_default_for_staging(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """A VM booted on a non-default kernel gets staging keyed to that kernel."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        # Note: target default is 5.14-rhel9.7; VM is on 5.14-rhel9.5.
        staging = staging_path(
            build_path,
            "rocky9",
            arch="x86_64",
            kernel="5.14-rhel9.5",
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("")
        _mark_staging_fresh(
            staging, build_path, _stub_tc(), kernel="5.14-rhel9.5"
        )

        vm = _make_vm(name="co1-altkern", ip="10.0.0.21")
        vm.os_id = "rocky9"
        # vm.kernel is a path-like value -- the parent dir name is the
        # kernel key. Mirror what create writes: <kerndir>/vmlinux.
        vm.kernel = "/fake/artifacts/rocky9/x86_64/kernels/5.14-rhel9.5/vmlinux"
        vm.save()

        captured: dict = {}

        def fake_deploy_to_vm(vm_arg, staging_arg, **kwargs):
            captured["staging"] = Path(staging_arg)
            return {}

        args = _deploy_args(vm="co1-altkern", lustre_tree=str(build_path))
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch(
                "ltvm_pkg.lustre_deploy.deploy_to_vm",
                side_effect=fake_deploy_to_vm,
            ),
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
        ):
            rc = cli_mod.cmd_deploy(args)

        assert rc == 0
        # Staging dir is keyed by the VM's kernel (rhel9.5), not the
        # target default (rhel9.7).
        assert captured["staging"].name == "5.14-rhel9.5"

    def test_vm_kernel_forwarded_to_build_lustre_subprocess(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """When build is invoked, --kernel <vm_kernel> is forwarded."""
        from ltvm_pkg import cli as cli_mod

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        # No fresh staging -> build_lustre is invoked.

        vm = _make_vm(name="co1-fwd", ip="10.0.0.22")
        vm.os_id = "rocky9"
        vm.kernel = "/fake/artifacts/rocky9/x86_64/kernels/5.14-rhel9.5/vmlinux"
        vm.save()

        run_calls: list = []

        def fake_run(cmd, *args, **kwargs):
            run_calls.append(cmd)
            # Build returns 1 so we abort cleanly after capturing the cmd.
            return MagicMock(returncode=1, stdout="", stderr="")

        args = _deploy_args(vm="co1-fwd", lustre_tree=str(build_path))
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch.object(cli_mod, "_gate_lustre_validation"),
            patch("subprocess.run", side_effect=fake_run),
        ):
            rc = cli_mod.cmd_deploy(args)

        assert rc == 1
        build_calls = [c for c in run_calls if "build" in c and "lustre" in c]
        assert build_calls, f"build subprocess not found in {run_calls}"
        cmd = build_calls[0]
        # This checkout's ltvm: the one in PATH may be another version,
        # without the target.
        own = Path(cli_mod.__file__).resolve().parents[2] / "ltvm"
        at = cmd.index("build")  # sudo -u USER can come first
        assert cmd[at - 2 : at + 2] == [
            sys.executable,
            str(own),
            "build",
            "lustre",
        ]
        assert "--kernel" in cmd
        idx = cmd.index("--kernel")
        assert cmd[idx + 1] == "5.14-rhel9.5"
        assert "--arch" in cmd
        assert cmd[cmd.index("--arch") + 1] == "x86_64"

    def test_configure_forwarded_even_when_staging_is_fresh(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """--configure reaches build lustre, and skips the fresh fast path.

        The fast path compares the staging with the tree's last configure,
        not with the flags asked for, so it would ship the old build.
        """
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("5.14.0-foo\n")
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-cfg", ip="10.0.0.23")
        vm.os_id = "rocky9"
        vm.save()

        run_calls: list = []

        def fake_run(cmd, *args, **kwargs):
            run_calls.append(cmd)
            return MagicMock(returncode=1, stdout="", stderr="")

        args = _deploy_args(vm="co1-cfg", lustre_tree=str(build_path))
        args.configure = "--enable-crypto"
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch.object(cli_mod, "_gate_lustre_validation"),
            patch("subprocess.run", side_effect=fake_run),
        ):
            rc = cli_mod.cmd_deploy(args)

        assert rc == 1
        build_calls = [
            c
            for c in run_calls
            if isinstance(c, list) and "build" in c and "lustre" in c
        ]
        assert build_calls, f"build subprocess not found in {run_calls}"
        assert "--configure=--enable-crypto" in build_calls[0]


class TestCmdDeployForceCompat:
    """--force-compat silences refuse but not hard error in the deploy path."""

    def test_force_compat_threaded_into_gate(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """force_compat=True is forwarded to _gate_lustre_validation."""
        from ltvm_pkg import cli as cli_mod

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)

        vm = _make_vm(name="co1-fc", ip="10.0.0.23")
        vm.os_id = "rocky9"
        vm.save()

        gate_calls: list = []

        def fake_gate(
            tc,
            lustre_tree,
            *,
            force,
            kernel_build_tree=None,
            kernel=None,
            use_json=False,
        ):
            gate_calls.append({"force": force, "kernel": kernel})

        args = _deploy_args(
            vm="co1-fc", lustre_tree=str(build_path), force_compat=True
        )
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch.object(
                cli_mod, "_gate_lustre_validation", side_effect=fake_gate
            ),
            # Build subprocess fails -> stops before deploy.
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=1, stdout=""),
            ),
        ):
            cli_mod.cmd_deploy(args)

        assert gate_calls, "_gate_lustre_validation was not called"
        assert gate_calls[0]["force"] is True
        # The gate must be told which kernel is being deployed, not left
        # to fall back to the target's default.
        assert gate_calls[0]["kernel"] == "5.14-rhel9.7"

    def test_force_compat_does_not_silence_hard_error(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """--force-compat overrides 'refuse' but NOT 'error' (hard parse fail)."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)

        vm = _make_vm(name="co1-fc-hard", ip="10.0.0.24")
        vm.os_id = "rocky9"
        vm.save()

        hard_err = ValidationResult(
            status="error",
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="parse failure",
        )

        args = _deploy_args(
            vm="co1-fc-hard", lustre_tree=str(build_path), force_compat=True
        )
        # _gate_lustre_validation raises SystemExit on "error" even with
        # force.  cmd_deploy is dispatched directly (not through _vm_call)
        # so SystemExit propagates -- this is intentional, since the
        # caller is the top-level dispatch table which converts it to rc.
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch.object(cli_mod, "validate_target", return_value=hard_err),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm") as deploy_mock,
        ):
            assert cli_mod.cmd_deploy(args) == 1
        deploy_mock.assert_not_called()

    @pytest.mark.parametrize("status", ["refuse", "error"])
    def test_a_refusal_is_json_under_json(
        self,
        tmp_sockets: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        status: str,
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_compat import ValidationResult

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        vm = _make_vm(name="co1-fc-json", ip="10.0.0.25")
        vm.os_id = "rocky9"
        vm.save()
        result = ValidationResult(
            status=status,
            mode=None,
            kernel_version=None,
            matched_in=None,
            message="no such series",
        )
        args = _deploy_args(
            vm="co1-fc-json", lustre_tree=str(build_path), json=True
        )
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch.object(cli_mod, "validate_target", return_value=result),
        ):
            assert cli_mod.cmd_deploy(args) == 1
        out, err = capsys.readouterr()
        assert out == ""
        assert json.loads(err)["error"] == "no such series"


class TestCmdDeployMountAndKver:
    """--mount triggers lustre_mount_vm; staging meta drives kver recording."""

    def test_mount_mounts_the_vm(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("")
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-mount", ip="10.0.0.25")
        vm.os_id = "rocky9"
        vm.save()

        args = _deploy_args(
            vm="co1-mount", lustre_tree=str(build_path), mount=True
        )
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm"),
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
            patch.object(lustre_mount, "mount") as mount_mock,
        ):
            rc = cli_mod.cmd_deploy(args)

        assert rc == 0
        mount_mock.assert_called_once_with(
            load_nodes("co1-mount"), lustre_mount.MountOptions(), "rhel"
        )

    def test_a_mount_of_a_clusters_node_warns(
        self,
        tmp_sockets: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Before the build, which takes minutes, and goes on."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.vm_state import ClusterInfo

        _make_vm(name="co1-mds", ip="10.0.0.25").save()
        ClusterInfo("co1", [{"name": "co1-mds", "roles": ["mgs"]}]).save()
        args = _deploy_args(vm="co1-mds", lustre_tree="/x", mount=True)
        for args.mount in (True, False):
            # The next step.
            stop = patch.object(
                lustre_deploy, "_tree", side_effect=CommandError("", 9)
            )
            with stop:
                assert cli_mod.cmd_deploy(args) == 9
            said = "ltvm cluster llmount co1" in capsys.readouterr().err
            assert said is args.mount

    def test_a_refused_deploy_leaves_no_claim(
        self, tmp_sockets: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg import vm_claim

        _make_vm(name="co1-single", ip="10.0.0.25").save()
        args = _deploy_args(vm="co1-single", lustre_tree="/x", mount=False)
        args.real_nids = True
        with patch.object(vm_claim, "auto_claim") as claim:
            assert cli_mod.cmd_deploy(args) == 1
        assert "--real-nids needs --mount" in capsys.readouterr().err
        claim.assert_not_called()

    def test_mount_timeout_reaches_llmount(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("")
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-mount", ip="10.0.0.25")
        vm.os_id = "rocky9"
        vm.save()

        args = _deploy_args(
            vm="co1-mount", lustre_tree=str(build_path), mount=True
        )
        args.mount_timeout = 1234
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm"),
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
            patch.object(lustre_mount, "mount") as mount_mock,
        ):
            cli_mod.cmd_deploy(args)
        assert mount_mock.call_args.args[1].timeout == 1234

    def test_json_emits_an_envelope_on_success(
        self, tmp_sockets: Path, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Every print in cmd_deploy is `if not use_json`-guarded and
        there was no final _output, so `deploy-lustre --json` wrote
        nothing at all to stdout on success -- an empty document for
        exactly the consumers --json exists for."""
        import json as _json

        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("")
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-json", ip="10.0.0.26")
        vm.os_id = "rocky9"
        vm.save()

        args = _deploy_args(
            vm="co1-json", lustre_tree=str(build_path), json=True
        )
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm"),
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
        ):
            rc = cli_mod.cmd_deploy(args)

        assert rc == 0
        payload = _json.loads(capsys.readouterr().out)
        assert payload["action"] == "deploy-lustre"
        assert payload["vm"] == "co1-json"
        assert payload["target"] == "rocky9"
        assert payload["mounted"] is False
        assert payload["staging"] == str(staging)

    def test_json_mount_keeps_llmount_output_off_stdout(
        self,
        tmp_sockets: Path,
        tmp_path: Path,
        capfd: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """llmount's own stdout was printed unconditionally, landing in
        the middle of the JSON document under --mount --json."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("")
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-jmount", ip="10.0.0.27")
        vm.os_id = "rocky9"
        vm.save()

        args = _deploy_args(
            vm="co1-jmount",
            lustre_tree=str(build_path),
            mount=True,
            json=True,
        )
        # capfd's own sys.stdout does not go through fd 1.
        monkeypatch.setattr(sys, "stdout", open(1, "w", closefd=False))
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm"),
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
            patch.object(
                lustre_mount,
                "mount",
                side_effect=lambda *a: os.system("echo llmount output"),
            ),
        ):
            rc = cli_mod.cmd_deploy(args)

        assert rc == 0
        sys.stdout.flush()
        out, err = capfd.readouterr()
        assert json.loads(out)["mounted"] is True
        assert "llmount output" in err

    def test_mount_failure_propagates(
        self,
        tmp_sockets: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("")
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-mount-fail", ip="10.0.0.26")
        vm.os_id = "rocky9"
        vm.save()

        args = _deploy_args(
            vm="co1-mount-fail", lustre_tree=str(build_path), mount=True
        )
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm"),
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
            patch.object(
                lustre_mount,
                "mount",
                side_effect=lustre_mount.ScriptFailed("llmount.sh", 7),
            ),
        ):
            rc = run_handler(cli_mod.cmd_deploy, args, False)
        assert rc == 1
        assert "llmount.sh failed (rc=7)" in capsys.readouterr().err

    def test_kver_from_staging_meta_recorded(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """The kver from .ltvm-staging-meta.json is recorded on the VM."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("")
        (staging / ".ltvm-staging-meta.json").write_text(
            '{"kernel_version": "5.14.0-from-staging"}'
        )
        # After the meta write: _mark_staging_fresh merges the
        # freshness fields into whatever meta is already there.
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-kver", ip="10.0.0.27")
        vm.os_id = "rocky9"
        vm.save()

        args = _deploy_args(vm="co1-kver", lustre_tree=str(build_path))
        update_calls: list = []
        from ltvm_pkg.vm_state import VMInfo as _VMI

        orig = _VMI.update_deploy

        def capture(self, epoch, build_path, kver, *rest):
            update_calls.append({"kver": kver, "build_path": build_path})
            return orig(self, epoch, build_path, kver, *rest)

        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm", return_value={}),
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
            patch.object(_VMI, "update_deploy", capture),
        ):
            cli_mod.cmd_deploy(args)

        assert update_calls
        assert update_calls[0]["kver"] == "5.14.0-from-staging"

    def test_update_deploy_permissionerror_warns_not_fail(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        """PermissionError on metadata save is a warning, not failure."""
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path
        from ltvm_pkg.vm_state import VMInfo as _VMI

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("")
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-perm", ip="10.0.0.28")
        vm.os_id = "rocky9"
        vm.save()

        args = _deploy_args(vm="co1-perm", lustre_tree=str(build_path))
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm"),
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
            patch.object(
                _VMI, "update_deploy", side_effect=PermissionError("nope")
            ),
        ):
            rc = cli_mod.cmd_deploy(args)
        # Still successful: deploy itself worked, only the bookkeeping failed.
        assert rc == 0


class TestVerifyDeployedModules:
    """A deploy that ships stale modules must not pass silently."""

    def _staging(self, tmp_path, mods):
        d = tmp_path / "staging"
        d.mkdir()
        for name in mods:
            (d / name).write_bytes(b"\x7fELF fake")
        return d

    def _vm(self):
        return VMInfo("co1-test", "10.0.0.1")

    def test_warns_on_mismatch(self, tmp_path, capsys):
        from unittest.mock import MagicMock, patch

        from ltvm_pkg.deploy import verify_deployed_modules

        staging = self._staging(tmp_path, ["osc.ko", "lov.ko"])
        with (
            patch(
                "ltvm_pkg.deploy.read_modinfo_field",
                side_effect=lambda p, f: "STAGED_" + p.name,
            ),
            patch("ltvm_pkg.deploy.run_ssh") as ssh,
        ):
            ssh.return_value = MagicMock(
                returncode=0, stdout="osc STAGED_osc.ko\nlov OLDBUILD\n"
            )
            verify_deployed_modules(self._vm(), staging)
        err = capsys.readouterr().err
        assert "do not match" in err
        assert "lov.ko" in err
        assert "osc.ko" not in err

    def test_silent_when_all_match(self, tmp_path, capsys):
        from unittest.mock import MagicMock, patch

        from ltvm_pkg.deploy import verify_deployed_modules

        staging = self._staging(tmp_path, ["osc.ko"])
        with (
            patch(
                "ltvm_pkg.deploy.read_modinfo_field",
                side_effect=lambda p, f: "SAME",
            ),
            patch("ltvm_pkg.deploy.run_ssh") as ssh,
        ):
            ssh.return_value = MagicMock(returncode=0, stdout="osc SAME\n")
            verify_deployed_modules(self._vm(), staging)
        assert capsys.readouterr().err == ""

    def test_module_absent_on_vm_is_not_stale(self, tmp_path, capsys):
        """A staged module the VM does not have is not evidence of staleness."""
        from unittest.mock import MagicMock, patch

        from ltvm_pkg.deploy import verify_deployed_modules

        staging = self._staging(tmp_path, ["osc.ko"])
        with (
            patch(
                "ltvm_pkg.deploy.read_modinfo_field",
                side_effect=lambda p, f: "SAME",
            ),
            patch("ltvm_pkg.deploy.run_ssh") as ssh,
        ):
            ssh.return_value = MagicMock(returncode=0, stdout="osc \n")
            verify_deployed_modules(self._vm(), staging)
        assert capsys.readouterr().err == ""

    def test_ssh_failure_warns_but_does_not_raise(self, tmp_path, capsys):
        from unittest.mock import MagicMock, patch

        from ltvm_pkg.deploy import verify_deployed_modules

        staging = self._staging(tmp_path, ["osc.ko"])
        with (
            patch(
                "ltvm_pkg.deploy.read_modinfo_field",
                side_effect=lambda p, f: "SAME",
            ),
            patch("ltvm_pkg.deploy.run_ssh") as ssh,
        ):
            ssh.return_value = MagicMock(returncode=255, stdout="")
            verify_deployed_modules(self._vm(), staging)
        assert "could not verify" in capsys.readouterr().err


class TestOstFileKb:
    """The size of each file-backed OST."""

    def test_capped_at_the_disk_size(self) -> None:
        free = 100 * 1024 * 1024
        assert deploy.ost_file_kb(free, 6, 512000) == 512000

    def test_shares_the_space_after_the_reserve(self) -> None:
        space = deploy.OST_FILE_RESERVE_KB + 6 * 300 * 1024
        assert deploy.ost_file_kb(space, 6, 512000) == 300 * 1024

    def test_rounds_down_to_a_mib(self) -> None:
        space = deploy.OST_FILE_RESERVE_KB + 300 * 1024 + 7
        assert deploy.ost_file_kb(space, 1, 0) == 300 * 1024

    def test_too_small_is_zero(self) -> None:
        space = deploy.OST_FILE_RESERVE_KB + 6 * 100 * 1024
        assert deploy.ost_file_kb(space, 6, 512000) == 0


class TestCmdDeployOstCount:
    """deploy-lustre --ost-count reaches deploy_to_vm, or is refused."""

    def _run(self, tmp_path: Path, **flags: Any) -> tuple[int, MagicMock]:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        (staging / ".ltvm-staging-stamp").write_text("")
        _mark_staging_fresh(staging, build_path, _stub_tc())

        vm = _make_vm(name="co1-osts", ip="10.0.0.16")
        vm.os_id = "rocky9"
        vm.save()

        args = _deploy_args(vm="co1-osts", lustre_tree=str(build_path))
        for k, v in flags.items():
            setattr(args, k, v)
        with (
            patch.object(
                lustre_deploy, "TargetConfig", return_value=_stub_tc()
            ),
            patch("ltvm_pkg.lustre_deploy.deploy_to_vm") as deploy_mock,
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
        ):
            rc = cli_mod.cmd_deploy(args)
        return rc, deploy_mock

    def test_forwarded(self, tmp_sockets: Path, tmp_path: Path) -> None:
        rc, deploy_mock = self._run(tmp_path, ost_count=8)
        assert rc == 0
        assert deploy_mock.call_args.kwargs["ost_count"] == 8

    def test_absent_is_none(self, tmp_sockets: Path, tmp_path: Path) -> None:
        """A plain redeploy leaves the VM's count as it is."""
        rc, deploy_mock = self._run(tmp_path)
        assert rc == 0
        assert deploy_mock.call_args.kwargs["ost_count"] is None

    def test_lnet_required_only_with_mount(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        rc, deploy_mock = self._run(tmp_path)
        assert rc == 0
        assert deploy_mock.call_args.kwargs["lnet_required"] is False

    def test_negative_refused(self, tmp_sockets: Path, tmp_path: Path) -> None:
        rc, deploy_mock = self._run(tmp_path, ost_count=-1)
        assert rc == 1
        deploy_mock.assert_not_called()

    def test_with_ram_osts_refused(
        self, tmp_sockets: Path, tmp_path: Path
    ) -> None:
        rc, deploy_mock = self._run(tmp_path, ost_count=8, ram_osts=4)
        assert rc == 1
        deploy_mock.assert_not_called()


class TestTargetsUnformatted:
    """deploy-lustre's hint that a suite needs llmount.sh first."""

    def _check(self, rc: int, **disks: int) -> tuple[bool, MagicMock]:
        vm = VMInfo(name="co9-x", ip="192.168.100.9", **disks)
        with patch.object(
            deploy, "run_ssh", return_value=MagicMock(returncode=rc)
        ) as ssh:
            return deploy.targets_unformatted(vm), ssh

    def test_blank_disk_is_unformatted(self) -> None:
        unformatted, ssh = self._check(2, mdt_disks=1, ost_disks=2)
        assert unformatted
        assert "/dev/vdb" in ssh.call_args.args[1]

    def test_formatted_disk_is_not(self) -> None:
        assert not self._check(0, mdt_disks=1)[0]

    def test_blkid_error_is_not_taken_as_blank(self) -> None:
        assert not self._check(4, ost_disks=1)[0]

    def test_no_disks_asks_nothing(self) -> None:
        unformatted, ssh = self._check(2)
        assert not unformatted
        assert not ssh.called

    def test_hung_ssh_is_not_taken_as_blank(self) -> None:
        vm = VMInfo(name="co9-x", ip="192.168.100.9", mdt_disks=1)
        with patch.object(
            deploy, "run_ssh", side_effect=subprocess.TimeoutExpired("ssh", 15)
        ):
            assert not deploy.targets_unformatted(vm)


class TestAusterWrapper:
    """Images from before the wrapper get it at deploy."""

    def test_written_only_when_absent(self, tmp_path: Path) -> None:
        script = deploy.AUSTER_WRAPPER_SCRIPT.replace(
            "/usr/local/bin", str(tmp_path / "bin")
        )
        subprocess.run(["bash", "-c", script], check=True)
        wrapper = tmp_path / "bin/auster"
        body = wrapper.read_text()
        assert body.startswith("#!/bin/sh\n")
        assert '[ -x "$d/auster" ] && exec "$d/auster" "$@"' in body
        assert wrapper.stat().st_mode & 0o111
        wrapper.write_text("mine")
        subprocess.run(["bash", "-c", script], check=True)
        assert wrapper.read_text() == "mine"

    def test_matches_the_images(self) -> None:
        tools = Path("targets/common/build-tools.sh").read_text()
        assert deploy._AUSTER_WRAPPER in tools


# -- stale modules the build did not produce --------------------------


class TestUnstagedModules:
    """A client-only build over an image with a server build must not
    leave the old server modules (lfsck, mdt, ...) in the same
    directory, where modprobe fails with "Unknown symbol"."""

    def _tree(self, base: Path, files: list[str]) -> None:
        for f in files:
            p = base / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("")

    def test_removes_only_unstaged_modules_in_staged_dirs(
        self, tmp_path: Path
    ) -> None:
        lus = "lib/modules/5.14/extra/kernel/fs/lustre"
        lnet = "lib/modules/5.14/extra/kernel/net/lustre"
        staging = tmp_path / "staging"
        self._tree(
            staging, [f"{lus}/lustre.ko", f"{lus}/osc.ko", f"{lnet}/lnet.ko"]
        )
        root = tmp_path / "vm"
        self._tree(
            root,
            [
                f"{lus}/lustre.ko",
                f"{lus}/osc.ko.xz",
                f"{lus}/lfsck.ko",
                f"{lus}/mdt.ko",
                f"{lus}/README",
                f"{lnet}/lnet.ko",
                "lib/modules/5.14/extra/zfs/zfs.ko",
            ],
        )
        script = deploy.unstaged_modules_script(staging, root=str(root))
        r = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=True
        )
        left = sorted(
            str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()
        )
        assert left == sorted(
            [
                f"{lus}/README",
                f"{lus}/lustre.ko",
                f"{lus}/osc.ko.xz",
                f"{lnet}/lnet.ko",
                "lib/modules/5.14/extra/zfs/zfs.ko",
            ]
        )
        assert r.stdout.count("removed ") == 2

    def test_no_staged_modules_no_script(self, tmp_path: Path) -> None:
        (tmp_path / "usr/bin").mkdir(parents=True)
        assert deploy.unstaged_modules_script(tmp_path) == ""

    def test_userspace_only_does_not_prune(self, staging: Path) -> None:
        ssh_cmds: list[str] = []
        with (
            patch("ltvm_pkg.deploy._stream_tree"),
            patch(
                "ltvm_pkg.deploy.run_ssh",
                side_effect=lambda ip, cmd, **kw: ssh_cmds.append(cmd) or _ok(),
            ),
        ):
            deploy.deploy_to_vm(_make_vm(), staging, userspace_only=True)
        assert not any("removed" in c for c in ssh_cmds)


class TestTarCreateArgv:
    """Deploy's tar must not ship macOS metadata into the guest."""

    def test_linux_is_plain_tar(self, tmp_path: Path) -> None:
        with patch("ltvm_pkg.host_setup.is_macos", return_value=False):
            argv, env = deploy._tar_create_argv(tmp_path)
        assert argv == ["tar", "cf", "-", "-C", str(tmp_path)]
        assert env is None

    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS bsdtar")
    def test_no_appledouble_entries(self, tmp_path: Path) -> None:
        """APFS files carry xattrs; bsdtar left alone writes a ._ twin
        for each, which landed in the guest as ._libcfs.ko and broke
        depmod."""
        tree = tmp_path / "tree"
        (tree / "lib/modules/5.14").mkdir(parents=True)
        ko = tree / "lib/modules/5.14/libcfs.ko"
        ko.write_bytes(b"\x7fELF")
        subprocess.run(
            ["xattr", "-w", "com.ltvm.test", "1", str(ko)], check=True
        )
        argv, env = deploy._tar_create_argv(tree)
        out = subprocess.run(
            [*argv, "."], env=env, capture_output=True, check=True
        ).stdout
        names = subprocess.run(
            ["tar", "tf", "-"], input=out, capture_output=True, check=True
        ).stdout.decode()
        assert "./lib/modules/5.14/libcfs.ko" in names.split()
        assert "._" not in names
        assert b"LIBARCHIVE.xattr" not in out


class TestCmdDeployKernelConfig:
    def _deploy(
        self,
        tmp_path: Path,
        recorded: str,
        capsys,
        vmlinux: str = "",
        btf_config: bool = False,
    ) -> str:
        from ltvm_pkg import cli as cli_mod
        from ltvm_pkg.lustre_build import _hash_file, staging_path

        build_path = tmp_path / "lustre-release"
        _setup_lustre_tree(build_path)
        staging = staging_path(
            build_path, "rocky9", arch="x86_64", kernel="5.14-rhel9.7"
        )
        staging.mkdir(parents=True)
        (staging / "lustre.ko").write_text("")
        tc = _stub_tc()
        # its own kernel dir: the shared stub root must not keep a .config
        tc.kernel_output_dir.side_effect = lambda kernel=None: (
            tmp_path / "kernels" / (kernel or "5.14-rhel9.7")
        )
        _mark_staging_fresh(staging, build_path, tc)
        kconfig = tc.kernel_output_dir() / "build-tree" / ".config"
        kconfig.write_text(
            "CONFIG_FS_VERITY=y\n"
            + ("CONFIG_DEBUG_INFO_BTF_MODULES=y\n" if btf_config else "")
        )
        meta_file = staging / ".ltvm-staging-meta.json"
        meta = json.loads(meta_file.read_text())
        if recorded != "absent":
            meta["kernel_config_sha256"] = recorded or _hash_file(kconfig)
        if vmlinux:
            from tests.test_gaps import fake_vmlinux

            fake_vmlinux(kconfig.parent.parent / "vmlinux", b"\x01" * 20)
            (kconfig.parent / "vmlinux").symlink_to("/vmlinux")
            meta["kernel_vmlinux_id"] = "" if vmlinux == "none" else vmlinux
        meta_file.write_text(json.dumps(meta))
        (staging / ".ltvm-staging-stamp").touch()

        vm = _make_vm(name="co1-kconfig", ip="10.0.0.17")
        vm.os_id = "rocky9"
        vm.save()
        args = _deploy_args(vm="co1-kconfig", lustre_tree=str(build_path))
        with (
            patch.object(lustre_deploy, "TargetConfig", return_value=tc),
            patch(
                "ltvm_pkg.lustre_deploy.deploy_to_vm",
                side_effect=RuntimeError("stop here"),
            ),
            patch(
                "subprocess.run",
                return_value=MagicMock(returncode=0, stdout=""),
            ),
        ):
            try:
                cli_mod.cmd_deploy(args)
            except BaseException:  # noqa: BLE001 - the rebuild is not stubbed
                pass
        return capsys.readouterr().out

    def test_same_config_is_fresh(
        self, tmp_sockets: Path, tmp_path: Path, capsys
    ) -> None:
        out = self._deploy(tmp_path, "", capsys)
        assert "Kernel config changed" not in out
        assert "Staging up to date" in out

    def test_changed_config_rebuilds(
        self, tmp_sockets: Path, tmp_path: Path, capsys
    ) -> None:
        out = self._deploy(tmp_path, "0" * 64, capsys)
        assert "Kernel config changed since staging was built" in out

    def test_unrecorded_config_rebuilds(
        self, tmp_sockets: Path, tmp_path: Path, capsys
    ) -> None:
        out = self._deploy(tmp_path, "absent", capsys)
        assert "Kernel config changed since staging was built" in out

    def test_staging_without_btf_rebuilds_once_possible(
        self, tmp_sockets: Path, tmp_path: Path, capsys
    ) -> None:
        out = self._deploy(tmp_path, "", capsys, "none", btf_config=True)
        assert "Kernel vmlinux changed since staging was built" in out

    def test_kernel_without_module_btf_stays_fresh(
        self, tmp_sockets: Path, tmp_path: Path, capsys
    ) -> None:
        out = self._deploy(tmp_path, "", capsys, "none")
        assert "Kernel vmlinux changed" not in out
        assert "Staging up to date" in out

    def test_changed_vmlinux_rebuilds(
        self, tmp_sockets: Path, tmp_path: Path, capsys
    ) -> None:
        out = self._deploy(tmp_path, "", capsys, vmlinux="1:2")
        assert "Kernel vmlinux changed since staging was built" in out


class TestCheckBtfBase:
    def _check(self, tmp_path: Path, want: str, have: str | None) -> None:
        from ltvm_pkg import deploy, vm_commands

        (tmp_path / ".ltvm-staging-meta.json").write_text(
            json.dumps({"kernel_vmlinux_id": want})
        )
        vm = _make_vm(name="co1-btfbase", ip="10.0.0.18")
        with patch.object(
            vm_commands, "_vm_kernel_build_id", return_value=have
        ):
            deploy._check_btf_base(vm, tmp_path)

    def test_same_build(self, tmp_path: Path) -> None:
        self._check(tmp_path, "aa" * 20, "aa" * 20)

    def test_other_build_refused(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="another build"):
            self._check(tmp_path, "aa" * 20, "bb" * 20)

    def test_unreadable_guest_refused(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="could not read"):
            self._check(tmp_path, "aa" * 20, None)

    def test_no_btf_or_no_build_id(self, tmp_path: Path) -> None:
        self._check(tmp_path, "", "bb" * 20)
        self._check(tmp_path, "12:34", "bb" * 20)


class TestStripModules:
    def test_strips_what_was_staged(self, tmp_path: Path) -> None:
        extra = tmp_path / "lib" / "modules" / "5.14" / "extra"
        extra.mkdir(parents=True)
        for name in ("lnet.ko", "a b.ko", "Module.symvers"):
            (extra / name).touch()
        vm = MagicMock(ssh_host="10.0.0.1")
        with patch("ltvm_pkg.deploy.run_ssh", return_value=_ok()) as ssh:
            deploy.strip_modules(vm, [tmp_path])
        assert ssh.call_args.args[1] == (
            "strip --strip-debug '/lib/modules/5.14/extra/a b.ko' "
            "/lib/modules/5.14/extra/lnet.ko"
        )

    def test_nothing_staged_runs_nothing(self, tmp_path: Path) -> None:
        with patch("ltvm_pkg.deploy.run_ssh") as ssh:
            deploy.strip_modules(MagicMock(), [tmp_path])
        ssh.assert_not_called()

    def test_a_guest_without_strip_keeps_them(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        ko = tmp_path / "lib" / "modules" / "k" / "lnet.ko"
        ko.parent.mkdir(parents=True)
        ko.touch()
        vm = MagicMock(ssh_host="10.0.0.1")
        vm.name = "co1-single"
        failed = MagicMock(returncode=127, stdout="", stderr="no strip")
        with patch("ltvm_pkg.deploy.run_ssh", return_value=failed):
            deploy.strip_modules(vm, [tmp_path])
        assert "co1-single: could not strip" in capsys.readouterr().err
