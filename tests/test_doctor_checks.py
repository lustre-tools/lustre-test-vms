"""What each check of `ltvm doctor` finds, repairs and cannot repair.

Through `doctor --json`, whose issues and fix_failures are the counts a
check adds to and whose report is the lines it prints.  tests/
test_vm_doctor.py has the rest of doctor: the prompt, the exit code and
the checks with helpers of their own.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import (
    bridge_addresses,
    build_volumes,
    host_cpufreq,
    host_ksm,
    host_map_count,
    host_nics,
    host_setup,
    host_subids,
    image_export,
    rootless,
    shmrdma_req,
    storage,
    target_config,
    vhost_net,
    vm_claim,
    vm_commands,
    whpx_report,
)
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
    swap.setattr(vm_commands, "is_macos", lambda: False)
    swap.setattr(image_export, "x86_grub_packaged", lambda: True)
    swap.setattr(host_nics, "doctor_lines", lambda: ([], []))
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
    swap.setattr(vm_commands, "sudo_run", lambda *a, **k: no)


REFUSED = "  FAILED to remove: sudo: a password is required"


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
    swap.setattr(vm_commands, "_group_id", lambda name: gid)
    swap.setattr(rootless, "readiness", rootless.Readiness)
    host.sockets.chmod(0o711)
    _, _, said = host.doctor(fix=True)
    assert said[:2] == [
        f"tight perms: {host.sockets} is 0o711 (want 0o3775)",
        "  fixed: chmod 3775",
    ]


def test_modes_that_cannot_be_changed(host: Host) -> None:
    """Said, but not counted as fixes that failed."""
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
            0,
            [
                f"tight perms: {host.sockets} is 0o711 (want 0o755)",
                "  could not chmod: read-only",
                "tight perms: a.info is 0o600 (want 0o644)",
                "  could not chmod: read-only",
            ],
        )


def test_tight_info_file(host: Host) -> None:
    host.vm("a")
    host.vm("b")
    info = host.sockets / "b.info"
    info.chmod(0o600)
    tight = "tight perms: b.info is 0o600 (want 0o644)"
    assert host.doctor() == (1, 0, [tight])
    assert host.doctor(fix=True) == (1, 0, [tight, "  fixed: chmod 0644"])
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
        assert host.doctor(fix=True) == (1, 1, [ready, tight, "  FAILED: no"])
    assert host.doctor(fix=True) == (
        1,
        0,
        [ready, tight, "  fixed: chmod go+r"],
    )
    assert _mode(img) == 0o644
    assert host.doctor() == (0, 0, [ready])


def test_no_vm_dir_reads_as_a_classic_host(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    swap.setattr(vm_commands, "_group_id", lambda name: 4242)
    swap.setattr(vm_commands, "VM_DIR", host.root / "gone")
    assert host.doctor() == CLEAN


def test_a_mac_is_not_asked_about_the_bridge_helper(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    swap.setattr(vm_commands, "is_macos", lambda: True)
    issues, _, said = host.doctor()
    assert issues == 0
    assert not any("unprivileged" in line for line in said)


# ── VM records ───────────────────────────────────────────


def test_vm_records_are_checked_in_the_order_of_their_names(
    host: Host,
) -> None:
    host.vm("a", pid=99998)
    (host.sockets / "b.info").write_text("NAME=b\nIP=10.0.0.2\nPID=x\n")
    host.vm("c", pid=99999)
    issues, failures, said = host.doctor(fix=True)
    assert (issues, failures) == (3, 0)
    assert [line.split(" (")[0] for line in said] == [
        "stale PID: a",
        "  fixed: reset PID to 0",
        "unreadable VM state: b",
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
    with patch.object(whpx_report, "doctor", return_value=2) as doctor:
        issues, failures, _ = host.doctor(fix=True)
    assert (issues, failures) == (3, 0)
    assert [vm.name for vm in doctor.call_args.args[0]] == ["a"]


# ── orphan files ─────────────────────────────────────────

MB = b"\0" * (1 << 20)


def test_orphan_overlay_and_its_disks(host: Host) -> None:
    host.vm("kept")
    for name in ("kept.qcow2", "kept-disk1.img"):
        (host.overlays / name).write_bytes(b"")
    (host.overlays / "gone.qcow2").write_bytes(MB)
    (host.overlays / "gone-disk1.img").write_bytes(b"")
    orphan = "orphan overlay: gone (1M)"
    # The overlay accounts for its disk while it is there.
    assert host.doctor() == (1, 0, [orphan])
    assert host.doctor(fix=True) == (1, 0, [orphan, "  fixed: removed"])
    assert sorted(f.name for f in host.overlays.iterdir()) == [
        "kept-disk1.img",
        "kept.qcow2",
    ]


def test_orphan_disk(host: Host) -> None:
    host.vm("no-overlay-yet")
    (host.overlays / "no-overlay-yet-disk1.img").write_bytes(b"")
    disk = host.overlays / "gone-nvme0.img"
    disk.write_bytes(MB)
    orphan = "orphan disk: gone-nvme0.img (1M)"
    assert host.doctor() == (1, 0, [orphan])
    assert host.doctor(fix=True) == (1, 0, [orphan, "  fixed: removed"])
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
    assert host.doctor() == (1, 0, [said])
    assert host.doctor(fix=True) == (1, 0, [said, "  fixed: removed"])
    assert not f.exists()
    assert host.doctor() == CLEAN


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
    assert host.doctor(fix=True) == (1, 1, [said, REFUSED])
    assert f.exists()


def test_an_orphan_that_belongs_to_root_goes_through_sudo(host: Host) -> None:
    f = host.sockets / "gone.pid"
    f.write_text("")
    ok = MagicMock(returncode=0)
    with (
        patch.object(Path, "unlink", side_effect=PermissionError),
        patch.object(vm_commands, "sudo_run", return_value=ok) as sudo,
    ):
        assert host.doctor(fix=True)[:2] == (1, 0)
    sudo.assert_called_once_with(["rm", "-f", str(f)], check=False, quiet=True)


def test_an_orphan_on_a_broken_disk_does_not_ask_sudo(host: Host) -> None:
    (host.sockets / "gone.pid").write_text("")
    with (
        patch.object(Path, "unlink", side_effect=OSError("I/O error")),
        patch.object(vm_commands, "sudo_run") as sudo,
    ):
        assert host.doctor(fix=True) == (
            1,
            1,
            ["orphan pid: gone.pid", "  FAILED to remove: I/O error"],
        )
    sudo.assert_not_called()


def test_stale_vm_kernel_is_never_fixed(host: Host) -> None:
    host.vm("a", kernel=str(host.root / "vmlinuz-gone"))
    host.vm("b")
    stale = (
        f"stale VM kernel: a: kernel file gone: {host.root / 'vmlinuz-gone'}"
    )
    assert host.doctor() == (1, 0, [stale])
    issues, failures, said = host.doctor(fix=True)
    assert (issues, failures) == (1, 1)
    assert said[0] == stale
    assert said[1].startswith("  NOT fixed: recreate a, or `ltvm vm set a ")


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
    orphan = "orphan cluster: co1 (all nodes destroyed)"
    assert host.doctor() == (1, 0, [orphan])
    assert host.doctor(fix=True) == (1, 0, [orphan, "  fixed: removed"])
    assert not path.exists()
    assert host.doctor() == CLEAN


@pytest.mark.usefixtures("stuck")
def test_orphan_cluster_that_cannot_be_removed(host: Host) -> None:
    path = _cluster(host, "co1", "co1-mds")
    orphan = "orphan cluster: co1 (all nodes destroyed)"
    why = "cannot remove the record of cluster co1"
    refused = f"  FAILED: {why}: sudo: a password is required"
    assert host.doctor(fix=True) == (1, 1, [orphan, refused])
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
    said = ["degraded cluster: co1 (missing nodes: co1-oss, co1-c1)"]
    assert host.doctor() == (1, 0, said)
    assert host.doctor(fix=True) == (1, 0, said)
    assert path.exists()


def test_corrupt_cluster_does_not_stop_the_others(host: Host) -> None:
    host.vm("co3-mds")
    _cluster(host, "co3", "co3-mds")
    (host.sockets / "co1.cluster").write_text("{")
    _cluster(host, "co2", "co2-mds")
    issues, failures, said = host.doctor(fix=True)
    assert (issues, failures) == (2, 0)
    assert said[0].startswith("corrupt cluster state: co1: ")
    assert "orphan cluster: co2 (all nodes destroyed)" in said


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
            [stale, "  fixed: removed from /etc/hosts"],
        )
    assert host.doctor() == CLEAN


def test_stale_hosts_entry_that_needs_root(host: Host) -> None:
    host.hosts.write_text(_entries("gone"))
    with patch.object(vm_commands, "unregister_ssh_name"):
        assert host.doctor(fix=True) == (
            1,
            1,
            ["stale hosts entry: gone", "  FAILED: removing it needs root"],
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
            [stale, "  FAILED to remove: not yours"],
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
        assert host.doctor(fix=True) == (
            1,
            0,
            [stale, "  fixed: removed ssh config"],
        )
    unregister.assert_called_once_with("gone")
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
        (1, "not permitted\n", "  FAILED to remove: not permitted"),
        (1, None, "  FAILED to remove: unknown error"),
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


def test_the_checks_after_the_taps_run_without_ip(host: Host) -> None:
    """Regression: doctor died there on a host without iproute2."""
    host.run.side_effect = FileNotFoundError("ip")
    host.ssh_config.write_text(_entries("gone"))
    note = "note: no `ip` command (iproute2) here; TAPs not checked"
    assert host.doctor() == (1, 0, [note, "stale ssh config: gone"])


def test_a_mac_has_no_taps_to_list(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    swap.setattr(vm_commands, "is_macos", lambda: True)
    host.run.side_effect = FileNotFoundError("ip")
    assert host.doctor()[0] == 0


# ── export tools ─────────────────────────────────────────


def test_missing_export_tools(host: Host) -> None:
    missing = ["missing host tool: parted", "missing host tool: mkfs.vfat"]
    with patch.object(vm_commands, "_check_export_tools", lambda: missing):
        assert host.doctor(fix=True) == (2, 0, missing)


def test_a_host_without_grubs_x86_modules_is_told_so(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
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
            [line, "  could not create: no sudo"],
        )
    assert host.doctor(fix=True) == (
        1,
        0,
        [line, f"  fixed: created {vm_claim.CLAIMS_DIR}"],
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
    assert said[1:] == ["  could not set up: read-only"]


def test_stale_claim(host: Host, swap: pytest.MonkeyPatch) -> None:
    claims = {
        n: vm_claim.Claim(vm=n, owner=f"session-{n}", user="u", expires=when)
        for n, when in (("old", 1.0), ("new", None))
    }
    swap.setattr(vm_claim, "all_claims", lambda: claims)
    _, _, said = host.doctor()
    assert said == [f"stale claim: old ({claims['old'].describe()})"]
    with patch.object(vm_claim, "forget") as forget:
        assert host.doctor(fix=True) == (0, 0, [*said, "  fixed: cleared"])
    forget.assert_called_once_with("old")


# ── agent skills, tab completion ─────────────────────────


def test_skills_that_cannot_be_linked(tmp_path: Path) -> None:
    from ltvm_pkg import skills

    status = {"blocked": {}, "missing": {"/h/.claude": ["ltvm"]}}
    with (
        patch.object(skills, "link_status", return_value=status),
        patch.object(skills, "install_skills") as install,
    ):
        want = ["skills not linked: ltvm -> /h/.claude"]
        assert vm_commands._check_skill_links(True, tmp_path) == (
            want,
            ["  FAILED to link: ltvm -> /h/.claude"],
            1,
        )
        install.side_effect = OSError("read-only")
        assert vm_commands._check_skill_links(True, tmp_path) == (
            want,
            ["  FAILED to link: read-only"],
            1,
        )


def test_completion_without_argcomplete_or_unreadable() -> None:
    from ltvm_pkg import shell_completion

    unreadable = MagicMock(shell="fish", status="failed", detail="denied")
    with (
        patch.object(
            shell_completion, "argcomplete_missing", return_value="pip it"
        ),
        patch.object(shell_completion, "status") as status,
    ):
        assert vm_commands._check_completion(True) == (
            ["tab completion needs argcomplete: pip it"],
            [],
            0,
        )
        status.assert_not_called()
    with (
        patch.object(
            shell_completion, "argcomplete_missing", return_value=None
        ),
        patch.object(shell_completion, "status", return_value=[unreadable]),
    ):
        assert vm_commands._check_completion(False) == (
            ["tab completion (fish) unreadable: denied"],
            [],
            0,
        )


# ── checks that hand back their lines ────────────────────


@pytest.mark.parametrize(
    ("where", "what"),
    [
        (vm_commands, "_check_skill_links"),
        (vm_commands, "_check_completion"),
        (host_cpufreq, "doctor_report"),
        (host_ksm, "doctor_report"),
        (host_map_count, "doctor_report"),
    ],
)
@pytest.mark.parametrize("fix", [False, True])
def test_issues_are_counted_and_notes_are_not(
    host: Host, where: Any, what: str, fix: bool
) -> None:
    found = (["one", "two"], ["  a note"], int(fix))
    with patch.object(where, what, return_value=found) as check:
        assert host.doctor(fix) == (2, int(fix), ["one", "two", "  a note"])
    check.assert_called_once_with(fix)


@pytest.mark.parametrize(
    ("where", "what", "notes_first"),
    [
        (host_setup, "podman_machine_report", False),
        (build_volumes, "doctor_report", False),
        (storage, "doctor_report", True),
        (host_nics, "doctor_lines", False),
    ],
)
def test_the_same_of_checks_that_fix_nothing(
    host: Host, where: Any, what: str, notes_first: bool
) -> None:
    issues, notes = ["one", "two"], ["a note"]
    want = [*notes, *issues] if notes_first else [*issues, *notes]
    with patch.object(where, what, return_value=(issues, notes)):
        assert host.doctor(fix=True) == (2, 0, want)


def test_user_without_subordinate_ids(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    swap.setattr("sys.platform", "linux")
    swap.setattr("getpass.getuser", lambda: "alice")
    swap.setattr(os, "getuid", lambda: 1000)
    with patch.object(
        host_subids, "doctor_report", return_value=["no range"]
    ) as report:
        assert host.doctor(fix=True) == (1, 0, ["no range"])
        report.assert_called_once_with("alice", 1000)
        # Rootful podman needs no range.
        swap.setattr(os, "getuid", lambda: 0)
        assert host.doctor() == CLEAN


def test_disk_usage_that_cannot_be_read(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    with patch("shutil.disk_usage", side_effect=OSError("stale handle")):
        assert host.doctor()[0] == 0
        assert vm_commands._check_artifacts_disk_usage() == ([], None)
        assert vm_commands._check_vm_disk_usage() == ([], [])
    swap.setattr(target_config, "ARTIFACTS_DIR", host.root / "no" / "such")
    assert vm_commands._check_artifacts_disk_usage() == ([], None)


def test_disk_usage_of_the_vms(host: Host) -> None:
    usage = (["one is full"], ["another is not"])
    with patch.object(vm_commands, "_check_vm_disk_usage", lambda: usage):
        assert host.doctor(fix=True) == (1, 0, [*usage[0], *usage[1]])


# ── --shmrdma, vhost-net ─────────────────────────────────


def test_shmrdma_is_checked_only_when_asked(host: Host) -> None:
    with (
        patch.object(shmrdma_req, "resolve_target") as resolve,
        patch.object(shmrdma_req, "doctor", return_value=(3, 2)) as doctor,
    ):
        assert host.doctor() == CLEAN
        assert host.doctor(shmrdma=None) == CLEAN
        doctor.assert_not_called()
        assert host.doctor(
            fix=True,
            shmrdma="rocky9",
            kernel="5.14",
            lustre_tree="/tree",
            arch="aarch64",
        ) == (3, 2, [])
        resolve.assert_called_once_with("rocky9", "5.14", "/tree", "aarch64")
        doctor.assert_called_once_with(resolve.return_value, True)


@pytest.mark.parametrize("as_user", [False, True])
def test_vhost_net(host: Host, swap: pytest.MonkeyPatch, as_user: bool) -> None:
    problems = [] if as_user else ["no bridge helper"]
    swap.setattr(
        rootless, "readiness", lambda: rootless.Readiness(problems=problems)
    )
    rep = vhost_net.Report(issues=1, failures=1, lines=["bad", "  not fixed"])
    with patch.object(vhost_net, "doctor", return_value=rep) as doctor:
        issues, failures, said = host.doctor(fix=True)
    assert (issues, failures) == (1, 1)
    assert said[-2:] == ["bad", "  not fixed"]
    doctor.assert_called_once_with(True, qemu_as_user=as_user)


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

    says(vm_commands, "_group_id", gid)
    says(whpx_report, "doctor", 1)
    says(vm_commands.shmrdma, "orphaned_vms", ["co1-a"])
    says(bridge_addresses, "running_nics", {})
    says(rootless, "hosts_entries", ["gone"])
    says(vm_commands, "_check_export_tools", ["export tools"])
    says(vm_claim, "claims_dir_self_heals", False)
    says(vm_commands, "ssh_client_config_error", "bad")
    says(vm_commands, "_check_skill_links", (["skills"], [], 0))
    says(vm_commands, "_check_completion", (["completion"], [], 0))
    says(host_subids, "doctor_report", ["subids"])
    says(host_cpufreq, "doctor_report", (["cpufreq"], [], 0))
    says(host_ksm, "doctor_report", (["ksm"], [], 0))
    says(host_map_count, "doctor_report", (["map count"], [], 0))
    says(vm_commands, "_check_artifacts_disk_usage", (["disk"], None))
    says(vm_commands, "_check_vm_disk_usage", (["VM disk"], []))
    says(host_setup, "podman_machine_report", (["podman machine"], []))
    says(build_volumes, "doctor_report", (["volumes"], []))
    says(storage, "doctor_report", (["storage"], []))
    says(shmrdma_req, "resolve_target", None)
    says(shmrdma_req, "doctor", (1, 0))
    says(vhost_net, "doctor", vhost_net.Report(1, 0, ["vhost-net"]))
    says(host_nics, "doctor_lines", (["nics"], []))
    swap.setattr("sys.platform", "linux")
    swap.setattr(os, "getuid", lambda: 1000)
    return host


def test_checks_run_in_their_order(broken: Host) -> None:
    """A repair changes what a later check sees, so the order matters."""
    issues, failures, said = broken.doctor(shmrdma="rocky9")
    assert [line.split(":")[0].split(" (")[0] for line in said] == [
        "tight perms",
        "tight perms",
        "unprivileged VMs unavailable",
        "stale PID",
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
        "orphan TAP",
        "export tools",
        "VM claims unavailable",
        "ssh client config broken",
        "skills",
        "completion",
        "subids",
        "cpufreq",
        "ksm",
        "map count",
        "disk",
        "VM disk",
        "podman machine",
        "volumes",
        "storage",
        "stale ssh config",
        "vhost-net",
        "nics",
    ]
    # whpx and --shmrdma print nothing here.
    assert (issues, failures) == (len(said) + 2, 0)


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
    assert "orphan disk: gone-disk1.img (0M)" not in said
    assert (broken.sockets / ".co1-a.info.lock").exists()
    assert sorted(f.name for f in broken.overlays.iterdir()) == []
    assert _mode(broken.sockets) == rootless.SHARED_DIR_MODE


@pytest.mark.usefixtures("stuck")
def test_a_failed_fix_does_not_stop_the_checks_after_it(host: Host) -> None:
    (host.overlays / "gone.qcow2").write_bytes(b"")
    (host.sockets / "gone.pid").write_text("")
    assert host.doctor(fix=True) == (
        2,
        2,
        ["orphan overlay: gone (0M)", REFUSED, "orphan pid: gone.pid", REFUSED],
    )


def test_fix_from_the_prompt_can_be_declined_with_eof(
    host: Host, swap: pytest.MonkeyPatch
) -> None:
    f = host.sockets / "gone.pid"
    f.write_text("")
    swap.setattr("ltvm_pkg.update_check._is_interactive", lambda: True)
    with patch("builtins.input", side_effect=EOFError):
        rc = vm_commands.cmd_doctor(argparse.Namespace(fix=False, json=False))
    assert rc == 1
    assert f.exists()
