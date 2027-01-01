"""host_ksm: report and set up kernel same-page merging."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import host_cpufreq, host_ksm, kernel_setting, meminfo
from tests.settled import doctor_setting
from tests.test_host_cpufreq import _install

GIB_KB = 1024 * 1024


@pytest.fixture
def ksm(tmp_path: Path) -> Path:
    """A kernel without the advisor, KSM off, defaults as the kernel boots."""
    root = tmp_path / "ksm"
    root.mkdir()
    for name, value in {
        "run": "0",
        "pages_to_scan": "100",
        "sleep_millisecs": "20",
        "pages_sharing": "0",
        "use_zero_pages": "0",
    }.items():
        (root / name).write_text(f"{value}\n")
    etc = tmp_path / "etc-tmpfiles"
    lib = tmp_path / "lib-tmpfiles"
    etc.mkdir()
    lib.mkdir()
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "meminfo").write_text(f"MemTotal:       {100 * GIB_KB} kB\n")
    with (
        patch.object(host_ksm, "KSM_DIR", root),
        patch.object(host_ksm, "TMPFILES", etc / "ltvm-ksm.conf"),
        patch.object(host_ksm, "TMPFILES_DIRS", (etc, lib)),
        patch.object(host_ksm, "PROC", proc),
        patch.object(meminfo, "MEMINFO", proc / "meminfo"),
    ):
        yield root


@pytest.fixture
def advisor(ksm: Path) -> Path:
    """A kernel with the scan-time advisor (6.9+, Ubuntu's 6.8), not on."""
    (ksm / "advisor_mode").write_text("[none] scan-time\n")
    (ksm / "advisor_max_pages_to_scan").write_text("30000\n")
    (ksm / "advisor_target_scan_time").write_text("200\n")
    return ksm


@pytest.fixture
def root(monkeypatch: pytest.MonkeyPatch) -> None:
    """Write sysfs directly rather than through sudo tee."""
    monkeypatch.setattr(host_ksm.os, "geteuid", lambda: 0)


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    conf = tmp_path / "ltvm.conf"
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
    return conf


def _doctor(fix: bool) -> tuple[list[str], list[str], int]:
    return doctor_setting(host_ksm, fix)


def test_a_process_name_cut_within_a_character(ksm: Path, root: None) -> None:
    """The kernel keeps 15 bytes of a name.  install and verify read every
    name too, and a name that is not UTF-8 stopped both."""
    (ksm / "run").write_text("1\n")
    _guest(ksm, 1, 2)
    _guest(ksm, 2, 2)
    (host_ksm.PROC / "2" / "comm").write_bytes(b"fourteen-bytes\xc3\n")
    assert host_ksm.guest_pages() * os.sysconf("SC_PAGE_SIZE") == 2 << 30
    kernel_setting.look(host_ksm)
    kernel_setting.install(host_ksm)


def _guest(ksm: Path, pid: int, rss_gib: float) -> None:
    d = host_ksm.PROC / str(pid)
    d.mkdir()
    (d / "comm").write_text("qemu-system-x86\n")
    (d / "status").write_text(
        f"Name:\tqemu\nVmRSS:\t{int(rss_gib * GIB_KB)} kB\n"
    )


def _ours() -> dict[str, str]:
    return host_ksm._tmpfiles_settings(host_ksm.TMPFILES)


def _tmpfile(directory: Path, name: str, settings: dict[str, str]) -> Path:
    path = directory / name
    path.write_text(
        "# by hand\n"
        + "".join(
            f"w {host_ksm.KSM_DIR}/{k} - - - - {v}\n"
            for k, v in settings.items()
        )
    )
    return path


def _value(ksm: Path, name: str) -> str:
    return (ksm / name).read_text().strip()


def test_no_ksm_is_no_issue() -> None:
    """macOS, or a kernel built without KSM (the conftest default)."""
    assert host_ksm.running() is None
    assert _doctor(fix=False) == ([], [], 0)
    assert not host_ksm.wanted()
    assert host_ksm.shortfall_hint(1.0) == []


def test_off_is_an_issue(ksm: Path) -> None:
    issues, notes, failures = _doctor(fix=False)
    assert len(issues) == 1 and "KSM is off" in issues[0]
    (how,) = notes
    assert "`ltvm doctor --fix` turns it on" in how and failures == 0
    assert host_ksm.wanted()


def test_off_suggests_ksmtuned_when_missing(ksm: Path) -> None:
    with patch.object(host_ksm, "ksmtuned_installed", return_value=False):
        _, notes, _ = _doctor(fix=False)
    assert len(notes) == 2 and "ksmtuned" in notes[1]


def test_fix_with_advisor(advisor: Path, root: None) -> None:
    """The advisor and zero pages go in before run=1, now and at boot."""
    issues, notes, failures = _doctor(fix=True)
    assert len(issues) == 1 and failures == 0
    assert notes[0].startswith("  fixed: set advisor_mode=scan-time")
    assert _value(advisor, "advisor_mode") == "scan-time"
    assert _value(advisor, "use_zero_pages") == "1"
    assert _value(advisor, "run") == "1"
    # pages_to_scan cannot be written while the advisor runs.
    assert _value(advisor, "pages_to_scan") == "100"
    assert list(_ours().items()) == [
        ("advisor_mode", "scan-time"),
        ("use_zero_pages", "1"),
        ("run", "1"),
    ]
    assert not host_ksm.wanted()


def test_fix_without_advisor_sizes_pages_to_scan(ksm: Path, root: None) -> None:
    """100 GiB at 20 ms a pass in 200 s: 2622 pages a pass."""
    want = host_ksm.desired()
    assert list(want) == ["pages_to_scan", "use_zero_pages", "run"]
    pages = 100 * GIB_KB * 1024 // os.sysconf("SC_PAGE_SIZE")
    expect = host_ksm.pages_to_scan_for(pages, 20)
    if os.sysconf("SC_PAGE_SIZE") == 4096:
        assert expect == 2622
    assert want["pages_to_scan"] == str(expect)
    host_ksm.apply()
    assert _value(ksm, "pages_to_scan") == str(expect)
    assert _value(ksm, "use_zero_pages") == "1"
    assert _value(ksm, "run") == "1"
    assert _ours() == want
    assert host_ksm.look()[0] == []


def test_pages_to_scan_bounds() -> None:
    assert host_ksm.pages_to_scan_for(0, 20) == host_ksm.MIN_PAGES_TO_SCAN
    assert host_ksm.pages_to_scan_for(10**9, 200) == host_ksm.MAX_PAGES_TO_SCAN
    # Ubuntu's 200 ms passes need ten times the pages of the 20 ms default.
    assert host_ksm.pages_to_scan_for(26214400, 200) == 26215


def test_higher_pages_to_scan_is_kept(ksm: Path, root: None) -> None:
    (ksm / "pages_to_scan").write_text("20000\n")
    host_ksm.apply()
    assert _value(ksm, "pages_to_scan") == "20000"


def test_ubuntu_started_ksm_is_reported_slow(
    advisor: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sookie before the hand fix: on, 100 pages every 200 ms, 16 guests."""
    # The scan time depends on the page size; macOS arm64 has 16 KiB.
    monkeypatch.setattr(host_ksm, "_page_size", lambda: 4096)
    (advisor / "run").write_text("1\n")
    (advisor / "sleep_millisecs").write_text("200\n")
    for pid in range(100, 116):
        _guest(advisor, pid, 1.5)
    issues, notes, failures = _doctor(fix=False)
    assert failures == 0 and len(notes) == 1
    slow, zero, boot = issues
    assert slow.startswith(
        "KSM is too slow to keep up: at 100 pages every 200 ms"
    )
    assert "guests' resident 24.0 GiB" in slow and slow.endswith(" h")
    assert "use_zero_pages=0" in zero
    assert "not kept at boot" in boot and "advisor_mode=scan-time" in boot
    assert "ltvm doctor --fix" in notes[0]
    assert host_ksm.wanted()


def test_fix_of_ubuntu_started_ksm(advisor: Path, root: None) -> None:
    (advisor / "run").write_text("1\n")
    (advisor / "sleep_millisecs").write_text("200\n")
    issues, notes, failures = _doctor(fix=True)
    assert len(issues) == 3 and failures == 0
    assert notes[0].startswith("  fixed:")
    assert _value(advisor, "advisor_mode") == "scan-time"
    assert _value(advisor, "use_zero_pages") == "1"
    assert host_ksm.look()[0] == []


def test_slow_scan_judged_against_guests_or_host(
    ksm: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1000 pages every 20 ms: 100 GiB is too much, 8 GiB of guests is not."""
    monkeypatch.setattr(host_ksm, "_page_size", lambda: 4096)
    (ksm / "run").write_text("1\n")
    (ksm / "pages_to_scan").write_text("1000\n")
    (ksm / "use_zero_pages").write_text("1\n")
    slow = [p for p in host_ksm.look()[0] if "too slow" in p]
    assert len(slow) == 1 and "no guests running" in slow[0]
    _guest(ksm, 200, 8)
    assert not [p for p in host_ksm.look()[0] if "too slow" in p]


def test_a_scan_that_no_setting_makes_faster(
    advisor: Path, root: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: --fix wrote nothing, said "fixed", and the next doctor
    said the same.  One walk through the guests is enough, too."""
    for name, value in host_ksm.desired().items():
        (advisor / name).write_text(f"{value}\n")
    (advisor / "sleep_millisecs").write_text("200\n")
    _tmpfile(host_ksm.TMPFILES.parent, "ltvm-ksm.conf", host_ksm.desired())
    walks = MagicMock(return_value=10**9)
    monkeypatch.setattr(host_ksm, "guest_pages", walks)
    (slow,), said, failures = _doctor(fix=True)
    assert "too slow to keep up: at the scan-time advisor" in slow
    assert failures == 0 and not [line for line in said if "fix" in line]
    walks.assert_called_once_with()


def test_run_is_written_last_and_only_if_the_rest_was(
    ksm: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: run and use_zero_pages both get a 1, so one sudo wrote
    both, and KSM started with the settings that had failed."""
    monkeypatch.setattr(host_ksm.os, "geteuid", lambda: 1000)
    wrote: list[str] = []

    def sudo(cmd: list[str], **k: object) -> MagicMock:
        names = [Path(f).name for f in cmd[cmd.index("tee") + 1 :]]
        wrote.extend(names)
        bad = "use_zero_pages" in names
        return MagicMock(returncode=int(bad), stderr="Permission denied")

    monkeypatch.setattr(kernel_setting.subprocess, "run", sudo)
    with pytest.raises(RuntimeError, match="use_zero_pages"):
        host_ksm.apply()
    assert wrote == ["pages_to_scan", "use_zero_pages"]


def test_advisor_estimate(advisor: Path) -> None:
    (advisor / "advisor_mode").write_text("none [scan-time]\n")
    secs, how = host_ksm.scan_estimate(1000)
    assert secs == 200 and "scan-time advisor" in how
    # 30000 pages every 200 ms is 150000 a second.
    (advisor / "sleep_millisecs").write_text("200\n")
    secs, _ = host_ksm.scan_estimate(150000 * 1000)
    assert secs == 1000


def test_hand_written_config_is_not_churned(advisor: Path, root: None) -> None:
    """Sookie after the hand fix: ksm.conf sets run, ltvm-ksm.conf the rest
    (and run again)."""
    etc = host_ksm.TMPFILES.parent
    _tmpfile(etc, "ksm.conf", {"run": "1"})
    hand = _tmpfile(
        etc,
        "ltvm-ksm.conf",
        {"advisor_mode": "scan-time", "use_zero_pages": "1", "run": "1"},
    )
    text = hand.read_text()
    for name, value in host_ksm.desired().items():
        (advisor / name).write_text(f"{value}\n")
    issues, notes, failures = _doctor(fix=True)
    assert issues == [] and failures == 0
    assert notes[0].startswith("KSM: on, sharing 0 MiB")
    assert not host_ksm.wanted()
    host_ksm.apply()
    assert hand.read_text() == text


def test_other_file_covers_boot(advisor: Path, root: None) -> None:
    """A host's own ksm.conf already sets everything: no ltvm file, and
    only the live settings that differ are written."""
    _tmpfile(
        host_ksm.TMPFILES.parent,
        "ksm.conf",
        {"advisor_mode": "scan-time", "use_zero_pages": "1", "run": "1"},
    )
    assert host_ksm.boot_gaps(host_ksm.desired()) == {}
    host_ksm.apply()
    assert not host_ksm.TMPFILES.exists()
    assert _value(advisor, "run") == "1"


def test_partial_other_file(advisor: Path, root: None) -> None:
    """ltvm's file takes only what the other file does not set."""
    _tmpfile(host_ksm.TMPFILES.parent, "ksm.conf", {"run": "1"})
    host_ksm.apply()
    assert _ours() == {"advisor_mode": "scan-time", "use_zero_pages": "1"}


def test_conflicting_file_that_sorts_first(advisor: Path, root: None) -> None:
    other = _tmpfile(
        host_ksm.TMPFILES.parent, "00-ksm.conf", {"use_zero_pages": "0"}
    )
    done = host_ksm.apply()
    assert f"{other} sets use_zero_pages=0 at boot" in done
    assert "use_zero_pages" not in _ours()


def test_conflicting_file_that_sorts_after(advisor: Path, root: None) -> None:
    _tmpfile(host_ksm.TMPFILES.parent, "zz-ksm.conf", {"use_zero_pages": "0"})
    done = host_ksm.apply()
    assert "but" not in done
    assert _ours()["use_zero_pages"] == "1"


def test_etc_masks_lib(advisor: Path) -> None:
    etc, lib = host_ksm.TMPFILES_DIRS
    _tmpfile(lib, "ksm.conf", {"advisor_mode": "scan-time"})
    assert "advisor_mode" in host_ksm._other_boot_settings()
    _tmpfile(etc, "ksm.conf", {"run": "1"})
    assert list(host_ksm._other_boot_settings()) == ["run"]


def test_ksmtuned_gets_a_note_not_writes(advisor: Path, root: None) -> None:
    with patch.object(host_ksm, "ksmtuned_active", return_value=True):
        issues, notes, failures = _doctor(fix=True)
        assert issues == [] and failures == 0
        assert notes == [
            "note: KSM is run by ksmtuned, so ltvm leaves it; it would set "
            "advisor_mode=scan-time, use_zero_pages=1"
        ]
        assert not host_ksm.wanted()
        (advisor / "advisor_mode").write_text("scan-time\n")
        (advisor / "use_zero_pages").write_text("1\n")
        assert _doctor(fix=True) == ([], [], 0)
    assert _value(advisor, "run") == "0"
    assert not host_ksm.TMPFILES.exists()


def test_leave_turns_issues_into_notes(ksm: Path, site: Path) -> None:
    site.write_text("[host]\nksm = leave\n")
    issues, notes, failures = _doctor(fix=True)
    assert issues == [] and failures == 0
    assert len(notes) == 1 and "[host] ksm = leave" in notes[0]
    assert _value(ksm, "run") == "0"
    (ksm / "run").write_text("1\n")
    issues, notes, _ = _doctor(fix=True)
    assert issues == [] and len(notes) == 3
    assert all("left as is" in n for n in notes)
    assert _value(ksm, "use_zero_pages") == "0"
    assert not host_ksm.TMPFILES.exists()


def test_on_and_keeping_up(advisor: Path, root: None) -> None:
    host_ksm.apply()
    (advisor / "pages_sharing").write_text("262144\n")
    issues, notes, failures = _doctor(fix=False)
    assert issues == [] and failures == 0
    mb = 262144 * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024)
    assert notes == [
        f"KSM: on, sharing {mb} MiB of guest memory; a full scan of the "
        "host's (no guests running) 100.0 GiB takes about 3 min"
    ]


def test_failed_fix_is_counted(ksm: Path) -> None:
    with patch.object(host_ksm, "write", side_effect=RuntimeError):
        issues, notes, failures = _doctor(fix=True)
    assert len(issues) == 1 and failures == 1
    assert notes[0].startswith("  NOT fixed")
    assert not host_ksm.TMPFILES.exists()


def test_shortfall_hint(ksm: Path, site: Path) -> None:
    off = host_ksm.shortfall_hint(1.0)
    assert len(off) == 1 and "KSM is off" in off[0]
    assert "ltvm doctor --fix" in off[0] and str(site) in off[0]
    (ksm / "run").write_text("1\n")
    on = host_ksm.shortfall_hint(1.0)
    assert len(on) == 1 and "overcommit = 1.2-1.25" in on[0]
    # The admin has already chosen a ratio: nothing to suggest.
    assert host_ksm.shortfall_hint(1.25) == []


def test_a_failed_sudo_write_is_reported(advisor: Path, root: None) -> None:
    """priv raises RuntimeError when the command it runs under sudo fails."""
    err = RuntimeError("Command failed (rc=1): sudo install")
    with (
        patch("ltvm_pkg.priv.atomic_write", side_effect=err),
        pytest.raises(RuntimeError) as why,
    ):
        host_ksm.apply()
    assert str(host_ksm.TMPFILES) in str(why.value)
    assert "sudo install" in str(why.value)


BROKEN = [b"[host]\nksm = leave\n# caf\xe9\n", b"ksm = leave\n"]


@pytest.mark.parametrize("conf", BROKEN)
def test_fix_changes_nothing_when_the_site_config_does_not_parse(
    ksm: Path, site: Path, root: None, conf: bytes
) -> None:
    """It may hold the ``ksm = leave`` that cannot be read."""
    site.write_bytes(conf)
    issues, notes, failures = _doctor(fix=True)
    assert issues == [] and failures == 0
    assert "left as is" in notes[0] and f"{site} does not parse" in notes[0]
    assert _value(ksm, "run") == "0"
    assert not host_ksm.TMPFILES.exists()


@pytest.mark.parametrize("conf", BROKEN)
def test_install_changes_nothing_when_the_site_config_does_not_parse(
    ksm: Path,
    site: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    conf: bytes,
) -> None:
    site.write_bytes(conf)
    monkeypatch.setattr(host_cpufreq, "SYSFS_CPU", tmp_path / "no-cpus")
    log = MagicMock()
    monkeypatch.setattr(kernel_setting, "log", log)
    _install(monkeypatch, tmp_path)
    assert _value(ksm, "run") == "0"
    assert not host_ksm.TMPFILES.exists()
    said = " ".join(c.args[0] % c.args[1:] for c in log.info.mock_calls)
    assert f"KSM: left as is ({site} does not parse" in said
