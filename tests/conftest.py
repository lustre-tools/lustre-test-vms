"""Shared fixtures for ltvm tests."""

from __future__ import annotations

import contextlib
import errno
import functools
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from collections.abc import Callable, Generator, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

import pytest
import yaml

if TYPE_CHECKING:
    from ltvm_pkg.target_config import TargetConfig
    from tests.cluster_nodes import FakeNodes

# git exports GIT_DIR, GIT_CONFIG_PARAMETERS, GIT_PREFIX and others
# to whatever it runs: hooks, `rebase -x`, a worktree's exec.  A
# suite run there inherits them, and git obeys GIT_DIR over -C, so
# the tests' throwaway repos became the real checkout: one run set
# core.bare, wrote a [user] section into its config and tagged
# v2_17_0.  Drop every GIT_* variable before any test or fixture
# runs git, give commits an identity through the environment, and
# keep the developer's global and system config out of it.
for _var in [v for v in os.environ if v.startswith("GIT_")]:
    del os.environ[_var]
os.environ.update(
    {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "ltvm test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "ltvm test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
)

# `sudo make test` is root, not root for the user who ran sudo: with
# SUDO_USER in its environment ltvm hands files and children to them.
for _var in ("SUDO_USER", "SUDO_UID", "SUDO_GID", "SUDO_COMMAND"):
    os.environ.pop(_var, None)

# Carried by all that the tests start, daemons too.
os.environ["LTVM_TEST_RUN"] = str(os.getpid())

# Past eight workers the suite gets no faster, only dearer: each one
# loads every test file.
_MAX_AUTO_WORKERS = 8


@pytest.hookimpl(wrapper=True, optionalhook=True)
def pytest_xdist_auto_num_workers() -> Generator[None, int, int]:
    """Cap `-n auto`; an explicit `-n 12` does not come through here."""
    return min((yield), _MAX_AUTO_WORKERS)


_ROCKY9_YAML: dict = {
    "defaults": {"arch": "x86_64", "os_family": "rhel"},
    "targets": {
        "rocky9": {
            "os_name": "rocky",
            "os_version": "9.7",
            "container_image": "rockylinux:9.7",
            "srpm_url": "https://dl.rockylinux.org/pub/rocky/9/BaseOS/source/tree/Packages/k",
            "status": "working",
            "kernels": {
                "default": "5.14-rhel9.7",
                "available": ["5.14-rhel9.7", "5.14-rhel9.5"],
                "config": {"CONFIG_XEN_PVH": "y"},
            },
            "lustre": {"mode": "server_ldiskfs"},
        }
    },
}


def _write_targets_yaml(targets_dir: Path, data: dict | None = None) -> None:
    """Write targets.yaml into targets_dir."""
    (targets_dir / "targets.yaml").write_text(
        yaml.dump(data or _ROCKY9_YAML, default_flow_style=False)
    )


def _make_config(
    tmp_targets: Path, arch: str | None = None, variant: str | None = None
) -> TargetConfig:
    """Instantiate a TargetConfig with patched paths."""
    import ltvm_pkg.target_config as cfg

    with (
        patch.object(cfg, "TARGETS_DIR", tmp_targets / "targets"),
        patch.object(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts"),
        patch.object(
            cfg,
            "TARGETS_YAML",
            tmp_targets / "targets" / "targets.yaml",
        ),
    ):
        if variant is None:
            return cfg.TargetConfig("rocky9", arch=arch)
        return cfg.TargetConfig("rocky9", arch=arch, variant=variant)


def _make_kernel_outputs(tc, kernel: str | None = None) -> Path:
    """Lay down the files a successful kernel build leaves behind.

    is_stale() checks that an artifact's outputs actually exist, not
    just that its meta.json hash matches -- so a test that writes meta
    without outputs is describing a *failed* build.  Use this whenever
    a test means "a good kernel build is cached here".
    """
    out = tc.kernel_output_dir(kernel)
    (out / "build-tree").mkdir(parents=True, exist_ok=True)
    (out / "modules" / "lib" / "modules").mkdir(parents=True, exist_ok=True)
    (out / "vmlinux").write_bytes(b"\x7fELF")
    (out / "vmlinuz").write_bytes(b"kernel")
    (out / "build-tree" / ".config").write_text("CONFIG_X=y\n")
    (out / "modules" / "lib" / "modules" / "dummy.ko").write_bytes(b"ko")
    return out


def _make_image_outputs(tc, kernel: str | None = None, variant=None) -> Path:
    """Lay down the file a successful image build leaves behind."""
    out = tc.image_output_dir(kernel, variant=variant)
    out.mkdir(parents=True, exist_ok=True)
    img = out / "base.ext4"
    img.write_bytes(fake_ext4())
    return img


def fake_ext4(blocks: int = 2) -> bytes:
    """The smallest file the image completeness check takes as a whole
    ext4 image: a superblock declaring ``blocks`` 1 KiB blocks."""
    import struct

    data = bytearray(blocks * 1024)
    struct.pack_into("<I", data, 1024 + 4, blocks)
    struct.pack_into("<H", data, 1024 + 56, 0xEF53)
    return bytes(data)


def _returns(value: object = None) -> Callable[..., object]:
    """A stand-in that returns *value*, for the autouse fixtures.

    Making a MagicMock costs far more than the call it replaces, and
    these fixtures replace about twenty functions for every test.
    """

    def stub(*_a: object, **_k: object) -> object:
        return value

    return stub


@pytest.fixture(scope="session")
def _scratch_base(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One directory for the autouse fixtures' per-test scratch dirs.

    tmp_path_factory.mktemp() picks its number by scanning every entry
    already in the base temp dir, so calling it several times per test
    made fixture setup quadratic in the size of the suite: most of the
    suite's run time.  mkdtemp() under this directory costs the same at
    the last test as at the first.
    """
    return tmp_path_factory.mktemp("scratch", numbered=False)


def _scratch(base: Path, name: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=f"{name}-", dir=base))


class _PlentyFree:
    """statvfs for disk_floor: a petabyte free wherever it is asked."""

    f_bavail = 1 << 38
    f_frsize = 4096


def _plenty_free(path: str) -> _PlentyFree:
    return _PlentyFree()


@pytest.fixture(autouse=True)
def _plenty_of_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """create and the suite queue keep a disk floor (disk_floor): no
    test may depend on the free space of the machine it runs on.  Tests
    of the floor pass their own statvfs."""
    from ltvm_pkg import disk_floor

    monkeypatch.setattr(disk_floor, "_statvfs", _plenty_free)


# What changes the host a test runs on, or reaches a guest on it.  Four
# tests whose patches named the module a function had just moved out of
# ran the real `sudo ip link del tap0`, and a running VM lost its network.
HOST_TOOLS = (
    *("sudo", "ip", "bridge", "nft", "iptables", "tc", "ifconfig", "pfctl"),
    *("sysctl", "modprobe", "rmmod", "losetup", "mount", "umount"),
    *("systemctl", "launchctl", "dnsmasq", "podman"),
    *("kill", "pkill", "killall", "ssh", "scp", "pdsh"),
    *("ping", "arping"),
)
# A Mac tells what CPU it has through sysctl; only a setting is refused.
SYSCTL_SETS = re.compile(r"=|^-[a-z]*[wpf]|^--(write|load|system)")
SYSTEM_BIN = {"/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/bin"}


@pytest.fixture(scope="session")
def _refused(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Ahead of the real HOST_TOOLS in PATH, one that says so in the file
    returned and fails: for what a test's child processes run."""
    root = tmp_path_factory.mktemp("no-host-tools")
    said = root / "refused"
    said.touch()
    bin_dir = root / "bin"
    bin_dir.mkdir()
    sysctl = shutil.which("sysctl")
    for tool in HOST_TOOLS:
        file = bin_dir / tool
        read = ""
        if tool == "sysctl" and sysctl:
            sets = shlex.quote(SYSCTL_SETS.pattern)
            read = (
                f"printf '%s\\n' \"$@\" | grep -qE {sets} ||"
                f' exec {sysctl} "$@"\n'
            )
        file.write_text(
            f'#!/bin/sh\n{read}echo "{tool} $*" >> {shlex.quote(str(said))}\n'
            f'echo "{tool}: not in a unit test" >&2\nexit 97\n'
        )
        file.chmod(0o755)
    with patch.dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}"):
        yield said


def _of_this_run(pid: int) -> bool:
    """Whether the tests started *pid*, or it is gone."""
    mine = f"LTVM_TEST_RUN={os.environ['LTVM_TEST_RUN']}".encode()
    try:
        with contextlib.suppress(PermissionError):
            environ = Path(f"/proc/{pid}/environ")
            # Empty for a moment while it execs, and for good in a zombie.
            for _ in range(100):
                if found := environ.read_bytes():
                    break
                time.sleep(0.001)
            if mine in found.split(b"\0"):
                return True
        while pid > 1 and pid != os.getpid():
            stat = Path(f"/proc/{pid}/stat").read_text()
            pid = int(stat.rpartition(")")[2].split()[1])
    except (FileNotFoundError, ProcessLookupError):
        return True
    return pid == os.getpid()


@pytest.fixture(autouse=True)
def _leave_the_host_alone(
    request: pytest.FixtureRequest, _refused: Path
) -> Iterator[None]:
    """Fail a test that runs one of HOST_TOOLS or signals a process that is
    not the tests' own, even if the code under test handles the error.
    ``@pytest.mark.host_tools("podman")`` lets a test use the real one."""
    if {"e2e", "test_e2e"}.intersection(request.node.path.parts):
        yield
        return
    tried: list[str] = []
    marks = [*request.node.iter_markers("host_tools")]
    refused = set(HOST_TOOLS).difference(*(mark.args for mark in marks))
    path = os.environ["PATH"]
    if marks:
        path = path.replace(f"{_refused.parent / 'bin'}:", "")
    popen_init = subprocess.Popen.__init__

    def refuse(what: str) -> None:
        tried.append(what)
        raise AssertionError(f"a unit test reached the host: {what}")

    def popen(self: Any, args: Any, *pos: Any, **kw: Any) -> None:
        one = isinstance(args, (str, bytes, os.PathLike))
        first = kw.get("executable") or (args if one else args[0])
        name = os.fsdecode(first)
        if Path(name).name in refused and not kw.get("shell"):
            path = (kw.get("env") or os.environ).get("PATH")
            found = Path(shutil.which(name, path=path) or name)
            words = [] if one else [os.fsdecode(arg) for arg in args[1:]]
            reads = found.name == "sysctl" and not any(
                map(SYSCTL_SETS.search, words)
            )
            if not reads and str(found.parent) in SYSTEM_BIN | {
                str(_refused.parent / "bin")
            }:
                refuse(name if one else shlex.join(map(os.fsdecode, args)))
        popen_init(self, args, *pos, **kw)

    def signals(name: str) -> Any:
        real = getattr(os, name)

        def send(pid: int, sig: int) -> None:
            if sig and os.path.isdir("/proc/self") and not _of_this_run(pid):
                refuse(f"os.{name}({pid}, {sig})")
            real(pid, sig)

        return patch.object(os, name, send)

    before = _refused.stat().st_size
    with (
        patch.dict(os.environ, PATH=path),
        patch.object(subprocess.Popen, "__init__", popen),
        signals("kill"),
        signals("killpg"),
    ):
        yield
    with _refused.open() as f:
        f.seek(before)
        tried += f.read().splitlines()
    assert not tried, f"this test reached the host: {tried}"


@pytest.fixture
def no_container_image(monkeypatch: pytest.MonkeyPatch) -> None:
    """Podman has no build container.  For tests that build for x86_64: on
    an arm64 host that is a cross build, which looks for its image."""
    monkeypatch.setattr(
        "ltvm_pkg.release_package.container_image_id", _returns(None)
    )


@pytest.fixture(autouse=True)
def _block_guest_launches(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Require unit tests to fake VM launches at the subprocess boundary."""
    if {"e2e", "test_e2e"}.intersection(request.node.path.parts):
        return
    monkeypatch.setattr(
        "ltvm_pkg.suite_fork.host_problem",
        lambda: "unit tests do not probe QEMU",
    )
    # It compiles the network's program.
    monkeypatch.setattr("ltvm_pkg.fork_net.problem", lambda: None)
    popen_init = subprocess.Popen.__init__

    def guarded(popen, args, *pos, **kw):
        if isinstance(args, str):
            argv = shlex.split(args) if kw.get("shell") else [args]
        elif isinstance(args, (bytes, os.PathLike)):
            argv = [os.fsdecode(args)]
        else:
            argv = [os.fsdecode(arg) for arg in args]
        if kw.get("executable"):
            argv = [os.fsdecode(kw["executable"]), *argv[1:]]
        launcher = Path(argv[0]).name if argv else ""
        wrapped = launcher.startswith("python") or launcher in {
            "bash",
            "sh",
            "sudo",
            "systemd-run",
            "numactl",
            "taskset",
            "timeout",
            "env",
        }
        for idx, arg in enumerate(argv if wrapped else argv[:1]):
            tool = Path(arg).name
            rest = argv[idx + 1 :]
            if tool == "ltvm" and not {"--help", "--dry-run"}.intersection(
                rest
            ):
                if {"create", "ensure", "start"}.intersection(rest) or {
                    "suite",
                    "queue",
                }.issubset(rest):
                    raise AssertionError(
                        "Unit test attempted a real ltvm guest launch"
                    )
            if tool.startswith("qemu-system-") and rest not in (
                ["--version"],
                ["-version"],
                ["--help"],
                ["-help"],
                ["-machine", "help"],
                ["-accel", "help"],
                ["-device", "help"],
                ["-M", "none", "-device", "help"],
                ["-M", "none", "-object", "help"],
                ["-M", "none", "-netdev", "help"],
            ):
                raise AssertionError("Unit test attempted a real QEMU launch")
        return popen_init(popen, args, *pos, **kw)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded)


@pytest.fixture(autouse=True)
def _no_copy_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deploy opens an ssh connection of its own (fast_copy.session)."""
    monkeypatch.setenv("LTVM_DEPLOY_COPY", "tar")


@pytest.fixture(autouse=True)
def _no_guest_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A command goes over ssh, which the tests fake, and not to the agent
    of a VM of this machine that has the address a test made up."""
    monkeypatch.setattr("ltvm_pkg.vm_net.agent_connection", _returns(None))


@pytest.fixture(autouse=True)
def _no_power_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cluster deploy and a start run a service of their own on the
    bridge, and give the guests its address over ssh."""
    monkeypatch.setattr("ltvm_pkg.power_api.configure", _returns(None))
    monkeypatch.setattr("ltvm_pkg.power_api.refresh", _returns(None))


@pytest.fixture(autouse=True)
def _no_recorded_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    """create records the installed QEMU's machine type, and a launch
    asks which types it has: no test may depend on which QEMU the
    machine it runs on has, or on an earlier test having asked."""
    monkeypatch.setattr("ltvm_pkg.qemu_run.machine_types", _returns({}))
    monkeypatch.setattr("ltvm_pkg.qemu_run.newest_machine", _returns(""))
    monkeypatch.setattr("ltvm_pkg.vm_create.newest_machine", _returns(""))


@pytest.fixture(autouse=True)
def _no_net_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """A paused VM's QMP commands are Linux's, whatever this machine is."""
    monkeypatch.setattr("ltvm_pkg.net_hold.is_macos", _returns(False))


@pytest.fixture(autouse=True)
def _plain_disk_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Linux host whose QEMU lacks ltvm's additions, whatever this
    machine is and has."""
    monkeypatch.setattr("ltvm_pkg.disk_io.is_macos", _returns(False))
    monkeypatch.setattr("ltvm_pkg.disk_io.qemu_mentions", _returns(False))


@pytest.fixture(autouse=True)
def _real_artifacts_unlocked(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test that did not move ARTIFACTS_DIR must not hold off, or wait
    for, a fetch or a build of the machine it runs on."""
    from ltvm_pkg import artifact_lock, target_config

    real_dir, real_open = target_config.ARTIFACTS_DIR, artifact_lock.open_lock

    def open_lock(path: Path, risk: str, shared: bool = True) -> int | None:
        if path.parent == real_dir:
            return None
        return real_open(path, risk, shared)

    monkeypatch.setattr(artifact_lock, "open_lock", open_lock)


@pytest.fixture
def no_room(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The names of the files that the disk has no room for."""
    names: set[str] = set()
    replace = os.replace

    def full(src: Any, dst: Any) -> None:
        if Path(dst).name in names:
            raise OSError(errno.ENOSPC, "No space left on device")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", full)
    return names


@pytest.fixture(autouse=True)
def _restore_umask() -> object:
    """Contain the group umask used by artifact-writing commands."""
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


@pytest.fixture(autouse=True)
def _no_own_reservation_left() -> Iterator[None]:
    """A create reserves its disk until the process exits: drop that
    after each test, or the next one starts with it."""
    from ltvm_pkg import disk_reserve

    yield
    for r in disk_reserve._mine.values():
        r.release()
    disk_reserve._mine.clear()


@pytest.fixture(autouse=True)
def _portable_proc_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the queue watcher a process start time off Linux.

    mem_watch reads it from /proc/<pid>/stat, which macOS lacks, so no
    watcher file would ever look live.  Any live pid gets one start time.
    """
    if sys.platform == "linux":
        return
    from ltvm_pkg import mem_watch

    monkeypatch.setattr(
        mem_watch,
        "_proc_start",
        lambda pid: "start-of-this-process" if pid == os.getpid() else None,
    )


@pytest.fixture(autouse=True)
def _isolate_user_state(
    _scratch_base: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> object:
    """Keep the suite out of the developer's real config and state.

    ltvm's main() records telemetry counters and runs the update check,
    and the CLI tests drive main() directly -- so without this they
    accumulate into ~/.local/state/ltvm.  That is not merely untidy:
    those counters get *sent*, so a test run arrives at the server as
    somebody's usage.  It happened, and the giveaway was `build_lustre`
    failing 21 times on a machine where nobody had run it.

    LTVM_TELEMETRY rather than patching record(): it disables telemetry
    through its own front door, so the tests exercise the real disabled
    path, and it works regardless of the module-level paths having been
    resolved at import time by an earlier test.

    The update check has no such switch and would otherwise `git
    ls-remote` once per test, so it is patched out.  Both have their
    own tests, which set up their own isolation.
    """
    root = _scratch(_scratch_base, "xdg")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(root / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(root / "cache"))
    monkeypatch.setenv("LTVM_TELEMETRY", "0")
    # A queue's end starts a process that outlives the test.
    monkeypatch.setenv("LTVM_FORK_CACHE_IDLE", "never")
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(root / "no-such-ltvm.conf"))
    # [host] clock = auto follows the host's clock, so no host has one.
    from ltvm_pkg import qemu_run

    monkeypatch.setattr(
        qemu_run, "HOST_CLOCKSOURCE", root / "no-such-clocksource"
    )
    monkeypatch.delenv("LTVM_LOCAL_TARGETS", raising=False)
    # Pruning must only inspect a test's Windows store.
    from ltvm_pkg import whpx

    for var in os.environ.copy():
        if var.startswith("LTVM_WHPX_"):
            monkeypatch.delenv(var)
    monkeypatch.delenv("LTVM_BACKEND", raising=False)
    monkeypatch.setattr(whpx, "DEFAULT_STORE", str(root / "whpx"))
    # Memory snapshots: destroy deletes a VM's, so never the host's.
    monkeypatch.setenv("LTVM_SNAPSHOT_DIR", str(root / "snapshots"))
    # Whether the host has /dev/vhost-net must not change QEMU's args;
    # tests/test_vhost_net.py turns it on where it is the subject.
    monkeypatch.setenv("LTVM_VHOST_NET", "off")
    # The developer's own build time limit would change podman argv.
    monkeypatch.delenv("LTVM_BUILD_TIMEOUT", raising=False)
    # A suite queue's owner goes into its build containers' env.
    monkeypatch.delenv("LTVM_OWNER_ID", raising=False)
    # Build slots are host-wide; a test's builds take theirs here, and
    # neither ask podman about memory limits nor read the host's RAM.
    from ltvm_pkg import build_budget

    monkeypatch.setenv(build_budget.SLOTS_ENV, str(root / "build-slots"))
    monkeypatch.setattr(build_budget, "podman_limits_memory", lambda: False)
    monkeypatch.setattr(build_budget, "_meminfo", dict)
    monkeypatch.setattr(build_budget, "SETTLE_SECONDS", 0)
    # So is the suite queues' registry (queue_share).
    from ltvm_pkg import queue_share

    monkeypatch.setenv(queue_share.REGISTRY_ENV, str(root / "queues"))
    monkeypatch.delenv(queue_share.MACHINE_ENV, raising=False)
    # On a Mac, build_lustre, clean and doctor would otherwise create,
    # probe and list real podman volumes from tests that mock only the
    # build's own podman run.  Telling build_volumes it is not on a Mac
    # covers all of them; tests/test_build_volumes.py turns it back on.
    from ltvm_pkg import build_volumes, shmrdma

    monkeypatch.setattr(build_volumes, "is_macos", lambda: False)
    # shmrdmad's fallback directory is under the passwd home, not XDG.
    monkeypatch.setattr(shmrdma, "_state_home", lambda uid: root / "state")
    monkeypatch.delenv("LTVM_MACOS_BUILD_VOLUMES", raising=False)
    monkeypatch.delenv("LTVM_PODMAN_AUTOSTOP", raising=False)
    monkeypatch.delenv("LTVM_PODMAN_IDLE_STOP", raising=False)
    # Tab completion installs into /etc/bash_completion.d and the zsh
    # and fish equivalents, and `ltvm doctor --fix` installs any that
    # are missing -- so without this a doctor test rewrote the
    # developer's real system completion files.  Same front-door
    # principle as LTVM_TELEMETRY above: the real install path runs,
    # just under a tmpdir.
    monkeypatch.setenv("LTVM_COMPLETION_ROOT", str(root / "completion"))
    # VM claims live in the real VM_DIR and key on the session running
    # the suite -- often an agent's -- so a test deploy would claim the
    # developer's VMs, or be refused by a claim on them.
    for var in (
        "LTVM_OWNER_ID",
        "LTVM_OWNER_PID",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_PID",
    ):
        monkeypatch.delenv(var, raising=False)
    # The host setup record is read by every main() and by doctor and
    # update: point it at a tmpdir holding a current one, so a test
    # neither sees this host's real record nor, finding none, reruns
    # install.  A real install through sudo is stubbed out as well;
    # tests/test_host_setup_version.py covers both.
    from ltvm_pkg import host_setup_version

    record = root / "host-setup.json"
    record.write_text(
        f'{{"version": {host_setup_version.HOST_SETUP_VERSION}}}\n'
    )
    monkeypatch.setenv("LTVM_HOST_SETUP_RECORD", str(record))
    # Nor this host's launcher, which may run another checkout.
    monkeypatch.setattr(host_setup_version, "LAUNCHER", root / "launcher")
    monkeypatch.setattr(
        "ltvm_pkg.update_check.run_install", lambda *a, **kw: True
    )
    claims = root / "claims"
    claims.mkdir()
    claims.chmod(0o1777)
    monkeypatch.setattr("ltvm_pkg.vm_claim.CLAIMS_DIR", claims)
    # Whether a missing claims dir can be made is asked of its parent,
    # and VM names and addresses are given out under locks beside it: all
    # the real /opt/qemu-vms otherwise, which a CI runner has not got --
    # making it went to the real sudo.
    monkeypatch.setattr("ltvm_pkg.vm_claim.VM_DIR", root)
    monkeypatch.setattr(
        "ltvm_pkg.vm_net._HOSTS_LOCK_PATH", root / ".hosts.lock"
    )
    monkeypatch.setattr(
        "ltvm_pkg.vm_net._IP_LOCK_PATH", root / ".ip-alloc.lock"
    )
    # The update check has no kill switch and would otherwise `git
    # ls-remote` once per test, so it is patched out.  Telemetry needs
    # no patch: the env above disables it through its own front door,
    # so the tests exercise the real disabled path.
    with patch(
        "ltvm_pkg.update_check.maybe_check_for_updates", new=_returns(None)
    ):
        yield


@pytest.fixture(autouse=True)
def running_qemu(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> object:
    """Hide the host's QEMUs from the bridge checks, and return a function
    that adds one of another VM directory: ``add(name, netdev, mac)``."""
    proc = tmp_path_factory.mktemp("proc")
    monkeypatch.setattr("ltvm_pkg.bridge_addresses.PROC", proc)

    def add(
        name: str, netdev: str = "", mac: str = "AA:FC:00:FF:FF:FF"
    ) -> None:
        netdev = netdev or f"tap,id=net0,ifname=tap-{name},script="
        argv = [
            "/usr/bin/qemu-system-x86_64",
            "-name",
            name,
            "-append",
            "fc_ip=192.168.100.78",
            "-netdev",
            netdev,
            "-device",
            f"virtio-net-pci,netdev=net0,mac={mac},romfile=",
        ]
        pid = proc / str(100 + len(list(proc.iterdir())))
        pid.mkdir()
        (pid / "cmdline").write_text("\0".join(argv))

    return add


@pytest.fixture(autouse=True)
def _isolate_vm_state(_scratch_base: Path) -> object:
    """Keep VM and cluster records out of the host's real sockets dir.

    Tests name their fixtures after real clusters (co2, co3), so a save
    that no test patches overwrites a real record.  It happened: a new
    ClusterInfo.save() in cluster deploy rewrote co3.cluster.  A test
    that needs its own directory patches SOCKETS again inside this one.
    """
    with (
        # The launch locks are here: a test held up the host's own starts.
        patch("ltvm_pkg.vm_state.VM_DIR", _scratch(_scratch_base, "vm-dir")),
        patch("ltvm_pkg.vm_state.SOCKETS", _scratch(_scratch_base, "sockets")),
        patch(
            "ltvm_pkg.refusal_log.path",
            new=_returns(_scratch(_scratch_base, "refusals") / "log.jsonl"),
        ),
        patch("ltvm_pkg.bridge_addresses.enabled", return_value=False),
        # What removes artifacts reads every overlay's backing file
        # (artifact_users); the host's VMs must not decide what a test
        # may prune.
        patch(
            "ltvm_pkg.vm_state.OVERLAYS", _scratch(_scratch_base, "overlays")
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def _isolate_host_dumps(
    _scratch_base: Path, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, int, list[str]]]:
    """Keep the host's crash dumps out of the real VM_DIR, and start no
    real watcher process from a test that launches a VM.  The calls the
    watcher would have had are returned; tests/test_host_dump.py runs
    the real one."""
    from ltvm_pkg import host_dump

    root = _scratch(_scratch_base, "crash")
    monkeypatch.setattr(host_dump, "crash_root", lambda: root)
    started: list[tuple[str, int, list[str]]] = []
    monkeypatch.setattr(
        host_dump,
        "start_watcher",
        lambda vm, offset, prefix: started.append((vm.name, offset, prefix)),
    )
    return started


@pytest.fixture(autouse=True)
def _isolate_subids(_scratch_base: Path) -> object:
    """Keep doctor and install off the host's /etc/subuid and usermod.

    On a host whose user has no range every doctor test would see an
    issue, and an install test could run usermod.  tests/test_subids.py
    exercises the real lookup against files of its own.
    """
    tmp = _scratch(_scratch_base, "subids")
    with (
        patch("ltvm_pkg.host_subids.SUBUID", tmp / "subuid"),
        patch("ltvm_pkg.host_subids.SUBGID", tmp / "subgid"),
        patch("ltvm_pkg.host_subids._getsubids", new=_returns(None)),
        patch("ltvm_pkg.host_subids.missing", new=_returns([])),
    ):
        yield


@pytest.fixture(autouse=True)
def _isolate_bridge_acl(tmp_path_factory: pytest.TempPathFactory) -> object:
    """Keep install, doctor and uninstall off the host's real bridge helper.

    The ACL path comes from the installed qemu-bridge-helper's binary, so
    on a host with QEMU every test that patches BRIDGE_ACL would read and
    write /etc/qemu/bridge.conf instead.  Helpers a test writes itself
    are still read.
    """
    from ltvm_pkg import rootless

    base = tmp_path_factory.getbasetemp()
    real = rootless._compiled_acl

    def compiled_acl(helper: str) -> Path | None:
        return real(helper) if Path(helper).is_relative_to(base) else None

    with patch.object(rootless, "_compiled_acl", compiled_acl):
        yield


@pytest.fixture(autouse=True)
def _isolate_cpufreq(_scratch_base: Path) -> object:
    """Keep doctor and install off the host's real cpufreq sysfs.

    On a host running schedutil every doctor test would see an issue,
    and a --fix test would set the real governor and write the real
    /etc/tmpfiles.d line.
    """
    tmp = _scratch(_scratch_base, "cpufreq")
    with (
        patch("ltvm_pkg.host_cpufreq.SYSFS_CPU", tmp / "cpu"),
        patch("ltvm_pkg.host_cpufreq.TMPFILES", tmp / "ltvm-cpufreq.conf"),
    ):
        yield


# What a host that is set up has, for the checks that would ask the real
# one: whether its bridge is up, what podman says its version is.
_SET_UP: dict[str, dict[str, Any] | None] = {
    "qemu": {"installed": True, "version": "11.2.0", "path": "/opt/qemu"},
    "qemu_aarch64": {"installed": True, "version": "11.2.0"},
    "macos_qemu": None,
    "kvm": {"available": True},
    "bridge": {"up": True, "address": "192.168.100.1/24"},
    "dnsmasq": {"running": True},
    "firewall": {"active": None, "trusted": True},
    "nat": {"masquerade": True, "subnet": "192.168.100"},
    "ssh": {"configured": True},
    "socket_vmnet": None,
    "ltvm": {"installed": True, "path": "/usr/local/bin/ltvm"},
    "podman": {"installed": True, "version": "5.4.0"},
    "zstd": {"installed": True, "version": "1.5.5"},
    "completion": {},
    "skills": {"blocked": {}, "missing": {}},
    "export_tools": {"missing": [], "note": None},
}


@functools.cache
def _checks_of_a_set_up_host() -> tuple[dict[str, Any], dict[str, Any]]:
    from ltvm_pkg import host_checks

    real = host_checks.CHECKS
    return real, {
        k: replace(c, look=_returns(_SET_UP[k])) if k in _SET_UP else c
        for k, c in real.items()
    }


@pytest.fixture(autouse=True)
def _isolate_host_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep doctor and install --verify off the real host's setup.

    The checks that are not in _SET_UP read files that other fixtures
    here put in a scratch directory.  `real_host_checks` is for a test
    that says what the others see.
    """
    monkeypatch.setattr(
        "ltvm_pkg.host_checks.CHECKS", _checks_of_a_set_up_host()[1]
    )


@pytest.fixture
def real_host_checks(
    _isolate_host_checks: None, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., None]:
    """``real_host_checks("ssh", "nat")`` has these look for themselves,
    and without a name all of them do."""
    real, stubs = _checks_of_a_set_up_host()

    def use(*keys: str) -> None:
        picked = {k: real[k] for k in keys or real}
        monkeypatch.setattr("ltvm_pkg.host_checks.CHECKS", stubs | picked)

    return use


@pytest.fixture(autouse=True)
def _isolate_l3(_scratch_base: Path) -> object:
    """An empty cache sysfs: no L3 groups, so no launch is L3 bound
    and none samples /proc/stat, whatever host runs the suite."""
    tmp = _scratch(_scratch_base, "l3")
    with patch("ltvm_pkg.l3_bind.SYS_CPU", tmp):
        yield


@pytest.fixture(autouse=True)
def _isolate_ksm(_scratch_base: Path) -> object:
    """Keep doctor, install and the memory check off the host's real KSM.

    A --fix test would otherwise turn on the real scanner and write the
    real /etc/tmpfiles.d line.  No ksm dir reads as a kernel without KSM.
    """
    tmp = _scratch(_scratch_base, "ksm")
    with (
        patch("ltvm_pkg.host_ksm.KSM_DIR", tmp / "ksm"),
        patch("ltvm_pkg.host_ksm.TMPFILES", tmp / "ltvm-ksm.conf"),
        patch("ltvm_pkg.host_ksm.TMPFILES_DIRS", (tmp,)),
        patch("ltvm_pkg.host_ksm.PROC", tmp / "proc"),
        patch("ltvm_pkg.host_ksm.ksmtuned_active", new=_returns(False)),
        patch("ltvm_pkg.host_ksm.ksmtuned_installed", new=_returns(True)),
    ):
        yield


@pytest.fixture(autouse=True)
def _isolate_map_count(_scratch_base: Path) -> object:
    """Keep doctor, install and forks off the host's real
    vm.max_map_count and /etc/sysctl.d.  No file reads as macOS."""
    tmp = _scratch(_scratch_base, "map-count")
    with (
        patch("ltvm_pkg.host_map_count.SYSCTL", tmp / "max_map_count"),
        patch("ltvm_pkg.host_map_count.CONF", tmp / "00-ltvm-map-count.conf"),
        patch("ltvm_pkg.host_map_count.SYSCTL_DIRS", (tmp,)),
    ):
        yield


@pytest.fixture(autouse=True)
def _neutralize_podman_preflight() -> object:
    """Suppress the macOS podman-machine preflight for unit tests.

    On Darwin, build commands call ``check_podman_machine_macos`` which
    would fail tests that don't mock podman. The tests already stub the
    actual build functions, so the preflight is orthogonal.  So is the
    machine's memory, which doctor and kernel builds ask podman for;
    tests/test_podman_machine_memory.py puts that back.
    """
    with (
        patch("ltvm_pkg.host_setup.small_podman_machine", new=_returns(None)),
        patch(
            "ltvm_pkg.cli.build.check_podman_machine_macos",
            new=_returns(None),
        ),
        patch("ltvm_pkg.release_package._ensure_podman", new=_returns(None)),
    ):
        yield


@pytest.fixture(autouse=True)
def _isolate_podman_usage_lock(
    _scratch_base: Path,
) -> object:
    """Keep the podman usage lock off the real one in /tmp.

    A test that took the real lock would keep a real build's auto-stop
    from stopping the machine, and one that probed it would see a real
    build's hold.  Each test starts with no hold, and drops any it took.
    """
    import os

    import ltvm_pkg.host_setup as hs

    lock = _scratch(_scratch_base, "podman-lock") / "podman.lock"
    hs._usage_fd = None
    # Nor may a test start the detached idle-stop waiter for real, nor
    # the last start's rescue (a real Popen of `podman machine start`):
    # it is a plain start here.  Tuning the machine's boot after a start
    # is one more podman command the start tests would have to script.
    with (
        patch.object(hs, "_podman_lock_path", lambda: lock),
        patch.object(hs, "schedule_idle_stop", new=_returns()),
        patch("ltvm_pkg.cli.build.schedule_idle_stop", new=_returns()),
        patch.object(
            hs,
            "_start_rescuing",
            lambda: hs._podman_machine_cmd("start", timeout=180),
        ),
        patch.object(hs, "_tune_machine_boot", new_callable=Mock),
    ):
        yield
    if hs._usage_fd is not None:
        os.close(hs._usage_fd)
        hs._usage_fd = None


@pytest.fixture(autouse=True)
def _neutralize_podman_graph_root() -> object:
    """Keep podman_store from asking the real podman where its store is.
    Its lock is in the state directory, which is scratch already."""
    with patch("ltvm_pkg.podman_store._graph_root", new=_returns("/store")):
        yield


@pytest.fixture(autouse=True)
def _neutralize_container_preflight() -> object:
    """Suppress the build-container-exists preflight for unit tests.

    Build commands short-circuit when `podman image exists <tag>` fails.
    Most tests mock the actual build functions and don't care about
    podman state, so treat the preflight as a pass unless a test opts
    out by re-patching ``_preflight_container``.
    """
    with patch("ltvm_pkg.cli.build._preflight_container", new=_returns(None)):
        yield


@pytest.fixture(autouse=True)
def _neutralize_ssh_config_check() -> object:
    """Keep `ltvm doctor` off the host's real ssh and its config.

    tests/test_vm_doctor.py::TestDoctorSshClientConfig opts back in.
    """
    with patch(
        "ltvm_pkg.vm_commands.ssh_client_config_error", new=_returns(None)
    ):
        yield


@pytest.fixture(autouse=True)
def _classic_privileges() -> object:
    """Pin the sudo path, whatever the test host's own setup.

    A host installed for unprivileged VMs would otherwise switch launch,
    DNS and CLI code to it.  tests/test_rootless.py opts back in.
    """
    from ltvm_pkg import rootless

    with (
        patch.object(
            rootless,
            "readiness",
            new=_returns(rootless.Readiness(problems=["disabled in tests"])),
        ),
        patch.object(rootless, "hosts_dir_writable", new=_returns(False)),
        patch.object(rootless, "hosts_entries", new=_returns([])),
    ):
        yield


@pytest.fixture
def tmp_targets(tmp_path: Path) -> Path:
    """Create a minimal targets/ tree for TargetConfig tests."""
    common = tmp_path / "targets" / "common"
    common.mkdir(parents=True)
    (common / "packages-base.txt").write_text("bash\ncoreutils\n")
    (common / "packages-dev.txt").write_text("gcc\nmake\n")
    (common / "packages-test.txt").write_text("fio\nattr\n")
    (common / "packages-debug.txt").write_text("gdb\nstrace\n")
    (common / "packages-server.txt").write_text("nfs-utils\n")
    (common / "kernel-config.fragment").write_text(
        "CONFIG_VIRTIO=y\nCONFIG_9P_FS=y\n"
    )

    rocky9 = tmp_path / "targets" / "rocky9"
    rocky9.mkdir(parents=True)

    # Populate rocky9 with real Dockerfiles for tests that read them.
    # Fall back to stubs if the real files aren't present (e.g. CI).
    _real_targets = Path(__file__).parent.parent / "targets"
    for df in ("container.Dockerfile", "image.Dockerfile"):
        real = _real_targets / "rocky9" / df
        if real.exists():
            (rocky9 / df).write_text(real.read_text())
        else:
            (rocky9 / df).write_text("FROM rockylinux:9.7\n# stub\n")

    _write_targets_yaml(tmp_path / "targets")

    # Also create output dir
    (tmp_path / "artifacts" / "rocky9").mkdir(parents=True)

    return tmp_path


@pytest.fixture
def lustre_tree(tmp_path: Path) -> Path:
    """Create a minimal mock Lustre source tree."""
    lt = tmp_path / "lustre-release"
    targets_dir = lt / "lustre" / "kernel_patches" / "targets"
    targets_dir.mkdir(parents=True)

    configs_dir = lt / "lustre" / "kernel_patches" / "kernel_configs"
    configs_dir.mkdir(parents=True)

    series_dir = lt / "lustre" / "kernel_patches" / "series"
    series_dir.mkdir(parents=True)

    patches_dir = lt / "lustre" / "kernel_patches" / "patches"
    patches_dir.mkdir(parents=True)

    # Write a .target file
    (targets_dir / "5.14-rhel9.7.target").write_text(
        textwrap.dedent("""\
            lnxmaj=5.14.0
            lnxrel=503.26.1.el9_7
            SERIES=5.14-rhel9.7.series
        """)
    )

    # Kernel config
    (configs_dir / "kernel-5.14.0-5.14-rhel9.7-x86_64.config").write_text(
        "# kernel config\nCONFIG_X86=y\n"
    )

    # Series file with patches
    (series_dir / "5.14-rhel9.7.series").write_text(
        "patch1.patch\npatch2.patch\n"
    )

    # Patch files
    (patches_dir / "patch1.patch").write_text("--- a/foo\n+++ b/foo\n")
    (patches_dir / "patch2.patch").write_text("--- a/bar\n+++ b/bar\n")

    return lt


def make_fake_ko(modinfo: dict[str, str]) -> bytes:
    """Build a minimal ELF64 .ko carrying a .modinfo section.

    read_modinfo_field parses the real .modinfo section rather than
    scanning the whole file, because a whole-file scan matches the
    needle inside longer keys ("version=" within "rhelversion=") and
    inside ordinary string constants.  So tests need a genuine ELF, not
    a blob with key=value bytes in it.
    """
    import struct

    entries = b"".join(
        f"{k}={v}".encode() + b"\x00" for k, v in modinfo.items()
    )
    shstrtab = b"\x00.modinfo\x00.shstrtab\x00"
    ehsize, shentsize, shnum = 64, 64, 3
    shoff = ehsize
    body_off = shoff + shentsize * shnum
    modinfo_off = body_off
    shstrtab_off = modinfo_off + len(entries)

    eh = bytearray(ehsize)
    eh[0:4] = b"\x7fELF"
    eh[4] = 2  # ELFCLASS64
    eh[5] = 1  # little endian
    eh[6] = 1  # EV_CURRENT
    struct.pack_into("<H", eh, 0x10, 1)  # e_type = ET_REL
    struct.pack_into("<Q", eh, 0x28, shoff)  # e_shoff
    struct.pack_into("<HHH", eh, 0x3A, shentsize, shnum, 2)

    def sh(name_off: int, off: int, size: int) -> bytes:
        s = bytearray(shentsize)
        struct.pack_into("<I", s, 0x00, name_off)
        struct.pack_into("<I", s, 0x04, 1)  # SHT_PROGBITS
        struct.pack_into("<QQ", s, 0x18, off, size)
        return bytes(s)

    return b"".join(
        [
            bytes(eh),
            sh(0, 0, 0),  # SHN_UNDEF
            sh(1, modinfo_off, len(entries)),  # ".modinfo"
            sh(10, shstrtab_off, len(shstrtab)),  # ".shstrtab"
            entries,
            shstrtab,
        ]
    )


@pytest.fixture(autouse=True)
def _no_guest_to_learn_from() -> object:
    """Keep a deploy from reading a node's cfg/local.sh over ssh before it
    starts: the tests' VMs and clusters have no real nodes.
    tests/test_lustre_record.py covers what it does with the file.
    """
    with patch("ltvm_pkg.lustre_deploy.read_local_sh", new=_returns("")):
        yield


@pytest.fixture
def fake_nodes(monkeypatch: pytest.MonkeyPatch) -> FakeNodes:
    """`ltvm cluster create` makes no VMs, only their records."""
    from tests.cluster_nodes import FakeNodes

    fake = FakeNodes()
    monkeypatch.setattr("ltvm_pkg.vm_create.create_nodes", fake)
    monkeypatch.setattr(
        "ltvm_pkg.vm_cluster._distribute_cluster_hosts", _returns([])
    )
    return fake


@pytest.fixture(autouse=True)
def _a_host_with_64_gib(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host's memory is the same everywhere.  CI's Mac has 7 GiB, so a
    test that made two VMs without a word about memory failed there and
    nowhere else.  A test about the memory itself gives its own."""
    from ltvm_pkg import mac_host, meminfo

    file = tmp_path_factory.getbasetemp() / "meminfo-64g"
    if not file.exists():
        file.write_text(
            f"MemTotal: {64 << 20} kB\nMemAvailable: {48 << 20} kB\n"
        )
    monkeypatch.setattr(meminfo, "MEMINFO", file)
    sysctl = mac_host.sysctl_int
    monkeypatch.setattr(
        mac_host,
        "sysctl_int",
        lambda name: 64 << 30 if name == "hw.memsize" else sysctl(name),
    )


@pytest.fixture(autouse=True)
def _neutralize_guest_memory_budget() -> object:
    """Keep the host's RAM out of `list` and the cluster create preflight.

    Tests that check either patch it with a budget of their own.
    """
    with patch("ltvm_pkg.host_memory.guest_memory_budget", new=_returns(None)):
        yield


@pytest.fixture(autouse=True)
def _neutralize_live_host_memory() -> object:
    """Keep the host's podman machine, live memory and CPU busy share
    out of every launch check.  TestPodmanMachineMemory and TestLiveShortfall patch
    them back.
    """
    with (
        patch("ltvm_pkg.host_memory.podman_machine_memory", new=_returns([])),
        patch("ltvm_pkg.host_memory.live_memory", new=_returns(None)),
        patch("ltvm_pkg.mem_packing.cpu_busy", new=_returns(None)),
        patch(
            "ltvm_pkg.page_reporting.macos_qemu_releases", new=_returns(False)
        ),
        patch.dict("ltvm_pkg.mem_packing._pss", clear=True),
        # The readers of /proc, which tests give a /proc of their own:
        # tests/test_mac_host.py covers what macOS reads instead.
        patch("ltvm_pkg.mem_packing.is_macos", new=_returns(False)),
        patch("ltvm_pkg.mem_pool.is_macos", new=_returns(False)),
        patch("ltvm_pkg.mem_watch.is_macos", new=_returns(False)),
        patch("ltvm_pkg.disk_usage.is_macos", new=_returns(False)),
        patch("ltvm_pkg.resource_estimate.is_macos", new=_returns(False)),
    ):
        yield


def _roomy_host(
    target: float, owner: str | None, disk: dict, caps: dict
) -> object:
    from ltvm_pkg import suite_schedule

    return suite_schedule.Host(1 << 20, 1000, 4000, disk, caps)


@pytest.fixture(autouse=True)
def _queues_plan_for_a_big_host() -> object:
    """A suite queue starts the machines its host has room for.  With no
    memory to read (above) that is one at a time; here only the caps and
    the disks a test sets hold a machine back."""
    with patch("ltvm_pkg.suite_schedule.host", new=_roomy_host):
        yield


@pytest.fixture(autouse=True)
def _neutralize_ensure_pdsh() -> object:
    """Keep cluster deploy from installing pdsh over ssh on fake nodes.

    tests/test_cluster_logic.py::TestEnsurePdsh covers it.
    """
    with patch(
        "ltvm_pkg.vm_cluster._ensure_pdsh",
        new=lambda name, *a, **k: (name, 0, ""),
    ):
        yield


@pytest.fixture(autouse=True)
def _neutralize_guest_helpers() -> object:
    """Keep cluster deploy from writing the guest helpers over ssh."""
    with patch(
        "ltvm_pkg.vm_cluster._install_guest_helpers",
        new=lambda name, *a, **k: (name, 0, ""),
    ):
        yield


@pytest.fixture(autouse=True)
def _neutralize_unmount_clients() -> object:
    """Keep cluster mounts, deploys and suites from an ssh to fake nodes.

    tests/test_deploy.py covers it.
    """
    with (
        patch("ltvm_pkg.deploy.unmount_clients", new=_returns()),
        patch("ltvm_pkg.lustre_deploy.unmount_clients", new=_returns()),
    ):
        yield


@pytest.fixture(autouse=True)
def _fake_nodes_are_up() -> object:
    """A fake VM has no QEMU, which every deploy and mount asks for, and
    no guest for a deploy's last question to it.

    tests/test_lustre_mount.py covers both.
    """
    with (
        patch("ltvm_pkg.lustre_mount.require_up", new=_returns()),
        patch("ltvm_pkg.lustre_mount._leave_unmounted", new=_returns()),
    ):
        yield


@pytest.fixture(autouse=True)
def _neutralize_shared_nfs() -> object:
    """Keep cluster deploy from setting up NFS on fake nodes."""
    with patch("ltvm_pkg.vm_cluster._setup_shared_nfs", new=_returns(False)):
        yield


@pytest.fixture(autouse=True)
def _neutralize_lustre_state() -> object:
    """Keep cluster status from probing fake nodes over ssh.

    tests/test_cluster_lustre_state.py covers it.
    """
    with patch("ltvm_pkg.cluster_lustre_state.lustre_state", new=_returns([])):
        yield


@pytest.fixture(autouse=True)
def _neutralize_podman_gc() -> object:
    """Keep the builds' and clean's podman image cleanup off real podman.

    Every podman call in podman_gc goes through _podman; with it
    returning None the store looks empty.  tests/test_podman_gc.py
    patches it again for its own cases.
    """
    with patch("ltvm_pkg.podman_gc._podman", new=_returns(None)):
        yield


@pytest.fixture(autouse=True)
def _neutralize_orphan_builds() -> object:
    """Keep Lustre builds from asking real podman for a killed build's
    container.  tests/test_staging_stamp.py covers the real function."""
    with patch(
        "ltvm_pkg.lustre_build._remove_orphan_build", new=_returns(None)
    ):
        yield


@pytest.fixture(autouse=True)
def _neutralize_host_clean_state() -> object:
    """Keep the host's VMs, disk and image files out of clean and builds.

    `ltvm clean` lists the host's idle VMs, builds warn on a nearly full
    disk, and an image build prunes the image files no overlay on the
    host uses.  Each has its own tests.
    """
    with (
        patch("ltvm_pkg.cli.clean._idle_vms", new=_returns([])),
        patch("ltvm_pkg.cli.build._warn_low_disk", new=_returns()),
        patch("ltvm_pkg.image_build.prune_superseded", new=_returns(0)),
    ):
        yield


@pytest.fixture(autouse=True)
def _neutralize_default_branch_check() -> object:
    """Keep publish and promote off origin, GitHub and the state of this
    checkout: the default branch is not fetched (unknown, so a publish
    under test makes a draft unless a test says otherwise), gh reports
    no release of any tag, and the checkout reads as clean, its release
    inputs all committed.
    tests/test_keyed_releases.py covers each."""
    with (
        patch("ltvm_pkg.release_tags.default_branch_head", new=_returns(None)),
        patch("ltvm_pkg.release_tags.checkout_problem", new=_returns(None)),
        patch(
            "ltvm_pkg.release_tags.uncommitted_inputs",
            new=lambda ids: {tuple(i): [] for i in ids},
        ),
        patch(
            "ltvm_pkg.cli._gh_release_info",
            new=_returns({"state": "absent", "body": "", "assets": []}),
        ),
    ):
        yield


def _no_real_github(event: str, args: tuple) -> None:
    """Fail a test that starts a real `gh`, or fetches from GitHub.

    An audit hook sees the process or the request itself, so it holds
    whatever name the code under test calls it by.  pytest.fail is no
    Exception, so the code cannot take it for a network error.
    """
    if event == "subprocess.Popen":
        argv = args[1] if isinstance(args[1], (list, tuple)) else [args[1]]
        words = [os.fsdecode(a) for a in argv]
        tool = Path(words[0]).name
        if tool != "gh" and not (
            tool == "curl" and any("github" in w for w in words)
        ):
            return
        # A stand-in a test wrote under its own temporary directory.
        found = shutil.which(words[0])
        if found and Path(found).resolve().is_relative_to(
            Path(tempfile.gettempdir()).resolve()
        ):
            return
    elif event == "urllib.Request" and "github" in args[0]:
        words = [args[0]]
    else:
        return
    pytest.fail(f"a unit test reached for the real GitHub: {words}")


sys.addaudithook(_no_real_github)


@pytest.fixture
def reserved_packing(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """``[memory] packing = reserved``, for the tests of that count:
    pooled is the default."""
    site = tmp_path_factory.mktemp("site") / "ltvm.conf"
    site.write_text("[memory]\npacking = reserved\n")
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(site))
    return site


_ORDINARY_UID = 1000


@pytest.fixture
def ordinary_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not root, for tests of what ltvm does for a user who is not.

    It changes something only where root runs the suite, as in a
    container.  Anyone else stays who they are, since the files a test
    makes are theirs.
    """
    if os.geteuid() == 0:
        monkeypatch.setattr(os, "geteuid", lambda: _ORDINARY_UID)
        monkeypatch.setattr(os, "getuid", lambda: _ORDINARY_UID)


def mounted_src(cmd: list[str]) -> Path:
    """The sources that a ``podman run`` of module_build mounts."""
    [src] = [a for a in cmd if a.endswith(":/src")]
    return Path(src.removesuffix(":/src"))


def finish_script(cmd: list[str]) -> None:
    """Do the last thing that the script of a ``podman run`` of
    module_build does, which says that it got there."""
    assert cmd[-1].endswith(" && touch /ltvm-built/yes")
    [d] = [a for a in cmd if a.endswith(":/ltvm-built")]
    (Path(d.removesuffix(":/ltvm-built")) / "yes").touch()


def users_own(path: Path) -> Path:
    """*path*, which the test made, as a user's: root gives it away."""
    if path.stat().st_uid == 0:
        os.chown(path, _ORDINARY_UID, -1)
    return path


class Owners:
    """Who owns which file, as root sees it and sets it, in a test that
    may run as anyone.  A file is root's until it is given away."""

    USER, OTHER = 4001, 4002

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._owner: dict[tuple[int, int], int] = {}
        # Open, so that no later file gets the inode of one given away.
        self._held: list[int] = []
        self.me = 0
        self._stat = os.stat
        fstat, lstat = os.fstat, os.lstat

        def owned(real: Any) -> Any:
            def call(*args: Any, **kw: Any) -> Any:
                st = real(*args, **kw)
                uid = self._owner.get((st.st_dev, st.st_ino), 0)
                fields = {n: getattr(st, n) for n in dir(st) if n[:3] == "st_"}
                return SimpleNamespace(**{**fields, "st_uid": uid})

            return call

        for name, real in (
            ("stat", self._stat),
            ("lstat", lstat),
            ("fstat", fstat),
        ):
            monkeypatch.setattr(os, name, owned(real))
        monkeypatch.setattr(Path, "stat", lambda p, **kw: os.stat(p, **kw))
        monkeypatch.setattr(Path, "lstat", lambda p: os.lstat(p))
        monkeypatch.setattr(os, "chown", self.chown)
        monkeypatch.setattr(os, "fchown", self.chown)
        monkeypatch.setattr(os, "geteuid", lambda: self.me)
        monkeypatch.setattr(os, "getuid", lambda: self.me)

    def chown(
        self,
        path: Any,
        uid: int,
        gid: int = -1,
        *,
        dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        if uid == -1:
            return
        if isinstance(path, int):
            # not a dup(), which would keep a lock on it held
            path = f"/proc/self/fd/{path}"
        flags = os.O_PATH | (0 if follow_symlinks else os.O_NOFOLLOW)
        fd = os.open(path, flags, dir_fd=dir_fd)
        self._held.append(fd)
        st = self._stat(fd)
        self._owner[st.st_dev, st.st_ino] = uid

    def give_tree(self, top: Path, uid: int) -> None:
        for p in (top, *top.rglob("*")):
            self.chown(p, uid, follow_symlinks=False)

    def of_tree(self, top: Path) -> set[int]:
        """Who owns something in the tree at *top*."""
        return {p.lstat().st_uid for p in (top, *top.rglob("*"))}

    def close(self) -> None:
        for fd in self._held:
            os.close(fd)


@pytest.fixture
def owners(monkeypatch: pytest.MonkeyPatch) -> Iterator[Owners]:
    """ltvm run as root, for what a command does under sudo."""
    if not hasattr(os, "O_PATH"):
        pytest.skip("needs O_PATH; rootful podman is Linux's as well")
    o = Owners(monkeypatch)
    yield o
    o.close()


@contextlib.contextmanager
def unwritable(directory: Path) -> Iterator[None]:
    """*directory* without write permission, which root is told of too."""
    real = os.access

    def access(path: Any, mode: int, **kw: Any) -> bool:
        if str(path) == str(directory) and mode & os.W_OK:
            return False
        return real(path, mode, **kw)

    directory.chmod(0o555)
    try:
        with (
            patch.object(os, "access", access)
            if real(directory, os.W_OK)
            else contextlib.nullcontext()
        ):
            yield
    finally:
        directory.chmod(0o755)
