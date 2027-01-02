"""When a saved fork template may stand in for a create and a deploy."""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import (
    fork_cache,
    queue_forks,
    queue_ops,
    staging_sources,
    suite_fork,
    suite_queue,
    vm_fork,
)
from ltvm_pkg.queue_job import Job
from ltvm_pkg.vm_state import VMInfo
from tests.host_marks import x86_host  # noqa: F401
from tests.test_staging_stamp import _Tree

SCRIPT = "lustre/tests/sanity.sh"


class _Fork:
    """A queue of two forkable jobs over a built tree."""

    def __init__(self, root: Path) -> None:
        self.tree = _Tree(root)
        source = self.tree.path / SCRIPT
        source.parent.mkdir()
        source.write_text("test_1() { true; }\n")
        self.git_add()
        self.tree.build()
        self.staged = self.tree.staging / "usr/lib64/lustre/tests/sanity.sh"
        self.staged.parent.mkdir(parents=True)
        shutil.copy2(source, self.staged)
        self.refresh()

        self.cfg = {
            "fork": True,
            "prefix": "vf",
            "lustre_tree": str(self.tree.path),
        }
        self.jobs = [
            Job.from_dict(
                {
                    "id": group,
                    "suite": "sanity",
                    "state": "pending",
                    "fork_group": group,
                    "attempts": [],
                }
            )
            for group in ("one", "two")
        ]
        self.queue = suite_queue.Queue(
            root,
            {"config": self.cfg, "jobs": self.jobs, "vms": []},
            queue_ops.Ops(self.cfg, root),
        )
        self.queue.forks.cache = fork_cache.Cache(root / "cache")

    def git_add(self) -> None:
        subprocess.run(["git", "-C", str(self.tree.path), "add", "."])

    def refresh(self) -> None:
        staging_sources.refresh(self.tree.staging, self.tree.path)

    def key(self) -> dict:
        return self.queue.forks.template_inputs(self.jobs[0])

    def publish(self) -> Path:
        key = self.key()
        path = self.queue.forks.cache.root / vm_fork.template_id(key)
        path.mkdir(parents=True)
        (path / vm_fork.MANIFEST).write_text(
            json.dumps(
                dict(key=key, cluster=None, sources=[], budgets=[], seconds=1)
            )
        )
        return path

    def missing(self) -> list[str]:
        self.queue.forks.ready.clear()
        return [group for group, _, _ in self.queue.forks.plan()]


@pytest.fixture
def fork(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    x86_host: None,  # noqa: F811
) -> _Fork:
    from ltvm_pkg import target_config

    kernel = tmp_path / "5.14-fake" / "vmlinuz"
    kernel.parent.mkdir()
    kernel.touch()
    monkeypatch.setattr(
        suite_fork,
        "resolve_os_artifacts",
        lambda *a, **kw: SimpleNamespace(
            image=kernel, kernel=kernel, arch="x86_64"
        ),
    )
    monkeypatch.setattr(
        suite_fork, "qemu_binary_for_arch", lambda arch: str(kernel)
    )
    fork = _Fork(tmp_path)
    monkeypatch.setattr(
        target_config,
        "TargetConfig",
        lambda *a, **kw: SimpleNamespace(
            arch="x86_64",
            arch_is_declared=True,
            kernel_output_dir=lambda kernel: fork.tree.kernel,
        ),
    )
    return fork


def _edit(fork: _Fork, what: str) -> None:
    tree = fork.tree
    if what == "stamp":
        (tree.staging / ".ltvm-staging-stamp").unlink()
        return
    if what == "script keeping its time":
        path = tree.path / SCRIPT
        st = path.stat()
        path.write_text("test_1() { fals; }\n")
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        return
    path = tree.path / "lnet" / what
    path.write_text("int v = 2;\n")
    later = (tree.staging / ".ltvm-staging-stamp").stat().st_mtime + 1
    os.utime(path, (later, later))


EDITS = ["lnet.c", "lnet.h", "script keeping its time", "stamp"]


@pytest.mark.parametrize("what", EDITS)
def test_a_template_of_an_edited_tree_is_a_miss(fork: _Fork, what: str) -> None:
    fork.publish()
    assert fork.missing() == []
    _edit(fork, what)
    assert fork.missing() == ["one", "two"]


def test_one_plan_checks_a_tree_once(
    fork: _Fork, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks = []
    real = staging_sources.needs_refresh

    def counted(*args: Path) -> bool:
        checks.append(args)
        return real(*args)

    monkeypatch.setattr(staging_sources, "needs_refresh", counted)
    fork.publish()
    checks.clear()
    assert fork.missing() == []
    assert len(checks) == 1
    assert fork.missing() == []
    assert len(checks) == 2


@pytest.mark.parametrize("what", EDITS)
def test_forks_share_a_check_that_began_after_they_asked(
    fork: _Fork, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """An edit during a check is seen by all who ask after the edit."""
    real = suite_fork._staging
    looked, edited = threading.Event(), threading.Event()
    checks = []

    def staging(*args: Any) -> list[Any]:
        checks.append(args)
        answer = real(*args)
        if len(checks) == 1:
            looked.set()
            assert edited.wait(20)
        return answer

    get, asked = suite_fork._checks.get, threading.Semaphore(0)

    def ask(*args: Any) -> list[Any]:
        asked.release()
        return get(*args)

    monkeypatch.setattr(suite_fork._checks, "get", ask)
    monkeypatch.setattr(suite_fork, "_staging", staging)
    with ThreadPoolExecutor(8) as pool:
        first = pool.submit(fork.key)
        assert looked.wait(20)
        _edit(fork, what)
        later = [pool.submit(fork.key) for _ in range(7)]
        for _ in range(8):
            assert asked.acquire(timeout=20)
        time.sleep(0.2)
        assert len(checks) == 1
        edited.set()
        assert not suite_fork.stale(first.result(20))
        assert all(suite_fork.stale(f.result(20)) for f in later)
    assert len(checks) == 2


def test_a_failed_check_fails_its_callers_only() -> None:
    shared = suite_fork._Shared()

    def fail() -> list[Any]:
        raise RuntimeError("no tree")

    for _ in range(2):
        with pytest.raises(RuntimeError, match="no tree"):
            shared.get("tree", fail)
    assert shared.get("tree", lambda: [1]) == [1]


def test_image_lustre_has_no_staging_to_check(
    fork: _Fork, monkeypatch: pytest.MonkeyPatch
) -> None:
    fork.cfg["image_lustre"] = {"scripts": "", "version": "1"}
    fork.publish()
    _edit(fork, "stamp")
    assert fork.missing() == []


def test_a_running_queue_stops_forking_an_edited_tree(
    fork: _Fork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its later jobs then deploy, as they would without forks."""
    fork.publish()
    assert fork.missing() == []
    queue = fork.queue
    monkeypatch.setattr(
        queue.machines, "gate", lambda *a: _edit(fork, "lnet.c")
    )
    monkeypatch.setattr(queue.machines, "tear_down", lambda *a: True)
    monkeypatch.setattr(
        vm_fork.Template, "launch", lambda *a, **kw: pytest.fail("forked")
    )
    assert queue.machines.bring_up_fork("vf1", 1, fork.jobs[0]) is False
    assert suite_fork.STALE in (queue.qdir / "queue.log").read_text()


def test_a_template_another_queue_rebuilt_is_forked_as_it_is_now(
    fork: _Fork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reclaimed for its disk and built again under the same key, it holds
    the files of machines with other names."""
    path = fork.publish()
    assert fork.missing() == []
    queue = fork.queue
    known = queue.forks.templates[path.name]
    manifest = path / vm_fork.MANIFEST
    saved = json.loads(manifest.read_text())
    saved["sources"] = [asdict(VMInfo("tt-t9-rebuilt", "10.77.0.15"))]
    saved["budgets"] = [512]
    manifest.chmod(0o600)
    manifest.write_text(json.dumps(saved))
    launched = []

    def launch(template: vm_fork.Template, *a: Any, **kw: Any) -> None:
        launched.append(template)
        raise RuntimeError("far enough")

    monkeypatch.setattr(queue.machines, "gate", lambda *a: None)
    monkeypatch.setattr(queue.machines, "tear_down", lambda *a: True)
    monkeypatch.setattr(vm_fork.Template, "launch", launch)
    queue.machines.bring_up_fork("vf1", 1, fork.jobs[0])
    assert [s.name for s in launched[0].sources] == ["tt-t9-rebuilt"]
    assert launched[0] is queue.forks.templates[path.name] is not known
    assert launched[0].references == 1


@pytest.mark.parametrize("gone", ["", "usr"])
def test_a_staging_that_vanishes_during_the_check_is_not_forked(
    fork: _Fork, monkeypatch: pytest.MonkeyPatch, gone: str
) -> None:
    path = fork.publish()
    assert fork.missing() == []
    queue, real = fork.queue, staging_sources.needs_refresh

    def vanish(staging: Path, tree: Path) -> bool:
        answer = real(staging, tree)
        shutil.rmtree(staging / gone)
        return answer

    monkeypatch.setattr(staging_sources, "needs_refresh", vanish)
    monkeypatch.setattr(queue.machines, "gate", lambda *a: None)
    monkeypatch.setattr(queue.machines, "tear_down", lambda *a: True)
    monkeypatch.setattr(
        vm_fork.Template, "launch", lambda *a, **kw: pytest.fail("forked")
    )
    assert queue.machines.bring_up_fork("vf1", 1, fork.jobs[0]) is False
    assert fork_cache.Cache._stale(path, {})


@pytest.mark.parametrize("settles", [True, False])
def test_builder_publishes_only_an_up_to_date_staging(
    fork: _Fork, monkeypatch: pytest.MonkeyPatch, settles: bool
) -> None:
    old = fork.publish()
    _edit(fork, "lnet.c")
    queue, ops = fork.queue, fork.queue.ops
    frozen = []

    def deploy(vm: str, shape: str, stamp: Path) -> bool:
        if settles:
            os.utime(fork.tree.path / "lnet" / "lnet.c")
            fork.tree.build()
            fork.refresh()
        staging = fork.tree.staging
        stamp.write_text(
            json.dumps([str(staging), vm_fork.staging_id(staging)])
        )
        return True

    def freeze(vms, partial, final, key, *args, **kw):
        frozen.append(final)
        return SimpleNamespace(seconds=1, working_mb=1)

    monkeypatch.setattr(ops, "create", lambda *a: True)
    monkeypatch.setattr(ops, "owned", lambda *a: True)
    monkeypatch.setattr(ops, "destroy", lambda *a: True)
    monkeypatch.setattr(ops, "save_console", lambda *a: None)
    monkeypatch.setattr(ops, "deploy", deploy)
    monkeypatch.setattr(ops, "_infos", lambda *a: [VMInfo("vf1", "")])
    monkeypatch.setattr(VMInfo, "load", lambda name: VMInfo(name, ""))
    monkeypatch.setattr(vm_fork, "seed_source_name", lambda vm: None)
    monkeypatch.setattr(vm_fork, "freeze", freeze)
    monkeypatch.setattr(queue.mounts, "mount_for_snapshot", lambda *a, **kw: "")
    if settles:
        after = queue.forks.build_template("vf1", fork.jobs[0], fork.key())
        assert after == fork.key()
        assert frozen == [old.parent / vm_fork.template_id(after)]
        assert frozen != [old]
    else:
        with pytest.raises(RuntimeError, match=suite_fork.STALE):
            queue.forks.build_template("vf1", fork.jobs[0], fork.key())
        assert not frozen


@pytest.mark.parametrize("built", [True, False])
def test_a_tree_that_never_settles_is_built_once(
    fork: _Fork, monkeypatch: pytest.MonkeyPatch, built: bool
) -> None:
    fork.publish()
    _edit(fork, "lnet.c")
    queue, builds = fork.queue, []

    def prepare(name: str, job: dict, key: dict) -> bool:
        builds.append(name)
        return built

    monkeypatch.setattr(queue.machines, "gate", lambda *a: None)
    monkeypatch.setattr(queue.machines, "_prepare_fork", prepare)
    queue.forks.plan_pending()
    queue.machines.prepare_fork("one", queue.forks.pending.pop("one"), "vf1-t1")
    assert len(builds) == 1
    assert "one" not in queue.forks.pending
    assert fork.jobs[0].fork_fallback
    log = (queue.qdir / "queue.log").read_text()
    assert "using ordinary VMs" in log
    assert suite_fork.STALE in log


@pytest.mark.parametrize("linkable", [True, False])
def test_disk_admission_counts_a_base_image_to_copy(
    fork: _Fork, monkeypatch: pytest.MonkeyPatch, linkable: bool
) -> None:
    queue = fork.queue
    monkeypatch.setattr(queue.ops, "spec", lambda shape: {"kind": "single"})
    monkeypatch.setattr(queue_forks, "template_disk_bytes", lambda spec: 1000)
    image = Path(suite_fork.resolve_os_artifacts().image)
    image.write_bytes(b"x" * 8192)
    held = image.stat().st_blocks * 512
    link, tried = os.link, []

    def protected(src: object, dst: object) -> None:
        if Path(str(src)) == image:
            tried.append(dst)
            if not linkable:
                raise PermissionError(errno.EPERM, "protected hardlink")
        link(src, dst)

    monkeypatch.setattr(os, "link", protected)
    monkeypatch.setattr(
        vm_fork, "_copy_disk", lambda src, dst, reflink: shutil.copy(src, dst)
    )
    want = 1000 if linkable else 1000 + held
    assert queue.forks.disk_bytes("single") == want
    assert queue.forks.disk_bytes("single") == want
    assert len(tried) == 1
    root = queue.forks.cache.root
    assert not list(root.iterdir())
    # The copy is shared: the next template needs no other.
    (root / "t").mkdir()
    vm_fork._freeze_base(str(image), root / "t" / "base1.ext4")
    assert queue.forks.disk_bytes("single") == 1000


CPUINFO = """\
processor\t: 0
model name\t: Test CPU
flags\t\t: fpu sse
cpu MHz\t\t: 1000.0
bogomips\t: 1.0

processor\t: 1
model name\t: Test CPU
flags\t\t: fpu sse
"""


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A copy of ltvm, a CPU, a kernel and /etc/ltvm.conf to change."""
    root = tmp_path / "host"
    (root / "ltvm_pkg" / "cli").mkdir(parents=True)
    for name in ("ltvm", "ltvm_pkg/deploy.py", "ltvm_pkg/krb5-node.sh"):
        (root / name).write_text("one\n")
    (root / "cpuinfo").write_text(CPUINFO)
    (root / "conf").write_text("")
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(root / "conf"))
    monkeypatch.setattr(vm_fork, "CHECKOUT", root)
    monkeypatch.setattr(vm_fork, "CPUINFO", root / "cpuinfo")
    monkeypatch.setattr(vm_fork, "is_macos", lambda: False)
    monkeypatch.setattr(
        os, "uname", lambda: SimpleNamespace(release="6.1", version="#1")
    )
    vm_fork.code_id.cache_clear()
    yield root
    vm_fork.code_id.cache_clear()


@pytest.mark.parametrize(
    "what",
    [
        "ltvm",
        "ltvm_pkg/deploy.py",
        "ltvm_pkg/krb5-node.sh",
        "ltvm_pkg/cli/new.py",
        "kernel",
        "cpu",
        "[crash]\nkdump = on\n",
        "[host]\ntick = periodic\n",
        "[memory]\nguest_reclaim = off\n",
        "[storage]\ndisk_cache = none\n",
    ],
)
def test_a_template_of_another_ltvm_or_host_is_dropped(
    fork: _Fork, host: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    path = fork.publish()
    assert fork.missing() == []
    if what == "kernel":
        monkeypatch.setattr(
            os, "uname", lambda: SimpleNamespace(release="6.2", version="#1")
        )
    elif what == "cpu":
        text = CPUINFO.replace("fpu sse", "fpu sse avx")
        (host / "cpuinfo").write_text(text)
    elif what.startswith("["):
        (host / "conf").write_text(what)
    else:
        (host / what).write_text("two\n")
        vm_fork.code_id.cache_clear()
    assert fork.missing() == ["one", "two"]
    assert not path.exists()


def test_what_varies_without_mattering_keeps_the_template(
    fork: _Fork, host: Path
) -> None:
    fork.publish()
    text = CPUINFO.replace("1000.0", "2000.0").replace(": 1.0", ": 2.0")
    (host / "cpuinfo").write_text(text)
    (host / "conf").write_text("[build]\nslots = /x\n[memory]\nreserve = 1\n")
    cache = host / "ltvm_pkg" / "__pycache__"
    cache.mkdir()
    (cache / "deploy.pyc").write_text("")
    (host / "ltvm_pkg" / "_build_info.py").write_text("VERSION = 2\n")
    (host / "ltvm_pkg" / ".DS_Store").write_text("")
    vm_fork.code_id.cache_clear()
    assert fork.missing() == []


def test_another_checkouts_template_is_kept(
    fork: _Fork, host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = fork.publish()
    other = tmp_path / "other"
    shutil.copytree(host, other)
    (other / "ltvm").write_text("two\n")
    monkeypatch.setattr(vm_fork, "CHECKOUT", other)
    assert fork.missing() == ["one", "two"]
    assert path.exists()
    shutil.rmtree(host)
    vm_fork.code_id.cache_clear()
    fork.queue.forks.cache.expire()
    assert not path.exists()


def test_the_real_host_gives_one_answer() -> None:
    vm_fork.code_id.cache_clear()
    first = vm_fork.host_inputs()
    vm_fork.code_id.cache_clear()
    assert vm_fork.host_inputs() == first == json.loads(json.dumps(first))
    assert first["code"][1]


def test_the_staging_identity_covers_every_entry(tmp_path: Path) -> None:
    def ident() -> str:
        return vm_fork.staging_id(tmp_path)

    (tmp_path / "a" / "b").mkdir(parents=True)
    seen = [ident()]
    for change in (
        lambda: (tmp_path / "a" / "b" / "f").write_text("1"),
        lambda: (tmp_path / "a" / "b" / "f").chmod(0o700),
        lambda: (tmp_path / "a" / "b" / "f").rename(tmp_path / "a" / "f"),
        lambda: (tmp_path / "link").symlink_to("a"),
        lambda: (tmp_path / "link").unlink(),
        lambda: (tmp_path / "link").symlink_to("a/b"),
        lambda: (tmp_path / "a" / "f").unlink(),
    ):
        change()
        assert ident() == ident()
        assert ident() not in seen[-1:]
        seen.append(ident())


def test_an_arm64_linux_host_names_its_cpu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text(
        "processor\t: 0\nBogoMIPS\t: 48.00\nFeatures\t: fp asimd\n"
        "CPU implementer\t: 0x41\nCPU part\t: 0xd4f\n\nprocessor\t: 1\n"
    )
    monkeypatch.setattr(vm_fork, "is_macos", lambda: False)
    monkeypatch.setattr(vm_fork, "CPUINFO", cpuinfo)
    assert vm_fork._cpu_id() == {
        "Features": "fp asimd",
        "CPU implementer": "0x41",
        "CPU part": "0xd4f",
    }
