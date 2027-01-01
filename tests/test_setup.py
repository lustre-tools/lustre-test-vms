"""Tests for ltvm_pkg/host_setup.py -- host detection, package mapping, SSH."""

from __future__ import annotations

import platform
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg.host_checks import print_verify, verify
from ltvm_pkg.host_setup import (
    SSH_BLOCK_MARKER,
    HostInfo,
    _check_stale_ltvm_launcher,
    _install_ltvm_launcher,
    _ltvm_launcher_needs_write,
    _nat_masquerade_present,
    _network_already_configured,
    _qemu_installed_version,
    _render_ltvm_launcher,
    _translate_pkgs,
    check_kvm,
    check_prerequisites,
    setup_ssh,
)
from tests.host_marks import x86_host  # noqa: F401


@pytest.fixture(autouse=True)
def _no_host_firewall():
    """verify() asks the host's firewall; keep that off the dev host.
    tests/test_host_firewall.py covers the real thing."""
    with patch(
        "ltvm_pkg.host_firewall.status",
        return_value={"active": None, "trusted": True},
    ) as m:
        yield m


@pytest.mark.skipif(
    platform.system() == "Darwin", reason="HostInfo is Linux-only"
)
class TestHostInfo:
    def test_detects_current_host(self) -> None:
        """Should not raise on this machine."""
        info = HostInfo()
        assert info.id != "unknown"
        assert info.pkg_mgr in ("dnf", "apt")
        assert info.pretty_name != "unknown"

    def test_real_os_release_parses(self, tmp_path: Path) -> None:
        """Smoke check: HostInfo() reads the real /etc/os-release on this
        host and produces a non-None id.  The genuinely-missing-file case
        is hard to mock without breaking HostInfo's internal Path usage,
        so we don't cover it here."""
        info = HostInfo()
        assert info.id is not None

    def test_str_representation(self) -> None:
        info = HostInfo()
        s = str(info)
        assert "(" in s  # "(dnf)" or "(apt)"


class TestTranslatePkgs:
    def test_dnf_passthrough(self) -> None:
        host = HostInfo.__new__(HostInfo)
        host.id = "rocky"
        host.version = "9"
        host.pretty_name = "Rocky Linux 9"
        host.pkg_mgr = "dnf"
        result = _translate_pkgs(("glib2-devel", "make"), host)
        assert result == ["glib2-devel", "make"]

    def test_apt_translation(self) -> None:
        """Test package name mapping for apt-based hosts."""
        # Create a mock host with apt
        host = HostInfo.__new__(HostInfo)
        host.id = "ubuntu"
        host.version = "22.04"
        host.pretty_name = "Ubuntu 22.04"
        host.pkg_mgr = "apt"

        result = _translate_pkgs(("glib2-devel", "pixman-devel"), host)
        assert result == ["libglib2.0-dev", "libpixman-1-dev"]

    def test_apt_unknown_pkg_passthrough(self) -> None:
        """Unmapped packages pass through unchanged."""
        host = HostInfo.__new__(HostInfo)
        host.pkg_mgr = "apt"
        result = _translate_pkgs(("curl", "tar"), host)
        assert result == ["curl", "tar"]


class TestSetupSsh:
    """Tests that call the real setup_ssh() against a temp directory."""

    def _call_setup_ssh(
        self, tmp_path: Path, subnet: str = "192.168.100"
    ) -> Path:
        """Run setup_ssh() with /root/.ssh redirected to tmp_path."""
        ssh_dir = tmp_path / ".ssh"
        with patch(
            "ltvm_pkg.host_setup.Path",
            side_effect=lambda p: ssh_dir if p == "/root/.ssh" else Path(p),
        ):
            setup_ssh(subnet)
        return ssh_dir / "config"

    def test_creates_ssh_config(self, tmp_path: Path) -> None:
        config = self._call_setup_ssh(tmp_path)
        text = config.read_text()
        assert SSH_BLOCK_MARKER in text
        assert "StrictHostKeyChecking no" in text
        assert "Host 192.168.100.*" in text
        assert "User root" in text

    def test_marker_format(self) -> None:
        assert SSH_BLOCK_MARKER == "# lustre-test-vms"

    def test_ssh_block_contains_fast_timeouts(self, tmp_path: Path) -> None:
        """SSH config should have aggressive timeouts for VMs."""
        config = self._call_setup_ssh(tmp_path)
        text = config.read_text()
        assert "ServerAliveInterval 5" in text
        assert "ServerAliveCountMax 3" in text
        assert "ConnectTimeout 5" in text

    def test_custom_subnet(self, tmp_path: Path) -> None:
        """Different subnet produces the correct Host pattern."""
        config = self._call_setup_ssh(tmp_path, subnet="10.0.0")
        text = config.read_text()
        assert "Host 10.0.0.*" in text

    def test_idempotent(self, tmp_path: Path) -> None:
        """Calling setup_ssh twice does not duplicate the block."""
        self._call_setup_ssh(tmp_path)
        config = self._call_setup_ssh(tmp_path)
        text = config.read_text()
        assert text.count(SSH_BLOCK_MARKER) == 1

    def test_subnet_change_replaces_block(self, tmp_path: Path) -> None:
        """Changing subnet replaces the old block."""
        self._call_setup_ssh(tmp_path, subnet="192.168.100")
        config = self._call_setup_ssh(tmp_path, subnet="10.0.0")
        text = config.read_text()
        assert "Host 10.0.0.*" in text
        assert "192.168.100" not in text
        assert text.count(SSH_BLOCK_MARKER) == 1


# ------------------------------------------------------------------
# TestHostInfoNoPkgMgr
# ------------------------------------------------------------------


@pytest.mark.skipif(
    platform.system() == "Darwin", reason="HostInfo is Linux-only"
)
class TestHostInfoNoPkgMgr:
    def test_raises_when_no_package_manager(self) -> None:
        """RuntimeError raised when neither dnf nor apt-get found."""
        with patch("shutil.which", return_value=None):
            with pytest.raises(RuntimeError, match="package manager"):
                HostInfo()


# ------------------------------------------------------------------
# TestNetworkAlreadyConfigured
# ------------------------------------------------------------------


class TestNetworkAlreadyConfigured:
    """The detection short-circuit must respect a working pre-existing
    setup that ltvm did not make, so a hand-rolled dnsmasq serving fcbr0
    is not stomped on by `ltvm install`."""

    @pytest.fixture(autouse=True)
    def _no_ltvm_layout(self, tmp_path: Path):
        with (
            patch(
                "ltvm_pkg.host_setup.LTVM_DNSMASQ_UNIT_PATH",
                tmp_path / "absent.service",
            ),
            patch(
                "ltvm_pkg.host_setup.LEGACY_DNSMASQ_CONF",
                tmp_path / "absent.conf",
            ),
        ):
            yield

    def _mock_run_quiet(self, ip_returncode, ip_stdout, dnsmasq_returncode):
        def side(cmd, **kw):
            r = MagicMock()
            if "ip" in cmd:
                r.returncode = ip_returncode
                r.stdout = ip_stdout
            elif "systemctl" in cmd:
                r.returncode = dnsmasq_returncode
                r.stdout = ""
            return r

        return side

    def test_bridge_missing_returns_false(self) -> None:
        """No fcbr0 -> we should configure."""
        with patch(
            "ltvm_pkg.host_setup._run_quiet",
            side_effect=self._mock_run_quiet(
                ip_returncode=1, ip_stdout="", dnsmasq_returncode=0
            ),
        ):
            assert _network_already_configured("192.168.100") is False

    def test_bridge_wrong_subnet_returns_false(self) -> None:
        """fcbr0 exists but with a different address -> still configure
        (we will need to reconcile)."""
        with patch(
            "ltvm_pkg.host_setup._run_quiet",
            side_effect=self._mock_run_quiet(
                ip_returncode=0,
                ip_stdout="    inet 10.0.0.1/24 scope global fcbr0\n",
                dnsmasq_returncode=0,
            ),
        ):
            assert _network_already_configured("192.168.100") is False

    def test_dnsmasq_inactive_returns_false(self) -> None:
        """Bridge exists with the right address but dnsmasq isn't running
        -> still need to configure."""
        with patch(
            "ltvm_pkg.host_setup._run_quiet",
            side_effect=self._mock_run_quiet(
                ip_returncode=0,
                ip_stdout="    inet 192.168.100.1/24 scope global fcbr0\n",
                dnsmasq_returncode=3,  # inactive
            ),
        ):
            assert _network_already_configured("192.168.100") is False

    def test_both_present_returns_true(self) -> None:
        """The happy short-circuit case."""
        with patch(
            "ltvm_pkg.host_setup._run_quiet",
            side_effect=self._mock_run_quiet(
                ip_returncode=0,
                ip_stdout="    inet 192.168.100.1/24 scope global fcbr0\n",
                dnsmasq_returncode=0,
            ),
        ):
            assert _network_already_configured("192.168.100") is True

    @pytest.mark.parametrize(
        "ours", ["LTVM_DNSMASQ_UNIT_PATH", "LEGACY_DNSMASQ_CONF"]
    )
    def test_ltvm_layout_is_not_hand_rolled(
        self, tmp_path: Path, ours: str
    ) -> None:
        """ltvm's own unit, or an older ltvm's drop-in, is ltvm's to
        update -- above all the drop-in, which must be migrated."""
        mine = tmp_path / "mine"
        mine.write_text("")
        with (
            patch(f"ltvm_pkg.host_setup.{ours}", mine),
            patch(
                "ltvm_pkg.host_setup._run_quiet",
                side_effect=self._mock_run_quiet(
                    ip_returncode=0,
                    ip_stdout="    inet 192.168.100.1/24 scope global fcbr0\n",
                    dnsmasq_returncode=0,
                ),
            ),
        ):
            assert _network_already_configured("192.168.100") is False


# ------------------------------------------------------------------
# TestCheckPrerequisites
# ------------------------------------------------------------------


class TestCheckPrerequisites:
    @pytest.fixture(autouse=True)
    def _no_grub_check(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """GRUB's EFI modules are a directory on the host, not a tool."""
        import ltvm_pkg.host_setup as hs

        monkeypatch.setattr(hs, "_check_grub_modules", lambda host: None)

    @pytest.fixture(autouse=True)
    def _no_epel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import ltvm_pkg.host_setup as hs

        monkeypatch.setattr(hs, "_enable_epel", lambda host: None)

    def _make_host(self, pkg_mgr: str) -> HostInfo:
        host = HostInfo.__new__(HostInfo)
        host.id = "rocky"
        host.version = "9"
        host.pretty_name = "Rocky Linux 9"
        host.pkg_mgr = pkg_mgr
        return host

    def test_no_missing_no_install(self) -> None:
        """When all cmds present, _pkg_install is not called."""
        host = self._make_host("dnf")
        with patch("shutil.which", return_value="/usr/bin/cmd"):
            with patch("ltvm_pkg.host_setup._pkg_install") as mock_install:
                check_prerequisites(host)
        mock_install.assert_not_called()

    @staticmethod
    def _which_installed_after(missing: set[str], state: dict) -> Any:
        """shutil.which stub where a successful install makes cmds appear.

        check_prerequisites now re-checks after installing, so a stub
        that reports a command missing forever describes a *failed*
        install (which correctly raises).  Flip `state["installed"]`
        from the _pkg_install mock to model the success path.
        """

        def _which(cmd: str) -> str | None:
            if cmd in missing and not state.get("installed"):
                return None
            return f"/usr/bin/{cmd}"

        return _which

    def test_missing_cmds_calls_install(self) -> None:
        """Missing cmds trigger _pkg_install with the right packages."""
        host = self._make_host("dnf")
        state: dict = {}

        with patch(
            "shutil.which",
            side_effect=self._which_installed_after({"curl", "tar"}, state),
        ):
            with patch("ltvm_pkg.host_setup._pkg_install") as mock_install:
                mock_install.side_effect = lambda *a, **k: state.update(
                    installed=True
                )
                check_prerequisites(host)

        # Should be called once with the two missing packages
        mock_install.assert_called_once()
        args = mock_install.call_args[0]
        assert args[0] is host
        assert "curl" in args
        assert "tar" in args

    @pytest.mark.parametrize("pkg_mgr", ["dnf", "apt"])
    def test_epel_before_the_install_on_dnf(self, pkg_mgr: str) -> None:
        """fakeroot is only in EPEL, so EPEL comes first on EL."""
        host = self._make_host(pkg_mgr)
        state: dict = {}
        calls = MagicMock()
        calls.install.side_effect = lambda *a, **k: state.update(installed=True)
        with (
            patch(
                "shutil.which",
                side_effect=self._which_installed_after({"fakeroot"}, state),
            ),
            patch("ltvm_pkg.host_setup._enable_epel", calls.epel),
            patch("ltvm_pkg.host_setup._pkg_install", calls.install),
        ):
            check_prerequisites(host)
        names = [c[0] for c in calls.mock_calls]
        if pkg_mgr == "dnf":
            assert names == ["epel", "install"]
        else:
            assert names == ["install"]

    def test_no_epel_when_nothing_is_missing(self) -> None:
        host = self._make_host("dnf")
        with (
            patch("shutil.which", return_value="/usr/bin/cmd"),
            patch("ltvm_pkg.host_setup._enable_epel") as epel,
            patch("ltvm_pkg.host_setup._pkg_install"),
        ):
            check_prerequisites(host)
        epel.assert_not_called()

    def test_iproute_pkg_name_dnf(self) -> None:
        """dnf host uses 'iproute' for the 'ip' command."""
        host = self._make_host("dnf")

        state: dict = {}

        with patch(
            "shutil.which",
            side_effect=self._which_installed_after({"ip"}, state),
        ):
            with patch("ltvm_pkg.host_setup._pkg_install") as mock_install:
                mock_install.side_effect = lambda *a, **k: state.update(
                    installed=True
                )
                check_prerequisites(host)

        args = mock_install.call_args[0]
        assert "iproute" in args
        assert "iproute2" not in args

    def test_iproute2_pkg_name_apt(self) -> None:
        """apt host uses 'iproute2' for the 'ip' command."""
        host = self._make_host("apt")

        state: dict = {}

        with patch(
            "shutil.which",
            side_effect=self._which_installed_after({"ip"}, state),
        ):
            with patch("ltvm_pkg.host_setup._pkg_install") as mock_install:
                mock_install.side_effect = lambda *a, **k: state.update(
                    installed=True
                )
                check_prerequisites(host)

        args = mock_install.call_args[0]
        assert "iproute2" in args
        assert "iproute" not in args

    def test_podman_missing_no_exception(self) -> None:
        """Missing podman only logs a warning -- no exception raised."""
        host = self._make_host("dnf")

        def _which(cmd: str) -> str | None:
            if cmd == "podman":
                return None
            return f"/usr/bin/{cmd}"

        # Should not raise
        with patch("shutil.which", side_effect=_which):
            with patch("ltvm_pkg.host_setup._pkg_install"):
                check_prerequisites(host)


# ------------------------------------------------------------------
# TestCheckKvm
# ------------------------------------------------------------------


class TestCheckKvm:
    def test_kvm_exists_returns_true(self) -> None:
        """Returns True when /dev/kvm is present."""
        with patch("ltvm_pkg.host_setup.Path") as mock_path_cls:
            mock_kvm = MagicMock()
            mock_kvm.exists.return_value = True
            mock_path_cls.return_value = mock_kvm
            result = check_kvm()
        assert result is True

    def test_kvm_missing_require_true_raises(self) -> None:
        """Raises RuntimeError when /dev/kvm absent and require=True."""
        with patch("ltvm_pkg.host_setup.Path") as mock_path_cls:
            mock_kvm = MagicMock()
            mock_kvm.exists.return_value = False
            mock_path_cls.return_value = mock_kvm
            with pytest.raises(RuntimeError, match="/dev/kvm"):
                check_kvm(require=True)

    def test_kvm_missing_require_false_returns_false(self) -> None:
        """Returns False without raising when require=False."""
        with patch("ltvm_pkg.host_setup.Path") as mock_path_cls:
            mock_kvm = MagicMock()
            mock_kvm.exists.return_value = False
            mock_path_cls.return_value = mock_kvm
            result = check_kvm(require=False)
        assert result is False


# ------------------------------------------------------------------
# TestQemuInstalledVersion
# ------------------------------------------------------------------


class TestQemuInstalledVersion:
    def test_qemu_binary_missing_returns_none(self, tmp_path: Path) -> None:
        """Returns None when the qemu binary does not exist."""
        fake_prefix = tmp_path / "qemu"
        # Do NOT create the binary -- it should not exist.
        with patch("ltvm_pkg.host_setup.QEMU_PREFIX", fake_prefix):
            result = _qemu_installed_version()
        assert result is None

    def test_qemu_version_parsed(self, tmp_path: Path) -> None:
        """Returns version string when output contains 'version X.Y.Z'."""
        fake_bin = tmp_path / "bin" / "qemu-system-x86_64"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.touch()

        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="QEMU emulator version 9.2.2\n"
        )
        with patch("ltvm_pkg.host_setup.QEMU_PREFIX", tmp_path):
            with patch(
                "ltvm_pkg.host_setup._run_quiet", return_value=completed
            ):
                result = _qemu_installed_version()
        assert result == "9.2.2"

    def test_qemu_no_version_in_output(self, tmp_path: Path) -> None:
        """Returns 'unknown' when output has no recognisable version."""
        fake_bin = tmp_path / "bin" / "qemu-system-x86_64"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.touch()

        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="something completely different\n"
        )
        with patch("ltvm_pkg.host_setup.QEMU_PREFIX", tmp_path):
            with patch(
                "ltvm_pkg.host_setup._run_quiet", return_value=completed
            ):
                result = _qemu_installed_version()
        assert result == "unknown"

    def test_qemu_exception_returns_none(self, tmp_path: Path) -> None:
        """Returns None when running the binary raises an exception."""
        fake_bin = tmp_path / "bin" / "qemu-system-x86_64"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.touch()

        with patch("ltvm_pkg.host_setup.QEMU_PREFIX", tmp_path):
            with patch(
                "ltvm_pkg.host_setup._run_quiet", side_effect=OSError("oops")
            ):
                result = _qemu_installed_version()
        assert result is None


# ------------------------------------------------------------------
# TestVerify
# ------------------------------------------------------------------


def _mock_completed(returncode: int = 0, stdout: str = "") -> MagicMock:
    r = MagicMock(spec=subprocess.CompletedProcess)
    r.returncode = returncode
    r.stdout = stdout
    return r


@pytest.fixture
def linux_checks(
    real_host_checks: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checks that ask the tools these tests replace, on Linux."""
    real_host_checks(
        "qemu", "kvm", "bridge", "dnsmasq", "nat", "ssh", "ltvm", "podman"
    )
    monkeypatch.setattr("ltvm_pkg.host_checks.is_macos", lambda: False)


@pytest.mark.usefixtures("linux_checks")
class TestVerify:
    def _patch_all_ok(self) -> dict:
        """Return a dict of patch kwargs representing a fully healthy host."""
        return {
            "ltvm_pkg.host_setup._qemu_installed_version": "9.2.2",
            # /dev/kvm exists
            # bridge ip cmd succeeds with an inet address
            # dnsmasq is active
            # scripts are in PATH
            # podman is present
            # SSH config exists and has SSH_BLOCK_MARKER
        }

    def test_all_ok(self) -> None:
        """all_ok=True when every component is healthy."""
        ssh_mock = MagicMock()
        ssh_mock.exists.return_value = True
        ssh_mock.read_text.return_value = f"{SSH_BLOCK_MARKER}\n"

        def _run_quiet_side(cmd: list, **kw: object) -> MagicMock:
            # ip addr show fcbr0
            if "fcbr0" in cmd:
                return _mock_completed(0, "inet 192.168.100.1/24")
            # systemctl is-active dnsmasq
            if "dnsmasq" in cmd:
                return _mock_completed(0)
            # podman --version
            if "podman" in cmd:
                return _mock_completed(0, "podman version 4.9.0")
            # iptables -t nat -S POSTROUTING
            if "iptables" in cmd:
                return _mock_completed(
                    0,
                    "-P POSTROUTING ACCEPT\n"
                    "-A POSTROUTING -s 192.168.100.0/24 -o eth0 "
                    "-j MASQUERADE\n",
                )
            return _mock_completed(0)

        with (
            patch(
                "ltvm_pkg.host_setup._qemu_installed_version",
                return_value="9.2.2",
            ),
            patch(
                "ltvm_pkg.host_checks.Path",
                side_effect=lambda p: (
                    ssh_mock
                    if p == "/root/.ssh/config"
                    else MagicMock(exists=MagicMock(return_value=True))
                ),
            ),
            patch(
                "ltvm_pkg.host_setup._run_quiet", side_effect=_run_quiet_side
            ),
            patch(
                "shutil.which",
                side_effect=lambda cmd: f"/usr/bin/{cmd}",
            ),
            patch(
                "ltvm_pkg.host_setup.socket_vmnet_path",
                return_value=Path(
                    "/opt/homebrew/opt/socket_vmnet/bin/socket_vmnet"
                ),
            ),
        ):
            result = verify()

        assert result["all_ok"] is True
        assert result["qemu"]["installed"] is True
        assert result["qemu"]["version"] == "9.2.2"
        assert result["kvm"]["available"] is True
        assert result["bridge"]["up"] is True
        assert result["dnsmasq"]["running"] is True
        assert result["ltvm"]["installed"] is True
        assert result["podman"]["installed"] is True
        assert result["ssh"]["configured"] is True

    def test_qemu_missing(self) -> None:
        """all_ok=False and qemu.installed=False when QEMU absent."""
        ssh_mock = MagicMock()
        ssh_mock.exists.return_value = True
        ssh_mock.read_text.return_value = f"{SSH_BLOCK_MARKER}\n"

        def _run_quiet_side(cmd: list, **kw: object) -> MagicMock:
            if "fcbr0" in cmd:
                return _mock_completed(0, "inet 192.168.100.1/24")
            if "dnsmasq" in cmd:
                return _mock_completed(0)
            if "podman" in cmd:
                return _mock_completed(0, "podman version 4.9.0")
            return _mock_completed(0)

        with (
            patch(
                "ltvm_pkg.host_setup._qemu_installed_version", return_value=None
            ),
            patch(
                "ltvm_pkg.host_checks.Path",
                side_effect=lambda p: (
                    ssh_mock
                    if p == "/root/.ssh/config"
                    else MagicMock(exists=MagicMock(return_value=True))
                ),
            ),
            patch(
                "ltvm_pkg.host_setup._run_quiet", side_effect=_run_quiet_side
            ),
            patch("shutil.which", side_effect=lambda cmd: f"/usr/bin/{cmd}"),
        ):
            result = verify()

        assert result["qemu"]["installed"] is False
        assert result["all_ok"] is False

    def test_kvm_missing(self) -> None:
        """all_ok=False when /dev/kvm is absent."""
        ssh_mock = MagicMock()
        ssh_mock.exists.return_value = True
        ssh_mock.read_text.return_value = f"{SSH_BLOCK_MARKER}\n"

        def _path_side(p: str) -> MagicMock:
            m = MagicMock()
            if p == "/root/.ssh/config":
                return ssh_mock
            if p == "/dev/kvm":
                m.exists.return_value = False
                return m
            m.exists.return_value = True
            return m

        def _run_quiet_side(cmd: list, **kw: object) -> MagicMock:
            if "fcbr0" in cmd:
                return _mock_completed(0, "inet 192.168.100.1/24")
            if "dnsmasq" in cmd:
                return _mock_completed(0)
            if "podman" in cmd:
                return _mock_completed(0, "podman version 4.9.0")
            return _mock_completed(0)

        with (
            patch(
                "ltvm_pkg.host_setup._qemu_installed_version",
                return_value="9.2.2",
            ),
            patch("ltvm_pkg.host_checks.Path", side_effect=_path_side),
            patch(
                "ltvm_pkg.host_setup._run_quiet", side_effect=_run_quiet_side
            ),
            patch("shutil.which", side_effect=lambda cmd: f"/usr/bin/{cmd}"),
        ):
            result = verify()

        assert result["kvm"]["available"] is False
        assert result["all_ok"] is False

    def test_result_structure(self) -> None:
        """Result dict contains all expected keys."""
        ssh_mock = MagicMock()
        ssh_mock.exists.return_value = False
        ssh_mock.read_text.return_value = ""

        def _run_quiet_side(cmd: list, **kw: object) -> MagicMock:
            return _mock_completed(1)

        with (
            patch(
                "ltvm_pkg.host_setup._qemu_installed_version", return_value=None
            ),
            patch(
                "ltvm_pkg.host_checks.Path",
                side_effect=lambda p: (
                    ssh_mock
                    if p == "/root/.ssh/config"
                    else MagicMock(exists=MagicMock(return_value=False))
                ),
            ),
            patch(
                "ltvm_pkg.host_setup._run_quiet", side_effect=_run_quiet_side
            ),
            patch("shutil.which", return_value=None),
        ):
            result = verify()

        for key in (
            "qemu",
            "kvm",
            "bridge",
            "dnsmasq",
            "ltvm",
            "podman",
            "ssh",
            "all_ok",
        ):
            assert key in result, f"Missing key: {key}"


# ------------------------------------------------------------------
# TestPrintVerify
# ------------------------------------------------------------------


def _all_ok_result() -> dict:
    return {
        "qemu": {"installed": True, "version": "9.2.2", "path": "/opt/qemu"},
        "qemu_aarch64": {"installed": False, "version": None},
        "kvm": {"available": True},
        "bridge": {"up": True, "address": "192.168.100.1/24"},
        "dnsmasq": {"running": True},
        "nat": {"masquerade": True, "subnet": "192.168.100"},
        "ltvm": {"installed": True, "path": "/usr/local/bin/ltvm"},
        "podman": {"installed": True, "version": "4.9.0"},
        "ssh": {"configured": True},
        "all_ok": True,
    }


def _failing_result() -> dict:
    r = _all_ok_result()
    r["qemu"]["installed"] = False
    r["qemu"]["version"] = None
    r["kvm"]["available"] = False
    r["all_ok"] = False
    return r


@pytest.mark.usefixtures("x86_host")
class TestPrintVerify:
    def test_all_ok_message(self, capsys: pytest.CaptureFixture) -> None:
        """Prints 'All checks passed.' when all_ok=True."""
        print_verify(_all_ok_result())
        captured = capsys.readouterr()
        assert "All checks passed." in captured.out

    def test_some_failing_message(self, capsys: pytest.CaptureFixture) -> None:
        """Prints failure summary when all_ok=False."""
        print_verify(_failing_result())
        captured = capsys.readouterr()
        assert "Some checks failed" in captured.out

    def test_qemu_installed_prints_version_and_path(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        """When QEMU is installed, prints its version and path."""
        print_verify(_all_ok_result())
        captured = capsys.readouterr()
        assert "9.2.2" in captured.out
        assert "/opt/qemu" in captured.out

    def test_qemu_missing_prints_warning(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        """When QEMU is missing, prints 'WARNING: QEMU x86_64: not installed'."""
        result = _all_ok_result()
        result["qemu"]["installed"] = False
        result["qemu"]["version"] = None
        result["all_ok"] = False
        print_verify(result)
        captured = capsys.readouterr()
        assert "WARNING: QEMU x86_64: not installed" in captured.out

    def test_kvm_missing_prints_warning(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        """KVM absent produces a warning line."""
        result = _all_ok_result()
        result["kvm"]["available"] = False
        result["all_ok"] = False
        print_verify(result)
        captured = capsys.readouterr()
        assert "WARNING" in captured.out
        assert "kvm" in captured.out.lower()


# ------------------------------------------------------------------
# TestInstallPodmanMacos
# ------------------------------------------------------------------


class TestInstallPodmanMacos:
    """Covers the install_podman_macos branches on macOS.

    Uses mocks for brew + podman so no real binaries are invoked, and
    stubs the containers.conf.d provider pin so nothing touches ~/.config.
    """

    def _completed(
        self, returncode: int = 0, stdout: str = ""
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout=stdout, stderr=""
        )

    def test_podman_not_installed_and_no_machine(self) -> None:
        """brew install podman; then init + start (no existing machine)."""
        from ltvm_pkg.host_setup import install_podman_macos

        which_calls: list[str] = []

        def which(cmd: str) -> str | None:
            which_calls.append(cmd)
            if cmd == "podman":
                return (
                    None
                    if len(which_calls) == 1
                    else "/opt/homebrew/bin/podman"
                )
            if cmd == "brew":
                return "/opt/homebrew/bin/brew"
            return None

        run_calls: list[list[str]] = []

        def fake_run(cmd, **kw):
            run_calls.append(list(cmd))
            if "machine" in cmd and "list" in cmd:
                return self._completed(0, "[]")
            return self._completed(0, "")

        with (
            patch("ltvm_pkg.host_setup.shutil.which", side_effect=which),
            patch("ltvm_pkg.host_setup._pin_podman_provider_applehv"),
            patch(
                "ltvm_pkg.host_setup._run",
                side_effect=lambda c, **kw: fake_run(c, **kw),
            ),
            patch(
                "ltvm_pkg.host_setup.subprocess.run",
                side_effect=lambda c, **kw: fake_run(c, **kw),
            ),
        ):
            started = install_podman_macos()

        assert started is True
        assert any("brew" in c[0] and "install" in c for c in run_calls)
        assert any("machine" in c and "init" in c for c in run_calls)
        assert any("machine" in c and "start" in c for c in run_calls)

    def test_podman_installed_no_machine(self) -> None:
        """podman present, no machine defined: init + start."""
        from ltvm_pkg.host_setup import install_podman_macos

        run_calls: list[list[str]] = []

        def fake_run(cmd, **kw):
            run_calls.append(list(cmd))
            if "machine" in cmd and "list" in cmd:
                return self._completed(0, "[]")
            return self._completed(0, "")

        with (
            patch(
                "ltvm_pkg.host_setup.shutil.which",
                return_value="/opt/homebrew/bin/podman",
            ),
            patch("ltvm_pkg.host_setup._pin_podman_provider_applehv"),
            patch(
                "ltvm_pkg.host_setup._run",
                side_effect=lambda c, **kw: fake_run(c, **kw),
            ),
            patch(
                "ltvm_pkg.host_setup.subprocess.run",
                side_effect=lambda c, **kw: fake_run(c, **kw),
            ),
        ):
            started = install_podman_macos()

        assert started is True
        assert not any("brew" in c[0] and "install" in c for c in run_calls)
        assert any("machine" in c and "init" in c for c in run_calls)
        assert any("machine" in c and "start" in c for c in run_calls)

    def test_podman_installed_machine_stopped(self) -> None:
        """Machine exists but not running: start it (no init)."""
        from ltvm_pkg.host_setup import install_podman_macos

        run_calls: list[list[str]] = []

        def fake_run(cmd, **kw):
            run_calls.append(list(cmd))
            if "machine" in cmd and "list" in cmd:
                return self._completed(
                    0,
                    '[{"Name": "podman-machine-default", "Running": false}]',
                )
            return self._completed(0, "")

        with (
            patch(
                "ltvm_pkg.host_setup.shutil.which",
                return_value="/opt/homebrew/bin/podman",
            ),
            patch("ltvm_pkg.host_setup._pin_podman_provider_applehv"),
            patch(
                "ltvm_pkg.host_setup._run",
                side_effect=lambda c, **kw: fake_run(c, **kw),
            ),
            patch(
                "ltvm_pkg.host_setup.subprocess.run",
                side_effect=lambda c, **kw: fake_run(c, **kw),
            ),
        ):
            started = install_podman_macos()

        assert started is True
        assert not any("machine" in c and "init" in c for c in run_calls)
        assert any("machine" in c and "start" in c for c in run_calls)

    def test_podman_installed_machine_running(self) -> None:
        """Already running: no init, no start, returns False."""
        from ltvm_pkg.host_setup import install_podman_macos

        run_calls: list[list[str]] = []

        def fake_run(cmd, **kw):
            run_calls.append(list(cmd))
            if "machine" in cmd and "list" in cmd:
                return self._completed(
                    0,
                    '[{"Name": "podman-machine-default", "Running": true}]',
                )
            return self._completed(0, "")

        with (
            patch(
                "ltvm_pkg.host_setup.shutil.which",
                return_value="/opt/homebrew/bin/podman",
            ),
            patch("ltvm_pkg.host_setup._pin_podman_provider_applehv"),
            patch(
                "ltvm_pkg.host_setup._run",
                side_effect=lambda c, **kw: fake_run(c, **kw),
            ),
            patch(
                "ltvm_pkg.host_setup.subprocess.run",
                side_effect=lambda c, **kw: fake_run(c, **kw),
            ),
        ):
            started = install_podman_macos()

        assert started is False
        assert not any("machine" in c and "init" in c for c in run_calls)
        assert not any("machine" in c and "start" in c for c in run_calls)

    def test_libkrun_machine_recreated(self) -> None:
        """A lone libkrun machine is retired and rebuilt on applehv."""
        from ltvm_pkg.host_setup import install_podman_macos

        run_calls: list[list[str]] = []

        def fake_run(cmd, **kw):
            run_calls.append(list(cmd))
            if "machine" in cmd and "list" in cmd:
                return self._completed(
                    0,
                    '[{"Name": "podman-machine-default",'
                    ' "VMType": "libkrun", "Running": false}]',
                )
            return self._completed(0, "")

        with (
            patch("ltvm_pkg.host_setup._pin_podman_provider_applehv"),
            patch(
                "ltvm_pkg.host_setup.shutil.which",
                return_value="/opt/homebrew/bin/podman",
            ),
            patch(
                "ltvm_pkg.host_setup._run",
                side_effect=lambda c, **kw: fake_run(c, **kw),
            ),
            patch(
                "ltvm_pkg.host_setup.subprocess.run",
                side_effect=lambda c, **kw: fake_run(c, **kw),
            ),
        ):
            started = install_podman_macos()

        assert started is True
        # Retire the libkrun machine, then init + start applehv.
        assert any("machine" in c and "rm" in c for c in run_calls)
        assert any("machine" in c and "init" in c for c in run_calls)
        assert any("machine" in c and "start" in c for c in run_calls)

    def test_applehv_present_keeps_libkrun(self) -> None:
        """A usable applehv machine is used; a libkrun one is left alone."""
        from ltvm_pkg.host_setup import install_podman_macos

        run_calls: list[list[str]] = []

        def fake_run(cmd, **kw):
            run_calls.append(list(cmd))
            if "machine" in cmd and "list" in cmd:
                return self._completed(
                    0,
                    '[{"Name": "podman-machine-default",'
                    ' "VMType": "applehv", "Running": true},'
                    ' {"Name": "krun", "VMType": "libkrun",'
                    ' "Running": false}]',
                )
            return self._completed(0, "")

        with (
            patch("ltvm_pkg.host_setup._pin_podman_provider_applehv"),
            patch(
                "ltvm_pkg.host_setup.shutil.which",
                return_value="/opt/homebrew/bin/podman",
            ),
            patch(
                "ltvm_pkg.host_setup._run",
                side_effect=lambda c, **kw: fake_run(c, **kw),
            ),
            patch(
                "ltvm_pkg.host_setup.subprocess.run",
                side_effect=lambda c, **kw: fake_run(c, **kw),
            ),
        ):
            started = install_podman_macos()

        assert started is False  # applehv default already running
        assert not any("rm" in c for c in run_calls)
        assert not any("machine" in c and "init" in c for c in run_calls)

    def test_no_brew_raises(self) -> None:
        """If podman missing and Homebrew also missing: RuntimeError."""
        from ltvm_pkg.host_setup import install_podman_macos

        with (
            patch("ltvm_pkg.host_setup.shutil.which", return_value=None),
        ):
            with pytest.raises(RuntimeError, match="Homebrew not found"):
                install_podman_macos()


# ------------------------------------------------------------------
# TestShouldStopPodmanMachineMacos
# ------------------------------------------------------------------


class TestShouldStopPodmanMachineMacos:
    """The auto-stop heuristic: stop when no non-ltvm containers running."""

    def _completed(
        self, returncode: int = 0, stdout: str = ""
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout=stdout, stderr=""
        )

    def test_no_containers_running_returns_true(self) -> None:
        from ltvm_pkg.host_setup import should_stop_podman_machine_macos

        with patch(
            "ltvm_pkg.host_setup.subprocess.run",
            return_value=self._completed(0, "[]"),
        ):
            assert should_stop_podman_machine_macos() is True

    def test_all_ltvm_build_images_returns_true(self) -> None:
        from ltvm_pkg.host_setup import should_stop_podman_machine_macos

        stdout = (
            '[{"Image": "localhost/ltvm-build-rocky9:latest"},'
            ' {"Image": "ltvm-build-rocky10"}]'
        )
        with patch(
            "ltvm_pkg.host_setup.subprocess.run",
            return_value=self._completed(0, stdout),
        ):
            assert should_stop_podman_machine_macos() is True

    def test_mix_with_non_ltvm_returns_false(self) -> None:
        from ltvm_pkg.host_setup import should_stop_podman_machine_macos

        stdout = (
            '[{"Image": "ltvm-build-rocky9"},'
            ' {"Image": "docker.io/library/postgres:15"}]'
        )
        with patch(
            "ltvm_pkg.host_setup.subprocess.run",
            return_value=self._completed(0, stdout),
        ):
            assert should_stop_podman_machine_macos() is False

    def test_non_ltvm_only_returns_false(self) -> None:
        from ltvm_pkg.host_setup import should_stop_podman_machine_macos

        stdout = '[{"Image": "docker.io/library/nginx:latest"}]'
        with patch(
            "ltvm_pkg.host_setup.subprocess.run",
            return_value=self._completed(0, stdout),
        ):
            assert should_stop_podman_machine_macos() is False

    def test_podman_ps_fails_returns_false(self) -> None:
        """Don't stop if we can't tell what's running."""
        from ltvm_pkg.host_setup import should_stop_podman_machine_macos

        with patch(
            "ltvm_pkg.host_setup.subprocess.run",
            return_value=self._completed(1, ""),
        ):
            assert should_stop_podman_machine_macos() is False

    def test_podman_ps_raises_returns_false(self) -> None:
        from ltvm_pkg.host_setup import should_stop_podman_machine_macos

        with patch(
            "ltvm_pkg.host_setup.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="podman", timeout=10),
        ):
            assert should_stop_podman_machine_macos() is False

    def test_malformed_json_returns_false(self) -> None:
        from ltvm_pkg.host_setup import should_stop_podman_machine_macos

        with patch(
            "ltvm_pkg.host_setup.subprocess.run",
            return_value=self._completed(0, "not json"),
        ):
            assert should_stop_podman_machine_macos() is False


# ------------------------------------------------------------------
# TestLtvmLauncher
# ------------------------------------------------------------------


class TestRenderLtvmLauncher:
    def test_contains_shebang(self) -> None:
        text = _render_ltvm_launcher("/opt/homebrew/bin/python3.13", "/r/ltvm")
        assert text.startswith("#!/bin/sh\n")

    def test_exec_line_pins_python_and_script(self) -> None:
        text = _render_ltvm_launcher(
            "/opt/homebrew/bin/python3.13",
            "/Users/me/repo/ltvm",
        )
        assert (
            "exec '/opt/homebrew/bin/python3.13' '/Users/me/repo/ltvm' \"$@\"\n"
            in text
        )

    def test_different_python_produces_different_text(self) -> None:
        a = _render_ltvm_launcher("/usr/bin/python3.11", "/r/ltvm")
        b = _render_ltvm_launcher("/opt/homebrew/bin/python3.13", "/r/ltvm")
        assert a != b


class TestInstallLtvmLauncher:
    def _make_repo_ltvm(self, tmp_path: Path) -> Path:
        repo = tmp_path / "repo"
        repo.mkdir()
        script = repo / "ltvm"
        script.write_text("#!/usr/bin/env python3\n")
        script.chmod(0o755)
        return script

    def test_writes_wrapper_when_missing(self, tmp_path: Path) -> None:
        script = self._make_repo_ltvm(tmp_path)
        link = tmp_path / "bin" / "ltvm"
        link.parent.mkdir()

        def fake_sudo(cmd: list, **kw: object) -> subprocess.CompletedProcess:
            # Simulate `install -m 0755 <tmp> <dest>` by copying.
            src, dst = cmd[-2], cmd[-1]
            Path(dst).write_text(Path(src).read_text())
            Path(dst).chmod(0o755)
            return subprocess.CompletedProcess(args=cmd, returncode=0)

        with (
            patch(
                "ltvm_pkg.host_setup.sys.executable",
                "/opt/homebrew/bin/python3.13",
            ),
            patch("ltvm_pkg.host_setup._sudo_run", side_effect=fake_sudo) as sr,
        ):
            wrote = _install_ltvm_launcher(link, script)

        assert wrote is True
        sr.assert_called_once()
        text = link.read_text()
        assert text.startswith("#!/bin/sh\n")
        assert (
            f"exec '/opt/homebrew/bin/python3.13' '{script.resolve()}' \"$@\"\n"
            in text
        )

    def test_idempotent_no_rewrite(self, tmp_path: Path) -> None:
        """Existing identical wrapper -> no sudo call, returns False."""
        script = self._make_repo_ltvm(tmp_path)
        link = tmp_path / "bin" / "ltvm"
        link.parent.mkdir()

        python = "/opt/homebrew/bin/python3.13"
        link.write_text(_render_ltvm_launcher(python, str(script.resolve())))
        link.chmod(0o755)

        with (
            patch("ltvm_pkg.host_setup.sys.executable", python),
            patch("ltvm_pkg.host_setup._sudo_run") as sr,
        ):
            wrote = _install_ltvm_launcher(link, script)

        assert wrote is False
        sr.assert_not_called()

    def test_changed_python_triggers_rewrite(self, tmp_path: Path) -> None:
        """A different sys.executable than last install -> rewrite."""
        script = self._make_repo_ltvm(tmp_path)
        link = tmp_path / "bin" / "ltvm"
        link.parent.mkdir()
        link.write_text(
            _render_ltvm_launcher("/usr/bin/python3.11", str(script.resolve()))
        )
        link.chmod(0o755)

        def fake_sudo(cmd: list, **kw: object) -> subprocess.CompletedProcess:
            src, dst = cmd[-2], cmd[-1]
            Path(dst).write_text(Path(src).read_text())
            return subprocess.CompletedProcess(args=cmd, returncode=0)

        with (
            patch(
                "ltvm_pkg.host_setup.sys.executable",
                "/opt/homebrew/bin/python3.13",
            ),
            patch("ltvm_pkg.host_setup._sudo_run", side_effect=fake_sudo) as sr,
        ):
            wrote = _install_ltvm_launcher(link, script)

        assert wrote is True
        sr.assert_called_once()
        assert "/opt/homebrew/bin/python3.13" in link.read_text()
        assert "/usr/bin/python3.11" not in link.read_text()

    def test_replaces_symlink(self, tmp_path: Path) -> None:
        """A pre-existing symlink (old install layout) is replaced by a file."""
        script = self._make_repo_ltvm(tmp_path)
        link = tmp_path / "bin" / "ltvm"
        link.parent.mkdir()
        link.symlink_to(script)

        def fake_sudo(cmd: list, **kw: object) -> subprocess.CompletedProcess:
            src, dst = cmd[-2], cmd[-1]
            dst_p = Path(dst)
            if dst_p.is_symlink() or dst_p.exists():
                dst_p.unlink()
            dst_p.write_text(Path(src).read_text())
            return subprocess.CompletedProcess(args=cmd, returncode=0)

        with (
            patch(
                "ltvm_pkg.host_setup.sys.executable",
                "/opt/homebrew/bin/python3.13",
            ),
            patch("ltvm_pkg.host_setup._sudo_run", side_effect=fake_sudo),
        ):
            wrote = _install_ltvm_launcher(link, script)

        assert wrote is True
        assert not link.is_symlink()
        assert link.read_text().startswith("#!/bin/sh\n")


class TestLtvmLauncherNeedsWrite:
    def test_missing_link_needs_write(self, tmp_path: Path) -> None:
        script = tmp_path / "ltvm"
        script.write_text("x")
        link = tmp_path / "bin" / "ltvm"
        with patch(
            "ltvm_pkg.host_setup.sys.executable", "/opt/homebrew/bin/python3.13"
        ):
            assert _ltvm_launcher_needs_write(link, script) is True

    def test_symlink_needs_write(self, tmp_path: Path) -> None:
        script = tmp_path / "ltvm"
        script.write_text("x")
        link = tmp_path / "ltvm-link"
        link.symlink_to(script)
        with patch(
            "ltvm_pkg.host_setup.sys.executable", "/opt/homebrew/bin/python3.13"
        ):
            assert _ltvm_launcher_needs_write(link, script) is True

    def test_matching_wrapper_no_write(self, tmp_path: Path) -> None:
        script = tmp_path / "ltvm"
        script.write_text("x")
        link = tmp_path / "bin"
        link.parent.mkdir(parents=True, exist_ok=True)
        python = "/opt/homebrew/bin/python3.13"
        link.write_text(_render_ltvm_launcher(python, str(script.resolve())))
        with patch("ltvm_pkg.host_setup.sys.executable", python):
            assert _ltvm_launcher_needs_write(link, script) is False


class TestCheckStaleLtvmLauncher:
    def test_missing_link_silent(self, tmp_path: Path) -> None:
        link = tmp_path / "ltvm"
        with patch("ltvm_pkg.host_setup.log") as mock_log:
            _check_stale_ltvm_launcher(link)
        mock_log.warning.assert_not_called()

    def test_symlink_silent(self, tmp_path: Path) -> None:
        """Old-style symlink: not our wrapper, don't complain."""
        target = tmp_path / "ltvm"
        target.write_text("x")
        link = tmp_path / "ltvm-link"
        link.symlink_to(target)
        with patch("ltvm_pkg.host_setup.log") as mock_log:
            _check_stale_ltvm_launcher(link)
        mock_log.warning.assert_not_called()

    def test_live_python_silent(self, tmp_path: Path) -> None:
        """Wrapper pointing at an existing Python -> no warning."""
        script = tmp_path / "ltvm"
        script.write_text("x")
        python = tmp_path / "python"
        python.write_text("")
        link = tmp_path / "bin-ltvm"
        link.write_text(_render_ltvm_launcher(str(python), str(script)))
        with patch("ltvm_pkg.host_setup.log") as mock_log:
            _check_stale_ltvm_launcher(link)
        mock_log.warning.assert_not_called()

    def test_dead_python_warns(self, tmp_path: Path) -> None:
        script = tmp_path / "ltvm"
        script.write_text("x")
        dead = tmp_path / "does-not-exist"
        link = tmp_path / "bin-ltvm"
        link.write_text(_render_ltvm_launcher(str(dead), str(script)))
        with patch("ltvm_pkg.host_setup.log") as mock_log:
            _check_stale_ltvm_launcher(link)
        mock_log.warning.assert_called_once()
        args = mock_log.warning.call_args[0]
        assert "stale" in args[0]
        assert str(dead) in args


class TestSubnetCollision:
    """A machine already on 192.168.100.0/24 must not lose that network.

    setup_network gives fcbr0 the subnet and starts a DHCP server on it.
    Doing that to a range something else already owns takes that
    interface out -- including the ssh session the install is running
    over, which leaves no way back in to undo it.
    """

    def _ip_addr(self, stdout: str) -> Any:
        def fake(cmd: list[str], **kw: Any) -> Any:
            return subprocess.CompletedProcess(cmd, 0, stdout, "")

        return fake

    def test_detects_another_interface_on_the_subnet(self) -> None:
        from ltvm_pkg.host_setup import _subnet_in_use

        out = (
            "1: lo    inet 127.0.0.1/8 scope host lo\n"
            "2: eth0    inet 192.168.100.245/24 scope global eth0\n"
        )
        with patch(
            "ltvm_pkg.host_setup._run_quiet", side_effect=self._ip_addr(out)
        ):
            assert _subnet_in_use("192.168.100") == (
                "eth0",
                "192.168.100.245/24",
            )

    def test_our_own_bridge_does_not_count(self) -> None:
        from ltvm_pkg.host_setup import _subnet_in_use

        out = "5: fcbr0    inet 192.168.100.1/24 scope global fcbr0\n"
        with patch(
            "ltvm_pkg.host_setup._run_quiet", side_effect=self._ip_addr(out)
        ):
            assert _subnet_in_use("192.168.100") is None

    def test_a_longer_prefix_is_not_a_match(self) -> None:
        """192.168.10 must not match an address in 192.168.100."""
        from ltvm_pkg.host_setup import _subnet_in_use

        out = "2: eth0    inet 192.168.100.245/24 scope global eth0\n"
        with patch(
            "ltvm_pkg.host_setup._run_quiet", side_effect=self._ip_addr(out)
        ):
            assert _subnet_in_use("192.168.10") is None

    def test_setup_network_refuses_and_names_the_way_out(self) -> None:
        from ltvm_pkg.host_setup import setup_network

        with (
            patch(
                "ltvm_pkg.host_setup._subnet_in_use",
                return_value=("eth0", "192.168.100.245/24"),
            ),
            pytest.raises(RuntimeError) as e,
        ):
            setup_network(MagicMock(), subnet="192.168.100")

        msg = str(e.value)
        assert "eth0" in msg
        assert "--subnet" in msg
        assert "--force" in msg

    def test_force_proceeds(self, tmp_path: Path) -> None:
        from ltvm_pkg.host_setup import setup_network

        with (
            patch(
                "ltvm_pkg.host_setup._subnet_in_use",
                return_value=("eth0", "192.168.100.245/24"),
            ) as in_use,
            patch(
                "ltvm_pkg.host_setup._network_already_configured",
                return_value=True,
            ),
            patch("ltvm_pkg.host_setup.VM_DIR", tmp_path),
        ):
            setup_network(MagicMock(), subnet="192.168.100", force=True)

        in_use.assert_not_called()


class TestChooseSubnet:
    """With no --subnet, install picks a range instead of refusing.

    Refusing is right for a range the user named; for the default it
    just leaves them to retry with a flag, when ltvm can see perfectly
    well which ranges are free.
    """

    def test_explicit_request_is_obeyed_verbatim(self) -> None:
        from ltvm_pkg.host_setup import choose_subnet

        with patch("ltvm_pkg.host_setup._subnet_in_use") as in_use:
            assert choose_subnet("192.168.77") == "192.168.77"
        in_use.assert_not_called()

    def test_default_when_nothing_holds_it(self) -> None:
        from ltvm_pkg.host_setup import DEFAULT_SUBNET, choose_subnet

        with (
            patch("ltvm_pkg.host_setup._recorded_subnet", return_value=None),
            patch("ltvm_pkg.host_setup._subnet_in_use", return_value=None),
        ):
            assert choose_subnet(None) == DEFAULT_SUBNET

    def test_moves_off_a_taken_default(self) -> None:
        from ltvm_pkg.host_setup import choose_subnet

        def in_use(subnet: str) -> tuple[str, str] | None:
            if subnet == "192.168.100":
                return ("eth0", "192.168.100.51/24")
            return None

        with (
            patch("ltvm_pkg.host_setup._recorded_subnet", return_value=None),
            patch("ltvm_pkg.host_setup._subnet_in_use", side_effect=in_use),
        ):
            assert choose_subnet(None) == "192.168.200"

    def test_skips_candidates_that_are_also_taken(self) -> None:
        from ltvm_pkg.host_setup import choose_subnet

        taken = {"192.168.100", "192.168.200", "192.168.201"}

        def in_use(subnet: str) -> tuple[str, str] | None:
            return ("br0", f"{subnet}.1/24") if subnet in taken else None

        with (
            patch("ltvm_pkg.host_setup._recorded_subnet", return_value=None),
            patch("ltvm_pkg.host_setup._subnet_in_use", side_effect=in_use),
        ):
            assert choose_subnet(None) == "192.168.202"

    def test_an_earlier_install_choice_sticks(self) -> None:
        """Re-running install must not renumber a host's VMs."""
        from ltvm_pkg.host_setup import choose_subnet

        with (
            patch(
                "ltvm_pkg.host_setup._recorded_subnet",
                return_value="192.168.200",
            ),
            patch("ltvm_pkg.host_setup._subnet_in_use", return_value=None),
        ):
            assert choose_subnet(None) == "192.168.200"

    def test_raises_when_every_candidate_is_taken(self) -> None:
        from ltvm_pkg.host_setup import choose_subnet

        with (
            patch("ltvm_pkg.host_setup._recorded_subnet", return_value=None),
            patch(
                "ltvm_pkg.host_setup._subnet_in_use",
                return_value=("eth0", "192.168.100.51/24"),
            ),
            pytest.raises(RuntimeError) as e,
        ):
            choose_subnet(None)

        assert "--subnet" in str(e.value)


# ------------------------------------------------------------------
# TestNatMasqueradePresent
# ------------------------------------------------------------------


class TestBridgeServiceNat:
    def test_masquerade_does_not_name_the_uplink(self) -> None:
        """At boot the unit can run before the default route exists, and
        `-o $(ip route show default ...)` then came out as `-o -j
        MASQUERADE`: refused, and no NAT until something re-ran it."""
        from ltvm_pkg.host_setup import HOST_CONFIG_DIR

        unit = (HOST_CONFIG_DIR / "qemu-bridge.service").read_text()
        assert "route show default" not in unit
        assert "-s 192.168.100.0/24 ! -d 192.168.100.0/24 -j MASQUERADE" in unit


class TestNatMasqueradePresent:
    """`install --network` reported success with no NAT at all on a host
    whose kernel could not load the MASQUERADE target, because
    qemu-bridge.service tolerates a failing iptables call."""

    def test_true_when_the_rule_is_there(self) -> None:
        out = (
            "-P POSTROUTING ACCEPT\n"
            "-A POSTROUTING -s 192.168.100.0/24 -o eno1 -j MASQUERADE\n"
        )
        with (
            patch("shutil.which", return_value="/usr/sbin/iptables"),
            patch(
                "ltvm_pkg.host_setup._run_quiet",
                return_value=_mock_completed(0, out),
            ),
        ):
            assert _nat_masquerade_present("192.168.100") is True

    def test_false_when_the_table_has_no_rule(self) -> None:
        with (
            patch("shutil.which", return_value="/usr/sbin/iptables"),
            patch(
                "ltvm_pkg.host_setup._run_quiet",
                return_value=_mock_completed(0, "-P POSTROUTING ACCEPT\n"),
            ),
        ):
            assert _nat_masquerade_present("192.168.100") is False

    def test_false_when_the_rule_is_for_another_subnet(self) -> None:
        out = "-A POSTROUTING -s 10.0.0.0/24 -o eno1 -j MASQUERADE\n"
        with (
            patch("shutil.which", return_value="/usr/sbin/iptables"),
            patch(
                "ltvm_pkg.host_setup._run_quiet",
                return_value=_mock_completed(0, out),
            ),
        ):
            assert _nat_masquerade_present("192.168.100") is False

    def test_none_when_the_table_cannot_be_read(self) -> None:
        """Not root: "could not tell", which must not read as "broken"."""
        with (
            patch("shutil.which", return_value="/usr/sbin/iptables"),
            patch(
                "ltvm_pkg.host_setup._run_quiet",
                return_value=_mock_completed(1, ""),
            ),
        ):
            assert _nat_masquerade_present("192.168.100") is None

    def test_none_when_iptables_is_absent(self) -> None:
        with patch("shutil.which", return_value=None):
            assert _nat_masquerade_present("192.168.100") is None


@pytest.mark.usefixtures("linux_checks")
class TestVerifyReportsNat:
    def test_missing_nat_fails_the_overall_check(self) -> None:
        """A host with a bridge, dnsmasq and no NAT used to report
        "All checks passed" while no VM could reach anything off-host."""
        ssh_mock = MagicMock()
        ssh_mock.exists.return_value = True
        ssh_mock.read_text.return_value = f"{SSH_BLOCK_MARKER}\n"

        def _run_quiet_side(cmd: list, **kw: object) -> MagicMock:
            if "fcbr0" in cmd:
                return _mock_completed(0, "inet 192.168.100.1/24")
            if "podman" in cmd:
                return _mock_completed(0, "podman version 4.9.0")
            # The nat table is readable and holds no MASQUERADE.
            if "iptables" in cmd:
                return _mock_completed(0, "-P POSTROUTING ACCEPT\n")
            return _mock_completed(0)

        with (
            patch(
                "ltvm_pkg.host_setup._qemu_installed_version",
                return_value="9.2.2",
            ),
            patch(
                "ltvm_pkg.host_checks.Path",
                side_effect=lambda p: (
                    ssh_mock
                    if p == "/root/.ssh/config"
                    else MagicMock(exists=MagicMock(return_value=True))
                ),
            ),
            patch(
                "ltvm_pkg.host_setup._run_quiet", side_effect=_run_quiet_side
            ),
            patch("shutil.which", side_effect=lambda cmd: f"/usr/bin/{cmd}"),
        ):
            result = verify()

        assert result["nat"]["masquerade"] is False
        assert result["all_ok"] is False

    def test_missing_nat_prints_a_warning(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        result = _all_ok_result()
        result["nat"] = {"masquerade": False, "subnet": "192.168.100"}
        print_verify(result)
        out = capsys.readouterr().out
        assert "WARNING" in out
        assert "MASQUERADE" in out

    def test_unreadable_nat_is_not_reported_as_broken(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        result = _all_ok_result()
        result["nat"] = {"masquerade": None, "subnet": "192.168.100"}
        print_verify(result)
        nat_lines = [
            ln for ln in capsys.readouterr().out.splitlines() if "NAT:" in ln
        ]
        assert len(nat_lines) == 1
        assert "WARNING" not in nat_lines[0]
        assert "cannot read" in nat_lines[0]

    def test_absent_nat_key_does_not_raise(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        """print_verify also consumes older --json payloads."""
        result = _all_ok_result()
        del result["nat"]
        print_verify(result)
        assert "All checks passed." in capsys.readouterr().out


class TestPackagedLinuxQemu:
    @pytest.mark.parametrize(
        "version, offered",
        [
            ("11.2.0", "11.2.0"),
            ("11.2.0 (ltvm-11.2.0)", "11.2.0"),
            ("11.2.0 (Ubuntu 11.2.0-3)", "11.2.0"),
            ("11.2.0 (ltvm-11.2.0-1)", None),
            ("11.2.0 (ltvm-11.2.0-2)", None),
            ("11.2.1", None),
        ],
    )
    def test_update_compares_ltvm_package_revision(
        self, tmp_path, monkeypatch, version, offered
    ):
        from types import SimpleNamespace

        import ltvm_pkg.host_setup as hs
        from ltvm_pkg import vm_state

        binary = tmp_path / "qemu-system-x86_64"
        binary.touch()
        monkeypatch.setattr(hs.platform, "system", lambda: "Linux")
        monkeypatch.setattr(
            hs,
            "HostInfo",
            lambda: SimpleNamespace(id="ubuntu", version="24.04"),
        )
        monkeypatch.setattr(hs, "_host_qemu_arch", lambda: "x86_64")
        monkeypatch.setattr(hs, "QEMU_VERSION", "11.2.0-1")
        monkeypatch.setattr(
            vm_state, "qemu_binary_for_arch", lambda *a, **kw: str(binary)
        )
        monkeypatch.setattr(
            hs,
            "_run_quiet",
            lambda argv, **kw: subprocess.CompletedProcess(
                argv, 0, f"QEMU emulator version {version}\n", ""
            ),
        )

        assert hs.linux_qemu_update() == offered

    @pytest.mark.parametrize("revision", ["", "current", "other"])
    def test_requires_the_patched_package(
        self, tmp_path, monkeypatch, revision
    ):
        import ltvm_pkg.host_setup as hs

        package = {
            "": "",
            "current": f" ({hs.QEMU_PACKAGE})",
            "other": " (other)",
        }
        for name in (
            "share/qemu/bios-256k.bin",
            "share/qemu/linuxboot_dma.bin",
            "share/qemu/efi-virtio.rom",
            "libexec/qemu-bridge-helper",
        ):
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

        def run(argv, **kw):
            output = (
                f"QEMU emulator version {hs.QEMU_SOURCE_VERSION}{package[revision]}"
                if argv[-1] == "--version"
                else "q35 PC\nvirt ARM\n"
            )
            return subprocess.CompletedProcess(argv, 0, output, "")

        monkeypatch.setattr(hs, "_run_quiet", run)
        if revision == "current":
            hs._validate_linux_qemu(tmp_path)
        else:
            with pytest.raises(RuntimeError, match="is not QEMU"):
                hs._validate_linux_qemu(tmp_path)

    @pytest.mark.parametrize("euid", [0, 1000])
    def test_qemu_only_system_prefix(self, monkeypatch, euid):
        import ltvm_pkg.host_setup as hs

        host = MagicMock()
        install = MagicMock()
        monkeypatch.setattr(hs, "QEMU_PREFIX", hs.DEFAULT_QEMU_PREFIX)
        monkeypatch.setattr(hs, "is_macos", lambda: False)
        monkeypatch.setattr(hs.os, "geteuid", lambda: euid)
        monkeypatch.setattr(hs, "HostInfo", lambda: host)
        monkeypatch.setattr(hs, "install_qemu", install)
        subnet = MagicMock(side_effect=AssertionError("QEMU-only install"))
        monkeypatch.setattr(hs, "choose_subnet", subnet)

        if euid == 0:
            hs.run_setup(steps=["qemu"])
            install.assert_called_once_with(host, force=False)
        else:
            with pytest.raises(RuntimeError, match="Must run as root"):
                hs.run_setup(steps=["qemu"])
            install.assert_not_called()
        subnet.assert_not_called()

    def test_qemu_only_private_prefix(self, tmp_path, monkeypatch):
        import ltvm_pkg.host_setup as hs

        host = MagicMock()
        install = MagicMock()
        monkeypatch.setattr(hs, "QEMU_PREFIX", tmp_path)
        monkeypatch.setattr(hs, "is_macos", lambda: False)
        monkeypatch.setattr(hs.os, "geteuid", lambda: 1000)
        monkeypatch.setattr(hs, "HostInfo", lambda: host)
        monkeypatch.setattr(hs, "install_qemu", install)

        hs.run_setup(steps=["qemu"], force=True)

        install.assert_called_once_with(host, force=True)

    @pytest.mark.parametrize(
        "arch,distro,version,tag",
        [
            ("aarch64", "almalinux", "9.7", "el9-aarch64"),
            ("x86_64", "rocky", "10.1", "el10-x86_64"),
            ("x86_64", "ubuntu", "24.04", "ubuntu2404-x86_64"),
            ("x86_64", "debian", "13", "debian13-x86_64"),
        ],
    )
    def test_switches_packaged_qemu_together(
        self, tmp_path, monkeypatch, arch, distro, version, tag
    ):
        import ltvm_pkg.host_setup as hs

        monkeypatch.setattr(platform, "machine", lambda: arch)
        monkeypatch.setattr(hs, "QEMU_PREFIX", tmp_path)
        legacy = tmp_path / "bin"
        legacy.mkdir()
        (legacy / "qemu-system-x86_64").write_text("old executable")
        fetch = MagicMock()
        validate = MagicMock()
        monkeypatch.setattr(hs, "_fetch_prebuilt_qemu", fetch)
        monkeypatch.setattr(hs, "_validate_linux_qemu", validate)
        host = MagicMock(id=distro, version=version)

        hs.install_qemu(host)

        current = tmp_path / hs.LINUX_CURRENT
        asset, stage = fetch.call_args.args
        assert asset == f"qemu-{hs.QEMU_VERSION}-{tag}.tar.gz"
        assert validate.call_args.args == (stage,)
        installed = current.resolve()
        assert hs.qemu_bin_dir(tmp_path) == installed / "bin"
        assert (legacy / "qemu-system-x86_64").read_text() == "old executable"

        hs.install_qemu(host)
        assert fetch.call_count == 1
        validate.side_effect = RuntimeError("invalid release")
        with pytest.raises(RuntimeError, match="invalid release"):
            hs.install_qemu(host, force=True)
        assert current.resolve() == installed

    @pytest.mark.parametrize(
        ("distro", "version", "manager", "aio", "glib"),
        [
            ("ubuntu", "22.04", "apt", "libaio1", "libglib2.0-0"),
            ("ubuntu", "24.04", "apt", "libaio1t64", "libglib2.0-0t64"),
            ("debian", "12", "apt", "libaio1", "libglib2.0-0"),
            ("debian", "13", "apt", "libaio1t64", "libglib2.0-0t64"),
            ("rocky", "9.7", "dnf", "libaio", "glib2"),
        ],
    )
    def test_packaged_qemu_gets_its_libraries(
        self, tmp_path, monkeypatch, distro, version, manager, aio, glib
    ):
        import ltvm_pkg.host_setup as hs

        monkeypatch.setattr(platform, "machine", lambda: "x86_64")
        monkeypatch.setattr(hs, "QEMU_PREFIX", tmp_path)
        monkeypatch.setattr(hs, "DEFAULT_QEMU_PREFIX", tmp_path)
        monkeypatch.setattr(hs.shutil, "which", lambda tool: f"/bin/{tool}")
        install = MagicMock()
        for name in (
            "_fetch_prebuilt_qemu",
            "_validate_linux_qemu",
            "_setup_bridge_helper",
            "_install_qemu_path_profile",
        ):
            monkeypatch.setattr(hs, name, MagicMock())
        monkeypatch.setattr(hs, "_pkg_install", install)
        host = MagicMock(id=distro, version=version, pkg_mgr=manager)

        hs.install_qemu(host)

        assert {aio, glib} <= set(install.call_args.args)

    def test_verify_needs_only_the_aarch64_qemu(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(platform, "machine", lambda: "aarch64")
        r = _all_ok_result()
        r["qemu"]["installed"] = False
        r["qemu_aarch64"] = {"installed": True, "version": "7.2.22"}
        print_verify(r)
        out = capsys.readouterr().out
        assert "WARNING: QEMU" not in out
        assert "QEMU x86_64: not installed (optional" in out
