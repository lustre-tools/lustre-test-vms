"""ltvm's own QEMU for macOS: install_qemu_macos_vhost and doctor's use.

The installer runs for real against a temporary QEMU_PREFIX; only the
curl download is faked, from a tarball made here whose
qemu-system-aarch64 is a shell script, with its sum pinned in place of
the real one.
"""

from __future__ import annotations

import hashlib
import subprocess
import tarfile
from pathlib import Path
from unittest.mock import patch

import pytest

from ltvm_pkg import host_setup as hs
from ltvm_pkg import qemu_config

FAKE_QEMU = """#!/bin/sh
case "$*" in
*"-device help"*) echo 'name "vhost-user-fs-pci", bus PCI' ;;
esac
"""


def _tarball(tmp: Path, script: str = FAKE_QEMU) -> Path:
    tree = tmp / "tree"
    (tree / "bin").mkdir(parents=True)
    (tree / "lib").mkdir()
    (tree / "share" / "qemu").mkdir(parents=True)
    q = tree / "bin" / "qemu-system-aarch64"
    q.write_text(script)
    q.chmod(0o755)
    out = tmp / "pkg.tar.gz"
    with tarfile.open(out, "w:gz") as t:
        for part in ("bin", "lib", "share"):
            t.add(tree / part, arcname=part)
    return out


@pytest.fixture
def prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    p = tmp_path / "opt-qemu"
    p.mkdir()
    monkeypatch.setattr(hs, "QEMU_PREFIX", p)
    monkeypatch.setattr(hs.platform, "machine", lambda: "arm64")
    return p


def _downloads(pkg: Path, monkeypatch: pytest.MonkeyPatch, sha: str = ""):
    """A _run that serves curl from *pkg* and runs everything else; the
    pinned sum is *pkg*'s, or *sha*."""
    real = hs._run
    digest = sha or hashlib.sha256(pkg.read_bytes()).hexdigest()
    monkeypatch.setattr(hs, "_QEMU_MACOS_SHA256", digest)
    fetched: list[str] = []

    def run(cmd, check=True, quiet=False, cwd=None, env=None):
        if cmd[0] == "curl":
            url, dest = cmd[2], Path(cmd[cmd.index("-o") + 1])
            fetched.append(url)
            dest.write_bytes(pkg.read_bytes())
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real(cmd, check=check, quiet=quiet, cwd=cwd, env=env)

    return run, fetched


def test_installs_and_links(
    prefix: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, fetched = _downloads(_tarball(tmp_path), monkeypatch)
    stale = prefix / "macos-0.0.0-1"
    stale.mkdir()
    with patch.object(hs, "_run", side_effect=run):
        hs.install_qemu_macos_vhost()
    target = hs.qemu_macos_dir() / "bin" / "qemu-system-aarch64"
    link = prefix / "bin" / "qemu-system-aarch64"
    assert link.is_symlink() and link.resolve() == target.resolve()
    assert hs.qemu_macos_installed()
    # the sum is pinned, not fetched from the same release
    assert len(fetched) == 1 and fetched[0].endswith(hs._QEMU_MACOS_ASSET)
    assert hs._QEMU_MACOS_TAG in fetched[0]
    assert not stale.exists()

    # installed: nothing is fetched again
    with patch.object(hs, "_run", side_effect=run):
        hs.install_qemu_macos_vhost()
    assert len(fetched) == 1


def test_extracts_the_copy_it_hashed(
    prefix: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the download was hashed in the user's temporary
    directory and then opened there again by root's tar, so another of
    the user's processes could swap it between the two."""
    run, _ = _downloads(_tarball(tmp_path), monkeypatch)
    sources: list[Path] = []

    def watch(cmd, check=True, quiet=False, cwd=None, env=None):
        if cmd[0] == "tar":
            sources.append(Path(cmd[2]))
        return run(cmd, check=check, quiet=quiet, cwd=cwd, env=env)

    with patch.object(hs, "_run", side_effect=watch):
        hs.install_qemu_macos_vhost()
    assert len(sources) == 1 and sources[0].parent == prefix
    assert not sources[0].exists()


def test_relinks_after_brew(
    prefix: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Homebrew's link replaced ours: relink without downloading."""
    run, fetched = _downloads(_tarball(tmp_path), monkeypatch)
    with patch.object(hs, "_run", side_effect=run):
        hs.install_qemu_macos_vhost()
        link = prefix / "bin" / "qemu-system-aarch64"
        link.unlink()
        link.symlink_to("/opt/homebrew/bin/qemu-system-aarch64")
        assert not hs.qemu_macos_installed()
        hs.install_qemu_macos_vhost()
    assert hs.qemu_macos_installed() and len(fetched) == 1


def test_checksum_mismatch_refused(
    prefix: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = _downloads(_tarball(tmp_path), monkeypatch, sha="0" * 64)
    with patch.object(hs, "_run", side_effect=run):
        with pytest.raises(RuntimeError, match="Checksum mismatch"):
            hs.install_qemu_macos_vhost()
    assert not (prefix / "bin" / "qemu-system-aarch64").exists()


def test_binary_without_vhost_user_refused(
    prefix: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = _downloads(_tarball(tmp_path, "#!/bin/sh\nexit 0\n"), monkeypatch)
    with patch.object(hs, "_run", side_effect=run):
        with pytest.raises(RuntimeError, match="vhost-user-fs-pci"):
            hs.install_qemu_macos_vhost()
    assert not (prefix / "bin" / "qemu-system-aarch64").exists()


def test_intel_mac_keeps_homebrew(
    prefix: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hs.platform, "machine", lambda: "x86_64")
    with patch.object(hs, "_run") as run:
        hs.install_qemu_macos_vhost()
    run.assert_not_called()


def test_install_qemu_macos_always_adds_ours() -> None:
    """An existing Homebrew QEMU no longer ends the macOS install early."""
    with (
        patch.object(hs, "_qemu_installed_version", return_value="10.2.2"),
        patch.object(hs, "_install_brew_qemu_macos") as brew,
        patch.object(hs, "install_qemu_macos_vhost") as ours,
    ):
        hs.install_qemu_macos()
    brew.assert_not_called()
    ours.assert_called_once_with(force=False, asked=False)


def test_install_goes_on_without_ours() -> None:
    """A failed download of ltvm's QEMU warns; install and update go on."""
    with (
        patch.object(hs, "_qemu_installed_version", return_value="10.2.2"),
        patch.object(
            hs,
            "install_qemu_macos_vhost",
            side_effect=RuntimeError("Failed to download"),
        ),
        patch.object(hs, "log") as log,
    ):
        hs.install_qemu_macos()
    msg = log.warning.call_args.args[0] % log.warning.call_args.args[1:]
    assert "Failed to download" in msg
    assert "doctor --fix --shmrdma" in msg


def test_doctor_fix_on_macos() -> None:
    from ltvm_pkg import shmrdma_req as sr

    with (
        patch("ltvm_pkg.host_setup.is_macos", return_value=True),
        patch("ltvm_pkg.shmrdma_req._native_arch", return_value="aarch64"),
        patch("ltvm_pkg.shmrdma_req._qemu_help", return_value=""),
        patch(
            "ltvm_pkg.shmrdma_req._qemu_has_vhost_user_netdev",
            return_value=False,
        ),
    ):
        reqs = {r.name: r for r in sr.host_checks()}
    for name in ("QEMU vhost-user-fs-pci", "QEMU vhost-user netdev"):
        assert reqs[name].fix is hs.install_qemu_macos_vhost
    numa = reqs["host NUMA nodes"]
    assert not numa.ok and not numa.hard
    assert "taskset" not in reqs


def test_doctor_fix_rechecks_qemu() -> None:
    """An install that leaves QEMU without vhost-user is not "fixed"."""
    from ltvm_pkg import shmrdma_req as sr

    with (
        patch("ltvm_pkg.host_setup.is_macos", return_value=True),
        patch("ltvm_pkg.shmrdma_req._native_arch", return_value="aarch64"),
        patch("ltvm_pkg.shmrdma_req._qemu_help", return_value=""),
        patch(
            "ltvm_pkg.shmrdma_req._qemu_has_vhost_user_netdev",
            return_value=False,
        ),
    ):
        reqs = {r.name: r for r in sr.host_checks()}
        r = reqs["QEMU vhost-user-fs-pci"]
        assert r.recheck is not None and not r.recheck()


def test_doctor_on_intel_mac_offers_no_qemu_fix() -> None:
    """Regression: an Intel Mac was offered ltvm's QEMU, whose install
    does nothing there, and doctor then reported the QEMU fixed."""
    from ltvm_pkg import shmrdma_req as sr

    with (
        patch("ltvm_pkg.host_setup.is_macos", return_value=True),
        patch("ltvm_pkg.shmrdma_req._native_arch", return_value="x86_64"),
        patch("ltvm_pkg.shmrdma_req._qemu_help", return_value=""),
        patch(
            "ltvm_pkg.shmrdma_req._qemu_has_vhost_user_netdev",
            return_value=False,
        ),
    ):
        reqs = {r.name: r for r in sr.host_checks()}
    for name in ("QEMU vhost-user-fs-pci", "QEMU vhost-user netdev"):
        assert reqs[name].fix is None
        assert "Intel Macs" in reqs[name].how


def test_doctor_on_linux_unchanged() -> None:
    from ltvm_pkg import shmrdma_req as sr

    with (
        patch("ltvm_pkg.host_setup.is_macos", return_value=False),
        patch("ltvm_pkg.shmrdma_req._qemu_help", return_value=""),
        patch(
            "ltvm_pkg.shmrdma_req._qemu_has_vhost_user_netdev",
            return_value=False,
        ),
        patch("ltvm_pkg.qemu_run.qemu_binds_numa", return_value=False),
    ):
        reqs = {r.name: r for r in sr.host_checks()}
    assert reqs["QEMU vhost-user-fs-pci"].fix is None
    assert "taskset" in reqs and "host NUMA nodes" not in reqs


def _link_aarch64(prefix: Path, target: Path) -> Path:
    """Make *target* and point the prefix's qemu-system-aarch64 at it."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(FAKE_QEMU)
    target.chmod(0o755)
    link = prefix / "bin" / "qemu-system-aarch64"
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(target)
    return link


@pytest.mark.parametrize("version", [hs.QEMU_MACOS_VERSION, "0.0.0-1"])
def test_failed_download_keeps_our_qemu(
    prefix: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
) -> None:
    """Regression: `install --force` pointed all three tools at Homebrew
    first, so when the download then failed the host was left on
    Homebrew's aarch64 QEMU with ltvm's still on disk."""
    ours = prefix / f"macos-{version}" / "bin" / "qemu-system-aarch64"
    link = _link_aarch64(prefix, ours)
    brew = tmp_path / "brew"
    (brew / "bin").mkdir(parents=True)
    for tool in ("qemu-system-x86_64", "qemu-system-aarch64", "qemu-img"):
        (brew / "bin" / tool).write_text("#!/bin/sh\n")
        (brew / "bin" / tool).chmod(0o755)
    real = hs._run

    def run(cmd, check=True, quiet=False, cwd=None, env=None):
        if cmd[0] == "curl":
            return subprocess.CompletedProcess(cmd, 6, "", "")
        return real(cmd, check=check, quiet=quiet, cwd=cwd, env=env)

    monkeypatch.setattr(hs, "_brew_qemu_prefix", lambda: brew)
    monkeypatch.setattr(hs, "_run", run)
    monkeypatch.setattr(hs, "_sudo_run", run)
    hs.install_qemu_macos(force=True)
    assert link.resolve() == ours.resolve()
    img = prefix / "bin" / "qemu-img"
    assert img.resolve() == (brew / "bin" / "qemu-img").resolve()


def test_brew_replaces_a_dangling_link_to_ours(
    prefix: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours = prefix / "macos-0.0.0-1" / "bin" / "qemu-system-aarch64"
    link = _link_aarch64(prefix, ours)
    ours.unlink()
    brew = tmp_path / "brew"
    (brew / "bin").mkdir(parents=True)
    (brew / "bin" / "qemu-system-aarch64").write_text("")
    monkeypatch.setattr(hs, "_brew_qemu_prefix", lambda: brew)
    monkeypatch.setattr(hs, "_sudo_run", hs._run)
    monkeypatch.setattr(
        hs,
        "_run_quiet",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""),
    )
    hs._install_brew_qemu_macos()
    assert link.resolve() == (brew / "bin" / "qemu-system-aarch64").resolve()


def test_outdated_names_what_is_linked(
    prefix: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LTVM_QEMU_PREFIX", raising=False)
    monkeypatch.setattr(hs, "is_macos", lambda: True)
    # no QEMU at all is not an outdated one
    assert hs.qemu_macos_outdated() is None
    old = prefix / "macos-0.0.0-1" / "bin" / "qemu-system-aarch64"
    link = _link_aarch64(prefix, old)
    assert hs.qemu_macos_outdated() == "ltvm's 0.0.0-1"

    link.unlink()
    brew = tmp_path / "Cellar" / "qemu" / "10.2.2" / "qemu-system-aarch64"
    link = _link_aarch64(prefix, brew)
    assert hs.qemu_macos_outdated() == str(brew.resolve())
    # a prefix of the user's own may hold any QEMU they like
    monkeypatch.setenv("LTVM_QEMU_PREFIX", str(prefix))
    assert hs.qemu_macos_outdated() is None
    monkeypatch.delenv("LTVM_QEMU_PREFIX")

    link.unlink()
    _link_aarch64(prefix, hs.qemu_macos_dir() / "bin" / "qemu-system-aarch64")
    assert hs.qemu_macos_outdated() is None


def test_outdated_is_for_apple_silicon_only(
    prefix: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = prefix / "macos-0.0.0-1" / "bin" / "qemu-system-aarch64"
    _link_aarch64(prefix, old)
    monkeypatch.setattr(hs, "is_macos", lambda: False)
    assert hs.qemu_macos_outdated() is None
    monkeypatch.setattr(hs, "is_macos", lambda: True)
    monkeypatch.setattr(hs.platform, "machine", lambda: "x86_64")
    assert hs.qemu_macos_outdated() is None


def test_macos_runs_the_qemu_version_linux_does() -> None:
    linux = qemu_config.QEMU_VERSION.rpartition("-")[0]
    assert hs.QEMU_MACOS_VERSION.rpartition("-")[0] == linux


@pytest.mark.parametrize("newer", ["11.1.3-11", "99.0.0-1"])
def test_only_an_older_release_is_outdated(
    prefix: Path, monkeypatch: pytest.MonkeyPatch, newer: str
) -> None:
    """Regression: an older checkout called a newer QEMU outdated, and
    its doctor --fix installed the older one and deleted the newer."""
    monkeypatch.setattr(hs, "is_macos", lambda: True)
    monkeypatch.setattr(hs, "QEMU_MACOS_VERSION", "11.1.3-10")
    link = _link_aarch64(
        prefix, prefix / f"macos-{newer}" / "bin" / "qemu-system-aarch64"
    )
    assert hs.qemu_macos_outdated() is None
    link.unlink()
    # by number, not as text
    _link_aarch64(
        prefix, prefix / "macos-11.1.3-9" / "bin" / "qemu-system-aarch64"
    )
    assert hs.qemu_macos_outdated() == "ltvm's 11.1.3-9"


@pytest.mark.parametrize("linked", [False, True])
def test_a_qemu_ltvm_did_not_install_is_the_users(
    prefix: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    linked: bool,
) -> None:
    monkeypatch.setattr(hs, "is_macos", lambda: True)
    binary = prefix / "bin" / "qemu-system-aarch64"
    if linked:
        _link_aarch64(prefix, tmp_path / "src" / "qemu-system-aarch64")
    else:
        binary.parent.mkdir()
        binary.write_text(FAKE_QEMU)
    assert hs.qemu_macos_users_own() == binary
    assert hs.qemu_macos_outdated() is None


def test_only_install_qemu_replaces_the_users_own(
    prefix: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: `doctor --fix --shmrdma`, and the full install that an
    update runs, put ltvm's or Homebrew's in its place."""
    from ltvm_pkg import shmrdma_req as sr

    monkeypatch.setattr(hs, "is_macos", lambda: True)
    monkeypatch.setattr(sr, "_native_arch", lambda: "aarch64")
    monkeypatch.setattr(sr, "_qemu_help", lambda *a, **k: "")
    brew = tmp_path / "brew"
    (brew / "bin").mkdir(parents=True)
    for tool in ("qemu-system-x86_64", "qemu-system-aarch64"):
        (brew / "bin" / tool).write_text("#!/bin/sh\n")
        (brew / "bin" / tool).chmod(0o755)
    monkeypatch.setattr(hs, "_brew_qemu_prefix", lambda: brew)
    run, fetched = _downloads(_tarball(tmp_path), monkeypatch)
    monkeypatch.setattr(hs, "_run", run)
    monkeypatch.setattr(hs, "_sudo_run", run)
    theirs = tmp_path / "src" / "qemu-system-aarch64"
    link = _link_aarch64(prefix, theirs)

    fixes = {r.fix for r in sr.host_checks() if r.name.startswith("QEMU ")}
    assert fixes == {None}
    with pytest.raises(RuntimeError, match="not one ltvm installed"):
        hs.install_qemu_macos_vhost()
    hs.install_qemu_macos(force=True)
    assert (prefix / "bin" / "qemu-system-x86_64").exists()
    assert link.resolve() == theirs and not fetched
    hs.install_qemu_macos(asked=True)
    assert hs.qemu_macos_dir() in link.resolve().parents


def test_ltvm_and_homebrew_qemu_are_not_the_users(
    prefix: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hs, "is_macos", lambda: True)
    assert hs.qemu_macos_users_own() is None
    for target in (
        prefix / "macos-0.0.0-1" / "bin" / "qemu-system-aarch64",
        tmp_path / "Cellar" / "qemu" / "10.2.2" / "bin" / "qemu",
    ):
        link = _link_aarch64(prefix, target)
        assert hs.qemu_macos_users_own() is None
        link.unlink()


@pytest.mark.parametrize("unpacked", [[], ["bin"]])
def test_failed_unpack_keeps_our_qemu(
    prefix: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unpacked: list[str],
) -> None:
    """Regression: a reinstall deleted the linked QEMU and unpacked over
    it, so a full disk left nothing, or half a QEMU that install and
    doctor both took for a whole one."""
    run, _ = _downloads(_tarball(tmp_path), monkeypatch)
    with patch.object(hs, "_run", side_effect=run):
        hs.install_qemu_macos_vhost()
    dest = hs.qemu_macos_dir()
    (dest / "lib" / "ours").touch()

    def full(cmd, check=True, quiet=False, cwd=None, env=None):
        if cmd[0] == "tar":
            if unpacked:
                run(["tar", "xf", cmd[2], "-C", cmd[4], *unpacked])
            raise subprocess.CalledProcessError(1, cmd)
        return run(cmd, check=check, quiet=quiet, cwd=cwd, env=env)

    with (
        patch.object(hs, "_run", side_effect=full),
        pytest.raises(subprocess.CalledProcessError),
    ):
        hs.install_qemu_macos_vhost(force=True)
    assert hs.qemu_macos_installed() and (dest / "lib" / "ours").exists()
    assert sorted(p.name for p in prefix.iterdir()) == ["bin", dest.name]


def test_reinstall_that_does_not_run_keeps_our_qemu(
    prefix: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours = hs.qemu_macos_dir() / "bin" / "qemu-system-aarch64"
    _link_aarch64(prefix, ours)
    pkg = _tarball(tmp_path, script="#!/bin/sh\nexit 134\n")
    run, _ = _downloads(pkg, monkeypatch)
    with (
        patch.object(hs, "_run", side_effect=run),
        pytest.raises(RuntimeError, match="does not run"),
    ):
        hs.install_qemu_macos_vhost(force=True)
    assert ours.read_text() == FAKE_QEMU


def test_failed_swap_puts_our_qemu_back(
    prefix: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours = hs.qemu_macos_dir() / "bin" / "qemu-system-aarch64"
    _link_aarch64(prefix, ours)
    run, _ = _downloads(_tarball(tmp_path), monkeypatch)
    moves = 0

    def second_fails(cmd, check=True, quiet=False, cwd=None, env=None):
        nonlocal moves
        if cmd[0] == "mv":
            moves += 1
            if moves == 2:
                raise subprocess.CalledProcessError(1, cmd)
        return run(cmd, check=check, quiet=quiet, cwd=cwd, env=env)

    with (
        patch.object(hs, "_run", side_effect=second_fails),
        pytest.raises(subprocess.CalledProcessError),
    ):
        hs.install_qemu_macos_vhost(force=True)
    assert hs.qemu_macos_installed()


def test_install_replaces_one_that_does_not_run(
    prefix: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What an interrupted reinstall by an older ltvm left behind."""
    ours = hs.qemu_macos_dir() / "bin" / "qemu-system-aarch64"
    _link_aarch64(prefix, ours)
    ours.write_text("#!/bin/sh\nexit 134\n")
    run, fetched = _downloads(_tarball(tmp_path), monkeypatch)
    with patch.object(hs, "_run", side_effect=run):
        hs.install_qemu_macos_vhost()
    assert len(fetched) == 1 and ours.read_text() == FAKE_QEMU
