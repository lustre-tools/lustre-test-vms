"""What an ssh command into a guest costs: setup-ssh.sh's connection
sharing wrapper, its profile.d trim and sshd PAM stack, and ltvm-power's
handling of the shared connection."""

from __future__ import annotations

import os
import pty
import re
import subprocess
import sys
from pathlib import Path

import pytest

from ltvm_pkg.target_config import TARGETS_DIR
from ltvm_pkg.vm_cluster import GUEST_HELPERS, POWER_HELPER

SETUP_SSH = (TARGETS_DIR / "common" / "setup-ssh.sh").read_text()
POWER = GUEST_HELPERS[POWER_HELPER]


def _wrapper(tmp_path: Path) -> Path:
    """The ssh wrapper setup-ssh.sh writes, calling a stub that records
    its directory and arguments instead of /usr/bin/ssh."""
    m = re.search(
        r"^cat > /usr/local/bin/ssh <<'SSHWRAP'\n(.*?)^SSHWRAP$",
        SETUP_SSH,
        re.M | re.S,
    )
    assert m, "setup-ssh.sh no longer writes /usr/local/bin/ssh"
    stub = tmp_path / "real-ssh"
    stub.write_text('#!/bin/bash\npwd -P\nprintf "%s\\n" "$@"\n')
    stub.chmod(0o755)
    wrapper = tmp_path / "ssh"
    wrapper.write_text(m.group(1).replace("/usr/bin/ssh", str(stub)))
    wrapper.chmod(0o755)
    return wrapper


def _run_wrapper(
    wrapper: Path, cwd: Path, *args: str, tty: bool = False
) -> list[str]:
    if tty:
        _parent, child = pty.openpty()
        stdin: int = child
    else:
        stdin = subprocess.DEVNULL
    try:
        out = subprocess.run(
            [str(wrapper), *args],
            cwd=cwd,
            stdin=stdin,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    finally:
        if tty:
            os.close(child)
            os.close(_parent)
    return out.splitlines()


class TestWrapper:
    def test_shares_the_connection_from_root(self, tmp_path: Path) -> None:
        """A command from a script gets the sharing options ahead of its
        own arguments, and runs from /, so a master it starts holds no
        mount busy."""
        wrapper = _wrapper(tmp_path)
        lines = _run_wrapper(wrapper, tmp_path, "node1", "lctl dl")
        assert lines[0] == "/"
        args = lines[1:]
        assert args[-2:] == ["node1", "lctl dl"]
        opts = args[:-2]
        assert "ControlMaster=auto" in opts
        assert any(o.startswith("ControlPath=/tmp/") for o in opts)
        # Per local user: mpiuser must not find root's master.
        assert any("%i" in o for o in opts if o.startswith("ControlPath"))
        assert any(o.startswith("ControlPersist=") for o in opts)
        assert any(o.startswith("ServerAliveInterval=") for o in opts)

    def test_control_command_finds_the_master(self, tmp_path: Path) -> None:
        """ltvm-power's `-O exit` needs the same ControlPath."""
        wrapper = _wrapper(tmp_path)
        args = _run_wrapper(wrapper, tmp_path, "-O", "exit", "node1")[1:]
        assert any(a.startswith("ControlPath=") for a in args)
        assert args[-3:] == ["-O", "exit", "node1"]

    @pytest.mark.parametrize(
        "own",
        [
            ["-o", "ControlPath=/tmp/lustre-ssh-0/%C"],
            ["-o", "controlmaster=no"],
        ],
    )
    def test_caller_options_left_alone(
        self, tmp_path: Path, own: list[str]
    ) -> None:
        """A caller that manages sharing itself (Lustre's 69318 does)
        gets plain ssh, in its own directory."""
        wrapper = _wrapper(tmp_path)
        lines = _run_wrapper(wrapper, tmp_path, *own, "node1", "true")
        assert lines == [str(tmp_path.resolve()), *own, "node1", "true"]

    def test_interactive_left_alone(self, tmp_path: Path) -> None:
        """A person at a terminal gets plain ssh: relative paths in
        their arguments keep working, and a login gains nothing."""
        wrapper = _wrapper(tmp_path)
        lines = _run_wrapper(wrapper, tmp_path, "-i", "key", "node1", tty=True)
        assert lines == [str(tmp_path.resolve()), "-i", "key", "node1"]


class TestProfileTrim:
    def test_scripts_removed(self) -> None:
        """The scripts that cost a remote command its time go; the one
        that sets the Lustre test PATH is not among them."""
        m = re.search(r"^for script in (.*?); do\n", SETUP_SSH, re.M | re.S)
        assert m
        names = m.group(1).replace("\\\n", " ").split()
        for name in (
            "modules",
            "scl-init",
            "debuginfod",
            "which2",
            "colorgrep",
            "colorzgrep",
            "colorxzgrep",
        ):
            assert name in names
        assert "lustre-tests-path" not in names

    def test_packages_removed_only_without_dependents(self) -> None:
        """rpm -e, not dnf remove: on EL8 and EL9 openmpi requires
        environment-modules, and dnf would take openmpi with it."""
        assert "dnf remove" not in SETUP_SSH
        assert "dnf -y remove" not in SETUP_SSH
        assert 'rpm -e "$pkg"' in SETUP_SSH


EL_SSHD = """\
#%PAM-1.0
auth       substack     password-auth
account    include      password-auth
password   include      password-auth
session    required     pam_loginuid.so
session    include      password-auth
session    include      postlogin
"""
EL_PASSWORD_AUTH = """\
auth        required      pam_env.so
session     optional      pam_keyinit.so revoke
-session    optional      pam_systemd.so
session     required      pam_unix.so
"""
DEBIAN_SSHD = """\
@include common-auth
account    required     pam_nologin.so
@include common-account
session [success=ok ignore=ignore module_unknown=ignore default=bad] \
pam_selinux.so close
@include common-session
@include common-password
"""
DEBIAN_COMMON_SESSION = """\
session	required	pam_unix.so
session	optional	pam_systemd.so
"""


def _run_pam(pamdir: Path) -> None:
    m = re.search(
        r'^pamdir=/etc/pam\.d\n(.*?^\t"\$pamdir/sshd"\)\n)',
        SETUP_SSH,
        re.M | re.S,
    )
    assert m, "setup-ssh.sh's PAM block moved"
    subprocess.run(
        ["bash", "-c", f"set -euo pipefail\npamdir={pamdir}\n{m.group(1)}"],
        check=True,
    )


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="the image build runs it with GNU sed",
)
class TestPam:
    def test_el(self, tmp_path: Path) -> None:
        """sshd's session stack loses pam_systemd; auth, account and
        password still come from password-auth, and password-auth
        itself, which other services use, is untouched."""
        (tmp_path / "sshd").write_text(EL_SSHD)
        (tmp_path / "password-auth").write_text(EL_PASSWORD_AUTH)
        (tmp_path / "postlogin").write_text("session optional pam_lastlog.so\n")
        _run_pam(tmp_path)
        sshd = (tmp_path / "sshd").read_text()
        assert "session    include      password-auth-ltvm-sshd\n" in sshd
        assert "auth       substack     password-auth\n" in sshd
        assert "account    include      password-auth\n" in sshd
        assert "session    include      postlogin\n" in sshd
        copy = (tmp_path / "password-auth-ltvm-sshd").read_text()
        assert "pam_systemd" not in copy
        assert "pam_unix.so" in copy
        assert (tmp_path / "password-auth").read_text() == EL_PASSWORD_AUTH
        assert not (tmp_path / "postlogin-ltvm-sshd").exists()

    def test_debian(self, tmp_path: Path) -> None:
        (tmp_path / "sshd").write_text(DEBIAN_SSHD)
        (tmp_path / "common-session").write_text(DEBIAN_COMMON_SESSION)
        (tmp_path / "common-auth").write_text("auth required pam_unix.so\n")
        _run_pam(tmp_path)
        sshd = (tmp_path / "sshd").read_text()
        assert "@include common-session-ltvm-sshd\n" in sshd
        assert "@include common-auth\n" in sshd
        assert (
            "pam_systemd"
            not in (tmp_path / "common-session-ltvm-sshd").read_text()
        )

    def test_rerun_is_harmless(self, tmp_path: Path) -> None:
        (tmp_path / "sshd").write_text(EL_SSHD)
        (tmp_path / "password-auth").write_text(EL_PASSWORD_AUTH)
        _run_pam(tmp_path)
        first = (tmp_path / "sshd").read_text()
        _run_pam(tmp_path)
        assert (tmp_path / "sshd").read_text() == first


def _run_sudo_path(root: Path) -> None:
    m = re.search(r"^(sudo_path\(\) \{\n.*?^\})$", SETUP_SSH, re.M | re.S)
    assert m, "setup-ssh.sh no longer extends sudo's secure_path"
    subprocess.run(
        ["bash", "-c", f"set -euo pipefail\n{m.group(1)}\nsudo_path {root}"],
        check=True,
    )


def _fake_root(tmp_path: Path, sudoers: str, *dirs: str) -> Path:
    (tmp_path / "etc" / "sudoers.d").mkdir(parents=True)
    (tmp_path / "etc" / "sudoers").write_text(sudoers)
    for d in dirs:
        (tmp_path / d.lstrip("/")).mkdir(parents=True)
    return tmp_path


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="the image build runs it with GNU sed",
)
class TestSudoPath:
    """fb-731304b663a3: under `sudo -E auster` on rocky9, cfg/local.sh's
    `which mdtest` and `which mpirun` found nothing, since EL's
    secure_path lacks /usr/local/bin and openmpi's bin."""

    def test_el_gets_mdtest_and_mpirun(self, tmp_path: Path) -> None:
        root = _fake_root(
            tmp_path,
            "Defaults    env_reset\n"
            "Defaults    secure_path = /sbin:/bin:/usr/sbin:/usr/bin\n"
            "#includedir /etc/sudoers.d\n",
            "/usr/local/sbin",
            "/usr/local/bin",
            "/usr/lib64/openmpi/bin",
        )
        _run_sudo_path(root)
        drop = root / "etc" / "sudoers.d" / "ltvm-path"
        assert drop.read_text() == (
            'Defaults secure_path="/sbin:/bin:/usr/sbin:/usr/bin:'
            '/usr/local/sbin:/usr/local/bin:/usr/lib64/openmpi/bin"\n'
        )
        assert drop.stat().st_mode & 0o777 == 0o440

    def test_sufficient_path_writes_nothing(self, tmp_path: Path) -> None:
        """Debian's secure_path already has /usr/local/bin and its
        openmpi is in /usr/bin: no drop-in."""
        root = _fake_root(
            tmp_path,
            'Defaults\tsecure_path="/usr/local/sbin:/usr/local/bin:'
            '/usr/sbin:/usr/bin:/sbin:/bin"\n',
            "/usr/local/sbin",
            "/usr/local/bin",
        )
        _run_sudo_path(root)
        assert not (root / "etc" / "sudoers.d" / "ltvm-path").exists()

    def test_no_secure_path_writes_nothing(self, tmp_path: Path) -> None:
        root = _fake_root(tmp_path, "Defaults env_reset\n", "/usr/local/bin")
        _run_sudo_path(root)
        assert not (root / "etc" / "sudoers.d" / "ltvm-path").exists()


def _run_power(
    tmp_path: Path, action: str, first_rc: int = 0
) -> tuple[int, list[str]]:
    """ltvm-power against an ssh stub that logs each call and answers
    the first with *first_rc*."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "ssh.log"
    count = tmp_path / "count"
    (bindir / "ssh").write_text(
        "#!/bin/bash\n"
        f"n=$(cat {count} 2>/dev/null || echo 0); echo $((n + 1)) > {count}\n"
        f'printf "%s\\0" "$*" >> {log}\n'
        f"[[ $n = 0 ]] && exit {first_rc}\n"
        "exit 0\n"
    )
    (bindir / "ssh").chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
    }
    script = POWER.read_text().replace(
        "/root/ltvm-suite/power", str(tmp_path / "power")
    )
    r = subprocess.run(
        ["bash", "-c", script, "ltvm-power", action, "node1"],
        env=env,
        capture_output=True,
        text=True,
    )
    return r.returncode, log.read_text().split("\0")[:-1]


class TestPower:
    @pytest.mark.parametrize("rc", [0, 255])
    def test_off_closes_the_shared_connection(
        self, tmp_path: Path, rc: int
    ) -> None:
        """After the crash is sent, the node's master goes, so nothing
        queues behind a dead connection; the crash ssh's status is
        still what off returns."""
        got, calls = _run_power(tmp_path, "off", first_rc=rc)
        assert got == rc
        assert len(calls) == 2
        assert "sysrq-trigger" in calls[0]
        assert calls[1] == "-O exit node1"

    def test_on_quiets_the_console_again(self, tmp_path: Path) -> None:
        """A power cycle loses /run, so on puts journald's console
        level back as `ltvm start` does."""
        got, calls = _run_power(tmp_path, "on")
        assert got == 0
        assert calls[0].endswith("node1 true")
        assert "MaxLevelConsole=notice" in calls[1]
        assert "/run/systemd/journald.conf.d/" in calls[1]
