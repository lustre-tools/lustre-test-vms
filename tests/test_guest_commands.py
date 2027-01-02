"""guest_commands.py: both halves, with this host as the guest."""

from __future__ import annotations

import ast
import contextlib
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from ltvm_pkg import guest_commands as gc
from ltvm_pkg import vm_net, vm_state
from ltvm_pkg.vm_state import VMInfo

KEY = "AAAAkey"
agent_connection = vm_net.agent_connection

# What serve() has of a guest: its gateway, its ssh key and what install()
# wrote.  It must not take the port that a real one would have.
GUEST = """
import json, os, sys
from ltvm_pkg import guest_commands as gc
given, port, home = sys.argv[1:]
with open(given, "w") as f:
    env = {"PATH": os.environ["PATH"], "HOME": home, "GIVEN": "yes"}
    json.dump({"env": env, "limits": {"RLIMIT_CORE": [0, 0]}}, f)
gc.GIVEN, gc.PORT = given, int(port)
gc._gateways = lambda: {"127.0.0.1"}
gc._host_key = lambda: "%s"
gc.serve()
"""


@pytest.fixture(scope="module")
def port(tmp_path_factory: pytest.TempPathFactory) -> Iterator[int]:
    tmp = tmp_path_factory.mktemp("guest")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free = int(s.getsockname()[1])
    os.chdir(Path(__file__).parents[1])
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as ready:
        # A short path: a socket's may have about a hundred characters.
        name = f"/tmp/ltvm-test-{os.getpid()}"
        ready.bind(name)
        ready.settimeout(20)
        guest = subprocess.Popen(
            [sys.executable, "-c", GUEST % KEY, tmp / "given", str(free), tmp],
            env={**os.environ, "NOTIFY_SOCKET": name},
        )
        try:
            assert ready.recv(64) == b"READY=1"
            yield free
        finally:
            guest.kill()
            guest.wait()
            os.unlink(name)


@pytest.fixture
def vm(port: int, monkeypatch: pytest.MonkeyPatch) -> str:
    """The ssh_host of a VM whose agent is the one on *port*."""
    monkeypatch.setattr(vm_net, "agent_connection", agent_connection)
    monkeypatch.setattr(gc, "PORT", port)
    return "127.0.0.1"


def test_it_runs_on_the_oldest_python_of_a_guest() -> None:
    ast.parse(Path(gc.__file__).read_text(), feature_version=(3, 6))


def test_a_command_is_run_as_ssh_runs_it(vm: str) -> None:
    r = vm_net.run_ssh(
        vm,
        "echo $GIVEN; cat; printf 'a\\r\\nb\\xff'; echo err >&2; ulimit -Sc; "
        'echo "${SSH_CONNECTION%% *}"; ps -o pgid= -p $$ | grep -cw $$; exit 3',
        stdin="in\n",
    )
    assert r.returncode == 3 and r.stderr == "err\n"
    assert r.stdout == "yes\nin\na\nb\ufffd0\n127.0.0.1\n1\n"


@pytest.mark.parametrize(
    "command, rc",
    [
        ("kill -9 $$", 137),
        ("trap '' PIPE; yes | head -1", 0),
        ("exit 255", 255),
    ],
)
def test_the_status_is_the_commands(vm: str, command: str, rc: int) -> None:
    assert vm_net.run_ssh(vm, command).returncode == rc


def test_much_in_both_directions_at_once(vm: str) -> None:
    """Neither side may wait for the other to take what it sends."""
    text = "0123456789abcdef" * (1 << 18)
    assert vm_net.run_ssh(vm, "cat", stdin=text).stdout == text


def test_input_that_nobody_reads(vm: str) -> None:
    text = "x" * (1 << 22)
    r = vm_net.run_ssh(vm, "exec <&-; sleep 0.1; echo ok", stdin=text)
    assert (r.returncode, r.stdout) == (0, "ok\n")


def test_output_ends_when_nobody_has_it_open(vm: str) -> None:
    """As with sshd, what a command leaves running may still write."""
    r = vm_net.run_ssh(vm, "(sleep 0.3; echo late) & echo now")
    assert r.stdout == "now\nlate\n"
    start = time.monotonic()
    vm_net.run_ssh(vm, "sleep 20 > /dev/null 2>&1 &")
    assert time.monotonic() - start < 10


def test_a_timeout_has_the_output_so_far(vm: str) -> None:
    with pytest.raises(vm_net.SshTimeout) as e:
        vm_net.run_ssh(vm, "echo part; sleep 20", timeout=0.5)
    assert e.value.output == b"part\n"


def test_a_command_too_long_to_start(vm: str) -> None:
    r = vm_net.run_ssh(vm, ": " + "x" * (1 << 22))
    assert r.returncode == 1 and "too long" in r.stderr


def test_one_that_cannot_start_does_not_hold_up_the_next(port: int) -> None:
    conn = gc.connect("127.0.0.1", port, KEY, 10)
    assert conn is not None
    with conn:
        conn.sendall(
            gc.frame(gc.RUN, b'{"command": ": %s"}' % (b"x" * (1 << 22)))
        )
        assert gc.recv_frame(conn)[0] == gc.STDERR
        # Which has not hung up yet.
        other = gc.connect("127.0.0.1", port, KEY, 10)
        assert other is not None
        out = bytearray()
        gc.run(other, "echo ok", stdout=out, stderr=out, timeout=10)
        assert out == b"ok\n"


def test_a_child_is_not_started_without_someone_to_wait_for_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def start(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(gc, "_new_session_keyring", lambda: None)
    monkeypatch.setattr(threading.Thread, "start", start)
    before = os.listdir("/proc/self/fd") if sys.platform == "linux" else []
    ours, theirs = socket.socketpair()
    with ours, theirs:
        ours.shutdown(socket.SHUT_WR)
        ran = tmp_path / "ran"
        gc._command(theirs, f"touch {ran}", {}, threading.Lock())
        assert gc.recv_frame(ours) == (gc.STDERR, b"can't start new thread\n")
        assert gc.recv_frame(ours) == (gc.EXIT, b"\0\0\0\1")
    assert not ran.exists()
    if before:
        assert len(os.listdir("/proc/self/fd")) == len(before)


@pytest.mark.parametrize(
    "files",
    [
        os.pipe,
        pytest.param(
            os.openpty,
            marks=pytest.mark.skipif(
                sys.platform != "linux", reason="it may wait there"
            ),
        ),
    ],
)
def test_a_timeout_though_nobody_reads_the_output(
    vm: str, files: Callable[[], tuple[int, int]]
) -> None:
    read, write = files()
    with os.fdopen(read), os.fdopen(write, "w") as stream:
        start = time.monotonic()
        with pytest.raises(vm_net.SshTimeout):
            vm_net.run_ssh(vm, "yes", stream=stream, timeout=0.5)
        assert time.monotonic() - start < 10


def test_a_streamed_command_writes_as_it_runs(
    vm: str, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    with (tmp_path / "out").open("w") as f:
        r = vm_net.run_ssh(vm, "echo out; echo err >&2; exit 2", stream=f)
    assert (r.returncode, r.stdout, r.stderr) == (2, None, None)
    assert (tmp_path / "out").read_text() == "out\n"
    assert capfd.readouterr().err == "err\n"


def test_many_at_once(vm: str) -> None:
    said: dict[int, str] = {}

    def one(i: int) -> None:
        said[i] = vm_net.run_ssh(vm, f"sleep 0.1; echo {i}").stdout

    threads = [threading.Thread(target=one, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert said == {i: f"{i}\n" for i in range(20)}


# -- in the place of ssh, for other programs ------------------------------


def test_a_program_that_wants_an_ssh_gets_one(vm: str) -> None:
    argv = vm_net.command_argv(vm, "cat; echo err >&2; exit 4")
    assert "ssh" not in argv
    r = subprocess.run(argv, input=b"\xff\n", capture_output=True)
    assert (r.returncode, r.stdout, r.stderr) == (4, b"\xff\n", b"err\n")


@pytest.mark.skipif(sys.platform != "linux", reason="/proc")
def test_input_that_others_read_too(
    vm: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """poll() tells each of them that there is some."""
    read, write = os.pipe()
    try:
        os.write(write, b"x")
        real = gc._read

        def late(fd: int) -> bytes:
            os.read(read, 1)
            monkeypatch.setattr(gc, "_read", real)
            return real(fd)

        monkeypatch.setattr(gc, "_read", late)
        conn = gc.connect("127.0.0.1", gc.PORT, "", 10)
        assert conn is not None
        out = bytearray()
        command = "sleep 0.2; echo done"
        rc = gc.run(
            conn, command, stdin=read, stdout=out, stderr=out, timeout=10
        )
        assert (rc, out) == (0, b"done\n")
        assert os.get_blocking(read)
    finally:
        os.close(read)
        os.close(write)


def test_one_started_without_its_standard_files(vm: str) -> None:
    command = shlex.join(vm_net.command_argv(vm, "cat; echo hello; exit 23"))
    for closed in ("0<&-", "0<&- 2>&-"):
        r = subprocess.run(
            ["bash", "-c", f"{command} {closed}"], capture_output=True
        )
        assert (r.returncode, r.stdout) == (23, b"hello\n")


def test_rsync_gets_one(vm: str) -> None:
    """It adds "-l USER HOST" and the command, in several words."""
    argv = [*vm_net.command_argv(vm, None), "-l", "root", vm, "echo", "a  b"]
    r = subprocess.run(argv, capture_output=True, text=True)
    assert r.stdout == "a b\n"


def test_without_an_agent_it_is_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    argv = vm_net.command_argv("10.0.0.5", "true", extra_opts=["-v"])
    assert argv == vm_net.sshpass_ssh_argv(
        "10.0.0.5", "true", extra_opts=["-v"]
    )
    # rsync puts "-l root HOST" after it, which "--" would end the options of.
    for_rsync = vm_net.command_argv("10.0.0.5", None, extra_opts=["-v"])
    assert for_rsync == argv[:-3] and for_rsync[-1] == "-v"


# -- an agent that does not do --------------------------------------------


@pytest.fixture
def peer() -> Iterator[Callable[[bytes], int]]:
    """Something that listens, says *first* to each, and hangs up."""
    listeners = []

    def listen(first: bytes) -> int:
        s = socket.create_server(("127.0.0.1", 0))
        listeners.append(s)

        def serve() -> None:
            while True:
                try:
                    conn, _ = s.accept()
                except OSError:
                    return
                with conn, contextlib.suppress(OSError):
                    conn.sendall(first)
                    conn.settimeout(5)
                    conn.recv(1 << 16)

        threading.Thread(target=serve, daemon=True).start()
        return int(s.getsockname()[1])

    yield listen
    for s in listeners:
        s.close()


@pytest.mark.parametrize(
    "first",
    [
        b"",
        b"SSH-2.0-OpenSSH_9.9\r\n",
        gc.frame(gc.HELLO, b"[]"),
        gc.frame(gc.HELLO, b'{"version": 0, "host_key": ""}'),
    ],
)
def test_anything_else_is_left_to_ssh(
    peer: Callable[[bytes], int], first: bytes
) -> None:
    assert gc.connect("127.0.0.1", peer(first), "", 0.5) is None


def test_a_guest_that_goes_away(
    peer: Callable[[bytes], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """As ssh has it, and the command is not run again."""
    hello = gc.frame(gc.HELLO, b'{"version": %d}' % gc.VERSION)
    out = gc.frame(gc.STDOUT, b"part")
    monkeypatch.setattr(vm_net, "agent_connection", agent_connection)
    monkeypatch.setattr(gc, "PORT", peer(hello + out))
    r = vm_net.run_ssh("127.0.0.1", "reboot")
    assert r.returncode == 255 and r.stdout == "part"
    assert not vm_net.ssh_never_connected(r.returncode, r.stderr)
    argv = vm_net.command_argv("127.0.0.1", "reboot")
    p = subprocess.run(argv, capture_output=True, text=True)
    assert p.returncode == 255 and "closed by remote host" in p.stderr


def test_an_agent_gone_by_then_was_never_connected_to() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))  # and does not listen
        port = str(s.getsockname()[1])
        r = subprocess.run(
            [sys.executable, gc.__file__, "127.0.0.1", port, "-", "vm", "true"],
            capture_output=True,
            text=True,
        )
    assert vm_net.ssh_never_connected(r.returncode, r.stderr)


def test_a_fork_is_told_from_another_by_its_host_key(
    port: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The port may be another fork's by now."""
    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path)
    monkeypatch.setattr(vm_net, "agent_connection", agent_connection)
    fork = VMInfo("f1", "10.77.0.15", fork_ram="/ram", fork_mb=512)
    fork.command_port = port
    fork.save()
    fork.fork_key_path.write_text(f"f1 ssh-ed25519 {KEY}\n")
    argv = vm_net.command_argv(fork.ssh_host, "echo ran")
    assert subprocess.run(argv, capture_output=True).stdout == b"ran\n"
    # Another has it between the two.
    argv = ["AAAAother" if word == KEY else word for word in argv]
    r = subprocess.run(argv, capture_output=True, text=True)
    assert r.stdout == "" and vm_net.ssh_never_connected(r.returncode, r.stderr)
    fork.fork_key_path.write_text("f1 ssh-ed25519 AAAAother\n")
    assert vm_net.agent_connection(fork.ssh_host) is None
    fork.fork_key_path.write_text(f"f1 ssh-ed25519 {KEY}\n")
    fork.command_port = 0  # one that an older ltvm started
    fork.save()
    assert vm_net.agent_connection(fork.ssh_host) is None


def test_a_vm_on_another_host_has_none_for_us(vm: str) -> None:
    assert vm_net.agent_connection(f"{vm}~cluster1.local") is None
    assert vm_net.agent_connection("ltvm-fork/gone") is None


# -- putting it there -----------------------------------------------------


def test_a_vm_without_one_gets_it_over_ssh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran = []

    def ssh(host: str, command: str, **how: object) -> object:
        ran.append((host, command, how))
        return subprocess.CompletedProcess(command, 1, "", "no python3")

    monkeypatch.setattr(vm_net, "run_ssh", ssh)
    vm_net.install_agent("10.0.0.5")  # which fails, and is no error
    ((host, command, how),) = ran
    assert host == "10.0.0.5" and how["login"]
    assert how["stdin"] == Path(gc.__file__).read_text()
    subprocess.run(["bash", "-n", "-c", command], check=True)


@pytest.mark.skipif(sys.platform != "linux", reason="/proc")
def test_it_is_started_at_boot_only_if_it_has_worked(tmp_path: Path) -> None:
    (tmp_path / "bin").mkdir()
    systemctl = tmp_path / "bin/systemctl"
    systemctl.write_text(
        f'#!/bin/bash\necho "$1" >> {tmp_path}/did\n'
        f"[[ $1 != restart || ! -e {tmp_path}/broken ]]\n"
    )
    systemctl.chmod(0o755)
    program = tmp_path / "gc.py"
    text = Path(gc.__file__).read_text()
    for name, path in (
        ("PROGRAM", program),
        ("GIVEN", tmp_path / "var/given"),
        ("UNITS", tmp_path / "units"),
    ):
        text = text.replace(f'\n{name} = "', f'\n{name} = "{path}"  # "', 1)

    def install() -> int:
        new = Path(f"{program}.new")
        new.write_text(text)
        r = subprocess.run(
            [sys.executable, new, "--install", str(os.getpid())],
            env={**os.environ, "PATH": f"{systemctl.parent}:/usr/bin:/bin"},
        )
        return r.returncode

    wanted = tmp_path / "units/multi-user.target.wants" / gc.UNIT
    assert install() == 0
    assert program.read_text() == text
    assert str(program) in wanted.read_text()
    assert (tmp_path / "did").read_text().split() == ["restart"]
    (tmp_path / "broken").touch()
    assert install() == 1
    assert not wanted.is_symlink()
    (tmp_path / "broken").unlink()
    assert install() == 0 and wanted.exists()


def test_a_vm_that_has_one_is_left_alone(
    vm: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vm_net, "run_ssh", None)
    vm_net.install_agent(vm)
