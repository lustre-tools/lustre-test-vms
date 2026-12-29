"""The host power service: how a guest cuts another node's power.

Lustre's test framework runs POWER_DOWN and POWER_UP inside a guest, and
no guest can reach another's QEMU.  This is the way there: a small HTTP
service on the host, asked by ltvm-power.sh.

    POST /v1/vms/NODE/kill    204: NODE is off
    POST /v1/vms/NODE/start   204: NODE is on, and boots if it was off
    GET  /v1/vms/NODE         200: {"name": NODE, "power": "on" | "off"}

(mob's paths, so what is written for one works on the other.)  An error
is {"error": why} with 401, 404 or 409.  NODE is a node of the caller's
own cluster, by its VM name or the hostname its guest has.

An ordinary cluster has one service, a process of the cluster's owner on
the bridge's address, where every guest has its gateway.  It needs no
root.  A `cluster deploy` starts it and writes its address and a token to
each node (CONF); a start of the nodes or of a suite starts it again, on
the same port, after it ended with the last of the nodes' QEMUs.  The
token keeps other clusters' guests out.

A suite queue's fork has no way to the bridge: its management network is
QEMU's own, with restrict=on.  There QEMU itself forwards FORK_ADDRESS to
a `power_api fork VM` that serves the one connection.  It needs no token:
only that VM's guest can be at the other end.
"""

from __future__ import annotations

import contextlib
import fcntl
import hmac
import http.client
import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import remote_host, vm_power, vm_state
from .priv import invoking_user
from .vm_state import ClusterInfo, ClusterNotFound, VMInfo, VMNotFound

# Where ltvm-power.sh reads the service's address and token.
CONF = "/etc/ltvm-power.conf"
# The host part of the address a fork's QEMU forwards, on its management
# network (qemu_run.launch_qemu); ltvm-power.sh knows it too.
FORK_HOST = 4
FORK_PORT = 8080

_MODULE = "ltvm_pkg.power_api"
_PATH = re.compile(r"^/v1/vms/([A-Za-z0-9._-]+)(?:/(kill|start))?$")
_ACTIONS = {"kill": "off", "start": "on"}
# How long the service outlives the last QEMU of its cluster, and how
# often it looks.
_LINGER = 60.0
_POLL = 5.0
_START_TIMEOUT = 15.0


class PowerApiError(RuntimeError):
    """The service could not be started or its address not be given out."""


# -- what a request may name ----------------------------------------------


def _cluster_nodes(cluster: str) -> list[VMInfo]:
    try:
        names = [n.name for n in ClusterInfo.load(cluster).get_nodes()]
    except (ClusterNotFound, RuntimeError):
        return []
    out = []
    for name in names:
        with contextlib.suppress(VMNotFound, ValueError):
            out.append(VMInfo.load(name))
    return out


def _peers(name: str) -> list[VMInfo]:
    """The VMs of the cluster that VM *name* is in, or itself."""
    for cluster in ClusterInfo.all_names():
        nodes = _cluster_nodes(cluster)
        if any(vm.name == name for vm in nodes):
            return nodes
    with contextlib.suppress(VMNotFound, ValueError):
        return [VMInfo.load(name)]
    return []


def _find(nodes: list[VMInfo], name: str) -> VMInfo | None:
    """A cluster fork's guests know each other by the names of the
    template's nodes."""
    for vm in nodes:
        if name in (vm.name, vm.fork_hostname):
            return vm
    return None


# -- the service ----------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    server_version = "ltvm-power"
    sys_version = ""
    # A guest that connects and says nothing must not hold a thread.
    timeout = 30

    token = ""

    def nodes(self) -> list[VMInfo]:
        raise NotImplementedError

    def _reply(self, code: int, body: dict[str, Any] | None = None) -> None:
        data = b"" if body is None else json.dumps(body).encode() + b"\n"
        self.send_response(code)
        if data:
            self.send_header("Content-Type", "application/json")
        if code != 204:
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        given = self.headers.get("Authorization", "")
        want = f"Bearer {self.token}"
        return not self.token or hmac.compare_digest(
            given.encode(), want.encode()
        )

    def _serve(self, method: str) -> None:
        if not self._authorized():
            self._reply(401, {"error": "wrong or missing token"})
            return
        m = _PATH.match(self.path)
        if m is None or (method == "GET") != (m[2] is None):
            self._reply(404, {"error": f"no {method} {self.path}"})
            return
        vm = _find(self.nodes(), m[1])
        if vm is None:
            self._reply(404, {"error": f"no node {m[1]} in this cluster"})
            return
        try:
            if m[2] is None:
                body = {"name": m[1], "power": vm_power.state(vm)}
                self._reply(200, body)
                return
            vm_power.switch(vm, _ACTIONS[m[2]])
        except vm_power.PowerError as e:
            self._reply(409, {"error": str(e)})
            return
        self._reply(204)

    def do_GET(self) -> None:
        self._serve("GET")

    def do_POST(self) -> None:
        self._serve("POST")

    def log_message(self, format: str, *args: Any) -> None:
        when = time.strftime("%Y-%m-%d %H:%M:%S")
        # The request line is the guest's text.
        said = "".join(c if c.isprintable() else "?" for c in format % args)
        print(
            f"{when} {self.client_address[0]} {said}",
            file=sys.stderr,
            flush=True,
        )


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def server_bind(self) -> None:
        # HTTPServer's own looks the address up in DNS for a name that
        # nothing here uses.
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name = vm_state.GATEWAY
        self.server_port = self.server_address[1]


def _bind(port: int, handler: type[_Handler]) -> _Server:
    """A server on *port* of the bridge address, or on another one when
    something took that port while the service was down."""
    with contextlib.suppress(OSError):
        return _Server((vm_state.GATEWAY, port), handler)
    return _Server((vm_state.GATEWAY, 0), handler)


def _wait_unused(cluster: str, token: str) -> None:
    """Return once no node of *cluster* has had a QEMU for _LINGER, or
    the record has another *token*: a new cluster took the name."""
    from .qemu_run import is_running

    record = _Record(cluster)
    seen = time.monotonic()
    while time.monotonic() - seen < _LINGER:
        time.sleep(_POLL)
        if record.read()[1] != token:
            return
        if any(
            vm.remote_host or is_running(vm) for vm in _cluster_nodes(cluster)
        ):
            seen = time.monotonic()


def serve(cluster: str) -> None:
    """Serve *cluster*'s guests until its last node has stopped."""
    record = _Record(cluster)
    port, token = record.read()

    class Handler(_Handler):
        def nodes(self) -> list[VMInfo]:
            return _cluster_nodes(cluster)

    Handler.token = token = token or secrets.token_hex(16)
    with _bind(port, Handler) as server:
        record.write(server.server_port, token)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        _wait_unused(cluster, token)
        server.shutdown()


def serve_fork(name: str) -> None:
    """Serve the one connection QEMU forwarded, on stdin, from VM *name*."""

    class Handler(_Handler):
        def nodes(self) -> list[VMInfo]:
            return _peers(name)

    with socket.socket(fileno=os.dup(0)) as conn:
        # stderr is that connection too, and the log would go to the guest.
        with open(os.devnull, "w") as null:
            os.dup2(null.fileno(), 2)
        Handler(conn, (name, 0), None)  # type: ignore[arg-type]


def fork_forward(name: str, network: str) -> str:
    """The guestfwd option of fork *name*'s user netdev on *network*, a
    /24 such as 10.77.0.0."""
    address = f"{network.rsplit('.', 1)[0]}.{FORK_HOST}"
    root = Path(__file__).resolve().parent.parent
    command = shlex.join(
        [
            "/usr/bin/env",
            f"PYTHONPATH={root}",
            sys.executable,
            "-m",
            _MODULE,
            "fork",
            name,
        ]
    )
    return (
        f"guestfwd=tcp:{address}:{FORK_PORT}-cmd:{command.replace(',', ',,')}"
    )


# -- starting it ----------------------------------------------------------


@dataclass(frozen=True)
class Endpoint:
    port: int
    token: str

    @property
    def url(self) -> str:
        return f"http://{vm_state.GATEWAY}:{self.port}"

    def conf(self) -> str:
        return f"url={self.url}\ntoken={self.token}\n"

    def answers(self) -> bool:
        """Whether the service that has this token is on this port."""
        conn = http.client.HTTPConnection(
            vm_state.GATEWAY, self.port, timeout=5
        )
        try:
            conn.request(
                "GET", "/v1/vms/-", headers={"Authorization": self._bearer}
            )
            # No node has that name; without the token it says 401.
            return conn.getresponse().status == 404
        except (OSError, http.client.HTTPException):
            return False
        finally:
            conn.close()

    @property
    def _bearer(self) -> str:
        return f"Bearer {self.token}"


class _Record:
    """A cluster's port and token, in the user's own state directory: the
    token is no other user's business, and nobody else can use the nodes'
    QMP sockets anyway."""

    def __init__(self, cluster: str) -> None:
        base = os.environ.get("XDG_STATE_HOME") or str(
            Path.home() / ".local" / "state"
        )
        self.dir = Path(base) / "ltvm" / "power"
        self.path = self.dir / f"{cluster}.json"
        self.log = self.dir / f"{cluster}.log"

    def read(self) -> tuple[int, str]:
        try:
            data = json.loads(self.path.read_text())
            return int(data["port"]), str(data["token"])
        except (OSError, KeyError, TypeError, ValueError):
            return 0, ""

    def write(self, port: int, token: str) -> None:
        part = self.path.with_suffix(".part")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"port": port, "token": token}, f)
        part.replace(self.path)

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def remove(self) -> None:
        for suffix in (".json", ".log", ".lock"):
            with contextlib.suppress(OSError):
                self.path.with_suffix(suffix).unlink()


def running(cluster: str) -> Endpoint | None:
    """*cluster*'s service, if it answers."""
    port, token = _Record(cluster).read()
    if not port:
        return None
    endpoint = Endpoint(port, token)
    return endpoint if endpoint.answers() else None


def _under_sudo() -> bool:
    return os.geteuid() == 0 and invoking_user() is not None


def _spawn(
    cluster: str, record: _Record, prefix: list[str]
) -> subprocess.Popen[bytes]:
    root = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (root, env.get("PYTHONPATH", "")) if p
    )
    with open(record.log, "ab") as log:
        return subprocess.Popen(
            [
                *prefix,
                sys.executable,
                "-m",
                _MODULE,
                "serve",
                cluster,
            ],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            env=env,
            cwd="/",
        )


def ensure(cluster: str) -> Endpoint:
    """*cluster*'s service, started unless it runs."""
    from .qemu_run import _guest_scope

    if _under_sudo():
        raise PowerApiError(
            f"the host power service of {cluster} runs as you, not as root: "
            f"run this without sudo"
        )
    record = _Record(cluster)
    with record.lock():
        if (endpoint := running(cluster)) is not None:
            return endpoint
        # As its guests' QEMUs: not to end with the session that made it.
        scope = _guest_scope(VMInfo(name=f"power-{cluster}", ip=""))
        for prefix in [scope, []] if scope else [[]]:
            proc = _spawn(cluster, record, prefix)
            deadline = time.monotonic() + _START_TIMEOUT
            while proc.poll() is None and time.monotonic() < deadline:
                if (endpoint := running(cluster)) is not None:
                    return endpoint
                time.sleep(0.1)
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    raise PowerApiError(
        f"the host power service of {cluster} did not start; see {record.log}"
    )


def _give(vm: VMInfo, endpoint: Endpoint) -> None:
    """Write CONF on *vm*, over stdin so that no argv holds the token."""
    from .vm_net import SSH_KEEPALIVE_OPTS, sshpass_ssh_argv

    try:
        r = subprocess.run(
            sshpass_ssh_argv(
                vm.ssh_host,
                f"umask 077 && cat > {CONF}",
                extra_opts=SSH_KEEPALIVE_OPTS,
            ),
            input=endpoint.conf(),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise PowerApiError(f"{vm.name}: no answer over ssh") from None
    if r.returncode != 0:
        raise PowerApiError(f"{vm.name}: {(r.stderr or r.stdout).strip()}")


def _served(cluster: str) -> list[VMInfo]:
    """The nodes that use the service: forks have QEMU's own way, and a
    node on another host has another bridge."""
    return [
        vm
        for vm in _cluster_nodes(cluster)
        if not vm.fork_ram and not remote_host.host_of(vm)
    ]


def configure(cluster: str) -> Endpoint | None:
    """Start *cluster*'s service and tell its nodes where it is."""
    nodes = _served(cluster)
    if not nodes:
        return None
    endpoint = ensure(cluster)
    with ThreadPoolExecutor(len(nodes)) as pool:
        list(pool.map(lambda vm: _give(vm, endpoint), nodes))
    return endpoint


def refresh(clusters: list[str]) -> None:
    """Start the services that `cluster deploy` set up for *clusters* and
    that have ended since; a note on stderr, never a failure, as the
    guests have ltvm-power.sh's own way to fall back on."""
    if _under_sudo():
        return  # A root start: the next `suite run` starts them.
    for cluster in clusters:
        port, _ = _Record(cluster).read()
        if not port or not _served(cluster):
            continue
        try:
            if ensure(cluster).port != port:
                configure(cluster)
        except (OSError, PowerApiError) as e:
            warn(str(e))


def warn(why: str) -> None:
    print(
        f"warning: {why}.  FAILURE_MODE=HARD will crash the nodes instead "
        f"of cutting their power",
        file=sys.stderr,
    )


def forget(cluster: str) -> None:
    """Drop a destroyed *cluster*'s port and token.  The service itself
    ends when it finds no node left."""
    _Record(cluster).remove()


if __name__ == "__main__":
    {"serve": serve, "fork": serve_fork}[sys.argv[1]](sys.argv[2])
