"""Tests for the host setup version: the record install writes, the
daily stale-host notice, doctor's check, and ``ltvm update`` rerunning
install."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import cli as ltvm_cli
from ltvm_pkg import (
    host_checks,
    host_setup,
    host_uninstall,
    update_check,
    version_info,
)
from ltvm_pkg import host_setup_version as hsv
from ltvm_pkg.cli import EXIT_ERROR, EXIT_OK, cmd_update
from ltvm_pkg.findings import ADVICE
from tests.settled import settled

# conftest stubs run_install for the whole suite; keep the real one.
_REAL_RUN_INSTALL = update_check.run_install


@pytest.fixture
def record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A record path with nothing in it: a host installed before this."""
    path = tmp_path / "lib" / "host-setup.json"
    monkeypatch.setenv("LTVM_HOST_SETUP_RECORD", str(path))
    _launcher(tmp_path, monkeypatch, hsv.this_script())
    return path


def _launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: Path
) -> Path:
    """An installed launcher, as ``ltvm install`` writes it, for *script*."""
    link = tmp_path / "bin" / "ltvm"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.write_text(f"#!/bin/sh\nexec '/usr/bin/python3' '{script}' \"$@\"\n")
    monkeypatch.setattr(hsv, "LAUNCHER", link)
    return link


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "state"
    monkeypatch.setattr(update_check, "_STATE_DIR", d)
    monkeypatch.setattr(update_check, "_STATE_FILE", d / "update_cache.json")
    return d / "update_cache.json"


class TestRecord:
    def test_no_record_is_version_zero(self, record: Path) -> None:
        assert hsv.recorded_version() == 0
        assert hsv.is_stale()

    @pytest.mark.parametrize(
        "text",
        [
            "not json",
            "[1]",
            '{"version": "2"}',
            '{"version": -1}',
            '{"version": true}',
            "{}",
        ],
    )
    def test_unusable_record_is_version_zero(
        self, record: Path, text: str
    ) -> None:
        record.parent.mkdir(parents=True)
        record.write_text(text)
        assert hsv.recorded_version() == 0

    def test_comparison(self) -> None:
        cur = hsv.HOST_SETUP_VERSION
        assert hsv.is_stale(cur - 1)
        assert not hsv.is_stale(cur)
        # A record from a newer ltvm (a downgrade) is not behind.
        assert not hsv.is_stale(cur + 1)

    def test_first_value_flags_hosts_from_before_it(self) -> None:
        assert hsv.HOST_SETUP_VERSION >= 1

    def test_write_records_the_current_version(self, record: Path) -> None:
        hsv.write_record()
        data = json.loads(record.read_text())
        assert data["version"] == hsv.HOST_SETUP_VERSION
        assert "ltvm_version" in data and "installed_iso" in data
        assert record.stat().st_mode & 0o777 == 0o644
        assert not hsv.is_stale()

    def test_install_records_and_survives_a_failed_write(
        self,
        record: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(host_setup, "REPO_ROOT", tmp_path)
        host_setup._record_host_setup()
        assert hsv.recorded_version() == hsv.HOST_SETUP_VERSION
        with (
            patch.object(
                hsv, "write_record", side_effect=PermissionError("no")
            ),
            patch.object(host_setup.log, "warning") as warn,
        ):
            host_setup._record_host_setup()
        assert "could not record host setup" in warn.call_args.args[0]

    def test_default_paths(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("LTVM_HOST_SETUP_RECORD")
        monkeypatch.setattr(hsv, "_is_macos", lambda: False)
        assert hsv.record_path() == Path("/var/lib/ltvm/host-setup.json")
        # In full: a stale host's sudo may not search /usr/local/bin.
        monkeypatch.setattr(hsv, "LAUNCHER", Path("/usr/local/bin/ltvm"))
        assert hsv.install_command() == "sudo /usr/local/bin/ltvm install"
        monkeypatch.setattr(hsv, "_is_macos", lambda: True)
        assert hsv.record_path().parts[:2] == ("/", "Library")
        assert hsv.install_command() == "ltvm install"


class TestNotice:
    def test_text(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(hsv, "HOST_SETUP_VERSION", 3)
        monkeypatch.setattr(hsv, "_is_macos", lambda: False)
        assert hsv.notice_text(1) == (
            "ltvm: host setup is older than this ltvm (1 < 3). "
            f"Run: sudo {hsv.LAUNCHER} install"
        )

    def test_once_a_day(
        self, record: Path, state: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        hsv.maybe_notify()
        cap = capsys.readouterr()
        assert "host setup is older than this ltvm (0 <" in cap.err
        assert cap.out == ""
        hsv.maybe_notify()
        assert capsys.readouterr().err == ""

        # A day later it says it again.
        data = json.loads(state.read_text())
        old = datetime.now(timezone.utc) - timedelta(hours=25)
        data[hsv._STATE_KEY] = old.isoformat()
        state.write_text(json.dumps(data))
        hsv.maybe_notify()
        assert "host setup is older" in capsys.readouterr().err

    def test_silent_when_current(
        self, record: Path, state: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        hsv.write_record()
        hsv.maybe_notify()
        assert capsys.readouterr().err == ""
        assert not state.exists()

    def test_keeps_the_update_checks_state(
        self, record: Path, state: Path
    ) -> None:
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"pending_update": {"local": "a"}}))
        hsv.maybe_notify()
        data = json.loads(state.read_text())
        assert data["pending_update"] == {"local": "a"}
        assert data[hsv._STATE_KEY]


class TestRunInstall:
    def _run(
        self,
        tmp_path: Path,
        system: str,
        euid: int,
        rc: int = 0,
        env: dict[str, str] | None = None,
        *,
        qemu_only: bool = False,
    ) -> tuple[bool, list[Any]]:
        (tmp_path / "ltvm").write_text("")
        calls: list[Any] = []

        def fake_run(cmd: list[str], **kw: Any) -> Any:
            calls.append((cmd, kw))
            if rc:
                raise subprocess.CalledProcessError(rc, cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with (
            patch("platform.system", return_value=system),
            patch.object(update_check.os, "geteuid", return_value=euid),
            patch.object(update_check.subprocess, "run", fake_run),
            patch.dict(update_check.os.environ, env or {}),
        ):
            ok = _REAL_RUN_INSTALL(tmp_path, qemu_only=qemu_only)
        return ok, calls

    def test_linux_user_goes_through_sudo(self, tmp_path: Path) -> None:
        ok, calls = self._run(tmp_path, "Linux", 1000)
        assert ok
        cmd = calls[0][0]
        assert cmd == [
            "sudo",
            sys.executable,
            str(tmp_path / "ltvm"),
            "install",
        ]

    def test_linux_root_runs_it_directly(self, tmp_path: Path) -> None:
        ok, calls = self._run(tmp_path, "Linux", 0)
        assert ok
        assert calls[0][0][0] == sys.executable
        assert "user" not in calls[0][1]

    @pytest.mark.parametrize(
        ("euid", "private", "sudo"),
        [(0, False, []), (1000, False, ["sudo"]), (1000, True, [])],
    )
    def test_linux_qemu_only(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        euid: int,
        private: bool,
        sudo: list[str],
    ) -> None:
        from ltvm_pkg import qemu_config

        prefix = (
            tmp_path / "qemu" if private else qemu_config.DEFAULT_QEMU_PREFIX
        )
        monkeypatch.setattr(qemu_config, "QEMU_PREFIX", prefix)
        monkeypatch.delenv("LTVM_QEMU_PREFIX", raising=False)
        ok, calls = self._run(tmp_path, "Linux", euid, qemu_only=True)
        assert ok
        assert calls[0][0] == [
            *sudo,
            sys.executable,
            str(tmp_path / "ltvm"),
            "install",
            "--qemu",
        ]

    def test_macos_user_runs_it_as_itself(self, tmp_path: Path) -> None:
        ok, calls = self._run(tmp_path, "Darwin", 501)
        assert ok
        assert calls[0][0][0] == sys.executable
        assert "user" not in calls[0][1]

    def test_macos_under_sudo_drops_to_the_user(self, tmp_path: Path) -> None:
        import pwd

        me = pwd.struct_passwd(
            ("alice", "x", 1234, 1234, "", "/home/alice", "/bin/sh")
        )
        with patch("pwd.getpwnam", return_value=me):
            ok, calls = self._run(
                tmp_path, "Darwin", 0, env={"SUDO_USER": me.pw_name}
            )
        assert ok
        cmd, kw = calls[0]
        assert cmd[0] == sys.executable
        assert kw["env"]["HOME"] == me.pw_dir
        assert "SUDO_USER" not in kw["env"]
        # subprocess's extra_groups raises past macOS's 16-group cap.
        assert not {"user", "group", "extra_groups"} & kw.keys()

        from ltvm_pkg import rootless

        done: list[tuple[str, Any]] = []
        with (
            patch("platform.system", return_value="Darwin"),
            patch.object(
                rootless.os,
                "initgroups",
                lambda n, g: done.append(("initgroups", (n, g))),
            ),
            patch.object(
                rootless.os,
                "setgroups",
                lambda gs: done.append(("setgroups", gs)),
            ),
            patch.object(
                rootless.os, "setgid", lambda g: done.append(("setgid", g))
            ),
            patch.object(
                rootless.os, "setuid", lambda u: done.append(("setuid", u))
            ),
        ):
            kw["preexec_fn"]()
        assert done == [
            ("initgroups", (me.pw_name, me.pw_gid)),
            ("setgid", me.pw_gid),
            ("setuid", me.pw_uid),
        ]

    def test_failure(self, tmp_path: Path) -> None:
        ok, _ = self._run(tmp_path, "Linux", 1000, rc=1)
        assert not ok

    def test_apply_update_uses_it(self, tmp_path: Path) -> None:
        from tests.test_update_check import _run_that_pulls

        (tmp_path / ".git").mkdir()
        fake = str(tmp_path / "ltvm_pkg" / "update_check.py")
        with (
            patch.object(update_check, "__file__", fake),
            patch.object(
                update_check.subprocess, "run", side_effect=_run_that_pulls()
            ),
            patch.object(update_check, "run_install", return_value=True) as ri,
        ):
            assert update_check._apply_update()
        ri.assert_called_once()


def _update_args(**kw: Any) -> argparse.Namespace:
    d: dict[str, Any] = dict(json=False, check=False, force=False)
    d.update(kw)
    return argparse.Namespace(**d)


class TestUpdateRunsInstall:
    def _update(
        self,
        tmp_path: Path,
        old: str,
        install_ok: bool = True,
        **kw: Any,
    ) -> tuple[int, Any]:
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "ltvm_pkg").mkdir()

        def fake_git(repo_arg: Path, *args: str, check: bool = True) -> Any:
            out = "bbbbbbb\n" if args[:1] == ("rev-parse",) else ""
            rc = 128 if args[:1] == ("describe",) else 0
            return subprocess.CompletedProcess(list(args), rc, out, "")

        with (
            patch.object(ltvm_cli, "_require_root", return_value=None),
            patch.object(ltvm_cli, "_ltvm_repo_root", return_value=repo),
            patch.object(
                ltvm_cli,
                "_current_version",
                return_value=version_info.version_from(old, ""),
            ),
            patch.object(ltvm_cli, "_git", side_effect=fake_git),
            patch.object(
                update_check, "run_install", return_value=install_ok
            ) as ri,
        ):
            rc = cmd_update(_update_args(**kw))
        return rc, ri

    def test_runs_install_after_a_pull(self, tmp_path: Path) -> None:
        rc, ri = self._update(tmp_path, "aaaaaaa")
        assert rc == EXIT_OK
        ri.assert_called_once()
        assert ri.call_args.args[0] == tmp_path / "repo"

    def test_up_to_date_and_current_skips_it(self, tmp_path: Path) -> None:
        rc, ri = self._update(tmp_path, "bbbbbbb")
        assert rc == EXIT_OK
        ri.assert_not_called()

    def test_up_to_date_but_stale_runs_it(
        self, tmp_path: Path, record: Path
    ) -> None:
        rc, ri = self._update(tmp_path, "bbbbbbb")
        assert rc == EXIT_OK
        ri.assert_called_once()

    def test_no_install(self, tmp_path: Path) -> None:
        rc, ri = self._update(tmp_path, "aaaaaaa", no_install=True)
        assert rc == EXIT_OK
        ri.assert_not_called()

    def test_failed_install_fails_the_update(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, _ = self._update(tmp_path, "aaaaaaa", install_ok=False)
        assert rc == EXIT_ERROR
        assert "`ltvm install` failed" in capsys.readouterr().err

    @pytest.mark.usefixtures("state")
    def test_a_full_install_after_a_failed_update(
        self,
        tmp_path: Path,
        record: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """What the failed update says to run records the version, or the
        update would be offered at every command."""
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        build_info = repo / "ltvm_pkg" / "_build_info.py"
        build_info.parent.mkdir()
        # What a failed update puts back.
        build_info.write_text('BUILD_HASH = "aaaaaaa"\n')

        def fake_git(repo_arg: Path, *args: str, check: bool = True) -> Any:
            assert repo_arg == repo
            out = "bbbbbbb\n" if args[:1] == ("rev-parse",) else ""
            return subprocess.CompletedProcess(list(args), 0, out, "")

        def baked() -> str:
            return build_info.read_text().split('BUILD_HASH = "')[1][:7]

        for name in (
            "HostInfo",
            "check_prerequisites",
            "check_kvm",
            "choose_subnet",
            "install_qemu",
            "setup_network",
            "install_scripts",
            "setup_ssh",
            "_install_completion",
        ):
            monkeypatch.setattr(host_setup, name, MagicMock())
        monkeypatch.setattr(host_setup, "is_macos", lambda: False)
        monkeypatch.setattr(host_setup, "REPO_ROOT", repo)
        monkeypatch.setattr(host_setup.os, "geteuid", lambda: 0)
        monkeypatch.setattr(ltvm_cli, "_git", fake_git)
        monkeypatch.setattr(
            "ltvm_pkg.read_baked_version",
            lambda path: f"0.1+{baked()}",
        )
        monkeypatch.setattr(update_check, "_local_hash", baked)
        state = {"pending_update": {"local": "aaaaaaa", "remote": "bbbbbbb"}}

        host_setup.run_setup(steps=["install"])
        assert baked() == "aaaaaaa"
        assert update_check._pending_if_current(state)

        for _ in range(2):
            host_setup.run_setup()
            assert baked() == "bbbbbbb"
        assert update_check._pending_if_current(state) is None
        data = json.loads(record.read_text())
        assert data["version"] == hsv.HOST_SETUP_VERSION
        assert data["ltvm_version"] == "0.1+bbbbbbb"

    @pytest.mark.parametrize("baked", [True, False])
    def test_a_failed_install_is_run_again(
        self, tmp_path: Path, baked: bool
    ) -> None:
        """The second update pulls nothing, and the setup version alone
        does not say that the install failed."""
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        build_info = repo / "ltvm_pkg" / "_build_info.py"
        build_info.parent.mkdir()
        head = "aaaaaaa"
        if baked:
            build_info.write_text(f'BUILD_HASH = "{head}"\n')

        def fake_git(repo_arg: Path, *args: str, check: bool = True) -> Any:
            nonlocal head
            if args[:1] == ("pull",):
                head = "bbbbbbb"
            out = f"{head}\n" if args[:1] == ("rev-parse",) else ""
            rc = 128 if args[:1] == ("describe",) else 0
            return subprocess.CompletedProcess(list(args), rc, out, "")

        def version() -> str:
            if build_info.exists():
                return version_info.read_baked_version(build_info) or ""
            return version_info.version_from(head, "")

        with (
            patch.object(ltvm_cli, "_require_root", return_value=None),
            patch.object(ltvm_cli, "_ltvm_repo_root", return_value=repo),
            patch.object(ltvm_cli, "_current_version", side_effect=version),
            patch.object(ltvm_cli, "_git", side_effect=fake_git),
            patch.object(update_check, "run_install") as ri,
        ):
            ri.side_effect = [False, KeyboardInterrupt, True]
            assert cmd_update(_update_args()) == EXIT_ERROR
            with pytest.raises(KeyboardInterrupt):
                cmd_update(_update_args())
            assert cmd_update(_update_args()) == EXIT_OK
            assert ri.call_count == 3
            assert cmd_update(_update_args()) == EXIT_OK
            assert ri.call_count == 3

    @pytest.mark.parametrize("macos", [False, True])
    @pytest.mark.parametrize("use_json", [False, True])
    def test_a_second_checkout_never_installs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        use_json: bool,
        macos: bool,
    ) -> None:
        """Installing from it would point the installed ltvm at it."""
        monkeypatch.setattr(hsv, "_is_macos", lambda: macos)
        installed = tmp_path / "main" / "ltvm"
        installed.parent.mkdir()
        installed.write_text("# stub\n")
        _launcher(tmp_path, monkeypatch, installed)
        rc, ri = self._update(tmp_path, "aaaaaaa", json=use_json)
        assert rc == EXIT_OK
        ri.assert_not_called()
        cap = capsys.readouterr()
        assert str(installed) in cap.err
        # Install needs root on Linux and refuses it on macOS.
        assert f"{hsv.this_script()} install" in cap.err
        assert (f"sudo {hsv.this_script()} install" in cap.err) is not macos
        if use_json:
            assert json.loads(cap.out)["install"] == "skipped"

    def test_json_keeps_stdout_clean(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, ri = self._update(tmp_path, "aaaaaaa", json=True)
        assert rc == EXIT_OK
        assert ri.call_args.kwargs["stdout"] is sys.stderr
        assert json.loads(capsys.readouterr().out)["install"] == "ran"

    def test_parser_flag(self) -> None:
        from tests.test_version_update import ltvm_script

        args = ltvm_script.build_parser().parse_args(["update", "--no-install"])
        assert args.no_install is True


def _doctor(fix: bool = False) -> tuple[list[str], list[str], int]:
    data = host_checks._look_version("")
    return settled(host_checks._say_version(data), fix, ADVICE)


class TestDoctor:
    def test_current(
        self, record: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        hsv.write_record()
        old, (out,), _ = _doctor()
        assert not old
        assert f"{hsv.HOST_SETUP_VERSION} recorded in {record}" in out

    def test_stale_reports(
        self, record: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """As advice: a VM that the older setup cannot run has an issue
        of its own."""
        (old,), (_, how), _ = _doctor()
        assert old == "host setup is behind this ltvm"
        assert hsv.install_command() in how

    def test_fix_runs_install(
        self, record: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch.object(
            update_check,
            "run_install",
            side_effect=lambda r: hsv.write_record() or True,
        ):
            _, said, failures = _doctor(fix=True)
        assert said[-1] == "  fixed: ran ltvm install" and failures == 0

    def test_fix_that_fails(
        self, record: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch.object(update_check, "run_install", return_value=False):
            _, said, failures = _doctor(fix=True)
        assert said[-1].startswith("  NOT fixed: run ") and failures == 1

    def test_fix_that_says_it_worked_and_did_not(self, record: Path) -> None:
        with patch.object(update_check, "run_install", return_value=True):
            assert _doctor(fix=True)[2] == 1


class TestInstalledCopy:
    def test_wrapper(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _launcher(tmp_path, monkeypatch, tmp_path / "wt" / "ltvm")
        assert hsv.installed_script() == (tmp_path / "wt" / "ltvm").resolve()
        assert not hsv.is_installed_copy()

    def test_symlink(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        link = tmp_path / "ltvm"
        link.symlink_to(hsv.this_script())
        monkeypatch.setattr(hsv, "LAUNCHER", link)
        assert hsv.is_installed_copy()

    def test_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(hsv, "LAUNCHER", tmp_path / "missing")
        assert hsv.installed_script() is None
        assert not hsv.is_installed_copy()

    @pytest.mark.parametrize(
        ("line", "runs", "goes"),
        [
            ("exec '/py 3' '/a b/ltvm' \"$@\"", "/a b/ltvm", True),
            ("exec '/py' '/src/ltvm' --x \"$@\"", "/src/ltvm", False),
            ("exec '/py' '/src/other' \"$@\"", "/src/other", False),
            ('exec /src/ltvm "$@"', None, False),
            ("caf\udce9", None, False),
        ],
    )
    def test_one_reader_of_the_launcher(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        line: str,
        runs: str | None,
        goes: bool,
    ) -> None:
        """Of one that a user changed, ltvm still says which checkout it
        runs, and uninstall leaves it."""
        link = tmp_path / "ltvm"
        link.write_text(f"#!/bin/sh\n{line}\n", errors="surrogateescape")
        monkeypatch.setattr(hsv, "LAUNCHER", link)
        assert hsv.installed_script() == (Path(runs) if runs else None)
        assert host_uninstall._is_ltvm_launcher(link) is goes
        readers = [
            f.name
            for f in Path(hsv.__file__).parent.rglob("*.py")
            if "^exec '" in f.read_text()
        ]
        assert readers == ["host_setup_version.py"]

    def test_it_reads_what_install_writes(self, tmp_path: Path) -> None:
        link = tmp_path / "ltvm"
        link.write_text(host_setup._render_ltvm_launcher("/py", "/src/ltvm"))
        assert hsv.read_launcher(link) == ("/py", "/src/ltvm", ' "$@"')

    def test_doctor_fix_leaves_other_checkout(
        self,
        record: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _launcher(tmp_path, monkeypatch, tmp_path / "main" / "ltvm")
        with patch.object(update_check, "run_install") as ri:
            old, said, failures = _doctor(fix=True)
        ri.assert_not_called()
        assert (old, failures) == ([], 0)
        out = "\n".join(said)
        assert "so doctor leaves it" in out
        assert str(hsv.this_script()) in out

    @pytest.mark.parametrize(("macos", "sudo"), [(False, "sudo "), (True, "")])
    def test_doctor_names_the_command_that_installs_this_one(
        self,
        record: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        macos: bool,
        sudo: str,
    ) -> None:
        """Install needs root on Linux and refuses it on macOS."""
        _launcher(tmp_path, monkeypatch, tmp_path / "main" / "ltvm")
        monkeypatch.setattr(host_checks, "is_macos", lambda: macos)
        out = "\n".join(_doctor()[1])
        assert f"install this one: {sudo}{hsv.this_script()} install)" in out

    def test_no_notice_from_other_checkout(
        self,
        record: Path,
        state: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _launcher(tmp_path, monkeypatch, tmp_path / "main" / "ltvm")
        hsv.maybe_notify()
        assert capsys.readouterr().err == ""


class TestMainNotice:
    def _main(self, argv: list[str], monkeypatch: pytest.MonkeyPatch) -> int:
        import ltvm_pkg.telemetry as tel
        from tests.test_version_update import ltvm_script as ltvm

        monkeypatch.delenv("LTVM_NO_UPDATE", raising=False)
        p = ltvm.build_parser()
        choices = p._subparsers._group_actions[0].choices
        for name in ("list", "update", "install"):
            choices[name].set_defaults(func=lambda a: 0)
        calls: list[int] = []
        with (
            patch.object(ltvm, "build_parser", return_value=p),
            patch.object(sys, "argv", ["ltvm", *argv]),
            patch.object(hsv, "maybe_notify", lambda: calls.append(1)),
            patch.object(tel, "record", lambda a, rc: None),
            patch.object(tel, "maybe_send", lambda: None),
        ):
            assert ltvm.main() == 0
        return len(calls)

    def test_where_it_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._main(["list"], monkeypatch) == 1
        assert self._main(["--no-update", "list"], monkeypatch) == 0
        assert self._main(["update"], monkeypatch) == 0
        assert self._main(["install"], monkeypatch) == 0
