"""No command takes an image or a kernel away from a VM.

Each kind of user that an image or a kernel can have is put on a scratch
target, and then each command that removes or moves artifacts is run.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest

import ltvm_pkg.target_config as cfg
from ltvm_pkg import (
    artifact_lock,
    artifact_users,
    fork_cache,
    image_store,
    kernel_store,
    launch_hold,
    mem_snapshot,
    processes,
    storage,
    vm_fork,
    vm_state,
)
from ltvm_pkg import cli as cli_mod
from ltvm_pkg.cli import EXIT_ERROR, EXIT_OK
from ltvm_pkg.cli.util import write_release_tag
from ltvm_pkg.vm_state import VMInfo
from tests.test_build_commands import _run_main
from tests.test_image_store import _qcow2

KVER = "5.14.0-611.el9_7"


class Host:
    """A scratch artifacts tree, and the VMs of the host it is on."""

    def __init__(self, arch: Path, held: ExitStack) -> None:
        self.arch = arch
        self.held = held
        self.running: set[str] = set()
        kdir = arch / "kernels" / f"5.14-rhel9.7-{KVER}"
        kdir.mkdir(parents=True)
        (kdir / "meta.json").write_text(json.dumps({"kernel_version": KVER}))
        # An older build of each, which is what the VM was made on.
        self.kernel = self._new_kernel(kdir, b"old kernel")
        self._new_kernel(kdir, b"the current kernel")
        idir = arch / "images" / kdir.name
        idir.mkdir(parents=True)
        self.image = self._new_image(idir, b"old image")
        self._new_image(idir, b"the current image")
        container = arch / "container"
        container.mkdir()
        (container / "image.tar").write_text("container")
        write_release_tag(
            arch, "rocky9", "x86_64", f"rocky9-x86_64-{KVER}", "base"
        )

    @staticmethod
    def _new_kernel(kdir: Path, data: bytes) -> Path:
        kernel_store.detach_current(kdir)
        (kdir / kernel_store.CURRENT).write_bytes(data)
        new = kernel_store.install_current(kdir)
        assert new is not None
        return new

    @staticmethod
    def _new_image(idir: Path, data: bytes) -> Path:
        (idir / "new.tmp").write_bytes(data)
        return image_store.install_image(idir / "new.tmp", idir)

    def vm(self, name: str = "co1-user", **kw: Any) -> VMInfo:
        vm = VMInfo(
            name=name,
            ip="192.0.2.9",
            image=str(self.image),
            kernel=str(self.kernel),
            **kw,
        )
        vm.save()
        _qcow2(vm.overlay_path, str(self.image))
        return vm

    def template(self) -> Path:
        key = {
            "image": vm_fork.file_id(self.image),
            "kernel": vm_fork.file_id(self.kernel),
        }
        path = fork_cache.Cache().root / vm_fork.template_id(key)
        path.mkdir(parents=True)
        (path / vm_fork.MANIFEST).write_text(
            json.dumps(
                {
                    "key": key,
                    "sources": [],
                    "budgets": [],
                    "seconds": 1,
                    "cluster": None,
                }
            )
        )
        return path

    def whole(self) -> bool:
        return self.image.is_file() and self.kernel.is_file()


@pytest.fixture
def host(tmp_targets: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Host]:
    monkeypatch.setattr(cfg, "TARGETS_DIR", tmp_targets / "targets")
    monkeypatch.setattr(
        cfg, "TARGETS_YAML", tmp_targets / "targets" / "targets.yaml"
    )
    monkeypatch.setattr(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts")
    monkeypatch.setattr(
        "ltvm_pkg.build_volumes.kernel_volumes_under", lambda paths: []
    )
    (tmp_targets / "cold").mkdir()
    conf = tmp_targets / "ltvm.conf"
    conf.write_text(f"[storage]\ncold = {tmp_targets / 'cold'}\n")
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))

    def fetch_target(
        *a: Any,
        check: Callable[[], None],
        clear: Callable[[], None],
        **kw: Any,
    ) -> Path:
        check()
        clear()
        return h.arch

    monkeypatch.setattr(cli_mod, "fetch_target", fetch_target)
    monkeypatch.setattr(cli_mod, "_gh_api", lambda endpoint: {"assets": []})
    with ExitStack() as held:
        h = Host(tmp_targets / "artifacts" / "rocky9" / "x86_64", held)
        monkeypatch.setattr(
            processes, "is_running", lambda vm: vm.name in h.running
        )
        yield h


# -- what uses them ------------------------------------------------------


def _stopped(h: Host) -> str:
    return h.vm().name


def _node_of_a_cluster(h: Host) -> str:
    vm = h.vm("co7-oss1", creator="somebody-else", owner_id="session:1")
    vm_state.ClusterInfo(name="co7", nodes=[{"name": vm.name}]).save()
    return vm.name


def _fork(h: Host) -> str:
    """Its disk is backed by the template's, not by the image."""
    root = h.template() / "tpl" / "root.qcow2"
    vm = h.vm("q-t1-fork", fork_ram=str(root.with_name("guest.ram")))
    _qcow2(vm.overlay_path, str(root))
    return vm.name


def _template(h: Host) -> str:
    return f"suite-queue-template-{h.template().name[:12]}"


def _overlay_without_a_record(h: Host) -> str:
    _qcow2(vm_state.OVERLAYS / "co1-orphan.qcow2", str(h.image))
    h.kernel = h.image  # an overlay names no kernel
    return "co1-orphan"


def _record_of_a_newer_ltvm(h: Host) -> str:
    vm = h.vm("co1-newer")
    text = vm.info_path.read_text().replace("NICS=", "NICS=warpdrive")
    vm.info_path.write_text(text)
    with pytest.raises(ValueError):
        VMInfo.load(vm.name)
    vm.overlay_path.unlink()  # the record alone has to do
    return vm.name


def _running(h: Host) -> str:
    h.running.add(h.vm("co1-live").name)
    return "co1-live"


def _starting(h: Host) -> str:
    h.held.enter_context(launch_hold.hold([h.vm("co1-boot").name]))
    return "co1-boot"


def _newer_ltvms_running(h: Host) -> str:
    h.running.add(_record_of_a_newer_ltvm(h))
    return "co1-newer"


def _running_without_a_record(h: Host) -> str:
    h.running.add(_overlay_without_a_record(h))
    return "co1-orphan"


def _starting_without_a_record(h: Host) -> str:
    h.held.enter_context(launch_hold.hold([_overlay_without_a_record(h)]))
    return "co1-orphan"


def _hidden_launch_lock(h: Host) -> str:
    _starting(h)
    (vm_state.SOCKETS / ".co1-boot.launch.lock").chmod(0)
    return "co1-boot"


def _template_a_queue_holds(h: Host) -> str:
    path = h.template()
    lease = fork_cache.Cache().lock(path.name, fcntl.LOCK_SH)
    assert lease is not None
    h.held.callback(lease.close)
    return f"suite-queue-template-{path.name[:12]}"


def _hidden_template_lock(h: Host) -> str:
    """Of a cache copied from another user's, say."""
    lock = fork_cache.Cache().lock_path(h.template().name)
    lock.touch()
    lock.chmod(0)
    return f"suite-queue-template-{lock.name[1:13]}"


def _unreadable_record(h: Host) -> str:
    (vm_state.SOCKETS / "co1-secret.info").mkdir()
    return "co1-secret"


def _unreadable_overlay(h: Host) -> str:
    h.vm("co1-torn").overlay_path.write_bytes(b"garbage")
    return "co1-torn"


def _overlay_cut_short(h: Host) -> str:
    """The name of its image begins behind the end of the file."""
    overlay = h.vm("co1-cut").overlay_path
    with open(overlay, "r+b") as f:
        f.truncate(overlay.read_bytes().index(str(h.image).encode()))
    return "co1-cut"


def _hidden(h: Host, d: Path) -> str:
    h.vm("co1-hidden")
    d.chmod(0o300)
    h.held.callback(d.chmod, 0o700)
    return str(d)


def _hidden_records(h: Host) -> str:
    return _hidden(h, vm_state.SOCKETS)


def _hidden_overlays(h: Host) -> str:
    return _hidden(h, vm_state.OVERLAYS)


STOPPED = [
    _stopped,
    _node_of_a_cluster,
    _fork,
    _template,
    _overlay_without_a_record,
    _record_of_a_newer_ltvm,
]
NEVER = [
    _running,
    _starting,
    _newer_ltvms_running,
    _running_without_a_record,
    _starting_without_a_record,
    _hidden_launch_lock,
    _template_a_queue_holds,
    _hidden_template_lock,
    _unreadable_record,
    _unreadable_overlay,
    _overlay_cut_short,
    _hidden_records,
    _hidden_overlays,
]


# -- what removes them ---------------------------------------------------

URL = (
    f"https://x/releases/download/rocky9-x86_64-{KVER}/"
    f"manifest-rocky9-x86_64-{KVER}.json"
)
FETCH = ["target", "fetch", "rocky9", "--arch", "x86_64", "--url", URL]
FETCH += ["--replace", "--force"]
CLEAN = ["target", "clean", "rocky9"]
DELETE = ["target", "delete", "rocky9", "--yes"]

# Each command, and what it takes to go ahead under a stopped VM.
REMOVE = [
    pytest.param([*CLEAN, "--arch", "x86_64"], "--force", id="clean"),
    pytest.param([*CLEAN, "--all-arches"], "--force", id="clean-all-arches"),
    pytest.param([*DELETE, "--arch", "x86_64"], "--force", id="delete"),
    pytest.param([*DELETE, "--all-arches"], "--force", id="delete-all-arches"),
    pytest.param(FETCH, "--break-vms", id="fetch-replace"),
]
ARCHIVE = ["target", "archive", "rocky9"]


@pytest.mark.parametrize("argv,flag", REMOVE)
@pytest.mark.parametrize("user", STOPPED)
def test_a_stopped_user_has_to_be_overridden(
    host: Host,
    capsys: pytest.CaptureFixture[str],
    user: Callable[[Host], str],
    argv: list[str],
    flag: str,
) -> None:
    name = user(host)
    assert _run_main(argv) == EXIT_ERROR
    assert host.whole()
    err = capsys.readouterr().err
    assert name in err
    assert f"{flag} goes ahead" in err and "never be started again" in err

    assert _run_main([*argv, flag]) == EXIT_OK
    assert not host.image.exists() and not host.kernel.exists()


@pytest.mark.parametrize("argv,flag", REMOVE)
@pytest.mark.parametrize("user", NEVER)
def test_nothing_overrides_a_user_that_may_be_running(
    host: Host,
    capsys: pytest.CaptureFixture[str],
    user: Callable[[Host], str],
    argv: list[str],
    flag: str,
) -> None:
    name = user(host)
    assert _run_main([*argv, flag]) == EXIT_ERROR
    assert host.whole()
    assert name in capsys.readouterr().err


@pytest.mark.parametrize("argv,flag", REMOVE)
def test_without_users_they_go(host: Host, argv: list[str], flag: str) -> None:
    _run_main(argv)
    assert not host.image.exists() and not host.kernel.exists()


@pytest.mark.parametrize("user", [*STOPPED, *NEVER])
def test_archive_and_restore_ask_too(
    host: Host, capsys: pytest.CaptureFixture[str], user: Callable[[Host], str]
) -> None:
    """A stopped VM goes along: its paths lead through the link."""
    name = user(host)
    assert _run_main(ARCHIVE) == EXIT_ERROR
    assert name in capsys.readouterr().err
    assert _run_main([*ARCHIVE, "--force"]) == (
        EXIT_OK if user in STOPPED else EXIT_ERROR
    )
    assert host.arch.is_symlink() == (user in STOPPED)
    assert host.whole()
    if user in STOPPED:
        restore = ["target", "restore", "rocky9"]
        # No queue takes a template whose image has another path now.
        assert _run_main(restore) == (
            EXIT_OK if user is _template else EXIT_ERROR
        )
        if user is _template:
            return
        assert _run_main([*restore, "--force"]) == EXIT_OK
        assert host.whole() and not host.arch.is_symlink()


@pytest.mark.parametrize("user", [*STOPPED, *NEVER])
def test_ltvm_clean_passes_over_them(
    host: Host, user: Callable[[Host], str]
) -> None:
    user(host)
    _run_main(["clean", "rocky9", "--keep", "0", "--force", "--apply"])
    assert host.whole()


def test_ltvm_clean_takes_what_has_no_user(host: Host) -> None:
    _run_main(["clean", "rocky9", "--keep", "0", "--force", "--apply"])
    assert not host.image.exists() and not host.kernel.exists()


def test_ltvm_clean_looks_again_before_it_removes(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A VM made while it sized the trees."""
    real = artifact_users.scan
    scans = []

    def scan() -> artifact_users.Users:
        scans.append(1)
        if len(scans) == 2:
            host.vm()
        return real()

    monkeypatch.setattr(artifact_users, "scan", scan)
    _run_main(["clean", "rocky9", "--keep", "0", "--force", "--apply"])
    assert len(scans) > 1 and host.whole()


@pytest.mark.parametrize("user", [*STOPPED, *NEVER])
def test_a_build_leaves_them(host: Host, user: Callable[[Host], str]) -> None:
    """What it supersedes stays while anything uses it."""
    kdir, idir = host.kernel.parent, host.image.parent
    user(host)
    image_store.prune_superseded(idir)
    kernel_store.prune_superseded(kdir)
    assert host.whole()


def test_a_build_removes_what_has_no_user(host: Host) -> None:
    image_store.prune_superseded(host.image.parent)
    kernel_store.prune_superseded(host.kernel.parent)
    assert not host.image.exists() and not host.kernel.exists()


# -- the rest ------------------------------------------------------------


@pytest.mark.parametrize("argv,flag", REMOVE)
def test_a_vm_made_while_it_waits_is_seen(
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    flag: str,
) -> None:
    """A create holds the artifacts until its VM is recorded."""
    from ltvm_pkg import artifact_lock

    real = artifact_lock.replacing

    def replacing(path: Path) -> Any:
        host.vm()
        return real(path)

    monkeypatch.setattr(artifact_lock, "replacing", replacing)
    if "fetch" in argv:
        fetch_target = cli_mod.fetch_target

        def fetch(*a: Any, **kw: Any) -> Path:
            with replacing(host.arch):
                return fetch_target(*a, **kw)

        monkeypatch.setattr(cli_mod, "fetch_target", fetch)
    assert _run_main(argv) == EXIT_ERROR
    assert host.whole()


@pytest.mark.parametrize("cmd", [CLEAN, DELETE])
def test_one_arch_in_use_keeps_them_all(host: Host, cmd: list[str]) -> None:
    other = host.arch.with_name("aarch64") / "kernels" / "k" / "vmlinuz"
    other.parent.mkdir(parents=True)
    other.write_text("kernel")
    host.vm()
    assert _run_main([*cmd, "--all-arches"]) == EXIT_ERROR
    assert host.whole() and other.exists()


def test_delete_does_not_ask_what_it_will_refuse(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.vm()
    monkeypatch.setattr("builtins.input", None)
    assert _run_main([*DELETE[:-1], "--arch", "x86_64"]) == EXIT_ERROR


def test_replacing_a_variant_leaves_the_vms_of_the_base(host: Host) -> None:
    host.vm()
    variant = host.image.parent / "mofed-24"
    variant.mkdir()
    (variant / "base.ext4").write_text("image")
    name = f"rocky9-x86_64-{KVER}-mofed-24"
    url = f"https://x/releases/download/{name}/manifest-{name}.json"
    argv = ["target", "fetch", "rocky9", "--arch", "x86_64", "--url", url]
    argv += ["--variant", "mofed-24", "--replace"]
    assert _run_main(argv) == EXIT_OK
    assert host.whole() and not variant.exists()


@pytest.mark.parametrize("cmd", [CLEAN, DELETE])
@pytest.mark.parametrize("arches", [["--arch", "x86_64"], ["--all-arches"]])
@pytest.mark.parametrize("where", ["target", "arch", "images"])
def test_only_the_link_goes(
    host: Host, tmp_targets: Path, cmd: list[str], arches: list[str], where: str
) -> None:
    """One that archive did not make, into cold storage or out of the
    store.  What it leads to is not ltvm's."""
    link = {
        "target": host.arch.parent,
        "arch": host.arch,
        "images": host.arch / "images",
    }[where]
    cold = tmp_targets / "cold" / "rocky9" / "x86_64" / "keep"
    cold.parent.mkdir(parents=True)
    cold.touch()
    for dest in (tmp_targets / "elsewhere", tmp_targets / "cold" / "mine"):
        if where == "target" and "--arch" in arches:
            continue  # its x86_64 is a directory like any other
        link.parent.mkdir(parents=True, exist_ok=True)
        (dest / "x86_64").mkdir(parents=True)
        (dest / "x86_64" / "keep").touch()
        if link.is_dir():
            link.rename(tmp_targets / "moved-away")
        link.symlink_to(dest)
        assert _run_main([*cmd, *arches]) == EXIT_OK
        assert not os.path.lexists(link)
        assert (dest / "x86_64" / "keep").exists()
        assert cold.exists()


def test_a_targets_link_is_not_followed_to_cold_storage(
    host: Host, tmp_targets: Path
) -> None:
    storage.move_target("rocky9", None, to_cold=True, say=lambda _: None)
    top, there = host.arch.parent, tmp_targets / "elsewhere"
    host.image = Path(os.path.realpath(host.image))
    host.kernel = Path(os.path.realpath(host.kernel))
    top.rename(there)
    top.symlink_to(there)
    assert _run_main([*CLEAN, "--all-arches"]) == EXIT_OK
    assert host.whole() and not os.path.lexists(top)


@pytest.mark.parametrize("arches", [["--arch", "x86_64"], ["--all-arches"]])
def test_a_link_that_a_vm_does_without(
    host: Host, tmp_targets: Path, arches: list[str]
) -> None:
    """Its record names the place that the link leads to."""
    there = tmp_targets / "elsewhere"
    host.arch.rename(there)
    host.arch.symlink_to(there)
    vm = host.vm("co1-through")
    assert _run_main([*CLEAN, *arches]) == EXIT_ERROR
    vm.info_path.unlink()
    vm.overlay_path.unlink()
    host.image = Path(os.path.realpath(host.image))
    host.kernel = Path(os.path.realpath(host.kernel))
    host.running.add(host.vm().name)
    assert _run_main([*CLEAN, *arches]) == EXIT_OK
    assert host.whole() and not os.path.lexists(host.arch)


@pytest.mark.parametrize("cmd", [CLEAN, DELETE])
def test_all_arches_leaves_one_that_is_installed_meanwhile(
    host: Host, monkeypatch: pytest.MonkeyPatch, cmd: list[str]
) -> None:
    from ltvm_pkg.cli import build

    real = build._remove_artifact_dir

    def remove(d: Path, force: bool) -> str | None:
        assert d != host.arch.parent
        why = real(d, force)
        host.image.parent.mkdir(parents=True)
        host.image.touch()
        return why

    monkeypatch.setattr(build, "_remove_artifact_dir", remove)
    assert _run_main([*cmd, "--all-arches"]) == EXIT_ERROR
    assert host.image.exists()


def test_all_arches_takes_what_is_beside_them(host: Host) -> None:
    for name in (".storage.lock", "notes"):
        (host.arch.parent / name).touch()
    (host.arch.parent / "dangling").symlink_to("nowhere")
    assert _run_main([*CLEAN, "--all-arches"]) == EXIT_OK
    assert not host.arch.parent.exists()


def test_restore_repoints_a_record_of_a_newer_ltvm(host: Host) -> None:
    storage.move_target("rocky9", None, to_cold=True, say=lambda _: None)
    hot, host.kernel = host.kernel, Path(os.path.realpath(host.kernel))
    name = _record_of_a_newer_ltvm(host)
    assert _run_main(["target", "restore", "rocky9", "--force"]) == EXIT_OK
    assert artifact_users.record(name).kernel == str(hot)
    info = (vm_state.SOCKETS / f"{name}.info").read_text()
    assert "NICS=warpdrive" in info


def test_restore_moves_nothing_when_it_cannot_repoint(
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    storage.move_target("rocky9", None, to_cold=True, say=lambda _: None)
    host.kernel = Path(os.path.realpath(host.kernel))
    vm = host.vm()

    def update(*a: Any, **kw: Any) -> None:
        raise PermissionError(13, "a password is required")

    monkeypatch.setattr(VMInfo, "_update_fields", update)
    assert _run_main(["target", "restore", "rocky9", "--force"]) == EXIT_ERROR
    assert vm.name in capsys.readouterr().err
    assert host.arch.is_symlink() and host.whole()


@pytest.mark.parametrize("unusable", ["image", "directory"])
def test_a_template_that_no_queue_can_take(host: Host, unusable: str) -> None:
    """It gives nothing back by staying, unless a queue has it already."""
    path = host.template()
    if unusable == "image":
        host.image.unlink()
    else:
        path = path.rename(path.with_name("ab" * 32))
    assert not artifact_users.scan().uses
    lease = fork_cache.Cache().lock(path.name, fcntl.LOCK_SH)
    assert lease is not None
    with lease:
        assert all(u.running for u in artifact_users.scan().uses)
        assert len(artifact_users.scan().uses) == 2


def test_an_archived_target_by_its_cold_path(host: Host) -> None:
    """`create --image` resolves the link, so the record names the cold
    path."""
    storage.move_target("rocky9", None, to_cold=True, say=lambda _: None)
    host.image = Path(os.path.realpath(host.image))
    host.kernel = Path(os.path.realpath(host.kernel))
    host.vm()
    for argv in ([*CLEAN, "--arch", "x86_64"], [*CLEAN, "--all-arches"]):
        assert _run_main(argv) == EXIT_ERROR
        assert host.whole()


def test_a_kernel_is_known_by_the_identity_a_vm_recorded(host: Host) -> None:
    """Its record names the pointer, which has moved to a newer kernel."""
    vm = host.vm(kernel_id=kernel_store.kernel_identity(host.kernel))
    vm._update_fields({"KERNEL": str(host.kernel.with_name("vmlinuz"))})
    assert kernel_store.superseded(host.kernel.parent) == []


def test_vms_on_other_hosts_use_nothing_here(host: Host) -> None:
    vm_state.remote_dir().mkdir()
    host.vm(remote_host="elsewhere").overlay_path.unlink()
    assert not artifact_users.scan().uses


def test_a_snapshot_restores_only_what_its_vm_records(host: Host) -> None:
    """So the record of the VM is enough to keep a snapshot's image and
    kernel: if this changes, artifact_users must read the manifests."""
    saved = mem_snapshot.config_of(host.vm())
    assert saved["image"] == str(host.image)
    assert saved["kernel"] == str(host.kernel)


def test_another_users_templates_are_passed_over(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.template()

    def entries(self: Any) -> list[Path]:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(fork_cache.Cache, "entries", entries)
    assert artifact_users.scan() == artifact_users.Users()


def test_a_check_that_fails_counts_as_running(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(vm: Any) -> bool:
        raise OSError("no /proc")

    monkeypatch.setattr(processes, "is_running", fail)
    host.vm()
    assert all(u.running for u in artifact_users.scan().uses)


def test_json_names_the_vms(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    host.vm()
    assert _run_main([*CLEAN, "--arch", "x86_64", "--json"]) == EXIT_ERROR
    assert "co1-user" in json.loads(capsys.readouterr().err)["error"]


# -- what is in use, and no VM says so -----------------------------------

PRUNE = ["clean", "rocky9", "--keep", "0", "--force", "--apply"]
RESTORE = ["target", "restore", "rocky9"]


def test_a_build_keeps_what_a_create_has_picked(host: Host) -> None:
    def prune() -> None:
        image_store.prune_superseded(host.image.parent)
        kernel_store.prune_superseded(host.kernel.parent)

    with artifact_lock.picking(host.arch):
        prune()
        assert host.whole()
    prune()
    assert not host.image.exists() and not host.kernel.exists()


@pytest.mark.parametrize(
    "lock,why,cmds",
    [
        (
            "fetch",
            "a fetch is running",
            [
                PRUNE,
                ARCHIVE,
                RESTORE,
                [*CLEAN, "--arch", "x86_64"],
                [*CLEAN, "--all-arches"],
                [*DELETE, "--arch", "x86_64"],
            ],
        ),
        # clean and delete wait for these
        ("use", "in use by ", [PRUNE, ARCHIVE, RESTORE]),
    ],
)
def test_nothing_goes_while_something_else_uses_it(
    host: Host,
    capsys: pytest.CaptureFixture[str],
    lock: str,
    why: str,
    cmds: list[list[str]],
) -> None:
    """A fetch unpacks there long before it installs, and a build reads a
    kernel that no VM has."""
    path = artifact_lock.lock_path(host.arch, lock)
    assert path is not None
    for cmd in cmds:
        if cmd is RESTORE:
            assert _run_main(ARCHIVE) == EXIT_OK
        before = host.arch.is_symlink()
        capsys.readouterr()
        with path.open("a") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            assert _run_main(cmd) == EXIT_ERROR, cmd
        out = capsys.readouterr()
        assert why in out.out + out.err, cmd
        assert host.whole() and host.arch.is_symlink() == before
        if cmd is RESTORE:
            assert _run_main(cmd) == EXIT_OK
    assert _run_main(cmds[0]) == EXIT_OK
    assert not host.image.exists() and not host.kernel.exists()
