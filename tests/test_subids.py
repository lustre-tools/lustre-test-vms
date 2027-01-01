"""Subordinate id ranges for rootless podman (ltvm_pkg.host_subids)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import host_checks, host_setup, host_subids
from ltvm_pkg.host_subids import missing as real_missing
from tests.settled import settled


@pytest.fixture
def files(tmp_path: Path) -> tuple[Path, Path]:
    uid, gid = tmp_path / "subuid", tmp_path / "subgid"
    uid.write_text("alice:100000:65536\nbob:165536:65536\n")
    gid.write_text("alice:100000:65536\n")
    with (
        patch.object(host_subids, "SUBUID", uid),
        patch.object(host_subids, "SUBGID", gid),
        patch.object(host_subids, "missing", real_missing),
    ):
        yield uid, gid


class TestLookup:
    def test_by_name_or_uid(self, files: tuple[Path, Path]) -> None:
        assert real_missing("alice", 1000) == []
        assert real_missing("bob", 1001) == ["subgid"]
        assert real_missing("carol", 1002) == ["subuid", "subgid"]
        files[0].write_text("1002:300000:65536\n")
        files[1].write_text("1002:300000:65536\n")
        assert real_missing("carol", 1002) == []

    def test_getsubids_sees_ranges_from_elsewhere(
        self, files: tuple[Path, Path]
    ) -> None:
        """sssd or LDAP ranges are not in the files."""
        with patch.object(host_subids, "_getsubids", return_value=True):
            assert real_missing("carol", 1002) == []

    def test_next_free_range_is_aligned_past_every_entry(
        self, files: tuple[Path, Path]
    ) -> None:
        # bob's range ends at 231072, which rounds up to 262144
        assert host_subids.free_start() == 262144
        files[0].write_text("")
        files[1].write_text("")
        assert host_subids.free_start() == 131072  # 100000 rounded up


class TestEnsure:
    def test_adds_only_what_is_missing(self, files: tuple[Path, Path]) -> None:
        run = MagicMock(return_value=subprocess.CompletedProcess([], 0))
        with (
            patch.object(host_subids.subprocess, "run", run),
            patch.object(host_subids.shutil, "which", return_value=None),
        ):
            assert host_subids.ensure("bob", 1001)
        start = host_subids.free_start()
        run.assert_called_once_with(
            ["usermod", "--add-subgids", f"{start}-{start + 65535}", "bob"],
            check=True,
        )

    def test_nothing_to_do(self, files: tuple[Path, Path]) -> None:
        with patch.object(host_subids.subprocess, "run") as run:
            assert not host_subids.ensure("alice", 1000)
        run.assert_not_called()

    def test_podman_migrates_as_the_user(
        self, files: tuple[Path, Path]
    ) -> None:
        run = MagicMock(return_value=subprocess.CompletedProcess([], 0))
        with (
            patch.object(host_subids.subprocess, "run", run),
            patch.object(
                host_subids.shutil,
                "which",
                side_effect=lambda x: f"/usr/bin/{x}",
            ),
        ):
            host_subids.ensure("carol", 1002)
        assert run.call_args_list[-1].args[0] == [
            "/usr/bin/runuser",
            "-u",
            "carol",
            "--",
            "/usr/bin/podman",
            "system",
            "migrate",
        ]

    def test_install_uses_the_sudo_user(
        self, files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SUDO_USER", "carol")
        with (
            patch("pwd.getpwnam", return_value=MagicMock(pw_uid=1002)),
            patch.object(host_subids, "ensure") as ensure,
        ):
            host_setup._setup_subids()
        ensure.assert_called_once_with("carol", 1002)

    def test_install_survives_a_failed_usermod(
        self,
        files: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("SUDO_USER", "carol")
        with (
            patch("pwd.getpwnam", return_value=MagicMock(pw_uid=1002)),
            patch.object(
                host_subids,
                "ensure",
                side_effect=subprocess.CalledProcessError(6, "usermod"),
            ),
            patch.object(host_setup.log, "warning") as warn,
        ):
            host_setup._setup_subids()
        assert "could not give %s subordinate ids" in warn.call_args.args[0]


def test_doctor_reports_a_user_without_a_range(
    files: tuple[Path, Path],
) -> None:
    def doctor(user: str, uid: int) -> tuple[list[str], list[str], int]:
        check = host_checks.CHECKS["subids"]
        with (
            patch.object(host_checks, "is_macos", return_value=False),
            patch.object(host_checks.sys, "platform", "linux"),
            patch("getpass.getuser", return_value=user),
            patch("os.getuid", return_value=uid),
        ):
            return settled(check.say(check.look("192.168.100")))

    (issue,), (how,), _ = doctor("carol", 1002)
    assert "no subuid or subgid range" in issue
    assert "sudo ltvm install" in how
    assert doctor("alice", 1000)[0] == []
