"""Tests for ltvm_pkg/host_dump.py: the host's crash dumps of a guest."""

from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ltvm_pkg import host_dump
from ltvm_pkg.vm_state import VMInfo
from tests.host_marks import needs_proc


@pytest.fixture
def sockets(tmp_path: Path) -> Iterator[Path]:
    # Under /tmp: macOS's tmp_path is too long for a unix socket path.
    d = Path(tempfile.mkdtemp(prefix="ltvm-hd-", dir="/tmp"))
    try:
        with (
            patch("ltvm_pkg.vm_state.SOCKETS", d),
            patch("ltvm_pkg.vm_state.VM_DIR", tmp_path),
        ):
            yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _vm(**kw: Any) -> VMInfo:
    return VMInfo(name=kw.pop("name", "co1-single"), ip="10.0.0.5", **kw)


# -- settings -----------------------------------------------------------


class TestSettings:
    def test_host_dumps_by_default(self) -> None:
        vm = _vm(mem=2048)
        assert not host_dump.kdump_wanted(vm)
        args = host_dump.boot_args(vm)
        assert "crashkernel" not in args
        assert f"panic={host_dump.PANIC_WAIT}" in args
        assert "oops=panic" in args

    def test_kdump_reserves_by_memory(self) -> None:
        assert host_dump.boot_args(_vm(mem=1024, kdump=True)) == (
            "panic=1 crashkernel=256M"
        )
        assert host_dump.boot_args(_vm(mem=4096, kdump=True)) == (
            "panic=1 crashkernel=512M"
        )
        assert host_dump.qemu_args(_vm(kdump=True)) == []

    def test_site_default_and_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conf = tmp_path / "ltvm.conf"
        conf.write_text("[crash]\nkdump = yes\n")
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
        assert host_dump.kdump_wanted(_vm())
        assert not host_dump.kdump_wanted(_vm(kdump=False))
        conf.write_text("[crash]\nkdump = maybe\n")
        assert not host_dump.kdump_wanted(_vm())

    @needs_proc
    def test_booted_with_reads_qemu_cmdline(self, tmp_path: Path) -> None:
        """The running QEMU decides, not the setting changed since."""
        vm = _vm(pid=os.getpid(), kdump=False)
        # This process's command line has no watcher socket.
        assert not host_dump.booted_with(vm)
        # Every VM has a vmcoreinfo device; the watcher socket decides.
        sock = f"unix:{host_dump.watch_socket('co1-single')},server=on"
        p = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()", sock],
            stdin=subprocess.PIPE,
        )
        try:
            # Until the child has exec'd, /proc shows the parent's argv.
            cmdline = Path(f"/proc/{p.pid}/cmdline")
            deadline = time.monotonic() + 10
            while sock.encode() not in cmdline.read_bytes():
                assert time.monotonic() < deadline, "child never exec'd"
                time.sleep(0.01)
            assert host_dump.booted_with(_vm(pid=p.pid, kdump=True))
        finally:
            p.communicate(b"")

    def test_booted_with_falls_back_to_setting(self) -> None:
        # No such process: the setting stands in for it.
        assert host_dump.booted_with(_vm(pid=0))
        assert not host_dump.booted_with(_vm(pid=0, kdump=True))


# -- where dumps live ---------------------------------------------------


def _dump(root: Path, stamp: str, mtime: float) -> Path:
    d = root / stamp
    d.mkdir(parents=True)
    (d / host_dump.VMCORE).write_bytes(b"core")
    (d / host_dump.DMESG).write_text("Kernel panic - not syncing: x\n")
    os.utime(d / host_dump.VMCORE, (mtime, mtime))
    return d


class TestDumpDirs:
    def test_newest_complete_dump(self) -> None:
        root = host_dump.writable_root("co1-single")
        assert root == host_dump.crash_root() / "co1-single"
        old = _dump(root, "20261201-000000", 1000)
        new = _dump(root, "20261202-000000", 2000)
        (root / "20261203-000000").mkdir()  # still being written
        assert host_dump.dumps("co1-single") == [old, new]
        assert host_dump.latest("co1-single") == new
        assert host_dump.latest("co1-single", since=1500) == new
        assert host_dump.latest("co1-single", since=2500) is None
        assert host_dump.latest("other") is None

    def test_shared_dir_is_open_to_every_user(self) -> None:
        host_dump.writable_root("co1-single")
        assert host_dump.crash_root().stat().st_mode & 0o1777 == 0o1777

    def test_state_dir_when_shared_cannot_be_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            host_dump, "crash_root", lambda: tmp_path / "no" / "such"
        )
        root = host_dump.writable_root("co1-single")
        assert root == host_dump._state_root() / "co1-single"
        _dump(root, "20261201-000000", 1000)
        assert host_dump.latest("co1-single") is not None

    def test_copy_and_remove(self, tmp_path: Path) -> None:
        src = _dump(host_dump.writable_root("vm1"), "s", 1000)
        dest = tmp_path / "out" / "crash-vm1"
        host_dump.copy_dump(src, dest)
        assert (dest / host_dump.VMCORE).read_bytes() == b"core"
        assert (dest / host_dump.DMESG).exists()
        host_dump.remove_all("vm1")
        assert not src.exists()
        assert (dest / host_dump.VMCORE).read_bytes() == b"core"


# -- the kdump header ---------------------------------------------------


def _kdump_file(path: Path, sysname: bytes = b"") -> None:
    """A minimal kdump header as QEMU writes it, with VMCOREINFO."""
    block = 4096
    head = bytearray(block * 2)
    head[0:8] = b"KDUMP   "
    uts = host_dump._UTS_OFFSET
    head[uts : uts + len(sysname)] = sysname
    machine = uts + 4 * host_dump._UTS_LEN
    head[machine : machine + 7] = b"Unknown"
    struct.pack_into("<i", head, host_dump._BLOCK_SIZE_OFFSET, block)
    info = b"OSRELEASE=5.14.0-test\nPAGESIZE=4096\n"
    struct.pack_into(
        "<QQ",
        head,
        block + host_dump._SUB_VMCOREINFO_OFFSET,
        block + 512,
        len(info),
    )
    head[block + 512 : block + 512 + len(info)] = info
    path.write_bytes(bytes(head))


def _uts(path: Path, i: int) -> bytes:
    data = path.read_bytes()
    off = host_dump._UTS_OFFSET + i * host_dump._UTS_LEN
    return data[off : off + host_dump._UTS_LEN].rstrip(b"\0")


class TestKdumpHeader:
    def test_fills_in_utsname(self, tmp_path: Path) -> None:
        f = tmp_path / "vmcore"
        _kdump_file(f)
        host_dump.fix_kdump_header(f, "x86_64")
        assert _uts(f, 0) == b"Linux"
        assert _uts(f, 2) == b"5.14.0-test"
        assert _uts(f, 4) == b"x86_64"

    def test_leaves_a_complete_header(self, tmp_path: Path) -> None:
        f = tmp_path / "vmcore"
        _kdump_file(f, sysname=b"Linux")
        before = f.read_bytes()
        host_dump.fix_kdump_header(f, "x86_64")
        assert f.read_bytes() == before

    def test_leaves_other_files(self, tmp_path: Path) -> None:
        f = tmp_path / "vmcore"
        f.write_bytes(b"\x7fELF" + bytes(4096))
        host_dump.fix_kdump_header(f, "x86_64")
        assert f.read_bytes() == b"\x7fELF" + bytes(4096)


def test_dmesg_drops_terminal_escapes(tmp_path: Path) -> None:
    host_dump.write_dmesg(
        tmp_path, b"\x1bc\x1b[?7l\x1b[2JSeaBIOS\r\nKernel panic\r\n"
    )
    assert (tmp_path / host_dump.DMESG).read_bytes() == (
        b"SeaBIOS\nKernel panic\n"
    )


# -- the watcher, against a stand-in QEMU -------------------------------


class FakeQemu:
    """Just enough of QEMU's QMP for the watcher: it answers commands,
    sends events on request, and writes a dump to the fd it is given."""

    def __init__(self, path: Path, formats: list[str]) -> None:
        self.path = path
        self.formats = formats
        self.commands: list[str] = []
        self.fd: int | None = None
        self.dump_format = ""
        self.state = "paused"
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(path))
        self.server.listen(1)
        self.conn: socket.socket | None = None
        self.connected = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def event(self, name: str) -> None:
        assert self.conn is not None
        self.conn.sendall(json.dumps({"event": name}).encode() + b"\n")

    def close(self) -> None:
        if self.conn is not None:
            conn, self.conn = self.conn, None
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        self.server.close()

    def _reply(self, value: Any) -> None:
        assert self.conn is not None
        self.conn.sendall(json.dumps({"return": value}).encode() + b"\n")

    def _serve(self) -> None:
        self.conn, _ = self.server.accept()
        self.conn.sendall(b'{"QMP": {"version": {}}}\n')
        self.connected.set()
        buf = b""
        while True:
            try:
                data, fds, _flags, _addr = socket.recv_fds(self.conn, 65536, 4)
            except OSError:
                return
            if not data:
                return
            if fds:
                self.fd = fds[0]
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                self._command(json.loads(line))

    def _command(self, req: dict[str, Any]) -> None:
        cmd = req["execute"]
        self.commands.append(cmd)
        if cmd == "query-dump-guest-memory-capability":
            self._reply({"formats": self.formats})
        elif cmd == "dump-guest-memory":
            self.dump_format = req["arguments"]["format"]
            assert req["arguments"]["protocol"] == "fd:ltvm-dump"
            assert self.fd is not None
            _kdump_file(Path(f"/dev/fd/{self.fd}"))
            os.close(self.fd)
            self._reply({})
        elif cmd == "query-status":
            self._reply({"status": self.state})
        elif cmd == "query-dump":
            self._reply({"status": "completed"})
        else:
            self._reply({})


@pytest.fixture
def qemu(sockets: Path) -> Iterator[FakeQemu]:
    q = FakeQemu(
        host_dump.watch_socket("co1-single"), ["elf", "kdump-raw-zlib"]
    )
    yield q
    q.close()


def _watch(vm: VMInfo) -> tuple[threading.Thread, list[int]]:
    rc: list[int] = []
    vm.save()
    t = threading.Thread(target=lambda: rc.append(host_dump.watch(vm.name, 0)))
    t.start()
    return t, rc


def _wait_for(cond: Any, timeout: float = 10) -> None:
    import time

    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


class TestWatcher:
    def test_pvpanic_dumps_and_resets(
        self, qemu: FakeQemu, sockets: Path
    ) -> None:
        vm = _vm(kver="5.14.0-test")
        vm.log_path.write_bytes(b"booting\nKernel panic - not syncing: x\n")
        t, rc = _watch(vm)
        assert qemu.connected.wait(10)
        qemu.event("GUEST_PANICKED")
        _wait_for(lambda: "cont" in qemu.commands)
        qemu.close()
        t.join(10)
        assert rc == [0]
        assert qemu.commands.index("stop") < qemu.commands.index(
            "dump-guest-memory"
        )
        assert qemu.commands[-2:] == ["system_reset", "cont"]
        assert qemu.dump_format == "kdump-raw-zlib"
        d = host_dump.latest("co1-single")
        assert d is not None
        meta = json.loads((d / host_dump.META).read_text())
        assert meta["trigger"] == "pvpanic"
        assert meta["format"] == "kdump-raw-zlib"
        assert _uts(d / host_dump.VMCORE, 0) == b"Linux"
        assert b"Kernel panic" in (d / host_dump.DMESG).read_bytes()
        assert not (d / "vmcore.part").exists()

    def test_console_panic_without_pvpanic(
        self, qemu: FakeQemu, sockets: Path
    ) -> None:
        vm = _vm(arch="aarch64")
        vm.log_path.write_bytes(b"booting\n")
        t, _rc = _watch(vm)
        assert qemu.connected.wait(10)
        with open(vm.log_path, "ab") as f:
            f.write(
                b"Kernel panic - not syncing: LBUG\n"
                b"---[ end Kernel panic - not syncing: LBUG ]---\n"
            )
        _wait_for(lambda: "cont" in qemu.commands)
        qemu.close()
        t.join(10)
        d = host_dump.latest("co1-single")
        assert d is not None
        meta = json.loads((d / host_dump.META).read_text())
        assert meta["trigger"] == "console"
        # One panic, one dump: the text already seen does not fire again.
        assert qemu.commands.count("dump-guest-memory") == 1

    def test_power_off_is_not_dumped(
        self, qemu: FakeQemu, sockets: Path
    ) -> None:
        """ltvm-power's fence: the guest reboots on its own panic timeout,
        and a later crash in the next boot is dumped as usual."""
        vm = _vm()
        vm.log_path.write_bytes(b"booting\n")
        t, _rc = _watch(vm)
        assert qemu.connected.wait(10)
        with open(vm.log_path, "ab") as f:
            f.write(b"[ 9.0] ltvm-power: off\n")
        qemu.event("GUEST_PANICKED")
        import time

        time.sleep(1)
        assert "stop" not in qemu.commands
        with open(vm.log_path, "ab") as f:
            f.write(b"booting again\n")
        time.sleep(0.7)
        qemu.event("GUEST_PANICKED")
        _wait_for(lambda: "cont" in qemu.commands)
        qemu.close()
        t.join(10)
        assert qemu.commands.count("dump-guest-memory") == 1

    def test_a_reset_starts_the_console_over(
        self, qemu: FakeQemu, sockets: Path
    ) -> None:
        """A power cut leaves no panic: the next boot's crash must not
        come with the console of the one before."""
        vm = _vm()
        vm.log_path.write_bytes(b"first boot\n")
        rebooted = threading.Event()
        real = host_dump.Console.rebooted

        def saw(console: host_dump.Console) -> None:
            real(console)
            rebooted.set()

        with patch.object(host_dump.Console, "rebooted", saw):
            t, _rc = _watch(vm)
            assert qemu.connected.wait(10)
            qemu.event("RESET")
            assert rebooted.wait(10)
            with open(vm.log_path, "ab") as f:
                f.write(b"second boot\n")
            qemu.event("GUEST_PANICKED")
            _wait_for(lambda: "cont" in qemu.commands)
            qemu.close()
            t.join(10)
        d = host_dump.latest("co1-single")
        assert d is not None
        assert (d / host_dump.DMESG).read_bytes() == b"second boot\n"

    def test_a_node_powered_off_during_its_dump_stays_off(
        self, qemu: FakeQemu, sockets: Path
    ) -> None:
        vm = _vm()
        vm.log_path.write_bytes(b"")
        qemu.state = "prelaunch"
        t, rc = _watch(vm)
        assert qemu.connected.wait(10)
        qemu.event("GUEST_PANICKED")
        _wait_for(lambda: "query-status" in qemu.commands)
        qemu.close()
        t.join(10)
        assert rc == [0]
        assert "dump-guest-memory" in qemu.commands
        assert not {"system_reset", "cont"} & set(qemu.commands)

    def test_failed_dump_still_resets(
        self, qemu: FakeQemu, sockets: Path
    ) -> None:
        qemu.formats = []
        vm = _vm()
        vm.log_path.write_bytes(b"")
        with patch.object(
            host_dump, "write_dump", side_effect=RuntimeError("no room")
        ):
            t, _rc = _watch(vm)
            assert qemu.connected.wait(10)
            qemu.event("GUEST_PANICKED")
            _wait_for(lambda: "cont" in qemu.commands)
        qemu.close()
        t.join(10)
        assert host_dump.latest("co1-single") is None
        root = host_dump.writable_root("co1-single")
        assert [p for p in root.iterdir() if p.is_dir()] == []
        assert "system_reset" in qemu.commands

    def test_connects_again_when_the_first_connection_closes(
        self, sockets: Path
    ) -> None:
        path = host_dump.watch_socket("co1-single")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            server.listen(2)

            def serve() -> None:
                server.accept()[0].close()
                conn, _ = server.accept()
                with conn:
                    conn.sendall(b'{"QMP": {}}\n')
                    conn.recv(4096)
                    conn.sendall(b'{"return": {}}\n')

            t = threading.Thread(target=serve, daemon=True)
            t.start()
            qmp = host_dump._connect(path, wait=10)
            t.join(10)
        assert qmp is not None
        qmp.close()

    def test_a_late_greeting_is_not_a_connection(self, sockets: Path) -> None:
        path = host_dump.watch_socket("co1-single")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            server.listen(1)
            with pytest.raises(host_dump.QmpClosed, match="greeting"):
                host_dump.Qmp(path, timeout=0.1)

    def test_no_qemu_no_watch(self, sockets: Path) -> None:
        vm = _vm()
        vm.save()
        with patch.object(host_dump, "_connect", return_value=None):
            assert host_dump.watch(vm.name, 0) == 1


class TestQueueSavesHostDumps:
    """The suite queue keeps a crashed VM's dumps before destroying it."""

    def test_dumps_and_dmesg_tail(self, tmp_path: Path) -> None:
        from ltvm_pkg import suite_queue

        root = host_dump.writable_root("q1")
        _dump(root, "20261201-000000", 1000)
        newest = _dump(root, "20261202-000000", 2000)
        (newest / host_dump.DMESG).write_text(
            "".join(f"line {i}\n" for i in range(300))
        )
        dest = tmp_path / "result"
        with patch.object(
            suite_queue.suite_capture, "_ssh_to_file", return_value=(3, "")
        ):
            assert suite_queue.Ops({}, tmp_path).save_crash("q1", dest) is None
        saved = sorted(p.name for p in (dest / "crash").iterdir())
        assert saved == ["20261201-000000", "20261202-000000"]
        assert (dest / "crash" / newest.name / host_dump.VMCORE).exists()
        tail = (dest / "crash-dmesg.txt").read_text().splitlines()
        assert tail[0] == "line 100" and tail[-1] == "line 299"

    def test_guest_dmesg_without_host_dumps(self, tmp_path: Path) -> None:
        from ltvm_pkg import suite_queue

        dest = tmp_path / "result"

        def probe(node, command, path, timeout):
            path.write_text("guest dmesg\n")
            return 0, ""

        with (
            patch.object(suite_queue.suite_capture, "_ssh_to_file", probe),
            patch.object(
                suite_queue.suite_capture, "_copy_crash", return_value=None
            ),
        ):
            suite_queue.Ops({}, tmp_path).save_crash("q2", dest)
        assert (dest / "crash-dmesg.txt").read_text() == "guest dmesg\n"


@pytest.fixture(scope="module")
def parser() -> Any:
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader(
        "ltvm_cli_host_dump",
        str(Path(__file__).resolve().parent.parent / "ltvm"),
    )
    spec = importlib.util.spec_from_loader("ltvm_cli_host_dump", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod.build_parser()


class TestOption:
    def test_create(self, parser: Any) -> None:
        get = lambda *a: parser.parse_args(["create", "co1-x", *a])  # noqa: E731
        assert get().kdump is None
        assert get("--kdump").kdump is True
        assert get("--no-kdump").kdump is False

    def test_cluster_create(self, parser: Any) -> None:
        argv = ["cluster", "create", "co1", "mgs+mds:co1-mds:1"]
        assert parser.parse_args(argv).kdump is None
        assert parser.parse_args([*argv, "--kdump"]).kdump is True

    def test_cluster_nodes_get_it(self) -> None:
        from unittest.mock import MagicMock

        from ltvm_pkg import vm_cluster

        node = vm_cluster.parse_node_spec("oss:co9-oss:3")
        for kdump, flag in ((True, "--kdump"), (False, "--no-kdump")):
            with patch.object(vm_cluster, "_run_prefixed") as run:
                run.return_value = MagicMock(returncode=0, stdout="")
                vm_cluster._create_one_node(
                    node, vcpus=2, mem=None, kdump=kdump
                )
            assert flag in run.call_args.args[0]
        with patch.object(vm_cluster, "_run_prefixed") as run:
            run.return_value = MagicMock(returncode=0, stdout="")
            vm_cluster._create_one_node(node, vcpus=2, mem=None)
        assert not any("kdump" in a for a in run.call_args.args[0])

    def test_vm_set(self, parser: Any) -> None:
        assert parser.parse_args(["vm", "set", "x"]).kdump is None
        a = parser.parse_args(["vm", "set", "x", "--kdump", "on"])
        assert a.kdump == "on"
        with pytest.raises(SystemExit):
            parser.parse_args(["vm", "set", "x", "--kdump", "some"])

    def test_info_round_trip(self, sockets: Path) -> None:
        vm = _vm()
        for value in (True, False, None):
            vm.kdump = value
            vm.save()
            assert VMInfo.load(vm.name).kdump is value
        text = vm.info_path.read_text()
        vm.info_path.write_text(
            "".join(ln for ln in text.splitlines(True) if "KDUMP" not in ln)
        )
        assert VMInfo.load(vm.name).kdump is None


class TestGuestSetup:
    def test_no_kdump_started(self, tmp_path: Path) -> None:
        """A guest the host dumps gets its NMI and console settings and
        no kdump: one ssh, nothing copied or rebuilt."""
        from unittest.mock import MagicMock

        from ltvm_pkg import vm_commands

        (tmp_path / "vmlinuz").write_bytes(b"bz")
        vm = _vm(kernel=str(tmp_path / "vmlinuz"), kver="5.14.0-test")
        ok = MagicMock(returncode=0, stdout="", stderr="")
        with (
            patch.object(host_dump, "booted_with", return_value=True),
            patch.object(vm_commands, "run_ssh", return_value=ok) as ssh,
            patch.object(vm_commands, "run") as run,
        ):
            vm_commands._seed_kdump_boot(vm)
        (call,) = ssh.call_args_list
        assert "unknown_nmi_panic" in call.args[1]
        assert "kdump" not in call.args[1]
        run.assert_not_called()

    def test_crash_ready_needs_the_watcher(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ltvm_pkg import vm_commands

        vm = _vm()
        with (
            patch.object(host_dump, "booted_with", return_value=True),
            patch.object(host_dump, "watcher_pid", return_value=None),
            patch.object(vm_commands, "run_ssh") as ssh,
        ):
            vm_commands._wait_crash_kernel(vm)
        ssh.assert_not_called()
        assert "no crash dump watcher" in capsys.readouterr().err
