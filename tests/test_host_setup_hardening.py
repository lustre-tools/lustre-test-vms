"""ltvm install must not lie about success or clobber the host's sudo."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import host_setup, qemu_config


class TestSudoersFragment:
    """The fragment used to replace secure_path for every user."""

    def _install(self, tmp_path: Path, current: list[str]) -> str:
        target = tmp_path / "ltvm"
        with (
            patch.object(
                host_setup, "_current_secure_path", return_value=current
            ),
            patch.object(host_setup.subprocess, "run") as run,
        ):
            run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            host_setup._install_sudoers_fragment(target)
        return target.read_text()

    def test_preserves_existing_entries(self, tmp_path: Path) -> None:
        """Ubuntu's secure_path ends in /snap/bin.

        The old hardcoded value dropped it, so `sudo snap install ...`
        started failing with "snap: command not found" after
        `ltvm install`.
        """
        body = self._install(
            tmp_path, ["/usr/sbin", "/usr/bin", "/sbin", "/bin", "/snap/bin"]
        )
        assert "/snap/bin" in body
        assert "/usr/local/bin" in body

    def test_omits_directive_when_nothing_missing(self, tmp_path: Path) -> None:
        """No reason to set secure_path at all when it already works."""
        body = self._install(
            tmp_path,
            [
                "/sbin",
                "/bin",
                "/usr/sbin",
                "/usr/bin",
                "/usr/local/sbin",
                "/usr/local/bin",
            ],
        )
        assert "secure_path" not in body
        assert "LTVM_OWNER_ID" in body

    def test_always_sets_env_keep(self, tmp_path: Path) -> None:
        body = self._install(tmp_path, ["/usr/bin"])
        assert 'env_keep += "LTVM_OWNER_ID LTVM_OWNER_PID' in body
        assert "CLAUDE_CODE_SESSION_ID CLAUDE_PID" in body

    def test_visudo_rejection_leaves_no_file(self, tmp_path: Path) -> None:
        """A parse error in /etc/sudoers.d disables sudo entirely."""
        target = tmp_path / "ltvm"
        with (
            patch.object(
                host_setup, "_current_secure_path", return_value=["/usr/bin"]
            ),
            patch.object(host_setup.subprocess, "run") as run,
        ):
            run.return_value = MagicMock(
                returncode=1, stdout="", stderr="syntax error"
            )
            host_setup._install_sudoers_fragment(target)
        assert not target.exists()
        assert not list(tmp_path.glob(".*.tmp"))


class TestSudoersFragmentRerun:
    """A second install must not be misled by the first one's fragment."""

    ROCKY = "/sbin:/bin:/usr/sbin:/usr/bin"

    def _install(
        self, target: Path, base: str, visudo_rc: int = 0
    ) -> list[str]:
        """Install on a host whose own secure_path is ``base``.

        As in sudo, a secure_path in the fragment overrides the base.
        Returns the path sudo uses afterwards.
        """

        def effective() -> str:
            if target.exists():
                for line in target.read_text().splitlines():
                    if line.startswith("Defaults secure_path="):
                        return line.split("=", 1)[1].strip('"')
            return base

        def fake_run(cmd: list[str], **kw: object) -> MagicMock:
            if cmd[0] == "visudo":
                return MagicMock(returncode=visudo_rc, stdout="", stderr="")
            assert cmd == ["sudo", "-n", "printenv", "PATH"]
            return MagicMock(returncode=0, stdout=effective() + "\n")

        with patch.object(host_setup.subprocess, "run", side_effect=fake_run):
            host_setup._install_sudoers_fragment(target)
        return effective().split(":")

    def test_reinstall_keeps_secure_path(self, tmp_path: Path) -> None:
        target = tmp_path / "ltvm"
        assert "/usr/local/bin" in self._install(target, self.ROCKY)
        first = target.read_text()
        for _ in range(3):
            assert "/usr/local/bin" in self._install(target, self.ROCKY)
            assert target.read_text() == first

    def test_reinstall_follows_the_admins_secure_path(
        self, tmp_path: Path
    ) -> None:
        """Once the host's own path is enough, ours must stop masking it."""
        target = tmp_path / "ltvm"
        self._install(target, self.ROCKY)
        admin = f"{self.ROCKY}:/usr/local/sbin:/usr/local/bin:/opt/site/bin"
        assert self._install(target, admin) == admin.split(":")
        assert "secure_path" not in target.read_text()

    def test_rejected_reinstall_keeps_the_old_fragment(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "ltvm"
        self._install(target, self.ROCKY)
        first = target.read_text()
        self._install(target, self.ROCKY, visudo_rc=1)
        assert target.read_text() == first

    @staticmethod
    def _secure_path(target: Path, user: str) -> str | None:
        """The secure_path sudo takes from the fragment for ``user``."""
        path = None
        for line in target.read_text().splitlines():
            m = re.fullmatch(
                r'Defaults(:ALL,!root)? secure_path="([^"]*)"', line
            )
            if m and not (m[1] and user == "root"):
                path = m[2]
        return path

    def test_a_killed_reinstall_keeps_secure_path(self, tmp_path: Path) -> None:
        """`sudo ltvm install` must still be found to run it again."""
        target = tmp_path / "ltvm"
        self._install(target, self.ROCKY)
        first = target.read_text()

        def killed(cmd: list[str], **kw: object) -> MagicMock:
            if cmd[0] == "visudo":
                return MagicMock(returncode=0, stdout="", stderr="")
            raise KeyboardInterrupt

        with (
            patch.object(host_setup.subprocess, "run", side_effect=killed),
            pytest.raises(KeyboardInterrupt),
        ):
            host_setup._install_sudoers_fragment(target)
        path = self._secure_path(target, "someone")
        assert path is not None and "/usr/local/bin" in path.split(":")
        # The next install works from the host's own path again.
        self._install(target, self.ROCKY)
        assert target.read_text() == first

    @pytest.mark.parametrize("scoped_visudo_rc", [0, 1])
    def test_a_sudo_without_scoped_defaults_keeps_the_line(
        self, tmp_path: Path, scoped_visudo_rc: int
    ) -> None:
        """Whether it refuses the scoped line or applies it to root too,
        the path it reports is ltvm's own, which says nothing."""
        target = tmp_path / "ltvm"
        self._install(target, self.ROCKY)
        first = target.read_text()

        def fake_run(cmd: list[str], **kw: object) -> MagicMock:
            if cmd[0] == "visudo":
                scoped = "Defaults:" in Path(cmd[-1]).read_text()
                rc = scoped_visudo_rc if scoped else 0
                return MagicMock(returncode=rc, stdout="", stderr="")
            path = self._secure_path(target, "someone")
            return MagicMock(returncode=0, stdout=f"{path}\n")

        with patch.object(host_setup.subprocess, "run", side_effect=fake_run):
            host_setup._install_sudoers_fragment(target)
        assert target.read_text() == first


class TestQemuAssetVerification:
    """The archive is unpacked as root, so its digest is pinned in ltvm's
    code: whoever can replace a release asset can replace its .sha256."""

    ASSET = "qemu-1.2.3-el9-x86_64.tar.gz"

    def _fetch(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pins: dict[str, dict[str, str]],
        served: bytes,
    ) -> list[list[str]]:
        """Fetch from a release whose .sha256 always matches its archive."""
        cmds: list[list[str]] = []

        def fake_run(cmd: list[str], **kw: object) -> MagicMock:
            cmds.append(cmd)
            if cmd[0] == "curl":
                out = Path(cmd[cmd.index("-o") + 1])
                if out.name.endswith(".sha256"):
                    digest = hashlib.sha256(served).hexdigest()
                    out.write_text(f"{digest}  {self.ASSET}\n")
                else:
                    out.write_bytes(served)
            return MagicMock(returncode=0)

        monkeypatch.setattr(host_setup, "_run", fake_run)
        monkeypatch.setattr(host_setup, "QEMU_VERSION", "1.2.3")
        monkeypatch.setattr(
            host_setup, "QEMU_LINUX_SHA256", pins, raising=False
        )
        try:
            host_setup._fetch_prebuilt_qemu(self.ASSET, tmp_path)
        finally:
            self.programs = [cmd[0] for cmd in cmds]
        return cmds

    def test_pinned_digest_extracts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pin = hashlib.sha256(b"genuine").hexdigest()
        cmds = self._fetch(
            tmp_path, monkeypatch, {"1.2.3": {self.ASSET: pin}}, b"genuine"
        )
        assert self.programs == ["curl", "tar"]
        assert not any(".sha256" in arg for cmd in cmds for arg in cmd)

    def test_replaced_archive_and_companion_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pin = hashlib.sha256(b"genuine").hexdigest()
        with pytest.raises(RuntimeError, match="Checksum mismatch"):
            self._fetch(
                tmp_path, monkeypatch, {"1.2.3": {self.ASSET: pin}}, b"evil"
            )
        assert "tar" not in self.programs

    @pytest.mark.parametrize(
        ("pins", "problem"),
        [
            ({}, "1.2.3 is not published yet"),
            ({"1.2.2": {ASSET: "0" * 64}}, "1.2.3 is not published yet"),
            (
                {"1.2.3": {"qemu-1.2.3-el8-x86_64.tar.gz": "0" * 64}},
                f"No pinned SHA-256 for {ASSET}",
            ),
        ],
    )
    def test_unpinned_archive_refused(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pins: dict[str, dict[str, str]],
        problem: str,
    ) -> None:
        with pytest.raises(RuntimeError, match=problem):
            self._fetch(tmp_path, monkeypatch, pins, b"anything")
        assert self.programs == []

    def test_the_current_version_is_pinned(self) -> None:
        qemu_config.QEMU_LINUX_SHA256[qemu_config.QEMU_VERSION]

    @pytest.mark.parametrize("version", qemu_config.QEMU_LINUX_SHA256)
    def test_every_packaged_host_is_pinned(
        self, monkeypatch: pytest.MonkeyPatch, version: str
    ) -> None:
        monkeypatch.setattr(qemu_config, "QEMU_VERSION", version)
        pins = qemu_config.QEMU_LINUX_SHA256[version]
        assert set(pins) == {
            qemu_config.linux_asset(distro, arch)
            for distro in qemu_config.LINUX_BUILD_IMAGES
            for arch in ("x86_64", "aarch64")
        }
        for digest in pins.values():
            assert re.fullmatch(r"[0-9a-f]{64}", digest)
        assert len(set(pins.values())) == len(pins)


class TestPrerequisitesReportFailure:
    @pytest.fixture(autouse=True)
    def _no_epel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(host_setup, "_enable_epel", lambda host: None)

    @pytest.fixture(autouse=True)
    def _no_grub_check(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """GRUB's modules are directories on the host, not tools."""
        monkeypatch.setattr(
            host_setup, "_check_grub_modules", lambda host: None
        )

    def _host(self) -> MagicMock:
        h = MagicMock()
        h.pkg_mgr = "dnf"
        return h

    def test_still_missing_after_install_raises(self) -> None:
        """`ltvm install` printed "Install complete." and exited 0 with
        an unreachable mirror; the user found out much later when
        `target fetch` died in _check_zstd()."""

        def which(name: str) -> str | None:
            return None if name == "zstd" else "/usr/bin/" + name

        with (
            patch.object(host_setup.shutil, "which", side_effect=which),
            patch.object(host_setup, "_pkg_install"),
        ):
            with pytest.raises(RuntimeError, match="still missing"):
                host_setup.check_prerequisites(self._host())

    def test_successful_install_does_not_raise(self) -> None:
        state: dict = {}

        def which(name: str) -> str | None:
            if name == "zstd" and not state.get("done"):
                return None
            return "/usr/bin/" + name

        with (
            patch.object(host_setup.shutil, "which", side_effect=which),
            patch.object(host_setup, "_pkg_install") as inst,
        ):
            inst.side_effect = lambda *a, **k: state.update(done=True)
            host_setup.check_prerequisites(self._host())

    def test_optional_tool_missing_only_warns(self) -> None:
        """--host-node works without numactl; install must not fail."""

        def which(name: str) -> str | None:
            return None if name == "numactl" else "/usr/bin/" + name

        with (
            patch.object(host_setup.shutil, "which", side_effect=which),
            patch.object(host_setup, "_pkg_install") as inst,
            patch.object(host_setup, "log") as log,
        ):
            host_setup.check_prerequisites(self._host())
        assert "numactl" in inst.call_args.args
        warned = [c.args[0] % c.args[1:] for c in log.warning.call_args_list]
        assert any("numactl did not install" in w for w in warned)
