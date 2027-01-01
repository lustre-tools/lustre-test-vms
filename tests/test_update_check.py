"""Tests for the update-check gate logic.

We don't exercise the network or the actual `git pull` / `sudo
install` side-effects -- the interesting logic is the schedule gate,
config persistence, and ancestry comparison.
"""

from __future__ import annotations

import argparse
import contextlib
import itertools
import json
import os
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import host_setup_version as hsv
from ltvm_pkg import version_info


@pytest.fixture
def _config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point update_check at an isolated XDG config + state home."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    import importlib

    import ltvm_pkg.update_check as uc
    from ltvm_pkg import host_setup_version

    # This host's own launcher may well run another checkout.
    monkeypatch.setattr(host_setup_version, "LAUNCHER", tmp_path / "launcher")
    importlib.reload(uc)
    # The checkout the tests run from may have edits.
    checkout = Path(uc.__file__).resolve().parent.parent
    real = uc.local_changes
    monkeypatch.setattr(
        uc, "local_changes", lambda repo: repo != checkout and real(repo)
    )
    return tmp_path / "ltvm"


def test_empty_xdg_variables_count_as_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    monkeypatch.setenv("XDG_STATE_HOME", "")
    import importlib

    import ltvm_pkg.update_check as uc

    importlib.reload(uc)
    assert uc._CONFIG_DIR == tmp_path / ".config" / "ltvm"
    assert uc._STATE_DIR == tmp_path / ".local" / "state" / "ltvm"


def test_default_mode_is_prompt(_config_dir: Path) -> None:
    import ltvm_pkg.update_check as uc

    cfg = uc._load_config()
    assert cfg["update_check"]["mode"] == "prompt"
    state = uc._load_state()
    assert state["last_check_iso"] is None
    assert state["pending_update"] is None


def test_due_for_check_fresh(_config_dir: Path) -> None:
    import ltvm_pkg.update_check as uc

    state = uc._load_state()
    assert uc._due_for_check(state) is True


def test_due_for_check_recent(_config_dir: Path) -> None:
    import ltvm_pkg.update_check as uc

    state = uc._load_state()
    state["last_check_iso"] = (
        datetime.now(timezone.utc) - timedelta(days=1)
    ).isoformat()
    assert uc._due_for_check(state) is False


def test_due_for_check_stale(_config_dir: Path) -> None:
    import ltvm_pkg.update_check as uc

    state = uc._load_state()
    state["last_check_iso"] = (
        datetime.now(timezone.utc) - timedelta(days=8)
    ).isoformat()
    assert uc._due_for_check(state) is True


def test_never_mode_skips(_config_dir: Path) -> None:
    import ltvm_pkg.update_check as uc

    _config_dir.mkdir(parents=True, exist_ok=True)
    (_config_dir / "config.json").write_text(
        json.dumps({"update_check": {"mode": "never"}})
    )
    with (
        patch.object(uc, "_is_interactive", return_value=True),
        patch.object(uc, "_remote_hash") as mock_remote,
    ):
        uc.maybe_check_for_updates()
    mock_remote.assert_not_called()


def test_force_bypasses_schedule_and_never(_config_dir: Path) -> None:
    import ltvm_pkg.update_check as uc

    _config_dir.mkdir(parents=True, exist_ok=True)
    (_config_dir / "config.json").write_text(
        json.dumps({"update_check": {"mode": "never"}})
    )
    # force=True should still be suppressed by "never" -- the user
    # explicitly opted out.
    with (
        patch.object(uc, "_is_interactive", return_value=True),
        patch.object(uc, "_remote_hash") as mock_remote,
    ):
        uc.maybe_check_for_updates(force=True)
    mock_remote.assert_not_called()


@contextlib.contextmanager
def _pending(uc):  # type: ignore[no-untyped-def]
    """Make the call under test find a pending update."""
    with (
        patch.object(uc, "_local_hash", return_value="aaaaaaa"),
        patch.object(uc, "_remote_hash", return_value="bbbbbbb"),
        patch.object(uc, "_is_newer", return_value=True),
    ):
        yield


def test_json_mode_notifies_but_never_prompts(
    _config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--json must not block on a prompt, but must still tell.

    --json is what a scripted or agent caller reaches for, so
    suppressing the notice there hides it from the audience that
    most needs it.  stdout stays clean; the notice goes to stderr.
    """
    import ltvm_pkg.update_check as uc

    with (
        _pending(uc),
        patch.object(uc, "_prompt_choice") as mock_prompt,
        patch.object(uc, "_apply_update") as mock_apply,
        patch.object(uc, "_is_interactive", return_value=True),
    ):
        uc.maybe_check_for_updates(use_json=True)

    mock_prompt.assert_not_called()
    mock_apply.assert_not_called()
    captured = capsys.readouterr()
    assert "update available" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize("installed", [True, False])
def test_the_notice_names_ltvm_in_full(
    _config_dir: Path, installed: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """sudo's path may lack /usr/local/bin, and no ltvm may be there."""
    import ltvm_pkg.update_check as uc

    if installed:
        hsv.LAUNCHER.symlink_to(hsv.this_script())
    with (
        _pending(uc),
        patch.object(uc, "_is_interactive", return_value=False),
    ):
        uc.maybe_check_for_updates()
    ltvm = hsv.LAUNCHER if installed else hsv.this_script()
    assert f"Run: sudo {ltvm} update\n" in capsys.readouterr().err


def test_non_tty_checks_and_notifies(
    _config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No TTY means no prompt -- it does not mean no check.

    Scripts, CI and agents driving ltvm through a subprocess are a
    large share of real usage and used to see nothing at all.
    """
    import ltvm_pkg.update_check as uc

    with (
        _pending(uc),
        patch.object(uc, "_is_interactive", return_value=False),
        patch.object(uc, "_prompt_choice") as mock_prompt,
        patch.object(uc, "_apply_update") as mock_apply,
    ):
        uc.maybe_check_for_updates()

    mock_prompt.assert_not_called()
    mock_apply.assert_not_called()
    assert "update available" in capsys.readouterr().err
    assert uc._load_state()["pending_update"]["remote"] == "bbbbbbb"


def test_non_tty_auto_mode_never_applies(
    _config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The regression that would actually hurt.

    auto mode runs `sudo ltvm install` and then exits 0.  With no TTY
    the sudo either fails or blocks on a password prompt, and a
    "successful" run exits 0 without having run the user's command --
    which the caller reads as that command succeeding.  Acting
    without a TTY is forbidden, not merely discouraged.
    """
    import ltvm_pkg.update_check as uc

    _config_dir.mkdir(parents=True, exist_ok=True)
    (_config_dir / "config.json").write_text(
        json.dumps({"update_check": {"mode": "auto"}})
    )
    with (
        _pending(uc),
        patch.object(uc, "_is_interactive", return_value=False),
        patch.object(uc, "_apply_update") as mock_apply,
    ):
        uc.maybe_check_for_updates()

    mock_apply.assert_not_called()
    assert "update available" in capsys.readouterr().err


def test_notice_is_rate_limited(
    _config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An agent running twenty ltvm commands gets told once."""
    import ltvm_pkg.update_check as uc

    with (
        _pending(uc),
        patch.object(uc, "_is_interactive", return_value=False),
    ):
        uc.maybe_check_for_updates()
        assert "update available" in capsys.readouterr().err
        for _ in range(5):
            uc.maybe_check_for_updates()
        assert capsys.readouterr().err == ""


def test_pending_cleared_when_local_moves(_config_dir: Path) -> None:
    """Someone who just ran `sudo ltvm update` stops being nagged."""
    import ltvm_pkg.update_check as uc

    with (
        _pending(uc),
        patch.object(uc, "_is_interactive", return_value=False),
    ):
        uc.maybe_check_for_updates()
    assert uc._load_state()["pending_update"] is not None

    # Local tree has moved on; the cached verdict is stale.
    with patch.object(uc, "_local_hash", return_value="bbbbbbb"):
        assert uc._pending_if_current(uc._load_state()) is None
    assert uc._load_state()["pending_update"] is None


def test_refresh_keeps_verdict_when_offline(_config_dir: Path) -> None:
    """An offline week must not make a known update disappear."""
    import ltvm_pkg.update_check as uc

    state = uc._load_state()
    state["pending_update"] = {"local": "aaaaaaa", "remote": "bbbbbbb"}
    with (
        patch.object(uc, "_local_hash", return_value="aaaaaaa"),
        patch.object(uc, "_remote_hash", return_value=None),
    ):
        uc._refresh_cache(state)
    assert state["pending_update"] == {"local": "aaaaaaa", "remote": "bbbbbbb"}
    assert state["last_check_iso"] is not None


def test_prompt_yes_triggers_update(_config_dir: Path) -> None:
    import ltvm_pkg.update_check as uc

    with (
        patch.object(uc, "_is_interactive", return_value=True),
        patch.object(uc, "_local_hash", return_value="aaaaaaa"),
        patch.object(uc, "_remote_hash", return_value="bbbbbbb"),
        patch.object(uc, "_is_newer", return_value=True),
        patch.object(uc, "_prompt_choice", return_value="y"),
        patch.object(uc, "_apply_update") as mock_apply,
        pytest.raises(SystemExit) as exc,
    ):
        uc.maybe_check_for_updates()
    # A successful self-update must stop the process rather than run
    # the user's command with old code against the new tree.
    assert exc.value.code == 0
    mock_apply.assert_called_once()


def test_prompt_auto_flips_config(_config_dir: Path) -> None:
    import ltvm_pkg.update_check as uc

    with (
        patch.object(uc, "_is_interactive", return_value=True),
        patch.object(uc, "_local_hash", return_value="aaaaaaa"),
        patch.object(uc, "_remote_hash", return_value="bbbbbbb"),
        patch.object(uc, "_is_newer", return_value=True),
        patch.object(uc, "_prompt_choice", return_value="a"),
        patch.object(uc, "_apply_update") as mock_apply,
        pytest.raises(SystemExit) as exc,
    ):
        uc.maybe_check_for_updates()
    assert exc.value.code == 0
    mock_apply.assert_called_once()
    cfg = uc._load_config()
    assert cfg["update_check"]["mode"] == "auto"


def test_prompt_never_persists(_config_dir: Path) -> None:
    import ltvm_pkg.update_check as uc

    with (
        patch.object(uc, "_is_interactive", return_value=True),
        patch.object(uc, "_local_hash", return_value="aaaaaaa"),
        patch.object(uc, "_remote_hash", return_value="bbbbbbb"),
        patch.object(uc, "_is_newer", return_value=True),
        patch.object(uc, "_prompt_choice", return_value="x"),
        patch.object(uc, "_apply_update") as mock_apply,
    ):
        uc.maybe_check_for_updates()
    mock_apply.assert_not_called()
    cfg = uc._load_config()
    assert cfg["update_check"]["mode"] == "never"


@pytest.mark.parametrize("choice", ["a", "x"])
def test_prompt_answer_keeps_the_telemetry_opt_out(
    _config_dir: Path, choice: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """config.json is shared with telemetry, whose block must survive."""
    import ltvm_pkg.update_check as uc
    from ltvm_pkg import telemetry

    telemetry._save_config({"enabled": False, "install_id": "abc"})
    with (
        patch.object(uc, "_is_interactive", return_value=True),
        patch.object(uc, "_local_hash", return_value="aaaaaaa"),
        patch.object(uc, "_remote_hash", return_value="bbbbbbb"),
        patch.object(uc, "_is_newer", return_value=True),
        patch.object(uc, "_prompt_choice", return_value=choice),
        patch.object(uc, "_apply_update", return_value=False),
    ):
        uc.maybe_check_for_updates()
    cfg = telemetry._load_config()
    assert cfg["enabled"] is False
    assert cfg["install_id"] == "abc"
    assert uc._load_config()["update_check"]["mode"] in ("auto", "never")
    # Removing the file would drop the opt-out as well.
    assert "rm ~" not in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["prompt", "auto"])
def test_another_checkout_is_told_but_never_updated(
    _config_dir: Path,
    tmp_path: Path,
    mode: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Installing from it would point the installed ltvm at it."""
    import ltvm_pkg.update_check as uc
    from ltvm_pkg import host_setup_version

    installed = tmp_path / "installed" / "ltvm"
    installed.parent.mkdir()
    installed.write_text("# stub\n")
    host_setup_version.LAUNCHER.symlink_to(installed)
    uc._save_config({"update_check": {"mode": mode}})
    with (
        _pending(uc),
        patch.object(uc, "_is_interactive", return_value=True),
        patch.object(uc, "_prompt_choice", return_value="y") as mock_prompt,
        patch.object(uc, "_apply_update", return_value=False) as mock_apply,
    ):
        uc.maybe_check_for_updates()
        uc.maybe_check_for_updates()
    mock_prompt.assert_not_called()
    mock_apply.assert_not_called()
    err = capsys.readouterr().err
    assert err.count("update available") == 1
    # Its own advice, not the installed copy's.
    assert "ltvm update" not in err


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def second_copy(
    _config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """update_check runs from a git checkout on master, one commit
    behind, that is not the installed ltvm and has an old baked hash."""
    from types import SimpleNamespace

    import ltvm_pkg.update_check as uc
    from ltvm_pkg import host_setup_version

    installed = tmp_path / "installed" / "ltvm"
    installed.parent.mkdir()
    installed.write_text("# stub\n")
    host_setup_version.LAUNCHER.symlink_to(installed)
    repo = tmp_path / "wt"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    for n in ("one", "two"):
        _git(repo, "commit", "-q", "--allow-empty", "-m", n)
    remote = _git(repo, "rev-parse", "HEAD")[:7]
    _git(repo, "branch", "upstream")
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    monkeypatch.setattr(
        uc, "__file__", str(repo / "ltvm_pkg" / "update_check.py")
    )
    monkeypatch.setattr(
        uc.importlib,
        "import_module",
        lambda name: SimpleNamespace(BUILD_HASH="0ldba4e"),
    )
    monkeypatch.setattr(uc, "_remote_hash", lambda: remote)
    monkeypatch.setattr(uc, "_is_interactive", lambda: False)
    return repo


def test_following_a_second_copys_notice_stops_it(
    second_copy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pull does not rewrite the baked hash; HEAD is what counts."""
    import ltvm_pkg.update_check as uc

    uc.maybe_check_for_updates()
    err = capsys.readouterr().err
    assert f"Run: git -C {second_copy} pull --ff-only" in err
    _git(second_copy, "merge", "-q", "--ff-only", "upstream")
    # With the notice due again, then with the network check due again.
    for key in ("last_notice_iso", "last_check_iso"):
        state = uc._load_state()
        state["last_notice_iso"] = state[key] = None
        uc._save_state(state)
        uc.maybe_check_for_updates()
        assert capsys.readouterr().err == "", key


def test_a_second_copy_on_another_branch_gets_no_pull_advice(
    second_copy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import ltvm_pkg.update_check as uc

    _git(second_copy, "checkout", "-q", "-b", "feature")
    uc.maybe_check_for_updates()
    err = capsys.readouterr().err
    assert "update available" in err
    assert "pull" not in err and "Run:" not in err
    assert "not on master" in err


def test_a_second_copy_keeps_the_installed_ones_verdict(
    second_copy: Path,
) -> None:
    """Both read one state file, and the next check is a week away."""
    import ltvm_pkg.update_check as uc

    state = uc._load_state()
    state["last_check_iso"] = uc._now_iso()
    state["pending_update"] = {"local": "aaaaaaa", "remote": "bbbbbbb"}
    uc._save_state(state)
    uc.maybe_check_for_updates()
    assert uc._load_state()["pending_update"]["local"] == "aaaaaaa"


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches every directory")
def test_an_installed_copy_this_user_cannot_see_counts(
    _config_dir: Path, tmp_path: Path
) -> None:
    import ltvm_pkg.update_check as uc
    from ltvm_pkg import host_setup_version

    closed = tmp_path / "closed"
    closed.mkdir()
    host_setup_version.LAUNCHER.write_text(
        f"#!/bin/sh\nexec '/usr/bin/python3' '{closed}/repo/ltvm' \"$@\"\n"
    )
    closed.chmod(0)
    try:
        assert uc._is_second_copy() is True
    finally:
        closed.chmod(0o700)


def test_a_launcher_of_a_removed_checkout_does_not_count(
    _config_dir: Path, tmp_path: Path
) -> None:
    import ltvm_pkg.update_check as uc
    from ltvm_pkg import host_setup_version

    host_setup_version.LAUNCHER.symlink_to(tmp_path / "gone" / "ltvm")
    with (
        _pending(uc),
        patch.object(uc, "_is_interactive", return_value=True),
        patch.object(uc, "_prompt_choice", return_value="n") as mock_prompt,
    ):
        uc.maybe_check_for_updates()
    mock_prompt.assert_called_once()


def _run_that_pulls() -> Any:
    """subprocess.run whose every output is new, HEAD after a pull too,
    in a checkout without local changes."""
    n = itertools.count()
    return lambda *a, **kw: subprocess.CompletedProcess(
        a[0], 0, "" if "status" in a[0] else f"{next(n):07x}\n", ""
    )


def test_apply_update_under_sudo_pulls_as_the_owner(
    _config_dir: Path, tmp_path: Path
) -> None:
    """Pulled as root, the user's checkout gets files they cannot edit."""
    import ltvm_pkg.update_check as uc

    repo = tmp_path / "fakerepo"
    (repo / ".git").mkdir(parents=True)
    with (
        patch.object(
            uc, "__file__", str(repo / "ltvm_pkg" / "update_check.py")
        ),
        patch(
            "ltvm_pkg.cli.setup._repo_owner",
            return_value=(1234, 5678, "/home/someone"),
        ),
        patch.object(uc, "run_install", return_value=True),
        patch.object(
            uc.subprocess, "run", side_effect=_run_that_pulls()
        ) as mock_run,
    ):
        assert uc._apply_update() is True
    (pull,) = [c for c in mock_run.call_args_list if "pull" in c.args[0]]
    assert pull.args[0][-2:] == ["pull", "--ff-only"]
    assert (pull.kwargs["user"], pull.kwargs["group"]) == (1234, 5678)
    assert pull.kwargs["env"]["HOME"] == "/home/someone"


@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(1, "git", stderr="no tracking branch"),
        subprocess.TimeoutExpired("git", 60),
    ],
)
def test_apply_update_stops_when_the_pull_fails(
    _config_dir: Path, tmp_path: Path, error: Exception
) -> None:
    import ltvm_pkg.update_check as uc

    repo = tmp_path / "fakerepo"
    (repo / ".git").mkdir(parents=True)
    with (
        patch.object(
            uc, "__file__", str(repo / "ltvm_pkg" / "update_check.py")
        ),
        patch.object(uc, "run_install") as mock_install,
        patch.object(uc.subprocess, "run", side_effect=error),
    ):
        assert uc._apply_update() is False
    mock_install.assert_not_called()


@pytest.fixture
def behind(
    _config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """update_check runs from the installed checkout, whose upstream is one
    commit ahead, at an interactive prompt that is answered "y"."""
    import ltvm_pkg.update_check as uc

    up = tmp_path / "upstream"
    up.mkdir()
    _git(up, "init", "-q", "-b", "master")
    (up / "ltvm").write_text("one\n")
    _git(up, "add", "ltvm")
    _git(up, "commit", "-q", "-m", "one")
    repo = tmp_path / "repo"
    _git(tmp_path, "clone", "-q", str(up), str(repo))
    _git(up, "commit", "-q", "--allow-empty", "-m", "two")
    (repo / "ltvm_pkg").mkdir()
    monkeypatch.setattr(
        uc, "__file__", str(repo / "ltvm_pkg" / "update_check.py")
    )
    monkeypatch.setattr(uc, "_is_interactive", lambda: True)
    monkeypatch.setattr(uc, "_local_hash", lambda: "aaaaaaa")
    monkeypatch.setattr(uc, "_remote_hash", lambda: "bbbbbbb")
    monkeypatch.setattr(uc, "_is_newer", lambda local, remote: True)
    monkeypatch.setattr(uc, "_prompt_choice", lambda local, remote: "y")
    monkeypatch.setattr(
        "ltvm_pkg.cli._current_version",
        lambda: version_info.version_from(uc._local_hash() or "", ""),
    )
    return repo


def _baked(repo: Path) -> str:
    return (repo / "ltvm_pkg" / "_build_info.py").read_text()


def test_yes_with_nothing_to_pull_runs_the_command(
    behind: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """After a plain `git pull` the baked hash is old, and so may be what
    install last set up."""
    import ltvm_pkg.update_check as uc

    _git(behind, "pull", "-q", "--ff-only")
    with patch.object(uc, "run_install", return_value=True) as install:
        uc.maybe_check_for_updates()  # returns: the command goes on
    install.assert_called_once_with(behind, stdout=None)
    out = capsys.readouterr().out
    assert "Nothing to pull" in out
    assert "ltvm updated" not in out and "Re-run" not in out
    assert uc._load_state()["pending_update"] is None
    # Baked again, so the next check does not ask about it either.
    assert f'"{_git(behind, "rev-parse", "--short", "HEAD")}"' in _baked(behind)


def test_yes_on_a_branch_with_its_own_upstream(
    behind: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Upstream master is ahead, so "up to date" would be wrong."""
    import ltvm_pkg.update_check as uc

    _git(behind, "checkout", "-q", "-b", "feature")
    _git(behind, "push", "-q", "-u", "origin", "feature")
    head = _git(behind, "rev-parse", "--short", "HEAD")
    monkeypatch.setattr(uc, "_local_hash", lambda: head)
    with patch.object(uc, "run_install", return_value=True) as install:
        uc.maybe_check_for_updates()
    install.assert_not_called()
    out = capsys.readouterr().out
    assert "ltvm is already up to date" not in out
    assert "Nothing to pull: feature has all of origin/feature." in out


def test_git_that_fails_after_the_pull_stops_the_command(
    behind: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import ltvm_pkg.cli as cli
    import ltvm_pkg.update_check as uc

    real = cli._git
    pulled = False

    def git(repo: Path, *args: str, **kw: Any) -> Any:
        nonlocal pulled
        if pulled:
            raise subprocess.TimeoutExpired("git", 60)
        pulled = args[0] == "pull"
        return real(repo, *args, **kw)

    monkeypatch.setattr(cli, "_git", git)
    with (
        patch.object(uc, "run_install") as install,
        pytest.raises(SystemExit) as stopped,
    ):
        uc.maybe_check_for_updates()
    install.assert_not_called()
    assert stopped.value.code == 1
    assert "run `ltvm update` again" in capsys.readouterr().err
    assert uc._load_state()["pending_update"] is not None


def test_a_failed_install_is_offered_again(
    behind: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The pull worked, so the retry has nothing to pull."""
    import ltvm_pkg.update_check as uc

    baked = behind / "ltvm_pkg" / "_build_info.py"
    baked.write_text('BUILD_HASH = "aaaaaaa"\n')
    monkeypatch.setattr(
        uc,
        "_local_hash",
        lambda: baked.read_text().split('BUILD_HASH = "')[1].split('"')[0],
    )
    seen: list[str] = []
    with (
        patch.object(
            uc,
            "run_install",
            side_effect=lambda *a, **k: seen.append(baked.read_text()),
        ) as install,
        pytest.raises(SystemExit) as stopped,
    ):
        uc.maybe_check_for_updates()
    install.assert_called_once_with(behind, stdout=None)
    # Regression: the command went on, with the old modules and the new
    # files.  And the new version was there while install ran, in a
    # bytecode file that could outlive the old one's return.
    assert stopped.value.code == 1
    assert f"Run: {hsv.install_command()}" in capsys.readouterr().err
    assert seen == ['BUILD_HASH = "aaaaaaa"\n'] == [baked.read_text()]
    assert uc._load_state()["pending_update"] is not None
    with patch.object(uc, "run_install", return_value=False):
        uc.maybe_check_for_updates()  # nothing pulled: the command goes on
    with patch.object(uc, "run_install", return_value=True) as install:
        uc.maybe_check_for_updates()
        install.assert_called_once_with(behind, stdout=None)
        uc.maybe_check_for_updates()  # nothing pending any more
    install.assert_called_once()


def test_yes_with_nothing_to_pull_updates_a_stale_host(
    behind: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ltvm_pkg.update_check as uc

    monkeypatch.setenv("LTVM_HOST_SETUP_RECORD", str(tmp_path / "none"))
    _git(behind, "pull", "-q", "--ff-only")
    with patch.object(uc, "run_install", return_value=True) as install:
        uc.maybe_check_for_updates()
    install.assert_called_once_with(behind, stdout=None)


def test_yes_with_a_pull_installs_and_stops(
    behind: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import ltvm_pkg.update_check as uc

    with (
        patch.object(uc, "run_install", return_value=True) as install,
        pytest.raises(SystemExit),
    ):
        uc.maybe_check_for_updates()
    install.assert_called_once_with(behind, stdout=None)
    assert "ltvm updated" in capsys.readouterr().out
    assert f'"{_git(behind, "rev-parse", "--short", "HEAD")}"' in _baked(behind)


def _by_command(**kw: Any) -> int:
    """`ltvm update` as root."""
    import ltvm_pkg.cli as cli
    import ltvm_pkg.update_check as uc

    repo = Path(uc.__file__).resolve().parent.parent
    args = argparse.Namespace(**{"json": False, **kw})
    with (
        patch.object(cli, "_require_root", return_value=None),
        patch.object(cli, "_ltvm_repo_root", return_value=repo),
    ):
        return cli.cmd_update(args)


def _by_prompt() -> None:
    import ltvm_pkg.update_check as uc

    with contextlib.suppress(SystemExit):
        uc.maybe_check_for_updates()


def _by_auto_mode() -> None:
    import ltvm_pkg.update_check as uc

    uc._save_config({"update_check": {"mode": "auto"}})
    _by_prompt()


@pytest.mark.parametrize("way", [_by_command, _by_prompt, _by_auto_mode])
class TestEveryWayToUpdate:
    """Two functions did this.  The one behind the prompt and auto mode
    pulled into a checkout with edits, which the command refuses, and the
    command gave a traceback when git took too long."""

    def test_pulls_bakes_and_installs(
        self, behind: Path, way: Callable[[], Any]
    ) -> None:
        import ltvm_pkg.update_check as uc

        with patch.object(uc, "run_install", return_value=True) as install:
            way()
        install.assert_called_once_with(behind, stdout=None)
        head = _git(behind, "rev-parse", "--short", "HEAD")
        assert head == _git(behind, "rev-parse", "--short", "origin/master")
        assert f'"{head}"' in _baked(behind)

    def test_edits_are_not_pulled_over(
        self,
        behind: Path,
        way: Callable[[], Any],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import ltvm_pkg.update_check as uc

        (behind / "ltvm").write_text("mine\n")
        head = _git(behind, "rev-parse", "HEAD")
        with patch.object(uc, "run_install") as install:
            way()
        install.assert_not_called()
        assert _git(behind, "rev-parse", "HEAD") == head
        assert "local changes" in capsys.readouterr().err

    def test_a_file_git_does_not_track_is_no_edit(
        self, behind: Path, way: Callable[[], Any]
    ) -> None:
        import ltvm_pkg.update_check as uc

        (behind / "notes.txt").write_text("mine\n")
        with patch.object(uc, "run_install", return_value=True) as install:
            way()
        install.assert_called_once()

    def test_git_names_the_file_it_would_overwrite(
        self,
        behind: Path,
        way: Callable[[], Any],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import ltvm_pkg.update_check as uc

        upstream = behind.parent / "upstream"
        (upstream / "notes.txt").write_text("theirs\n")
        _git(upstream, "add", "notes.txt")
        _git(upstream, "commit", "-q", "-m", "three")
        (behind / "notes.txt").write_text("mine\n")
        head = _git(behind, "rev-parse", "HEAD")
        with patch.object(uc, "run_install") as install:
            way()
        install.assert_not_called()
        assert _git(behind, "rev-parse", "HEAD") == head
        assert (behind / "notes.txt").read_text() == "mine\n"
        said = capsys.readouterr().err
        assert "would be overwritten" in said
        assert "notes.txt" in said
        assert f"Resolve it with git in {behind}" in said

    def test_a_failed_install_leaves_the_old_version(
        self, behind: Path, way: Callable[[], Any]
    ) -> None:
        import ltvm_pkg.update_check as uc

        old = 'BUILD_HASH = "aaaaaaa"\n'
        (behind / "ltvm_pkg" / "_build_info.py").write_text(old)
        with patch.object(uc, "run_install", return_value=False):
            way()
        assert _baked(behind) == old

    def test_git_that_takes_too_long_is_an_error(
        self,
        behind: Path,
        way: Callable[[], Any],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import ltvm_pkg.cli as cli
        import ltvm_pkg.update_check as uc

        real = cli._git

        def slow(repo: Path, *args: str, **kw: Any) -> Any:
            if args[0] == "pull":
                raise subprocess.TimeoutExpired("git pull", 60)
            return real(repo, *args, **kw)

        monkeypatch.setattr(cli, "_git", slow)
        with patch.object(uc, "run_install") as install:
            way()
        install.assert_not_called()
        said = capsys.readouterr().err
        assert "git pull failed" in said and "have changed" not in said

    def test_one_fetch(
        self,
        behind: Path,
        way: Callable[[], Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """git pull fetches, and a fetch came before it."""
        import ltvm_pkg.cli as cli
        import ltvm_pkg.update_check as uc

        ran = MagicMock(side_effect=cli._git)
        monkeypatch.setattr(cli, "_git", ran)
        with patch.object(uc, "run_install", return_value=True):
            way()
        commands = [c.args[1] for c in ran.call_args_list]
        assert commands.count("pull") == 1 and "fetch" not in commands


@pytest.mark.parametrize("mode", ["prompt", "auto"])
def test_edits_are_named_once_for_each_version(
    behind: Path,
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The prompt comes back at every command.  This must not."""
    import ltvm_pkg.update_check as uc

    uc._save_config({"update_check": {"mode": mode}})
    (behind / "ltvm").write_text("mine\n")
    asked: list[str] = []
    monkeypatch.setattr(
        uc, "_prompt_choice", lambda local, remote: asked.append(remote) or "n"
    )
    for _ in range(3):
        uc.maybe_check_for_updates()
    (line,) = capsys.readouterr().err.splitlines()
    assert line == (
        f"ltvm: update available (aaaaaaa -> bbbbbbb).  Not installed, "
        f"because {behind} has local changes: commit or stash them first."
    )
    assert asked == []

    monkeypatch.setattr(uc, "_remote_hash", lambda: "ccccccc")
    for _ in range(2):
        uc.maybe_check_for_updates(force=True)
    (line,) = capsys.readouterr().err.splitlines()
    assert "ccccccc" in line

    _git(behind, "checkout", "-q", "ltvm")
    with patch.object(uc, "run_install", return_value=True) as install:
        _by_prompt()
    assert (asked, install.call_count) == (
        (["ccccccc"], 0) if mode == "prompt" else ([], 1)
    )


def test_edits_made_at_the_prompt_are_not_pulled_over(
    behind: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import ltvm_pkg.update_check as uc

    def edit_and_say_yes(local: str, remote: str) -> str:
        (behind / "ltvm").write_text("mine\n")
        return "y"

    monkeypatch.setattr(uc, "_prompt_choice", edit_and_say_yes)
    head = _git(behind, "rev-parse", "HEAD")
    with patch.object(uc, "run_install") as install:
        uc.maybe_check_for_updates()  # returns: the command goes on
    install.assert_not_called()
    assert _git(behind, "rev-parse", "HEAD") == head
    assert "local changes" in capsys.readouterr().err


def test_update_json_keys(
    behind: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Scripts read them."""
    import ltvm_pkg.update_check as uc

    assert _by_command(json=True, check=True) == 0
    assert json.loads(capsys.readouterr().out) == {
        "version": version_info.version_from("aaaaaaa", ""),
        "behind": 1,
        "update_available": True,
    }
    with patch.object(uc, "run_install", return_value=True) as install:
        assert _by_command(json=True) == 0
    install.assert_called_once_with(behind, stdout=sys.stderr)
    done = json.loads(capsys.readouterr().out)
    assert "Fast-forward" in done.pop("git")
    assert done == {
        "old_version": version_info.version_from("aaaaaaa", ""),
        "new_version": uc.head_version(behind)[0],
        "changed": True,
        "install": "ran",
    }


def test_only_one_function_pulls() -> None:
    import ltvm_pkg.update_check as uc

    package = Path(uc.__file__).parent
    pulls = {
        str(f.relative_to(package)): text.count('"--ff-only"')
        for f in package.rglob("*.py")
        if '"--ff-only"' in (text := f.read_text())
    }
    assert pulls == {"update_check.py": 1}


BROKEN_CONFIGS = [
    b"",
    b'{"telemetry": {"enabled": false',
    b'{"telemetry": {"enabled": false}, "x": "\xe9"}',
    b"[]",
]


@pytest.mark.parametrize("text", BROKEN_CONFIGS)
def test_a_broken_config_is_replaced_with_telemetry_off(
    _config_dir: Path, text: bytes
) -> None:
    """The file may have held a telemetry opt-out that is now lost."""
    import ltvm_pkg.update_check as uc
    from ltvm_pkg import telemetry

    _config_dir.mkdir(parents=True)
    uc._CONFIG_FILE.write_bytes(text)
    cfg = uc._load_config()
    cfg["update_check"]["mode"] = "never"
    uc._save_config(cfg)
    assert uc._load_config()["update_check"]["mode"] == "never"
    assert telemetry._load_config()["enabled"] is False


def test_a_new_config_leaves_telemetry_alone(_config_dir: Path) -> None:
    import ltvm_pkg.update_check as uc
    from ltvm_pkg import telemetry

    uc._save_config(uc._load_config())
    assert telemetry._load_config()["enabled"] is True


@pytest.mark.parametrize("writer", ["update_check", "telemetry"])
def test_config_is_never_seen_half_written(
    _config_dir: Path, tmp_path: Path, writer: str
) -> None:
    """A reader that opened the old file still sees all of it, and a
    config.json that is a link stays one."""
    import ltvm_pkg.update_check as uc
    from ltvm_pkg import telemetry

    real = tmp_path / "dotfiles.json"
    real.write_text('{"telemetry": {"enabled": false}}')
    real.chmod(0o600)
    _config_dir.mkdir(parents=True)
    uc._CONFIG_FILE.symlink_to(real)
    with real.open() as before:
        if writer == "update_check":
            uc._save_config(uc._load_config())
        else:
            telemetry._save_config(telemetry._load_config())
        assert before.read() == '{"telemetry": {"enabled": false}}'
    assert uc._CONFIG_FILE.is_symlink()
    assert real.stat().st_mode & 0o777 == 0o600
    assert telemetry._load_config()["enabled"] is False


@pytest.mark.usefixtures("ordinary_user")
class TestApplyUpdateInterpreterPinning:
    """`_apply_update` must invoke the installer under the same Python
    that's currently running ltvm -- not via the script's shebang.
    Without this, on a host whose /usr/bin/env python3 falls below the
    floor, the install step bombs and the update aborts mid-flight.
    """

    def test_install_step_uses_sys_executable(
        self, _config_dir: Path, tmp_path: Path
    ) -> None:
        import sys

        import ltvm_pkg.update_check as uc

        # Fake repo with a .git dir + an `ltvm` script so _apply_update
        # gets past its preconditions.
        repo = tmp_path / "fakerepo"
        (repo / ".git").mkdir(parents=True)
        (repo / "ltvm").write_text("# stub\n")

        # Make _apply_update think *this* is its repo.
        # update_check looks up `Path(__file__).resolve().parent.parent`,
        # so we need to patch the module-level path lookup.  The
        # cleanest seam is __file__ itself.
        with (
            patch.object(
                uc, "__file__", str(repo / "ltvm_pkg" / "update_check.py")
            ),
            patch.object(uc.subprocess, "run") as mock_run,
            patch("platform.system", return_value="Linux"),
        ):
            mock_run.side_effect = _run_that_pulls()
            ok = uc._apply_update()

        assert ok is True
        # git's calls, then sudo <python> ltvm install.
        # (We don't pin the order argument by argument -- just check the
        # install command included sys.executable as the python.)
        install_calls = [
            c
            for c in mock_run.call_args_list
            if "install" in c.args[0] and "git" not in c.args[0]
        ]
        assert install_calls, (
            f"no install call seen in {mock_run.call_args_list}"
        )
        argv = install_calls[0].args[0]
        assert argv[0] == "sudo"
        assert argv[1] == sys.executable
        assert argv[-1] == "install"

    def test_install_step_macos_skips_sudo_but_pins_python(
        self, _config_dir: Path, tmp_path: Path
    ) -> None:
        import sys

        import ltvm_pkg.update_check as uc

        repo = tmp_path / "fakerepo"
        (repo / ".git").mkdir(parents=True)
        (repo / "ltvm").write_text("# stub\n")

        with (
            patch.object(
                uc, "__file__", str(repo / "ltvm_pkg" / "update_check.py")
            ),
            patch.object(uc.subprocess, "run") as mock_run,
            patch("platform.system", return_value="Darwin"),
        ):
            mock_run.side_effect = _run_that_pulls()
            uc._apply_update()

        install_calls = [
            c
            for c in mock_run.call_args_list
            if "install" in c.args[0] and "git" not in c.args[0]
        ]
        assert install_calls
        argv = install_calls[0].args[0]
        assert argv[0] == sys.executable
        assert argv[-1] == "install"


def test_auto_mode_no_prompt(_config_dir: Path) -> None:
    import ltvm_pkg.update_check as uc

    _config_dir.mkdir(parents=True, exist_ok=True)
    (_config_dir / "config.json").write_text(
        json.dumps({"update_check": {"mode": "auto"}})
    )
    with (
        patch.object(uc, "_is_interactive", return_value=True),
        patch.object(uc, "_local_hash", return_value="aaaaaaa"),
        patch.object(uc, "_remote_hash", return_value="bbbbbbb"),
        patch.object(uc, "_is_newer", return_value=True),
        patch.object(uc, "_prompt_choice") as mock_prompt,
        patch.object(uc, "_apply_update") as mock_apply,
        pytest.raises(SystemExit) as exc,
    ):
        uc.maybe_check_for_updates()
    assert exc.value.code == 0
    mock_prompt.assert_not_called()
    mock_apply.assert_called_once()
