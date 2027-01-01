"""A fetch and the commands that use what it replaces."""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from ltvm_pkg import cli as cli_mod
from ltvm_pkg import (
    deploy,
    host_setup,
    image_build,
    image_export,
    kernel_build,
    lnd_deps,
    lustre_build,
    lustre_deploy,
    mofed_kmod_build,
    zfs_build,
)
from ltvm_pkg import release_package as rp
from ltvm_pkg.cli import EXIT_ERROR, EXIT_OK
from ltvm_pkg.cli import build as cli_build
from ltvm_pkg.cli import deploy as cli_deploy
from ltvm_pkg.cli import fetch as cli_fetch
from ltvm_pkg.cli.shared_args import shared_parents
from tests.test_fetch_install import (
    K7,
    KDIR,
    Releases,
    releases,
    root,
)
from tests.test_package import needs_host_tools
from tests.test_vm_create_phases import _create_args

__all__ = ["releases", "root"]
# Taken at import, before conftest and the root fixture replace them.
real_ensure_podman = rp._ensure_podman
real_load = rp.load_container_archive
pytestmark = needs_host_tools

# Long enough for a fetch of these tiny files to finish if it can.
MOMENT = 0.4


class Done(Exception):
    """Ends a stubbed command after its long step."""


class Step:
    """A command's long step: says it is running, and runs until told."""

    def __init__(self) -> None:
        self.running = threading.Event()
        self.finish = threading.Event()

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.running.set()
        assert self.finish.wait(30)
        raise Done


class Config:
    """A TargetConfig whose first use is the long step."""

    def __init__(self, root: Path, step: Step) -> None:
        self.output_dir = root
        self._step = step

    def __getattr__(self, name: str) -> Any:
        return self._step()


def _thread(fn: Callable[[], Any]) -> threading.Thread:
    def run() -> None:
        try:
            fn()
        except Done:
            pass

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Returns when *thread* has said *times* times that it waits for the lock,
    or has ended."""
    from ltvm_pkg import artifact_lock

    said: list[str] = []
    real = artifact_lock._holders

    def holders(st: os.stat_result) -> list[str]:
        who = real(st)
        said.append(threading.current_thread().name)
        return who

    monkeypatch.setattr(artifact_lock, "_holders", holders)

    def wait(thread: threading.Thread, times: int = 1) -> None:
        deadline = time.monotonic() + 30
        while len(said) < times and thread.is_alive():
            assert time.monotonic() < deadline
            time.sleep(0.01)

    return wait


def _vmlinuz(root: Path) -> str:
    return (root / "kernels" / KDIR[K7] / "vmlinuz").read_text()


def _lustre(root: Path, step: Step, mp: pytest.MonkeyPatch) -> Any:
    tree = root.parent.parent.parent / "lustre-release"
    (tree / "lustre" / "kernel_patches").mkdir(parents=True)
    build_tree = root / "kernels" / KDIR[K7] / "build-tree"
    build_tree.mkdir()
    (build_tree / "Module.symvers").touch()
    mp.setattr(lustre_build, "_kernel_release", step)
    return lustre_build.build_lustre(tree, build_tree)


def _image(root: Path, step: Step, mp: pytest.MonkeyPatch) -> Any:
    mp.setattr(image_build, "_check_mke2fs", lambda: None)
    return image_build.build_image(Config(root, step))  # type: ignore[arg-type]


def _snapshot(root: Path, step: Step, mp: pytest.MonkeyPatch) -> Any:
    mp.setattr(rp, "_resolve_kernel", step)
    return rp.snapshot_lustre("/tree", root, "rocky9")


def _package(root: Path, step: Step, mp: pytest.MonkeyPatch) -> Any:
    mp.setattr(rp, "export_build_container", step)
    return rp.package_target("rocky9", root)


def _load(root: Path, step: Step, mp: pytest.MonkeyPatch) -> Any:
    fetchs = rp.load_container_archive

    def load(archive: Path, tag: str) -> str:
        return step() if tag == "saved" else fetchs(archive, tag)

    mp.setattr(rp, "load_container_archive", load)
    tc = SimpleNamespace(
        container_output_dir=lambda: root / "container", container_tag="saved"
    )
    return rp.load_saved_container(tc)  # type: ignore[arg-type]


def _deploy(root: Path, step: Step, mp: pytest.MonkeyPatch) -> Any:
    mp.setattr(deploy, "fork_source_ssh", step)
    vm = SimpleNamespace(name="co1-single", ost_pi=False)
    staging = root / "kernels" / KDIR[K7] / "lustre-artifacts"
    return deploy.deploy_to_vm(vm, staging)  # type: ignore[arg-type]


def _deploy_zfs(root: Path, step: Step, mp: pytest.MonkeyPatch) -> Any:
    mp.setattr(deploy, "fork_source_ssh", step)
    vm = SimpleNamespace(name="co1-single", ost_pi=False)
    return deploy.deploy_to_vm(
        vm,  # type: ignore[arg-type]
        Path("/tree/.ltvm-staging"),
        zfs_staging=root / "kernels" / KDIR[K7] / "zfs" / "2.3" / "staging",
    )


def _export(root: Path, step: Step, mp: pytest.MonkeyPatch) -> Any:
    mp.setattr(image_export, "_check_host_tools", lambda *a: MagicMock())
    return image_export.export_image(
        Config(root, step),  # type: ignore[arg-type]
        None,
        Path("/out"),
    )


def _of_config(fn: Callable[..., Any], *args: Any) -> Callable[..., Any]:
    def use(root: Path, step: Step, mp: pytest.MonkeyPatch) -> Any:
        return fn(Config(root, step), *args)

    return use


USERS: dict[str, Callable[..., Any]] = {
    "kernel": _of_config(kernel_build.build_kernel, None),
    "zfs": _of_config(zfs_build.build_zfs),
    "mofed": _of_config(mofed_kmod_build.build_mofed_kmods),
    "kfabric": _of_config(lnd_deps.ensure_kfabric, None),
    "container": _of_config(cli_build._do_build_container),
    "load": _load,
    "export": _export,
    "lustre": _lustre,
    "image": _image,
    "snapshot": _snapshot,
    "package": _package,
    "deploy": _deploy,
    "deploy-zfs": _deploy_zfs,
}


@pytest.mark.parametrize("user", USERS)
def test_a_fetch_waits_for_what_uses_the_artifacts(
    root: Path,
    releases: Releases,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    waits: Callable[..., None],
    user: str,
) -> None:
    assert releases.fetch(K7) == EXIT_OK
    step = Step()
    using = _thread(lambda: USERS[user](root, step, monkeypatch))
    assert step.running.wait(10)

    rcs: list[int] = []
    fetch = _thread(
        lambda: rcs.append(
            releases.fetch(K7, build="b2", replace=True, force=True)
        )
    )
    waits(fetch)
    during = _vmlinuz(root) if not rcs else "fetched"
    step.finish.set()
    using.join(10)
    fetch.join(10)

    assert during == "vmlinuz b1"
    assert rcs == [EXIT_OK]
    assert _vmlinuz(root) == "vmlinuz b2"
    assert "waiting for what uses rocky9-x86_64" in capsys.readouterr().err


@pytest.mark.parametrize("user", USERS)
def test_what_uses_the_artifacts_waits_for_an_install(
    root: Path,
    releases: Releases,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    waits: Callable[..., None],
    user: str,
) -> None:
    assert releases.fetch(K7) == EXIT_OK
    step = Step()
    step.finish.set()
    started: list[threading.Thread] = []
    early: list[bool] = []

    def installed(target_dir: Path) -> None:
        started.append(
            _thread(lambda: USERS[user](root, step, monkeypatch)),
        )
        waits(started[0])
        early.append(step.running.is_set())

    monkeypatch.setattr(rp, "share_base_images", installed)
    assert releases.fetch(K7, build="b2", replace=True, force=True) == EXIT_OK
    started[0].join(10)
    assert early == [False]
    assert step.running.is_set()
    assert "a fetch of rocky9-x86_64" in capsys.readouterr().err


def test_users_do_not_wait_for_each_other(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert releases.fetch(K7) == EXIT_OK
    kernel, stream = Step(), Step()
    threads = [
        _thread(lambda: USERS["kernel"](root, kernel, monkeypatch)),
        _thread(lambda: USERS["deploy"](root, stream, monkeypatch)),
    ]
    both = kernel.running.wait(10) and stream.running.wait(10)
    kernel.finish.set()
    stream.finish.set()
    for t in threads:
        t.join(10)
    assert both


def _between_steps(
    root: Path, releases: Releases
) -> tuple[Callable[..., Any], Callable[[], None], list[str]]:
    """Two steps of one command, with a fetch started in the first; the
    kernel each step saw."""
    seen: list[str] = []
    fetches: list[threading.Thread] = []

    def step(*args: Any, **kwargs: Any) -> Any:
        if not fetches:
            fetches.append(
                _thread(
                    lambda: releases.fetch(
                        K7, build="b2", replace=True, force=True
                    )
                )
            )
            fetches[0].join(MOMENT)
        seen.append(_vmlinuz(root))

    def finish() -> None:
        fetches[0].join(10)
        assert _vmlinuz(root) == "vmlinuz b2"

    return step, finish, seen


# The options of every command that builds Lustre, none given.
LUSTRE_OPTIONS = {
    **vars(shared_parents().lustre.parse_args([])),
    **vars(shared_parents().zfs.parse_args([])),
}


def _build_args(**kw: Any) -> argparse.Namespace:
    return argparse.Namespace(
        json=True,
        target="rocky9",
        arch="x86_64",
        variant="base",
        kernel=KDIR[K7],
        lustre_tree="/tree",
        force=False,
        force_compat=False,
        yes=True,
        **LUSTRE_OPTIONS,
        **kw,
    )


@pytest.fixture
def build_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_build, "_preflight_podman", lambda *a, **k: None)
    monkeypatch.setattr(cli_build, "_preflight_container", lambda *a: None)
    monkeypatch.setattr(cli_mod, "_gate_lustre_validation", lambda *a, **k: 0)
    monkeypatch.setattr(
        cli_mod, "_resolve_lustre_tree", lambda t: (Path("/tree"), None)
    )


def test_build_all_keeps_a_fetch_out_between_its_steps(
    root: Path,
    releases: Releases,
    monkeypatch: pytest.MonkeyPatch,
    build_stubs: None,
) -> None:
    assert releases.fetch(K7) == EXIT_OK
    step, finish, seen = _between_steps(root, releases)
    monkeypatch.setattr(cli_mod, "_do_build_container", lambda tc: "tag")
    monkeypatch.setattr(
        cli_mod,
        "build_kernel",
        lambda *a, **k: step() or {"kernel_dir": KDIR[K7]},
    )
    monkeypatch.setattr(cli_mod, "build_image", step)
    assert cli_build.cmd_build_all(_build_args(skip_lustre=True)) == EXIT_OK
    finish()
    assert seen == ["vmlinuz b1", "vmlinuz b1"]


def test_build_lustre_keeps_a_fetch_out_between_zfs_and_lustre(
    root: Path,
    releases: Releases,
    monkeypatch: pytest.MonkeyPatch,
    build_stubs: None,
) -> None:
    assert releases.fetch(K7) == EXIT_OK
    (root / "kernels" / KDIR[K7] / "build-tree").mkdir()
    step, finish, seen = _between_steps(root, releases)
    monkeypatch.setattr(
        cli_build, "_resolve_zfs", lambda *a, **k: step() or (None, None, None)
    )
    monkeypatch.setattr(cli_mod, "build_lustre", lambda *a, **k: step() or {})
    assert cli_build.cmd_build_lustre(_build_args()) == EXIT_OK
    finish()
    assert seen == ["vmlinuz b1", "vmlinuz b1"]


def test_publish_packs_what_it_checked_and_uploads_unlocked(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ltvm_pkg import release_tags as rt

    assert releases.fetch(K7) == EXIT_OK
    step, finish, seen = _between_steps(root, releases)
    monkeypatch.setattr(rt, "checkout_problem", lambda: None)
    monkeypatch.setattr(cli_fetch, "_uncommitted_problem", lambda *a: None)
    monkeypatch.setattr(rt, "release_key", lambda *a: "0123456789")
    monkeypatch.setattr(rt, "default_branch_position", lambda: "off")
    monkeypatch.setattr(rt, "release_notes", lambda *a, **k: "")
    monkeypatch.setattr(cli_fetch, "_publish_refusal", lambda *a: None)
    monkeypatch.setattr(
        cli_mod,
        "_publish_input_mismatches",
        lambda *a, **k: step() or [],
        raising=False,
    )
    name = rp._manifest_name("rocky9", "x86_64", K7, "base")
    monkeypatch.setattr(
        cli_mod,
        "package_target",
        lambda *a, **k: step() or {"manifest": Path(name)},
    )

    def upload(*args: Any, **kwargs: Any) -> tuple[int, str]:
        finish()  # the fetch gets in while this runs
        return 1, "stop here"

    monkeypatch.setattr(cli_mod, "_gh_release_upload", upload)
    args = _build_args(no_lustre=True)
    args.lustre_tree = None
    assert cli_fetch.cmd_publish(args) == EXIT_ERROR
    assert seen == ["vmlinuz b1", "vmlinuz b1"]


def test_a_bundled_deploy_reads_its_meta_under_the_lock(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kernel and ZFS it goes by are those of what it streams."""
    assert releases.fetch(K7) == EXIT_OK
    snap = root / "kernels" / KDIR[K7] / "lustre-artifacts"
    snap.mkdir()
    (snap / ".ltvm-snapshot.json").write_text("{}")
    step, finish, seen = _between_steps(root, releases)
    vm = SimpleNamespace(
        name="co1-single",
        os_id="rocky9",
        arch="x86_64",
        variant="base",
        kernel=str(snap.parent / "vmlinuz"),
        kver=K7,
        ost_pi=False,
        fork_ram="",
        owner_id="",
        mdt_disks=1,
        ost_disks=2,
        update_deploy=lambda *a: None,
    )
    monkeypatch.setattr("ltvm_pkg.vm_state.VMInfo.load", lambda n: vm)
    for check in ("check", "require_no_deploy", "auto_claim"):
        monkeypatch.setattr(f"ltvm_pkg.vm_claim.{check}", lambda *a: None)
    monkeypatch.setattr(cli_deploy, "read_staging_meta", step)
    monkeypatch.setattr(cli_mod, "deploy_to_vm", step)
    args = argparse.Namespace(
        json=True, vm="co1-single", mount=False, force_compat=False
    )
    assert cli_deploy.cmd_deploy(args) == EXIT_OK
    finish()
    assert seen == ["vmlinuz b1", "vmlinuz b1"]


def _a_running_podman_machine(mp: pytest.MonkeyPatch) -> None:
    mp.setattr(host_setup, "is_macos", lambda: True)
    mp.setattr(host_setup.shutil, "which", lambda name, **k: f"/bin/{name}")
    mp.setattr(host_setup, "_gvproxy_dead", lambda: False)
    mp.setattr(host_setup, "_podman_answers", lambda **k: True)
    real = subprocess.run

    def run(cmd: list[str], **kw: Any) -> Any:
        if cmd[:2] == ["podman", "machine"]:
            return subprocess.CompletedProcess(cmd, 0, '[{"Running": true}]')
        return real(cmd, **kw)

    mp.setattr(subprocess, "run", run)


def test_a_fetch_takes_no_lock_while_it_holds_the_artifacts(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What keeps this lock out of every cycle (artifact_lock)."""
    real_flock, real_close = fcntl.flock, os.close
    holding: list[int] = []
    inside: list[tuple[str, bool]] = []
    taken = 0

    def flock(fd: Any, op: int) -> None:
        nonlocal taken
        n = fd if isinstance(fd, int) else fd.fileno()
        path = os.readlink(f"/proc/self/fd/{n}")
        if holding and op != fcntl.LOCK_UN:
            inside.append((path, bool(op & fcntl.LOCK_NB)))
        real_flock(fd, op)
        if "/.use-" in path:
            holding.append(n)
            taken += 1

    def close(fd: int) -> None:
        real_close(fd)
        if fd in holding:
            holding.remove(fd)

    if not Path("/proc/self/fd").is_dir():
        pytest.skip("needs /proc")

    def ensure() -> None:
        with monkeypatch.context() as m:
            _a_running_podman_machine(m)
            real_ensure_podman()

    monkeypatch.setattr(rp, "_ensure_podman", ensure)
    monkeypatch.setattr(fcntl, "flock", flock)
    monkeypatch.setattr(os, "close", close)
    assert releases.fetch(K7) == EXIT_OK
    assert host_setup._usage_fd is not None
    assert releases.fetch(K7, build="b2", replace=True, force=True) == EXIT_OK
    assert taken == 2
    # Only whether a create has picked something (picked), without a wait.
    assert set(inside) == {(str(root), True)}


@pytest.mark.skipif(
    not Path("/proc/locks").exists(), reason="needs /proc/locks"
)
def test_a_waiting_fetch_names_the_process_and_repeats(
    root: Path,
    releases: Releases,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    waits: Callable[..., None],
) -> None:
    from ltvm_pkg import artifact_lock

    popen = subprocess.Popen
    root.mkdir(parents=True, exist_ok=True)
    code = (
        "import sys; from pathlib import Path\n"
        "from ltvm_pkg import artifact_lock, target_config\n"
        "root = Path(sys.argv[1])\n"
        "target_config.ARTIFACTS_DIR = root.parent.parent\n"
        "with artifact_lock.using(root):\n"
        "    print('held', flush=True); sys.stdin.read()\n"
    )
    monkeypatch.setattr(artifact_lock, "REPORT_SECONDS", 0.05)
    with popen(
        [sys.executable, "-c", code, str(root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        cwd=Path(__file__).parent.parent,
    ) as other:
        assert other.stdout is not None and other.stdin is not None
        assert other.stdout.readline() == "held\n"
        rcs: list[int] = []
        fetch = _thread(lambda: rcs.append(releases.fetch(K7)))
        # The third is said once the second, a repeat, has been printed.
        waits(fetch, 3)
        assert rcs == []
        other.stdin.close()
        fetch.join(10)
    assert rcs == [EXIT_OK]
    err = capfd.readouterr().err
    assert f"pid {other.pid} (" in err
    assert "still waiting for what uses rocky9-x86_64" in err


@pytest.mark.parametrize("why", ["open", "flock"])
def test_where_there_can_be_no_lock_it_warns_once_and_goes_on(
    root: Path,
    releases: Releases,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    why: str,
) -> None:
    from ltvm_pkg import artifact_lock

    monkeypatch.setattr(artifact_lock, "_warned", set())
    if why == "open":
        real_open = os.open

        def refuse(path: Any, *args: Any, **kw: Any) -> int:
            if ".use-" in str(path):
                raise PermissionError(13, "Permission denied")
            return real_open(path, *args, **kw)

        monkeypatch.setattr(os, "open", refuse)
    else:
        real_flock = fcntl.flock

        def unsupported(fd: Any, op: int) -> None:
            if isinstance(fd, int) and ".use-" in os.readlink(
                f"/proc/self/fd/{fd}"
            ):
                raise OSError(95, "Operation not supported")
            real_flock(fd, op)

        if not Path("/proc/self/fd").is_dir():
            pytest.skip("needs /proc")
        monkeypatch.setattr(fcntl, "flock", unsupported)
    assert releases.fetch(K7) == EXIT_OK
    step = Step()
    step.finish.set()
    with pytest.raises(Done):
        USERS["deploy"](root, step, monkeypatch)
    assert capsys.readouterr().err.count("warning: cannot lock") == 1


def test_it_warns_with_what_went_wrong_first(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ltvm_pkg import artifact_lock

    monkeypatch.setattr(artifact_lock, "_warned", set())
    root.mkdir(parents=True, exist_ok=True)
    real_open = os.open

    def full(path: Any, flags: int, *args: Any, **kw: Any) -> int:
        if ".use-" in str(path) and flags & os.O_CREAT:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_open(path, flags, *args, **kw)

    monkeypatch.setattr(os, "open", full)
    with artifact_lock.using(root):
        pass
    err = capsys.readouterr().err
    assert "No space left on device" in err
    assert "No such file" not in err


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_a_shared_tree_this_user_cannot_write_is_no_news(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ltvm_pkg import artifact_lock

    monkeypatch.setattr(artifact_lock, "_warned", set())
    root.mkdir(parents=True, exist_ok=True)
    top = root.parent.parent
    top.chmod(0o555)
    try:
        with artifact_lock.using(root):
            pass
    finally:
        top.chmod(0o755)
    assert capsys.readouterr().err == ""


def test_another_users_lock_file_still_works(root: Path) -> None:
    """Read only, as a file root made is to everyone else."""
    from ltvm_pkg import artifact_lock

    lock = artifact_lock.lock_path(root)
    assert lock is not None
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch(mode=0o444)
    with artifact_lock.replacing(root):
        fd = os.open(lock, os.O_RDONLY)
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        os.close(fd)


def test_nested_use_is_one_hold(root: Path) -> None:
    from ltvm_pkg import artifact_lock

    with artifact_lock.using(root):
        with artifact_lock.using(root / "kernels" / "k"):
            pass
        # Waiting would be for itself.
        with pytest.raises(RuntimeError, match="already held"):
            with artifact_lock.replacing(root):
                pass


def test_outside_the_artifacts_there_is_no_lock(
    root: Path, tmp_path: Path
) -> None:
    from ltvm_pkg import artifact_lock

    assert artifact_lock.lock_path(tmp_path / "tree") is None
    assert artifact_lock.lock_path(root.parent.parent) is None


def test_one_lock_for_both_spellings_of_a_linked_tree(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ltvm_pkg import artifact_lock, target_config

    link = tmp_path / "link"
    link.symlink_to(root.parent.parent)
    monkeypatch.setattr(target_config, "ARTIFACTS_DIR", link)
    lock = link / ".use-rocky9-x86_64.lock"
    assert artifact_lock.lock_path(link / "rocky9" / "x86_64") == lock
    assert artifact_lock.lock_path(root / "kernels") == lock


def test_a_replace_that_waits_has_removed_nothing(
    root: Path,
    releases: Releases,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A build that starts during the download can hold it up for an
    hour, and Ctrl-C must then cost nothing."""
    assert releases.fetch(K7) == EXIT_OK
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    step = Step()
    users: list[threading.Thread] = []
    real = rp._untar_zstd

    def untar(tarball: Path, dest: Path) -> None:
        if not users:
            users.append(
                _thread(lambda: USERS["kernel"](root, step, monkeypatch))
            )
            assert step.running.wait(10)
        real(tarball, dest)

    monkeypatch.setattr(rp, "_untar_zstd", untar)
    real_flock = fcntl.flock

    def interrupted(fd: Any, op: int) -> None:
        if op == fcntl.LOCK_EX and users:
            raise KeyboardInterrupt
        real_flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", interrupted)
    with pytest.raises(KeyboardInterrupt):
        releases.fetch(K7, build="b2", replace=True, force=True)
    step.finish.set()
    users[0].join(10)
    assert "Ctrl-C leaves them as they are" in capsys.readouterr().err
    after = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert after == before


def _slow_podman(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str
) -> Path:
    """A `podman` on PATH that logs its arguments, then runs *script*."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "podman.log"
    podman = bin_dir / "podman"
    podman.write_text(f'#!/bin/sh\necho "$1" >> {log}\n{script}\n')
    podman.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setattr(rp, "load_container_archive", real_load)
    return log


def test_the_container_loads_before_the_artifacts_are_held(
    root: Path,
    releases: Releases,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    waits: Callable[..., None],
) -> None:
    """A load takes minutes; only naming what it loaded needs the lock."""
    assert releases.fetch(K7) == EXIT_OK
    log = _slow_podman(tmp_path, monkeypatch, "echo Loaded image: sha256:abc")
    monkeypatch.setattr(rp, "_names_its_image", lambda a: False)
    step = Step()
    using = _thread(lambda: USERS["kernel"](root, step, monkeypatch))
    assert step.running.wait(10)
    rcs: list[int] = []
    fetch = _thread(
        lambda: rcs.append(
            releases.fetch(K7, build="b2", replace=True, force=True)
        )
    )
    waits(fetch)
    waiting = log.read_text().split() if log.exists() else []
    step.finish.set()
    using.join(10)
    fetch.join(10)
    assert waiting == ["load"]
    assert log.read_text().split() == ["load", "tag"]
    assert rcs == [EXIT_OK]


@pytest.mark.parametrize("named", [False, True])
def test_a_load_that_hangs_leaves_the_old_release(
    root: Path,
    releases: Releases,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    named: bool,
) -> None:
    from ltvm_pkg import artifact_lock

    assert releases.fetch(K7) == EXIT_OK
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    _slow_podman(tmp_path, monkeypatch, "exec sleep 5")
    monkeypatch.setattr(rp, "_names_its_image", lambda a: named)
    monkeypatch.setattr(rp, "_load_timeout", lambda a: 0.2)
    rc = releases.fetch(K7, build="b2", replace=True, force=True)
    assert rc == EXIT_ERROR
    assert "timed out" in capsys.readouterr().err
    after = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert after == before
    with artifact_lock.replacing(root):
        pass


@pytest.mark.parametrize(
    "tags,named", [(None, False), ([], False), (["localhost/x:latest"], True)]
)
def test_an_archive_that_names_its_image(
    tmp_path: Path, tags: list[str] | None, named: bool
) -> None:
    archive = tmp_path / "image.tar"
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"Config": "c", "RepoTags": tags}]))
    with tarfile.open(archive, "w") as t:
        t.add(manifest, "manifest.json")
    assert rp._names_its_image(archive) is named


def test_an_archive_that_cannot_be_read_may_name_its_image(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "image.tar"
    archive.write_text("not a tar")
    assert rp._names_its_image(archive)


def test_make_install_keeps_a_fetch_out_until_it_has_installed(
    root: Path,
    releases: Releases,
    monkeypatch: pytest.MonkeyPatch,
    build_stubs: None,
) -> None:
    from ltvm_pkg.cli import make

    assert releases.fetch(K7) == EXIT_OK
    (root / "kernels" / KDIR[K7] / "build-tree").mkdir()
    step, finish, seen = _between_steps(root, releases)
    image = SimpleNamespace(
        target="rocky9",
        arch="x86_64",
        variant="base",
        kernel=KDIR[K7],
        source="stamp",
    )
    monkeypatch.setattr(
        make, "_guard", lambda *a: (("stamp", Path("/tree")), None)
    )
    monkeypatch.setattr(make, "_resolve_machine", lambda *a: (image, None))
    monkeypatch.setattr(make, "read_manifest", lambda: None)
    monkeypatch.setattr(
        cli_build,
        "_resolve_zfs",
        lambda *a, **k: step() or (root / "zfs" / "src", "2.3", None),
    )
    monkeypatch.setattr(
        cli_mod, "build_lustre", lambda *a, **k: step() or {"staging": "/s"}
    )
    monkeypatch.setattr(make, "check_kernel_match", lambda *a: "")
    monkeypatch.setattr(make, "staging_contents", lambda s: ([], []))
    monkeypatch.setattr(make, "write_manifest", lambda *a: None)
    monkeypatch.setattr(make, "install_staging_into_root", step)
    monkeypatch.setattr(make, "run_depmod_ldconfig", lambda k: None)
    args = argparse.Namespace(
        rebuild=False, force_compat=False, **LUSTRE_OPTIONS
    )
    assert make._do_install(args, True) == EXIT_OK
    finish()
    assert seen == ["vmlinuz b1"] * 4


def test_timewarp_builds_against_one_kernel(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ltvm_pkg import timewarp

    assert releases.fetch(K7) == EXIT_OK
    step, finish, seen = _between_steps(root, releases)

    def build(vm: Any) -> Path:
        step()
        raise RuntimeError("stop here")

    monkeypatch.setattr(timewarp, "build", build)
    vm = SimpleNamespace(kernel=str(root / "kernels" / KDIR[K7] / "vmlinuz"))
    with pytest.raises(RuntimeError, match="stop here"):
        timewarp.payload(vm, "")  # type: ignore[arg-type]
    finish()
    assert seen == ["vmlinuz b1"]


@pytest.mark.parametrize("phase", ["preflight", "build"])
def test_build_release_keeps_a_fetch_out_between_its_commands(
    root: Path,
    releases: Releases,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    from ltvm_pkg import release_build as rb

    assert releases.fetch(K7) == EXIT_OK
    step, finish, seen = _between_steps(root, releases)
    runner = rb.Runner(["ltvm"], "x86_64", [None], lambda s: None)
    monkeypatch.setattr(runner, "run", lambda *a: step() or 0)
    monkeypatch.setattr(rb, "built_kernel_dir", lambda text: KDIR[K7])
    monkeypatch.setattr(rb, "verify", lambda *a: step() or [])
    b = rb.Build("rocky9", KDIR[K7])
    if phase == "preflight":
        res = list(rb.preflight([b], 1, runner, tmp_path).values())
    else:
        (tmp_path / f"{b.target}-{b.kernel}.log").touch()
        res = list(
            rb.build_all(
                [b], 1, runner, [tmp_path], tmp_path, "h", lambda b, k: None
            ).values()
        )
    assert [r.status for r in res] == ["ok"]
    finish()
    assert seen == ["vmlinuz b1", "vmlinuz b1"]


def test_a_deploy_picks_its_zfs_under_the_lock(
    root: Path,
    releases: Releases,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """From a tree's own staging, which this lock does not cover."""
    from ltvm_pkg import zfs_build

    assert releases.fetch(K7) == EXIT_OK
    tree = tmp_path / "tree"
    for d in ("configure.ac", "lustre", "lnet"):
        (tree / d).mkdir(parents=True)
    step, finish, seen = _between_steps(root, releases)
    vm = SimpleNamespace(
        name="co1-single",
        os_id="rocky9",
        arch="x86_64",
        variant="base",
        kernel=str(root / "kernels" / KDIR[K7] / "vmlinuz"),
        kver=K7,
        ost_pi=False,
        fork_ram="",
        owner_id="",
        mdt_disks=1,
        ost_disks=2,
        update_deploy=lambda *a: None,
    )
    monkeypatch.setattr("ltvm_pkg.vm_state.VMInfo.load", lambda n: vm)
    for check in ("check", "require_no_deploy", "auto_claim"):
        monkeypatch.setattr(f"ltvm_pkg.vm_claim.{check}", lambda *a: None)
    monkeypatch.setattr(lustre_deploy, "staging_is_fresh", lambda *a, **k: True)
    monkeypatch.setattr(lustre_deploy, "warn_version", lambda *a: None)
    monkeypatch.setattr(
        lustre_deploy, "refresh_staged_sources", lambda *a, **k: None
    )
    monkeypatch.setattr(
        cli_deploy, "read_staging_meta", lambda s: {"zfs_version": "2.3"}
    )
    monkeypatch.setattr(zfs_build, "find_zfs_staging", step)
    monkeypatch.setattr(cli_mod, "deploy_to_vm", step)
    args = argparse.Namespace(
        json=True,
        vm="co1-single",
        mount=False,
        force_compat=False,
        lustre_tree=str(tree),
    )
    assert cli_deploy.cmd_deploy(args) == EXIT_OK
    finish()
    assert seen == ["vmlinuz b1", "vmlinuz b1"]


def test_cluster_deploy_picks_its_zfs_under_the_lock(
    root: Path,
    releases: Releases,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ltvm_pkg import vm_cluster

    assert releases.fetch(K7) == EXIT_OK
    step, finish, seen = _between_steps(root, releases)
    cluster = vm_cluster.ClusterInfo(
        name="co3",
        nodes=[{"name": "co3-mds", "roles": ["mgs", "mds"], "mdt_disks": 1}],
    )
    node = MagicMock(
        ost_pi="",
        os_id="rocky9",
        arch="x86_64",
        variant="base",
        kernel=str(root / "kernels" / KDIR[K7] / "vmlinuz"),
        ip="10.0.0.5",
        disk_size=500 << 20,
    )
    monkeypatch.setattr(vm_cluster.ClusterInfo, "load", lambda n: cluster)
    monkeypatch.setattr(vm_cluster.ClusterInfo, "save", lambda *a: None)
    monkeypatch.setattr(vm_cluster.VMInfo, "load", lambda n: node)
    monkeypatch.setattr(vm_cluster, "_validate_lustre_source", lambda *a: None)
    real_run = subprocess.run
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **k: (
            MagicMock(returncode=0)
            if cmd[-1] == "--zfs"
            else real_run(cmd, **k)
        ),
    )
    monkeypatch.setattr(vm_cluster, "_staged_zfs", step)
    monkeypatch.setattr(
        vm_cluster,
        "_deploy_one_node",
        lambda name, *a, **k: step() or (name, 0, ""),
    )
    monkeypatch.setattr(vm_cluster, "probe_mgs_lnet", lambda *a, **k: None)
    monkeypatch.setattr(vm_cluster, "generate_local_sh", lambda *a, **k: "")
    monkeypatch.setattr(
        vm_cluster,
        "_write_cluster_local_sh",
        lambda name, *a, **k: (name, 0, ""),
    )
    monkeypatch.setattr(
        vm_cluster, "_distribute_cluster_hosts", lambda *a, **k: []
    )
    vm_cluster.cmd_cluster_deploy(
        argparse.Namespace(
            name="co3", lustre_source=str(tmp_path), mount=False, zfs=True
        )
    )
    finish()
    assert seen == ["vmlinuz b1", "vmlinuz b1"]


def test_create_keeps_its_kernel_until_the_vm_records_it(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fetch prunes the kernels no VM's record names; a starting VM
    does not hold it off."""
    from ltvm_pkg import vm_commands

    assert releases.fetch(K7) == EXIT_OK
    step, finish, seen = _between_steps(root, releases)
    kernel = str(root / "kernels" / KDIR[K7] / "vmlinuz")
    arts = SimpleNamespace(arch="x86_64")
    monkeypatch.setattr(
        vm_commands,
        "_resolve_os_and_kernel",
        lambda *a: step() or (arts, "/i", kernel, K7, "rocky9", "base"),
    )
    monkeypatch.setattr(vm_commands, "_check_root_size_fits", lambda *a: None)
    monkeypatch.setattr(vm_commands, "_wait_for_disk", lambda *a: 0.0)
    monkeypatch.setattr(
        vm_commands,
        "_allocate_and_persist_vm",
        lambda *a: step() or MagicMock(),
    )
    monkeypatch.setattr(vm_commands, "_launch_and_wait", lambda *a: finish())
    vm_commands.cmd_create(_create_args(name="co1-single", arch="x86_64"))
    assert seen == ["vmlinuz b1", "vmlinuz b1"]


@pytest.mark.parametrize("link", [False, True])
def test_a_create_holds_the_artifacts_of_its_image_too(
    root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, link: bool
) -> None:
    """--image can name one of another target."""
    from ltvm_pkg import artifact_lock, vm_commands

    other = root.parent.with_name("rocky10") / "x86_64"
    image = other / "images" / "k" / "base.ext4"
    image.parent.mkdir(parents=True)
    image.touch()
    if link:
        (tmp_path / "mine.ext4").symlink_to(image)
        image = tmp_path / "mine.ext4"
    root.mkdir(parents=True, exist_ok=True)
    arts = SimpleNamespace(arch="x86_64")
    monkeypatch.setattr(
        vm_commands,
        "_resolve_os_and_kernel",
        lambda *a: (arts, str(image), "/k", K7, "rocky9", "base"),
    )
    monkeypatch.setattr(vm_commands, "_check_root_size_fits", lambda *a: None)
    seen = []

    def wait_for_disk(*a: object) -> float:
        for d in (root, other):
            with artifact_lock.picked(d) as picked:
                seen.append(picked)
            seen.extend(_thread_result(lambda d=d: _is_used(d)))
        raise Done

    monkeypatch.setattr(vm_commands, "_wait_for_disk", wait_for_disk)
    args = _create_args(name="co1-single", arch="x86_64", image=str(image))
    with pytest.raises(Done):
        vm_commands.cmd_create(args)
    assert seen == [True] * 4
    assert not _is_used(root) and not _is_used(other)


def test_an_export_keeps_the_image_it_reads(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ltvm_pkg import artifact_lock

    root.mkdir(parents=True, exist_ok=True)
    step = Step()
    export = _thread(lambda: _export(root, step, monkeypatch))
    assert step.running.wait(10)
    with artifact_lock.picked(root) as picked:
        assert picked
    step.finish.set()
    export.join(10)


def _is_used(path: Path) -> bool:
    from ltvm_pkg import artifact_lock

    with artifact_lock.unused(path) as busy:
        return bool(busy)


def _thread_result(fn: Callable[[], bool]) -> list[bool]:
    out: list[bool] = []
    _thread(lambda: out.append(fn())).join(10)
    return out


def test_a_create_waits_while_a_build_removes_what_it_supersedes(
    root: Path,
) -> None:
    from ltvm_pkg import artifact_lock

    root.mkdir(parents=True, exist_ok=True)
    got = threading.Event()

    def create() -> None:
        with artifact_lock.picking(root):
            got.set()

    with artifact_lock.picked(root) as picked:
        assert picked is False
        t = _thread(create)
        assert not got.wait(MOMENT)
    assert got.wait(10)
    t.join(10)


def test_create_for_a_target_that_is_not_there_leaves_no_lock_file(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ltvm_pkg import vm_commands

    monkeypatch.setattr(
        vm_commands, "_resolve_os_and_kernel", MagicMock(side_effect=Done)
    )
    with pytest.raises(Done):
        vm_commands.cmd_create(_create_args(name="co1-single", target="rocy9"))
    assert not list(root.parent.parent.glob(".use-*"))


def test_a_dry_run_of_create_takes_no_lock(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ltvm_pkg import artifact_lock, vm_commands

    def resolve(*args: Any) -> Any:
        with artifact_lock.replacing(root):
            raise Done

    monkeypatch.setattr(vm_commands, "_resolve_os_and_kernel", resolve)
    with pytest.raises(Done):
        vm_commands.cmd_create(
            _create_args(name="co1-single", arch="x86_64", dry_run=True)
        )


def test_a_replace_deletes_the_old_release_after_the_lock(
    root: Path, releases: Releases, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deleting a kernel tree takes seconds, and nothing waits for it."""
    from ltvm_pkg import artifact_lock
    from ltvm_pkg.cli.util import read_release_tag

    assert releases.fetch(K7) == EXIT_OK
    lock = artifact_lock.lock_path(root)
    assert lock is not None
    deleted: list[str] = []
    real = shutil.rmtree

    def rmtree(path: Any, *args: Any, **kw: Any) -> None:
        old = [f for f in Path(path).rglob("vmlinuz") if "b1" in f.read_text()]
        if old:
            with open(lock) as f:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            assert _vmlinuz(root) == "vmlinuz b2"
            assert read_release_tag(root, "rocky9", "x86_64", K7)
            deleted.append(str(path))
        real(path, *args, **kw)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    assert releases.fetch(K7, build="b2", replace=True, force=True) == EXIT_OK
    assert len(deleted) == 1
    assert not list(root.rglob(".ltvm-fetch-*"))


def test_the_next_fetch_finishes_an_interrupted_delete(
    root: Path,
    releases: Releases,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert releases.fetch(K7) == EXIT_OK
    real = shutil.rmtree

    def rmtree(path: Any, *args: Any, **kw: Any) -> None:
        if list(Path(path).rglob("vmlinuz")):
            raise KeyboardInterrupt
        real(path, *args, **kw)

    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        m.setattr(shutil, "rmtree", rmtree)
        releases.fetch(K7, build="b2", replace=True, force=True)
    assert _vmlinuz(root) == "vmlinuz b2"
    assert list(root.glob(".ltvm-fetch-*"))

    capsys.readouterr()
    assert releases.fetch(K7, build="b2") == EXIT_OK
    assert "Already up to date" in capsys.readouterr().out
    assert not list(root.rglob(".ltvm-fetch-*"))


def test_ctrl_c_says_that_it_cleans_up(
    root: Path,
    releases: Releases,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    said: list[str] = []
    real = shutil.rmtree

    def rmtree(path: Any, *args: Any, **kw: Any) -> None:
        if ".ltvm-fetch-" in str(path):
            said.append(capsys.readouterr().err)
        real(path, *args, **kw)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    monkeypatch.setattr(
        rp, "_untar_zstd", MagicMock(side_effect=KeyboardInterrupt)
    )
    with pytest.raises(KeyboardInterrupt):
        releases.fetch(K7)
    assert "interrupted: removing" in said[0]
    assert not list(root.rglob(".ltvm-fetch-*"))
