"""Commands in a VM on this host without an ssh login, which takes longer
than most commands that ltvm runs there.

Both halves are in this file.  A guest runs it as a service (serve()), and
ltvm imports it (connect() and run()) or puts it in the place of an ssh that
another program starts (main()).  So it uses only the standard library, and
serve() has to run on the oldest python3 of a guest: 3.6, on Rocky 8.

A connection is one command.  The agent says HELLO, and until ltvm has seen
that nothing was started, so it can still use ssh.  It sends one RUN, and
then both send frames: a byte that says what it is, the length in 4 bytes,
and that much data.

A command gets what sshd would give it: sshd's environment and limits, which
install() wrote down (GIVEN), a session of its own, pipes for its three
files, and a session keyring that links root's.  It runs on when ltvm goes
away, and it is over when it has ended and nothing has its output open.

Whoever can reach the port from the VM's host is root in the VM.  That was
so before: every VM has the same known root password.
"""

import contextlib
import json
import os
import pwd
import select
import signal
import socket
import stat
import struct
import sys
import time

TYPE_CHECKING = False
if TYPE_CHECKING:
    import threading
    from collections.abc import Callable

PORT = 10022
VERSION = 1
PROGRAM = "/usr/local/lib/ltvm/guest_commands.py"
UNIT = "ltvm-commands.service"
UNITS = "/etc/systemd/system"
GIVEN = "/var/lib/ltvm/commands.json"

HELLO, RUN, STDIN, STDOUT, STDERR, EXIT = b"H", b"R", b"I", b"O", b"E", b"X"
HEADER = struct.Struct("!cI")
CHUNK = 1 << 16
# Input that the command has not read yet, before ltvm has to wait.
PENDING = 1 << 20
# Seconds without a sign of life before a guest or a host is gone, as with
# vm_net.SSH_KEEPALIVE_OPTS.
DEAD = 30


def frame(kind: bytes, data: bytes = b"") -> bytes:
    return HEADER.pack(kind, len(data)) + data


def recv_exactly(conn: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        more = conn.recv(n - len(data))
        if not more:
            raise EOFError
        data += more
    return data


def recv_frame(conn: socket.socket) -> "tuple[bytes, bytes]":
    kind, n = HEADER.unpack(recv_exactly(conn, HEADER.size))
    return kind, recv_exactly(conn, n)


# ------------------------------------------------------------------
# The host
# ------------------------------------------------------------------


class Lost(Exception):
    """The connection ended before the command did."""


class TimedOut(Exception):
    pass


def connect(
    ip: str, port: int, host_key: str, timeout: float
) -> "socket.socket | None":
    """A connection to the agent there, or None if none answers that speaks
    as we do and is in the guest with this ssh *host_key*, or "" for any."""
    # Or the connection could have the number of a standard file that whoever
    # started us has closed.
    fd = 0
    while fd <= 2:
        fd = os.open(os.devnull, os.O_RDWR)
    os.close(fd)
    conn = socket.socket()
    try:
        conn.settimeout(timeout)
        conn.connect((ip, port))
        kind, data = recv_frame(conn)
        hello = json.loads(data.decode())
        if (
            kind == HELLO
            and hello["version"] == VERSION
            and (not host_key or hello["host_key"] == host_key)
        ):
            _notice_the_dead(conn)
            return conn
    except (OSError, EOFError, ValueError, KeyError, TypeError):
        pass
    conn.close()
    return None


def _notice_the_dead(conn: socket.socket) -> None:
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in (
        ("TCP_KEEPIDLE", DEAD // 3),
        ("TCP_KEEPALIVE", DEAD // 3),  # macOS's name for it
        ("TCP_KEEPINTVL", DEAD // 3),
        ("TCP_KEEPCNT", 3),
        ("TCP_USER_TIMEOUT", DEAD * 1000),
    ):
        option = getattr(socket, name, None)
        if option is not None:
            conn.setsockopt(socket.IPPROTO_TCP, option, value)


def run(
    conn: socket.socket,
    command: str,
    *,
    stdin: "bytes | int" = b"",
    stdout: "int | bytearray",
    stderr: "int | bytearray",
    timeout: "float | None" = None,
) -> int:
    """Run *command* over *conn*, which it closes, and return its status.
    An input or output is a file descriptor, or the bytes themselves."""
    ours = []  # type: list[int]
    try:
        if isinstance(stdin, int):
            stdin = _reopen(stdin, os.O_RDONLY, ours)
        if isinstance(stdout, int):
            stdout = _reopen(stdout, os.O_WRONLY, ours)
        if isinstance(stderr, int):
            stderr = _reopen(stderr, os.O_WRONLY, ours)
        return _run(conn, command, stdin, stdout, stderr, timeout)
    finally:
        conn.close()
        for fd in ours:
            os.close(fd)


def _reopen(fd: int, how: int, ours: "list[int]") -> int:
    """*fd*, or the same pipe or terminal, noted in *ours*, without waits.
    What poll() says of it may be over by then, as others can have it open,
    and they must not find it set to be without waits themselves."""
    try:
        mode = os.fstat(fd).st_mode
        if stat.S_ISFIFO(mode) or stat.S_ISCHR(mode):
            path = f"/proc/self/fd/{fd}"  # a Mac has none
            ours.append(os.open(path, how | os.O_NONBLOCK | os.O_NOCTTY))
            return ours[-1]
    except OSError:
        pass
    return fd


def _run(
    conn: socket.socket,
    command: str,
    stdin: "bytes | int",
    stdout: "int | bytearray",
    stderr: "int | bytearray",
    timeout: "float | None",
) -> int:
    deadline = None if timeout is None else time.monotonic() + timeout
    to = {STDOUT: stdout, STDERR: stderr}
    sending = frame(RUN, json.dumps({"command": command}).encode())
    source = stdin if isinstance(stdin, int) else None
    given = memoryview(stdin if isinstance(stdin, bytes) else b"")
    ended = False
    got = b""
    # Never wait to send: the agent may be waiting for us to receive.
    conn.setblocking(False)
    while True:
        if source is None and not ended and len(sending) < CHUNK:
            sending += frame(STDIN, bytes(given[:CHUNK]))
            ended = not given
            given = given[CHUNK:]
        poll = select.poll()
        poll.register(conn, select.POLLIN | (select.POLLOUT if sending else 0))
        if source is not None and not ended and not sending:
            poll.register(source, select.POLLIN)
        ready = dict(poll.poll(_left(deadline)))
        if source in ready:
            # Another may have taken what there was.
            with contextlib.suppress(BlockingIOError):
                sending = frame(STDIN, _read(source))
                ended = len(sending) == HEADER.size
        events = ready.get(conn.fileno(), 0)
        if sending and events & select.POLLOUT:
            # If this fails, so does the receiving.
            with contextlib.suppress(OSError):
                sending = sending[conn.send(sending) :]
        if not events & ~select.POLLOUT:
            continue
        got += _receive(conn)
        while len(got) >= HEADER.size:
            kind, n = HEADER.unpack_from(got)
            if len(got) < HEADER.size + n:
                break
            data = got[HEADER.size : HEADER.size + n]
            got = got[HEADER.size + n :]
            if kind == EXIT:
                (status,) = struct.unpack("!i", data)
                return int(status)
            out = to[kind]
            if isinstance(out, bytearray):
                out += data
            else:
                _write(out, data, deadline)


def _left(deadline: "float | None") -> "float | None":
    """What to give poll() for the time until then."""
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimedOut
    return min(left, 1e6) * 1000  # it takes that in a C int


def _write(fd: int, data: bytes, deadline: "float | None") -> None:
    view = memoryview(data)
    poll = select.poll()
    poll.register(fd, select.POLLOUT)
    while view:
        if poll.poll(_left(deadline)):
            # A pipe that _reopen() left as it was takes so much at once.
            most = select.PIPE_BUF if os.get_blocking(fd) else len(view)
            with contextlib.suppress(BlockingIOError):
                view = view[os.write(fd, view[:most]) :]


def _receive(conn: socket.socket) -> bytes:
    try:
        data = conn.recv(4 * CHUNK)
    except OSError as e:
        raise Lost(str(e)) from None
    if not data:
        raise Lost("")
    return data


def _read(fd: int) -> bytes:
    """What there is, or nothing at the end or if it is not open."""
    try:
        return os.read(fd, CHUNK)
    except BlockingIOError:
        raise
    except OSError:
        return b""


def main(argv: "list[str]") -> int:
    """What ssh does with "HOST COMMAND", or with "-l USER HOST COMMAND..."
    as rsync has it, for the agent at the address that comes first, in the
    guest with that ssh host key, or "-" for any."""
    ip, port, key, *words = argv
    while words and words[0].startswith("-"):
        words = words[2 if words[0] == "-l" else 1 :]
    host, *command = words
    conn = connect(ip, int(port), key if key != "-" else "", DEAD)
    if conn is None:
        # ssh's words, by which ltvm knows that nothing was started.
        sys.stderr.write(f"ssh: connect to host {host}: no answer\n")
        return 255
    try:
        return run(conn, " ".join(command), stdin=0, stdout=1, stderr=2)
    except Lost as e:
        sys.stderr.write(f"Connection to {host} closed by remote host. {e}\n")
        return 255


# ------------------------------------------------------------------
# The guest
# ------------------------------------------------------------------


def serve() -> None:
    import resource
    import threading

    with open(GIVEN) as f:
        given = json.load(f)
    for name, limits in given["limits"].items():
        with contextlib.suppress(OSError, ValueError):
            resource.setrlimit(getattr(resource, name), tuple(limits))
    os.umask(0o022)
    os.chdir(pwd.getpwuid(os.getuid()).pw_dir)
    starting = threading.Lock()
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("0.0.0.0", PORT))
    listener.listen(128)
    # So that whoever starts the service can use it then.
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
        notify.sendto(b"READY=1", os.environ["NOTIFY_SOCKET"])
    while True:
        try:
            conn, peer = listener.accept()
        except OSError:  # no more files
            time.sleep(0.1)
            continue
        try:
            threading.Thread(
                target=_answer, args=(conn, peer, given["env"], starting)
            ).start()
        except RuntimeError:  # no more threads
            conn.close()


def _gateways() -> "set[str]":
    """The addresses of this VM's host: the gateway it booted with, and that
    of the default route, which a fork changes."""
    found = set()
    with open("/proc/cmdline") as f:
        for word in f.read().split():
            if word.startswith("fc_gw="):
                found.add(word[6:])
    with open("/proc/net/route") as f:
        for line in f.readlines()[1:]:
            field = line.split()
            if field[1] == "00000000":
                address = struct.pack("=I", int(field[2], 16))
                found.add(socket.inet_ntoa(address))
    return found


def _host_key() -> str:
    """What tells this guest from the others that forks of a VM are."""
    with contextlib.suppress(OSError, ValueError, IndexError):
        with open("/etc/ssh/ssh_host_ed25519_key.pub") as f:
            return f.read().split()[1]
    return ""


def _answer(
    conn: socket.socket,
    peer: "tuple[str, int]",
    env: "dict[str, str]",
    starting: "threading.Lock",
) -> None:
    with contextlib.suppress(OSError, EOFError), contextlib.closing(conn):
        if peer[0] not in _gateways():
            return
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # A host that a snapshot left behind.
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        hello = {"version": VERSION, "host_key": _host_key()}
        conn.sendall(frame(HELLO, json.dumps(hello).encode()))
        kind, data = recv_frame(conn)
        if kind != RUN:
            return
        ours = conn.getsockname()
        env = {
            **env,
            # By these, bash reads .bashrc as it does for a command of sshd's.
            "SSH_CLIENT": f"{peer[0]} {peer[1]} {ours[1]}",
            "SSH_CONNECTION": f"{peer[0]} {peer[1]} {ours[0]} {ours[1]}",
        }
        _command(conn, json.loads(data.decode())["command"], env, starting)


class _Files:
    """The descriptors of one command.  Each is closed once: another thread
    may have its number by the second time."""

    def __init__(self) -> None:
        self.open = set()  # type: set[int]

    def pipe(self) -> "tuple[int, int]":
        ends = os.pipe()
        self.open.update(ends)
        return ends

    def close(self, *fds: int) -> None:
        for fd in fds:
            if fd in self.open:
                self.open.remove(fd)
                os.close(fd)


def _command(
    conn: socket.socket,
    command: str,
    env: "dict[str, str]",
    starting: "threading.Lock",
) -> None:
    import queue
    import threading

    _new_session_keyring()
    files = _Files()
    try:
        (their_in, to), (out, their_out), (err, their_err), (gone, going) = (
            files.pipe() for _ in range(4)
        )
        theirs = (their_in, their_out, their_err)
        status = []
        started = queue.Queue()  # type: queue.Queue[Callable[[], int]]

        def reap() -> None:
            status.append(started.get()())
            os.close(going)

        reaper = threading.Thread(target=reap)
        problem = ""
        # The agent is out of the OOM killer's reach, as sshd is.  What it
        # starts must not be, and takes after it.
        with starting:
            _oom_score_adj(0)
            try:
                # First, as it may fail, and nobody else waits for the child.
                reaper.start()
                files.open.remove(going)
                started.put(_start(command, env, theirs))
            except (OSError, RuntimeError) as e:  # as "Argument list too long"
                problem = getattr(e, "strerror", None) or str(e)
                started.put(lambda: 1)
            finally:
                _oom_score_adj(-1000)
        files.close(*theirs)
        if problem:
            conn.sendall(frame(STDERR, f"{problem}\n".encode()))
            _exited(conn, 1)
            return
        _pass_on(conn, files, to, {out: STDOUT, err: STDERR}, gone)
        reaper.join()
        _exited(conn, status[0])
    finally:
        files.close(*list(files.open))


def _exited(conn: socket.socket, status: int) -> None:
    """Say so, and let ltvm hang up: closing a connection that has input
    left to read resets it, and the status could be lost."""
    conn.sendall(frame(EXIT, struct.pack("!i", status)))
    conn.settimeout(DEAD)
    while conn.recv(CHUNK):
        pass


def _start(
    command: str, env: "dict[str, str]", files: "tuple[int, int, int]"
) -> "Callable[[], int]":
    """Start *command*, and return what waits for its end."""
    shell = pwd.getpwuid(os.getuid()).pw_shell
    argv = [os.path.basename(shell), "-c", command]
    try:
        # Not subprocess: a fork() of this process takes longer than bash.
        pid = os.posix_spawn(
            shell,
            argv,
            env,
            file_actions=[
                (os.POSIX_SPAWN_DUP2, fd, i) for i, fd in enumerate(files)
            ],
            setsid=True,
            # Python ignores these, and so would the command.
            setsigdef=[signal.SIGPIPE, signal.SIGXFSZ],
        )
    except (AttributeError, NotImplementedError):  # before 3.8, or setsid
        import subprocess

        child = subprocess.Popen(
            argv,
            executable=shell,
            stdin=files[0],
            stdout=files[1],
            stderr=files[2],
            env=env,
            start_new_session=True,
        )
        return lambda: _status(child.wait())

    def wait() -> int:
        _, status = os.waitpid(pid, 0)
        if os.WIFSIGNALED(status):
            return _status(-os.WTERMSIG(status))
        return os.WEXITSTATUS(status)

    return wait


def _status(returncode: int) -> int:
    return returncode if returncode >= 0 else 128 - returncode


def _pass_on(
    conn: socket.socket,
    files: _Files,
    to: int,
    outputs: "dict[int, bytes]",
    gone: int,
) -> None:
    """Pass input and output on until the command has ended and nothing has
    its output open: what it left running may."""
    os.set_blocking(to, False)
    pending = b""
    last = exited = False
    while outputs or not exited:
        poll = select.poll()
        for fd in outputs:
            poll.register(fd, select.POLLIN)
        if not exited:
            poll.register(gone, select.POLLIN)
        # After the last of the input, what comes is the host's end.
        if len(pending) < PENDING:
            poll.register(conn, select.POLLIN)
        if pending:
            poll.register(to, select.POLLOUT)
        for fd, _ in poll.poll():
            if fd in outputs:
                data = os.read(fd, CHUNK)
                if data:
                    conn.sendall(frame(outputs[fd], data))
                else:
                    del outputs[fd]
            elif fd == gone:
                exited = True
            elif fd == to:
                try:
                    pending = pending[os.write(to, pending) :]
                except BlockingIOError:
                    pass
                except BrokenPipeError:
                    pending = b""
                    files.close(to)
            else:
                kind, data = recv_frame(conn)
                if kind == STDIN and to in files.open:
                    pending += data
                last = last or not data
        if last and not pending:
            files.close(to)


def _oom_score_adj(value: int) -> None:
    with contextlib.suppress(OSError):
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write(str(value))


def _new_session_keyring() -> None:
    """What pam_keyinit does for a login.  The keyring is the calling
    thread's, and what that starts inherits it."""
    import ctypes

    number = {"x86_64": 250, "aarch64": 219}.get(os.uname().machine)
    if number is None:
        return
    join, link, user, session = 1, 8, -4, -3
    libc = ctypes.CDLL(None)
    libc.syscall(number, join, None)
    libc.syscall(number, link, user, session)


_UNIT = """\
[Unit]
Description=Commands from ltvm on the host

[Service]
Type=notify
ExecStart=/usr/bin/python3 -I -S %s --serve
# A command outlives this, as it does sshd.
KillMode=process
Restart=always
OOMScoreAdjust=-1000
# Or one command that runs out of memory ends this.
OOMPolicy=continue
TasksMax=infinity

[Install]
WantedBy=multi-user.target
"""


def install(shell: int) -> None:
    """Have this file serve, now and after each boot, with the environment
    that sshd gave the process *shell* and with its limits.  The file is
    PROGRAM with a suffix: one that serves already goes on until this one is
    whole."""
    import resource
    import subprocess

    with open(f"/proc/{shell}/environ") as f:
        env = dict(v.split("=", 1) for v in f.read().split("\0") if "=" in v)
    # Of that login only.
    session = ("SSH_", "XDG_", "DBUS_")
    given = {
        "env": {k: v for k, v in env.items() if not k.startswith(session)},
        "limits": {
            name: resource.getrlimit(getattr(resource, name))
            for name in dir(resource)
            if name.startswith("RLIMIT_")
        },
    }
    unit = f"{UNITS}/{UNIT}"
    wanted = f"{UNITS}/multi-user.target.wants/{UNIT}"
    for path in (GIVEN, wanted):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    # Not at boot before it has worked.
    with contextlib.suppress(FileNotFoundError):
        os.unlink(wanted)
    changed = os.path.exists(unit)
    _write_whole(GIVEN, json.dumps(given))
    _write_whole(unit, _UNIT % PROGRAM)
    os.replace(__file__, PROGRAM)
    if changed:
        subprocess.check_call(["systemctl", "daemon-reload"])
    if subprocess.call(["systemctl", "restart", UNIT]):
        subprocess.call(["systemctl", "stop", UNIT])
        sys.exit(1)
    os.symlink(unit, wanted)


def _write_whole(path: str, text: str) -> None:
    with open(path + ".new", "w") as f:
        f.write(text)
    os.replace(f.name, path)


if __name__ == "__main__":
    if sys.argv[1] == "--serve":
        serve()
    elif sys.argv[1] == "--install":
        install(int(sys.argv[2]))
    else:
        sys.exit(main(sys.argv[1:]))
