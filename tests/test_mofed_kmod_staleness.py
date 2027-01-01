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
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import artifact_lock, cross_compile, module_build, module_dir
from ltvm_pkg import build_budget as bb
from ltvm_pkg import mofed_kmod_build as mk
from tests.conftest import Owners, finish_script
from tests.host_marks import x86_host  # noqa: F401
from tests.test_build_commands import _add_mofed_variant, _make_tc

pytestmark = pytest.mark.usefixtures("x86_host")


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


def _kmod_dir(tc, kernel: str | None = None) -> Path:
    """Where the kernel's owner builds them."""
    return module_dir.shared_dir(
        tc, kernel, "mofed-kmods", mk._mofed_version(tc)
    )


def _stale(tc) -> bool:
    return mk.find_mofed_kmods(tc) is None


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
    out = _kmod_dir(tc, kernel)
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
        assert _stale(tc) is False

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
        assert _stale(tc) is False

        # Kernel rebuilt from an edited patch series: the release
        # string is identical, only the recorded input hash moved.
        _seed_kernel(tc, None, "kernelhash2")
        assert _stale(tc) is True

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
        assert _stale(tc) is True

    def test_input_hash_varies_with_kernel_hash(self) -> None:
        a = mk._input_hash("kver", "24.10", "hashA")
        b = mk._input_hash("kver", "24.10", "hashB")
        assert a != b


def _build(tc, podman: Callable[[list[str]], Any], **kw) -> Path:
    with (
        patch.object(
            mk.subprocess, "run", return_value=SimpleNamespace(returncode=0)
        ),
        patch.object(
            module_build, "run_podman_with_cleanup", side_effect=podman
        ),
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
    assert _stale(tc) is False

    def interrupted(cmd: list[str]) -> None:
        (out / "kmod-first-of-two.rpm").write_bytes(b"rpm")
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _build(tc, interrupted, force=True)
    assert [p.name for p in out.glob("*.rpm")] == ["kmod-first-of-two.rpm"]
    assert _stale(tc) is True


def test_socket_drop_mid_copy_fails(tmp_targets: Path) -> None:
    """podman on macOS can lose its socket before the build is done."""
    tc = _mofed_tc(tmp_targets)
    _seed_kernel(tc, None, "kernelhash1")

    def dropped(cmd: list[str]) -> SimpleNamespace:
        (_kmod_dir(tc) / "kmod-first-of-two.rpm").write_bytes(b"rpm")
        return SimpleNamespace(returncode=126, cleanup_eof=True)

    with pytest.raises(RuntimeError, match="rc=126"):
        _build(tc, dropped)
    assert _stale(tc) is True


def test_socket_drop_after_the_build_is_kept(tmp_targets: Path) -> None:
    tc = _mofed_tc(tmp_targets)
    _seed_kernel(tc, None, "kernelhash1")

    def dropped(cmd: list[str]) -> SimpleNamespace:
        (_kmod_dir(tc) / "kmod-a.rpm").write_bytes(b"rpm")
        finish_script(cmd)
        return SimpleNamespace(returncode=126, cleanup_eof=True)

    _build(tc, dropped)
    assert _stale(tc) is False


def _one_rpm(tc) -> Callable[[list[str]], Any]:
    def podman(cmd: list[str]) -> SimpleNamespace:
        (_kmod_dir(tc) / "kmod-a.rpm").write_bytes(b"rpm")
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
            (_kmod_dir(tc) / "kmod-a.rpm").write_bytes(b"rpm")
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
        assert _stale(tc) is False

        @contextlib.contextmanager
        def waiting(*a: Any, **kw: Any) -> Iterator[None]:
            raise KeyboardInterrupt
            yield

        monkeypatch.setattr(bb, "slot", waiting)
        with pytest.raises(KeyboardInterrupt):
            _build(tc, _one_rpm(tc), force=True)
        assert [p.name for p in out.glob("*.rpm")] == ["kmod-a.rpm"]
        assert _stale(tc) is False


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
            (_kmod_dir(tc) / "kmod-a.rpm").write_bytes(b"rpm")
            running.pop()
            return SimpleNamespace(returncode=0)

        flock = fcntl.flock

        def watched(fd: Any, op: int) -> None:
            if op == fcntl.LOCK_EX and first_in.is_set():
                second_waits.set()
            flock(fd, op)

        monkeypatch.setattr(module_build, "run_podman_with_cleanup", podman)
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
        # build_budget takes its own locks, so watch only these.
        monkeypatch.setattr(
            artifact_lock,
            "fcntl",
            SimpleNamespace(
                flock=watched,
                LOCK_EX=fcntl.LOCK_EX,
                LOCK_NB=fcntl.LOCK_NB,
                LOCK_SH=fcntl.LOCK_SH,
            ),
        )
        b.start()
        a.join(30)
        b.join(30)
        assert not errors
        assert max(most) == 1
        # Without --force the second takes what the first built.
        assert len(most) == (2 if force else 1)
        assert "waiting for another build" in capsys.readouterr().err
        assert _stale(tc) is False

    def test_lock_file_of_another_user(self, tmp_targets: Path) -> None:
        """A build under sudo leaves the lock file root's."""
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        out = _build(tc, _one_rpm(tc))
        (out.parent / f".{out.name}.lock").chmod(0o444)
        _build(tc, _one_rpm(tc), force=True)
        assert _stale(tc) is False

    @pytest.mark.skipif(os.getuid() == 0, reason="root ignores modes")
    def test_parent_directory_of_another_user(self, tmp_targets: Path) -> None:
        """A build under an older sudo ltvm left mofed-kmods/ root's and
        only the version directory in it the user's."""
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        out = _kmod_dir(tc)
        out.parent.mkdir(parents=True)
        out.parent.chmod(0o555)

        def podman(cmd: list[str]) -> SimpleNamespace:
            [d] = [a for a in cmd if a.endswith(":/mofed-kmods-out")]
            (Path(d.split(":")[0]) / "kmod-a.rpm").write_bytes(b"rpm")
            return SimpleNamespace(returncode=0)

        try:
            built = _build(tc, podman)
        finally:
            out.parent.chmod(0o755)
        assert built == mk.find_mofed_kmods(tc)
        assert built == module_dir.user_dir(
            tc, None, "mofed-kmods", mk._mofed_version(tc)
        )

    def test_builds_where_no_lock_can_be_taken(
        self,
        tmp_targets: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Such as NFS without a lock manager."""

        def no_locks(fd: int, op: int) -> None:
            raise OSError(errno.ENOLCK, "No locks available")

        monkeypatch.setattr(
            artifact_lock,
            "fcntl",
            SimpleNamespace(
                flock=no_locks,
                LOCK_EX=fcntl.LOCK_EX,
                LOCK_NB=fcntl.LOCK_NB,
                LOCK_SH=fcntl.LOCK_SH,
            ),
        )
        tc = _mofed_tc(tmp_targets)
        _seed_kernel(tc, None, "kernelhash1")
        _build(tc, _one_rpm(tc))
        assert _stale(tc) is False
        assert "No locks available" in capsys.readouterr().err


class TestMofedBuiltWithSudo:
    def test_is_the_kernel_owners(
        self, tmp_targets: Path, owners: Owners
    ) -> None:
        tc = _mofed_tc(tmp_targets)
        kdir = _seed_kernel(tc, None, "kernelhash1")
        owners.give_tree(kdir, Owners.USER)
        out = _build(tc, _one_rpm(tc))
        assert out == _kmod_dir(tc)
        assert owners.of_tree(kdir) == {Owners.USER}

    @pytest.mark.parametrize("kernel_owner", [Owners.USER, 0])
    def test_one_from_an_older_ltvm_stays_in_use(
        self, tmp_targets: Path, owners: Owners, kernel_owner: int
    ) -> None:
        """It gave the version's directory to the user, whoever had the
        kernel, and then wrote meta.json as root."""
        tc = _mofed_tc(tmp_targets)
        kdir = _seed_kernel(tc, None, "kernelhash1")
        out = _seed_kmods(
            tc,
            None,
            mk._input_hash(
                "5.14.0-611.47.1.el9_7_lustre",
                mk._mofed_version(tc),
                "kernelhash1",
            ),
        )
        for name in (".ltvm-built", ".ltvm-lock"):
            (out / name).touch()
        owners.give_tree(kdir, kernel_owner)
        owners.chown(out.parent, 0)
        owners.give_tree(out, Owners.USER)
        owners.chown(out / "meta.json", 0)
        for me in (Owners.USER, Owners.OTHER, 0):
            owners.me = me
            assert mk.find_mofed_kmods(tc) == out
            podman = MagicMock()
            assert _build(tc, podman) == out
            podman.assert_not_called()


def test_not_for_another_arch(tmp_targets: Path) -> None:
    """Its rpmbuild would take the host's compiler to another arch's
    kernel, and fail in the container."""
    tc = _mofed_tc(tmp_targets)
    _seed_kernel(tc, None, "kernelhash1")
    podman = MagicMock()
    with (
        patch.object(cross_compile.platform, "machine", lambda: "aarch64"),
        pytest.raises(RuntimeError, match="MOFED's kmods for x86_64 on a"),
    ):
        _build(tc, podman)
    podman.assert_not_called()
