"""flake_capture: capturing, freezing and dumping a failed node, with ssh
and QMP replaced by fakes.  No VM, ssh or QEMU is touched."""

from __future__ import annotations

import os
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import flake_capture as fc
from ltvm_pkg import host_dump
from ltvm_pkg.suite_run import Unreachable
from ltvm_pkg.vm_state import VMInfo, VMNotFound

GiB = 1 << 30
Usage = namedtuple("Usage", "total used free")


def _info(name: str, mem: int = 2048) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        ip="192.168.100.9",
        ssh_host="192.168.100.9",
        socket_path=Path(f"/qmp/{name}.sock"),
        pid=4242,
        mem=mem,
    )


@pytest.fixture
def vms(monkeypatch: pytest.MonkeyPatch) -> dict[str, SimpleNamespace]:
    known = {"n1": _info("n1"), "n2": _info("n2")}

    def load(name: str) -> SimpleNamespace:
        if name not in known:
            raise VMNotFound(f"VM '{name}' not found")
        return known[name]

    monkeypatch.setattr(fc.VMInfo, "load", staticmethod(load))
    return known


# -- capture_node -------------------------------------------------------


def test_fork_capture_uses_the_pinned_forward(monkeypatch, tmp_path):
    vm = VMInfo(
        "vf1", "10.77.0.15", fork_ram="/ram", fork_mb=512, ssh_port=1234
    )
    monkeypatch.setattr(VMInfo, "load", lambda name: vm)
    commands = []

    def run(argv, **kw):
        commands.append(argv)
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(fc.subprocess, "run", run)
    assert fc._ssh_to_file(vm.name, "true", tmp_path / "out", 1) == (0, "")
    assert fc._copy_crash(vm.name, tmp_path, 1) is None
    assert "root@127.0.0.1" in commands[0]
    assert "Port=1234" in commands[0]
    assert "StrictHostKeyChecking=yes" in commands[0]
    assert "root@127.0.0.1:/var/crash/" in commands[1]
    assert "Port=1234" in commands[1][commands[1].index("-e") + 1]


class FakeGuest:
    """Answers capture_node's ssh commands by the first word that
    matches; an answer is (rc, stderr, stdout) or an exception."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.commands: list[str] = []
        self.crash_copied = False

    def ssh_to_file(
        self, node: str, command: str, out: Path, timeout: float
    ) -> tuple[int, str]:
        fc.VMInfo.load(node)
        self.commands.append(command)
        key = next(k for k in self.answers if k in command)
        a = self.answers[key]
        if isinstance(a, Exception):
            raise a
        rc, err, text = a
        out.write_text(text)
        return rc, err

    def copy_crash(self, node: str, dest: Path, timeout: float) -> str | None:
        self.crash_copied = True
        (dest / "crash" / "127.0.0.1-x").mkdir(parents=True)
        (dest / "crash" / "127.0.0.1-x" / "vmcore").write_text("core")
        return None


# The crash command also says "dmesg", so it is matched first.
GOOD = {
    "/var/crash": (3, "", ""),
    "get_param": (0, "", "debug_mb=11\n"),
    "lctl dk": (0, "", "00000100:...:dk line\n"),
    "dmesg": (0, "", "[    0.0] Linux version\n"),
    "uptime": (0, "", " up 3 min\nboot_id abc\n"),
}


def _capture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    answers: dict[str, Any],
    node: str = "n1",
) -> tuple[dict[str, Any], FakeGuest]:
    g = FakeGuest(answers)
    monkeypatch.setattr(fc, "_ssh_to_file", g.ssh_to_file)
    monkeypatch.setattr(fc, "_copy_crash", g.copy_crash)
    return fc.capture_node(node, tmp_path / "cap"), g


class TestCaptureNode:
    def test_all_steps(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        r, g = _capture(monkeypatch, tmp_path, GOOD)
        assert r["errors"] == {}
        assert set(r["files"]) == {
            "lctl-params.txt",
            "lctl-dk.log",
            "dmesg.txt",
            "uptime-boot.txt",
        }
        assert r["bytes"] == sum(r["files"].values())
        d = tmp_path / "cap"
        assert (d / "lctl-dk.log").read_text().endswith("dk line\n")
        assert "boot_id" in (d / "uptime-boot.txt").read_text()
        # No /var/crash entry: nothing copied, no file, no error.
        assert not g.crash_copied
        assert not (d / "crash-dmesg.txt").exists()

    def test_no_lustre_keeps_the_rest(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        answers = dict(GOOD)
        answers["get_param"] = (127, "lctl: command not found", "")
        answers["lctl dk"] = (127, "lctl: command not found", "")
        r, _ = _capture(monkeypatch, tmp_path, answers)
        assert list(r["errors"]) == ["lctl_dk"]
        assert "rc=127" in r["errors"]["lctl_dk"]
        assert set(r["files"]) == {"dmesg.txt", "uptime-boot.txt"}
        assert not (tmp_path / "cap" / "lctl-dk.log").exists()
        assert not (tmp_path / "cap" / "lctl-params.txt").exists()

    @pytest.mark.parametrize(
        ("key", "step", "name"),
        [
            ("lctl dk", "lctl_dk", "lctl-dk.log"),
            ("dmesg", "dmesg", "dmesg.txt"),
            ("uptime", "uptime", "uptime-boot.txt"),
        ],
    )
    def test_each_step_fails_alone(
        self,
        vms: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        key: str,
        step: str,
        name: str,
    ) -> None:
        answers = dict(GOOD)
        answers[key] = Unreachable("n1: no answer in 60s")
        r, _ = _capture(monkeypatch, tmp_path, answers)
        assert set(r["errors"]) == {step}
        assert r["errors"][step] == "n1: no answer in 60s"
        assert name not in r["files"]
        assert len(r["files"]) == (2 if step == "lctl_dk" else 3)

    def test_ssh_failure_is_named(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        answers = dict(GOOD)
        answers["dmesg"] = (255, "Connection refused", "")
        r, _ = _capture(monkeypatch, tmp_path, answers)
        assert r["errors"] == {"dmesg": "ssh failed: Connection refused"}

    def test_unreachable_node_records_every_step(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        down = Unreachable("n1: no answer in 60s")
        r, g = _capture(monkeypatch, tmp_path, dict.fromkeys(GOOD, down))
        assert set(r["errors"]) == {"lctl_dk", "dmesg", "uptime", "crash"}
        assert r["files"] == {}
        assert r["bytes"] == 0
        assert len(g.commands) == 5

    def test_unknown_vm(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        r, _ = _capture(monkeypatch, tmp_path, GOOD, node="gone")
        assert set(r["errors"]) == {"lctl_dk", "dmesg", "uptime", "crash"}
        assert "not found" in r["errors"]["dmesg"]

    def test_kdump_crash_is_copied(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        answers = dict(GOOD)
        answers["/var/crash"] = (0, "", "Kernel panic - not syncing\n")
        r, g = _capture(monkeypatch, tmp_path, answers)
        assert g.crash_copied
        assert r["errors"] == {}
        assert r["files"]["crash-dmesg.txt"] > 0
        assert r["files"]["crash"] == len("core")

    def test_a_dump_the_host_wrote_is_saved(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        d = host_dump.new_dump_dir("n1")
        (d / host_dump.VMCORE).write_text("host core")
        (d / host_dump.DMESG).write_text("Kernel panic - not syncing\n")
        down = Unreachable("n1: no answer in 60s")
        r, _ = _capture(monkeypatch, tmp_path, dict.fromkeys(GOOD, down))
        cap = tmp_path / "cap"
        saved = cap / "crash" / d.name
        assert (saved / host_dump.VMCORE).read_text() == "host core"
        assert "panic" in (cap / "crash-dmesg.txt").read_text()
        assert r["files"]["crash"] == len("host core") + len(
            "Kernel panic - not syncing\n"
        )
        assert "host_dump" not in r["errors"]

    def test_a_dump_from_before_the_farm_is_not_this_crash(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def dump(text: str, when: float) -> Path:
            d = host_dump.new_dump_dir("n1")
            (d / host_dump.VMCORE).write_text(text)
            (d / host_dump.DMESG).write_text(text)
            os.utime(d / host_dump.VMCORE, (when, when))
            return d

        old = dump("old panic", 1000)
        g = FakeGuest(GOOD)
        monkeypatch.setattr(fc, "_ssh_to_file", g.ssh_to_file)
        r = fc.capture_node("n1", tmp_path / "a", since=2000)
        assert "crash" not in r["files"]
        assert "crash-dmesg.txt" not in r["files"]
        assert not (tmp_path / "a" / "crash").exists()
        new = dump("new panic", 3000)
        r = fc.capture_node("n1", tmp_path / "b", since=2000)
        assert (tmp_path / "b/crash-dmesg.txt").read_text() == "new panic"
        assert (tmp_path / "b/crash" / new.name).is_dir()
        assert not (tmp_path / "b/crash" / old.name).exists()

    @pytest.mark.parametrize("where", ["root", "dump"])
    def test_a_dump_directory_that_cannot_be_read_is_an_error(
        self,
        vms: Any,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        where: str,
    ) -> None:
        d = host_dump.new_dump_dir("n1")
        (d / host_dump.VMCORE).write_text("host core")
        for _ in range(3):
            host_dump.new_dump_dir("n1")  # no vmcore: a dump that failed
        locked = d if where == "dump" else d.parent
        locked.chmod(0)
        try:
            if os.access(locked, os.R_OK):
                pytest.skip("root reads any directory")
            err = fc.save_host_dumps("n1", tmp_path / "x")
            r, _ = _capture(monkeypatch, tmp_path, GOOD)
        finally:
            locked.chmod(0o755)
        assert err is not None and str(locked) in err
        assert str(locked) in r["errors"]["host_dump"]

    def test_a_host_dump_that_cannot_be_copied_is_an_error(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        d = host_dump.new_dump_dir("n1")
        (d / host_dump.VMCORE).write_text("host core")

        def full(src: Path, dest: Path) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(host_dump, "copy_dump", full)
        r, _ = _capture(monkeypatch, tmp_path, GOOD)
        assert "No space left" in r["errors"]["host_dump"]

    def test_crash_copy_failure_keeps_the_dmesg_tail(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        answers = dict(GOOD)
        answers["/var/crash"] = (0, "", "Kernel panic\n")
        g = FakeGuest(answers)
        monkeypatch.setattr(fc, "_ssh_to_file", g.ssh_to_file)
        monkeypatch.setattr(fc, "_copy_crash", lambda *a: "rsync rc=12: x")
        r = fc.capture_node("n1", tmp_path / "cap")
        assert r["errors"] == {"crash": "rsync rc=12: x"}
        assert "crash-dmesg.txt" in r["files"]
        assert "crash" not in r["files"]

    def test_crash_without_dmesg_is_still_copied(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        answers = dict(GOOD)
        answers["/var/crash"] = (4, "", "/var/crash/127.0.0.1-x/\n")
        r, g = _capture(monkeypatch, tmp_path, answers)
        assert g.crash_copied
        assert r["errors"] == {
            "crash_dmesg": "no vmcore-dmesg.txt in /var/crash/127.0.0.1-x/"
        }
        assert r["files"]["crash"] == len("core")
        assert "crash-dmesg.txt" not in r["files"]
        assert not (tmp_path / "cap" / "crash-dmesg.txt").exists()

    def test_failed_dmesg_tail_still_copies_the_crash(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        answers = dict(GOOD)
        answers["/var/crash"] = (1, "tail: Permission denied", "")
        r, g = _capture(monkeypatch, tmp_path, answers)
        assert g.crash_copied
        assert r["errors"] == {"crash_dmesg": "rc=1: tail: Permission denied"}
        assert r["files"]["crash"] == len("core")

    def test_unreachable_crash_probe_copies_nothing(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        answers = dict(GOOD)
        answers["/var/crash"] = (255, "Connection refused", "")
        r, g = _capture(monkeypatch, tmp_path, answers)
        assert not g.crash_copied
        assert r["errors"] == {"crash": "ssh failed: Connection refused"}

    def test_crash_dmesg_command_exit_codes(self, tmp_path: Path) -> None:
        import subprocess

        def run(root: Path) -> subprocess.CompletedProcess[str]:
            cmd = fc._CRASH_DMESG.replace("/var/crash", str(root))
            return subprocess.run(
                ["bash", "-c", cmd], capture_output=True, text=True
            )

        root = tmp_path / "crash"
        root.mkdir()
        assert run(root).returncode == 3
        (root / "127.0.0.1-x").mkdir()
        (root / "127.0.0.1-x" / "vmcore").write_text("core")
        r = run(root)
        assert r.returncode == 4
        assert r.stdout.strip() == f"{root}/127.0.0.1-x/"
        (root / "127.0.0.1-x" / "vmcore-dmesg.txt").write_text("panic\n")
        r = run(root)
        assert r.returncode == 0
        assert r.stdout == "panic\n"

    def test_ssh_to_file_timeout_is_unreachable(
        self, vms: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import subprocess

        def run(*a: Any, **kw: Any) -> None:
            raise subprocess.TimeoutExpired("ssh", kw["timeout"])

        monkeypatch.setattr(fc.subprocess, "run", run)
        with pytest.raises(Unreachable, match="no answer in 5s"):
            fc._ssh_to_file("n1", "dmesg", tmp_path / "x", 5)


# -- freeze / thaw ------------------------------------------------------


class FakeQemu:
    """QMP for a set of VMs: run state, dumps and the calls made."""

    def __init__(self, state: str = "running") -> None:
        self.states: dict[Path, str] = {}
        self.default = state
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.fail: dict[str, Exception] = {}
        self.formats = ["elf", "kdump-zlib", "kdump-raw-zlib", "win-dmp"]
        self.dump_polls = ["active", "completed"]
        self.dump_size = 3 * GiB
        # QEMU stops a running guest for the dump and resumes it after.
        self.restores = True

    def state(self, sock: Path) -> str:
        return self.states.get(sock, self.default)

    def qmp_execute(
        self,
        sock: Path,
        command: str,
        arguments: dict[str, Any] | None = None,
        timeout: float = 5,
    ) -> Any:
        self.calls.append((command, arguments))
        if command in self.fail:
            raise self.fail[command]
        if command == "stop":
            self.states[sock] = "paused"
        elif command == "cont":
            self.states[sock] = "running"
        elif command == "query-dump-guest-memory-capability":
            return {"formats": self.formats}
        elif command == "dump-guest-memory":
            assert arguments is not None
            self.dump_path = Path(arguments["protocol"][len("file:") :])
            self.was = self.state(sock)
            if self.was == "running":
                self.states[sock] = "paused"
        elif command == "query-dump":
            status = self.dump_polls.pop(0)
            if status != "active":
                with open(self.dump_path, "wb") as f:
                    f.truncate(self.dump_size)
                if self.was == "running" and self.restores:
                    self.states[sock] = "running"
            return {"status": status}
        return {}

    def run_state(self, info: Any) -> str | None:
        return self.state(info.socket_path)

    def commands(self) -> list[str]:
        return [c for c, _ in self.calls]


@pytest.fixture
def qemu(monkeypatch: pytest.MonkeyPatch, vms: Any) -> FakeQemu:
    q = FakeQemu()
    monkeypatch.setattr(fc, "qmp_execute", q.qmp_execute)
    monkeypatch.setattr(fc, "run_state", q.run_state)
    monkeypatch.setattr(fc.time, "sleep", lambda s: None)
    monkeypatch.setattr(fc, "_qemu_uid", lambda pid: os.geteuid())
    monkeypatch.setattr(
        fc.shutil, "disk_usage", lambda p: Usage(100 * GiB, 0, 50 * GiB)
    )
    return q


class TestFreezeThaw:
    def test_freeze_then_thaw(self, qemu: FakeQemu) -> None:
        assert fc.freeze(["n1", "n2"]) == {"n1": "paused", "n2": "paused"}
        assert qemu.commands() == ["stop", "stop"]
        assert fc.thaw(["n1", "n2"]) == {"n1": "running", "n2": "running"}

    def test_one_node_failing_does_not_stop_the_rest(
        self, qemu: FakeQemu
    ) -> None:
        out = fc.freeze(["gone", "n2"])
        assert out["gone"].startswith("error: stop: ")
        assert out["n2"] == "paused"

    def test_qmp_error_is_reported(self, qemu: FakeQemu) -> None:
        qemu.fail["cont"] = OSError("Connection refused")
        assert fc.thaw(["n1"]) == {"n1": "error: cont: Connection refused"}

    def test_no_run_state(
        self, qemu: FakeQemu, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(fc, "run_state", lambda info: None)
        assert fc.freeze(["n1"]) == {"n1": "error: no run state"}


# -- dump_memory --------------------------------------------------------


class TestDumpMemory:
    def test_arguments(self, qemu: FakeQemu, tmp_path: Path) -> None:
        path = tmp_path / "d" / "vmcore"
        r = fc.dump_memory("n1", path, fmt="kdump-zlib")
        assert r["errors"] == []
        args = next(a for c, a in qemu.calls if c == "dump-guest-memory")
        assert args == {
            "paging": False,
            "protocol": f"file:{path}",
            "format": "kdump-zlib",
            "detach": True,
        }
        assert r["path"] == str(path)
        assert r["format"] == "kdump-zlib"
        assert r["bytes"] == 3 * GiB

    def test_relative_path_is_made_absolute(
        self,
        qemu: FakeQemu,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # QEMU's working directory is /, not ours.
        monkeypatch.chdir(tmp_path)
        r = fc.dump_memory("n1", Path("vmcore"))
        assert r["path"] == str(tmp_path / "vmcore")

    @pytest.mark.parametrize("before", ["running", "paused"])
    def test_run_state_is_kept(
        self, qemu: FakeQemu, tmp_path: Path, before: str
    ) -> None:
        qemu.default = before
        r = fc.dump_memory("n1", tmp_path / "vmcore")
        assert r["errors"] == []
        assert r["state"] == before
        assert qemu.commands().count("query-dump") == 2
        assert "stop" not in qemu.commands()
        assert "cont" not in qemu.commands()

    def test_a_guest_left_paused_is_not_continued(
        self, qemu: FakeQemu, tmp_path: Path
    ) -> None:
        # The operator paused it during the dump, or QEMU did not resume it.
        qemu.restores = False
        r = fc.dump_memory("n1", tmp_path / "vmcore")
        assert r["state"] == "paused"
        assert r["errors"] == ["n1: was running, now paused"]
        assert "cont" not in qemu.commands()
        assert "stop" not in qemu.commands()

    def test_a_paused_guest_left_running_is_not_stopped(
        self, qemu: FakeQemu, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qemu.default = "paused"
        real = qemu.qmp_execute

        def resumes(sock: Path, command: str, *a: Any, **kw: Any) -> Any:
            out = real(sock, command, *a, **kw)
            if command == "query-dump":
                qemu.states[sock] = "running"
            return out

        monkeypatch.setattr(fc, "qmp_execute", resumes)
        r = fc.dump_memory("n1", tmp_path / "vmcore")
        assert r["state"] == "running"
        assert r["errors"] == ["n1: was paused, now running"]
        assert "stop" not in qemu.commands()

    def test_query_dump_failure_leaves_the_guest_alone(
        self, qemu: FakeQemu, tmp_path: Path
    ) -> None:
        qemu.fail["query-dump"] = OSError("Connection reset")
        r = fc.dump_memory("n1", tmp_path / "vmcore")
        # The dump is still running, so QEMU has the guest paused.
        assert r["state"] == "paused"
        assert r["errors"] == [
            "query-dump: Connection reset",
            "n1: was running, now paused",
        ]
        assert "cont" not in qemu.commands()

    def test_failed_dump(self, qemu: FakeQemu, tmp_path: Path) -> None:
        qemu.dump_polls = ["active", "failed"]
        r = fc.dump_memory("n1", tmp_path / "vmcore")
        assert r["errors"] == ["dump failed"]
        assert r["state"] == "running"

    def test_dump_past_its_timeout(
        self, qemu: FakeQemu, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qemu.dump_polls = ["active"] * 10
        clock = iter(range(0, 1000, 10))
        monkeypatch.setattr(fc.time, "monotonic", lambda: next(clock))
        r = fc.dump_memory("n1", tmp_path / "vmcore", timeout=30)
        assert r["errors"] == ["dump still running after 30s"]
        assert "cont" not in qemu.commands()

    def test_qmp_refuses_the_dump(self, qemu: FakeQemu, tmp_path: Path) -> None:
        qemu.fail["dump-guest-memory"] = RuntimeError("dump in progress")
        r = fc.dump_memory("n1", tmp_path / "vmcore")
        assert r["errors"] == ["dump-guest-memory: dump in progress"]

    @pytest.mark.parametrize("fmt", ["ELF", "raw", "win-dmp", ""])
    def test_format_validation(
        self, qemu: FakeQemu, tmp_path: Path, fmt: str
    ) -> None:
        with pytest.raises(ValueError, match="dump format"):
            fc.dump_memory("n1", tmp_path / "vmcore", fmt=fmt)
        assert qemu.calls == []

    def test_format_this_qemu_lacks(
        self, qemu: FakeQemu, tmp_path: Path
    ) -> None:
        r = fc.dump_memory("n1", tmp_path / "vmcore", fmt="kdump-lzo")
        assert r["errors"] == [
            "this QEMU cannot write kdump-lzo dumps; it offers "
            "elf, kdump-zlib, kdump-raw-zlib, win-dmp"
        ]
        assert "dump-guest-memory" not in qemu.commands()

    def test_low_disk_is_refused(
        self, qemu: FakeQemu, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 2048 MiB guest needs 2252 MiB; 2200 MiB free is short.
        monkeypatch.setattr(
            fc.shutil,
            "disk_usage",
            lambda p: Usage(100 * GiB, 0, 2200 << 20),
        )
        r = fc.dump_memory("n1", tmp_path / "vmcore")
        assert len(r["errors"]) == 1
        assert "not enough space" in r["errors"][0]
        assert "2200 MiB free, need 2252 MiB" in r["errors"][0]
        assert qemu.calls == []

    def test_existing_file_is_not_overwritten(
        self, qemu: FakeQemu, tmp_path: Path
    ) -> None:
        path = tmp_path / "vmcore"
        path.write_text("an earlier dump")
        r = fc.dump_memory("n1", path)
        assert "exists" in r["errors"][0]
        assert path.read_text() == "an earlier dump"
        assert qemu.calls == []

    def test_unknown_vm(self, qemu: FakeQemu, tmp_path: Path) -> None:
        r = fc.dump_memory("gone", tmp_path / "vmcore")
        assert "not found" in r["errors"][0]

    def test_no_qmp(
        self, qemu: FakeQemu, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(fc, "run_state", lambda info: None)
        r = fc.dump_memory("n1", tmp_path / "vmcore")
        assert r["errors"] == ["n1: QMP does not answer"]
        assert "dump-guest-memory" not in qemu.commands()

    def test_root_qemus_dump_is_given_back(
        self, qemu: FakeQemu, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if os.geteuid() == 0:
            pytest.skip("runs as a user whose QEMU is root's")
        monkeypatch.setattr(fc, "_qemu_uid", lambda pid: 0)
        given: list[Path] = []
        monkeypatch.setattr(fc, "_give_back", lambda p: given.append(p) or None)
        path = tmp_path / "vmcore"
        r = fc.dump_memory("n1", path)
        assert r["errors"] == []
        assert given == [path]

    def test_give_back_failure_is_reported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(fc, "invoking_user", lambda: ("paf", "paf"))
        seen: list[list[str]] = []

        def sudo_run(cmd: list[str], **kw: Any) -> Any:
            seen.append(cmd)
            assert kw["noninteractive"] is True
            return SimpleNamespace(returncode=1)

        monkeypatch.setattr(fc, "sudo_run", sudo_run)
        err = fc._give_back(Path("/d/vmcore"))
        assert seen == [["chown", "paf:paf", "/d/vmcore"]]
        assert err == "dump is owned by root; chown to paf failed"


# -- drgn_check ---------------------------------------------------------


class TestDrgnCheck:
    def _run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rc: int = 0,
        out: str = "",
        err: str = "",
    ) -> list[list[str]]:
        seen: list[list[str]] = []

        def run(argv: list[str], **kw: Any) -> Any:
            seen.append(argv)
            return SimpleNamespace(returncode=rc, stdout=out, stderr=err)

        monkeypatch.setattr(fc.shutil, "which", lambda n: "/bin/drgn")
        monkeypatch.setattr(fc.subprocess, "run", run)
        return seen

    def test_elf_with_vmlinux(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        core = tmp_path / "vmcore"
        core.write_bytes(b"\x7fELF" + bytes(12))
        seen = self._run(monkeypatch, out="5.14.0-741\n")
        r = fc.drgn_check(core, Path("/k/vmlinux"))
        assert r == {"ok": True, "release": "5.14.0-741", "error": None}
        assert "--architecture" not in seen[0]
        assert seen[0][seen[0].index("-s") + 1] == "/k/vmlinux"

    @pytest.mark.parametrize("magic", [b"KDUMP   ", b"makedumpfile"])
    def test_kdump_names_the_architecture(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, magic: bytes
    ) -> None:
        core = tmp_path / "vmcore"
        core.write_bytes(magic + bytes(8))
        seen = self._run(monkeypatch, out="5.14\n")
        fc.drgn_check(core, Path("/k/vmlinux"), arch="aarch64")
        assert seen[0][seen[0].index("--architecture") + 1] == "aarch64"

    def test_failure_reports_the_last_line(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        core = tmp_path / "vmcore"
        core.write_bytes(bytes(16))
        self._run(monkeypatch, rc=1, err="Traceback\nunrecognized dump\n")
        r = fc.drgn_check(core)
        assert r == {"ok": False, "release": None, "error": "unrecognized dump"}

    def test_no_drgn(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(fc.shutil, "which", lambda n: None)
        r = fc.drgn_check(Path("/x"))
        assert r["error"] == "drgn not found"
