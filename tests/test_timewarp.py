"""The normal suite path and the optional single guest clock."""

from __future__ import annotations

import base64
import contextlib
import copy
import errno
import fcntl
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from ltvm_pkg import (
    build_budget,
    deploy,
    host_setup,
    module_build,
    paths,
    queue_base,
    queue_collect,
    queue_command,
    queue_ops,
    queue_plan,
    queue_summary,
    real_nids,
    release_package,
    suite_active,
    suite_fork,
    suite_plan,
    suite_queue,
    suite_run,
    suite_timings,
    suite_watch,
    target_config,
    timewarp,
    timewarp_module,
    vm_claim,
    vm_commands,
    vm_create,
)
from ltvm_pkg.queue_job import Job, read_state
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.conftest import mounted_src
from tests.host_marks import x86_host  # noqa: F401
from tests.test_parser_coverage import ltvm
from tests.test_suite_plan import _script, _tree, results_yml
from tests.test_suite_queue import FakeOps, _job, _pass, _queue
from tests.test_suite_run import FakeGuest, _run_args, vm_target  # noqa: F401
from tests.test_vm_create_phases import _create_env, tmp_vmdir  # noqa: F401
from timewarp import guest

# The guest supervisor reads /proc.
guest_side = pytest.mark.skipif(sys.platform != "linux", reason="/proc")


def test_switches_are_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timewarp_module, "is_macos", lambda: False)
    monkeypatch.setattr(timewarp_module.platform, "machine", lambda: "x86_64")
    parser = ltvm.build_parser()
    for command in (
        ["create", "vm"],
        ["suite", "run", "vm", "sanity"],
        ["suite", "queue", "sanity"],
        ["suite", "flake", "sanity", "56x"],
        ["llmount", "vm"],
        ["llumount", "vm"],
        ["deploy-lustre", "vm"],
    ):
        assert not parser.parse_args(command).timewarp
        assert parser.parse_args([*command, "--timewarp"]).timewarp
    added = "nohz=on ibt=off"
    assert timewarp_module.tickless_args("foo") == f"foo {added}"
    assert timewarp_module.tickless_args("nohz=on") == added
    with pytest.raises(ValueError, match="conflicts"):
        timewarp_module.tickless_args("nohz=off")
    with pytest.raises(ValueError, match="ibt=warn"):
        timewarp_module.tickless_args("ibt=warn")
    assert timewarp_module.tickless_args("nohz=on ibt=off") == added
    assert timewarp_module.tickless_args(added) == added
    for value in ("1", "-1", "0x10"):
        with pytest.raises(ValueError, match="ntp_tick_adj"):
            timewarp_module.tickless_args(f"ntp_tick_adj={value}")
    assert "ntp_tick_adj=0" in timewarp_module.tickless_args("ntp_tick_adj=0")


@pytest.mark.parametrize("python3_ok", (True, False))
def test_timewarp_uses_an_available_guest_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, python3_ok: bool
) -> None:
    monkeypatch.setattr(suite_run, "run_dir", lambda _: str(tmp_path))
    for name, rc in (("python3", int(not python3_ok)), ("python3.11", 0)):
        python = tmp_path / name
        python.write_text(f"#!/bin/sh\nexit {rc}\n")
        python.chmod(0o755)

    script = suite_run.run_script(
        "test",
        "/usr/lib64/lustre",
        "sanity",
        suite_run.RunOptions(timewarp=True),
    )
    initial = script.split("exec 9>/run/ltvm-timewarp.lock", 1)[0]
    result = subprocess.run(
        ["/bin/bash", "-c", initial + '\nprintf "%s" "$timewarp_python"'],
        env={**os.environ, "PATH": str(tmp_path)},
        check=True,
        text=True,
        capture_output=True,
    )
    assert result.stdout == ("python3" if python3_ok else "python3.11")


@pytest.fixture
def no_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    forbidden = Mock(side_effect=AssertionError("unexpected clock operation"))
    for function in ("payload", "boot_args"):
        monkeypatch.setattr(timewarp, function, forbidden)
    for function in ("build", "payload"):
        monkeypatch.setattr(timewarp_module, function, forbidden)
    monkeypatch.setattr(guest, "command", forbidden)
    monkeypatch.setattr(guest, "suspend_sync", forbidden)


def assert_ordinary(commands: str) -> None:
    # These only act on what an earlier command with --timewarp left, as
    # tests/test_timewarp_command.py shows.
    for shell in (timewarp.PUT_RIGHT, timewarp.NOT_ON, timewarp.AHEAD):
        commands = commands.replace(shell.rstrip("\n"), "")
    for word in (
        "ltvm_timewarp",
        "guest.py",
        "chrony",
        "clocksource",
        "nohz=on",
        "ibt=off",
        "insmod",
        "systemd-timesyncd",
    ):
        assert word not in commands


def test_default_create(
    tmp_vmdir: Path,  # noqa: F811
    no_clock: None,
) -> None:
    args = ltvm.build_parser().parse_args(["create", "co40-timewarp", "rocky9"])
    with _create_env(tmp_vmdir) as env:
        vm_create.cmd_create(args)
    env["launch"].assert_called_once()
    vm = VMInfo.load(args.name)
    assert not vm.timewarp
    assert_ordinary(str(env["run"].call_args_list))
    record = (tmp_vmdir / "sockets" / f"{args.name}.info").read_text()
    assert_ordinary(record.replace(f"KERNEL_ARGS={vm.kernel_args}\n", ""))


_BOTH = "nohz=on ibt=off"


@pytest.mark.parametrize(
    "words, want",
    [
        ([], _BOTH),
        (["--timewarp"], _BOTH),
        (["--no-timewarp"], ""),
        (["--kernel-args=foo=1"], f"foo=1 {_BOTH}"),
        (["--no-timewarp", "--kernel-args=foo=1"], "foo=1"),
        # What the user says of the same wins.
        (["--kernel-args=nohz=off"], "nohz=off"),
        (["--kernel-args=ibt=warn"], "ibt=warn"),
        (["--kernel-args=nohz=on"], _BOTH),
        # No room for them.
        ([f"--kernel-args={'x' * 1020}"], "x" * 1020),
        # It can never be used there.
        (["--share-disks"], ""),
        (["--ost-pi", "512"], ""),
        (["--creation-id", "f" * 32], ""),
    ],
)
def test_a_new_vm_can_have_it(
    tmp_vmdir: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    words: list[str],
    want: str,
) -> None:
    """Off, and able to be turned on."""
    monkeypatch.setattr(timewarp_module, "is_macos", lambda: False)
    monkeypatch.setattr(timewarp_module.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(timewarp_module.platform, "system", lambda: "Linux")
    args = ltvm.build_parser().parse_args(["create", "v", "rocky9", *words])
    with _create_env(tmp_vmdir):
        vm_create.cmd_create(args)
    vm = VMInfo.load("v")
    assert vm.kernel_args == want
    assert vm.timewarp is ("--timewarp" in words)
    assert timewarp.capable(vm) is want.endswith(_BOTH)


def test_where_a_new_vm_cannot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timewarp_module, "is_macos", lambda: False)
    monkeypatch.setattr(timewarp_module.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(timewarp_module.platform, "system", lambda: "Linux")
    args = timewarp.default_boot_args
    assert args("", "rocky9", "x86_64") == _BOTH
    assert args("", "opensuse156", "x86_64") == ""
    assert args("", "rocky9", "aarch64") == ""
    monkeypatch.setenv("LTVM_FORCE_TCG", "1")
    assert args("", "rocky9", "x86_64") == ""
    monkeypatch.delenv("LTVM_FORCE_TCG")
    # That host's choice.
    monkeypatch.setattr("ltvm_pkg.qemu_run.periodic_tick", lambda: True)
    assert args("", "rocky9", "x86_64") == ""
    assert timewarp.boot_args("") == _BOTH


def test_what_create_added_is_not_what_was_asked() -> None:
    for asked, has, same in (
        ("foo", f"foo {_BOTH}", True),
        # A VM of an earlier create --timewarp.
        ("foo", f"foo {_BOTH} no-kvmapf", True),
        ("foo", "foo", True),
        ("", _BOTH, True),
        (_BOTH, _BOTH, True),
        ("nohz=on", "", False),
        ("foo", f"bar {_BOTH}", False),
        ("nohz=off", _BOTH, False),
    ):
        assert timewarp.same_args(asked, has) is same, (asked, has)


@pytest.mark.parametrize("queued", [False, True], ids=["run", "queue"])
def test_default_run(
    queued: bool,
    vm_target: suite_run.SuiteTarget,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_clock: None,
) -> None:
    ssh = FakeGuest()
    monkeypatch.setattr(suite_run, "_ssh", ssh)
    monkeypatch.setattr(suite_run.vm_claim, "require_all", lambda *a: None)
    if queued:
        args = ltvm.build_parser().parse_args(
            ["suite", "queue", "sanity", "--lustre-tree", str(tmp_path)]
        )
        cfg = queue_command.config_from_args(args)
        assert "timewarp" not in cfg
        ops = queue_ops.Ops(cfg, tmp_path)
        assert_ordinary(" ".join(ops.create_argv(vm_target.name)))
        ops.start(vm_target.name, _job("sanity", ["1"], 5), "run1")
    else:
        assert suite_run.cmd_suite_run(_run_args()) == 0
    _, command, script = ssh.calls[-1]
    assert "cat > " in command and "tar -xz" not in command
    assert script and "auster" in script
    for _, command, data in ssh.calls:
        assert_ordinary(command + (data or ""))
    (tmp_path / "run.sh").write_text(script)
    assert "timewarp" not in suite_run.summarize(tmp_path)


def test_default_attempt(tmp_path: Path, no_clock: None) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps({"sanity": [_pass(["1"])]})
    q = _queue(tmp_path, [job], ops, max_vms=1, timewarp=False)
    q.run()
    assert job.attempts[0]["verdict"] == "done"
    assert "timewarp" not in job.attempts[0]
    assert "timewarp_requested" not in job.attempts[0]
    summary = queue_summary.summarize(tmp_path, q.state)
    assert "timewarp" not in summary["jobs"][0]["attempts"][0]
    assert "timewarp_requested" not in summary["jobs"][0]["attempts"][0]


def test_build_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kernel = tmp_path / "vmlinuz"
    kernel.touch()
    tree = tmp_path / "build-tree"
    release = tree / "include/config/kernel.release"
    release.parent.mkdir(parents=True)
    release.write_text("test-kernel\n")
    (tree / ".config").touch()
    (tree / "Module.symvers").touch()
    vm = VMInfo(
        "test", "", os_id="rocky9", kernel=str(kernel), kver="test-kernel"
    )
    monkeypatch.setattr(paths, "user_cache_root", lambda: tmp_path)
    monkeypatch.setattr(timewarp_module, "is_macos", lambda: False)
    monkeypatch.setattr(host_setup, "check_podman_machine_macos", lambda: None)
    monkeypatch.setattr(
        target_config,
        "TargetConfig",
        lambda _, arch: SimpleNamespace(
            container_tag="builder", container_output_dir=lambda: tmp_path
        ),
    )
    machine = SimpleNamespace(success=False)
    monkeypatch.setattr(
        "ltvm_pkg.cli.build._podman_machine_autostop",
        lambda: contextlib.nullcontext(machine),
    )
    builds = []
    loads = []
    archive = tmp_path / "image.tar"
    archive.touch()

    monkeypatch.setattr(
        release_package,
        "container_image_id",
        lambda _: "image-id" if loads else None,
    )
    monkeypatch.setattr(
        release_package,
        "load_container_archive",
        lambda path, tag: loads.append((path, tag)),
    )

    def run(cmd: list[str], **kw: Any) -> Any:
        builds.append(cmd)
        assert f"{tree}:/kbuild:ro" in cmd
        path = mounted_src(cmd)
        assert (path / "Kbuild").is_file()
        module = (path / "ltvm_timewarp.c").read_text()
        assert (
            "#if __has_include(<linux/hrtimer_bases.h>)\n"
            "#include <linux/hrtimer_bases.h>\n"
            "#endif"
        ) in module
        (path / "ltvm_timewarp.ko").write_bytes(b"module")
        return subprocess.CompletedProcess(cmd, 0)

    slots = []
    real_slot = build_budget.slot

    def slot(kind: str, **kw: Any) -> Any:
        slots.append((kind, kw["want"], kw["wait"]))
        return real_slot(kind, **kw)

    monkeypatch.setattr(build_budget, "slot", slot)
    monkeypatch.setattr(module_build, "run_podman_with_cleanup", run)
    first = timewarp_module.build(vm)
    assert machine.success
    # The VM waits for it, so it must not wait behind other builds.
    assert slots == [("timewarp", 1, False)]
    assert "--timeout 180 " in " ".join(builds[0])
    assert timewarp_module.build(vm) == first and len(builds) == 1
    (tree / "Module.symvers").write_text("changed")
    assert timewarp_module.build(vm) != first and len(builds) == 2
    release.write_text("different kernel")
    with pytest.raises(RuntimeError, match="build tree"):
        timewarp_module.build(vm)
    kernel.rename(tmp_path / "old")
    with pytest.raises(RuntimeError, match="current kernel"):
        timewarp_module.build(vm)
    assert loads == [(archive, "builder")]


@pytest.mark.parametrize(
    "target", ["rocky8", "debian13", "mainline", "ubuntu2604-server"]
)
def test_platform(target: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timewarp_module.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(timewarp_module, "is_macos", lambda: False)
    monkeypatch.setattr(timewarp_module.platform, "system", lambda: "Linux")
    timewarp_module.check_platform(target, "x86_64")
    with pytest.raises(RuntimeError, match="x86_64"):
        timewarp_module.check_platform(target, "aarch64")


def test_arm64_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timewarp_module, "is_macos", lambda: False)
    monkeypatch.setattr(timewarp_module.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(timewarp_module.platform, "system", lambda: "Linux")
    timewarp_module.check_platform("rocky10", "aarch64")
    for target, arch in (("rocky9", "x86_64"), ("rocky8", "aarch64")):
        with pytest.raises(RuntimeError, match="Rocky 9/10 one"):
            timewarp_module.check_platform(target, arch)
    assert timewarp_module.tickless_args("foo") == "foo nohz=on"


def test_apple_silicon(monkeypatch: pytest.MonkeyPatch) -> None:
    accel = {"aarch64": "hvf", "x86_64": "tcg"}
    monkeypatch.setattr(timewarp_module, "is_macos", lambda: True)
    monkeypatch.setattr(timewarp_module, "accel_for", accel.get)
    timewarp_module.check_platform("rocky9", "aarch64")
    for target, arch in (("rocky9", "x86_64"), ("opensuse156", "aarch64")):
        with pytest.raises(RuntimeError, match="Apple silicon"):
            timewarp_module.check_platform(target, arch)
    accel["aarch64"] = "tcg"
    with pytest.raises(RuntimeError, match="Apple silicon"):
        timewarp_module.check_platform("rocky9", "aarch64")
    # IBT is an x86 feature.
    assert timewarp_module.tickless_args("foo") == "foo nohz=on"


def test_no_cluster_or_member(monkeypatch: pytest.MonkeyPatch) -> None:
    for kind in ("cluster", "vm"):
        t = suite_run.SuiteTarget("c", kind, "v", ["v", "v2"])
        with pytest.raises(RuntimeError, match="use a single VM"):
            suite_run.start(
                t, "r", "sanity", suite_run.RunOptions(timewarp=True)
            )
    vm = VMInfo("v", "", os_id="rocky9")
    monkeypatch.setattr(timewarp_module, "check_platform", lambda *a: None)
    monkeypatch.setattr(ClusterInfo, "all_names", lambda: ["c"])
    monkeypatch.setattr(
        ClusterInfo,
        "load",
        lambda name: SimpleNamespace(get_nodes=lambda: [vm]),
    )
    with pytest.raises(RuntimeError, match=r"a node of a cluster \(c\)"):
        timewarp.check_guest(vm)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_launch_and_interrupt(
    sig: signal.Signals,
    vm_target: suite_run.SuiteTarget,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ssh = FakeGuest()
    monkeypatch.setattr(suite_run, "_ssh", ssh)
    monkeypatch.setattr(suite_run.vm_claim, "require_all", lambda *a: None)
    build = Mock(side_effect=AssertionError("clock built on default path"))
    monkeypatch.setattr(timewarp_module, "build", build)
    assert suite_run.cmd_suite_run(_run_args()) == 0
    assert_ordinary(ssh.calls[-1][2] or "")
    assert "tar -xz" not in ssh.calls[-1][1]

    ko = tmp_path / "ltvm_timewarp.ko"
    ko.write_bytes(b"module")
    monkeypatch.setattr(timewarp, "check_guest", lambda vm: None)
    monkeypatch.setattr(timewarp_module, "build", lambda vm: ko)
    asked = subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(deploy, "run_ssh", lambda *a, **kw: asked)
    previous = signal.getsignal(signal.SIGTERM)

    def interrupt(*args: Any, **kwargs: Any) -> None:
        if sig == signal.SIGINT:
            raise KeyboardInterrupt
        handler = signal.getsignal(sig)
        assert handler is signal.default_int_handler
        handler(sig, None)

    monkeypatch.setattr(suite_run, "_wait_and_collect", interrupt)
    with pytest.raises(KeyboardInterrupt):
        suite_run.cmd_suite_run(
            _run_args(
                timewarp=True,
                wait=True,
                env=["X=a b"],
                results_dir=str(tmp_path),
            )
        )
    assert signal.getsignal(signal.SIGTERM) == previous
    assert "touch clock-stop" in ssh.calls[-1][1]
    assert "clock-stopped" in ssh.calls[-1][1]
    _, launch, data = ssh.calls[-2]
    assert "base64 -d | tar -xz" in launch and data
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(data))) as tar:
        assert set(tar.getnames()) == {"run.sh", "guest.py", "ltvm_timewarp.ko"}
        script = tar.extractfile("run.sh")
        assert script
        text = script.read().decode()
        assert text.index("llmountcleanup") < text.index(
            'exec "$timewarp_python"'
        )
        assert text.index("flock -n") < text.index("llmountcleanup")
        assert text.index("flock -n") < text.index("VM disk configuration")
        assert text.index("flock -n") < text.index(
            suite_run.SHORT_TIMEOUTS_CONF
        )
        line = next(line for line in text.splitlines() if "/auster -k" in line)
        argv = shlex.split(line)
        assert argv[argv.index("env") + 1] == "X=a b"
        auster = next(
            i for i, arg in enumerate(argv) if arg.endswith("/auster")
        )
        assert argv[auster - 1] == "bash" and argv[auster + 1] == "-k"


def test_forked_worker_starts_the_clock_on_the_inherited_mount(
    vm_target: suite_run.SuiteTarget,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ssh = FakeGuest()
    monkeypatch.setattr(suite_run, "_ssh", ssh)
    ko = tmp_path / "ltvm_timewarp.ko"
    ko.write_bytes(b"module")
    monkeypatch.setattr(timewarp, "check_guest", lambda vm: None)
    monkeypatch.setattr(timewarp_module, "build", lambda vm: ko)
    exports = "export MOUNT=/mnt/lustre\n"
    suite_run.start(
        vm_target,
        "r-timewarp",
        "sanity",
        suite_run.RunOptions(timewarp=True, fork_mount=exports),
    )
    data = ssh.calls[-1][2]
    assert data
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(data))) as tar:
        script = tar.extractfile("run.sh")
        assert script
        text = script.read().decode()
    assert "VM disk configuration" not in text
    assert "llmountcleanup" not in text
    assert (
        text.index("flock -n")
        < text.index("--reset --keep-active")
        < text.index(exports.strip())
        < text.index("guest.py --budget")
    )


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize("by_default", [True, False])
def test_queue_forks_with_the_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by_default: bool
) -> None:
    """From the templates of ordinary jobs, if their VMs can have it."""
    monkeypatch.setattr(timewarp, "by_default", lambda: by_default)
    tree = _tree(tmp_path, {"sanity.sh": "test_1() {\n\ttrue\n}\n"})
    monkeypatch.setattr(suite_fork, "host_problem", lambda: None)
    monkeypatch.setattr(suite_fork, "is_macos", lambda: False)
    monkeypatch.setattr(suite_fork, "arch_for", lambda *a: "x86_64")
    monkeypatch.setattr(timewarp_module, "check_platform", lambda *a: None)
    artifact = tmp_path / "kernel"
    artifact.touch()
    monkeypatch.setattr(
        suite_fork,
        "resolve_os_artifacts",
        lambda *a, **kw: SimpleNamespace(
            image=artifact, kernel=artifact, arch="x86_64"
        ),
    )
    monkeypatch.setattr(
        suite_fork, "qemu_binary_for_arch", lambda a: str(artifact)
    )
    keys = {}
    for clock in ("ordinary", "timewarp"):
        cfg = {
            "fork": True,
            "timewarp": clock == "timewarp",
            "prefix": "tt",
            "lustre_tree": str(tree),
            "mem": 2048,
            "vcpus": 4,
            "mdt_disks": 1,
            "ost_disks": 2,
        }
        job = _job("sanity", ["1"], 5)
        assert queue_plan.plan_forks([job], cfg) is None
        assert job.fork_group
        queue_plan.plan_timewarp(cfg, [job])
        q = suite_queue.Queue(
            tmp_path,
            {"config": cfg, "jobs": [job], "vms": []},
            queue_ops.Ops(cfg, tmp_path),
        )
        keys[clock] = q.forks.template_inputs(job)
    if not by_default:
        keys["timewarp"]["create"].remove("--timewarp")
    assert keys["timewarp"] == keys["ordinary"]


def test_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = _tree(tmp_path, {"sanity.sh": _script(["1"])})
    parser = ltvm.build_parser()
    args = [
        "suite",
        "queue",
        "--lustre-tree",
        str(tree),
        "--no-ci",
        "--dry-run",
    ]
    enabled = [*args, "--timewarp"]
    cfg = queue_command.config_from_args(
        parser.parse_args([*enabled, "sanity"])
    )
    assert cfg["timewarp"]
    ops = queue_ops.Ops(cfg, tmp_path)
    assert "--timewarp" not in ops.create_argv("vm")
    monkeypatch.setattr(timewarp, "by_default", lambda: False)
    assert "--timewarp" in ops.create_argv("vm")
    start = Mock()
    monkeypatch.setattr(suite_run, "start", start)
    ops.start(
        "vm", Job(id="1", suite="sanity", tests=None), "sanity.1-timewarp"
    )
    assert start.call_args.args[3].timewarp
    assert start.call_args.args[3].timewarp_budget is None
    cfg = queue_command.config_from_args(
        parser.parse_args([*enabled, "--timewarp-budget", "600", "sanity"])
    )
    queue_ops.Ops(cfg, tmp_path).start(
        "vm", Job(id="1", suite="sanity", tests=None), "sanity.1-timewarp"
    )
    assert start.call_args.args[3].timewarp_budget == 600
    sleep = Mock()
    monkeypatch.setattr(time, "sleep", sleep)
    ops.wait("vm", "run-timewarp", 4)
    sleep.assert_called_once_with(4)


def test_mixed_queue_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(timewarp_module.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(timewarp_module.platform, "system", lambda: "Linux")
    tree = _tree(tmp_path, {"sanity.sh": _script(["1"])})
    args = [
        "suite",
        "queue",
        "--lustre-tree",
        str(tree),
        "--no-ci",
        "--dry-run",
        "--timewarp",
        "--target",
        "opensuse156",
        "--shape",
        "el9=single:target=rocky9",
        "--shape",
        "el10=single:target=rocky10",
        "--shape",
        "c2=cluster:servers=combined,clients=1,target=rocky9",
        "sanity",
        "sanity@el9",
        "sanity@el10",
        "sanity@c2",
    ]
    parser = ltvm.build_parser()
    assert queue_command.cmd_suite_queue(parser.parse_args(args)) == 0
    plan = capsys.readouterr().out
    clocks = {
        line.split()[0]: line.rsplit("[", 1)[-1]
        for line in plan.splitlines()
        if line.startswith("  sanity")
    }
    assert clocks == {
        "sanity": "ordinary time]",
        "sanity+el9": "timewarp]",
        "sanity+el10": "timewarp]",
        "sanity+c2": "ordinary time]",
    }
    assert (
        queue_command.cmd_suite_queue(parser.parse_args([*args, "--json"])) == 0
    )
    cfg = json.loads(capsys.readouterr().out)["config"]
    assert cfg["timewarp_shapes"] == ["el10", "el9"]
    monkeypatch.setattr(timewarp, "by_default", lambda: False)
    ops = queue_ops.Ops(cfg, tmp_path)
    assert "--timewarp" in ops.create_argv("vm", "el9")
    assert "--timewarp" not in ops.create_argv("vm", "single")
    assert "--timewarp" not in ops.create_argv("vm", "c2")
    monkeypatch.setattr(suite_run, "start", start := Mock())
    cfg["timewarp_budget"] = 200
    ops.start("vm", Job(id="1", suite="sanity", shape="c2"), "sanity.1")
    assert start.call_args.args[3].timewarp is False
    assert start.call_args.args[3].timewarp_budget is None

    def vcpus(argv: list[str]) -> str:
        return argv[argv.index("--vcpus") + 1]

    assert vcpus(ops.create_argv("vm", "el9")) == "4"
    cfg["timewarp_vcpus"] = 2
    assert vcpus(ops.create_argv("vm", "el9")) == "2"
    assert vcpus(ops.create_argv("vm", "single")) == "4"
    assert vcpus(ops.create_argv("vm", "c2")) == "4"
    assert (
        queue_command.cmd_suite_queue(
            parser.parse_args([*args, "--timewarp-vcpus", "2"])
        )
        == 0
    )
    plan = capsys.readouterr().out
    assert "sanity+el9" in plan and "[timewarp, 2 vCPU]" in plan


def test_queue_timewarp_vcpus_needs_timewarp(tmp_path: Path) -> None:
    tree = _tree(tmp_path, {"sanity.sh": _script(["1"])})
    parser = ltvm.build_parser()
    args = parser.parse_args(
        [
            "suite",
            "queue",
            "--lustre-tree",
            str(tree),
            "--no-ci",
            "--dry-run",
            "--timewarp-vcpus",
            "2",
            "sanity",
        ]
    )
    with pytest.raises(SystemExit):
        queue_command.cmd_suite_queue(args)


@pytest.mark.parametrize(
    "create_opts",
    [
        ["--arch", "aarch64"],
        ["--ost-pi=mixed"],
        ["--share-disks"],
        ["--disks-from=partner"],
        ["--kernel-args=nohz=off"],
        ["--no-timewarp"],
        ["--timewarp", "--no-timewarp"],
    ],
)
def test_queue_ineligible_create_options(
    create_opts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timewarp_module.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(timewarp_module.platform, "system", lambda: "Linux")
    cfg = {"timewarp": True, "create_opts": create_opts}
    queue_plan.plan_timewarp(cfg, [_job("sanity", ["1"], 5)])
    assert cfg["timewarp_shapes"] == []


def test_summary_and_learning(tmp_path: Path) -> None:
    assert "timewarp" not in suite_run.summarize(tmp_path)
    (tmp_path / "timewarp-requested").write_text("r1")
    stats = {
        "run_id": "r1",
        "enabled": True,
        "jumps": 12,
        "skipped_ns": 13000,
        "longest_ns": 1000,
        "vetoes": 2,
        "nudges": 1,
        "wall_ahead_ns": 0,
        "overflow": False,
    }
    (tmp_path / "timewarp.json").write_text(json.dumps(stats))
    assert suite_run.summarize(tmp_path)["timewarp"] == stats
    assert suite_run.learn(tmp_path, {"kind": "single"}) == 0


def test_mixed_queue_summary_and_learning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    single = _job("sanity", ["1"], 5)
    cluster = _job("sanity.cluster", ["2"], 5)
    cluster.shape = "cluster"
    cluster.kind = "cluster"
    ops = FakeOps({"sanity": [_pass(["1"])], "sanity.cluster": [_pass(["2"])]})
    q = _queue(
        tmp_path,
        [single, cluster],
        ops,
        timewarp=True,
        timewarp_shapes=["single"],
    )
    collect = ops.collect

    def copy(
        vm: str,
        run_id: str,
        dest: Path,
        terminal: suite_run.RunStatus | None = None,
    ) -> bool:
        assert collect(vm, run_id, dest, terminal=terminal)
        if suite_run.is_timewarp_run_id(run_id):
            (dest / "timewarp-requested").write_text(run_id)
            (dest / "timewarp.json").write_text(
                json.dumps(
                    {
                        "run_id": run_id,
                        "enabled": True,
                        "jumps": 4,
                        "skipped_ns": 2_000_000_000,
                        "longest_ns": 1_000_000_000,
                        "vetoes": 0,
                        "nudges": 0,
                        "wall_ahead_ns": 0,
                        "overflow": False,
                        "guard": {
                            "budget_ns": 2_000_000_000,
                            "tripped": {
                                "phase": "setup",
                                "skipped_ns": 2_000_000_000,
                            },
                        },
                    }
                )
            )
        return True

    monkeypatch.setattr(ops, "collect", copy)
    monkeypatch.setattr(suite_run, "learn", learn := Mock())
    for vm, job in (("tt-q1", single), ("tt-q-cl1", cluster)):
        assert q.attempts.launch(vm, job) is None
        assert q.attempts.follow(vm, job).verdict == "done"

    warped, ordinary = queue_summary.summarize(tmp_path, q.state)["jobs"]
    att = warped["attempts"][0]
    assert att["timewarp_requested"] is True
    assert att["timewarp"]["skipped_ns"] == 2_000_000_000
    assert (
        "timewarp stopped in setup" in (tmp_path / queue_base.LOG).read_text()
    )
    assert "timewarp_requested" not in ordinary["attempts"][0]
    assert "timewarp" not in ordinary["attempts"][0]
    learn.assert_called_once()
    assert learn.call_args.args[0] == tmp_path / ordinary["attempts"][0]["dir"]


@pytest.mark.parametrize("forked", [False, True])
def test_queue_clock_calibration_uses_setup_and_cannot_fail_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, forked: bool
) -> None:
    job = _job("sanity", ["1"], 160)
    job.setup = 60
    job.weights = {"1": 100}
    ops = FakeOps({"sanity": [_pass(["1"])]})
    q = _queue(tmp_path, [job], ops, resource_target=85, timewarp=True)
    collect = ops.collect
    tick = 1000.0

    def copy(
        vm: str,
        run_id: str,
        dest: Path,
        terminal: suite_run.RunStatus | None = None,
    ) -> bool:
        nonlocal tick
        assert collect(vm, run_id, dest, terminal=terminal)
        (dest / "timewarp-requested").write_text(run_id)
        (dest / "timewarp.json").write_text(
            json.dumps(
                dict(
                    run_id=run_id,
                    enabled=True,
                    jumps=4,
                    skipped_ns=5000,
                    longest_ns=1000,
                    vetoes=0,
                    nudges=0,
                    wall_ahead_ns=0,
                    overflow=False,
                )
            )
        )
        tick += 107.0 if forked else 160.0
        return True

    monkeypatch.setattr(queue_base, "now", lambda: tick)
    monkeypatch.setattr(ops, "collect", copy)
    record = Mock(side_effect=TypeError("invalid timing history"))
    monkeypatch.setattr(q.collector.timing, "record_timewarp_rate", record)
    if forked:
        rec = q.vm_record("tt-q1", 1, "single")
        rec.update(fork_key="key", fork_startup_s=5.0, fork_mount="")
    assert q.attempts.launch("tt-q1", job) is None
    assert q.attempts.follow("tt-q1", job).verdict == "done"
    assert job.state == "done" and len(job.attempts) == 1
    record.assert_called_once_with(q.timewarp_key(job.suite, job.shape, 2), 1.0)
    assert (
        "cannot record timewarp wall time"
        in (tmp_path / queue_base.LOG).read_text()
    )


@pytest.mark.parametrize(
    "field",
    [
        "jumps",
        "skipped_ns",
        "longest_ns",
        "vetoes",
        "nudges",
        "wall_ahead_ns",
        "overflow",
    ],
)
@pytest.mark.parametrize("bad", [None, -1, True])
def test_clock_stats_reject_invalid(
    tmp_path: Path, field: str, bad: object
) -> None:
    stats: dict[str, Any] = {
        "run_id": "r1",
        "enabled": True,
        "jumps": 1,
        "skipped_ns": 1,
        "longest_ns": 1,
        "vetoes": 1,
        "nudges": 1,
        "wall_ahead_ns": 1,
        "overflow": False,
    }
    if bad is None:
        del stats[field]
    else:
        stats[field] = bad
    (tmp_path / "timewarp-requested").write_text("r1")
    (tmp_path / "timewarp.json").write_text(json.dumps(stats))
    if field == "overflow" and bad is True:
        assert suite_run.clock_stats(tmp_path, "r1") == stats
    else:
        assert suite_run.clock_stats(tmp_path, "r1") == {"incomplete": True}


def _unit_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *names: str
) -> None:
    units = tmp_path / "units"
    units.mkdir()
    for name in names:
        # As a mask is: a link that leads nowhere here.
        (units / f"{name}.service").symlink_to(units / "none")
    monkeypatch.setattr(guest, "UNIT_DIRS", [tmp_path / "missing", units])


def _shown(unit: str, active: str, file: str, load: str = "loaded") -> str:
    return (
        f"Id={unit}\nLoadState={load}\nActiveState={active}\n"
        f"UnitFileState={file}\n"
    )


def test_active_masked_sync_refused_before_suspend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    monkeypatch.setattr(guest, "STATE", state)
    monkeypatch.setattr(guest, "check_cmdline", lambda: None)
    monkeypatch.setattr(guest, "check_source", lambda: "kvm-clock")
    monkeypatch.setattr(guest, "check_timers", lambda source: None)
    suspend = Mock()
    monkeypatch.setattr(guest, "suspend_sync", suspend)
    _unit_files(tmp_path, monkeypatch, "chronyd")
    for mask in ("masked", "masked-runtime"):

        def command(*args: str) -> str:
            assert args[1] == "show"
            return _shown("chronyd.service", "active", mask)

        monkeypatch.setattr(guest, "command", command)
        monkeypatch.setattr(
            guest,
            "initial_state",
            lambda: {"sync": guest.sync_units()},
        )
        with pytest.raises(RuntimeError, match="active and masked"):
            guest.enable(tmp_path)
        assert not state.exists(), mask
    suspend.assert_not_called()


def test_helper_keeps_lock_after_supervisor_dies(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    ready = tmp_path / "ready"
    go = tmp_path / "go"
    changed = tmp_path / "changed"
    helper = tmp_path / "helper.py"
    helper.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        "Path(sys.argv[1]).touch()\n"
        "while not Path(sys.argv[2]).exists(): time.sleep(0.01)\n"
        "Path(sys.argv[3]).touch()\n"
    )
    parent = (
        "import fcntl, os, sys\n"
        "from timewarp import guest\n"
        "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR)\n"
        "os.dup2(fd, 9)\n"
        "if fd != 9: os.close(fd)\n"
        "fcntl.flock(9, fcntl.LOCK_EX)\n"
        "guest.command(sys.executable, *sys.argv[2:])\n"
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            parent,
            str(lock),
            str(helper),
            str(ready),
            str(go),
            str(changed),
        ],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        process.kill()
        process.wait(timeout=5)
        probe = os.open(lock, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            go.touch()
            while not changed.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert changed.exists()
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.01)
            else:
                pytest.fail("helper kept the lock after it exited")
        finally:
            os.close(probe)
    finally:
        go.touch()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("value", ["+100000", "-100000"])
def test_guest_rejects_boot_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    (tmp_path / "cmdline").write_text(f"nohz=on ntp_tick_adj={value}\n")
    monkeypatch.setattr(guest, "Path", lambda p: tmp_path / Path(p).name)
    tx = SimpleNamespace(freq=0, tick=1_000_000 // os.sysconf("SC_CLK_TCK"))
    monkeypatch.setattr(guest, "Timex", lambda: tx)
    monkeypatch.setattr(guest.ctypes, "byref", lambda ptr: ptr)
    monkeypatch.setattr(
        guest.ctypes,
        "CDLL",
        lambda *a, **kw: SimpleNamespace(adjtimex=lambda _: 0),
    )
    guest.check_rate()
    with pytest.raises(RuntimeError, match="ntp_tick_adj"):
        guest.check_cmdline()


def test_pending_time_service_job_is_reconciled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = iter(
        [
            "1 chronyd.service start running",
            "2 chronyd.service stop waiting",
            "",
        ]
    )
    monkeypatch.setattr(guest, "command", lambda *args: next(responses))
    monkeypatch.setattr(guest.time, "sleep", lambda _: None)
    guest.wait_sync_jobs({"chronyd.service": {"active": True, "masked": False}})


def test_external_tcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guest, "Path", lambda p: tmp_path / Path(p).name)
    (tmp_path / "tcp").write_text(
        "header\n0: 01:22 01:42 01\n1: 01:22 02:99 06\n2: 01:22 00:00 0A\n"
    )
    assert not guest.external_tcp()
    (tmp_path / "tcp6").write_text("header\n0: 01:22 02:42 01\n")
    assert guest.external_tcp()


@pytest.mark.parametrize(
    "table, local, peer, external",
    [
        # LNet between the guest's two NICs, and to an outside host.
        ("tcp", "5E6410AC", "5F6410AC", False),
        ("tcp", "5E6410AC", "016410AC", True),
        # The same over IPv6, and IPv4 on an IPv6 socket.
        ("tcp6", "17FD16205EF1", "17FD16205FF1", True),
        (
            "tcp6",
            "000080FE000000000000000001000000",
            "000080FE000000000000000002000000",
            False,
        ),
        (
            "tcp6",
            "0000000000000000FFFF00005E6410AC",
            "0000000000000000FFFF00005F6410AC",
            False,
        ),
        (
            "tcp6",
            "000080FE000000000000000001000000",
            "000080FE000000000000000003000000",
            True,
        ),
    ],
)
def test_own_addresses_are_not_external(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    local: str,
    peer: str,
    external: bool,
) -> None:
    monkeypatch.setattr(guest, "Path", lambda p: tmp_path / Path(p).name)
    (tmp_path / "fib_trie").write_text(
        "Main:\n  +-- 0.0.0.0/0 3 0 5\n"
        "     |-- 172.16.100.1\n        /32 link UNICAST\n"
        "Local:\n"
        "     |-- 172.16.100.94\n        /32 host LOCAL\n"
        "     |-- 172.16.100.95\n        /32 host LOCAL\n"
        "     |-- 172.16.100.255\n        /32 link BROADCAST\n"
    )
    (tmp_path / "if_inet6").write_text(
        "fe800000000000000000000000000001 02 40 20 80     eth0\n"
        "fe800000000000000000000000000002 03 40 20 80     eth1\n"
    )
    (tmp_path / table).write_text(f"header\n0: {local}:03DC {peer}:03FF 01\n")
    assert guest.external_tcp() is external


class Systemd:
    """systemctl, of a guest that has *units*."""

    def __init__(self, units: dict[str, dict[str, bool]]) -> None:
        self.units = units
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *argv: str) -> str:
        self.calls.append(argv)
        op, names = argv[1], [a for a in argv[2:] if a.endswith(".service")]
        if op == "list-jobs":
            return ""
        assert names and "sshd.service" not in names
        if op == "show":
            return "\n".join(
                _shown(
                    name,
                    "active" if self.units[name]["active"] else "inactive",
                    "masked-runtime"
                    if self.units[name]["masked"]
                    else "enabled",
                )
                for name in names
            )
        for name in names:
            state = self.units[name]
            if op in ("mask", "unmask"):
                # Without the latter it reports each link on stderr.
                assert argv[2:4] == ("--runtime", "--quiet")
                state["masked"] = op == "mask"
            else:
                # As systemd does.
                assert op == "stop" or not state["masked"]
                state["active"] = op == "start"
        return ""

    def changes(self) -> list[tuple[str, ...]]:
        return [c for c in self.calls if c[1] not in ("show", "list-jobs")]


def test_restore_only_active_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    units = {
        "chronyd.service": {"active": True, "masked": False},
        "ntp.service": {"active": False, "masked": True},
        "ntpd.service": {"active": False, "masked": False},
        "sshd.service": {"active": True, "masked": False},
    }
    _unit_files(tmp_path, monkeypatch, "chronyd", "ntp", "ntpd", "sshd")
    systemd = Systemd(units)
    monkeypatch.setattr(guest, "command", systemd)
    saved = guest.sync_units()
    assert saved == {
        u: v for u, v in copy.deepcopy(units).items() if u != "sshd.service"
    }
    guest.suspend_sync()
    assert all(
        v["masked"] and not v["active"] for v in guest.sync_units().values()
    )
    # One call each: starting systemctl is most of what they cost.
    assert [c[1] for c in systemd.changes()] == ["mask", "stop"]
    # As with a second command, while Lustre stays loaded.
    systemd.calls.clear()
    guest.suspend_sync()
    assert not systemd.changes()
    guest.restore_sync(saved)
    assert [c[1] for c in systemd.changes()] == ["unmask", "start"]
    assert guest.sync_units() == saved


def test_a_guest_without_time_services_is_not_asked_for_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unit_files(tmp_path, monkeypatch, "sshd")
    asked = Mock()
    monkeypatch.setattr(guest, "command", asked)
    assert guest.sync_units() == {}
    guest.suspend_sync()
    guest.restore_sync({})
    asked.assert_not_called()


def test_an_alias_is_the_service_it_stands_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unit_files(tmp_path, monkeypatch, "chrony", "chronyd", "ntp")
    blocks = [
        _shown("chrony.service", "active", "enabled"),
        _shown("chrony.service", "active", "enabled"),
        # A link that is left of a package that is gone.
        _shown("ntp.service", "inactive", "", load="not-found"),
    ]
    monkeypatch.setattr(guest, "command", lambda *a: "\n".join(blocks))
    assert guest.sync_units() == {
        "chrony.service": {"active": True, "masked": False}
    }


class KernelClock:
    """What adjtimex() changes in the kernel, as in kernel/time/ntp.c."""

    def __init__(self) -> None:
        self.nominal = 1_000_000 // os.sysconf("SC_CLK_TCK")
        self.freq = self.offset = self.adjust = 0
        self.tick = self.nominal
        self.status = 0x40

    def discipline(self) -> None:
        self.freq = 6553600
        self.tick = self.nominal - 1
        self.offset = 500
        self.adjust = 300
        self.status = 0x2011  # STA_NANO | STA_INS | STA_PLL

    def adjtimex(self, ptr: Any) -> int:
        tx = ptr._obj
        if tx.modes & 0x8000:
            assert tx.modes == 0x8001
            tx.offset, self.adjust = self.adjust, tx.offset
            return 0
        if tx.modes & 0x10:
            if self.status & 1 and not tx.status & 1:
                self.status = 0x40
            self.status = self.status & 0xFF00 | tx.status & 0xFF
        if tx.modes & 0x2:
            self.freq = tx.freq
        if tx.modes & 0x1 and self.status & 1:
            self.offset = tx.offset
        if tx.modes & 0x4000:
            self.tick = tx.tick
        tx.freq, tx.tick = self.freq, self.tick
        tx.offset, tx.status = self.offset, self.status
        return 5 if self.status & 0x40 else 0


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    for key, name in (
        ("SOURCE", "clocksource"),
        ("PARAMS", "params"),
        ("IPV4", "ipv4"),
        ("STATE", "saved"),
        ("ACTIVE", "active"),
        ("KEPT", "kept.py"),
        ("RCU_EXPEDITED", "rcu_expedited"),
        ("WORKED", "worked"),
        ("BLOCK", "block"),
    ):
        monkeypatch.setattr(guest, key, tmp_path / name)
    guest.SOURCE.write_text("kvm-clock")
    guest.IPV4.mkdir()
    for key, value in zip(guest.KEEPALIVE, ("7200\n", "75\n")):
        (guest.IPV4 / key).write_text(value)

    def command(op: str, *args: str) -> str:
        if op == "insmod":
            assert guest.STATE.exists()
            guest.PARAMS.mkdir()
            for key, value in {
                "jumps": "4",
                "skipped_ns": "20",
                "longest_ns": "11",
                "overflow": "N",
                "vetoes": "2",
                "nudges": "3",
                "packets": "5",
                "wall_ns": "busy 25\nsocket 5\nidle_lock_cpu_ns 1\n",
            }.items():
                (guest.PARAMS / key).write_text(value)
        else:
            assert op == "rmmod"
            assert (guest.PARAMS / "grant").read_text() == "0"
            assert guest.SOURCE.read_text() == "kvm-clock"
            for path in guest.PARAMS.iterdir():
                path.unlink()
            guest.PARAMS.rmdir()
        return ""

    monkeypatch.setattr(guest, "command", command)
    monkeypatch.setattr(guest, "sync_units", dict)
    kernel = KernelClock()
    monkeypatch.setattr(guest.ctypes, "CDLL", lambda *a, **kw: kernel)
    monkeypatch.setattr(guest, "check_timers", Mock())
    monkeypatch.setattr(guest, "lustre_live", lambda: False)
    monkeypatch.setattr(guest.signal, "signal", Mock())
    monkeypatch.setattr(guest.signal, "set_wakeup_fd", Mock())
    monkeypatch.setattr(guest.os, "sync", Mock())
    monkeypatch.setattr(guest.time, "time_ns", lambda: 1000)
    monkeypatch.setattr(guest.time, "monotonic_ns", lambda: 100)
    settime = Mock()
    monkeypatch.setattr(guest.time, "clock_settime_ns", settime)
    return settime


@guest_side
def test_enable_resets_the_stopped_service_correction(
    tmp_path: Path, machine: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    kernel = guest.ctypes.CDLL(None)
    # The last correction stays in the kernel when the service stops.
    monkeypatch.setattr(guest, "suspend_sync", kernel.discipline)
    guest.enable(tmp_path)
    assert guest.SOURCE.read_text() == "ltvm"
    assert (kernel.freq, kernel.tick) == (0, kernel.nominal)
    assert (kernel.offset, kernel.adjust) == (0, 0)
    assert kernel.status == 0x40


@guest_side
@pytest.mark.parametrize("fails", [None, "insmod", "rmmod"])
def test_grace_periods_are_expedited_for_the_module_only(
    tmp_path: Path,
    machine: Mock,
    monkeypatch: pytest.MonkeyPatch,
    fails: str | None,
) -> None:
    rcu = guest.RCU_EXPEDITED
    rcu.write_text("0\n")
    command = guest.command
    seen = []

    def noting(op: str, *args: str) -> str:
        seen.append((op, rcu.read_text()))
        if op == fails:
            raise subprocess.CalledProcessError(1, op)
        return command(op, *args) if op != "dmesg" else ""

    monkeypatch.setattr(guest, "command", noting)
    steps = [lambda: guest.enable(tmp_path), lambda: guest.cleanup(tmp_path)]
    for step, op in zip(steps, ("insmod", "rmmod")):
        with (
            pytest.raises(subprocess.CalledProcessError)
            if op == fails
            else contextlib.nullcontext()
        ):
            step()
        assert (op, "1") in seen
        assert rcu.read_text() == "0\n"
        if op == fails:
            break
    if fails:
        assert "rcu_expedited" not in json.loads(guest.STATE.read_text())


@guest_side
def test_a_reset_ends_what_a_killed_one_expedited(
    tmp_path: Path, machine: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    rcu = guest.RCU_EXPEDITED
    rcu.write_text("0\n")
    command = guest.command
    monkeypatch.setattr(guest, "restore_rcu", Mock())
    guest.enable(tmp_path)
    assert rcu.read_text() == "1"
    monkeypatch.undo()
    for key, name in (
        ("SOURCE", "clocksource"),
        ("PARAMS", "params"),
        ("IPV4", "ipv4"),
        ("STATE", "saved"),
        ("ACTIVE", "active"),
        ("RCU_EXPEDITED", "rcu_expedited"),
    ):
        monkeypatch.setattr(guest, key, tmp_path / name)
    monkeypatch.setattr(guest, "command", command)
    monkeypatch.setattr(guest, "lustre_live", lambda: True)
    guest.reset_clock()
    assert rcu.read_text() == "0\n"


@guest_side
@pytest.mark.parametrize("mounted", [False, True])
def test_repeated_cleanup(
    tmp_path: Path,
    machine: Mock,
    monkeypatch: pytest.MonkeyPatch,
    mounted: bool,
) -> None:
    monkeypatch.setattr(guest, "lustre_live", lambda: mounted)
    for i in (1, 2):
        guest.reset_clock()
        guest.enable(tmp_path)
        assert (guest.IPV4 / guest.KEEPALIVE[0]).read_text() == "2"
        guest.cleanup(tmp_path)
        stats = json.loads((tmp_path / "timewarp.json").read_text())
        assert stats["run_id"] == tmp_path.name
        assert stats["jumps"] == 4 and stats["skipped_ns"] == 20
        assert stats["packets"] == 5
        assert stats["wall_ns"] == {
            "busy": 25,
            "socket": 5,
            "idle_lock_cpu_ns": 1,
        }
        assert stats["wall_ahead_ns"] == (i * 20 if mounted else 0)
        assert (guest.IPV4 / guest.KEEPALIVE[0]).read_text() == "7200\n"
        assert guest.STATE.exists() == mounted
    if mounted:
        machine.assert_not_called()
        monkeypatch.setattr(guest, "lustre_live", lambda: False)
        guest.reset_clock()
        machine.assert_called_once_with(guest.time.CLOCK_REALTIME, 960)
    else:
        assert machine.call_count == 2
    assert not guest.STATE.exists()


@guest_side
@pytest.mark.parametrize(
    "cut", ["selected", "deselected", "unload", "wall", "sync"]
)
def test_recover_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, machine: Mock, cut: str
) -> None:
    guest.enable(tmp_path)
    if cut == "deselected":
        guest.select("kvm-clock")
    if cut in ("unload", "wall", "sync"):
        with monkeypatch.context() as patch:
            target, name = {
                "unload": (guest, "command"),
                "wall": (guest.time, "clock_settime_ns"),
                "sync": (guest, "restore_sync"),
            }[cut]
            patch.setattr(
                target, name, Mock(side_effect=RuntimeError("killed"))
            )
            with pytest.raises(RuntimeError, match="killed"):
                guest.cleanup()
        assert guest.STATE.exists()
    guest.reset_clock()
    guest.reset_clock()
    machine.assert_called_once_with(guest.time.CLOCK_REALTIME, 980)
    assert not guest.STATE.exists() and not guest.PARAMS.exists()
    assert (guest.IPV4 / guest.KEEPALIVE[1]).read_text() == "75\n"


@guest_side
@pytest.mark.parametrize("failure", [True, False])
def test_teardown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    machine: Mock,
    failure: bool,
) -> None:
    child = Mock(pid=12345)
    child.poll.return_value = None
    child.wait.return_value = -signal.SIGTERM
    handlers: dict[int, Any] = {}
    monkeypatch.setattr(guest.signal, "signal", handlers.__setitem__)
    monkeypatch.setattr(guest, "reap_orphans", Mock())
    monkeypatch.setattr(
        guest.os, "waitpid", Mock(side_effect=ChildProcessError)
    )
    kill = Mock()
    monkeypatch.setattr(guest.os, "killpg", kill)
    (tmp_path / "ltvm_timewarp.ko").touch()

    def start(*args: Any, **kwargs: Any) -> Mock:
        assert kwargs["pass_fds"] == (9,)
        (tmp_path / "clock-stop").touch()
        return child

    def send_term(alarm: guest.Alarm, seconds: float) -> None:
        assert (tmp_path / "clock-stopped").exists()
        assert not child.wait.called
        machine.assert_not_called()
        assert guest.STATE.exists()
        handlers[signal.SIGTERM](signal.SIGTERM, None)

    monkeypatch.setattr(guest.Alarm, "wait", send_term)
    monkeypatch.setattr(guest.subprocess, "Popen", start)
    if failure:
        monkeypatch.setattr(
            guest, "cleanup", Mock(side_effect=RuntimeError("dirty"))
        )
        with pytest.raises(RuntimeError, match="dirty"):
            guest.supervise(tmp_path, ["test"])
        assert not (tmp_path / "clock-stopped").exists()
    else:
        assert guest.supervise(tmp_path, ["test"]) == 143
        machine.assert_called_once()
    kill.assert_any_call(child.pid, signal.SIGTERM)
    child.wait.assert_called()


@guest_side
def test_beside_a_running_command_the_disks_are_waited_for(
    machine: Mock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A sync waits for all that the command writes meanwhile."""
    for disk, now in (("vda", "0 0\n"), ("vdb", "1 2\n")):
        (guest.BLOCK / disk).mkdir(parents=True)
        (guest.BLOCK / disk / "inflight").write_text(now)
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        # One that was idle once has done what it had then.
        (guest.BLOCK / "vda/inflight").write_text("5 5\n")
        if len(slept) == 3:
            assert guest.SOURCE.read_text() == "kvm-clock"
            (guest.BLOCK / "vdb/inflight").write_text("0 0\n")

    monkeypatch.setattr(guest.time, "sleep", sleep)
    guest.enable(tmp_path, running=True)
    assert len(slept) == 3 and guest.SOURCE.read_text() == "ltvm"
    guest.os.sync.assert_not_called()


@pytest.mark.parametrize("reaped", [False, True])
def test_the_status_of_a_started_command(tmp_path: Path, reaped: bool) -> None:
    """run.sh, which this was, may have waited for it already."""
    child = subprocess.Popen(["bash", "-c", "exit 1"])
    status = tmp_path / "rc"
    started = guest.Started(child.pid, status)
    if reaped:
        child.wait()
        assert started.wait() == -signal.SIGKILL
        status.write_text("7\n")
        assert guest.Started(child.pid, status).wait(1) == 7
    else:
        assert started.wait(5) == started.poll() == started.returncode == 1
        child.returncode = 1


@guest_side
def test_stopped_as_the_clock_comes_on_beside_a_running_command(
    machine: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The date waits for the end of the command, and then is put right."""
    signals: dict[int, Callable[[int, object], None]] = {}
    monkeypatch.setattr(guest.signal, "signal", signals.__setitem__)
    (tmp_path / "ltvm_timewarp.ko").touch()
    guest.ACTIVE.touch()
    enable = guest.enable

    def stopped(directory: Path, *, running: bool = False) -> None:
        enable(directory, running=running)
        signals[signal.SIGTERM](signal.SIGTERM, None)

    monkeypatch.setattr(guest, "enable", stopped)
    child = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        started = guest.Started(child.pid, tmp_path / "rc")
        rc = guest.supervise(tmp_path, ["sleep"], 60, 60, started)
    finally:
        child.kill()
        child.wait()
    assert rc == 128 + signal.SIGTERM
    machine.assert_called_once()
    assert not guest.STATE.exists() and not guest.ACTIVE.exists()
    stats = json.loads((tmp_path / "timewarp.json").read_text())
    assert (stats["skipped_ns"], stats["wall_ahead_ns"]) == (20, 0)


def test_cancel_before_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_clock: None
) -> None:
    source = tmp_path / "source"
    source.write_text("kvm-clock")
    monkeypatch.setattr(guest, "SOURCE", source)
    monkeypatch.setattr(guest, "PARAMS", tmp_path / "missing")
    monkeypatch.setattr(guest, "ACTIVE", tmp_path / "active")
    monkeypatch.setattr(guest.signal, "signal", Mock())
    monkeypatch.setattr(guest.signal, "set_wakeup_fd", Mock())
    (tmp_path / "ltvm_timewarp.ko").touch()
    (tmp_path / "clock-stop").touch()
    monkeypatch.setattr(guest, "STATE", tmp_path / "state")
    child = Mock()
    child.poll.return_value = child.wait.return_value = 0
    monkeypatch.setattr(guest.subprocess, "Popen", Mock(return_value=child))
    assert guest.supervise(tmp_path, ["true"]) == 0
    assert (tmp_path / "clock-stopped").exists()
    assert not (tmp_path / "timewarp.json").exists()


def test_queue_stop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    jobs = [_job(name, ["1"], 5) for name in ("sanity", "sanityn", "replay")]
    q = _queue(
        tmp_path, jobs, FakeOps({}), timewarp=True, timewarp_shapes=["single"]
    )
    for idx, job in enumerate(jobs[:2]):
        job.state = "running"
        job.vm = f"vm{idx}"
        job.attempts = [{"run_id": job.id}]
    jobs[0].attempts[0]["timewarp_requested"] = True
    jobs[1].shape = "cluster"
    jobs[1].kind = "cluster"
    stop = Mock()
    monkeypatch.setattr(suite_run, "stop_clock", stop)
    q.stop()
    stop.assert_called_once_with("vm0", "sanity")
    assert "clock_stop_requested" not in jobs[1].attempts[0]
    assert q.attempts.launch("vm2", jobs[2]) == queue_base.Outcome(
        "stopped", False
    )
    assert not jobs[2].attempts


@pytest.mark.parametrize("warped", [True, False])
def test_queue_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, warped: bool
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps(
        {"sanity": [{"verdict": "hang", "current": "== sanity test 1: hang"}]}
    )
    stop = Mock(return_value=False)
    monkeypatch.setattr(suite_run, "stop_clock", stop)
    q = _queue(
        tmp_path,
        [job],
        ops,
        max_vms=1,
        timewarp=True,
        timewarp_shapes=["single"] if warped else [],
        job_timeout=0.0001,
    )
    collect = ops.collect

    def after_stop(
        vm: str,
        run_id: str,
        dest: Path,
        terminal: suite_run.RunStatus | None = None,
    ) -> bool:
        if warped:
            stop.assert_called_once_with(vm, run_id)
        else:
            stop.assert_not_called()
        return collect(vm, run_id, dest, terminal=terminal)

    monkeypatch.setattr(ops, "collect", after_stop)
    q.run()
    assert job.attempts[0]["verdict"] == "timeout"
    att = queue_summary.summarize(tmp_path, q.state)["jobs"][0]["attempts"][0]
    assert bool(att.get("cleanup_unconfirmed")) is warped
    assert stop.call_count == int(warped)


def test_shared_disks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timewarp_module, "check_platform", lambda *a: None)
    with pytest.raises(RuntimeError, match="shares its data disks"):
        timewarp.check_guest(VMInfo("vm", "", disks_from="another"))


def test_torn_stats(tmp_path: Path) -> None:
    stats = tmp_path / "timewarp.json"
    for text in ('{"enabled": true}', '{"jumps":', '["skipped_ns"]'):
        stats.write_text(text)
        assert suite_run.summarize(tmp_path)["timewarp"] == {"incomplete": True}


def test_queue_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = tmp_path / "queue"
    queue.mkdir()
    state = queue / queue_base.STATE
    state.write_text(json.dumps({"config": {"timewarp": True}, "jobs": []}))
    args = ltvm.build_parser().parse_args(
        ["suite", "queue", "--resume", str(queue)]
    )
    monkeypatch.setattr(queue_command, "_lock", lambda d: None)
    monkeypatch.setattr(queue_command, "prepare_resume", lambda q: None)
    monkeypatch.setattr(
        queue_command,
        "Queue",
        lambda path, state, ops, as_json: SimpleNamespace(
            cfg=ops.cfg, ops=ops, log=Mock()
        ),
    )
    run = Mock(return_value=0)
    monkeypatch.setattr(queue_command, "_run", run)
    assert queue_command.cmd_suite_queue(args) == 0
    assert run.call_args.args[0].cfg["timewarp"]
    state.write_text(
        json.dumps(
            {
                "config": {
                    "timewarp": True,
                    "timewarp_budget": 60,
                    "timewarp_shapes": ["el9"],
                },
                "jobs": [],
            }
        )
    )
    args.timewarp_budget = 60
    assert queue_command.cmd_suite_queue(args) == 0
    resumed = run.call_args.args[0]
    assert resumed.cfg["timewarp_budget"] == 60
    assert resumed.ops.timewarp_for("el9")
    assert not resumed.ops.timewarp_for("single")
    args.timewarp_budget = 1800
    with pytest.raises(SystemExit):
        queue_command.cmd_suite_queue(args)
    args.timewarp_budget = None
    state.write_text(json.dumps({"config": {}, "jobs": []}))
    args.timewarp = True
    with pytest.raises(SystemExit):
        queue_command.cmd_suite_queue(args)


@pytest.mark.parametrize(
    "bad", ["lapic", "hrtimer_interrupt", ".hres_active", "cpu: 1"]
)
def test_timer_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    monkeypatch.setattr(guest, "Path", lambda p: tmp_path / Path(p).name)
    (tmp_path / "online").write_text("0-1,3\n")
    data = "".join(
        f"cpu: {cpu}\n  .hres_active : 1\nTick Device: mode: 1\n"
        f"Per CPU device: {cpu}\nClock Event Device: lapic-deadline\n"
        " event_handler: hrtimer_interrupt\n"
        for cpu in (0, 1, 3)
    )
    timers = tmp_path / "timer_list"
    timers.write_text(data)
    guest.check_timers()
    timers.write_text(data.replace(bad, "broken", 1))
    with pytest.raises(RuntimeError, match="local timer"):
        guest.check_timers()


@pytest.mark.parametrize("state", ["01", "02", "03"])
def test_socket_appears_between_renewals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    monkeypatch.setattr(guest, "Path", lambda p: tmp_path / Path(p).name)
    monkeypatch.setattr(guest, "PARAMS", tmp_path)
    (tmp_path / "packets").write_text("44")
    guest.renew()
    assert (tmp_path / "grant").read_text() == "44"
    (tmp_path / "tcp").write_text(f"header\n0: 01:22 02:42 {state}\n")
    guest.renew()
    assert (tmp_path / "grant").read_text() == "socket"


@pytest.mark.parametrize(("freq", "tick"), [(1, 10000), (0, 9999)])
def test_non_nominal_rate(
    monkeypatch: pytest.MonkeyPatch, freq: int, tick: int
) -> None:
    tx = SimpleNamespace(freq=freq, tick=tick)
    monkeypatch.setattr(guest, "Timex", lambda: tx)
    monkeypatch.setattr(guest.ctypes, "byref", lambda ptr: ptr)
    monkeypatch.setattr(
        guest.ctypes,
        "CDLL",
        lambda *a, **kw: SimpleNamespace(adjtimex=lambda _: 0),
    )
    with pytest.raises(RuntimeError, match=f"got freq={freq} tick={tick}"):
        guest.check_rate()


def test_collect_same_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])
    dest = tmp_path / "collected"
    stats = dict(
        run_id="first",
        enabled=True,
        jumps=3,
        skipped_ns=100,
        longest_ns=50,
        vetoes=1,
        nudges=1,
        wall_ahead_ns=0,
        overflow=False,
    )

    def transfer(_: Any, run_id: str, stage: Path, *args: Any) -> list[str]:
        logs = stage / "logs" / run_id / "2026-12-18"
        logs.mkdir(parents=True)
        (logs / "results.yml").write_text("dated result\n")
        if run_id == "first":
            (stage / "timewarp-requested").write_text(run_id)
            (stage / "timewarp.json").write_text(json.dumps(stats))
        return ["false"] if run_id == "failed" else ["true"]

    monkeypatch.setattr(suite_run, "rsync_argv", transfer)
    suite_run.collect(t, "first", dest, True, timewarp=True)
    assert suite_run.summarize(dest)["timewarp"] == stats
    with pytest.raises(SystemExit):
        suite_run.collect(t, "plain", dest, True)
    with pytest.raises(SystemExit):
        suite_run.collect(t, "failed", dest, True)
    assert suite_run.summarize(dest)["timewarp"] == stats
    assert len(suite_run._results_files(dest)) == 1
    assert suite_run.learn(dest, {"kind": "single"}) == 0


def test_ordinary_collect_inside_writable_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "readonly-parent"
    dest = parent / "writable-results"
    dest.mkdir(parents=True)
    parent.chmod(0o555)
    t = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])

    def transfer(_: Any, run_id: str, stage: Path, *args: Any) -> list[str]:
        assert stage == dest
        logs = stage / "logs"
        logs.mkdir()
        (logs / "results.yml").write_text("ordinary result\n")
        return ["true"]

    monkeypatch.setattr(suite_run, "rsync_argv", transfer)
    try:
        suite_run.check_dest(dest, "run", False)
        suite_run.collect(t, "run", dest, True)
        assert (
            dest / "logs" / "results.yml"
        ).read_text() == "ordinary result\n"
        assert len(suite_run._results_files(dest)) == 1
        assert sorted(p.name for p in dest.iterdir()) == ["logs"]
    finally:
        parent.chmod(0o755)


def test_legacy_ordinary_recollect_and_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dest = tmp_path / "legacy"
    logs = dest / "logs"
    logs.mkdir(parents=True)
    (logs / "results.yml").write_text("earlier\n")
    t = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])

    def transfer(_: Any, run_id: str, stage: Path, *args: Any) -> list[str]:
        new_logs = stage / "logs"
        new_logs.mkdir(exist_ok=True)
        (new_logs / "results.yml").write_text("updated\n")
        return ["true"]

    monkeypatch.setattr(suite_run, "rsync_argv", transfer)
    suite_run.check_dest(dest, "run", False)
    suite_run.collect(t, "run", dest, True)
    assert (logs / "results.yml").read_text() == "updated\n"
    assert not (dest / "ltvm-run-id").exists()
    suite_run.check_dest(dest, "other", False)
    with pytest.raises(SystemExit):
        suite_run.check_dest(dest, "run", True)
    assert "ordinary results" in capsys.readouterr().err
    (dest / "timewarp-requested").write_text("run\n")
    with pytest.raises(SystemExit):
        suite_run.check_dest(dest, "run", False)
    assert "timewarp results" in capsys.readouterr().err


@pytest.mark.parametrize("terminal_counters", [False, True])
def test_partial_timewarp_recollect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal_counters: bool
) -> None:
    dest = tmp_path / "collected"
    t = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])
    count = 0

    def transfer(_: Any, run_id: str, stage: Path, *args: Any) -> list[str]:
        nonlocal count
        count += 1
        (stage / "timewarp-requested").write_text(run_id)
        (stage / "timewarp.json").write_text(
            json.dumps(
                dict(
                    run_id=run_id,
                    enabled=True,
                    jumps=1,
                    skipped_ns=2,
                    longest_ns=3,
                    vetoes=4,
                    nudges=5,
                    wall_ahead_ns=0,
                    overflow=False,
                )
                if count == 3 and terminal_counters
                else {"run_id": run_id, "enabled": True}
            )
        )
        return ["true"]

    monkeypatch.setattr(suite_run, "rsync_argv", transfer)
    for _ in range(3):
        suite_run.collect(t, "run", dest, True, timewarp=True)
    assert count == 3
    assert (
        suite_run.clock_stats(dest, "run").get("incomplete")
        is not terminal_counters
    )


def test_timewarp_results_refuse_ordinary_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])
    dest = tmp_path / "collected"
    dest.mkdir()
    (dest / "ltvm-run-id").write_text("first\n")
    (dest / "logs").mkdir()
    (dest / "logs" / "results.yml").write_text("original")

    def transfer(_: Any, run_id: str, stage: Path, *args: Any) -> list[str]:
        (stage / "timewarp-requested").write_text(run_id)
        (stage / "timewarp.json").write_text("{}")
        (stage / "logs").mkdir()
        (stage / "logs" / "results.yml").write_text("incoming")
        return ["true"]

    monkeypatch.setattr(suite_run, "rsync_argv", transfer)
    with pytest.raises(SystemExit):
        suite_run.collect(t, "first", dest, True, timewarp=True)
    assert (dest / "logs" / "results.yml").read_text() == "original"


@pytest.mark.parametrize("collected", [True, False])
def test_missing_stats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collected: bool
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps({"sanity": [_pass(["1"])]})
    q = _queue(tmp_path, [job], ops, timewarp=True, max_vms=1)
    transfer = ops.collect

    def copy(
        vm: str,
        run_id: str,
        dest: Path,
        terminal: suite_run.RunStatus | None = None,
    ) -> bool:
        assert transfer(vm, run_id, dest, terminal=terminal)
        return collected

    monkeypatch.setattr(ops, "collect", copy)
    learn = Mock()
    monkeypatch.setattr(suite_run, "learn", learn)
    q.run()
    learn.assert_not_called()
    row = queue_summary.summarize(tmp_path, q.state)["jobs"][0]
    for att in (job.attempts[0], row["attempts"][0]):
        assert att["timewarp_requested"]
        assert att["timewarp"] == {"incomplete": True}


def test_stop_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suite_run, "SUITE_ROOT", str(tmp_path / "runs"))

    def shell(
        node: str, cmd: str, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", cmd], text=True, capture_output=True, **kwargs
        )

    monkeypatch.setattr(suite_run, "_ssh", shell)
    job = _job("sanity", ["1"], 5)
    ops = FakeOps({})
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    job.vm = "tt-q1"
    job.state = "running"
    job.attempts = [{"run_id": "before-timewarp", "timewarp_requested": True}]
    q.stop()
    assert (tmp_path / "runs/before-timewarp/clock-stop").is_file()
    launch = suite_run.launch_command("before-timewarp", {}, timewarp=True)
    assert shell("tt-q1", launch).returncode != 0
    monkeypatch.setattr(
        ops, "status", lambda vm, rid: queue_ops.Ops.status(ops, vm, rid)
    )
    monkeypatch.setattr(
        ops, "_t", lambda vm: suite_run.SuiteTarget(vm, "vm", vm, [vm])
    )
    resumed = suite_queue.Queue(
        tmp_path, read_state(tmp_path / queue_base.STATE), ops
    )
    queue_command.prepare_resume(resumed)
    saved = resumed.jobs()[0]
    assert saved.state == "pending"
    assert not saved.attempts


@pytest.mark.parametrize("clean_stop", [False, True])
def test_reissue_stop_on_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_stop: bool
) -> None:
    job = _job("sanity", ["1"], 5)
    cluster = _job("sanity.cluster", ["2"], 5)
    cluster.shape = "cluster"
    cluster.kind = "cluster"
    ops = FakeOps({"sanity": [_pass(["1"])], "sanity.cluster": [_pass(["2"])]})
    ops.vms.update(["tt-q1", "tt-q-cl1"])
    q = _queue(
        tmp_path, [job, cluster], ops, timewarp=True, timewarp_shapes=["single"]
    )
    assert q.attempts.launch("tt-q1", job) is None
    assert q.attempts.launch("tt-q-cl1", cluster) is None
    path = tmp_path / queue_base.STATE
    calls = []

    def stop(vm: str, rid: str) -> bool:
        saved = json.loads(path.read_text())["jobs"][0]["attempts"][-1]
        assert saved["clock_stop_requested"]
        assert rid == saved["run_id"]
        calls.append(rid)
        return True

    monkeypatch.setattr(suite_run, "stop_clock", stop)
    original_status = ops.status

    def acknowledged(vm: str, rid: str) -> suite_run.RunStatus | None:
        status = original_status(vm, rid)
        if status is not None:
            status.clock_stopped = bool(calls)
        return status

    monkeypatch.setattr(ops, "status", acknowledged)
    if clean_stop:
        q.stop()
    resumed = suite_queue.Queue(tmp_path, read_state(path), ops)
    resumed.sleep = lambda _: None
    queue_command.prepare_resume(resumed)
    adopted, ordinary = resumed.jobs()
    assert adopted.state == ordinary.state == "running"
    assert "clock_stop_requested" not in ordinary.attempts[0]
    assert resumed.attempts.follow("tt-q-cl1", ordinary).verdict == "done"
    resumed.attempts.follow("tt-q1", adopted)
    assert calls == [adopted.attempts[0]["run_id"]] * (1 + int(clean_stop))
    assert adopted.attempts[0]["verdict"] == "done"


def test_restore_after_stop_ack_reissues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps({"sanity": [_pass(["1"])]})
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    stops = Mock(return_value=True)
    monkeypatch.setattr(suite_run, "stop_clock", stops)
    q.stop()
    resumed = suite_queue.Queue(
        tmp_path, read_state(tmp_path / queue_base.STATE), ops
    )
    resumed.sleep = lambda _: None
    statuses = iter(
        [
            suite_run.RunStatus("r", "running"),
            suite_run.RunStatus("r", "running", clock_stopped=True),
            suite_run.RunStatus("r", "running", clock_stopped=False),
            suite_run.RunStatus("r", "done", rc=0, clock_stopped=True),
            suite_run.RunStatus("r", "done", rc=0, clock_stopped=True),
        ]
    )
    monkeypatch.setattr(ops, "status", lambda vm, rid: next(statuses))
    queue_command.prepare_resume(resumed)
    outcome = resumed.attempts.follow("tt-q1", resumed.jobs()[0])
    assert outcome.verdict == "done"
    assert stops.call_count == 3


def test_failed_cleanup_on_resume_keeps_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps(
        {"sanity": [{**_pass(["1"]), "rc": 125, "clock_stopped": False}]}
    )
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    monkeypatch.setattr(suite_run, "stop_clock", lambda vm, rid: False)
    q.stop()
    resumed = suite_queue.Queue(
        tmp_path, read_state(tmp_path / queue_base.STATE), ops
    )
    resumed.sleep = lambda _: None
    queue_command.prepare_resume(resumed)
    outcome = resumed.attempts.follow("tt-q1", resumed.jobs()[0])
    attempt = resumed.jobs()[0].attempts[0]
    assert outcome.rebuild
    assert attempt["cleanup_unconfirmed"]
    assert attempt["verdict"] == "cleanup-failed"
    assert attempt["counts"]["PASS"] == 1
    assert suite_run._results_files(tmp_path / attempt["dest"])


def test_unsaved_stop_is_reported_and_adoption_stops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps({"sanity": [_pass(["1"])]})
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    real_replace = os.replace

    def full(src: object, dst: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", full)
    stops = Mock(return_value=True)
    monkeypatch.setattr(suite_run, "stop_clock", stops)
    q.stop()
    assert "stop intent was not saved" in capsys.readouterr().err
    monkeypatch.setattr(os, "replace", real_replace)
    resumed = suite_queue.Queue(
        tmp_path, read_state(tmp_path / queue_base.STATE), ops
    )
    monkeypatch.setattr(os, "replace", full)
    queue_command.prepare_resume(resumed)
    assert (
        "adopted timewarp stop intent was not saved" in capsys.readouterr().err
    )
    monkeypatch.setattr(os, "replace", real_replace)
    assert resumed.jobs()[0].attempts[0]["clock_stop_requested"]


def test_broadcast_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(guest, "Path", lambda p: tmp_path / Path(p).name)
    (tmp_path / "online").write_text("0-1\n")
    (tmp_path / "timer_list").write_text(
        "tick_broadcast_oneshot_mask: 00000000,00000002\n"
    )
    with pytest.raises(RuntimeError, match="broadcast"):
        guest.check_timers()


@guest_side
def test_ibt_error(
    tmp_path: Path, machine: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def enforcing(op: str, *args: str) -> str:
        if op == "insmod":
            raise subprocess.CalledProcessError(1, op)
        assert op == "dmesg"
        return (
            "[   10.0] ltvm_timewarp: kernel IBT is enabled, boot with ibt=off"
        )

    monkeypatch.setattr(guest, "command", enforcing)
    with pytest.raises(RuntimeError, match="requires kernel IBT off"):
        guest.enable(tmp_path)
    guest.reset_clock()
    assert not guest.STATE.exists()
    machine.assert_not_called()


def test_done_is_not_stop_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suite_run, "SUITE_ROOT", str(tmp_path))
    run = tmp_path / "run"
    run.mkdir()
    (run / "started").write_text("1")
    (run / "done").write_text("rc=125")

    def shell(
        node: str, cmd: str, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", "sleep() { :; }\n" + cmd],
            text=True,
            capture_output=True,
            **kwargs,
        )

    monkeypatch.setattr(suite_run, "_ssh", shell)
    assert not suite_run.stop_clock("vm", "run")
    (run / "clock-stopped").touch()
    assert suite_run.stop_clock("vm", "run")


def test_status_probe_reports_stop_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "stopped=0" in suite_run.probe_script("run", timewarp=True)
    assert (
        "$("
        not in suite_run.probe_script("run", timewarp=True)
        .split("stopped=0", 1)[1]
        .split("done", 1)[0]
        .split("printf 'run", 1)[0]
    )
    monkeypatch.setattr(suite_run, "SUITE_ROOT", str(tmp_path))
    run = tmp_path / "run"
    run.mkdir()
    (run / "started").write_text("1")

    def stopped() -> bool:
        result = subprocess.run(
            ["bash", "-c", suite_run.probe_script("run", timewarp=True)],
            capture_output=True,
            text=True,
            check=True,
        )
        return suite_run.parse_probe(result.stdout)[2][0]["clock_stopped"]

    assert not stopped()
    (run / "clock-stopped").touch()
    assert stopped()


def test_ordinary_stop_save_failure_has_no_clock_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    q = _queue(
        tmp_path, [_job("sanity", ["1"], 5)], FakeOps({}), timewarp=False
    )

    def full(src: object, dst: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", full)
    q.stop()
    assert "timewarp stop intent" not in capsys.readouterr().err


def test_timing_import_skips_timewarp_ancestors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "runs"
    ordinary = root / "plain" / "logs"
    warped = root / "clock" / "logs"
    ordinary.mkdir(parents=True)
    warped.mkdir(parents=True)
    (ordinary / "results.yml").write_text("ordinary")
    (warped / "results.yml").write_text("warped")
    (warped.parent / "timewarp-requested").write_text("run")
    (warped / suite_run.RESULT_CLOCK_MARKER).write_text("run")
    store = Mock()
    store.path = tmp_path / "timings.json"
    store.record.return_value = 1
    store.load.return_value = {"fstypes": {"ldiskfs": {}}}
    monkeypatch.setattr(suite_plan, "TimingStore", lambda: store)
    monkeypatch.setattr(suite_run, "read_results", lambda p: [p.read_text()])
    args = SimpleNamespace(
        import_dirs=[str(root)], fs="ldiskfs", shape="", suites=[], json=True
    )
    assert suite_timings.cmd_suite_timings(args) == 0
    store.record.assert_called_once_with("ldiskfs", ["ordinary"])
    output = json.loads(capsys.readouterr().out)
    assert output["added"] == 1
    assert output["skipped_timewarp"] == 1
    assert suite_timings._import_results(warped)[1] == 1
    assert suite_timings._import_results(warped.parent)[1] == 1
    monkeypatch.chdir(warped)
    assert suite_timings._import_results(Path("."))[1] == 1
    monkeypatch.chdir(warped.parent)
    paths, skipped = suite_timings._import_results(Path("../plain"))
    assert skipped == 0 and len(paths) == 1


@pytest.mark.parametrize(
    ("done", "stopped"),
    [(None, False), ("rc=0", False), ("rc=1", True)],
)
def test_terminal_collection_rejects_restored_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    done: str | None,
    stopped: bool,
) -> None:
    target = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])
    dest = tmp_path / "results"

    def transfer(*args: Any, **kw: Any) -> SimpleNamespace:
        stage = Path(args[0][-1])
        (stage / "logs").mkdir()
        (stage / "logs" / "results.yml").write_text("old pass")
        if done is not None:
            (stage / "done").write_text(done + "\n")
        if stopped:
            (stage / "clock-stopped").touch()
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(
        suite_run, "rsync_argv", lambda *a: ["rsync", str(a[2])]
    )
    monkeypatch.setattr(suite_run.subprocess, "run", transfer)
    terminal = suite_run.RunStatus("run", "done", rc=0, clock_stopped=True)
    with pytest.raises(suite_run.TerminalChanged):
        suite_run.collect(
            target,
            "run",
            dest,
            debug_logs=True,
            terminal=terminal,
            timewarp=True,
        )
    assert list(dest.iterdir()) == []


def test_fresh_stop_ack_clears_cleanup_flag(tmp_path: Path) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps({"sanity": [_pass(["1"])]})
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    job.attempts[0]["cleanup_unconfirmed"] = True
    assert q.attempts.follow("tt-q1", job).verdict == "done"
    assert not job.attempts[0].get("cleanup_unconfirmed")


def test_restore_during_collection_restarts_follow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps({"sanity": [_pass(["1"])]})
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    collect = ops.collect
    tries = 0

    def changing(
        vm: str,
        run_id: str,
        dest: Path,
        terminal: suite_run.RunStatus | None = None,
    ) -> bool:
        nonlocal tries
        tries += 1
        if tries == 1:
            raise suite_run.TerminalChanged(run_id)
        return collect(vm, run_id, dest, terminal=terminal)

    monkeypatch.setattr(ops, "collect", changing)
    stop = Mock(return_value=True)
    monkeypatch.setattr(suite_run, "stop_clock", stop)
    q.sleep = lambda _: None
    outcome = q.attempts.follow("tt-q1", job)
    assert outcome.verdict == "done"
    assert tries == 2
    stop.assert_called_once()
    assert job.attempts[0]["dest"]


def test_terminal_restore_uses_dead_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job("sanity", ["1", "2", "3"], 5)
    ops = FakeOps(
        {"sanity": [{"verdict": "done", "results": [("1", "PASS", 1)]}]}
    )
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    statuses = iter(
        [
            suite_run.RunStatus(
                "r",
                "done",
                rc=0,
                current="== sanity test 3:",
                clock_stopped=True,
            ),
            suite_run.RunStatus("r", "died", current="== sanity test 1:"),
        ]
    )
    monkeypatch.setattr(ops, "status", lambda vm, rid: next(statuses))
    outcome = q.attempts.follow("tt-q1", job)
    att = job.attempts[0]
    assert outcome.verdict == "died" and outcome.rebuild
    assert att["rc"] is None
    assert att["cleanup_unconfirmed"]
    assert job.only == ["2", "3"]


def test_terminal_restore_then_timeout_uses_new_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job("sanity", ["1", "2", "3"], 5)
    ops = FakeOps(
        {"sanity": [{"verdict": "done", "results": [("1", "PASS", 1)]}]}
    )
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    att = job.attempts[0]
    moment = [1000.0]
    att["started"] = moment[0]
    q.attempts.job_timeout = lambda _: 5
    monkeypatch.setattr(queue_base, "now", lambda: moment[0])
    statuses = iter(
        [
            suite_run.RunStatus(
                "r",
                "done",
                rc=0,
                current="== sanity test 3:",
                clock_stopped=True,
            ),
            suite_run.RunStatus("r", "running", current="== sanity test 1:"),
            suite_run.RunStatus(
                "r", "running", current="== sanity test 2:", clock_stopped=True
            ),
        ]
    )
    monkeypatch.setattr(ops, "status", lambda vm, rid: next(statuses))
    waits = [0]

    def wait(vm: str, rid: str, seconds: int) -> None:
        waits[0] += 1
        if waits[0] == 2:
            moment[0] += 6

    monkeypatch.setattr(ops, "wait", wait)
    monkeypatch.setattr(suite_run, "stop_clock", lambda vm, rid: True)
    outcome = q.attempts.follow("tt-q1", job)
    assert outcome.verdict == "timeout" and outcome.rebuild
    assert job.only == ["3"]


def test_terminal_verification_has_job_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps({"sanity": [_pass(["1"])]})
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    att = job.attempts[0]
    moment = [1000.0]
    att["started"] = moment[0]
    q.attempts.job_timeout = lambda _: 5
    monkeypatch.setattr(queue_base, "now", lambda: moment[0])
    q.sleep = lambda _: moment.__setitem__(0, moment[0] + 3)
    monkeypatch.setattr(
        vm_claim,
        "deploy_lock",
        lambda *a, **kw: (_ for _ in ()).throw(
            vm_claim.DeployInProgress("held")
        ),
    )
    collect = Mock(side_effect=AssertionError("unverified collection"))
    monkeypatch.setattr(ops, "collect", collect)
    outcome = q.attempts.follow("tt-q1", job)
    assert outcome.verdict == "verification-failed" and outcome.rebuild
    assert att["clock_stop_requested"] and att["cleanup_unconfirmed"]
    assert att.get("dest") is None
    collect.assert_not_called()


def test_failed_recollection_on_resume_ignores_old_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps(
        {
            "sanity": [
                _pass(["1"]),
                {
                    "verdict": "done",
                    "results": [("1", "FAIL", 2)],
                    "rc": 1,
                },
            ]
        }
    )
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    first = job.attempts[0]["run_id"]
    assert ops.collect("tt-q1", first, q.collector.dest(job, 1))
    q.drop_attempt(job)
    resumed = suite_queue.Queue(
        tmp_path, read_state(tmp_path / queue_base.STATE), ops
    )
    resumed.sleep = lambda _: None
    resumed_job = resumed.jobs()[0]
    assert resumed.attempts.launch("tt-q1", resumed_job) is None
    second = resumed_job.attempts[0]["run_id"]
    if second == first:
        resumed_job.attempts[0]["run_id"] = second + ".new"
        ops.runs[second + ".new"] = ops.runs.pop(second)
    monkeypatch.setattr(ops, "collect", lambda *a, **kw: False)
    outcome = resumed.collector.finish_attempt(
        "tt-q1",
        resumed_job,
        "done",
        suite_run.RunStatus(second, "done", rc=1),
        None,
    )
    assert outcome.verdict == "collection-failed"
    assert resumed_job.attempts[0].get("dest") is None
    assert resumed_job.attempts[0]["collection_error"]
    assert queue_summary.job_results(tmp_path, resumed_job) == {}
    diagnostic = resumed_job.attempts[0]["diagnostics"]
    summary = queue_summary.summarize(tmp_path, resumed.state)
    assert summary["jobs"][0]["attempts"][0]["dir"] == diagnostic


@pytest.mark.parametrize("when", ["during_stop", "after_rollback"])
def test_reboot_during_stop_preserves_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps({"sanity": [_pass(["1"])]})
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    monkeypatch.setattr(suite_run, "stop_clock", lambda vm, rid: False)
    q.stop()
    resumed = suite_queue.Queue(
        tmp_path, read_state(tmp_path / queue_base.STATE), ops
    )
    resumed.sleep = lambda _: None
    rid = resumed.jobs()[0].attempts[0]["run_id"]
    reboot = suite_run.RunStatus(
        rid, "done", rc=0, rebooted=["tt-q1"], clock_stopped=False
    )
    if when == "during_stop":
        statuses = iter([reboot])
    else:
        statuses = iter(
            [
                suite_run.RunStatus(rid, "running", clock_stopped=True),
                reboot,
            ]
        )
    monkeypatch.setattr(ops, "status", lambda vm, rid: next(statuses))
    outcome = resumed.attempts.follow("tt-q1", resumed.jobs()[0])
    att = resumed.jobs()[0].attempts[0]
    assert outcome.verdict == "crash"
    assert att["cleanup_unconfirmed"]
    assert att["rebooted"] == ["tt-q1"]
    assert ("save_crash", "tt-q1") in ops.calls


def test_start_serializes_on_vm_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(
        vm_claim, "deploy_lock_path", lambda vm: tmp_path / "lock"
    )

    def held(*args: Any, **kw: Any) -> None:
        entered.set()
        assert release.wait(5)

    target = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])
    worker = threading.Thread(
        target=suite_run._locked(held),
        args=(target, "a", "sanity", suite_run.RunOptions(timewarp=True)),
    )
    worker.start()
    assert entered.wait(5)
    try:
        with pytest.raises(vm_claim.DeployInProgress):
            suite_run.start(
                target, "b", "sanity", suite_run.RunOptions(timewarp=True)
            )
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()


def test_timewarp_start_requires_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        vm_claim, "deploy_lock_path", lambda vm: tmp_path / "missing" / "lock"
    )
    entered = Mock()
    start = suite_run._locked(entered)
    target = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])
    with pytest.raises(vm_claim.ClaimError, match="cannot reserve"):
        start(target, "warped", "sanity", suite_run.RunOptions(timewarp=True))
    entered.assert_not_called()
    start(target, "ordinary", "sanity", suite_run.RunOptions())
    entered.assert_called_once()


def test_timewarp_admission_precedes_guest_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])
    vm = suite_run.VMInfo(
        "vm", "10.0.0.9", mdt_disks=1, ost_disks=2, disk_size=1024
    )
    monkeypatch.setattr(suite_run.VMInfo, "load", lambda name: vm)
    monkeypatch.setattr(vm_commands, "_os_family_for_vm", lambda *args: "rhel")
    monkeypatch.setattr(timewarp, "check_guest", lambda machine: None)
    monkeypatch.setattr(
        suite_run,
        "boot_ids",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("busy")),
    )
    changed = Mock(side_effect=AssertionError("configuration before admission"))

    def ssh(node: str, command: str, **kw: Any) -> Any:
        """Reading the setting changes nothing."""
        if command != real_nids.READ:
            changed()
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(suite_run, "_ssh", ssh)
    monkeypatch.setattr(suite_run, "_ensure_layout", changed)
    with pytest.raises(RuntimeError, match="busy"):
        suite_run.start.__wrapped__(
            target, "run", "sanity", suite_run.RunOptions(timewarp=True)
        )  # type: ignore[attr-defined]
    changed.assert_not_called()


def test_timewarp_writes_a_vms_own_lnet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: with a fetched image's stock cfg/local.sh it mounted
    over tcp, which the VM's LNet does not have."""
    vm = suite_run.VMInfo(
        "vm", "10.0.0.9", mdt_disks=1, ost_disks=2, shmrdma="auto"
    )
    monkeypatch.setattr(suite_run.VMInfo, "load", lambda name: vm)
    monkeypatch.setattr(vm_commands, "_os_family_for_vm", lambda *args: "rhel")
    monkeypatch.setattr(timewarp, "check_guest", lambda machine: None)
    monkeypatch.setattr(timewarp, "payload", lambda machine, script: script)
    said = (
        f"{deploy._FILE_ASKED}\n\n{deploy._LNET_ASKED}\n"
        "o2ib0(eth0)\n--\n2: eth0    inet 10.0.0.9/24 scope global\n"
    )
    scripts = []

    def ssh(node: str, command: str, *a: Any, **kw: Any) -> Any:
        scripts.append(kw.get("stdin") or "")
        out = said if "lnet.conf" in command else "boot\n"
        return subprocess.CompletedProcess([], 0, out, "")

    monkeypatch.setattr(suite_run, "_ssh", ssh)
    monkeypatch.setattr(deploy, "run_ssh", ssh)
    suite_run.start.__wrapped__(
        suite_run.SuiteTarget("vm", "vm", "vm", ["vm"]),
        "sanity-20260101-000000",
        "sanity",
        suite_run.RunOptions(timewarp=True),
    )  # type: ignore[attr-defined]
    assert not any(scripts[:-1])
    lock = scripts[-1].index("flock")
    disks = scripts[-1].index("MDSDEV1=/dev/vdb")
    assert lock < disks < scripts[-1].index("MGSNID=10.0.0.9@o2ib\n")


@guest_side
@pytest.mark.parametrize("timewarp", [True, False])
def test_launch_refuses_live_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timewarp: bool
) -> None:
    for module in (suite_run, suite_active):
        monkeypatch.setattr(module, "SUITE_ROOT", str(tmp_path))
    old = tmp_path / "old"
    old.mkdir()
    script = old / "run.sh"
    script.write_text("sleep 10\n")
    child = subprocess.Popen(["bash", str(script)])
    try:
        (old / "pid").write_text(f"{child.pid}\n")
        cmd = suite_run.launch_command("new", timewarp=timewarp)
        result = subprocess.run(
            ["bash", "-c", cmd],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert result.returncode == 125
        assert "a suite is running on this VM: old" in result.stderr
        assert not (tmp_path / "new").exists()
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_adopted_failure_after_deadline_is_collected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps(
        {
            "sanity": [
                {"verdict": "done", "results": [("1", "FAIL", 1)], "rc": 1}
            ]
        }
    )
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    job.attempts[0]["started"] = 1000
    stop = Mock(return_value=True)
    monkeypatch.setattr(suite_run, "stop_clock", stop)
    q.stop()
    resumed = suite_queue.Queue(
        tmp_path, read_state(tmp_path / queue_base.STATE), ops
    )
    queue_command.prepare_resume(resumed)
    resumed.attempts.job_timeout = lambda _: 60
    monkeypatch.setattr(queue_base, "now", lambda: 1061)
    adopted = resumed.jobs()[0]
    outcome = resumed.attempts.follow("tt-q1", adopted)
    att = adopted.attempts[0]
    assert outcome.verdict == "done"
    assert att["rc"] == 1 and att["counts"]["FAIL"] == 1
    assert att.get("dest") and att.get("collection_error") is None
    assert queue_summary.job_results(tmp_path, adopted)["1"]["status"] == "FAIL"
    assert stop.call_count >= 1


def test_adopted_running_after_deadline_collects_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job("sanity", ["1", "2"], 5)
    ops = FakeOps(
        {"sanity": [{"verdict": "running", "results": [("1", "PASS", 1)]}]}
    )
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    job.attempts[0]["started"] = 1000
    monkeypatch.setattr(suite_run, "stop_clock", Mock(return_value=True))
    q.stop()
    resumed = suite_queue.Queue(
        tmp_path, read_state(tmp_path / queue_base.STATE), ops
    )
    monkeypatch.setattr(
        ops,
        "status",
        lambda vm, rid: suite_run.RunStatus(
            rid, "running", current="== sanity test 2:", clock_stopped=True
        ),
    )
    queue_command.prepare_resume(resumed)
    resumed.attempts.job_timeout = lambda _: 60
    monkeypatch.setattr(queue_base, "now", lambda: 1061)
    adopted = resumed.jobs()[0]
    outcome = resumed.attempts.follow("tt-q1", adopted)
    att = adopted.attempts[0]
    assert outcome.verdict == "timeout"
    assert att["counts"]["PASS"] == 1 and att.get("dest")


def test_detached_timewarp_collect_infers_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])
    monkeypatch.setattr(suite_run, "resolve_target", lambda _: target)
    monkeypatch.setattr(suite_run.vm_claim, "require_all", lambda *a: None)
    monkeypatch.setattr(suite_run, "_require_up", lambda *a: None)
    monkeypatch.setattr(suite_run, "start", Mock())
    warp = SimpleNamespace(asked=True)
    monkeypatch.setattr(suite_run, "_run_warped", lambda *a: warp)
    assert suite_run.cmd_suite_run(_run_args(timewarp=True)) == 0
    output = capsys.readouterr()
    run_id = output.out.strip()
    assert suite_run.is_timewarp_run_id(run_id)
    assert f"ltvm suite collect vm {run_id} --timewarp" in output.err

    status = suite_run.RunStatus(run_id, "done", rc=0, clock_stopped=True)
    query = Mock(return_value=[status])
    copy = Mock(return_value=None)
    preflight = Mock()
    monkeypatch.setattr(suite_run, "query", query)
    monkeypatch.setattr(suite_run, "collect", copy)
    monkeypatch.setattr(suite_run, "check_dest", preflight)
    monkeypatch.setattr(suite_run.run_record, "write", Mock())
    monkeypatch.setattr(
        suite_run,
        "summarize",
        lambda dest, timewarp: {
            "counts": {},
            "failures": [],
            "unfinished": [],
        },
    )
    args = SimpleNamespace(
        target="vm",
        run_id=run_id,
        results_dir=str(tmp_path / "results"),
        debug_logs=False,
        json=True,
        timewarp=False,
    )
    assert suite_run.cmd_suite_collect(args) == 0
    query.assert_called_once_with(target, run_id, timewarp=True)
    preflight.assert_called_once_with(tmp_path / "results", run_id, True)
    assert copy.call_args.kwargs["timewarp"] is True
    assert json.loads(capsys.readouterr().out)["status"]["clock_stopped"]


def test_ownerless_timewarp_recollection_checks_all_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])
    run_id = "sanity-20261218-120000-timewarp"
    dest = tmp_path / "results"
    existing = dest / "logs" / "new"
    existing.mkdir(parents=True)
    (dest / "timewarp-requested").write_text(run_id)
    (existing / "results.yml").write_text("partial")

    def transfer(_: Any, rid: str, stage: Path, *args: Any) -> list[str]:
        logs = stage / "logs" / "new"
        logs.mkdir(parents=True)
        (logs / "results.yml").write_text("complete")
        (stage / "timewarp-requested").write_text(rid)
        return ["true"]

    monkeypatch.setattr(suite_run, "rsync_argv", transfer)
    suite_run.collect(target, run_id, dest, True, timewarp=True)
    assert (dest / "ltvm-run-id").read_text().strip() == run_id
    assert (existing / suite_run.RESULT_CLOCK_MARKER).is_file()
    (dest / "ltvm-run-id").unlink()
    old = dest / "logs" / "old"
    old.mkdir()
    (old / "results.yml").write_text("old failure")
    with pytest.raises(SystemExit):
        suite_run.collect(target, run_id, dest, True, timewarp=True)
    assert "results missing" in capsys.readouterr().err
    assert (old / "results.yml").read_text() == "old failure"


def test_timewarp_record_skips_prior_attempt_without_destination(
    tmp_path: Path,
) -> None:
    job = _job("sanity", ["1"], 5)
    job.attempts.append({"n": 1, "run_id": "discarded"})
    record = {"env": {"SHARED_KEY": "same"}}
    ops = FakeOps({"sanity": [{**_pass(["1"]), "record": record}]})
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    assert q.attempts.follow("tt-q1", job).verdict == "done"
    dest = tmp_path / job.attempts[-1]["dest"]
    assert json.loads((dest / "inputs.json").read_text()) == record


def test_ordinary_summary_ignores_stray_clock_stats(tmp_path: Path) -> None:
    (tmp_path / "timewarp.json").write_text("{}")
    assert "timewarp" not in suite_run.summarize(tmp_path, timewarp=False)
    assert "clock_stopped" not in suite_run.status_json(
        suite_run.RunStatus("ordinary", "done", rc=0)
    )


@guest_side
def test_active_marker_clears_after_reset_and_cleanup(
    tmp_path: Path, machine: Mock
) -> None:
    guest.ACTIVE.touch()
    guest.reset_clock()
    assert not guest.ACTIVE.exists()
    guest.ACTIVE.touch()
    guest.reset_clock(keep_active=True)
    assert guest.ACTIVE.exists()
    guest.enable(tmp_path)
    guest.cleanup(tmp_path)
    assert not guest.ACTIVE.exists()


@guest_side
@pytest.mark.parametrize("before_state", [False, True])
def test_active_marker_clears_on_setup_exit(
    tmp_path: Path,
    machine: Mock,
    monkeypatch: pytest.MonkeyPatch,
    before_state: bool,
) -> None:
    guest.ACTIVE.touch()
    (tmp_path / "ltvm_timewarp.ko").touch()
    if before_state:
        monkeypatch.setattr(
            guest, "check_timers", Mock(side_effect=RuntimeError("setup"))
        )
        with pytest.raises(RuntimeError, match="setup"):
            guest.supervise(tmp_path, ["true"])
    else:
        (tmp_path / "clock-stop").touch()
        child = Mock(pid=123)
        child.poll.return_value = 0
        child.wait.return_value = 0
        monkeypatch.setattr(guest.subprocess, "Popen", Mock(return_value=child))
        assert guest.supervise(tmp_path, ["true"]) == 0
    assert not guest.ACTIVE.exists()
    assert (tmp_path / "clock-stopped").exists()


@pytest.mark.parametrize("stale_state", [False, True])
def test_guest_booted_on_the_tsc_moves_to_kvm_clock(
    machine: Mock, stale_state: bool
) -> None:
    """ltvm boots guests on the TSC where the host's is stable ([host]
    clock); the module's clock needs kvm-clock under it."""
    guest.SOURCE.write_text("tsc")
    if stale_state:
        guest.save(guest.STATE, guest.initial_state())
    guest.reset_clock()
    assert guest.SOURCE.read_text() == "kvm-clock"


def test_reset_clears_safe_marker_after_clock_source_error(
    machine: Mock,
) -> None:
    guest.SOURCE.write_text("hpet")
    guest.ACTIVE.touch()
    with pytest.raises(RuntimeError, match="kvm-clock"):
        guest.reset_clock()
    assert not guest.ACTIVE.exists()
    guest.ACTIVE.touch()
    with pytest.raises(RuntimeError, match="kvm-clock"):
        guest.reset_clock(keep_active=True)
    assert guest.ACTIVE.exists()


def test_ordinary_queue_rejects_timewarp_result_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps({"sanity": [{"verdict": "done", "rc": 1}]})
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=False)
    assert q.attempts.launch("tt-q1", job) is None
    dest = q.collector.dest(job, 1)
    (dest / "logs").mkdir(parents=True)
    old = results_yml("sanity", [("1", "PASS", 103)], "old")
    (dest / "logs" / "results.yml").write_text(old)
    (dest / "timewarp-requested").write_text("other-timewarp\n")
    monkeypatch.setattr(
        ops,
        "collect",
        lambda vm, rid, where: queue_ops.Ops.collect(ops, vm, rid, where),
    )
    record = Mock(side_effect=AssertionError("rejected destination recorded"))
    copy = Mock(side_effect=AssertionError("rejected destination copied"))
    learn = Mock(side_effect=AssertionError("rejected destination learned"))
    monkeypatch.setattr(ops, "record", record)
    monkeypatch.setattr(suite_run, "rsync_argv", copy)
    monkeypatch.setattr(suite_run, "learn", learn)
    status = suite_run.RunStatus(job.attempts[0]["run_id"], "done", rc=1)
    outcome = q.collector.finish_attempt("tt-q1", job, "done", status, None)
    att = job.attempts[0]
    assert outcome.verdict == "collection-rejected" and outcome.rebuild
    assert job.state == "failed" and att.get("dest") is None
    assert att["rc"] == 1 and att["uncollected_failure"]
    assert (dest / "logs" / "results.yml").read_text() == old
    assert not (dest / "inputs.json").exists()
    copy.assert_not_called()
    record.assert_not_called()
    learn.assert_not_called()
    summary = queue_summary.summarize(tmp_path, q.state)
    assert summary["jobs"][0]["result"] != "pass"
    # Its console alone, in a directory of its own.
    kept = tmp_path / summary["jobs"][0]["attempts"][0]["dir"]
    assert kept != dest and not list(kept.rglob("results.yml"))
    assert status.run_id in summary["failures"][0]["name"]
    assert "rc=1" in summary["failures"][0]["error"]


@pytest.mark.parametrize("acknowledged", [False, True])
def test_cleanup_failure_ends_a_suite_run_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, acknowledged: bool
) -> None:
    job = _job("sanity", ["1"], 5)
    job.tests = None
    job.only = None
    ops = FakeOps(
        {
            "sanity": [
                {"verdict": "done", "rc": 125, "results": [("1", "FAIL", 1)]}
            ]
        }
    )
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    first = job.attempts[0]
    status = suite_run.RunStatus(
        first["run_id"], "done", rc=125, clock_stopped=acknowledged
    )
    if acknowledged:
        assert q.attempts.follow("tt-q1", job).rebuild
    else:
        assert q.collector.finish_attempt(
            "tt-q1", job, "cleanup-failed", status, None
        ).rebuild
    assert first["verdict"] == "cleanup-failed"
    assert first["counts"]["FAIL"] == 1
    assert job.state == "failed"
    rows = queue_summary.job_results(tmp_path, job)
    assert rows["1"]["status"] == "FAIL"
    summary = queue_summary.summarize(tmp_path, q.state)
    assert summary["jobs"][0]["result"] == "cleanup-failed"
    assert summary["suites"][0]["fail"] == 1


def test_cleanup_failure_leaves_only_what_did_not_start(
    tmp_path: Path,
) -> None:
    job = _job("sanity", ["1", "2", "3", "4"], 5)
    ops = FakeOps(
        {
            "sanity": [
                {
                    "verdict": "done",
                    "rc": 125,
                    "results": [("1", "FAIL", 1), ("2", "PASS", 1)],
                    "unfinished": "3",
                }
            ]
        }
    )
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    status = suite_run.RunStatus(job.attempts[0]["run_id"], "done", rc=125)
    assert q.collector.finish_attempt(
        "tt-q1", job, "cleanup-failed", status, None
    ).rebuild
    assert job.only == ["4"] and job.attempts[0]["interrupted"] == "3"


def test_terminal_verification_recovers_after_execution_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps(
        {
            "sanity": [
                {"verdict": "done", "rc": 1, "results": [("1", "FAIL", 1)]}
            ]
        }
    )
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    att = job.attempts[0]
    att["started"] = 1000
    att["clock_stop_requested"] = True
    q.attempts.job_timeout = lambda _: 60
    moment = [1061.0]
    monkeypatch.setattr(queue_base, "now", lambda: moment[0])
    q.sleep = lambda seconds: moment.__setitem__(0, moment[0] + seconds)
    monkeypatch.setattr(suite_run, "stop_clock", lambda *a: True)
    lock = vm_claim.deploy_lock
    calls = [0]

    def intermittent(*args: Any, **kwargs: Any):
        calls[0] += 1
        if calls[0] == 1:
            raise vm_claim.DeployInProgress("temporary")
        return contextlib.nullcontext()

    monkeypatch.setattr(vm_claim, "deploy_lock", intermittent)
    outcome = q.attempts.follow("tt-q1", job)
    assert calls[0] == 2 and outcome.verdict == "done"
    assert att["rc"] == 1 and att["counts"]["FAIL"] == 1
    assert (
        queue_summary.summarize(tmp_path, q.state)["jobs"][0]["result"]
        == "fail"
    )
    monkeypatch.setattr(vm_claim, "deploy_lock", lock)


@pytest.mark.parametrize("verification", [False, True])
def test_uncollected_failed_terminal_run_stays_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verification: bool
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps({"sanity": [{"verdict": "done", "rc": 1}]})
    ops.vms.add("tt-q1")
    q = _queue(tmp_path, [job], ops, timewarp=True)
    assert q.attempts.launch("tt-q1", job) is None
    rid = job.attempts[0]["run_id"]
    if verification:
        moment = [1000.0]
        job.attempts[0]["started"] = moment[0]
        monkeypatch.setattr(queue_base, "now", lambda: moment[0])
        q.sleep = lambda seconds: moment.__setitem__(0, moment[0] + seconds)
        monkeypatch.setattr(
            vm_claim,
            "deploy_lock",
            lambda *a, **kw: (_ for _ in ()).throw(
                vm_claim.DeployInProgress("held")
            ),
        )
        outcome = q.attempts.follow("tt-q1", job)
        assert outcome.verdict == "verification-failed"
    else:
        collect = Mock(return_value=False)
        monkeypatch.setattr(ops, "collect", collect)
        outcome = q.attempts.follow("tt-q1", job)
        assert outcome.verdict == "collection-failed"
        assert collect.call_count == 3
    att = job.attempts[0]
    assert job.state == "failed" and att["uncollected_failure"]
    assert att["rc"] == 1 and att["run_id"] == rid
    summary = queue_summary.summarize(tmp_path, q.state)
    assert summary["jobs"][0]["result"] == "fail"
    assert rid in summary["failures"][0]["name"]
    assert "rc=1" in summary["failures"][0]["error"]


def test_ordinary_wait_checks_marker_at_copy_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])
    dest = tmp_path / "results"
    dest.mkdir()
    monkeypatch.setattr(suite_run, "resolve_target", lambda _: target)
    monkeypatch.setattr(suite_run.vm_claim, "require_all", lambda *a: None)
    monkeypatch.setattr(suite_run, "_require_up", lambda *a: None)
    monkeypatch.setattr(suite_run, "start", lambda *a, **kw: None)

    def query(t: suite_run.SuiteTarget, rid: str | None = None, **kw: Any):
        if rid is None:
            return []
        (dest / "timewarp-requested").write_text("other-timewarp\n")
        return [suite_run.RunStatus(rid, "done", rc=0)]

    monkeypatch.setattr(suite_run, "query", query)
    copy = Mock(side_effect=AssertionError("copied into timewarp results"))
    monkeypatch.setattr(suite_run, "rsync_argv", copy)
    with pytest.raises(suite_run.CollectionRejected):
        suite_run.cmd_suite_run(
            _run_args(wait=True, results_dir=str(dest), timewarp=False)
        )
    copy.assert_not_called()


def test_timewarp_discovery_prunes_interrupted_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "results"
    root.mkdir()
    (root / "timewarp-requested").write_text("run-timewarp\n")
    published = root / "logs"
    published.mkdir()
    (published / "results.yml").write_text(
        results_yml("sanity", [("1", "PASS", 1)], "run-timewarp")
    )
    (published / suite_run.RESULT_CLOCK_MARKER).write_text("run-timewarp\n")
    interrupted = root / ".ltvm-collect-old" / "logs"
    interrupted.mkdir(parents=True)
    (interrupted.parent / ".ltvm-stage").touch()
    (interrupted / "results.yml").write_text(
        results_yml("sanity", [("2", "FAIL", 1)], "old")
    )
    assert suite_run.summarize(root, timewarp=True)["counts"] == {"PASS": 1}
    assert queue_collect.result_rows(root, timewarp=True) == [("1", "PASS")]
    job = _job("sanity", ["1", "2"], 5)
    job.attempts = [
        {
            "dest": "results",
            "timewarp_requested": True,
            "only": ["1", "2"],
            "verdict": "done",
        }
    ]
    assert set(queue_summary.job_results(tmp_path, job)) == {"1"}
    files, skipped = suite_timings._import_results(root)
    assert files == [] and skipped == 1
    assert suite_timings._import_results(interrupted) == ([], 0)
    assert suite_run.summarize(interrupted, timewarp=True)["counts"] == {}
    monkeypatch.chdir(interrupted)
    assert suite_timings._import_results(Path(".")) == ([], 0)
    assert suite_run.summarize(Path("."), timewarp=True)["counts"] == {}


def test_verbose_abbreviation_with_timewarp() -> None:
    parser = ltvm.build_parser()
    for base in (
        ["suite", "run", "co40-probe", "sanity"],
        ["suite", "collect", "co40-probe", "run"],
    ):
        args = ltvm.parse_cli(parser, [*base, "--v"])
        assert args.verbose is True
        assert not args.timewarp
        args = ltvm.parse_cli(parser, [*base, "--v", "--timewarp"])
        assert args.verbose and args.timewarp


def test_verbose_alias_is_not_an_option_for_configure() -> None:
    parser = ltvm.build_parser()
    args = ltvm.parse_cli(
        parser, ["build", "lustre", "rocky9", "--configure", "--v"]
    )
    assert args.configure == "--v"


def test_unmarked_stage_name_is_ordinary(tmp_path: Path) -> None:
    root = tmp_path / ".ltvm-collect-nightly"
    logs = root / "logs"
    logs.mkdir(parents=True)
    (logs / "results.yml").write_text(
        results_yml("sanity", [("1", "FAIL", 1)], "run")
    )
    files, skipped = suite_timings._import_results(tmp_path)
    assert files == [logs / "results.yml"] and skipped == 0
    assert suite_timings._import_results(root) == ([logs / "results.yml"], 0)
    assert suite_run.summarize(root, timewarp=True)["counts"] == {"FAIL": 1}


def test_disk_timeout_names_the_disk_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ltvm_pkg import vm_net

    def timeout(ip: str, command: str, **kwargs: Any) -> None:
        raise vm_net.SshTimeout(ip, command, 5)

    monkeypatch.setattr(deploy, "run_ssh", timeout)
    vm = suite_run.VMInfo("vm", "192.0.2.1", mdt_disks=1, ost_disks=1)
    with pytest.raises(vm_net.SshTimeout) as e:
        deploy.configure_vm(vm, "rhel", before=timewarp.NOT_ON)
    assert "/run/ltvm-timewarp" not in str(e.value)
    assert "VM disk configuration" in str(e.value)


def test_timeout_whose_copy_has_done_is_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job("sanity", ["1"], 5)
    ops = FakeOps(
        {
            "sanity": [
                {
                    "verdict": "hang",
                    "results": [("1", "FAIL", 3)],
                    "done_rc": 1,
                },
                _pass(["1"]),
            ]
        }
    )
    monkeypatch.setattr(suite_run, "stop_clock", Mock(return_value=True))
    q = _queue(
        tmp_path, [job], ops, max_vms=1, timewarp=True, job_timeout=0.0001
    )
    q.run()
    assert [a["verdict"] for a in job.attempts] == ["done"]
    assert job.attempts[0]["rc"] == 1
    assert queue_summary.summarize(tmp_path, q.state)["jobs"][0]["result"] == (
        "fail"
    )


def test_adopted_failure_stays_failed_after_contact_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = [_job("a", ["1"], 60)]
    ops = FakeOps({"a": [_pass(["1"])]})
    monkeypatch.setattr(suite_run, "stop_clock", Mock(return_value=False))
    q = _queue(tmp_path, jobs, ops, max_vms=1, timewarp=True)
    monkeypatch.setattr(suite_watch, "LOST_SECONDS", -1)
    q.sleep = lambda _: None
    t0 = queue_base.now()
    q.state["vms"] = [
        {
            "name": "tt-q1",
            "index": 1,
            "created": t0,
            "up": t0,
            "destroyed": None,
            "vcpus": 2,
            "mem": 3072,
            "result": "up",
        }
    ]
    ops.vms = {"tt-q1"}
    jobs[0].state = "running"
    jobs[0].vm = "tt-q1"
    jobs[0].attempts = [
        {
            "n": 1,
            "vm": "tt-q1",
            "timewarp_requested": True,
            "run_id": "a.1",
            "only": ["1"],
            "started": t0 - 7200,
            "ended": None,
            "verdict": None,
        }
    ]
    ops.runs["a.1"] = (
        "tt-q1",
        {"verdict": "done", "rc": 1, "results": [("1", "FAIL", 1)]},
    )
    queue_command.prepare_resume(q)
    assert jobs[0].attempts[0]["seen_done"] == {"rc": 1}
    ops.unreachable = {"tt-q1"}
    outcome = q.attempts.follow("tt-q1", jobs[0])
    att = jobs[0].attempts[0]
    assert outcome.verdict in ("lost", "verification-failed")
    assert att["uncollected_failure"]
    assert jobs[0].state == "failed"


@guest_side
def test_reap_orphans_preserves_suite_exit_code() -> None:
    def zombie(code: int) -> subprocess.Popen[bytes]:
        p = subprocess.Popen(["sh", "-c", f"exit {code}"])
        stat = Path(f"/proc/{p.pid}/stat")
        for _ in range(200):
            if stat.read_text().rsplit(")", 1)[-1].split()[0] == "Z":
                return p
            time.sleep(0.01)
        raise AssertionError("child did not exit")

    suite, orphan = zombie(7), zombie(0)
    guest.reap_orphans(suite)
    assert not Path(f"/proc/{orphan.pid}").exists()
    assert not Path(f"/proc/{suite.pid}").exists()
    assert suite.wait() == 7


def test_queue_ops_choose_the_mode_by_run_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A --timewarp queue also runs ordinary runs (a --snapshots mount),
    which must be followed and collected as ordinary ones."""
    ops = queue_ops.Ops({"timewarp": True}, tmp_path)
    monkeypatch.setattr(ops, "_t", lambda name: SimpleNamespace(name=name))
    collect = Mock()
    query = Mock(return_value=[])
    monkeypatch.setattr(suite_run, "collect", collect)
    monkeypatch.setattr(suite_run, "query", query)
    warped = "sanity.20261218-120000" + suite_run.TIMEWARP_RUN_SUFFIX
    plain = "sanity.mount.20261218-120000"
    assert ops.collect("vm", warped, tmp_path / "a")
    assert ops.collect("vm", plain, tmp_path / "b")
    assert collect.call_args_list[0].kwargs["timewarp"] is True
    assert "timewarp" not in collect.call_args_list[1].kwargs
    ops.status("vm", warped)
    ops.status("vm", plain)
    assert query.call_args_list[0].kwargs.get("timewarp") is True
    assert "timewarp" not in query.call_args_list[1].kwargs


class FakeModule:
    """The module's skip ceiling: a budget write sets the limit to the
    current skipped count plus the budget, as ltvm_timewarp.c does."""

    def __init__(self, params: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.params = params
        params.mkdir(exist_ok=True)
        self.skip(0)
        (params / "skip_limit_ns").write_text(str(2**64 - 1))
        arm = guest.Guard.arm

        def armed(guard: guest.Guard) -> None:
            arm(guard)
            if guard.budget_ns:
                (params / "skip_limit_ns").write_text(
                    str(self.skipped() + guard.budget_ns)
                )

        monkeypatch.setattr(guest.Guard, "arm", armed)

    def skipped(self) -> int:
        return int((self.params / "skipped_ns").read_text())

    def skip(self, ns: int) -> None:
        """Jump by *ns*, capped at the ceiling as advance() caps it."""
        path = self.params / "skipped_ns"
        now = int(path.read_text()) if path.exists() else 0
        limit = self.params / "skip_limit_ns"
        if limit.exists():
            ns = min(ns, max(int(limit.read_text()) - now, 0))
        path.write_text(str(now + ns))


S = 1_000_000_000


@pytest.fixture
def module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeModule:
    monkeypatch.setattr(guest, "PARAMS", tmp_path / "params")
    return FakeModule(tmp_path / "params", monkeypatch)


def _write(out: Path, text: str) -> None:
    with out.open("a") as f:
        f.write(text)


def test_guard_trips_on_a_silent_stall(
    tmp_path: Path, module: FakeModule
) -> None:
    out = tmp_path / "out"
    _write(out, "layout output before the suite\n")
    g = guest.Guard(tmp_path, 100)
    g.arm()
    _write(out, "Started at now\n== sanity test 1: one ==== 1\n")
    module.skip(60 * S)
    assert not g.check()
    assert g.phase == "sanity test 1"
    module.skip(99 * S)
    assert not g.check()
    module.skip(500 * S)
    assert module.skipped() == 160 * S
    assert g.check()
    assert g.record() == {
        "budget_ns": 100 * S,
        "longest_phase": "sanity test 1",
        "longest_phase_ns": 100 * S,
        "tripped": {"phase": "sanity test 1", "skipped_ns": 100 * S},
        "tests": {"sanity test 1": 100 * S},
    }


def test_guard_ignores_test_output(tmp_path: Path, module: FakeModule) -> None:
    out = tmp_path / "out"
    g = guest.Guard(tmp_path, 100)
    g.arm()
    _write(out, "== conf-sanity test 109a: clear_conf ==== 1\n")
    assert not g.check()
    for _ in range(5):
        _write(
            out,
            "Starting client: co1: -o flock /mnt/lustre\n"
            " PASS 1 (2s)\nmount returned 1 because\n"
            "== conf-sanity test complete, duration\n",
        )
        module.skip(30 * S)
        g.check()
    assert g.tripped == {
        "phase": "conf-sanity test 109a",
        "skipped_ns": 100 * S,
    }


def test_guard_resets_on_progress(tmp_path: Path, module: FakeModule) -> None:
    out = tmp_path / "out"
    g = guest.Guard(tmp_path, 100)
    g.arm()
    markers = [
        "=== recovery-small: start setup 01:31:12 (1797730272) ===\n",
        "=== recovery-small: finish setup 01:31:14 (1797730274) ===\n",
        "== recovery-small test 10a: a ==== 1\n",
        "PASS 10a (90s)\n",
        "== recovery-small test 10b: b ==== 1\n",
        "SKIP 10b (0s)\n",
        "== recovery-small test complete, duration 4061 sec ==== 1\n",
        "=== recovery-small: start cleanup 23:45:48 (1797723948) ===\n",
        "=== recovery-small: finish cleanup 23:47:05 (1797724025) ===\n",
        "recovery-small returned 0\n",
    ]
    for line in markers:
        module.skip(60 * S)
        # A marker split across two reads counts once it is whole.
        _write(out, line[:5])
        assert not g.check()
        module.skip(39 * S)
        _write(out, line[5:])
        assert not g.check()
    assert g.phase == "after recovery-small"
    assert g.record()["longest_phase_ns"] == 99 * S
    assert g.record()["longest_phase"] == "setup"
    assert g.record()["tests"] == {
        "recovery-small test 10a": 198 * S,
        "recovery-small test 10b": 198 * S,
    }
    assert g.tripped is None


def test_guard_charges_the_last_phase_when_the_run_ends(
    tmp_path: Path, module: FakeModule
) -> None:
    g = guest.Guard(tmp_path, 100)
    g.arm()
    _write(tmp_path / "out", "== sanity test 1: one ==== 1\n")
    module.skip(5 * S)
    assert not g.check()
    module.skip(7 * S)
    assert g.record()["tests"] == {"sanity test 1": 7 * S}


def test_guard_without_budget(tmp_path: Path, module: FakeModule) -> None:
    g = guest.Guard(tmp_path, 0)
    g.arm()
    assert not (module.params / "budget").exists()
    module.skip(10**6 * S)
    assert not g.check()
    assert g.record()["tripped"] is None


@guest_side
def test_supervise_stops_clock_at_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    machine: Mock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "ltvm_timewarp.ko").touch()
    out = tmp_path / "out"
    out.write_text("")
    fake: list[FakeModule] = []
    command = guest.command

    def insmod(op: str, *args: str) -> str:
        result = command(op, *args)
        if op == "insmod":
            fake.append(FakeModule(guest.PARAMS, monkeypatch))
        return result

    monkeypatch.setattr(guest, "command", insmod)
    child = Mock(pid=4242)
    child.poll.return_value = None
    child.wait.return_value = 0
    monkeypatch.setattr(guest.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(guest, "reap_orphans", Mock())
    ticks = []

    def wait(alarm: guest.Alarm, seconds: float) -> None:
        ticks.append(1)
        if (tmp_path / "clock-stopped").exists():
            # Ordinary time from here: the queue's deadline or the test ends it.
            assert not guest.PARAMS.exists()
            child.poll.return_value = 0
            return
        if len(ticks) == 1:
            _write(out, "== conf-sanity test 109a: clear_conf ==== 1\n")
        _write(out, "Starting client: co1: -o flock /mnt/lustre\n")
        fake[0].skip(400 * S)

    wall = [1000]
    monkeypatch.setattr(guest.time, "time_ns", lambda: wall[0])
    monkeypatch.setattr(
        guest.time, "clock_settime_ns", lambda _, ns: wall.__setitem__(0, ns)
    )
    monkeypatch.setattr(guest.Alarm, "wait", wait)
    assert guest.supervise(tmp_path, ["auster"], 1000) == 0
    assert (tmp_path / "clock-stop").exists()
    assert (tmp_path / "clock-stopped").exists()
    stats = json.loads((tmp_path / "timewarp.json").read_text())
    assert stats["guard"]["tripped"] == {
        "phase": "conf-sanity test 109a",
        "skipped_ns": 1000 * S,
    }
    assert stats["guard"]["budget_ns"] == 1000 * S
    assert "conf-sanity test 109a skipped its budget" in capsys.readouterr().err
    # The insmod fake starts at 20 ns; the guard allowed 400 s of setup
    # and then 1000 s in 109a, and the deferred cleanup kept the record.
    assert stats["skipped_ns"] == 1400 * S + 20
    assert stats["wall_ahead_ns"] == 0
    assert wall[0] == 1000 - stats["skipped_ns"]


def test_run_script_passes_the_budget() -> None:
    script = suite_run.run_script(
        "r-timewarp",
        "/usr/lib64/lustre",
        "sanity",
        suite_run.RunOptions(timewarp=True),
    )
    assert "guest.py --budget 1800 " in script
    script = suite_run.run_script(
        "r-timewarp",
        "/usr/lib64/lustre",
        "sanity",
        suite_run.RunOptions(timewarp=True, timewarp_budget=0),
    )
    assert "guest.py --budget 0 " in script


def test_budget_option() -> None:
    parser = ltvm.build_parser()
    for command in (
        ["suite", "run", "vm", "sanity"],
        ["suite", "queue", "sanity"],
    ):
        assert parser.parse_args(command).timewarp_budget is None
        assert (
            parser.parse_args(
                [*command, "--timewarp", "--timewarp-budget", "60"]
            ).timewarp_budget
            == 60
        )
        with pytest.raises(SystemExit):
            parser.parse_args([*command, "--timewarp-budget", "-1"])


def test_guard_summary() -> None:
    assert suite_run.guard_tripped({"skipped_ns": 1}) is None
    assert (
        suite_run.guard_tripped({"guard": {"budget_ns": S, "tripped": None}})
        is None
    )
    text = suite_run.guard_tripped(
        {
            "guard": {
                "budget_ns": 1800 * S,
                "tripped": {
                    "phase": "conf-sanity test 109a",
                    "skipped_ns": 1800 * S,
                },
            }
        }
    )
    assert text and "conf-sanity test 109a" in text and "1800s" in text
