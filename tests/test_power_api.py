"""The host power service (power_api) and its client in the guest,
ltvm-power.sh, against each other."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import power_api, vm_power, vm_state
from ltvm_pkg.vm_cluster import GUEST_HELPERS, POWER_HELPER
from ltvm_pkg.vm_state import ClusterInfo, VMInfo

# The conftest stubs these, which start a process and use ssh.
configure, refresh = power_api.configure, power_api.refresh

REPO = Path(__file__).resolve().parent.parent
POWER = GUEST_HELPERS[POWER_HELPER]
TOKEN = "sentinel-token"


@pytest.fixture
def cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ClusterInfo:
    """Cluster co2 of two nodes, and a VM that is not in it."""
    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path)
    monkeypatch.setattr(vm_state, "GATEWAY", "127.0.0.1")
    nodes = []
    for i, name in enumerate(("co2-mds1", "co2-c1", "co9-other")):
        VMInfo(name=name, ip=f"192.168.100.{20 + i}").save()
        if name != "co9-other":
            nodes.append({"name": name, "roles": ["client"], "ip": ""})
    info = ClusterInfo(name="co2", nodes=nodes)
    info.save()
    return info


class Power:
    """The VMs' power, in place of their QEMUs."""

    def __init__(self) -> None:
        self.vms: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []
        self.error = ""

    def switch(self, vm: VMInfo, action: str) -> None:
        self.calls.append((vm.name, action))
        if self.error:
            raise vm_power.PowerError(self.error)
        self.vms[vm.name] = action

    def state(self, vm: VMInfo) -> str:
        return self.vms.get(vm.name, "on")


@pytest.fixture
def power(monkeypatch: pytest.MonkeyPatch) -> Power:
    p = Power()
    monkeypatch.setattr(vm_power, "switch", p.switch)
    monkeypatch.setattr(vm_power, "state", p.state)
    return p


@pytest.fixture
def service(cluster: ClusterInfo, power: Power) -> Iterator[power_api.Endpoint]:
    class Handler(power_api._Handler):
        token = TOKEN

        def nodes(self) -> list[VMInfo]:
            return power_api._cluster_nodes("co2")

    with power_api._bind(0, Handler) as server:
        t = threading.Thread(target=server.serve_forever, args=(0.01,))
        t.start()
        yield power_api.Endpoint(server.server_port, TOKEN)
        server.shutdown()
        t.join()


def _ask(
    service: power_api.Endpoint, method: str, path: str, token: str = TOKEN
) -> tuple[int, Any]:
    conn = http.client.HTTPConnection("127.0.0.1", service.port, timeout=10)
    try:
        conn.request(method, path, headers={"Authorization": f"Bearer {token}"})
        r = conn.getresponse()
        body = r.read()
        return r.status, json.loads(body) if body else None
    finally:
        conn.close()


class TestService:
    def test_kill_and_start(
        self, service: power_api.Endpoint, power: Power
    ) -> None:
        for action, state in (("kill", "off"), ("start", "on")):
            assert _ask(service, "POST", f"/v1/vms/co2-mds1/{action}") == (
                204,
                None,
            )
            assert _ask(service, "GET", "/v1/vms/co2-mds1") == (
                200,
                {"name": "co2-mds1", "power": state},
            )
        assert power.calls == [("co2-mds1", "off"), ("co2-mds1", "on")]

    @pytest.mark.parametrize("token", ["", "wrong", TOKEN + "x"])
    def test_needs_the_token(
        self, service: power_api.Endpoint, power: Power, token: str
    ) -> None:
        code, _ = _ask(service, "POST", "/v1/vms/co2-mds1/kill", token)
        assert code == 401
        assert power.calls == []

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/v1/vms/co9-other/kill"),
            ("POST", "/v1/vms/nosuch/kill"),
            ("POST", "/v1/vms/../kill"),
            ("GET", "/v1/vms/co2-mds1/kill"),
            ("POST", "/v1/vms/co2-mds1"),
            ("POST", "/v1/vms/co2-mds1/destroy"),
            ("GET", "/"),
        ],
    )
    def test_only_power_and_only_this_cluster(
        self,
        service: power_api.Endpoint,
        power: Power,
        method: str,
        path: str,
    ) -> None:
        assert _ask(service, method, path)[0] == 404
        assert power.calls == []

    def test_a_refusal_says_why(
        self, service: power_api.Endpoint, power: Power
    ) -> None:
        power.error = "co2-mds1 is being saved"
        assert _ask(service, "POST", "/v1/vms/co2-mds1/kill") == (
            409,
            {"error": "co2-mds1 is being saved"},
        )

    def test_a_fork_is_known_by_its_hostname(
        self, service: power_api.Endpoint, power: Power
    ) -> None:
        vm = VMInfo.load("co2-mds1")
        vm.fork_ram, vm.fork_network = "/f/ram", "/f/net"
        vm.fork_hostname = "tmpl-mds1"
        vm.save()
        assert _ask(service, "POST", "/v1/vms/tmpl-mds1/kill")[0] == 204
        assert power.calls == [("co2-mds1", "off")]

    def test_the_log_has_no_control_characters(
        self,
        service: power_api.Endpoint,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with socket.create_connection(("127.0.0.1", service.port), 10) as s:
            s.sendall(b"GET /\x1b[2J HTTP/1.0\r\n\r\n")
            while s.recv(4096):
                pass
        err = capsys.readouterr().err
        assert "GET /?[2J" in err
        assert "\x1b" not in err

    def test_answers_only_with_its_own_token(
        self, service: power_api.Endpoint
    ) -> None:
        assert service.answers()
        assert not power_api.Endpoint(service.port, "older").answers()

    def test_a_taken_port_gets_another(
        self, service: power_api.Endpoint
    ) -> None:
        with power_api._bind(service.port, power_api._Handler) as server:
            assert server.server_port not in (0, service.port)


class TestRecord:
    def test_is_the_users_alone(self) -> None:
        record = power_api._Record("co2")
        with record.lock():
            record.write(4000, TOKEN)
        assert record.read() == (4000, TOKEN)
        assert record.path.stat().st_mode & 0o777 == 0o600
        power_api.forget("co2")
        assert record.read() == (0, "")
        assert list(record.dir.iterdir()) == []

    @pytest.mark.parametrize("text", ["", "{", "[]", '{"port": "x"}'])
    def test_a_damaged_one_counts_as_none(self, text: str) -> None:
        record = power_api._Record("co2")
        record.dir.mkdir(parents=True)
        record.path.write_text(text)
        assert record.read() == (0, "")


class TestLifetime:
    """serve() ends by itself, and only then."""

    @pytest.fixture
    def looks(self, monkeypatch: pytest.MonkeyPatch) -> list[float]:
        clock = [0.0]

        def sleep(seconds: float) -> None:
            clock[0] += seconds
            assert clock[0] < 1000, "the service does not end"

        monkeypatch.setattr(power_api.time, "sleep", sleep)
        monkeypatch.setattr(power_api.time, "monotonic", lambda: clock[0])
        return clock

    def test_outlives_a_restart_of_the_nodes(
        self,
        cluster: ClusterInfo,
        looks: list[float],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        power_api._Record("co2").dir.mkdir(parents=True)
        power_api._Record("co2").write(1, TOKEN)
        # Up, down for 40 s, up again until 200.
        monkeypatch.setattr(
            "ltvm_pkg.qemu_run.is_running",
            lambda vm: looks[0] < 100 or 140 < looks[0] < 200,
        )
        power_api._wait_unused("co2", TOKEN)
        assert 200 + power_api._LINGER - power_api._POLL <= looks[0] < 300

    def test_ends_when_the_cluster_is_another(
        self,
        cluster: ClusterInfo,
        looks: list[float],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("ltvm_pkg.qemu_run.is_running", lambda vm: True)
        power_api._wait_unused("co2", TOKEN)
        assert looks[0] == power_api._POLL


class TestEnsure:
    def test_starts_one_process_and_finds_it_again(
        self,
        cluster: ClusterInfo,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The real process, on the loopback address."""
        real, spawned = subprocess.Popen, []

        def popen(argv: list[str], **kw: Any) -> subprocess.Popen[bytes]:
            boot = (
                "from ltvm_pkg import power_api, vm_state\n"
                "from pathlib import Path\n"
                f"vm_state.SOCKETS = Path({str(tmp_path)!r})\n"
                "vm_state.GATEWAY = '127.0.0.1'\n"
                f"power_api.serve({argv[-1]!r})\n"
            )
            assert argv[-4:] == ["-m", "ltvm_pkg.power_api", "serve", "co2"]
            spawned.append(real([sys.executable, "-c", boot], **kw))
            return spawned[-1]

        monkeypatch.setattr(power_api, "_under_sudo", lambda: False)
        monkeypatch.setattr("ltvm_pkg.qemu_scope._guest_scope", lambda vm: [])
        monkeypatch.setattr(power_api.subprocess, "Popen", popen)
        try:
            first = power_api.ensure("co2")
            assert first.answers()
            assert power_api.ensure("co2") == first
            assert len(spawned) == 1
            spawned[0].kill()
            spawned[0].wait()
            # The guests have the address: it keeps the port.
            assert power_api.ensure("co2") == first
            assert len(spawned) == 2
        finally:
            for p in spawned:
                p.kill()
                p.wait()

    def test_one_that_does_not_start_is_an_error(
        self, cluster: ClusterInfo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def spawn(*a: Any) -> subprocess.Popen[bytes]:
            return subprocess.Popen([sys.executable, "-c", "raise SystemExit"])

        monkeypatch.setattr(power_api, "_under_sudo", lambda: False)
        monkeypatch.setattr("ltvm_pkg.qemu_scope._guest_scope", lambda vm: [])
        monkeypatch.setattr(power_api, "_spawn", spawn)
        with pytest.raises(power_api.PowerApiError, match="did not start"):
            power_api.ensure("co2")

    def test_not_as_root_for_a_user(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(power_api, "_under_sudo", lambda: True)
        with pytest.raises(power_api.PowerApiError, match="without sudo"):
            power_api.ensure("co2")


class TestConfigure:
    @pytest.fixture
    def given(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
        out: list[tuple[str, int]] = []
        monkeypatch.setattr(power_api, "_under_sudo", lambda: False)
        monkeypatch.setattr(power_api, "configure", configure)
        monkeypatch.setattr(
            power_api, "ensure", lambda c: power_api.Endpoint(4001, TOKEN)
        )
        monkeypatch.setattr(
            power_api, "_give", lambda vm, e: out.append((vm.name, e.port))
        )
        return out

    def test_tells_every_node_on_this_bridge(
        self, cluster: ClusterInfo, given: list[tuple[str, int]]
    ) -> None:
        endpoint = configure("co2")
        assert endpoint is not None and endpoint.port == 4001
        assert sorted(given) == [("co2-c1", 4001), ("co2-mds1", 4001)]

    def test_forks_need_none(
        self, cluster: ClusterInfo, given: list[tuple[str, int]]
    ) -> None:
        for name in ("co2-c1", "co2-mds1"):
            vm = VMInfo.load(name)
            vm.fork_ram = "/f/ram"
            vm.save()
        assert configure("co2") is None
        assert given == []

    @pytest.mark.parametrize(("port", "told"), [(4001, 0), (4000, 2)])
    def test_refresh_tells_them_only_a_new_port(
        self,
        cluster: ClusterInfo,
        given: list[tuple[str, int]],
        port: int,
        told: int,
    ) -> None:
        record = power_api._Record("co2")
        record.dir.mkdir(parents=True)
        record.write(port, TOKEN)
        refresh(["co2"])
        assert len(given) == told

    def test_refresh_leaves_a_cluster_without_one(
        self, cluster: ClusterInfo, given: list[tuple[str, int]]
    ) -> None:
        refresh(["co2"])
        assert given == []

    def test_refresh_never_fails(
        self,
        cluster: ClusterInfo,
        given: list[tuple[str, int]],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def broken(cluster: str) -> power_api.Endpoint:
            raise power_api.PowerApiError("it did not start")

        record = power_api._Record("co2")
        record.dir.mkdir(parents=True)
        record.write(4000, TOKEN)
        monkeypatch.setattr(power_api, "ensure", broken)
        refresh(["co2"])
        assert "it did not start" in capsys.readouterr().err


class TestFork:
    def test_forward_quotes_for_qemu_and_the_shell(self) -> None:
        opt = power_api.fork_forward("q-cl1,x", "10.78.0.0")
        head, command = opt.split("-cmd:", 1)
        assert head == "guestfwd=tcp:10.78.0.4:8080"
        # QEMU splits the netdev's options at a single comma.
        assert command.endswith("-m ltvm_pkg.power_api fork q-cl1,,x")

    def test_serves_the_one_connection(
        self, cluster: ClusterInfo, tmp_path: Path
    ) -> None:
        """As QEMU runs it: the connection on stdin, stdout and stderr."""
        boot = (
            "from ltvm_pkg import power_api, vm_power, vm_state\n"
            "from pathlib import Path\n"
            f"vm_state.SOCKETS = Path({str(tmp_path)!r})\n"
            "vm_power.state = lambda vm: 'off'\n"
            "power_api.serve_fork('co2-c1')\n"
        )
        ours, theirs = socket.socketpair()
        with ours, theirs:
            p = subprocess.Popen(
                [sys.executable, "-c", boot],
                stdin=theirs,
                stdout=theirs,
                stderr=theirs,
                cwd=REPO,
            )
            theirs.close()
            ours.settimeout(30)
            ours.sendall(b"GET /v1/vms/co2-mds1 HTTP/1.1\r\n\r\n")
            data = b""
            while chunk := ours.recv(4096):
                data += chunk
            assert p.wait(30) == 0
        head, _, body = data.partition(b"\r\n\r\n")
        assert b" 200 " in head.splitlines()[0]
        # Nothing but the reply: no log line, no traceback.
        assert json.loads(body) == {"name": "co2-mds1", "power": "off"}


_IP = """\
#!/bin/sh
echo "2: eth0    inet {ip}/24 brd x scope global eth0"
"""
_SSH = """\
#!/bin/sh
printf '%s\\0' "$*" >> "$SSH_LOG"
exit "${SSH_RC:-0}"
"""


class Guest:
    """The node ltvm-power runs on: ssh and ip are stubs, curl is not."""

    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path / "guest"
        self.bin = self.dir / "bin"
        self.bin.mkdir(parents=True)
        self.conf = self.dir / "ltvm-power.conf"
        self.log = self.dir / "power"
        self.ssh_log = self.dir / "ssh.log"
        self.stub("ssh", _SSH)
        self.stub("ip", _IP.format(ip="192.168.100.21"))

    def stub(self, name: str, text: str) -> None:
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        script = POWER.read_text().replace(
            "/root/ltvm-suite/power", str(self.log)
        )
        return subprocess.run(
            ["bash", "-c", script, "ltvm-power", *args],
            env={
                **os.environ,
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "LTVM_POWER_CONF": str(self.conf),
                "SSH_LOG": str(self.ssh_log),
                **env,
            },
            capture_output=True,
            text=True,
            timeout=60,
        )

    def ssh(self) -> list[str]:
        if not self.ssh_log.exists():
            return []
        return self.ssh_log.read_text().split("\0")[:-1]

    def logged(self) -> list[list[str]]:
        return [ln.split()[1:] for ln in self.log.read_text().splitlines()]


@pytest.fixture
def guest(tmp_path: Path) -> Guest:
    return Guest(tmp_path)


@pytest.mark.skipif(not shutil.which("curl"), reason="needs curl")
class TestGuestAndService:
    @pytest.fixture(autouse=True)
    def _given(self, service: power_api.Endpoint, guest: Guest) -> None:
        guest.conf.write_text(service.conf())

    def test_off_and_on(self, guest: Guest, power: Power) -> None:
        r = guest.run("off", "co2-mds1")
        assert (r.returncode, r.stdout, r.stderr) == (0, "", "")
        assert power.vms == {"co2-mds1": "off"}
        # The node was not touched over ssh, only its connection closed.
        assert guest.ssh() == ["-O exit co2-mds1"]
        assert guest.logged() == [["co2-mds1", "host"]]
        r = guest.run("on", "co2-mds1")
        assert (r.returncode, r.stdout, r.stderr) == (0, "", "")
        assert power.vms == {"co2-mds1": "on"}

    def test_status(self, guest: Guest) -> None:
        r = guest.run("status", "co2-mds1")
        assert r.returncode == 0
        assert r.stdout == '{"name": "co2-mds1", "power": "on"}\n'
        r = guest.run("status", "co9-other")
        assert r.returncode == 1
        assert "HTTP 404" in r.stderr and "no node co9-other" in r.stderr

    def test_a_refusal_falls_back_to_a_crash(
        self, guest: Guest, power: Power
    ) -> None:
        power.error = "sentinel refusal"
        r = guest.run("off", "co2-mds1")
        assert r.returncode == 0
        assert "sentinel refusal" in r.stderr
        assert "crashing co2-mds1 instead" in r.stderr
        assert "sysrq-trigger" in guest.ssh()[0]
        assert guest.logged() == [["co2-mds1", "host"], ["co2-mds1", "crash"]]

    def test_a_service_that_has_ended_is_named_once(
        self, guest: Guest, power: Power
    ) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            dead = f"http://127.0.0.1:{s.getsockname()[1]}"
        guest.conf.write_text(f"url={dead}\ntoken=t\n")
        r = guest.run("off", "co2-mds1")
        assert r.returncode == 0
        why, instead = r.stderr.splitlines()
        assert why.startswith(f"ltvm-power: {dead}: curl: (7)")
        assert "crashing co2-mds1 instead" in instead
        assert power.vms == {}

    def test_no_proxy_is_asked(self, guest: Guest, power: Power) -> None:
        dead = "http://127.0.0.1:9"
        r = guest.run("off", "co2-mds1", http_proxy=dead, ALL_PROXY=dead)
        assert (r.returncode, r.stderr) == (0, "")
        assert power.vms == {"co2-mds1": "off"}


class TestGuestAlone:
    CURL = """\
#!/bin/sh
printf '%s\\n' "$@" > "$SSH_LOG.curl"
printf '\\n204'
"""

    @pytest.mark.parametrize(
        ("ip", "url"),
        [
            ("10.78.0.15", "http://10.78.0.4:8080/v1/vms/n1/kill"),
            ("10.77.0.15", "http://10.77.0.4:8080/v1/vms/n1/kill"),
            ("192.168.100.9", "http://sentinel:1/v1/vms/n1/kill"),
        ],
    )
    def test_a_fork_does_not_use_its_templates_conf(
        self, guest: Guest, ip: str, url: str
    ) -> None:
        guest.conf.write_text("url=http://sentinel:1\ntoken=t\n")
        guest.stub("ip", _IP.format(ip=ip))
        guest.stub("curl", self.CURL)
        assert guest.run("off", "n1").returncode == 0
        asked = Path(f"{guest.ssh_log}.curl").read_text().splitlines()
        assert asked[-1] == url

    def test_the_address_is_the_one_qemu_forwards(self) -> None:
        text = POWER.read_text()
        assert (
            f"url=http://$net.{power_api.FORK_HOST}:{power_api.FORK_PORT}"
            in (text)
        )
        assert power_api.CONF in text

    @pytest.mark.parametrize("rc", [0, 255])
    def test_without_a_service_off_crashes_the_node(
        self, guest: Guest, rc: int
    ) -> None:
        """After the crash is sent, the node's ssh master goes, so nothing
        queues behind a dead connection; the crash ssh's status is still
        what off returns."""
        r = guest.run("off", "n1", SSH_RC=str(rc))
        assert r.returncode == rc
        assert "there is no" in r.stderr
        crash, close = guest.ssh()
        assert "sysrq-trigger" in crash
        assert close == "-O exit n1"

    def test_without_a_service_on_waits_and_quiets_the_console(
        self, guest: Guest
    ) -> None:
        """A power cycle loses /run, so on puts journald's console level
        back as `ltvm start` does."""
        assert guest.run("on", "n1").returncode == 0
        calls = guest.ssh()
        assert calls[0].endswith("n1 true")
        assert "MaxLevelConsole=notice" in calls[1]
        assert "/run/systemd/journald.conf.d/" in calls[1]

    @pytest.mark.parametrize("args", [(), ("off",), ("reset", "n1")])
    def test_usage(self, guest: Guest, args: tuple[str, ...]) -> None:
        r = guest.run(*args)
        assert r.returncode == 2
        assert "usage:" in r.stderr
