"""host_map_count: report and raise a low vm.max_map_count."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import (
    guest_reclaim,
    host_map_count,
    host_setup,
    mem_snapshot_qmp,
    page_reporting,
    vm_fork,
    vm_launch,
)
from ltvm_pkg.vm_state import VMInfo
from tests.test_host_cpufreq import _install

WANT = host_map_count.WANT
LOW = 65530


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A host at the kernel's default, whose sysctl.d files say nothing."""
    monkeypatch.setattr(host_map_count.os, "geteuid", lambda: 0)
    for d in ("etc", "lib"):
        (tmp_path / d).mkdir()
    (tmp_path / "max_map_count").write_text(f"{LOW}\n")
    with (
        patch.object(host_map_count, "SYSCTL", tmp_path / "max_map_count"),
        patch.object(host_map_count, "CONF", tmp_path / "etc/00-ltvm.conf"),
        patch.object(
            host_map_count,
            "SYSCTL_DIRS",
            (tmp_path / "etc", tmp_path / "missing", tmp_path / "lib"),
        ),
        patch.object(host_map_count, "_warned", set()),
    ):
        yield tmp_path


def _is(value: int) -> None:
    host_map_count.SYSCTL.write_text(f"{value}\n")


@pytest.fixture
def read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """A container's /proc/sys."""
    monkeypatch.setattr(
        host_map_count.os,
        "statvfs",
        lambda path: SimpleNamespace(f_flag=os.ST_RDONLY),
    )


def test_macos_has_no_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No /proc: neither doctor nor install does anything."""
    assert host_map_count.current() is None
    assert host_map_count.doctor_report(fix=True) == ([], [], 0)
    _install(monkeypatch, tmp_path)
    assert not host_map_count.CONF.exists()


def test_the_default_is_an_issue(host: Path) -> None:
    issues, notes, failures = host_map_count.doctor_report(fix=False)
    assert len(issues) == 1 and not notes and failures == 0
    assert "vm.max_map_count is 65530" in issues[0]
    assert f"--fix sets {WANT}" in issues[0]
    assert host_map_count.current() == LOW


def test_fix_raises_it_now_and_at_boot(host: Path) -> None:
    issues, notes, failures = host_map_count.doctor_report(fix=True)
    assert len(issues) == 1 and failures == 0
    assert notes == [
        f"  fixed: vm.max_map_count={WANT}, and at boot ({host_map_count.CONF})"
    ]
    assert host_map_count.current() == WANT
    assert host_map_count._setting(host_map_count.CONF) == WANT
    assert host_map_count.doctor_report(fix=False) == ([], [], 0)


def test_a_higher_limit_is_left_alone(host: Path) -> None:
    """Even when no file explains it: what does may not be a file."""
    _is(2147483642)
    assert host_map_count.doctor_report(fix=True) == ([], [], 0)
    assert host_map_count.current() == 2147483642
    assert not host_map_count.CONF.exists()


def test_a_limit_not_kept_at_boot_is_an_issue(host: Path) -> None:
    """After an uninstall it stays raised until the next boot."""
    _is(WANT)
    issues, _, _ = host_map_count.doctor_report(fix=False)
    assert len(issues) == 1 and "not kept at boot" in issues[0]
    host_map_count.doctor_report(fix=True)
    assert host_map_count.CONF.read_text() == host_map_count.CONF_TEXT


@pytest.mark.parametrize("value", [WANT, 2 * WANT])
def test_a_distribution_that_sets_it_needs_no_file(
    host: Path, value: int
) -> None:
    where = host / "lib/10-map-count.conf"
    where.write_text(f"vm.max_map_count={value}\n")
    _, notes, failures = host_map_count.doctor_report(fix=True)
    assert failures == 0 and f"{value} at boot ({where})" in notes[0]
    assert host_map_count.current() == WANT
    assert not host_map_count.CONF.exists()
    assert host_map_count.doctor_report(fix=False) == ([], [], 0)


def test_another_file_that_sets_less_is_named(host: Path) -> None:
    """Ours sorts first, so it could not win."""
    where = host / "lib/elasticsearch.conf"
    where.write_text("vm.max_map_count=262144\n")
    _, notes, failures = host_map_count.doctor_report(fix=True)
    assert failures == 0 and f"{where} sets 262144" in notes[0]
    assert host_map_count.current() == WANT
    assert not host_map_count.CONF.exists()


def test_ours_sorts_before_the_numbered_files_in_use() -> None:
    """So a limit an admin sets later wins, whatever its value."""
    names = ["00-ltvm-map-count.conf", "00-sysctl.conf", "10-map-count.conf"]
    assert sorted(names) == names
    assert host_map_count.CONF.name == names[0]


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("vm.max_map_count = 262144\n", 262144),
        ("-vm/max_map_count=262144", 262144),
        ("vm.max_map_count=1\n# later\nvm.max_map_count=2\n", 2),
        ("#vm.max_map_count=1\n;vm.max_map_count=2\n", None),
        ("vm.max_map_count\nvm.max_map_count=\nvm.swappiness=1\n", None),
    ],
)
def test_reading_a_sysctl_file(host: Path, text: str, value: int) -> None:
    f = host / "etc/50-x.conf"
    f.write_text(text)
    assert host_map_count._setting(f) == value
    assert host_map_count._set_elsewhere() == (value and (value, f))


def test_the_last_file_by_name_wins_and_etc_masks_lib(host: Path) -> None:
    (host / "etc/50-a.conf").write_text("vm.max_map_count=1\n")
    (host / "lib/60-b.conf").write_text("vm.max_map_count=2\n")
    (host / "lib/70-c.conf").write_text("vm.max_map_count=3\n")
    (host / "etc/70-c.conf").symlink_to("/dev/null")
    host_map_count.CONF.write_text("vm.max_map_count=4\n")
    assert host_map_count._set_elsewhere() == (2, host / "lib/60-b.conf")


@pytest.mark.usefixtures("read_only")
def test_in_a_container_it_is_a_note(host: Path) -> None:
    issues, notes, failures = host_map_count.doctor_report(fix=True)
    assert issues == [] and failures == 0
    assert "note: " in notes[0] and "read-only" in notes[0]
    assert host_map_count.current() == LOW
    assert not host_map_count.CONF.exists()


def test_a_failed_write_is_a_failure(host: Path) -> None:
    with patch.object(host_map_count, "_set", return_value=False):
        issues, notes, failures = host_map_count.doctor_report(fix=True)
    assert len(issues) == 1 and failures == 1 and "NOT fixed" in notes[0]
    assert not host_map_count.CONF.exists()


def test_a_failed_sudo_write_is_reported(host: Path) -> None:
    """priv raises RuntimeError when the command it runs under sudo fails."""
    err = RuntimeError("Command failed (rc=1): sudo install")
    with patch.object(host_map_count, "atomic_write", side_effect=err):
        ok, why = host_map_count.apply()
    assert not ok
    assert str(host_map_count.CONF) in why and "sudo install" in why


def test_an_ordinary_user_writes_through_sudo(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host_map_count.os, "geteuid", lambda: 1000)
    ran = MagicMock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(host_map_count.subprocess, "run", ran)
    assert host_map_count._set()
    assert ran.call_args.args[0] == [
        "sudo",
        "tee",
        str(host_map_count.SYSCTL),
    ]
    assert ran.call_args.kwargs["input"] == f"{WANT}\n"


# ── ltvm install ─────────────────────────────────────────


def test_install_can_be_rerun(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(monkeypatch, tmp_path)
    assert host_map_count.current() == WANT
    before = host_map_count.CONF.stat().st_mtime_ns
    _install(monkeypatch, tmp_path)
    assert host_map_count.CONF.stat().st_mtime_ns == before
    host_map_count.CONF.unlink()
    _install(monkeypatch, tmp_path)
    assert host_map_count.CONF.read_text() == host_map_count.CONF_TEXT


@pytest.mark.usefixtures("read_only")
def test_install_goes_on_in_a_container(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = MagicMock()
    monkeypatch.setattr(host_setup, "log", log)
    _install(monkeypatch, tmp_path)
    assert host_map_count.current() == LOW
    said = " ".join(c.args[0] % c.args[1:] for c in log.info.mock_calls)
    assert "vm.max_map_count: left as is" in said


def test_install_goes_on_after_a_failed_write(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = MagicMock()
    monkeypatch.setattr(host_setup, "log", log)
    monkeypatch.setattr(host_map_count, "_set", lambda: False)
    _install(monkeypatch, tmp_path)
    said = " ".join(c.args[0] % c.args[1:] for c in log.warning.mock_calls)
    assert "vm.max_map_count: could not write" in said


# ── forks ────────────────────────────────────────────────


@pytest.fixture
def restore(monkeypatch: pytest.MonkeyPatch) -> object:
    """vm_fork._restore() on Linux, with everything that touches a QEMU
    stubbed."""
    for module in (guest_reclaim, page_reporting):
        monkeypatch.setattr(module, "is_macos", lambda: False)
    for where, name in (
        (vm_launch, "launch_together"),
        (mem_snapshot_qmp, "resume_all"),
        (vm_fork, "_parallel"),
    ):
        monkeypatch.setattr(where, name, MagicMock())

    def run(*vms: VMInfo) -> None:
        vm_fork._restore(list(vms), {}, {}, 0, {}, {})

    return run


def _fork(name: str, mem: int, **kw: object) -> VMInfo:
    return VMInfo(name=name, ip="", mem=mem, fork_ram="/t/guest.ram", **kw)


def test_a_fork_over_the_limit_is_warned_about_once(
    host: Path, restore: object, capsys: pytest.CaptureFixture[str]
) -> None:
    restore(_fork("a", 3072), _fork("b", 3072))
    restore(_fork("c", 3072))
    err = capsys.readouterr().err
    assert err.count("warning: ") == 1
    assert "3072 MiB" in err and "vm.max_map_count is 65530" in err
    assert "ltvm doctor --fix" in err


@pytest.mark.parametrize(
    "kw",
    [
        {"mem": 1024},
        {"mem": 3072, "guest_reclaim": False},
        {"mem": 3072, "page_reporting": False},
        {"mem": 3072, "shmrdma": True},
    ],
)
def test_a_fork_that_cannot_reach_it_is_not(
    host: Path, restore: object, capsys: pytest.CaptureFixture[str], kw: dict
) -> None:
    restore(_fork("a", **kw))
    assert capsys.readouterr().err == ""


def test_the_raised_limit_holds_a_31_gib_guest(
    host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _is(WANT)
    host_map_count.warn_fork(31 * 1024)
    assert capsys.readouterr().err == ""
    host_map_count.warn_fork(32 * 1024)
    assert "warning: " in capsys.readouterr().err


def test_forks_report_ranges_of_32_kib() -> None:
    """PER_MIB follows from the order guest reclaim asks for."""
    order = int(guest_reclaim.REPORTING_ORDER.rpartition("=")[2])
    assert (4 << order) * host_map_count.PER_MIB == 1024
