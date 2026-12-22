"""MOFED kmods must rebuild when the kernel they link against changes.

kver is the EXTRAVERSION-derived release string
("5.14.0-611.47.1.el9_7_lustre").  It does not change when a Lustre
kernel patch or a kernels.config option does -- but Module.symvers
does.  Keying the cache on kver alone meant image_build reused kmods
built against the previous kernel and rpm -ivh --force'd them in;
mlx5_core/ib_core then fail to load in the VM with symbol-version
disagreement, taking ko2iblnd with them.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from ltvm_pkg import build_budget as bb
from ltvm_pkg import mofed_kmod_build as mk
from tests.test_build_commands import _add_mofed_variant, _make_tc


def _mofed_tc(tmp_targets: Path):
    """A rocky9 TargetConfig bound to the mofed-24 variant."""
    _add_mofed_variant(tmp_targets)
    return _make_tc(tmp_targets, variant="mofed-24")


def test_missing_kernel_hint_uses_pinned_kernel(tmp_targets: Path) -> None:
    tc = _mofed_tc(tmp_targets)

    with pytest.raises(FileNotFoundError) as err:
        mk.build_mofed_kmods(tc)

    assert (
        "ltvm build kernel rocky9 --arch x86_64 --kernel 5.14-rhel9.5 "
        "--variant mofed-24"
    ) in str(err.value)


def _seed_kernel(tc, kernel: str | None, input_hash: str) -> Path:
    out = tc.kernel_output_dir(kernel)
    (out / "build-tree" / "include" / "config").mkdir(
        parents=True, exist_ok=True
    )
    (out / "build-tree" / "include" / "config" / "kernel.release").write_text(
        "5.14.0-611.47.1.el9_7_lustre\n"
    )
    (out / "meta.json").write_text(json.dumps({"input_hash": input_hash}))
    return out


def _seed_kmods(tc, kernel: str | None, input_hash: str) -> Path:
    out = mk.mofed_kmod_dir(tc, kernel)
    out.mkdir(parents=True, exist_ok=True)
    (out / "kmod-mlnx-ofa.rpm").write_bytes(b"rpm")
    (out / "meta.json").write_text(json.dumps({"input_hash": input_hash}))
    return out


class TestMofedKmodStaleness:
    def test_fresh_when_kernel_unchanged(self, tmp_targets: Path) -> None:
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        h = mk._input_hash(
            "5.14.0-611.47.1.el9_7_lustre", mk._mofed_version(tc), "kernelhash1"
        )
        _seed_kmods(tc, None, h)
        assert mk.is_stale(tc) is False

    def test_stale_when_kernel_input_hash_changes(
        self, tmp_targets: Path
    ) -> None:
        """Edit a kernel patch: same kver, different Module.symvers."""
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        h = mk._input_hash(
            "5.14.0-611.47.1.el9_7_lustre", mk._mofed_version(tc), "kernelhash1"
        )
        _seed_kmods(tc, None, h)
        assert mk.is_stale(tc) is False

        # Kernel rebuilt from an edited patch series: the release
        # string is identical, only the recorded input hash moved.
        _seed_kernel(tc, None, "kernelhash2")
        assert mk.is_stale(tc) is True

    def test_stale_when_rpms_missing_despite_matching_hash(
        self, tmp_targets: Path
    ) -> None:
        """A failed build wipes the RPMs but leaves meta.json."""
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        h = mk._input_hash(
            "5.14.0-611.47.1.el9_7_lustre", mk._mofed_version(tc), "kernelhash1"
        )
        out = _seed_kmods(tc, None, h)
        for rpm in out.glob("*.rpm"):
            rpm.unlink()
        assert mk.is_stale(tc) is True

    def test_input_hash_varies_with_kernel_hash(self) -> None:
        a = mk._input_hash("kver", "24.10", "hashA")
        b = mk._input_hash("kver", "24.10", "hashB")
        assert a != b


def _build(tc, podman: Callable[[list[str]], Any], **kw) -> Path:
    with (
        patch.object(
            mk.subprocess, "run", return_value=SimpleNamespace(returncode=0)
        ),
        patch.object(mk, "run_podman_with_cleanup", side_effect=podman),
    ):
        return mk.build_mofed_kmods(tc, **kw)


def test_interrupted_rebuild_is_stale(tmp_targets: Path) -> None:
    """Stopped while the inner script copies its RPMs out: the previous
    build's meta.json must not vouch for the ones that made it."""
    tc = _mofed_tc(tmp_targets)
    _seed_kernel(tc, None, "kernelhash1")
    h = mk._input_hash(
        "5.14.0-611.47.1.el9_7_lustre", mk._mofed_version(tc), "kernelhash1"
    )
    out = _seed_kmods(tc, None, h)
    assert mk.is_stale(tc) is False

    def interrupted(cmd: list[str]) -> None:
        (out / "kmod-first-of-two.rpm").write_bytes(b"rpm")
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _build(tc, interrupted, force=True)
    assert [p.name for p in out.glob("*.rpm")] == ["kmod-first-of-two.rpm"]
    assert mk.is_stale(tc) is True


def test_socket_drop_mid_copy_fails(tmp_targets: Path) -> None:
    """podman on macOS can lose its socket before the build is done."""
    tc = _mofed_tc(tmp_targets)
    _seed_kernel(tc, None, "kernelhash1")

    def dropped(cmd: list[str]) -> SimpleNamespace:
        (mk.mofed_kmod_dir(tc) / "kmod-first-of-two.rpm").write_bytes(b"rpm")
        return SimpleNamespace(returncode=126, cleanup_eof=True)

    with pytest.raises(RuntimeError, match="rc=126"):
        _build(tc, dropped)
    assert mk.is_stale(tc) is True


def test_socket_drop_after_the_build_is_kept(tmp_targets: Path) -> None:
    tc = _mofed_tc(tmp_targets)
    _seed_kernel(tc, None, "kernelhash1")
    cmds: list[list[str]] = []

    def dropped(cmd: list[str]) -> SimpleNamespace:
        cmds.append(cmd)
        out = mk.mofed_kmod_dir(tc)
        (out / "kmod-a.rpm").write_bytes(b"rpm")
        (out / ".ltvm-built").touch()
        return SimpleNamespace(returncode=126, cleanup_eof=True)

    _build(tc, dropped)
    assert mk.is_stale(tc) is False
    assert cmds[0][-1].endswith(
        "bash /mofed-kmod-build-inner.sh && touch /mofed-kmods-out/.ltvm-built"
    )


def test_old_marker_does_not_vouch_for_a_new_build(tmp_targets: Path) -> None:
    tc = _mofed_tc(tmp_targets)
    out = mk.mofed_kmod_dir(tc)
    _seed_kernel(tc, None, "kernelhash1")
    out.mkdir(parents=True)
    (out / ".ltvm-built").touch()

    def dropped(cmd: list[str]) -> SimpleNamespace:
        (out / "kmod-first-of-two.rpm").write_bytes(b"rpm")
        return SimpleNamespace(returncode=126, cleanup_eof=True)

    with pytest.raises(RuntimeError, match="rc=126"):
        _build(tc, dropped)


def _one_rpm(tc) -> Callable[[list[str]], Any]:
    def podman(cmd: list[str]) -> SimpleNamespace:
        (mk.mofed_kmod_dir(tc) / "kmod-a.rpm").write_bytes(b"rpm")
        return SimpleNamespace(returncode=0)

    return podman


class TestMofedBuildBudget:
    """The MOFED build takes its share of the host like the others."""

    def test_runs_in_a_slot_at_its_job_count(
        self, tmp_targets: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(bb, "_usable_cpus", lambda: 6)
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        held: list[bb.Holder] = []
        cmds: list[list[str]] = []

        def podman(cmd: list[str]) -> SimpleNamespace:
            held.extend(bb.live_slots(bb.slots_dir(bb.settings())))
            cmds.append(cmd)
            (mk.mofed_kmod_dir(tc) / "kmod-a.rpm").write_bytes(b"rpm")
            return SimpleNamespace(returncode=0)

        _build(tc, podman)
        assert [(h.kind, h.jobs) for h in held] == [("mofed", 6)]
        assert "JOBS=6" in cmds[0]
        # rpm's %_smp_mflags follows neither MAKEFLAGS nor nproc.
        assert "RPM_BUILD_NCPUS=$JOBS" in cmds[0][-1]

    def test_out_of_memory_is_retried_and_named(
        self, tmp_targets: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(bb, "_usable_cpus", lambda: 6)
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        cmds: list[list[str]] = []

        def podman(cmd: list[str]) -> SimpleNamespace:
            cmds.append(cmd)
            return SimpleNamespace(returncode=bb.OOM_EXIT)

        with pytest.raises(RuntimeError, match="ran out of memory at -j3"):
            _build(tc, podman)
        assert "JOBS=6" in cmds[0]
        assert "JOBS=3" in cmds[1]

    def test_interrupted_wait_keeps_the_last_build(
        self, tmp_targets: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        out = _build(tc, _one_rpm(tc))
        assert mk.is_stale(tc) is False

        @contextlib.contextmanager
        def waiting(*a: Any, **kw: Any) -> Iterator[None]:
            raise KeyboardInterrupt
            yield

        monkeypatch.setattr(bb, "slot", waiting)
        with pytest.raises(KeyboardInterrupt):
            _build(tc, _one_rpm(tc), force=True)
        assert [p.name for p in out.glob("*.rpm")] == ["kmod-a.rpm"]
        assert mk.is_stale(tc) is False


class TestMofedBuildLock:
    """Two builds of one directory delete and overwrite each other's
    RPMs, so the second waits for the first."""

    @pytest.mark.parametrize("force", [False, True])
    def test_second_build_waits(
        self,
        tmp_targets: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        force: bool,
    ) -> None:
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        monkeypatch.setattr(
            mk.subprocess,
            "run",
            lambda *a, **kw: SimpleNamespace(returncode=0),
        )
        first_in = threading.Event()
        second_waits = threading.Event()
        running: list[int] = []
        most: list[int] = []

        def podman(cmd: list[str]) -> SimpleNamespace:
            running.append(1)
            most.append(len(running))
            first_in.set()
            if len(most) == 1:
                second_waits.wait(5)
            (mk.mofed_kmod_dir(tc) / "kmod-a.rpm").write_bytes(b"rpm")
            running.pop()
            return SimpleNamespace(returncode=0)

        flock = fcntl.flock

        def watched(fd: Any, op: int) -> None:
            if op == fcntl.LOCK_EX and first_in.is_set():
                second_waits.set()
            flock(fd, op)

        monkeypatch.setattr(mk, "run_podman_with_cleanup", podman)
        errors: list[BaseException] = []

        def build() -> None:
            try:
                mk.build_mofed_kmods(tc, force=force)
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        a = threading.Thread(target=build)
        b = threading.Thread(target=build)
        a.start()
        assert first_in.wait(10)
        # build_budget takes its own locks, so watch only mk's.
        monkeypatch.setattr(
            mk,
            "fcntl",
            SimpleNamespace(
                flock=watched,
                LOCK_EX=fcntl.LOCK_EX,
                LOCK_NB=fcntl.LOCK_NB,
                LOCK_UN=fcntl.LOCK_UN,
            ),
            raising=False,
        )
        b.start()
        a.join(30)
        b.join(30)
        assert not errors
        assert max(most) == 1
        # Without --force the second takes what the first built.
        assert len(most) == (2 if force else 1)
        assert "waiting for another build" in capsys.readouterr().err
        assert mk.is_stale(tc) is False

    def test_lock_file_of_another_user(self, tmp_targets: Path) -> None:
        """A build under sudo leaves the lock file root's."""
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        out = _build(tc, _one_rpm(tc))
        (out / mk.LOCK_NAME).chmod(0o444)
        _build(tc, _one_rpm(tc), force=True)
        assert mk.is_stale(tc) is False

    @pytest.mark.skipif(os.getuid() == 0, reason="root ignores modes")
    def test_parent_directory_of_another_user(self, tmp_targets: Path) -> None:
        """A build under an older sudo ltvm left mofed-kmods/ root's and
        only the version directory in it the user's."""
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        out = mk.mofed_kmod_dir(tc)
        out.mkdir(parents=True)
        out.parent.chmod(0o555)
        try:
            _build(tc, _one_rpm(tc))
        finally:
            out.parent.chmod(0o755)
        assert mk.is_stale(tc) is False

    def test_builds_where_no_lock_can_be_taken(
        self,
        tmp_targets: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Such as NFS without a lock manager."""

        def no_locks(fd: int, op: int) -> None:
            raise OSError(errno.ENOLCK, "No locks available")

        monkeypatch.setattr(
            mk,
            "fcntl",
            SimpleNamespace(
                flock=no_locks, LOCK_EX=fcntl.LOCK_EX, LOCK_NB=fcntl.LOCK_NB
            ),
        )
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        _build(tc, _one_rpm(tc))
        assert mk.is_stale(tc) is False
        assert "No locks available" in caplog.text

    @pytest.mark.parametrize("owner", [0, 1234])
    def test_sudo_build_gives_roots_parent_to_the_user(
        self, tmp_targets: Path, monkeypatch: pytest.MonkeyPatch, owner: int
    ) -> None:
        import getpass

        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        monkeypatch.setenv("SUDO_USER", getpass.getuser())
        monkeypatch.setattr(mk.os, "getuid", lambda: 0)
        parent = mk.mofed_kmod_dir(tc).parent
        stat = os.stat

        def fake_stat(p: Any, *a: Any, **kw: Any) -> Any:
            if p == parent:
                return SimpleNamespace(st_uid=owner)
            return stat(p, *a, **kw)

        cmds: list[list[str]] = []

        def run(cmd: list[str], **kw: Any) -> SimpleNamespace:
            cmds.append(cmd)
            return SimpleNamespace(returncode=0, stdout="{}")

        monkeypatch.setattr(mk.subprocess, "run", run)
        monkeypatch.setattr(mk, "run_podman_with_cleanup", _one_rpm(tc))
        parent.mkdir(parents=True)
        monkeypatch.setattr(mk.os, "stat", fake_stat)
        out = mk.build_mofed_kmods(tc)
        chowns = [c for c in cmds if c[0] == "chown"]
        assert [c[-1] for c in chowns if "-R" in c] == [str(out)]
        assert [c[-1] for c in chowns if "-R" not in c] == (
            [str(parent)] if owner == 0 else []
        )
        assert (out / mk.LOCK_NAME).exists()

    def test_up_to_date_build_takes_no_lock(self, tmp_targets: Path) -> None:
        """Fetched artifacts may be read only for this user."""
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        out = _build(tc, _one_rpm(tc))
        lock = out / mk.LOCK_NAME
        lock.unlink(missing_ok=True)
        _build(tc, _one_rpm(tc))
        assert not lock.exists()
