"""host_cpufreq: report and set a load-following cpufreq governor."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import host_cpufreq, host_setup


def _cpus(root: Path, govs: list[str], driver: str = "acpi-cpufreq") -> None:
    for i, gov in enumerate(govs):
        d = root / f"cpu{i}" / "cpufreq"
        d.mkdir(parents=True)
        (d / "scaling_governor").write_text(f"{gov}\n")
        (d / "scaling_driver").write_text(f"{driver}\n")
    # Not CPUs: must not be globbed.
    (root / "cpufreq").mkdir(exist_ok=True)
    (root / "cpuidle").mkdir(exist_ok=True)


@pytest.fixture
def sysfs(tmp_path: Path) -> Path:
    root = tmp_path / "cpu"
    root.mkdir()
    with (
        patch.object(host_cpufreq, "SYSFS_CPU", root),
        patch.object(host_cpufreq, "TMPFILES", tmp_path / "ltvm-cpufreq.conf"),
    ):
        yield root


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    conf = tmp_path / "ltvm.conf"
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
    return conf


def test_no_cpufreq_is_no_issue(sysfs: Path) -> None:
    """WSL2, VMs, macOS: no cpufreq directory at all."""
    assert host_cpufreq.doctor_report(fix=False) == ([], [], 0)


def test_performance_is_no_issue(sysfs: Path) -> None:
    _cpus(sysfs, ["performance", "performance"])
    assert host_cpufreq.doctor_report(fix=False) == ([], [], 0)


@pytest.mark.parametrize(
    "gov", ["schedutil", "ondemand", "conservative", "powersave"]
)
def test_load_following_governor_is_an_issue(sysfs: Path, gov: str) -> None:
    _cpus(sysfs, [gov, gov, "performance"])
    issues, notes, failures = host_cpufreq.doctor_report(fix=False)
    assert len(issues) == 1 and not notes and failures == 0
    assert f"{gov} on 2 CPU(s) (acpi-cpufreq)" in issues[0]
    assert "--fix" in issues[0]


@pytest.mark.parametrize("driver", ["intel_pstate", "amd-pstate-epp"])
def test_hardware_drivers_are_left_alone(sysfs: Path, driver: str) -> None:
    """Their powersave is the normal mode, and they were not measured."""
    _cpus(sysfs, ["powersave", "powersave"], driver=driver)
    assert host_cpufreq.doctor_report(fix=False) == ([], [], 0)


def test_site_config_leave_makes_it_a_note(sysfs: Path, site: Path) -> None:
    _cpus(sysfs, ["schedutil"])
    site.write_text("[host]\ncpufreq = leave\n")
    with patch.object(host_cpufreq, "_set") as setter:
        issues, notes, failures = host_cpufreq.doctor_report(fix=True)
    assert issues == [] and failures == 0
    assert notes[0].startswith("note: ") and "leave" in notes[0]
    setter.assert_not_called()


def test_fix_sets_governor_and_persists(sysfs: Path) -> None:
    _cpus(sysfs, ["schedutil", "performance", "schedutil"])
    with patch.object(host_cpufreq, "_set", return_value=True) as setter:
        issues, notes, failures = host_cpufreq.doctor_report(fix=True)
    assert len(issues) == 1 and failures == 0
    assert "fixed" in notes[0]
    files = setter.call_args.args[0]
    assert sorted(f.parent.parent.name for f in files) == ["cpu0", "cpu2"]
    text = host_cpufreq.TMPFILES.read_text()
    assert (
        "w /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor"
        " - - - - performance\n"
    ) in text


def test_failed_write_is_a_failure(sysfs: Path) -> None:
    _cpus(sysfs, ["schedutil"])
    with patch.object(host_cpufreq, "_set", return_value=False):
        issues, notes, failures = host_cpufreq.doctor_report(fix=True)
    assert failures == 1 and "NOT fixed" in notes[0]
    assert not host_cpufreq.TMPFILES.exists()


def test_set_as_root_writes_the_files(
    sysfs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cpus(sysfs, ["schedutil"])
    monkeypatch.setattr(host_cpufreq.os, "geteuid", lambda: 0)
    files = list(host_cpufreq.slow_cpus())
    assert host_cpufreq._set(files)
    assert files[0].read_text() == "performance\n"
    assert host_cpufreq.slow_cpus() == {}


def test_a_failed_sudo_write_is_reported(sysfs: Path) -> None:
    """priv raises RuntimeError when the command it runs under sudo fails."""
    err = RuntimeError("Command failed (rc=1): sudo install")
    with patch.object(host_cpufreq, "atomic_write", side_effect=err):
        ok, why = host_cpufreq.apply()
    assert not ok
    assert str(host_cpufreq.TMPFILES) in why and "sudo install" in why


BROKEN = [b"[host]\ncpufreq = leave\n# caf\xe9\n", b"cpufreq = leave\n"]


@pytest.mark.parametrize("conf", BROKEN)
def test_fix_changes_nothing_when_the_site_config_does_not_parse(
    sysfs: Path, site: Path, conf: bytes
) -> None:
    """It may hold the ``cpufreq = leave`` that cannot be read."""
    _cpus(sysfs, ["schedutil"])
    site.write_bytes(conf)
    with patch.object(host_cpufreq, "_set") as setter:
        issues, notes, failures = host_cpufreq.doctor_report(fix=True)
    setter.assert_not_called()
    assert issues == [] and failures == 0
    assert "left as is" in notes[0] and f"{site} does not parse" in notes[0]


def _install(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`ltvm install` on Linux with every step but the governor's stubbed."""
    for name in (
        "HostInfo",
        "check_prerequisites",
        "check_kvm",
        "choose_subnet",
        "install_scripts",
        "_install_completion",
    ):
        monkeypatch.setattr(host_setup, name, MagicMock())
    monkeypatch.setattr(host_setup, "is_macos", lambda: False)
    monkeypatch.setattr(host_setup, "REPO_ROOT", tmp_path / "no-repo")
    monkeypatch.setattr(host_setup.os, "geteuid", lambda: 0)
    host_setup.run_setup(steps=["install"])


def test_reinstall_without_a_reboot_sets_the_governor_at_boot(
    sysfs: Path, site: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uninstall removes the boot file and leaves the governor as it is."""
    _cpus(sysfs, ["schedutil", "schedutil"])
    _install(monkeypatch, tmp_path)
    assert host_cpufreq.slow_cpus() == {}
    host_cpufreq.TMPFILES.unlink()
    _install(monkeypatch, tmp_path)
    assert host_cpufreq.TMPFILES.read_text() == host_cpufreq.TMPFILES_TEXT


@pytest.mark.parametrize(
    ("gov", "driver", "conf"),
    [
        ("performance", "acpi-cpufreq", "[host]\ncpufreq = leave\n"),
        ("schedutil", "acpi-cpufreq", "[host]\ncpufreq = leave\n"),
        ("performance", "intel_pstate", ""),
        ("userspace", "acpi-cpufreq", ""),
    ],
)
def test_install_leaves_other_governors_alone(
    sysfs: Path,
    site: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gov: str,
    driver: str,
    conf: str,
) -> None:
    _cpus(sysfs, [gov], driver=driver)
    site.write_text(conf)
    _install(monkeypatch, tmp_path)
    assert not host_cpufreq.TMPFILES.exists()
    now = (sysfs / "cpu0/cpufreq/scaling_governor").read_text()
    assert now == f"{gov}\n"


@pytest.mark.parametrize("gov", ["schedutil", "performance"])
@pytest.mark.parametrize("conf", BROKEN)
def test_install_changes_nothing_when_the_site_config_does_not_parse(
    sysfs: Path,
    site: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gov: str,
    conf: bytes,
) -> None:
    _cpus(sysfs, [gov])
    site.write_bytes(conf)
    log = MagicMock()
    monkeypatch.setattr(host_setup, "log", log)
    _install(monkeypatch, tmp_path)
    assert not host_cpufreq.TMPFILES.exists()
    assert (sysfs / "cpu0/cpufreq/scaling_governor").read_text() == f"{gov}\n"
    said = " ".join(c.args[0] % c.args[1:] for c in log.info.mock_calls)
    assert f"cpufreq governor: left as is ({site} does not" in said
