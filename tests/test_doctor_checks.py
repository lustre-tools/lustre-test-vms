"""What each check of `ltvm doctor` finds, repairs and cannot repair.

Through `doctor --json`, whose issues and fix_failures are the counts a
check adds to and whose report is the lines it prints.  tests/
test_vm_doctor.py has the rest of doctor: the prompt, the exit code and
the checks with helpers of their own.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import (
    bridge_addresses,
    build_volumes,
    host_checks,
    host_nics,
    host_subids,
    image_export,
    lockfiles,
    rootless,
    shmrdma_req,
    storage,
    target_config,
    vhost_net,
    vm_claim,
    vm_commands,
    vm_state,
    whpx_report,
)
from ltvm_pkg.findings import NO_REPAIR, advice, fact, issue
from ltvm_pkg.vm_state import MARKER, VMInfo, VMNotFound
from tests.test_vm_doctor import doctor_env, tmp_vmdir  # noqa: F401

CLEAN: tuple[int, int, list[str]] = (0, 0, [])


@dataclass
class Host:
    """A host with nothing wrong but what a test puts there."""

    root: Path
    hosts: Path
    ssh_config: Path
    run: MagicMock
    capsys: pytest.CaptureFixture[str]
    usual: tuple[str, ...] = ()

    @property
    def sockets(self) -> Path:
        return self.root / "sockets"

    @property
    def overlays(self) -> Path:
        return self.root / "overlays"

    def vm(self, name: str, **fields: Any) -> VMInfo:
        vm = VMInfo(name=name, ip="10.0.0.1", **fields)
        vm.save()
        return vm

    def doctor(
        self, fix: bool = False, **options: Any
    ) -> tuple[int, int, list[str]]:
        """(issues, fixes that failed, the lines a clean host lacks)."""
        self.capsys.readouterr()
        args = argparse.Namespace(fix=fix, json=True, **options)
        rc = vm_commands.cmd_doctor(args)
        got = json.loads(self.capsys.readouterr().out)
        issues, failures = got["issues"], got["fix_failures"]
        assert rc == int(bool(failures if fix else issues))
        said = [line for line in got["report"] if line not in self.usual]
        return issues, failures, said


def _on_a_mac(swap: pytest.MonkeyPatch, mac: bool) -> None:
    swap.setattr(vm_commands, "is_macos", lambda: mac)
    swap.setattr(host_checks, "is_macos", lambda: mac)


@pytest.fixture
def swap(
    doctor_env: dict,  # noqa: F811
) -> Iterator[pytest.MonkeyPatch]:
    """A monkeypatch that is undone before doctor_env.

    doctor_env asks for pytest's own first, so that one is undone last,
    and would leave doctor_env's stubs behind for the tests after.
    """
    with pytest.MonkeyPatch.context() as patches:
        yield patches


@pytest.fixture
def host(
    doctor_env: dict,  # noqa: F811
    tmp_vmdir: Path,  # noqa: F811
    swap: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Host:
    artifacts = tmp_vmdir / "artifacts"
    artifacts.mkdir()
    swap.setattr(target_config, "ARTIFACTS_DIR", artifacts)
    _on_a_mac(swap, False)
    swap.setattr(host_nics, "doctor", lambda: [])
    h = Host(
        tmp_vmdir,
        doctor_env["hosts"],
        doctor_env["ssh_dir"] / "config",
        doctor_env["run"],
        capsys,
    )
    issues, failures, usual = h.doctor()
    assert (issues, failures) == (0, 0)
    h.usual = tuple(usual)
    return h


@pytest.fixture
def stuck(swap: pytest.MonkeyPatch) -> None:
    """Root's files, on a host where sudo is refused."""

    def unlink(path: Path, missing_ok: bool = False) -> None:
        raise PermissionError(f"not yours: {path}")

    no = MagicMock(returncode=1, stderr="sudo: a password is required\n")
    swap.setattr(Path, "unlink", unlink)
    for module in (vm_commands, lockfiles):
        swap.setattr(module, "sudo_run", lambda *a, **k: no)


REFUSED = "  NOT fixed: sudo: a password is required"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ── modes ────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["sockets", "overlays"])
def test_tight_vm_dir(host: Host, name: str) -> None:
    d = host.root / name
    d.chmod(0o711)
    tight = f"tight perms: {d} is 0o711 (want 0o755)"
    assert host.doctor() == (1, 0, [tight])
    assert host.doctor(fix=True) == (1, 0, [tight, "  fixed: chmod 755"])
    assert _mode(d) == 0o755
    assert host.doctor() == CLEAN


def test_no_vm_dirs_yet(host: Host) -> None:
    host.sockets.rmdir()
    host.overlays.rmdir()
    assert host.doctor() == CLEAN


def test_tight_vm_dir_of_the_ltvm_group_gets_the_shared_mode(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    gid = host.sockets.stat().st_gid
    swap.setattr(host_checks, "group_id", lambda name: gid)
    swap.setattr(rootless, "readiness", rootless.Readiness)
    host.sockets.chmod(0o711)
    _, _, said = host.doctor(fix=True)
    assert said[:2] == [
        f"tight perms: {host.sockets} is 0o711 (want 0o3775)",
        "  fixed: chmod 3775",
    ]


def test_modes_that_cannot_be_changed(host: Host) -> None:
    """Regression: said, but not counted as fixes that failed, so doctor
    exited 0."""
    host.vm("a")
    host.sockets.chmod(0o711)
    (host.sockets / "a.info").chmod(0o600)
    no = OSError("read-only")
    with (
        patch.object(Path, "chmod", side_effect=no),
        patch.object(vm_commands, "chmod_regular", side_effect=no),
    ):
        assert host.doctor(fix=True) == (
            2,
            2,
            [
                f"tight perms: {host.sockets} is 0o711 (want 0o755)",
                "  NOT fixed: read-only",
                "tight perms: a.info is 0o600 (want 0o644)",
                "  NOT fixed: read-only",
            ],
        )


@pytest.mark.parametrize(
    ("owner", "parent", "mode", "through_sudo"),
    [
        (0, 0, 0o755, True),
        (0, 0, 0o1777, True),
        (0, 0, 0o777, False),
        (0, 1001, 0o755, False),
        (1001, 0, 0o755, False),
    ],
)
def test_sudo_chmod_only_where_no_one_can_swap_the_file(
    host: Host,
    swap: pytest.MonkeyPatch,
    owner: int,
    parent: int,
    mode: int,
    through_sudo: bool,
) -> None:
    """`sudo chmod` follows a symlink.  Regression: a file that could not
    be changed was said, and not counted as a fix that failed."""
    host.vm("a")
    info = host.sockets / "a.info"
    info.chmod(0o600)
    lstat, stat_ = Path.lstat, Path.stat

    def like(st: os.stat_result, uid: int, bits: int) -> SimpleNamespace:
        kind = stat.S_IFMT(st.st_mode)
        return SimpleNamespace(st_mode=kind | bits, st_uid=uid, st_gid=uid)

    def its_lstat(path: Path) -> Any:
        st = lstat(path)
        return like(st, owner, 0o600) if path == info else st

    def its_stat(path: Path, **kw: Any) -> Any:
        st = stat_(path, **kw)
        return like(st, parent, mode) if path == host.sockets else st

    swap.setattr(Path, "lstat", its_lstat)
    swap.setattr(Path, "stat", its_stat)
    with (
        patch.object(vm_commands, "_check_vm_dir_modes", lambda: []),
        patch.object(
            vm_commands, "chmod_regular", side_effect=PermissionError("no")
        ),
        patch.object(vm_commands, "sudo_run") as sudo,
    ):
        issues, failures, _ = host.doctor(fix=True)
    assert (issues, failures) == (1, int(not through_sudo))
    assert sudo.called is through_sudo


def test_tight_info_file(host: Host) -> None:
    host.vm("a")
    host.vm("b")
    info = host.sockets / "b.info"
    info.chmod(0o600)
    tight = "tight perms: b.info is 0o600 (want 0o644)"
    assert host.doctor() == (1, 0, [tight])
    assert host.doctor(fix=True) == (1, 0, [tight, "  fixed: chmod 644"])
    assert _mode(info) == 0o644
    assert host.doctor() == CLEAN


def test_an_info_file_that_goes_away_is_skipped(host: Host) -> None:
    host.vm("a")
    info = host.sockets / "a.info"
    info.chmod(0o600)
    lstat = Path.lstat

    def gone(path: Path) -> os.stat_result:
        if path == info:
            raise FileNotFoundError(path)
        return lstat(path)

    with patch.object(Path, "lstat", gone):
        assert host.doctor() == CLEAN


# ── running VMs without root ─────────────────────────────


def test_unreadable_base_image(host: Host, swap: pytest.MonkeyPatch) -> None:
    swap.setattr(rootless, "readiness", rootless.Readiness)
    ready = "unprivileged VMs: ready (socket_vmnet)"
    images = target_config.ARTIFACTS_DIR / "rocky9" / "x86_64" / "images" / "k"
    images.mkdir(parents=True)
    img = images / "base.ext4"
    img.write_bytes(b"")
    img.chmod(0o600)
    tight = f"base image not readable by other users: {img}"
    assert host.doctor() == (1, 0, [ready, tight])
    with patch.object(vm_commands, "chmod_regular", side_effect=OSError("no")):
        assert host.doctor(fix=True) == (
            1,
            1,
            [ready, tight, "  NOT fixed: no"],
        )
    assert host.doctor(fix=True) == (
        1,
        0,
        [ready, tight, "  fixed: chmod 644"],
    )
    assert _mode(img) == 0o644
    assert host.doctor() == (0, 0, [ready])


def test_no_vm_dir_reads_as_a_classic_host(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    swap.setattr(host_checks, "group_id", lambda name: 4242)
    swap.setattr(vm_state, "VM_DIR", host.root / "gone")
    assert host.doctor() == CLEAN


def test_a_mac_an_older_ltvm_set_up_still_passes(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    """Its VMs run with sudo, and doctor did not ask there before."""
    _on_a_mac(swap, True)
    gid = vm_state.VM_DIR.stat().st_gid
    swap.setattr(host_checks, "group_id", lambda name: gid)
    lacking = rootless.Readiness(problems=["no socket for the group"])
    swap.setattr(rootless, "readiness", lambda: lacking)
    issues, _, said = host.doctor()
    assert issues == 0
    note = "note: unprivileged VMs unavailable: no socket for the group"
    assert note in said


# ── VM records ───────────────────────────────────────────


def test_vm_records_are_checked_in_the_order_of_their_names(
    host: Host,
) -> None:
    host.vm("a", pid=99998)
    (host.sockets / "b.info").write_text("NAME=b\nIP=10.0.0.2\nPID=x\n")
    host.vm("c", pid=99999)
    issues, failures, said = host.doctor(fix=True)
    assert (issues, failures) == (3, 1)
    assert [line.split(" (")[0] for line in said] == [
        "stale PID: a",
        "  fixed: reset PID to 0",
        "unreadable VM state: b",
        "  NOT fixed: doctor has no repair for this",
        "stale PID: c",
        "  fixed: reset PID to 0",
    ]
    assert host.doctor()[0] == 1


def test_a_vm_destroyed_meanwhile_is_no_issue(host: Host) -> None:
    host.vm("a", pid=99999)
    with patch.object(VMInfo, "load", side_effect=VMNotFound("a")):
        assert host.doctor() == CLEAN


def test_whpx_is_asked_about_the_readable_vms(host: Host) -> None:
    host.vm("a")
    (host.sockets / "b.info").write_text("NAME=b\nIP=10.0.0.2\nPID=x\n")
    found = [issue("one"), issue("two")]
    with patch.object(whpx_report, "doctor", return_value=found) as doctor:
        issues, _, _ = host.doctor()
    assert issues == 3
    assert [vm.name for vm in doctor.call_args.args[0]] == ["a"]


# ── orphan files ─────────────────────────────────────────

MB = b"\0" * (1 << 20)


def test_orphan_overlay_and_its_disks(host: Host) -> None:
    host.vm("kept")
    for name in ("kept.qcow2", "kept-disk1.img"):
        (host.overlays / name).write_bytes(b"")
    (host.overlays / "gone.qcow2").write_bytes(MB)
    (host.overlays / "gone-disk1.img").write_bytes(b"")
    orphan = "note: orphan overlay: gone (1M)"
    # The overlay accounts for its disk while it is there.
    assert host.doctor() == (0, 0, [orphan])
    assert host.doctor(fix=True) == (0, 0, [orphan, "  fixed: removed"])
    assert sorted(f.name for f in host.overlays.iterdir()) == [
        "kept-disk1.img",
        "kept.qcow2",
    ]


def test_orphan_disk(host: Host) -> None:
    host.vm("no-overlay-yet")
    (host.overlays / "no-overlay-yet-disk1.img").write_bytes(b"")
    disk = host.overlays / "gone-nvme0.img"
    disk.write_bytes(MB)
    orphan = "note: orphan disk: gone-nvme0.img (1M)"
    assert host.doctor() == (0, 0, [orphan])
    assert host.doctor(fix=True) == (0, 0, [orphan, "  fixed: removed"])
    assert not disk.exists()
    assert host.doctor() == CLEAN


@pytest.mark.parametrize(
    ("name", "said"),
    [
        ("gone.pid", "orphan pid: gone.pid"),
        ("gone.log", "orphan log: gone.log"),
        ("gone.qmp", "orphan qmp: gone.qmp"),
        ("gone.watch.qmp", "orphan qmp: gone.watch.qmp"),
        (".gone.info.lock", "orphan info lock: .gone.info.lock"),
    ],
)
def test_orphan_socket_file(host: Host, name: str, said: str) -> None:
    host.vm("kept")
    (host.sockets / name.replace("gone", "kept")).write_text("")
    f = host.sockets / name
    f.write_text("")
    note = f"note: {said}"
    assert host.doctor() == (0, 0, [note])
    assert host.doctor(fix=True) == (0, 0, [note, "  fixed: removed"])
    assert not f.exists()
    assert host.doctor() == CLEAN


def test_a_lock_in_use_is_no_orphan(host: Host) -> None:
    """Regression: --fix removed it under a `cluster create`."""
    lock = host.sockets / ".co1.info.lock"
    with lockfiles.lock_file(lock):
        assert host.doctor() == CLEAN
        assert host.doctor(fix=True) == CLEAN
        assert lock.exists()


def test_a_lock_that_is_taken_meanwhile_is_waited_for(host: Host) -> None:
    lock = host.sockets / ".co1.info.lock"
    lock.write_text("")
    (found,) = vm_commands._check_orphan_socket_files()
    assert found.repair is not None
    with concurrent.futures.ThreadPoolExecutor() as pool:
        with lockfiles.lock_file(lock):
            repair = pool.submit(found.repair)
            with pytest.raises(concurrent.futures.TimeoutError):
                repair.result(timeout=0.1)
            assert lock.exists()
        assert repair.result(timeout=10) == "removed"
    assert not lock.exists()


@pytest.mark.usefixtures("stuck")
@pytest.mark.parametrize(
    ("name", "said"),
    [
        ("overlays/gone.qcow2", "orphan overlay: gone (0M)"),
        ("overlays/gone-disk1.img", "orphan disk: gone-disk1.img (0M)"),
        ("sockets/gone.pid", "orphan pid: gone.pid"),
        ("sockets/.gone.info.lock", "orphan info lock: .gone.info.lock"),
    ],
)
def test_orphans_that_cannot_be_removed(
    host: Host, name: str, said: str
) -> None:
    f = host.root / name
    f.write_bytes(b"")
    assert host.doctor(fix=True) == (0, 1, [f"note: {said}", REFUSED])
    assert f.exists()


def test_an_orphan_that_belongs_to_root_goes_through_sudo(host: Host) -> None:
    f = host.sockets / "gone.pid"
    f.write_text("")
    ok = MagicMock(returncode=0)
    with (
        patch.object(Path, "unlink", side_effect=PermissionError),
        patch.object(vm_commands, "sudo_run", return_value=ok) as sudo,
    ):
        assert host.doctor(fix=True)[:2] == (0, 0)
    sudo.assert_called_once_with(["rm", "-f", str(f)], check=False, quiet=True)


def test_an_orphan_on_a_broken_disk_does_not_ask_sudo(host: Host) -> None:
    (host.sockets / "gone.pid").write_text("")
    with (
        patch.object(Path, "unlink", side_effect=OSError("I/O error")),
        patch.object(vm_commands, "sudo_run") as sudo,
    ):
        assert host.doctor(fix=True) == (
            0,
            1,
            ["note: orphan pid: gone.pid", "  NOT fixed: I/O error"],
        )
    sudo.assert_not_called()


def test_stale_vm_kernel_is_never_fixed(host: Host) -> None:
    host.vm("a", kernel=str(host.root / "vmlinuz-gone"))
    host.vm("b")
    stale = (
        f"stale VM kernel: a: kernel file gone: {host.root / 'vmlinuz-gone'}"
    )
    how = (
        "recreate a, or `ltvm vm set a --current-kernel` and copy the new "
        "modules into it"
    )
    assert host.doctor() == (1, 0, [stale, f"  fix: {how}"])
    assert host.doctor(fix=True) == (1, 1, [stale, f"  NOT fixed: {how}"])


# ── clusters ─────────────────────────────────────────────


def _cluster(host: Host, name: str, *nodes: str) -> Path:
    path = host.sockets / f"{name}.cluster"
    path.write_text(
        json.dumps(
            {"name": name, "nodes": [{"name": n, "roles": []} for n in nodes]}
        )
    )
    return path


def test_orphan_cluster(host: Host) -> None:
    path = _cluster(host, "co1", "co1-mds", "co1-oss")
    orphan = "note: orphan cluster: co1 (all nodes destroyed)"
    assert host.doctor() == (0, 0, [orphan])
    assert host.doctor(fix=True) == (0, 0, [orphan, "  fixed: removed"])
    assert not path.exists()
    assert host.doctor() == CLEAN


@pytest.mark.parametrize("here", [(), ("co1-mds",)])
def test_a_cluster_on_other_hosts_is_whole(
    host: Host, here: tuple[str, ...]
) -> None:
    """Regression: doctor looked for its VMs on this host only, and --fix
    removed the record of a cluster that was running."""
    remote = host.sockets / "remote"
    remote.mkdir()
    for name in ("co1-mds", "co1-oss"):
        if name in here:
            host.vm(name)
        else:
            (remote / f"{name}.info").write_text("")
        (host.sockets / f".{name}.info.lock").write_text("")
    path = _cluster(host, "co1", "co1-mds", "co1-oss")
    assert host.doctor(fix=True) == CLEAN
    assert path.exists()


@pytest.mark.usefixtures("stuck")
def test_orphan_cluster_that_cannot_be_removed(host: Host) -> None:
    path = _cluster(host, "co1", "co1-mds")
    orphan = "note: orphan cluster: co1 (all nodes destroyed)"
    why = "cannot remove the record of cluster co1"
    refused = f"  NOT fixed: {why}: sudo: a password is required"
    assert host.doctor(fix=True) == (0, 1, [orphan, refused])
    assert path.exists()


def test_nodes_on_other_hosts_are_not_gone(host: Host) -> None:
    """A cluster with every node on other hosts was an orphan, and --fix
    removed its record."""
    path = _cluster(host, "co1", "co1-mds", "co1-oss")
    for name in ("co1-mds", "co1-oss"):
        host.vm(name, remote_host="h1")
    assert VMInfo.remote_names() == ["co1-mds", "co1-oss"]
    assert host.doctor(fix=True) == CLEAN
    assert path.exists()


def test_degraded_cluster_is_reported_and_left(host: Host) -> None:
    host.vm("co1-mds")
    path = _cluster(host, "co1", "co1-mds", "co1-oss", "co1-c1")
    said = "degraded cluster: co1 (missing nodes: co1-oss, co1-c1)"
    how = (
        "recreate them, or `ltvm cluster destroy co1` if it is no longer wanted"
    )
    assert host.doctor() == (1, 0, [said, f"  fix: {how}"])
    # Regression: --fix counted no failure, and exited 0.
    assert host.doctor(fix=True) == (1, 1, [said, f"  NOT fixed: {how}"])
    assert path.exists()


def test_corrupt_cluster_does_not_stop_the_others(host: Host) -> None:
    host.vm("co3-mds")
    _cluster(host, "co3", "co3-mds")
    (host.sockets / "co1.cluster").write_text("{")
    _cluster(host, "co2", "co2-mds")
    issues, failures, said = host.doctor(fix=True)
    assert (issues, failures) == (1, 1)
    assert said[0].startswith("corrupt cluster state: co1: ")
    assert "note: orphan cluster: co2 (all nodes destroyed)" in said


@pytest.mark.parametrize("nodes", ["[null]", "[{}]", "7"])
def test_a_cluster_whose_nodes_do_not_load(host: Host, nodes: str) -> None:
    """Regression: the record loads and its nodes raise, which ended
    doctor without a report."""
    path = host.sockets / "co1.cluster"
    path.write_text(f'{{"name": "co1", "nodes": {nodes}}}')
    _cluster(host, "co2", "co2-mds")
    issues, failures, said = host.doctor(fix=True)
    assert (issues, failures) == (1, 1)
    assert said[0].startswith("corrupt cluster state: co1: ")
    assert "note: orphan cluster: co2 (all nodes destroyed)" in said
    assert path.exists()


def test_a_cluster_made_anew_keeps_its_record(host: Host) -> None:
    path = _cluster(host, "co1", "co1-mds")
    (orphan,) = vm_commands._check_clusters()
    assert orphan.repair is not None
    host.vm("co1-mds")
    assert orphan.repair() == "replaced"
    assert path.exists()


def test_unprivileged_vms_are_asked_about_once(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    """Regression: three checks each looked at the bridge helper, its ACL
    and the directories."""
    ask = MagicMock(return_value=rootless.Readiness())
    swap.setattr(rootless, "readiness", ask)
    host.doctor()
    ask.assert_called_once_with()


def test_a_cluster_destroyed_meanwhile_is_no_issue(host: Host) -> None:
    names = ["co1"]
    with patch.object(vm_commands.ClusterInfo, "all_names", lambda: names):
        assert host.doctor() == CLEAN


# ── names ────────────────────────────────────────────────


def _entries(*names: str) -> str:
    lines = [f"10.0.0.9 {n} {MARKER}:{n}\n" for n in names]
    return "127.0.0.1 localhost\n" + "".join(lines)


def test_stale_hosts_entry(host: Host) -> None:
    host.vm("kept")
    host.hosts.write_text(_entries("kept", "gone"))
    stale = "stale hosts entry: gone"
    assert host.doctor() == (1, 0, [stale])

    def unregister(name: str) -> None:
        host.hosts.write_text(_entries("kept"))

    with patch.object(vm_commands, "unregister_ssh_name", unregister):
        assert host.doctor(fix=True) == (
            1,
            0,
            [stale, f"  fixed: removed from {host.hosts}"],
        )
    assert host.doctor() == CLEAN


def test_stale_hosts_entry_that_needs_root(host: Host) -> None:
    host.hosts.write_text(_entries("gone"))
    with patch.object(vm_commands, "unregister_ssh_name"):
        assert host.doctor(fix=True) == (
            1,
            1,
            [
                "stale hosts entry: gone",
                f"  NOT fixed: still in {host.hosts}; removing it needs root",
            ],
        )


def test_no_hosts_file(host: Host) -> None:
    host.hosts.unlink()
    assert host.doctor() == CLEAN


def test_stale_hosts_d_entry(host: Host, swap: pytest.MonkeyPatch) -> None:
    host.vm("kept")
    entries = ["gone", "kept"]
    swap.setattr(rootless, "hosts_entries", lambda: list(entries))
    stale = "stale hosts.d entry: gone"
    assert host.doctor() == (1, 0, [stale])
    with patch.object(
        rootless, "remove_hosts_entry", side_effect=OSError("not yours")
    ):
        assert host.doctor(fix=True) == (
            1,
            1,
            [stale, "  NOT fixed: not yours"],
        )
    with patch.object(rootless, "remove_hosts_entry", entries.remove):
        assert host.doctor(fix=True) == (
            1,
            0,
            [stale, f"  fixed: removed from {rootless.HOSTS_DIR}"],
        )
    assert host.doctor() == CLEAN


def test_stale_ssh_config(host: Host) -> None:
    host.vm("kept")
    host.ssh_config.write_text(_entries("kept", "gone"))
    stale = "stale ssh config: gone"
    assert host.doctor() == (1, 0, [stale])
    with patch.object(vm_commands, "unregister_ssh_name") as unregister:
        # Regression: this one said fixed without looking again.
        needs_root = (
            f"  NOT fixed: still in {host.ssh_config}; removing it needs root"
        )
        assert host.doctor(fix=True) == (1, 1, [stale, needs_root])
    unregister.assert_called_once_with("gone")

    def unregister_it(name: str) -> None:
        host.ssh_config.write_text(_entries("kept"))

    with patch.object(vm_commands, "unregister_ssh_name", unregister_it):
        fixed = f"  fixed: removed from {host.ssh_config}"
        assert host.doctor(fix=True) == (1, 0, [stale, fixed])
    host.ssh_config.unlink()
    assert host.doctor() == CLEAN


# ── TAPs ─────────────────────────────────────────────────


def _ip_link(*taps: str) -> MagicMock:
    lines = [f"{i}: {tap}: <BROADCAST>\n" for i, tap in enumerate(taps, 3)]
    return MagicMock(returncode=0, stdout="".join(["1: lo: <UP>\n", *lines]))


@pytest.mark.parametrize(
    ("rc", "stderr", "said"),
    [
        (0, "", "  fixed: removed"),
        (1, "not permitted\n", "  NOT fixed: not permitted"),
        (1, None, "  NOT fixed: unknown error"),
    ],
)
def test_orphan_tap(host: Host, rc: int, stderr: str | None, said: str) -> None:
    host.run.return_value = _ip_link("tap-gone")
    assert host.doctor() == (1, 0, ["orphan TAP: tap-gone"])
    done = MagicMock(returncode=rc, stderr=stderr)
    with patch.object(vm_commands, "sudo_run", return_value=done) as sudo:
        assert host.doctor(fix=True) == (
            1,
            rc,
            ["orphan TAP: tap-gone", said],
        )
    sudo.assert_called_once_with(
        ["ip", "link", "del", "tap-gone"], check=False, quiet=True
    )


def test_a_vm_record_this_user_cannot_read(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    """Regression: doctor ended there, without a report.  Its extra NICs
    are not known, so no TAP is taken for an orphan."""
    host.vm("b", pid=10)
    host.vm("closed")
    closed = host.sockets / "closed.info"
    real = Path.read_text

    def read_text(path: Path, *a: Any, **k: Any) -> str:
        if path == closed:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *a, **k)

    swap.setattr(Path, "read_text", read_text)
    swap.setattr(vm_commands, "is_running", lambda vm: False)
    host.run.return_value = _ip_link("tap-closed-1", "tap-gone")
    denied = f"[Errno 13] Permission denied: '{closed}'"
    with patch.object(vm_commands, "sudo_run") as sudo:
        assert host.doctor(fix=True) == (
            3,
            2,
            [
                "stale PID: b (pid 10 dead)",
                "  fixed: reset PID to 0",
                f"unreadable VM state: closed ({denied}); not checked",
                f"  NOT fixed: {NO_REPAIR}",
                f"could not check TAPs: PermissionError: {denied}",
                f"  NOT fixed: {NO_REPAIR}",
            ],
        )
    sudo.assert_not_called()


def test_only_the_taps_of_running_and_unreadable_vms_are_theirs(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    host.vm("up", pid=10, tap="tap-up")
    host.vm("down", tap="tap-down")
    info = host.sockets / "up.info"
    info.write_text(info.read_text().replace("NICS=\n", "NICS=tcp|tcp\n"))
    (host.sockets / "odd.info").write_text("NAME=odd\nPID=x\nNICS=tcp\n")
    swap.setattr(vm_commands, "is_running", lambda vm: vm.name == "up")
    swap.setattr(vm_commands, "run_state", lambda vm: "running")
    host.run.return_value = _ip_link(
        "tap-up", "tap-up-1", "tap-up-2", "tap-up-3", "tap-down", "tap-odd-1"
    )
    issues, _, said = host.doctor()
    assert issues == 3
    assert said[0].startswith("unreadable VM state: odd ")
    assert said[1:] == ["orphan TAP: tap-up-3", "orphan TAP: tap-down"]


def test_no_taps_are_orphans_when_ip_fails(host: Host) -> None:
    host.run.return_value = MagicMock(returncode=1, stdout="3: tap-x: <>")
    assert host.doctor() == CLEAN


def test_the_checks_after_the_taps_run_without_ip(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    """Regression: doctor died there on a host without iproute2."""
    host.run.side_effect = FileNotFoundError("ip")
    note = "note: no `ip` command (iproute2) here; TAPs not checked"
    swap.setattr(vm_claim, "claims_dir_ok", lambda: False)
    swap.setattr(vm_claim, "claims_dir_self_heals", lambda: False)
    issues, _, (line, claims) = host.doctor()
    assert (issues, line) == (1, note)
    assert claims.startswith("VM claims unavailable")


def test_a_mac_has_no_taps_to_list(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    _on_a_mac(swap, True)
    host.run.side_effect = FileNotFoundError("ip")
    assert host.doctor()[0] == 0


# ── export tools ─────────────────────────────────────────


def test_missing_export_tools(host: Host) -> None:
    missing = ["missing host tool: parted", "missing host tool: mkfs.vfat"]
    data = {"missing": missing, "note": None}
    with _sees("export_tools", data):
        said = [f"note: {m} (needed by `ltvm target export`)" for m in missing]
        how = "  fix: `sudo ltvm install`"
        assert host.doctor(fix=True) == (0, 0, [*said, how])


def test_a_host_without_grubs_x86_modules_is_told_so(
    host: Host,
    swap: pytest.MonkeyPatch,
    real_host_checks: Callable[..., None],
) -> None:
    real_host_checks("export_tools")
    swap.setattr(image_export, "x86_grub_packaged", lambda: False)
    note = f"note: {image_export.X86_GRUB_NOTE}; not checked"
    assert host.doctor() == (0, 0, [note])


# ── claims ───────────────────────────────────────────────


def test_claims_dir_only_root_can_make(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    vm_claim.CLAIMS_DIR.chmod(0o755)
    swap.setattr(vm_claim, "claims_dir_self_heals", lambda: False)
    said = f"VM claims unavailable: {vm_claim.CLAIMS_DIR} missing or not"
    issues, failures, (line,) = host.doctor()
    assert (issues, failures) == (1, 0)
    assert line.startswith(said)
    with patch.object(
        vm_claim, "ensure_claims_dir", side_effect=RuntimeError("no sudo")
    ):
        assert host.doctor(fix=True) == (
            1,
            1,
            [line, "  NOT fixed: no sudo"],
        )
    assert host.doctor(fix=True) == (
        1,
        0,
        [line, f"  fixed: set up {vm_claim.CLAIMS_DIR}"],
    )
    assert host.doctor() == CLEAN


def test_own_claims_dir_that_cannot_be_set_up(host: Host) -> None:
    """Not an issue, and still a fix that failed."""
    vm_claim.CLAIMS_DIR.chmod(0o755)
    with patch.object(
        vm_claim, "ensure_claims_dir", side_effect=OSError("read-only")
    ):
        issues, failures, said = host.doctor(fix=True)
    assert (issues, failures) == (0, 1)
    assert said[1:] == ["  NOT fixed: read-only"]


def test_stale_claim(host: Host, swap: pytest.MonkeyPatch) -> None:
    claims = {
        n: vm_claim.Claim(vm=n, owner=f"session-{n}", user="u", expires=when)
        for n, when in (("old", 1.0), ("new", None))
    }
    swap.setattr(vm_claim, "all_claims", lambda: dict(claims))
    _, _, said = host.doctor()
    assert said == [f"note: stale claim: old ({claims['old'].describe()})"]
    denied = vm_claim.ClaimError("cannot open it")
    for clear, went in (
        ({"side_effect": denied}, "  NOT fixed: cannot open it"),
        ({"return_value": False}, "  fixed: left: it is another now"),
        ({"return_value": True}, "  fixed: cleared"),
    ):
        with patch.object(vm_claim, "clear", **clear) as cleared:
            failed = int("NOT" in went)
            assert host.doctor(fix=True) == (0, failed, [*said, went])
        cleared.assert_called_once_with(claims["old"])


# ---- what is about the host's setup ----


def _sees(key: str, data: Any) -> Any:
    """One of the host's checks sees *data*."""
    checks = host_checks.CHECKS
    check = replace(checks[key], look=lambda _subnet: data)
    return patch.object(host_checks, "CHECKS", checks | {key: check})


def test_skills_that_cannot_be_linked(host: Host) -> None:
    from ltvm_pkg import skills

    status = {"blocked": {}, "missing": {"/h/.claude": ["ltvm"]}}
    want = "note: skills not linked: ltvm -> /h/.claude"
    with (
        _sees("skills", {"root": "/repo", "home": None, **status}),
        patch.object(skills, "link_status", return_value=status),
        patch.object(skills, "install_skills") as install,
    ):
        assert host.doctor() == (0, 0, [want, "  fix: `ltvm skills`"])
        failed = "  NOT fixed: could not link ltvm -> /h/.claude"
        assert host.doctor(fix=True) == (0, 1, [want, failed])
        install.side_effect = OSError("read-only")
        failed = "  NOT fixed: read-only"
        assert host.doctor(fix=True) == (0, 1, [want, failed])


def test_completion_without_argcomplete_or_unreadable(host: Host) -> None:
    from ltvm_pkg import shell_completion

    missing = patch.object(
        shell_completion, "argcomplete_missing", return_value="pip it"
    )
    there = patch.object(
        shell_completion, "argcomplete_missing", return_value=None
    )
    fish = {"status": "failed", "path": "/f", "detail": "denied"}
    with _sees("completion", {"fish": fish}):
        with missing:
            said = ["note: tab completion needs argcomplete: pip it"]
            assert host.doctor(fix=True) == (0, 0, said)
        with there:
            issues, failures, (line, how) = host.doctor()
    assert (issues, failures) == (0, 0)
    assert line == "note: tab completion (fish): failed: /f (denied)"
    assert "--fix" in how


@pytest.mark.parametrize("problem", ["not loaded", None])
def test_vhost_net(host: Host, problem: str | None) -> None:
    data = {
        "note": None,
        "problems": ["not loaded"] if problem else [],
        "access": None,
        "closed_to_user": False,
    }
    no = RuntimeError("no such module")
    with (
        _sees("vhost_net", data),
        patch.object(vhost_net, "ensure", side_effect=no),
    ):
        issues, failures, said = host.doctor(fix=True)
    assert issues == 0
    if problem:
        assert said == [
            "note: vhost-net: not loaded",
            "  NOT fixed: no such module",
        ]
    else:
        assert said == ["vhost-net: ok"]
    assert failures == int(bool(problem))


@pytest.mark.parametrize("as_user", [False, True])
def test_vhost_net_is_the_users_where_vms_run_as_the_user(
    swap: pytest.MonkeyPatch, as_user: bool
) -> None:
    swap.setattr(host_checks, "is_macos", lambda: False)
    problems = [] if as_user else ["no bridge helper"]
    swap.setattr(
        rootless, "readiness", lambda: rootless.Readiness(problems=problems)
    )
    with patch.object(vhost_net, "look", return_value={}) as look:
        host_checks.CHECKS["vhost_net"].look(host_checks.Host(""))
    look.assert_called_once_with(qemu_as_user=as_user)


def test_user_without_subordinate_ids(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    swap.setattr("sys.platform", "linux")
    swap.setattr("getpass.getuser", lambda: "alice")
    swap.setattr(os, "getuid", lambda: 1000)
    with patch.object(
        host_subids, "missing", return_value=["subuid"]
    ) as missing:
        issues, failures, (line, how) = host.doctor(fix=True)
        assert (issues, failures) == (1, 1)
        assert line.startswith("rootless podman: alice has no subuid range")
        assert how == "  NOT fixed: `sudo ltvm install`"
        missing.assert_called_once_with("alice", 1000)
        # Rootful podman needs no range.
        swap.setattr(os, "getuid", lambda: 0)
        assert host.doctor() == CLEAN


# ---- the other files' checks ----


@pytest.mark.parametrize(
    "where",
    [build_volumes, host_nics, storage, whpx_report],
)
@pytest.mark.parametrize("fix", [False, True])
def test_issues_are_counted_and_the_rest_is_not(
    host: Host, where: Any, fix: bool
) -> None:
    found = [fact("a fact"), issue("one", "two"), advice("an advice")]
    lines = ["a fact", "one", "two", "note: an advice"]
    if fix:
        lines.insert(3, f"  NOT fixed: {NO_REPAIR}")
    with patch.object(where, "doctor", return_value=found):
        assert host.doctor(fix) == (2, 2 * fix, lines)


def test_disk_usage_that_cannot_be_read(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    with patch("shutil.disk_usage", side_effect=OSError("stale handle")):
        assert host.doctor()[0] == 0
        assert list(vm_commands._check_artifacts_disk_usage()) == []
        assert list(vm_commands._check_vm_disk_usage()) == []
    swap.setattr(target_config, "ARTIFACTS_DIR", host.root / "no" / "such")
    assert list(vm_commands._check_artifacts_disk_usage()) == []


# ---- --shmrdma ----


def test_shmrdma_is_checked_only_when_asked(host: Host) -> None:
    with (
        patch.object(shmrdma_req, "resolve_target") as resolve,
        patch.object(
            shmrdma_req, "doctor", return_value=[issue("one", "two")]
        ) as doctor,
    ):
        assert host.doctor() == CLEAN
        assert host.doctor(shmrdma=None) == CLEAN
        doctor.assert_not_called()
        issues, _, said = host.doctor(
            shmrdma="rocky9",
            kernel="5.14",
            lustre_tree="/tree",
            arch="aarch64",
        )
        assert (issues, said) == (2, ["one", "two"])
        resolve.assert_called_once_with("rocky9", "5.14", "/tree", "aarch64")
        doctor.assert_called_once_with(resolve.return_value)


# ── the whole of it ──────────────────────────────────────


@pytest.fixture
def broken(host: Host, swap: pytest.MonkeyPatch) -> Host:
    """A host with one thing wrong for every check."""
    gid = host.root.stat().st_gid
    host.vm("co1-a", pid=99999, kernel="/no/kernel", disk_dir="/no/dir")
    info = host.sockets / "co1-a.info"
    info.write_text(info.read_text().replace("MDT_DISKS=0", "MDT_DISKS=1"))
    info.chmod(0o600)
    host.sockets.chmod(0o711)
    (host.overlays / "gone.qcow2").write_bytes(b"")
    (host.overlays / "lost-disk1.img").write_bytes(b"")
    (host.sockets / "gone.pid").write_text("")
    (host.sockets / ".gone.info.lock").write_text("")
    _cluster(host, "co2", "co2-a")
    host.hosts.write_text(_entries("gone"))
    host.ssh_config.write_text(_entries("gone"))
    host.run.return_value = _ip_link("tap-gone")
    vm_claim.CLAIMS_DIR.chmod(0o755)

    def says(where: Any, what: str, value: Any) -> None:
        swap.setattr(where, what, lambda *a, **kw: value)

    says(host_checks, "group_id", gid)
    # The list of host checks has an order test of its own.
    checks = {
        k: c
        for k, c in host_checks.CHECKS.items()
        if k in ("host_setup", "unprivileged_vms")
    }
    swap.setattr(host_checks, "CHECKS", checks)
    says(vm_commands.shmrdma, "orphaned_vms", ["co1-a"])
    says(bridge_addresses, "running_nics", {})
    says(rootless, "hosts_entries", ["gone"])
    says(vm_claim, "claims_dir_self_heals", False)
    says(vm_commands, "ssh_client_config_error", "bad")
    says(vm_commands, "_check_artifacts_disk_usage", [issue("disk")])
    says(vm_commands, "_check_vm_disk_usage", [issue("VM disk")])
    says(shmrdma_req, "resolve_target", None)
    for module, name in (
        (whpx_report, "whpx"),
        (build_volumes, "volumes"),
        (storage, "storage"),
        (shmrdma_req, "shmrdma"),
        (host_nics, "nics"),
    ):
        says(module, "doctor", [issue(name)])
    return host


def test_checks_run_in_their_order(broken: Host) -> None:
    """A repair changes what a later check sees, so the order matters."""
    issues, failures, said = broken.doctor(shmrdma="rocky9")
    lines = [line for line in said if not line.startswith("  fix: ")]
    found = [line.removeprefix("note: ") for line in lines]
    assert [line.split(":")[0].split(" (")[0] for line in found] == [
        "tight perms",
        "tight perms",
        "unprivileged VMs unavailable",
        "stale PID",
        "whpx",
        "orphan overlay",
        "orphan disk",
        "missing disk dir",
        "stale VM kernel",
        "orphan pid",
        "orphan info lock",
        "the shmrdmad co1-a started against is gone",
        "orphan cluster",
        "stale hosts entry",
        "stale hosts.d entry",
        "stale ssh config",
        "orphan TAP",
        "VM claims unavailable",
        "ssh client config broken",
        "disk",
        "VM disk",
        "volumes",
        "storage",
        "shmrdma",
        "nics",
    ]
    notes = [line for line in lines if line.startswith("note: ")]
    assert (issues, failures) == (len(found) - len(notes), 0)
    assert len(notes) == 5  # the files of VMs and clusters that are gone


def test_a_fix_is_seen_by_the_checks_after_it(broken: Host) -> None:
    """Removing an overlay takes its disk along, and a stale PID that was
    reset makes a lock file of its own."""
    (broken.overlays / "gone-disk1.img").write_bytes(b"")
    (broken.sockets / "gone.pid").unlink()
    ok = MagicMock(returncode=0)
    with (
        patch.object(vm_commands, "sudo_run", return_value=ok),
        patch.object(vm_commands, "unregister_ssh_name"),
        patch.object(rootless, "remove_hosts_entry"),
    ):
        _, _, said = broken.doctor(fix=True)
    assert "note: orphan disk: gone-disk1.img (0M)" not in said
    assert (broken.sockets / ".co1-a.info.lock").exists()
    assert sorted(f.name for f in broken.overlays.iterdir()) == []
    assert _mode(broken.sockets) == rootless.SHARED_DIR_MODE


@pytest.mark.usefixtures("stuck")
def test_a_failed_fix_does_not_stop_the_checks_after_it(host: Host) -> None:
    (host.overlays / "gone.qcow2").write_bytes(b"")
    (host.sockets / "gone.pid").write_text("")
    assert host.doctor(fix=True) == (
        0,
        2,
        [
            "note: orphan overlay: gone (0M)",
            REFUSED,
            "note: orphan pid: gone.pid",
            REFUSED,
        ],
    )


def test_fix_from_the_prompt_can_be_declined_with_eof(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    host.vm("a", pid=99999)
    swap.setattr("ltvm_pkg.update_check._is_interactive", lambda: True)
    with patch("builtins.input", side_effect=EOFError):
        rc = vm_commands.cmd_doctor(argparse.Namespace(fix=False, json=False))
    assert rc == 1
    assert VMInfo.load("a").pid == 99999
