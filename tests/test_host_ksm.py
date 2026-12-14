"""host_ksm: report and turn on kernel same-page merging."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from ltvm_pkg import host_ksm


@pytest.fixture
def ksm(tmp_path: Path) -> Path:
    root = tmp_path / "ksm"
    root.mkdir()
    (root / "run").write_text("0\n")
    (root / "pages_to_scan").write_text("100\n")
    (root / "pages_sharing").write_text("0\n")
    with (
        patch.object(host_ksm, "KSM_DIR", root),
        patch.object(host_ksm, "TMPFILES", tmp_path / "ltvm-ksm.conf"),
    ):
        yield root


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    conf = tmp_path / "ltvm.conf"
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
    return conf


def test_no_ksm_is_no_issue() -> None:
    """macOS, or a kernel built without KSM (the conftest default)."""
    assert host_ksm.running() is None
    assert host_ksm.doctor_report(fix=False) == ([], [], 0)
    assert not host_ksm.wanted()
    assert host_ksm.shortfall_hint(1.0) == []


def test_off_is_an_issue(ksm: Path) -> None:
    issues, notes, failures = host_ksm.doctor_report(fix=False)
    assert len(issues) == 1 and "KSM is off" in issues[0]
    assert "--fix" in issues[0]
    assert notes == [] and failures == 0
    assert host_ksm.wanted()


def test_on_reports_what_it_shares(ksm: Path) -> None:
    (ksm / "run").write_text("1\n")
    (ksm / "pages_sharing").write_text("262144\n")
    issues, notes, failures = host_ksm.doctor_report(fix=False)
    assert issues == [] and failures == 0
    mb = 262144 * host_ksm.os.sysconf("SC_PAGE_SIZE") // (1024 * 1024)
    assert notes == [f"KSM: on, sharing {mb} MiB of guest memory"]
    assert not host_ksm.wanted()


def test_ksmtuned_is_an_issue_even_with_ksm_on(ksm: Path) -> None:
    """ksmtuned never sees ltvm's QEMU, so it switches KSM off soon."""
    (ksm / "run").write_text("1\n")
    with patch.object(host_ksm, "ksmtuned_active", return_value=True):
        issues, notes, failures = host_ksm.doctor_report(fix=False)
        assert host_ksm.wanted()
    assert len(issues) == 1 and "ksmtuned is running" in issues[0]
    assert "--fix stops it" in issues[0]
    assert notes == [] and failures == 0


def test_fix_stops_ksmtuned_then_turns_ksm_on(
    ksm: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host_ksm.os, "geteuid", lambda: 0)
    with (
        patch.object(host_ksm, "ksmtuned_active", return_value=True),
        patch.object(host_ksm, "_stop_ksmtuned", return_value=True) as stop,
    ):
        issues, notes, failures = host_ksm.doctor_report(fix=True)
    stop.assert_called_once()
    assert len(issues) == 1 and failures == 0
    assert notes[0].startswith("  fixed: ksmtuned stopped and disabled; KSM on")
    assert (ksm / "run").read_text() == "1\n"


def test_ksmtuned_that_will_not_stop_leaves_ksm_alone(ksm: Path) -> None:
    with (
        patch.object(host_ksm, "ksmtuned_active", return_value=True),
        patch.object(host_ksm, "_stop_ksmtuned", return_value=False),
    ):
        issues, notes, failures = host_ksm.doctor_report(fix=True)
    assert failures == 1 and notes[0].startswith("  NOT fixed")
    assert (ksm / "run").read_text() == "0\n"


def test_leave_keeps_ksmtuned(ksm: Path, site: Path) -> None:
    site.write_text("[host]\nksm = leave\n")
    with patch.object(host_ksm, "ksmtuned_active", return_value=True):
        issues, notes, failures = host_ksm.doctor_report(fix=True)
        assert not host_ksm.wanted()
    assert issues == [] and failures == 0
    assert "ksmtuned is running" in notes[0] and "ksm = leave" in notes[0]


def test_leave_turns_the_issue_into_a_note(ksm: Path, site: Path) -> None:
    site.write_text("[host]\nksm = leave\n")
    issues, notes, failures = host_ksm.doctor_report(fix=True)
    assert issues == [] and failures == 0
    assert len(notes) == 1 and "[host] ksm = leave" in notes[0]
    assert (ksm / "run").read_text() == "0\n"
    assert not host_ksm.wanted()


def test_fix_turns_it_on_now_and_at_boot(
    ksm: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host_ksm.os, "geteuid", lambda: 0)
    issues, notes, failures = host_ksm.doctor_report(fix=True)
    assert len(issues) == 1 and failures == 0
    assert notes[0].startswith("  fixed: KSM on")
    assert (ksm / "run").read_text() == "1\n"
    assert (ksm / "pages_to_scan").read_text() == f"{host_ksm.PAGES_TO_SCAN}\n"
    text = host_ksm.TMPFILES.read_text()
    assert "w /sys/kernel/mm/ksm/run - - - - 1\n" in text
    assert f"pages_to_scan - - - - {host_ksm.PAGES_TO_SCAN}\n" in text


def test_failed_fix_is_counted(ksm: Path) -> None:
    with patch.object(host_ksm, "_write", return_value=False):
        issues, notes, failures = host_ksm.doctor_report(fix=True)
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
