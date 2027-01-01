"""kernel_setting: what the governor, KSM and the mapping limit share."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import ltvm_pkg
from ltvm_pkg import host_checks, kernel_setting, priv
from ltvm_pkg.findings import ADVICE


@pytest.fixture
def ordinary(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """A user who is not root, and what sudo would be asked to run."""
    monkeypatch.setattr(kernel_setting.os, "geteuid", lambda: 1000)
    ran = MagicMock(return_value=MagicMock(returncode=0))
    monkeypatch.setattr(subprocess, "run", ran)
    return ran


def test_root_writes_the_file_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kernel_setting.os, "geteuid", lambda: 0)
    kernel_setting.write("1", [tmp_path / "run"])
    assert (tmp_path / "run").read_text() == "1\n"


def test_an_ordinary_user_writes_through_sudo(ordinary: MagicMock) -> None:
    """In one command: a host has a governor for each CPU."""
    kernel_setting.write("1", [Path("/a"), Path("/b")])
    kernel_setting.write("1", [])
    (ran,) = ordinary.mock_calls
    assert ran.args[0] == ["sudo", "tee", "/a", "/b"]
    assert ran.kwargs["input"] == "1\n"


def test_a_user_sudo_refused_once_is_not_asked_again(
    ordinary: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: these three prompted again after sudo had refused."""
    monkeypatch.setattr(priv, "_sudo_refused", True)
    kernel_setting.write("1", [Path("/a")])
    assert ordinary.call_args.args[0][:3] == ["sudo", "-n", "tee"]


def test_why_sudo_could_not_write_is_said(ordinary: MagicMock) -> None:
    ordinary.return_value = MagicMock(
        returncode=1, stderr="tee: /a: Read-only file system\n"
    )
    with pytest.raises(RuntimeError, match="/a: .*Read-only file system"):
        kernel_setting.write("1", [Path("/a")])


@pytest.mark.parametrize("setting", host_checks.KERNEL_SETTINGS.values())
def test_a_host_without_the_value_has_advice_and_no_issue(
    setting: kernel_setting.Setting,
) -> None:
    """A host from before ltvm set it runs VMs, and scripts stop on an
    issue."""
    data = {"problems": ["low"], "left_alone": None, "notes": []}
    (found,) = kernel_setting.say(setting, {**data, "can_fix": True})
    assert found.level == ADVICE and found.repair == setting.apply
    (found,) = kernel_setting.say(setting, {**data, "can_fix": False})
    assert found.level == ADVICE and not found.repair and not found.how


def test_install_says_a_failure_and_goes_on() -> None:
    setting = MagicMock(NAME="KSM", OPT_OUT="ksm")
    setting.left_alone.return_value = None
    setting.look.return_value = [], []
    setting.apply.side_effect = OSError("read-only")
    with patch.object(kernel_setting, "log") as log:
        kernel_setting.install(setting)
    (args,) = (c.args for c in log.warning.mock_calls)
    assert args[0] % args[1:] == "KSM: read-only"


def test_only_this_module_writes_kernel_files_as_root() -> None:
    """Three modules each had a `sudo tee` of their own, and a fix to one
    of them missed the other two.  image_export's writes an ext4 image's
    grub files, not the kernel's."""
    package = Path(ltvm_pkg.__file__).parent
    users = {
        str(f.relative_to(package))
        for f in package.rglob("*.py")
        if '"tee"' in f.read_text()
    }
    assert users == {"kernel_setting.py", "image_export.py"}
