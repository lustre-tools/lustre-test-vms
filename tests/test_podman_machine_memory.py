"""The macOS podman machine's memory: what install gives it, what doctor
says of a small one, and a kernel build that would not fit."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from ltvm_pkg import (
    build_budget,
    host_checks,
    host_setup,
    kernel_build,
    vm_commands,
)
from ltvm_pkg.cli import build as cli_build
from tests.ltvm_script import load_ltvm
from tests.settled import settled

# conftest stubs it for every test.
real_small_machine = host_setup.small_podman_machine

NEED = build_budget.KERNEL_BUILD_MB


class Mac:
    """A Mac with podman machines: name -> MiB, and what was run."""

    def __init__(self) -> None:
        self.memory = 65536
        self.machines: dict[str, int] = {}
        self.running: set[str] = set()
        self.containers: list[dict[str, Any]] = []
        self.ran: list[list[str]] = []
        self.warned = ""

    def warning(self, text: str, *args: Any) -> None:
        self.warned += text % args

    def run(self, cmd: list[str], **_kw: Any) -> Any:
        self.ran.append(list(cmd))
        out = ""
        if cmd[1:3] == ["machine", "list"]:
            out = json.dumps(
                [
                    {"Name": n, "Running": n in self.running}
                    for n in self.machines
                ]
            )
        elif cmd[1:3] == ["machine", "inspect"]:
            out = f"{self.machines[cmd[3]]}\n"
        elif cmd[1:3] == ["machine", "init"]:
            self.machines["podman-machine-default"] = int(cmd[-1])
        elif cmd[1:3] == ["machine", "set"]:
            assert cmd[3] not in self.running
            self.machines[cmd[3]] = int(cmd[cmd.index("--memory") + 1])
        elif cmd[1:3] == ["machine", "stop"]:
            self.running.discard(cmd[3])
        elif cmd[1:3] == ["machine", "start"]:
            self.running.add(cmd[3])
        elif cmd[1] == "ps":
            out = json.dumps(self.containers)
        else:
            raise AssertionError(f"unexpected {cmd}")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def did(self, verb: str) -> bool:
        return any(c[1:3] == ["machine", verb] for c in self.ran)


@pytest.fixture
def mac(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Mac]:
    m = Mac()
    monkeypatch.setattr(host_setup, "is_macos", lambda: True)
    monkeypatch.setattr(host_setup, "small_podman_machine", real_small_machine)
    monkeypatch.setattr(host_setup, "_mac_memory_mib", lambda: m.memory)
    monkeypatch.setattr(
        host_setup, "_pin_podman_provider_applehv", lambda: None
    )
    monkeypatch.setattr(host_setup.log, "warning", m.warning)
    monkeypatch.setattr(host_setup, "_run", m.run)
    monkeypatch.setattr(host_setup.subprocess, "run", m.run)
    monkeypatch.setattr(host_setup.shutil, "which", lambda n: f"/bin/{n}")
    monkeypatch.setattr(build_budget, "_warned", set())
    conf = tmp_path / "ltvm.conf"
    monkeypatch.setattr(build_budget.site_config, "path", lambda: conf)
    yield m


def test_the_need_is_a_kernel_builds_own_limit() -> None:
    grant = build_budget.plan(
        build_budget.settings("kernel"),
        base_mb=build_budget.BASE_MB,
        link_mb=build_budget.LINK_MB["kernel"],
        avail_mb=None,
        others=[],
        want=4,  # kernel_build._kernel_build_jobs on macOS
    )
    assert grant is not None and grant.mem_mb == NEED == 8192


@pytest.mark.parametrize(
    "memory, given",
    [(65536, NEED), (16384, NEED), (12288, 6144), (8192, 4096), (0, NEED)],
)
def test_a_new_machine_is_sized_for_a_kernel_build(
    mac: Mac, memory: int, given: int
) -> None:
    mac.memory = memory
    host_setup.install_podman_macos()
    assert mac.machines == {"podman-machine-default": given}


@pytest.mark.parametrize("running", [True, False])
def test_install_enlarges_a_small_machine_in_place(
    mac: Mac, running: bool
) -> None:
    mac.machines = {"pm": 4096}
    mac.running = {"pm"} if running else set()
    host_setup.install_podman_macos()
    assert mac.machines == {"pm": NEED}
    assert mac.running == {"pm"}
    assert mac.did("stop") is running
    assert not mac.did("rm") and not mac.did("init")


def test_install_leaves_a_large_machine_alone(mac: Mac) -> None:
    mac.machines = {"pm": 16384}
    mac.running = {"pm"}
    host_setup.install_podman_macos()
    assert mac.machines == {"pm": 16384}
    assert not mac.did("set") and not mac.did("stop")


@pytest.mark.parametrize("user", ["container", "ltvm"])
def test_install_does_not_stop_a_machine_in_use(mac: Mac, user: str) -> None:
    mac.machines = {"pm": 4096}
    mac.running = {"pm"}
    if user == "container":
        mac.containers = [{"Image": "docker.io/library/postgres"}]
        host_setup.install_podman_macos()
    else:
        import fcntl
        import os

        fd = os.open(host_setup._podman_lock_path(), os.O_CREAT | os.O_RDWR)
        try:
            # Another ltvm's hold.
            fcntl.flock(fd, fcntl.LOCK_SH)
            host_setup.install_podman_macos()
        finally:
            os.close(fd)
    assert mac.machines == {"pm": 4096}
    assert not mac.did("stop")
    assert f"podman machine set --memory {NEED} pm" in mac.warned


def test_install_does_not_shrink_or_stop_on_a_small_mac(mac: Mac) -> None:
    mac.memory = 8192
    mac.machines = {"pm": 5000}
    mac.running = {"pm"}
    host_setup.install_podman_macos()
    assert mac.machines == {"pm": 5000}
    assert not mac.did("stop")
    assert "target fetch" in mac.warned


def _doctor() -> tuple[list[str], list[str], int]:
    check = host_checks.CHECKS["podman_machine"]
    data = check.look("192.168.100")
    return settled([] if data is None else check.say(data))


def test_doctor_names_the_commands(mac: Mac) -> None:
    mac.machines = {"pm": 4096}
    (issue,), notes, _ = _doctor()
    assert "'pm' has 4096 MiB" in issue
    assert "podman machine stop pm\n" in issue
    assert f"podman machine set --memory {NEED} pm" in issue
    assert notes == []
    assert not mac.did("start")


def test_doctor_only_notes_what_a_small_mac_cannot_have(mac: Mac) -> None:
    mac.memory = 8192
    mac.machines = {"pm": 4096}
    issues, (note,), _ = _doctor()
    assert issues == []
    assert "8192 MiB, so ltvm gives the machine 4096 MiB at most" in note
    assert "machine set" not in note


@pytest.mark.parametrize("machines", [{}, {"pm": NEED}])
def test_doctor_is_quiet_otherwise(mac: Mac, machines: dict[str, int]) -> None:
    mac.machines = machines
    assert _doctor() == ([], [], 0)


def test_doctor_counts_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(vm_commands, "sudo_run", MagicMock())
    no_taps = SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(vm_commands, "run", lambda *a, **kw: no_taps)
    args = SimpleNamespace(fix=False, shmrdma=None, json=False)
    before, *_ = vm_commands._doctor_checks(args)
    small = host_setup.SmallMachine("pm", 4096, NEED)
    monkeypatch.setattr(host_setup, "small_podman_machine", lambda: small)
    capsys.readouterr()
    after, *_ = vm_commands._doctor_checks(args)
    assert after == before + 1
    assert "podman machine 'pm' has 4096 MiB" in capsys.readouterr().out


def test_nothing_is_asked_on_linux(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host_setup, "is_macos", lambda: False)
    mac.machines = {"pm": 1024}
    build_budget.check_kernel_machine()
    assert _doctor() == ([], [], 0)
    assert mac.ran == []


def test_a_kernel_build_is_refused_before_it_starts(mac: Mac) -> None:
    mac.machines = {"pm": 4096}
    with pytest.raises(build_budget.MachineTooSmall) as e:
        build_budget.check_kernel_machine()
    assert "'pm' has 4096 MiB" in str(e.value)
    assert f"podman machine set --memory {NEED} pm" in str(e.value)
    assert "memory_limit = off" in str(e.value)


@pytest.mark.parametrize("why", ["pahole fits", "no limit"])
def test_or_only_warned_about(
    mac: Mac, why: str, capsys: pytest.CaptureFixture[str]
) -> None:
    mac.machines = {"pm": 6144 if why == "pahole fits" else 4096}
    if why == "no limit":
        build_budget.site_config.path().write_text(
            "[build]\nmemory_limit = off\n"
        )
    build_budget.check_kernel_machine()
    assert "may run out" in capsys.readouterr().err


@pytest.mark.parametrize("stale", [True, False])
def test_build_kernel_checks_only_when_it_builds(
    stale: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Stop(Exception):
        pass

    tc = MagicMock(is_upstream=False, kernel_deb_source="linux-source")
    tc.is_stale.return_value = stale
    monkeypatch.setattr(kernel_build, "kernel_status", lambda *a, **k: {})
    monkeypatch.setattr(
        build_budget, "check_kernel_machine", MagicMock(side_effect=Stop)
    )
    build = kernel_build.build_kernel.__wrapped__  # type: ignore[attr-defined]
    if stale:
        with pytest.raises(Stop):
            build(tc, None)
    else:
        assert build(tc, None) == {}


@pytest.mark.parametrize("have", [True, False])
def test_build_all_checks_before_the_container(
    have: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ltvm_pkg.cli as cli

    container = MagicMock(side_effect=RuntimeError("container built"))
    monkeypatch.setattr(cli, "_do_build_container", container)
    monkeypatch.setattr(cli, "_resolve_lustre_tree", lambda t: (Path("/l"), ""))
    monkeypatch.setattr(cli, "_gate_lustre_validation", MagicMock())
    monkeypatch.setattr(
        cli_build, "using", lambda p: host_setup.contextlib.nullcontext()
    )
    monkeypatch.setattr(
        host_setup,
        "small_podman_machine",
        lambda: host_setup.SmallMachine("pm", 4096, NEED),
    )
    tc = MagicMock()
    tc.outputs_complete.return_value = have
    args = (
        load_ltvm()
        .build_parser()
        .parse_args(["build", "all", "rocky9", "--json"])
    )
    with cli_build.ExitStack() as held:
        assert cli_build._cmd_build_all_body(args, tc, True, held) != 0
    assert container.called is have
